from utils.lifecycle_guard import track_start, refused
from utils.logger import (
    SubprocessLogger,
    get_subprocess_file_logger,
    get_subprocess_access_logger,
    redact_sensitive_log_data,
)
from utils.config_loader import CONFIG_MANAGER
from utils import infinidysk_v2_runtime
from utils.infinidysk_v2_topology import suppress_rclone
from utils.cli_debrid_runtime import (
    cli_battery_is_embedded,
    cli_battery_is_managed,
    cli_battery_topology,
    prepare_cli_debrid_runtime,
)
from utils.wait_for_url import wait_for_urls
from utils.prowlarr_waits import effective_prowlarr_waits
from utils.aiostreams_database import check_managed_aiostreams_database
from utils.notifications import notify_event
from utils.service_health import ServiceHealthMonitor
from utils.startup_readiness import (
    CURRENT_READINESS_MAX_AGE_SECONDS,
    STARTUP_READINESS_FAILURE_KEY,
    STARTUP_READINESS_UNVERIFIED_REASON,
    current_readiness_state,
    new_startup_id,
    readiness_roster,
    readiness_service_catalog,
    service_configuration_identity,
    snapshot_context_matches,
    snapshot_context_is_current,
    snapshot_is_fresh,
    snapshot_service_is_fresh,
    startup_failure_fingerprint,
    startup_history_subject,
)
from utils.service_lifecycle import ServiceLifecycleBusy
import copy
import math
import queue
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from urllib.parse import urlsplit
import shlex, os, time, signal, threading, subprocess, sys, uvicorn, socket, psutil, requests
import pwd
from json import dump

STARTUP_TERMINAL_PHASES = {"ready", "degraded", "recovery_required", "shutting_down"}
_UNSET_PROCESS = object()


class _StartupReadinessPending(RuntimeError):
    """A fresh readiness scan could not observe a completed probe result."""


def _same_process_instance(previous, observed, now):
    if not isinstance(previous, dict) or not isinstance(observed, dict):
        return False
    previous_pid = previous.get("pid")
    observed_pid = observed.get("pid")
    previous_created = previous.get("process_created_at")
    observed_created = observed.get("process_created_at")
    previous_checked = previous.get("checked_at")
    return (
        type(previous_pid) is int
        and previous_pid > 0
        and previous_pid == observed_pid
        and type(previous_created) in {int, float}
        and math.isfinite(previous_created)
        and previous_created > 0
        and type(observed_created) in {int, float}
        and math.isfinite(observed_created)
        and observed_created > 0
        and previous_created == observed_created
        and type(previous_checked) in {int, float}
        and math.isfinite(previous_checked)
        and -1 <= now - previous_checked <= CURRENT_READINESS_MAX_AGE_SECONDS
    )


def _process_stop_error(result):
    if result is False:
        return "The process handler refused to stop the service."
    if isinstance(result, tuple) and result and result[0] is False:
        reason = result[1] if len(result) > 1 else None
        return (
            str(reason)
            if reason
            else "The process handler refused to stop the service."
        )
    return None


def _atomic_write_running_processes_file(file_path, running_processes):
    directory = os.path.dirname(file_path) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".running-processes-", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            dump(running_processes, handle)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            mode = os.stat(file_path).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o644
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, file_path)
    except Exception:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise


def _process_identity(user_id, group_id):
    """Resolve groups before fork; let Popen drop credentials in the child."""
    identity = {"user": user_id, "group": group_id}
    if os.geteuid() == 0:
        try:
            username = pwd.getpwuid(user_id).pw_name
        except KeyError:
            groups = [group_id]
        else:
            groups = os.getgrouplist(username, group_id)
        # Docker --group-add grants device access through the controller's
        # supplementary groups. Preserve those explicit non-root grants too.
        groups.extend(gid for gid in os.getgroups() if gid != 0)
        identity["extra_groups"] = sorted(set(groups))
    return identity


def _immediate_exit_summary(stdout_output: str, stderr_output: str) -> str | None:
    """Select one redacted, bounded error line without returning a stack trace."""

    candidates = []
    error_markers = (
        "critical",
        "error",
        "exception",
        "failed",
        "failure",
        "fatal",
        "panic",
        "permission denied",
        "refused",
        "unable to",
    )
    for source_priority, output in enumerate((stderr_output, stdout_output), start=1):
        for raw_line in str(output or "").splitlines():
            line = " ".join(raw_line.strip().split())
            lower = line.lower()
            if not line or lower == "traceback (most recent call last):":
                continue
            if lower.startswith("secure_cookies is unset;"):
                # InfiniDysk emits this advisory on otherwise healthy HTTP
                # starts. Never present it as the cause of a process exit.
                continue
            if lower.startswith(("at ", "--- end of", 'file "')):
                continue
            code_frame_prefix = line.split("|", 1)[0].rsplit(":", 1)[-1].strip()
            if "|" in line and code_frame_prefix.isdigit():
                continue
            marker_score = (
                100 if any(marker in lower for marker in error_markers) else 0
            )
            candidates.append((marker_score + (3 - source_priority), line[:500]))
    if not candidates:
        return None
    return max(enumerate(candidates), key=lambda item: (item[1][0], -item[0]))[1][1]


class ProcessHandler:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(ProcessHandler, cls).__new__(cls)
            cls._instance.init_attributes(*args, **kwargs)
            cls._instance._start_reaper_worker()
            signal.signal(signal.SIGTERM, cls._instance.shutdown)
            signal.signal(signal.SIGINT, cls._instance.shutdown)
            signal.signal(signal.SIGCHLD, cls._instance._request_reap)
        return cls._instance

    def init_attributes(self, logger):
        self.logger = logger
        self.processes = {}
        self.process_names = {}
        self.external_processes = {}
        self._native_compatibility_proxies = {}
        self.subprocess_loggers = {}
        self._global_stdout = ""
        self._global_stderr = ""
        self._global_returncode = None
        self._reaper_requests = queue.SimpleQueue()
        self._reaper_shutdown_token = object()
        self._reaper_thread = None
        self._thread_state = threading.local()
        self.shutting_down = False
        self.setup_tracker = set()
        self.setup_tracker_lock = threading.Lock()
        self.auto_restart_state = {}
        self.auto_restart_lock = threading.Lock()
        self._restart_transition_locks = {}
        self._restart_schedule_lock = threading.Lock()
        self._restart_schedule_inflight = {}
        self.process_registry_lock = threading.RLock()
        self._service_start_attempt_lock = threading.Lock()
        self._service_start_attempt_condition = threading.Condition(
            self._service_start_attempt_lock
        )
        self._service_start_attempts = {}
        self._service_lifecycle_lock = threading.Lock()
        self._service_start_inflight = 0
        self._service_reset_in_progress = False
        self.auto_restart_thread = None
        self._intentional_stop_pids = set()
        self.preinstall_complete = False
        self.preinstalled_processes = set()
        self.preinstall_failures = {}
        self.startup_phase = "initializing"
        self.startup_started_at = time.time()
        self.startup_completed_at = None
        self.startup_expected_services = set()
        self.startup_failures = {}
        self.startup_id = new_startup_id()
        self.startup_revision = 0
        self.startup_current_readiness = None
        self.startup_current_services = {}
        self.startup_stopped_services = {}
        self.startup_intent_generations = {}
        self.startup_recovery_generation = 0
        self.startup_refresh_lock = threading.Lock()
        self.startup_monitor_stop = threading.Event()
        self.startup_monitor_thread = None
        self.startup_recheck = {
            "id": None,
            "state": "idle",
            "started_at": None,
            "completed_at": None,
            "error": None,
        }
        self.active_startup_attempts = {}
        self.startup_maintenance_kind = None
        self.startup_lock = threading.RLock()
        self.startup_complete_event = threading.Event()
        self.startup_state_path = "/healthcheck/startup_state.json"
        self.service_health_monitor = ServiceHealthMonitor(logger=logger)
        self.media_protection_manager = None
        self._write_startup_state()

    @staticmethod
    def _normalize_process_name(name):
        return str(name or "").replace(" ", "").replace("/ ", "/").strip().lower()

    def _write_startup_state(self):
        # Serialize the snapshot and replacement together: a late probe must not
        # overwrite a newer shutdown/recovery/history transition on disk.
        with self.startup_lock:
            context = self._startup_context()
            payload = {
                **{key: value for key, value in context.items() if key != "revision"},
                "current_readiness": copy.deepcopy(
                    getattr(self, "startup_current_readiness", None)
                ),
            }
            directory = os.path.dirname(self.startup_state_path)
            revision = getattr(self, "startup_revision", 0)
            current_ref = getattr(self, "startup_current_readiness", None)
            temporary_path = None
            try:
                os.makedirs(directory, exist_ok=True)
                fd, temporary_path = tempfile.mkstemp(prefix=".startup-", dir=directory)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    dump(payload, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                # Signal handlers can re-enter this RLock on the same thread.
                # Their newer lifecycle snapshot must win, including on disk.
                if (
                    getattr(self, "startup_revision", 0) != revision
                    or self._startup_context() != context
                    or self.startup_phase != payload["phase"]
                    or getattr(self, "startup_current_readiness", None)
                    is not current_ref
                ):
                    return
                os.replace(temporary_path, self.startup_state_path)
                temporary_path = None
            except Exception as error:
                self.logger.error("Failed to write startup lifecycle state: %s", error)
            finally:
                if temporary_path is not None:
                    try:
                        os.unlink(temporary_path)
                    except OSError:
                        pass

    def set_startup_phase(self, phase):
        with self.startup_lock:
            self.startup_phase = str(phase)
            self.startup_revision = getattr(self, "startup_revision", 0) + 1
            self.startup_current_readiness = None
            self.startup_current_services = {}
        self._write_startup_state()
        self.logger.info("DUMB startup phase: %s", phase)

    def set_startup_expected_services(self, process_names):
        with self.startup_lock:
            self.startup_expected_services = {
                str(name).strip() for name in process_names if str(name).strip()
            }
            self.startup_revision = getattr(self, "startup_revision", 0) + 1
            self.startup_current_readiness = None
            self.startup_current_services = {}
        self._write_startup_state()

    def is_startup_complete(self):
        return self.startup_complete_event.is_set()

    def wait_for_startup_complete(self, timeout=None):
        return self.startup_complete_event.wait(timeout)

    def record_startup_failure(self, process_name, reason):
        with self.startup_lock:
            self.startup_failures[str(process_name)] = str(reason)
            self.startup_revision = getattr(self, "startup_revision", 0) + 1
            self.startup_current_readiness = None
            self.startup_current_services = {}
        self._write_startup_state()

    @contextmanager
    def admitted_startup_attempt(self, process_name):
        """Keep retained failures from masking an actively admitted retry.

        Source builds can run before a child exists. Count overlapping attempts
        independently, and preserve failure history when each scope ends.
        """
        name = self._normalize_process_name(process_name)
        with self.startup_lock:
            self._forget_readiness_stopped(process_name)
            if not hasattr(self, "active_startup_attempts"):
                self.active_startup_attempts = {}
            self.active_startup_attempts[name] = (
                self.active_startup_attempts.get(name, 0) + 1
            )
        try:
            yield
        finally:
            with self.startup_lock:
                count = self.active_startup_attempts.get(name, 0)
                if count > 1:
                    self.active_startup_attempts[name] = count - 1
                else:
                    self.active_startup_attempts.pop(name, None)

    def failed_url_dependency(self, entry):
        """Explain a failed managed media wait without inspecting custom targets.

        A running child can still be migrating after a readiness deadline, so
        retained failure metadata alone must never declare that child dead.
        """
        if not isinstance(entry, dict):
            return None
        key = entry.get("core_service")
        if not isinstance(key, str) or key not in {"plex", "jellyfin", "emby", "silo"}:
            return None
        service = CONFIG_MANAGER.get(key, {}) or {}
        if not isinstance(service, dict) or not service.get("enabled"):
            return None
        try:
            target = urlsplit(entry.get("url") or "")
            port = target.port or (443 if target.scheme == "https" else 80)
            if (
                target.scheme not in {"http", "https"}
                or target.hostname not in {"127.0.0.1", "localhost", "::1"}
                or port != int(service.get("port") or 0)
            ):
                return None
        except (ValueError, TypeError):
            return None
        name = service.get("process_name")
        attempt_name = self._normalize_process_name(name)
        with self.startup_lock:
            failed = name in self.startup_failures
            active = getattr(self, "active_startup_attempts", {}).get(attempt_name, 0)
        if not failed or active:
            return None
        try:
            pid, process = self._find_process_entry(name)
            if pid and (
                (process is not None and process.poll() is None)
                or (process is None and psutil.pid_exists(pid))
            ):
                return None
        except (OSError, psutil.Error):
            return None
        # A retry may have acquired admission while the process registry was
        # being inspected. Linearize the failure decision with its scope.
        with self.startup_lock:
            if getattr(self, "active_startup_attempts", {}).get(attempt_name, 0):
                return None
        return (
            f"{name} failed to start. Review that service's startup logs or "
            "recovery state before retrying."
        )

    def complete_startup(self, failures=None):
        failures = dict(failures or {})
        with self.startup_lock:
            self.startup_failures = failures
            self.startup_completed_at = time.time()
            self.startup_phase = "degraded" if failures else "ready"
            self.startup_revision = getattr(self, "startup_revision", 0) + 1
            self.startup_current_readiness = None
            self.startup_current_services = {}
            self.startup_maintenance_kind = None
            self.startup_complete_event.set()
        self._write_startup_state()
        return self.get_startup_status()

    def set_recovery_required(self, failures, *, maintenance_kind=None):
        """Terminal control-plane state which never enables background restarts."""
        with self.startup_lock:
            self.startup_failures = dict(failures or {})
            self.startup_completed_at = time.time()
            self.startup_phase = "recovery_required"
            self.startup_revision = getattr(self, "startup_revision", 0) + 1
            self.startup_current_readiness = None
            self.startup_current_services = {}
            self.startup_maintenance_kind = (
                "infinidysk_prepared"
                if maintenance_kind == "infinidysk_prepared"
                else None
            )
            self.startup_complete_event.clear()
        self._write_startup_state()
        return self.get_startup_status()

    def get_startup_status(self):
        self._refresh_startup_readiness()
        return self._startup_status_view()

    def _startup_context(self):
        with self.startup_lock:
            boot_expected = sorted(self.startup_expected_services)
            return {
                "startup_id": self.startup_id,
                "revision": self.startup_revision,
                "phase": self.startup_phase,
                "maintenance_kind": getattr(self, "startup_maintenance_kind", None),
                **self._current_readiness_roster(boot_expected),
                "failures": dict(self.startup_failures),
                "started_at": self.startup_started_at,
                "completed_at": self.startup_completed_at,
            }

    def _readiness_configuration_identity(self, process_name):
        try:
            catalog = readiness_service_catalog(copy.deepcopy(CONFIG_MANAGER.config))
            normalized = self._normalize_process_name(process_name)
            for name, (family, instance, entry) in catalog.items():
                if (
                    self._normalize_process_name(name) == normalized
                    and entry["enabled"]
                ):
                    return service_configuration_identity(family, instance, entry)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            pass
        return None

    def _readiness_stop_generation(self, process_name):
        lock = getattr(self, "startup_lock", None)
        if lock is None:
            return None
        normalized = self._normalize_process_name(process_name)
        with lock:
            if self.shutting_down or getattr(self, "active_startup_attempts", {}).get(
                normalized, 0
            ):
                return None
            return getattr(self, "startup_intent_generations", {}).get(normalized, 0)

    def _record_readiness_stopped(
        self, name, process, process_group, configuration_identity, generation
    ):
        """Only a physically closed, explicitly stopped managed child grants intent."""
        if (
            not configuration_identity
            or type(generation) is not int
            or generation < 0
            or process is None
            or process.poll() is None
            or type(process_group) is not int
            or process_group <= 0
            or self._process_group_alive(process_group)
            or self.shutting_down
            or self._readiness_configuration_identity(name) != configuration_identity
        ):
            return
        normalized = self._normalize_process_name(name)
        with self.startup_lock:
            if (
                getattr(self, "active_startup_attempts", {}).get(normalized, 0)
                or getattr(self, "startup_intent_generations", {}).get(normalized, 0)
                != generation
            ):
                return
            self.startup_stopped_services[normalized] = configuration_identity

    def _forget_readiness_stopped(self, process_name):
        lock = getattr(self, "startup_lock", None)
        if lock is not None:
            with lock:
                normalized = self._normalize_process_name(process_name)
                if not hasattr(self, "startup_intent_generations"):
                    self.startup_intent_generations = {}
                self.startup_intent_generations[normalized] = (
                    self.startup_intent_generations.get(normalized, 0) + 1
                )
                getattr(self, "startup_stopped_services", {}).pop(normalized, None)

    def _current_readiness_roster(self, boot_expected):
        if self.startup_phase not in {"ready", "degraded"}:
            return readiness_roster(
                boot_expected,
                {name: (None, None, {"enabled": True}) for name in boot_expected},
            )
        try:
            configuration = copy.deepcopy(CONFIG_MANAGER.config)
            catalog = readiness_service_catalog(configuration)
            stopped, managed = set(), set()
            intents = getattr(self, "startup_stopped_services", {})
            retained = set()
            for name, (family, instance, entry) in catalog.items():
                normalized = self._normalize_process_name(name)
                if not entry["enabled"]:
                    continue
                if (
                    family == "rclone"
                    and suppress_rclone(configuration.get("infinidysk") or {}, entry)
                ) or (
                    family == "cli_battery"
                    and cli_battery_is_embedded(
                        configuration.get("cli_debrid") or {}, entry
                    )
                ):
                    managed.add(name)
                identity = intents.get(normalized)
                if identity is None:
                    continue
                pid, process = self._find_process_entry(name)
                if (
                    identity != service_configuration_identity(family, instance, entry)
                    or getattr(self, "active_startup_attempts", {}).get(normalized, 0)
                    or (pid and (process is None or process.poll() is None))
                ):
                    continue
                stopped.add(name)
                retained.add(normalized)
            for name in set(intents) - retained:
                intents.pop(name, None)
            return readiness_roster(
                boot_expected, catalog, stopped=stopped, managed=managed
            )
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return {
                "boot_expected_services": boot_expected,
                "expected_services": boot_expected,
                "inactive_services": {},
                "roster_verified": False,
                "roster_sha256": None,
            }

    def _startup_status_view(self):
        with self.startup_lock:
            context = self._startup_context()
            current = copy.deepcopy(self.startup_current_readiness)
            now = time.time()
            fresh = snapshot_is_fresh(current, context, now)
            observation_current = snapshot_context_matches(current, context)
            services = copy.deepcopy(self.startup_current_services)
            if not fresh:
                if observation_current:
                    evidence = current.get("services")
                    previous_services = services
                    services = {}
                    for name in context["expected_services"]:
                        row = evidence.get(name) if isinstance(evidence, dict) else None
                        details = previous_services.get(name)
                        pending = (
                            isinstance(details, dict)
                            and isinstance(details.get("health_details"), dict)
                            and details["health_details"].get("pending") is True
                        )
                        if isinstance(details, dict) and snapshot_service_is_fresh(
                            row, now
                        ):
                            services[name] = details
                        elif pending:
                            pending_details = copy.deepcopy(details)
                            pending_details["state"] = "pending"
                            pending_details["reason"] = (
                                pending_details.get("reason")
                                or "Current readiness has not been verified; recheck readiness."
                            )
                            services[name] = pending_details
                        else:
                            services[name] = {
                                "state": "pending",
                                "reason": "Current readiness has not been verified; recheck readiness.",
                            }
                else:
                    services = {
                        name: {
                            "state": "pending",
                            "reason": "Current readiness has not been verified; recheck readiness.",
                        }
                        for name in context["expected_services"]
                    }
                current = {
                    "protocol": 1,
                    "startup_id": context["startup_id"],
                    "phase": context["phase"],
                    "checked_at": None,
                    **{
                        key: context[key]
                        for key in (
                            "expected_services",
                            "boot_expected_services",
                            "roster_verified",
                            "roster_sha256",
                        )
                    },
                    "state": current_readiness_state(
                        context["phase"],
                        [],
                        context["failures"],
                        {},
                        roster_verified=False,
                    ),
                }
            current["fresh"] = fresh
            subject = startup_history_subject(context, self.startup_recovery_generation)
            recheck = dict(self.startup_recheck)
            return {
                **{key: value for key, value in context.items() if key != "revision"},
                "terminal": context["phase"] in STARTUP_TERMINAL_PHASES,
                "services": services,
                "current_readiness": current,
                "startup_history_subject": subject,
                "startup_history_dismissible": bool(
                    context["phase"] == "degraded"
                    and subject
                    and fresh
                    and current.get("state") == "ready"
                    and recheck["state"] != "running"
                ),
                "recheck": recheck,
            }

    def _refresh_startup_readiness(self, *, force=False, blocking=False):
        if not self.startup_refresh_lock.acquire(blocking=blocking):
            return False
        try:
            with self.startup_lock:
                context = self._startup_context()
                checked_at = time.time()
                previous_readiness = copy.deepcopy(self.startup_current_readiness)
                previous_services = copy.deepcopy(self.startup_current_services)
                previous_context_current = snapshot_context_is_current(
                    previous_readiness, context, checked_at
                )
            if force and (
                context["phase"] not in {"ready", "degraded"} or self.shutting_down
            ):
                return False
            services, identities = {}, {}

            def probe(name):
                pid, _process = self._find_process_entry(name)
                before_created = None
                try:
                    if pid:
                        before_created = psutil.Process(pid).create_time()
                except (psutil.Error, OSError):
                    pass
                try:
                    if force:
                        details = dict(
                            self.get_service_readiness(name, force_probe=True)
                        )
                    else:
                        details = dict(self.get_service_readiness(name))
                except Exception as error:
                    self.logger.warning(
                        "Readiness probe failed safely for %s: %s",
                        name,
                        type(error).__name__,
                    )
                    details = {
                        "state": "failed",
                        "reason": "Application readiness could not be verified.",
                    }
                created = None
                try:
                    if pid and self._find_process_entry(name)[0] == pid:
                        after_created = psutil.Process(pid).create_time()
                        if (
                            before_created is not None
                            and before_created == after_created
                        ):
                            created = after_created
                except (psutil.Error, OSError):
                    pass
                return (
                    name,
                    details,
                    {
                        "state": details.get("state", "unknown"),
                        "pid": pid,
                        "process_created_at": created,
                        "checked_at": checked_at,
                    },
                )

            # One bounded, non-overlapping scan. Sequential native timeouts can
            # otherwise age the first result past the freshness limit before a
            # large stack finishes. Never move checked_at to the end of a scan.
            with ThreadPoolExecutor(
                max_workers=min(32, len(context["expected_services"]) or 1),
                thread_name_prefix="startup-readiness-probe",
            ) as executor:
                for name, details, identity in executor.map(
                    probe, context["expected_services"]
                ):
                    services[name] = details
                    identities[name] = identity
            # Keep confirmed results visible in a mixed scan. A pending probe
            # may retain only evidence for the same, still-running process.
            has_pending = any(
                isinstance(details.get("health_details"), dict)
                and details["health_details"].get("pending") is True
                for details in services.values()
            )
            published_services = dict(services)
            published_identities = dict(identities)
            if has_pending:
                previous_identities = (
                    previous_readiness.get("services")
                    if previous_context_current and isinstance(previous_readiness, dict)
                    else {}
                )
                if not isinstance(previous_identities, dict):
                    previous_identities = {}
                for name, details in services.items():
                    if not (
                        isinstance(details.get("health_details"), dict)
                        and details["health_details"].get("pending") is True
                    ):
                        continue
                    previous_identity = previous_identities.get(name)
                    if _same_process_instance(
                        previous_identity, identities.get(name), checked_at
                    ):
                        published_identities[name] = copy.deepcopy(previous_identity)
                        previous_details = previous_services.get(name)
                        if isinstance(previous_details, dict):
                            retained_details = copy.deepcopy(previous_details)
                            health_details = retained_details.get("health_details")
                            if not isinstance(health_details, dict):
                                health_details = {}
                            health_details["pending"] = True
                            retained_details["health_details"] = health_details
                            published_services[name] = retained_details
                    else:
                        # Without prior evidence for this exact process instance,
                        # keep the live pending row for display but omit its proof.
                        published_identities.pop(name, None)
            current = {
                "protocol": 1,
                "startup_id": context["startup_id"],
                "phase": context["phase"],
                "checked_at": checked_at,
                "expected_services": context["expected_services"],
                "boot_expected_services": context["boot_expected_services"],
                "roster_verified": context["roster_verified"],
                "roster_sha256": context["roster_sha256"],
                "history_sha256": startup_failure_fingerprint(context["failures"]),
                "services": published_identities,
                "state": current_readiness_state(
                    context["phase"],
                    context["expected_services"],
                    context["failures"],
                    published_identities,
                    boot_expected=context["boot_expected_services"],
                    roster_verified=context["roster_verified"],
                ),
            }
            if force and has_pending:
                # An explicit recheck must not reuse the proof it was asked to
                # replace. Background scans may retain fresh same-process proof;
                # the current-readiness calculator already returns unknown when
                # that background scan has no complete evidence to retain.
                current["state"] = "unknown"
            with self.startup_lock:
                if self._startup_context() != context or self.shutting_down:
                    return False
                previous = self.startup_current_readiness or {}
                if (previous.get("state") == "ready") != (current["state"] == "ready"):
                    self.startup_recovery_generation += 1
                self.startup_current_readiness = current
                self.startup_current_services = published_services
            self._write_startup_state()
            if force and has_pending:
                raise _StartupReadinessPending(
                    "A fresh application health probe is still running."
                )
            return True
        finally:
            self.startup_refresh_lock.release()

    def start_startup_readiness_monitor(self):
        """Refresh native recovery evidence even when no browser is open."""
        with self.startup_lock:
            if self.startup_monitor_thread is not None:
                return

            def monitor():
                while not self.startup_monitor_stop.wait(5):
                    if self.shutting_down:
                        return
                    if self.startup_phase not in {"ready", "degraded"}:
                        continue
                    try:
                        self._refresh_startup_readiness()
                    except Exception as error:
                        self.logger.warning(
                            "Current startup readiness could not be refreshed: %s",
                            type(error).__name__,
                        )

            self.startup_monitor_thread = threading.Thread(
                target=monitor, daemon=True, name="startup-readiness"
            )
            self.startup_monitor_thread.start()

    def recheck_startup_readiness(self, expected_startup_id):
        with self.startup_lock:
            if expected_startup_id != self.startup_id:
                raise ValueError("Startup changed; refresh before rechecking.")
            if self.startup_phase not in {"ready", "degraded"} or self.shutting_down:
                raise ValueError(
                    "Readiness rechecks are unavailable in this lifecycle state."
                )
            if self.startup_recheck["state"] == "running":
                return self._startup_status_view()
            request_id = new_startup_id()
            self.startup_recheck = {
                "id": request_id,
                "state": "running",
                "started_at": time.time(),
                "completed_at": None,
                "error": None,
            }

        def run():
            error = None
            try:
                if not self._refresh_startup_readiness(force=True, blocking=True):
                    error = (
                        "Startup changed during readiness checks. Refresh and recheck."
                    )
            except _StartupReadinessPending:
                error = "A fresh health probe is still running; retry the readiness check shortly."
            except Exception:
                error = "Readiness checks could not complete. Refresh and retry."
            with self.startup_lock:
                if self.startup_recheck["id"] != request_id:
                    return
                if (
                    self.startup_id != expected_startup_id
                    or self.startup_phase not in {"ready", "degraded"}
                    or self.shutting_down
                ):
                    error = (
                        "Startup changed during readiness checks. Refresh and recheck."
                    )
                self.startup_recheck.update(
                    state="error" if error else "complete",
                    completed_at=time.time(),
                    error=error,
                )

        try:
            threading.Thread(
                target=run, daemon=True, name="startup-readiness-recheck"
            ).start()
        except RuntimeError:
            with self.startup_lock:
                if self.startup_recheck["id"] == request_id:
                    self.startup_recheck.update(
                        state="error",
                        completed_at=time.time(),
                        error="Readiness checks could not start. Retry when resources are available.",
                    )
        return self._startup_status_view()

    def _find_process_entry(self, process_name):
        target = self._normalize_process_name(process_name)
        with self.process_registry_lock:
            for pid, info in list(self.processes.items()):
                if self._normalize_process_name(info.get("name")) == target:
                    return pid, info.get("process_obj")
            external_snapshot = list(self.external_processes.items())
        for name, pid in external_snapshot:
            if self._normalize_process_name(name) == target:
                return pid, None
        return None, None

    def get_service_readiness(self, process_name, force_probe=False):
        pid, process = self._find_process_entry(process_name)
        if not pid:
            with self.startup_lock:
                reason = self.startup_failures.get(process_name)
            if reason:
                return {"state": "failed", "reason": reason}
            return {"state": "pending", "reason": "Process has not started."}
        if process is not None and process.poll() is not None:
            return {"state": "failed", "reason": "Process exited during startup."}
        health = self.get_process_health(process_name, pid, force_probe=force_probe)
        current_pid, current_process = self._find_process_entry(process_name)
        if current_pid != pid or current_process is not process:
            return {
                "state": "starting",
                "reason": "Managed process changed during its readiness probe.",
                "health_details": {"probe": "process", "pending": True},
            }
        health_status = health["status"]
        key, config = self._get_silo_context(process_name)
        if key == "silo":
            from utils.silo_lifecycle import mark_silo_healthy, read_silo_receipt

            try:
                receipt = read_silo_receipt(config)
                if receipt.get("status") == "recovery_required":
                    return {
                        "state": "failed",
                        "reason": "Silo startup requires manual database/runtime recovery; review its retained receipt.",
                    }
                if health_status in {"healthy", "degraded"} and health.get(
                    "healthy", True
                ):
                    mark_silo_healthy(config)
                    with self.auto_restart_lock:
                        state = self._get_restart_state(process_name)
                        state["ready_at"] = state.get("ready_at") or time.time()
                        state["readiness_state"] = "ready"
            except (OSError, ValueError):
                return {
                    "state": "failed",
                    "reason": "Silo recovery state could not be verified.",
                }
        return {
            "state": (
                "ready"
                if health_status in {"healthy", "degraded"}
                and health.get("healthy", True)
                else "starting"
            ),
            "reason": health["reason"],
            "health_status": health_status,
            "health_details": health.get("details"),
        }

    def is_service_ready_for_monitoring(self, process_name):
        normalized_name = self._normalize_process_name(process_name)
        with self.startup_lock:
            startup_complete = self.startup_phase in STARTUP_TERMINAL_PHASES
            is_expected = any(
                self._normalize_process_name(expected) == normalized_name
                for expected in self._startup_context()["expected_services"]
            )
        if startup_complete and not is_expected:
            return True
        return self.get_service_readiness(process_name).get("state") == "ready"

    def wait_for_startup_readiness(
        self, timeout_seconds=300, poll_interval_seconds=5, stabilization_seconds=15
    ):
        deadline = time.monotonic() + max(0, float(timeout_seconds))
        stable_since = None
        last_pending = {}
        while not self.shutting_down:
            status = self.get_startup_status()
            launch_failures = {
                name: reason
                for name, reason in status["failures"].items()
                if status["services"].get(name, {}).get("state") != "ready"
            }
            last_pending = {
                name: details.get("reason") or details.get("state")
                for name, details in status["services"].items()
                if details.get("state") != "ready" and name not in launch_failures
            }
            for name, details in status["services"].items():
                health_details = details.get("health_details")
                if (
                    isinstance(health_details, dict)
                    and health_details.get("pending") is True
                ):
                    last_pending[name] = details.get("reason") or (
                        "Current application health probe is still running."
                    )
            current_readiness = status.get("current_readiness")
            if (
                isinstance(current_readiness, dict)
                and current_readiness.get("state") == "unknown"
                and not last_pending
            ):
                last_pending[STARTUP_READINESS_FAILURE_KEY] = (
                    STARTUP_READINESS_UNVERIFIED_REASON
                )
            if not last_pending:
                stable_since = stable_since or time.monotonic()
                if time.monotonic() - stable_since >= max(
                    0, float(stabilization_seconds)
                ):
                    return launch_failures
            else:
                stable_since = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {**launch_failures, **last_pending}
            time.sleep(min(max(0.1, float(poll_interval_seconds)), remaining))
        return {"DUMB": "Shutdown requested before startup readiness completed."}

    def _get_thread_state(self):
        state = getattr(self._thread_state, "state", None)
        if state is None:
            state = {
                "has_result": False,
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "prefix": None,
            }
            self._thread_state.state = state
        return state

    def _prefixed_name(self, process_name: str) -> str:
        prefix = self._get_thread_state().get("prefix")
        if prefix:
            return f"{prefix}:{process_name}"
        return process_name

    @contextmanager
    def process_context(self, prefix: str):
        state = self._get_thread_state()
        previous = state.get("prefix")
        state["prefix"] = prefix
        try:
            yield
        finally:
            state["prefix"] = previous

    @property
    def returncode(self):
        state = self._get_thread_state()
        if state.get("has_result"):
            return state.get("returncode")
        return self._global_returncode

    @returncode.setter
    def returncode(self, value):
        state = self._get_thread_state()
        state["has_result"] = True
        state["returncode"] = value
        self._global_returncode = value

    @property
    def stdout(self):
        state = self._get_thread_state()
        if state.get("has_result"):
            return state.get("stdout")
        return self._global_stdout

    @stdout.setter
    def stdout(self, value):
        state = self._get_thread_state()
        state["has_result"] = True
        state["stdout"] = value
        self._global_stdout = value

    @property
    def stderr(self):
        state = self._get_thread_state()
        if state.get("has_result"):
            return state.get("stderr")
        return self._global_stderr

    @stderr.setter
    def stderr(self, value):
        state = self._get_thread_state()
        state["has_result"] = True
        state["stderr"] = value
        self._global_stderr = value

    def _update_running_processes_file(self):
        with self.process_registry_lock:
            running_processes = {
                process_info["name"]: pid
                for pid, process_info in self.processes.items()
            }
            if self.external_processes:
                running_processes.update(self.external_processes)
        file_path = "/healthcheck/running_processes.json"

        try:
            _atomic_write_running_processes_file(file_path, running_processes)
        except Exception as e:
            self.logger.error(f"Failed to write running processes file: {e}")

    def register_external_process(self, process_name, pid):
        if not process_name or not pid:
            return
        with self.process_registry_lock:
            self.external_processes[process_name] = pid
        self._update_running_processes_file()

    def unregister_external_process(self, process_name):
        with self.process_registry_lock:
            removed = self.external_processes.pop(process_name, None) is not None
        if removed:
            self._update_running_processes_file()

    def _reconcile_cli_battery_runtime(self, cli_config):
        battery = CONFIG_MANAGER.get("cli_battery", {}) or {}
        if not cli_battery_is_managed(cli_config, battery):
            return True, None
        topology = cli_battery_topology(cli_config)
        battery_name = battery.get("process_name") or "CLI Battery"
        with self.process_registry_lock:
            running = self._prefixed_name(battery_name) in self.process_names
        if topology == "embedded":
            if running:
                self.stop_process(battery_name)
                if self._prefixed_name(battery_name) in self.process_names:
                    return (
                        False,
                        "The legacy CLI Battery process could not be stopped before launching embedded Battery.",
                    )
            return True, None
        if topology == "standalone" and battery.get("enabled") and not running:
            return self.start_process(battery_name)
        return True, None

    @track_start
    def start_process(
        self,
        process_name,
        config_dir=None,
        command=None,
        instance_name=None,
        suppress_logging=False,
        env=None,
        prepared_only=False,
    ):
        """Admit and serialize a managed process start for its service."""
        internal_name = self._prefixed_name(process_name)
        transition_lock = self._restart_transition_lock_for(internal_name)
        # Serialize starts with restart decisions from preflight through registry
        # insertion. Restart workers re-enter this lock in the same thread.
        with transition_lock:
            with self._service_lifecycle_lock:
                if self._service_reset_in_progress:
                    return (
                        False,
                        "A service removal is cleaning managed files; process starts are temporarily blocked.",
                    )
                self._service_start_inflight += 1
            with self._service_start_attempt_condition:
                self._service_start_attempts[internal_name] = (
                    self._service_start_attempts.get(internal_name, 0) + 1
                )
            try:
                return self._start_process_with_admission(
                    process_name,
                    config_dir=config_dir,
                    command=command,
                    instance_name=instance_name,
                    suppress_logging=suppress_logging,
                    env=env,
                    prepared_only=prepared_only,
                )
            finally:
                with self._service_start_attempt_condition:
                    remaining = self._service_start_attempts.get(internal_name, 0) - 1
                    if remaining > 0:
                        self._service_start_attempts[internal_name] = remaining
                    else:
                        self._service_start_attempts.pop(internal_name, None)
                    self._service_start_attempt_condition.notify_all()
                with self._service_lifecycle_lock:
                    self._service_start_inflight -= 1

    @contextmanager
    def service_start_guard(self, process_name):
        """Reserve service startup before setup/update work can touch its files."""
        with self._service_lifecycle_lock:
            if self._service_reset_in_progress:
                raise ServiceLifecycleBusy(
                    "A service reset or removal is in progress; service startup is temporarily blocked."
                )
            self._service_start_inflight += 1
        try:
            yield
        finally:
            with self._service_lifecycle_lock:
                self._service_start_inflight -= 1

    @contextmanager
    def service_reset_guard(self, process_name, *, require_siblings_stopped=True):
        """Block starts while resetting service state, optionally excluding siblings."""
        internal_name = self._prefixed_name(process_name)
        with self._service_lifecycle_lock:
            if self._service_reset_in_progress:
                raise ServiceLifecycleBusy(
                    "Another service reset or removal is already in progress."
                )
            if self._service_start_inflight:
                raise ServiceLifecycleBusy(
                    "A DUMB-managed process is still starting. Wait for it to finish and retry the service reset."
                )

            active_siblings = []
            user_id = None
            if require_siblings_stopped:
                try:
                    with self.process_registry_lock:
                        process_details = {
                            details.get("internal_name"): details.get("name")
                            for details in self.processes.values()
                            if isinstance(details, dict)
                        }
                        process_snapshot = list(self.process_names.items())
                        external_snapshot = list(self.external_processes.items())
                except RuntimeError as error:
                    raise ServiceLifecycleBusy(
                        "DUMB's process roster changed during service removal; retry after it settles."
                    ) from error
                for name, process in process_snapshot:
                    process_name_from_details = process_details.get(name)
                    if (
                        name == internal_name
                        or process_name_from_details == process_name
                    ):
                        continue
                    try:
                        running = process.poll() is None
                    except Exception:
                        running = True
                    if running:
                        active_siblings.append(process_name_from_details or name)

                user_id = CONFIG_MANAGER.get("puid")
                for name, pid in external_snapshot:
                    if name == process_name:
                        continue
                    try:
                        external_pid = int(pid)
                    except (TypeError, ValueError, OverflowError):
                        active_siblings.append(name)
                        continue
                    if external_pid == os.getpid():
                        continue
                    try:
                        external_process = psutil.Process(external_pid)
                        external_user_id = external_process.uids().effective
                    except psutil.NoSuchProcess:
                        continue
                    except (psutil.AccessDenied, AttributeError, OSError, ValueError):
                        active_siblings.append(name)
                        continue
                    if external_user_id == user_id:
                        active_siblings.append(name)

            if active_siblings:
                names = ", ".join(sorted(set(map(str, active_siblings))))
                raise ServiceLifecycleBusy(
                    "Stop the other DUMB-managed processes before removing this service; "
                    f"they share PUID {user_id}: {names}."
                )
            self._service_reset_in_progress = True

        try:
            yield
        finally:
            with self._service_lifecycle_lock:
                self._service_reset_in_progress = False

    def _start_process_with_admission(
        self,
        process_name,
        config_dir=None,
        command=None,
        instance_name=None,
        suppress_logging=False,
        env=None,
        prepared_only=False,
    ):
        """Start a process after a short migration-admission check.

        The owning API/update/startup operation keeps its external-mutation
        reservation for the complete lifecycle. Holding the shared RLock while
        this method waits for mounts or URLs would deadlock the provider process
        that must satisfy that dependency.
        """

        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            infinidysk_recovery_blocks_service,
        )

        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            try:
                service_key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            except Exception:
                service_key = None
            if service_key:
                if service_key == "cli_battery":
                    cli_config = CONFIG_MANAGER.get("cli_debrid", {}) or {}
                    battery = CONFIG_MANAGER.get("cli_battery", {}) or {}
                    if cli_battery_is_managed(cli_config, battery):
                        topology = cli_battery_topology(cli_config)
                        if topology != "standalone":
                            reason = (
                                "CLI Battery is embedded in the installed CLI Debrid; no standalone process is needed."
                                if topology == "embedded"
                                else "CLI Battery standalone entrypoint is missing and the installed CLI Debrid embedded contract could not be verified; install or repair CLI Debrid first."
                            )
                            return False, reason
                blocker = infinidysk_recovery_blocks_service(service_key, process_name)
                if blocker:
                    self.logger.warning(
                        "Start blocked for %s while migration recovery is pending.",
                        process_name,
                    )
                    return False, blocker
        if prepared_only:
            return self._start_process_admitted(
                process_name,
                config_dir=config_dir,
                command=command,
                instance_name=instance_name,
                suppress_logging=suppress_logging,
                env=env,
                prepared_only=True,
            )
        return self._start_process_admitted(
            process_name,
            config_dir=config_dir,
            command=command,
            instance_name=instance_name,
            suppress_logging=suppress_logging,
            env=env,
        )

    def start_prepared_process(self, process_name):
        """Start reviewed installed configuration without running installers.

        Recovery owners validate the exact saved target/scope before this call.
        Normal admission, configured dependency waits and process launch checks
        still apply; absent installed artifacts fail instead of being rebuilt.
        """
        return self.start_process(process_name, prepared_only=True)

    def _start_process_admitted(
        self,
        process_name,
        config_dir=None,
        command=None,
        instance_name=None,
        suppress_logging=False,
        env=None,
        prepared_only=False,
    ):
        requested_env = dict(env) if isinstance(env, dict) else None
        internal_name = self._prefixed_name(process_name)
        self._set_restart_disabled(internal_name, False)
        self._forget_readiness_stopped(process_name)
        self._reset_healthcheck_state(internal_name)
        skip_setup = {"pgAgent"}
        key = None
        config_for_wait = None
        native_child = None

        if prepared_only or process_name in skip_setup:
            self.logger.info(
                f"{process_name} does not require setup. Skipping setup..."
            )
        else:
            key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
            if not key:
                self.logger.debug(
                    f"Failed to locate key for {process_name}. Assuming no setup required."
                )
            else:
                with self.setup_tracker_lock:
                    needs_setup = process_name not in self.setup_tracker
                    tracker_snapshot = set(self.setup_tracker)
                if needs_setup:
                    self.logger.debug(f"Pre Setup tracker: {tracker_snapshot}")
                    self.logger.info(f"{process_name} needs setup. Running setup...")
                    from utils.setup import setup_project, configure_project

                    if self.preinstall_complete:
                        success, error = configure_project(self, process_name)
                        if not success:
                            self.logger.warning(
                                "Configure-only setup failed for %s (%s). Falling back to full setup.",
                                process_name,
                                error,
                            )
                            success, error = setup_project(self, process_name)
                    else:
                        success, error = setup_project(self, process_name)
                    if not success:
                        notify_event(
                            "service.start.failed",
                            "critical",
                            f"Failed to start {process_name}",
                            f"DUMB could not complete service setup: {redact_sensitive_log_data(str(error))}",
                            service_name=process_name,
                        )
                        return False, f"Failed to set up {process_name}: {error}"

        try:
            with self.process_registry_lock:
                already_running = internal_name in self.process_names
            if already_running:
                self.logger.info(f"{process_name} is already running. Skipping...")
                return True, None

            group_id = CONFIG_MANAGER.get("pgid")
            user_id = CONFIG_MANAGER.get("puid")

            if not config_dir or not command or len(command) == 0:
                self.logger.debug(
                    f"Configuration directory or command not provided for {process_name}. Attempting to load from config..."
                )
                key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                config_for_wait = config
                if key in {"postgres", "pgadmin"}:
                    # Initial setup supplies a prepared command explicitly.
                    # Later name-only starts resolve the saved managed template,
                    # while retaining any explicit command or working directory.
                    command = command or config.get("command")
                    config_dir = config_dir or config.get("config_dir")
                else:
                    command = config.get("command", command)
                    config_dir = config.get("config_dir", config_dir)
                self.logger.debug(f"Command for {process_name}: {command}")
                suppress_logging = config.get("suppress_logging", suppress_logging)
                env = {**(config.get("env", {}) or {}), **(env or {})}

            if config_for_wait is None:
                key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
                config_for_wait = CONFIG_MANAGER.get_instance(instance_name, key)

            if key == "kometa":
                from utils.kometa_settings import kometa_launch_command

                command = kometa_launch_command(command, config_for_wait)

            elif key == "postgres":
                from utils.postgres_launch import postgres_launch_command

                command = postgres_launch_command(
                    command, config_dir, config_for_wait.get("config_file")
                )

            elif key == "pgadmin":
                from utils.pgadmin_launch import pgadmin_launch_command

                command = pgadmin_launch_command(command)

            if key == "rclone" and suppress_rclone(
                (CONFIG_MANAGER.get("infinidysk") or {}), config_for_wait
            ):
                return (
                    False,
                    "Associated rclone is inactive while InfiniDysk uses native FUSE",
                )

            if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config_for_wait):
                success, error = infinidysk_v2_runtime.prepare_v2_launch(
                    config_for_wait,
                    user_id,
                    group_id,
                    data_root=(CONFIG_MANAGER.get("data_root") or "/data"),
                    rclone_instances=(CONFIG_MANAGER.get("rclone") or {}).get(
                        "instances", {}
                    ),
                    recover_stale_mount=True,
                    logger=self.logger,
                )
                if not success:
                    return False, error
                command = [
                    str(
                        infinidysk_v2_runtime.runtime_dir(config_for_wait)
                        / "infinidysk"
                    )
                ]
                config_dir = infinidysk_v2_runtime.resolve_v2_data_dir(
                    config_for_wait, (CONFIG_MANAGER.get("data_root") or "/data")
                )

            if key == "whisparr":
                from utils.whisparr_settings import validate_whisparr_runtime

                # Setup can replace the managed command while the caller still
                # holds its old value. Validate and launch the prepared runtime.
                command = config_for_wait.get("command") or command
                config_dir = config_for_wait.get("config_dir") or config_dir
                validate_whisparr_runtime(
                    config_for_wait, command[0] if command else None
                )

            if config_for_wait:
                if config_for_wait.get("wait_for_dir"):
                    dependency_dir = config_for_wait["wait_for_dir"]
                    sleep_s = 10
                    while not os.path.exists(dependency_dir):
                        if self.shutting_down:
                            self.logger.info(
                                "Shutdown requested; skipping wait for directory %s.",
                                dependency_dir,
                            )
                            return False, "Shutdown requested"
                        self.logger.info(
                            "Waiting for directory %s to become available...",
                            dependency_dir,
                        )
                        time.sleep(sleep_s)
                        sleep_s = min(60, int(sleep_s * 1.5))

                wait_mounts = config_for_wait.get("wait_for_mounts") or []
                if wait_mounts:
                    sleep_s = 10
                    while True:
                        if self.shutting_down:
                            self.logger.info(
                                "Shutdown requested; skipping wait for mounts."
                            )
                            return False, "Shutdown requested"
                        missing = [
                            mount_path
                            for mount_path in wait_mounts
                            if not os.path.ismount(mount_path)
                        ]
                        from utils.infinidysk_v2_topology import delivery_mount_ready

                        native = CONFIG_MANAGER.get("infinidysk") or {}
                        native_path = os.path.normpath(
                            native.get("mount_path") or "/mnt/debrid/infinidysk"
                        )
                        if infinidysk_v2_runtime.is_v2(native) and any(
                            os.path.normpath(path) == native_path
                            for path in wait_mounts
                        ):
                            if not delivery_mount_ready(
                                native,
                                (CONFIG_MANAGER.get("rclone") or {}).get(
                                    "instances", {}
                                ),
                            ):
                                missing = sorted(set(missing) | {native_path})
                        if not missing:
                            break
                        self.logger.info(
                            "Waiting for mounts to become available: %s",
                            ", ".join(missing),
                        )
                        time.sleep(sleep_s)
                        sleep_s = min(60, int(sleep_s * 1.5))

                wait_tcp_entries = config_for_wait.get("wait_for_tcp") or []
                if wait_tcp_entries:
                    if isinstance(wait_tcp_entries, dict):
                        wait_tcp_entries = [wait_tcp_entries]
                    sleep_s = 2
                    while True:
                        if self.shutting_down:
                            self.logger.info(
                                "Shutdown requested; skipping wait for TCP dependencies."
                            )
                            return False, "Shutdown requested"
                        missing = []
                        for entry in wait_tcp_entries:
                            if not isinstance(entry, dict):
                                continue
                            host = str(entry.get("host") or "127.0.0.1")
                            try:
                                port = int(entry.get("port"))
                            except (TypeError, ValueError):
                                continue
                            label = entry.get("name") or f"{host}:{port}"
                            timeout = float(entry.get("timeout", 2) or 2)
                            try:
                                with socket.create_connection(
                                    (host, port), timeout=timeout
                                ):
                                    continue
                            except OSError as exc:
                                missing.append(f"{label} ({host}:{port}: {exc})")
                        if not missing:
                            break
                        self.logger.info(
                            "Waiting for TCP dependencies before starting %s: %s",
                            process_name,
                            "; ".join(missing),
                        )
                        time.sleep(sleep_s)
                        sleep_s = min(30, int(sleep_s * 1.5) or 2)

                wait_urls = config_for_wait.get("wait_for_url") or []
                if key == "prowlarr":
                    wait_urls = effective_prowlarr_waits(wait_urls, CONFIG_MANAGER.get)
                if wait_urls:
                    url_list = [
                        entry.get("url")
                        for entry in wait_urls
                        if isinstance(entry, dict) and entry.get("url")
                    ]
                    if url_list:
                        self.logger.info(
                            "Waiting for URLs to become available before starting %s: %s",
                            process_name,
                            ", ".join(url_list),
                        )
                    result, error = wait_for_urls(
                        wait_urls,
                        process_name,
                        self.logger,
                        lambda: self.shutting_down,
                        dependency_failure=self.failed_url_dependency,
                    )
                    if not result:
                        return False, error

            clyde_supervised = False
            if key == "cli_debrid" and isinstance(config_for_wait, dict):
                launch_config = {
                    **config_for_wait,
                    "config_dir": config_dir,
                    "env": {**(config_for_wait.get("env") or {}), **(env or {})},
                }
                success, error = prepare_cli_debrid_runtime(
                    launch_config,
                    CONFIG_MANAGER.get("data_root") or "/data",
                    user_id,
                    group_id,
                )
                if not success:
                    return False, error
                if not prepared_only:
                    success, error = self._reconcile_cli_battery_runtime(launch_config)
                    if not success:
                        return False, error

            process_description = process_name
            self.logger.info(f"Starting {process_description} process")

            if isinstance(command, str):
                command = shlex.split(command)

            if key or instance_name:
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if key == "zurg":
                    config.get("log_level", "INFO")
                    config_env = config.get("env", None)
                    if config_env is None:
                        config_env = {"LOG_LEVEL": config.get("log_level", "INFO")}
                else:
                    config_env = config.get("env", None)
                env = (
                    config_env
                    if requested_env is None
                    else {**(config_env or {}), **requested_env}
                )
                if key == "navidrome":
                    from utils.navidrome_settings import (
                        navidrome_process_environment,
                        remove_public_navidrome_key,
                    )

                    if remove_public_navidrome_key(config):
                        CONFIG_MANAGER.save_config(
                            config.get("process_name") or process_name
                        )

                    env = navidrome_process_environment(
                        env, config.get("config_dir") or "/config/navidrome"
                    )
                if key == "emby":
                    try:
                        from utils.emby_settings import patch_emby_config

                        patch_emby_config(config.get("port"))
                    except Exception as e:
                        self.logger.warning(
                            f"Failed to patch Emby system.xml port: {e}"
                        )
                if key == "jellyfin":
                    try:
                        from utils.jellyfin_settings import patch_jellyfin_config

                        patch_jellyfin_config(config.get("port"))
                    except Exception as e:
                        self.logger.warning(
                            f"Failed to patch Jellyfin system.xml port: {e}"
                        )

            if key == "silo" and isinstance(config_for_wait, dict):
                from utils.silo_settings import prepare_silo_configuration
                from utils.silo_lifecycle import assert_silo_launch_allowed

                try:
                    assert_silo_launch_allowed(config_for_wait)
                    launch = prepare_silo_configuration(
                        config_for_wait, CONFIG_MANAGER.config
                    )
                    command, env = launch["command"], launch["env"]
                    config_dir = launch["config_dir"]
                except (OSError, ValueError) as error:
                    return False, f"Silo launch preparation failed: {error}"

            if key == "cli_debrid" and isinstance(config_for_wait, dict):
                from utils.clyde_runtime import prepare_clyde_launch

                try:
                    command, clyde_env = prepare_clyde_launch(
                        {
                            **config_for_wait,
                            "config_dir": config_dir,
                            "command": command,
                            "env": env or {},
                        },
                        CONFIG_MANAGER.get("data_root") or "/data",
                        user_id,
                        group_id,
                    )
                    env = {**(env or {}), **clyde_env}
                    clyde_supervised = bool(clyde_env)
                except (OSError, ValueError) as error:
                    return False, f"Clyde launch preparation failed: {error}"

            if (
                key == "infinidysk"
                and isinstance(config_for_wait, dict)
                and not infinidysk_v2_runtime.is_v2(config_for_wait)
            ):
                from utils.service_postgres import (
                    infinidysk_postgres_runtime_floor,
                    service_postgres_enabled,
                    validate_infinidysk_postgres_fresh_install,
                    validate_infinidysk_postgres_installed_version,
                    validate_infinidysk_postgres_source_selection,
                )

                persisted_config = (
                    config if isinstance(config, dict) else config_for_wait
                )
                launch_config = dict(persisted_config)
                launch_env = dict(env or {})
                launch_config.update(
                    {
                        "command": list(command),
                        "config_dir": config_dir,
                        "env": launch_env,
                    }
                )
                provider = (
                    str(launch_env.get("DATABASE_PROVIDER") or "").strip().lower()
                )
                postgres_selected = service_postgres_enabled(
                    launch_config
                ) or provider in {
                    "postgres",
                    "postgresql",
                }
                if postgres_selected:
                    minimum_commit = infinidysk_postgres_runtime_floor(launch_config)
                    if minimum_commit:
                        source_safe, source_error = (
                            validate_infinidysk_postgres_source_selection(
                                launch_config,
                                minimum_commit=minimum_commit,
                            )
                        )
                    else:
                        source_safe, source_error = (
                            validate_infinidysk_postgres_source_selection(launch_config)
                        )
                    if not source_safe:
                        return False, source_error
                    installed_config_dir = (
                        launch_config.get("config_dir") or "/infinidysk"
                    )
                    if minimum_commit:
                        runtime_safe, runtime_error = (
                            validate_infinidysk_postgres_installed_version(
                                installed_config_dir,
                                minimum_commit=minimum_commit,
                            )
                        )
                    else:
                        runtime_safe, runtime_error = (
                            validate_infinidysk_postgres_installed_version(
                                installed_config_dir
                            )
                        )
                    if not runtime_safe:
                        return False, runtime_error
                    postgres_config = CONFIG_MANAGER.get("postgres", {}) or {}
                    effective_config_path = (
                        launch_env.get("CONFIG_PATH")
                        or launch_config.get("config_dir")
                        or "/infinidysk"
                    )
                    binding_safe, binding_error = (
                        validate_infinidysk_postgres_fresh_install(
                            effective_config_path,
                            True,
                            service=launch_config,
                            postgres_config=postgres_config,
                        )
                    )
                    if not binding_safe:
                        return False, binding_error

            process_env = os.environ.copy()
            if env is not None:
                process_env.update(env)
            if key == "silo":
                # The native target is the prepared DUMB configuration. Inherited
                # container settings must not select a different database/key.
                for name in list(process_env):
                    if name.startswith(("SILO_", "USERDB_")) or name in {
                        "DATABASE_URL",
                        "DATABASE_URL_FILE",
                        "SECRET_KEY",
                        "SECRET_KEY_FILE",
                        "MODE",
                        "PORT",
                        "JF_PORT",
                        "ABS_PORT",
                        "POSTGRES_TUNE",
                    }:
                        process_env.pop(name, None)
                process_env.update(env or {})
            if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config_for_wait):
                for name in list(process_env):
                    if name.startswith(("INFINIDYSK_", "NZBDAV_CONFIG__")) or name in {
                        "CONFIG_PATH",
                        "DATABASE_PROVIDER",
                        "DATABASE_CONNECTION_STRING",
                    }:
                        process_env.pop(name, None)
                process_env.update(
                    infinidysk_v2_runtime.build_v2_environment(
                        config_for_wait,
                        (CONFIG_MANAGER.get("data_root") or "/data"),
                        user_id,
                        group_id,
                    )
                )

            if key == "aiostreams":
                success, error = check_managed_aiostreams_database(
                    process_env.get("DATABASE_URI"),
                    CONFIG_MANAGER.get("postgres", {}),
                    lambda: self.shutting_down,
                )
                if not success:
                    return False, error

            rclone_instances = CONFIG_MANAGER.get("rclone", {}).get("instances", {})
            enabled_rclone_processes = [
                config.get("process_name")
                for config in rclone_instances.values()
                if config.get("enabled", False)
            ]

            process_static_list = [
                "poetry_install",
                "poetry_update_plexapi",
                "install_poetry",
                "poetry_env_setup",
                "corepack_prepare",
                "PostgreSQL_init",
                "pnpm_install",
                "pnpm_build",
                "pnpm_build_server",
                "profilarr_deno_install",
                "profilarr_v2_build",
                "profilarr_v2_compile",
                "bun_install_runtime",
                "bun_install",
                "bun_build",
                "bun_migrate",
                "python_env_setup",
                "clyde_supervisor_setup",
                "clyde_engine_build",
                "clyde_dependency_repair",
                "clyde_lxml_setup",
                "install_requirements",
                "setup_env_and_install",
                "dotnet_env_restore",
                "dotnet_publish",
                "dotnet_arr_restore",
                "dotnet_arr_publish",
                "go_build",
                "maintainerr_yarn_install",
                "maintainerr_yarn_build",
                "maintainerr_yarn_focus",
                "maintainerr_yarn_rebuild_canvas",
                "Plex DBRepair",
                "dbrepair",
            ]

            if enabled_rclone_processes:
                process_static_list.extend(enabled_rclone_processes)

            skip_preexec = process_name in process_static_list

            enable_subprocess_logging = not suppress_logging
            stdout_target = subprocess.PIPE
            stderr_target = subprocess.PIPE

            subprocess_file_logger = None
            subprocess_access_logger = None
            log_to_main = True
            if key in {
                "infinidysk",
                "zilean",
                "rclone",
                "traefik",
                "dumb_frontend",
                "riven_backend",
                "riven_frontend",
                "phalanx_db",
                "postgres",
                "profilarr",
                "pulsarr",
                "maintainerr",
                "aiostreams",
                "audiobookshelf",
                "cleanuparr",
                "silo",
                "mediastorm",
                "altmount",
                "traefik_proxy_admin",
                "authelia",
                "cloudflared",
            }:
                log_file = config.get("log_file")
                if log_file:
                    subprocess_file_logger = get_subprocess_file_logger(
                        log_file,
                        log_level=config.get("log_level", "INFO"),
                        log_name=f"{process_name}-subprocess",
                    )
                    if suppress_logging:
                        enable_subprocess_logging = True
                        log_to_main = False
                if key == "traefik":
                    access_log_file = config.get("access_log_file")
                    if access_log_file:
                        subprocess_access_logger = get_subprocess_access_logger(
                            access_log_file,
                            log_name=f"{process_name}-access",
                        )
                        if suppress_logging:
                            enable_subprocess_logging = True
                            log_to_main = False
                if (
                    subprocess_file_logger
                    and key == "rclone"
                    and isinstance(command, list)
                ):
                    filtered_command = []
                    skip_next = False
                    for part in command:
                        if skip_next:
                            skip_next = False
                            continue
                        if part == "--log-file":
                            skip_next = True
                            continue
                        if part.startswith("--log-file="):
                            continue
                        filtered_command.append(part)
                    command = filtered_command
            if not enable_subprocess_logging:
                stdout_target = subprocess.DEVNULL
                stderr_target = subprocess.DEVNULL

            popen_options = {
                "stdout": stdout_target,
                "stderr": stderr_target,
                "start_new_session": True,
                "cwd": config_dir,
                "universal_newlines": True,
                "bufsize": 1,
                **({} if skip_preexec else _process_identity(user_id, group_id)),
                "env": process_env,
            }
            if key == "cleanuparr":
                # Native ASP.NET content is immutable; mutable state uses its env path.
                popen_options["cwd"] = config_for_wait.get("runtime_dir")
            if clyde_supervised:
                from utils.clyde_pipes import clyde_popen

                process = clyde_popen(
                    command,
                    capture_uid=user_id,
                    capture_gid=group_id,
                    **popen_options,
                )
            else:
                if key == "silo":
                    from utils.silo_lifecycle import begin_silo_start

                    begin_silo_start(config_for_wait)
                process = subprocess.Popen(command, **popen_options)

            if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config_for_wait):
                native_child = process

            success, error = self._check_immediate_exit_and_log(
                process,
                process_name,
                require_running=bool(key),
            )
            if not success:
                notify_event(
                    "service.start.failed",
                    "critical",
                    f"{process_name} exited during startup",
                    error
                    or "The service exited before its startup grace period completed.",
                    service_name=process_name,
                )
                return False, error

            if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config_for_wait):
                from utils.infinidysk_v2_proxy import start_compatibility_proxy

                previous = self._native_compatibility_proxies.pop(internal_name, None)
                if previous is not None:
                    previous.close()
                try:
                    proxy = start_compatibility_proxy(config_for_wait, process)
                except (OSError, ValueError):
                    self._signal_process_group(process, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._signal_process_group(process, signal.SIGKILL)
                        process.wait(timeout=5)
                    return (
                        False,
                        "Could not bind the retained InfiniDysk backend compatibility listener",
                    )
                if proxy is not None:
                    self._native_compatibility_proxies[internal_name] = proxy

            # Do not start competing pipe readers until the immediate-exit
            # check has had a chance to capture short-lived helper failures.
            # Starting these threads first can consume compiler stderr before
            # _check_immediate_exit_and_log reads it, leaving setup callers
            # with an empty error message.
            if enable_subprocess_logging:
                subprocess_logger = SubprocessLogger(
                    self.logger,
                    f"{process_description}",
                    file_logger=subprocess_file_logger,
                    access_logger=subprocess_access_logger,
                    log_to_main=log_to_main,
                    service_key=key,
                )
                subprocess_logger.start_logging_stdout(process)
                subprocess_logger.start_monitoring_stderr(
                    process, instance_name, process_name
                )
                with self.process_registry_lock:
                    self.subprocess_loggers[process] = subprocess_logger

            self.logger.info(f"{process_name} process started with PID: {process.pid}")

            if (
                isinstance(command, list)
                and command
                and "plexmediaserver" in command[0]
            ):
                self.logger.info(
                    "If you see 'Critical: libusb_init failed' in the logs, "
                    "it is a known issue with Plex and can be ignored."
                )

            with self.process_registry_lock:
                self.processes[process.pid] = {
                    "name": process_name,
                    "internal_name": internal_name,
                    "description": process_description,
                    "process_obj": process,
                    "start_time": time.time(),
                    # Only configured, long-running DUMB services should generate
                    # unexpected-stop notifications and Auto-restart handling.
                    # Setup/build helpers use the same process runner but are
                    # intentionally short-lived and are awaited by their caller.
                    "managed_service": bool(key),
                }
                self.process_names[internal_name] = process

            if process:
                self._update_running_processes_file()
            from utils.infinidysk_v2_arr_sync import schedule_arr_sync

            schedule_arr_sync(self, key, config_for_wait)
            from utils.cleanuparr_startup import schedule_cleanuparr_setup

            schedule_cleanuparr_setup(self, key, CONFIG_MANAGER)
            from utils.infinidysk_v2_fuse_tuning import schedule_fuse_tuning

            schedule_fuse_tuning(
                self, key, config_for_wait, process, internal_name, CONFIG_MANAGER
            )
            return True, None

        except Exception as e:
            if native_child is not None:
                proxy = self._native_compatibility_proxies.pop(internal_name, None)
                if proxy is not None:
                    proxy.close()
                with self.process_registry_lock:
                    if self.process_names.get(internal_name) is native_child:
                        self.process_names.pop(internal_name, None)
                    tracked = self.processes.get(native_child.pid)
                    if tracked and tracked.get("process_obj") is native_child:
                        self.processes.pop(native_child.pid, None)
                try:
                    if native_child.poll() is None:
                        self._signal_process_group(native_child, signal.SIGTERM)
                        try:
                            native_child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            self._signal_process_group(native_child, signal.SIGKILL)
                            native_child.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    self.logger.error(
                        "Native startup rollback could not verify child termination"
                    )
            notify_event(
                "service.start.failed",
                "critical",
                f"Failed to start {process_name}",
                redact_sensitive_log_data(str(e)),
                service_name=process_name,
            )
            return False, f"Error running subprocess for {process_name}: {e}"

    def _check_immediate_exit_and_log(
        self,
        process,
        process_name,
        timeout_seconds: float = 2.0,
        interval_seconds: float = 0.2,
        require_running: bool = False,
    ):
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            if process.poll() is not None:
                stdout_output = ""
                stderr_output = ""
                if process.stdout:
                    try:
                        stdout_output = process.stdout.read().strip()
                    except Exception:
                        stdout_output = ""
                if process.stderr:
                    try:
                        stderr_output = process.stderr.read().strip()
                    except Exception:
                        stderr_output = ""

                # Preserve immediate-exit details so callers can surface useful setup errors.
                self.returncode = process.returncode
                stdout_output = redact_sensitive_log_data(stdout_output)
                stderr_output = redact_sensitive_log_data(stderr_output)
                self.stdout = stdout_output
                self.stderr = stderr_output

                if process.returncode != 0 or require_running:
                    if stdout_output:
                        self.logger.error(f"{process_name} stdout:\n{stdout_output}")
                    if stderr_output:
                        self.logger.error(f"{process_name} stderr:\n{stderr_output}")

                if process.returncode == 0:
                    if require_running:
                        self.logger.error(
                            f"{process_name} exited shortly after start with return code 0"
                        )
                        summary = _immediate_exit_summary(stdout_output, stderr_output)
                        if summary:
                            return (
                                False,
                                f"{process_name} failed to stay running (exit code 0): "
                                f"{summary}",
                            )
                        return False, f"{process_name} failed to stay running."
                    self.logger.info(
                        f"{process_name} completed shortly after start with return code 0"
                    )
                    return True, None
                self.logger.error(
                    f"{process_name} exited shortly after start with return code {process.returncode}"
                )
                summary = _immediate_exit_summary(stdout_output, stderr_output)
                if summary:
                    return (
                        False,
                        f"{process_name} failed to stay running (exit code "
                        f"{process.returncode}): {summary}",
                    )
                return False, f"{process_name} failed to stay running."
            time.sleep(interval_seconds)

        return True, None

    def _request_reap(self, signum, frame):
        """Wake the reaper without acquiring locks from the SIGCHLD handler."""
        # SimpleQueue.put() is reentrant in CPython, so a signal interrupting a
        # thread that is already using the queue cannot deadlock the handler.
        self._reaper_requests.put(None)

    def _start_reaper_worker(self):
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_thread = threading.Thread(
            target=self._reaper_worker,
            name="dumb-child-reaper",
            daemon=True,
        )
        self._reaper_thread.start()

    def _reaper_worker(self):
        while True:
            request = self._reaper_requests.get()
            if request is self._reaper_shutdown_token:
                return

            # One wakeup scans all tracked children. Coalesce queued wakeups so
            # a burst of exits does not cause repeated full registry scans.
            should_stop = False
            while True:
                try:
                    request = self._reaper_requests.get_nowait()
                except queue.Empty:
                    break
                if request is self._reaper_shutdown_token:
                    should_stop = True

            try:
                self.reap_zombies(None, None)
            except Exception as error:
                self.logger.error(
                    "Child reaper worker failed: %s",
                    redact_sensitive_log_data(str(error)),
                )
            if should_stop:
                return

    def reap_zombies(self, signum, frame):
        # Only reap children launched and tracked by ProcessHandler.  Other
        # helpers (for example pg_isready during startup stabilization) are
        # owned by subprocess.run()/Popen() callers elsewhere in DUMB.  A
        # process-wide waitpid(-1) steals those children from their owners,
        # produces misleading "Unknown" reaper logs, and can turn a completed
        # readiness probe into ChildProcessError for the waiting caller.
        with self.process_registry_lock:
            tracked_entries = list(self.processes.items())
        for tracked_pid, tracked_info in tracked_entries:
            try:
                with self.process_registry_lock:
                    if self.processes.get(tracked_pid) is not tracked_info:
                        continue
                    pid, _ = os.waitpid(tracked_pid, os.WNOHANG)
                    if pid == 0:
                        continue
                    if self.processes.get(tracked_pid) is not tracked_info:
                        continue
                    process_info = self.processes.pop(tracked_pid, None)
                    if process_info is not tracked_info:
                        continue
                    process_name = process_info.get("name")
                    internal_name = process_info.get("internal_name", process_name)
                    process_obj = process_info.get("process_obj")
                    managed_service = bool(process_info.get("managed_service"))
                    subprocess_logger = self.subprocess_loggers.pop(process_obj, None)
                    proxy = self._native_compatibility_proxies.pop(internal_name, None)
                    if self.process_names.get(internal_name) is process_obj:
                        del self.process_names[internal_name]
                if subprocess_logger is not None:
                    # SIGCHLD handlers must never block on readers whose pipes
                    # may still be held open by descendants of the launcher.
                    subprocess_logger.stop_logging_stdout(timeout=0)
                    subprocess_logger.stop_monitoring_stderr(timeout=0)
                if proxy is not None:
                    proxy.close()
                intentional_stop = pid in self._intentional_stop_pids
                self._intentional_stop_pids.discard(pid)
                exit_code = None
                if process_obj:
                    exit_code = process_obj.returncode
                self.logger.debug(
                    f"Reaped zombie process with PID: {pid}, "
                    f"Description: {process_info.get('description', 'Unknown')}"
                )
                if (
                    process_name
                    and managed_service
                    and not intentional_stop
                    and not self.shutting_down
                ):
                    reason = (
                        f"Exited with code {exit_code}"
                        if exit_code is not None
                        else "Exited"
                    )
                    notify_event(
                        "service.stopped.unexpectedly",
                        "critical",
                        f"{process_name} stopped unexpectedly",
                        reason,
                        service_name=process_name,
                        metadata={"exit_code": exit_code},
                    )
                    if self.media_protection_manager is not None:
                        self.media_protection_manager.handle_unexpected_exit(
                            process_name, reason
                        )
                    self._schedule_restart_from_reaper(
                        process_name, reason, process_obj
                    )
            except ChildProcessError:
                continue

    def _schedule_restart_from_reaper(self, process_name, reason, process_obj):
        """Keep restart policy locks out of the synchronous SIGCHLD handler."""

        def schedule():
            try:
                self._maybe_schedule_restart(
                    process_name, reason, expected_process=process_obj
                )
            except Exception as error:
                self.logger.error(
                    "Could not schedule auto-restart for %s: %s",
                    process_name,
                    redact_sensitive_log_data(str(error)),
                )

        try:
            threading.Thread(target=schedule, daemon=True).start()
        except RuntimeError as error:
            self.logger.error(
                "Could not start auto-restart scheduler for %s; running the decision inline: %s",
                process_name,
                redact_sensitive_log_data(str(error)),
            )
            # This runs on the reaper worker, not inside the SIGCHLD handler.
            # Preserve the restart request under thread exhaustion; the rare
            # fallback may delay further reaping, but cannot silently lose it.
            schedule()

    def _schedule_restart_from_monitor(
        self, process_name, reason, expected_process=_UNSET_PROCESS
    ):
        """Keep a slow service transition from blocking checks for other services."""
        internal_name = self._prefixed_name(process_name)
        if expected_process is not _UNSET_PROCESS:
            with self.process_registry_lock:
                if self.process_names.get(internal_name) is not expected_process:
                    return
            with self.auto_restart_lock:
                expected_health_generation = self._get_restart_state(process_name).get(
                    "healthcheck_generation", 0
                )
        else:
            expected_health_generation = None

        request = (
            process_name,
            reason,
            expected_process,
            expected_health_generation,
        )
        with self._restart_schedule_lock:
            entry = self._restart_schedule_inflight.get(internal_name)
            if entry is not None:
                entry["request"] = request
                entry["version"] += 1
                return
            entry = {"request": request, "version": 0}
            self._restart_schedule_inflight[internal_name] = entry

        def schedule():
            try:
                while True:
                    with self._restart_schedule_lock:
                        if (
                            self._restart_schedule_inflight.get(internal_name)
                            is not entry
                        ):
                            return
                        current_request = entry["request"]
                        version = entry["version"]
                    name, current_reason, process, generation = current_request
                    try:
                        self._maybe_schedule_restart(
                            name,
                            current_reason,
                            expected_process=process,
                            expected_health_generation=generation,
                        )
                    except Exception as error:
                        self.logger.error(
                            "Could not schedule health-based restart for %s (%s).",
                            name,
                            type(error).__name__,
                        )
                    with self._restart_schedule_lock:
                        if (
                            self._restart_schedule_inflight.get(internal_name)
                            is not entry
                        ):
                            return
                        if entry["version"] == version:
                            self._restart_schedule_inflight.pop(internal_name, None)
                            return
            finally:
                with self._restart_schedule_lock:
                    if self._restart_schedule_inflight.get(internal_name) is entry:
                        self._restart_schedule_inflight.pop(internal_name, None)

        try:
            threading.Thread(
                target=schedule,
                daemon=True,
                name=f"health-restart-decision-{process_name}",
            ).start()
        except RuntimeError as error:
            self.logger.error(
                "Could not start health-based restart scheduler for %s; running the decision inline: %s",
                process_name,
                redact_sensitive_log_data(str(error)),
            )
            # The health monitor blocks only when thread creation has already
            # failed. Running inline preserves the coalesced request instead of
            # discarding the service's restart decision.
            schedule()

    def wait(self, process_name):
        if self.shutting_down:
            self.logger.debug(f"Skipping wait for {process_name} due to shutdown mode.")
            return

        internal_name = self._prefixed_name(process_name)
        with self.process_registry_lock:
            process = self.process_names.get(internal_name)

        if not process:
            self.logger.warning(
                f"Process {process_name} is not running or has already exited."
            )
            return

        try:
            process.wait()
            self.returncode = process.returncode
            if process.stdout:
                self.stdout = process.stdout.read().strip()
            if process.stderr:
                self.stderr = process.stderr.read().strip()
        except Exception as e:
            self.logger.error(f"Error while waiting for process {process_name}: {e}")
        finally:
            with self.process_registry_lock:
                subprocess_logger = self.subprocess_loggers.pop(process, None)
                process_info = self.processes.get(process.pid)
                if process_info and process_info.get("process_obj") is process:
                    del self.processes[process.pid]
                if self.process_names.get(internal_name) is process:
                    del self.process_names[internal_name]

            if subprocess_logger is not None:
                subprocess_logger.stop_logging_stdout()
                subprocess_logger.stop_monitoring_stderr()

            self._update_running_processes_file()

    @staticmethod
    def _process_group_alive(process_group):
        if process_group is None:
            return False
        try:
            os.killpg(process_group, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @staticmethod
    def _signal_process_group(process, sig, process_group=None):
        """Signal the isolated session created for a managed subprocess.

        Some service launchers, notably Bazarr, supervise a child application
        process. Signalling only the launcher leaves that child orphaned and
        can keep ports and database connections alive after DUMB reports the
        service stopped. Every process started above uses ``start_new_session``,
        so its PID is also the process-group ID.
        """
        try:
            if process_group is None:
                process_group = os.getpgid(process.pid)
            if process_group == os.getpgrp():
                raise RuntimeError("refusing to signal DUMB's process group")
            os.killpg(process_group, sig)
            return process_group
        except ProcessLookupError:
            return process_group
        except (OSError, RuntimeError):
            # Preserve the prior single-process behavior if a platform or
            # unusual subprocess implementation does not expose the group.
            if sig == signal.SIGKILL:
                process.kill()
            else:
                process.terminate()
            return None

    def stop_process(
        self,
        process_name,
        disable_restart=True,
        *,
        readiness_intent=False,
        expected_process=None,
        verify_expected_process=False,
    ):
        from utils.installation_backup import installation_backup_blocker

        if not self.shutting_down and installation_backup_blocker():
            return False, "An installation backup/restore owns the managed lifecycle."
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            infinidysk_v2_jobs_active,
            infinidysk_v2_recovery_pending,
        )

        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            sensitive = key in {
                "infinidysk",
                "postgres",
                "rclone",
                "plex",
                "jellyfin",
                "emby",
                "silo",
                "sonarr",
                "radarr",
                "sportarr",
                "lidarr",
                "readarr",
                "whisparr",
                "whisparr-v3",
                "bazarr",
            }
            if sensitive and (
                infinidysk_v2_jobs_active() or infinidysk_v2_recovery_pending()
            ):
                self.logger.warning(
                    "Stop blocked while an InfiniDysk native migration owns the lifecycle"
                )
                return (
                    False,
                    "An InfiniDysk native migration owns the service lifecycle",
                )
        with self.process_registry_lock:
            internal_name = (
                process_name
                if process_name in self.process_names
                else self._prefixed_name(process_name)
            )
            process = self.process_names.get(internal_name)
            original_process = process
            original_logger = (
                self.subprocess_loggers.get(original_process)
                if original_process is not None
                else None
            )
        if verify_expected_process:
            if process is None:
                return True
            if process is not expected_process:
                return False, "The managed service process changed before shutdown."

        def cleanup_original_logger_if_orphaned():
            if original_process is None or original_logger is None:
                return
            if original_process.poll() is None:
                return
            logger_to_stop = None
            with self.process_registry_lock:
                if self.process_names.get(internal_name) is original_process:
                    return
                if self.subprocess_loggers.get(original_process) is original_logger:
                    self.subprocess_loggers.pop(original_process, None)
                    logger_to_stop = original_logger
            if logger_to_stop is not None:
                logger_to_stop.stop_logging_stdout(timeout=0)
                logger_to_stop.stop_monitoring_stderr(timeout=0)
                self.logger.debug(
                    "Stopped logging for orphaned %s process PID %s",
                    process_name,
                    original_process.pid,
                )

        from utils.infinidysk_v2_fuse_tuning import cancel_fuse_tuning

        cancelled = (
            cancel_fuse_tuning(self, process_name, expected_process=process)
            if verify_expected_process
            else cancel_fuse_tuning(self, process_name)
        )
        if not cancelled:
            self.logger.error(
                "Native stop refused because its FUSE tuning helper could not be reaped."
            )
            return (
                False,
                "FUSE tuning helper termination requires review; the native process was not signalled.",
            )
        intentional_pid = None
        readiness_stop = None
        subprocess_logger = None
        try:
            process_description = process_name
            self.logger.info(f"Initiating shutdown for {process_description}")
            if not verify_expected_process:
                with self.process_registry_lock:
                    internal_name = (
                        process_name
                        if process_name in self.process_names
                        else self._prefixed_name(process_name)
                    )
                    process = self.process_names.get(internal_name)
            else:
                with self.process_registry_lock:
                    current_process = self.process_names.get(internal_name)
                if current_process is None:
                    cleanup_original_logger_if_orphaned()
                    return True
                if current_process is not process:
                    cleanup_original_logger_if_orphaned()
                    return False, "The managed service process changed before shutdown."
            if process:
                if process is not original_process:
                    cleanup_original_logger_if_orphaned()
                with self.process_registry_lock:
                    subprocess_logger = self.subprocess_loggers.get(process)
                intentional_pid = process.pid
                self._intentional_stop_pids.add(intentional_pid)
                policy_name = process_name
                if internal_name != process_name:
                    with self.process_registry_lock:
                        for info in self.processes.values():
                            if info.get("internal_name") == internal_name:
                                policy_name = info.get("name", process_name)
                                break
                policy = self._get_shutdown_policy(policy_name)
                readiness_generation = (
                    self._readiness_stop_generation(policy_name)
                    if readiness_intent is True
                    else None
                )
                readiness_identity = (
                    self._readiness_configuration_identity(policy_name)
                    if readiness_intent is True
                    else None
                )
                max_attempts = policy.get("max_attempts", 2)
                wait_timeout = policy.get("wait_timeout", 10)
                shutdown_signal = policy.get("signal", signal.SIGTERM)
                self.logger.debug(f"Process {process_name} found: {process}")
                if disable_restart:
                    self._set_restart_disabled(internal_name, True)
                if verify_expected_process:
                    with self.process_registry_lock:
                        if self.process_names.get(internal_name) is not process:
                            return (
                                False,
                                "The managed service process changed before shutdown.",
                            )
                        process_group = self._signal_process_group(
                            process, shutdown_signal
                        )
                else:
                    process_group = self._signal_process_group(process, shutdown_signal)
                attempt = 0
                terminated = False
                while attempt < max_attempts:
                    self.logger.debug(
                        f"Waiting for {process_description} to terminate (attempt {attempt + 1})..."
                    )
                    deadline = time.monotonic() + wait_timeout
                    while time.monotonic() < deadline:
                        if process.poll() is None:
                            try:
                                process.wait(
                                    timeout=min(
                                        1.0, max(0.1, deadline - time.monotonic())
                                    )
                                )
                            except subprocess.TimeoutExpired:
                                pass
                        if process.poll() is not None and not self._process_group_alive(
                            process_group
                        ):
                            self.logger.info(
                                f"{process_description} process terminated gracefully."
                            )
                            terminated = True
                            break
                        time.sleep(0.25)
                    if terminated:
                        break
                    if process.poll() is not None and self._process_group_alive(
                        process_group
                    ):
                        self.logger.warning(
                            "%s launcher exited, but its process group remained active after %s seconds on attempt %s.",
                            process_description,
                            wait_timeout,
                            attempt + 1,
                        )
                    else:
                        self.logger.warning(
                            f"{process_description} process did not terminate within {wait_timeout} seconds on attempt {attempt + 1}."
                        )
                    attempt += 1
                    if attempt < max_attempts:
                        time.sleep(5)
                group_alive = self._process_group_alive(process_group)
                if process.poll() is None or group_alive:
                    self.logger.warning(
                        f"{process_description} process did not terminate, forcing shutdown."
                    )
                    if verify_expected_process:
                        with self.process_registry_lock:
                            registered_process = self.process_names.get(internal_name)
                            if (
                                registered_process is not None
                                and registered_process is not process
                            ):
                                return (
                                    False,
                                    "The managed service process changed before forced shutdown.",
                                )
                            self._signal_process_group(
                                process, signal.SIGKILL, process_group=process_group
                            )
                    else:
                        self._signal_process_group(
                            process, signal.SIGKILL, process_group=process_group
                        )
                    if process.poll() is None:
                        process.wait(timeout=5)
                    group_deadline = time.monotonic() + 5
                    while self._process_group_alive(process_group):
                        if time.monotonic() >= group_deadline:
                            break
                        time.sleep(0.1)
                    if self._process_group_alive(process_group):
                        self.logger.error(
                            "%s process group %s remained active after SIGKILL.",
                            process_description,
                            process_group,
                        )
                        return (
                            False,
                            "The process group remained active after forced shutdown.",
                        )
                    else:
                        self.logger.info(
                            f"{process_description} process forcefully terminated."
                        )
                logger_to_stop = None
                with self.process_registry_lock:
                    if (
                        subprocess_logger is not None
                        and self.subprocess_loggers.get(process) is subprocess_logger
                    ):
                        self.subprocess_loggers.pop(process, None)
                        logger_to_stop = subprocess_logger
                    owns_registry_entry = (
                        self.process_names.get(internal_name) is process
                    )
                if logger_to_stop is not None:
                    logger_to_stop.stop_logging_stdout()
                    logger_to_stop.stop_monitoring_stderr()
                    self.logger.debug(f"Stopped logging for {process_description}")
                with self.process_registry_lock:
                    owns_registry_entry = (
                        self.process_names.get(internal_name) is process
                    )
                    if owns_registry_entry:
                        proxy = self._native_compatibility_proxies.pop(
                            internal_name, None
                        )
                        if proxy is not None:
                            proxy.close()
                        self.process_names.pop(internal_name, None)
                    process_info = self.processes.get(process.pid)
                    if process_info and process_info.get("process_obj") is process:
                        self.processes.pop(process.pid, None)
                    else:
                        process_info = None
                if process_info:
                    self.logger.debug(
                        f"Removed {process_description} with PID {process.pid} from tracking."
                    )
                self.logger.info(f"{process_description} shutdown completed.")
                self._update_running_processes_file()
                if disable_restart and readiness_intent is True:
                    readiness_stop = (
                        policy_name,
                        process,
                        process_group,
                        readiness_identity,
                        readiness_generation,
                    )
            else:
                cleanup_original_logger_if_orphaned()
                self.logger.warning(
                    f"{process_description} was not found or has already been stopped."
                )
            native = CONFIG_MANAGER.get("infinidysk") or {}
            if (
                key == "infinidysk"
                and infinidysk_v2_runtime.is_v2(native)
                and native.get("mount_backend", "rclone") == "fuse"
            ):
                from utils.infinidysk_v2_topology import mount_path_released

                if not mount_path_released(
                    native.get("mount_path") or "/mnt/debrid/infinidysk"
                ):
                    self.logger.error(
                        "Native process stopped but its delivery mount is still occupied; explicit owner recovery is required"
                    )
                    return (
                        False,
                        "Native delivery mount remains occupied; no unmount was attempted",
                    )
            if readiness_stop is not None:
                self._record_readiness_stopped(*readiness_stop)
            return True
        except Exception as e:
            self.logger.error(
                f"Error occurred while stopping {process_description}: {e}"
            )
            return False, "Service shutdown failed; inspect backend logs."
        finally:
            if intentional_pid is not None:
                self._intentional_stop_pids.discard(intentional_pid)

    def shutdown_threads(self, *args, **kwargs):
        self.logger.debug(
            f"shutdown_threads called with args: {args}, kwargs: {kwargs}"
        )
        skip_prefixes = ("AnyIO", "asyncio")
        skip_names = ("healthcheck", "metrics_history_worker")
        for thread in threading.enumerate():
            if thread is threading.main_thread():
                continue
            if not thread.is_alive():
                continue
            if thread.daemon:
                continue
            if thread.name in skip_names or thread.name.startswith(skip_prefixes):
                self.logger.info("Skipping join for thread: %s", thread.name)
                continue
            self.logger.info("Joining thread: %s", thread.name)
            thread.join(timeout=3)
            if thread.is_alive():
                self.logger.warning("Thread %s did not terminate in time.", thread.name)

    def _collect_enabled_processes_by_key(self):
        entries = {}
        for key, cfg in CONFIG_MANAGER.config.items():
            if not isinstance(cfg, dict):
                continue
            if key == "dumb":
                for subkey in ("api_service", "frontend"):
                    subcfg = cfg.get(subkey, {})
                    if isinstance(subcfg, dict) and subcfg.get("enabled"):
                        pname = subcfg.get("process_name")
                        if pname:
                            entries.setdefault(f"dumb_{subkey}", []).append(pname)
                continue
            if "instances" in cfg and isinstance(cfg["instances"], dict):
                for inst_cfg in cfg["instances"].values():
                    if isinstance(inst_cfg, dict) and inst_cfg.get("enabled"):
                        if key == "rclone" and suppress_rclone(
                            (CONFIG_MANAGER.get("infinidysk") or {}), inst_cfg
                        ):
                            continue
                        pname = inst_cfg.get("process_name")
                        if pname:
                            entries.setdefault(key, []).append(pname)
                continue
            if cfg.get("enabled"):
                pname = cfg.get("process_name")
                if pname:
                    entries.setdefault(key, []).append(pname)
        return entries

    def _get_internal_names_for(self, process_name):
        internal = []
        with self.process_registry_lock:
            process_snapshot = list(self.processes.values())
        for info in process_snapshot:
            if info.get("name") == process_name:
                internal.append(info.get("internal_name", process_name))
        return internal

    def _get_shutdown_policy(self, process_name):
        key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
        policy = {
            "max_attempts": 3,
            "wait_timeout": 10,
        }
        if key in ("plex", "jellyfin", "emby", "silo"):
            policy.update(max_attempts=6, wait_timeout=15)
        elif key in ("postgres",):
            # SIGTERM requests PostgreSQL's smart shutdown, which waits for
            # every persistent client to disconnect. Managed Arr/Bazarr
            # pools keep idle sessions open, so DUMB eventually escalates to
            # SIGKILL and forces crash recovery. SIGINT is PostgreSQL's fast
            # shutdown: it terminates sessions, rolls back active work, and
            # performs a clean checkpoint before exiting.
            policy.update(max_attempts=6, wait_timeout=15, signal=signal.SIGINT)
        elif key in ("rclone", "decypharr", "infinidysk", "altmount", "zurg"):
            policy.update(max_attempts=4, wait_timeout=12)
        elif key in ("bazarr",):
            # Bazarr's supervisor exits promptly while the child commonly
            # remains in the group. One grace window is sufficient before the
            # verified process-group SIGKILL path handles that child.
            policy.update(max_attempts=1, wait_timeout=10)
        elif key in ("cli_debrid",):
            # Clyde's optional native engine needs up to 30 seconds to unmount.
            # Allow its scoped supervisor to finish before group escalation.
            policy.update(max_attempts=2, wait_timeout=45)
        return policy

    def _log_postgres_connections(self):
        try:
            cfg = CONFIG_MANAGER.get("postgres", {})
            if not isinstance(cfg, dict) or not cfg.get("enabled", False):
                return
            host = cfg.get("host", "127.0.0.1")
            port = cfg.get("port", 5432)
            user = cfg.get("user", "postgres")
            password = cfg.get("password", "")
            cmd = [
                "psql",
                f"-h{host}",
                f"-p{port}",
                "-U",
                user,
                "-d",
                "postgres",
                "-At",
                "-c",
                "SELECT pid,usename,datname,client_addr,state,application_name,"
                "backend_type,state_change "
                "FROM pg_stat_activity WHERE pid <> pg_backend_pid();",
            ]
            env = os.environ.copy()
            if password:
                env["PGPASSWORD"] = str(password)
            result = subprocess.run(
                cmd, env=env, capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                err = (result.stderr or result.stdout or "").strip()
                self.logger.warning(
                    "Failed to query PostgreSQL connections: %s", err or "unknown error"
                )
                return
            rows = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if rows:
                self.logger.warning(
                    "Active PostgreSQL connections during shutdown:\n%s",
                    "\n".join(rows),
                )
            else:
                self.logger.info(
                    "No active PostgreSQL connections detected at shutdown."
                )
        except FileNotFoundError:
            self.logger.warning("psql not found; skipping PostgreSQL connection check.")
        except subprocess.TimeoutExpired:
            self.logger.warning(
                "Timed out querying PostgreSQL connections during shutdown."
            )
        except Exception as e:
            self.logger.warning("Failed to query PostgreSQL connections: %s", e)

    def shutdown(self, signum=None, frame=None, exit_code=0):
        previous_shutdown = self.shutting_down
        self.shutting_down = True
        from utils.infinidysk_v2_fuse_tuning import cancel_fuse_tuning

        if not cancel_fuse_tuning(self):
            self.shutting_down = previous_shutdown
            self.logger.error(
                "Shutdown refused because its FUSE tuning helper could not be reaped; managed processes and mounts were preserved."
            )
            return False
        with self.startup_lock:
            self.startup_phase = "shutting_down"
            self.startup_complete_event.set()
        self._write_startup_state()
        self.logger.info("Shutdown signal received. Cleaning up...")
        processes_to_stop = list(self.process_names.keys())
        self.logger.info("Processes to stop: %s", ", ".join(processes_to_stop))
        stop_failures = []

        by_key = self._collect_enabled_processes_by_key()
        tiers = [
            ("media", ("plex", "jellyfin", "emby", "silo")),
            (
                "apps",
                (
                    "tautulli",
                    "seerr",
                    "pulsarr",
                    "maintainerr",
                    "aiostreams",
                    "audiobookshelf",
                    "chaptarr",
                    "mediastorm",
                    "traefik_proxy_admin",
                    "authelia",
                    "prowlarr",
                    "bazarr",
                    "sonarr",
                    "radarr",
                    "sportarr",
                    "lidarr",
                    "readarr",
                    "whisparr",
                    "whisparr-v3",
                    "neutarr",
                    "cleanuparr",
                    "riven_frontend",
                    "riven_backend",
                    "zilean",
                    "phalanx_db",
                ),
            ),
            (
                "clients",
                (
                    "sabnzbd",
                    "decypharr",
                    "infinidysk",
                    "altmount",
                    "rclone",
                    "zurg",
                    "cli_debrid",
                    "cli_battery",
                    "cloudflared",
                    "traefik",
                    "dumb_api_service",
                    "dumb_frontend",
                ),
            ),
            ("db", ("pgadmin", "postgres")),
        ]

        def _stop_names(names):
            internal_names = []
            for name in names:
                internal_names.extend(self._get_internal_names_for(name))
            internal_names = [n for n in internal_names if n in self.process_names]
            if not internal_names:
                return
            with ThreadPoolExecutor() as executor:
                futures = {
                    executor.submit(self.stop_process, name): name
                    for name in internal_names
                }
                for future in as_completed(futures):
                    name = futures[future]
                    try:
                        stop_error = _process_stop_error(future.result())
                        if stop_error:
                            stop_failures.append((name, stop_error))
                            self.logger.error("Could not stop %s: %s", name, stop_error)
                        else:
                            self.logger.info("%s has been stopped successfully.", name)
                    except Exception as e:
                        stop_failures.append((name, "shutdown failed"))
                        self.logger.error("Error stopping %s: %s", name, e)

        for tier_name, keys in tiers:
            if tier_name == "db":
                for key in keys:
                    tier_names = by_key.get(key, [])
                    if tier_names:
                        self.logger.info(
                            "Stopping %s tier (%s): %s",
                            tier_name,
                            key,
                            ", ".join(tier_names),
                        )
                    for name in tier_names:
                        if key == "postgres":
                            pgagent_names = self._get_internal_names_for("pgAgent")
                            if pgagent_names:
                                self.logger.info(
                                    "Stopping db helper before PostgreSQL: %s",
                                    ", ".join(pgagent_names),
                                )
                                for pgagent_name in pgagent_names:
                                    try:
                                        stop_error = _process_stop_error(
                                            self.stop_process(pgagent_name)
                                        )
                                        if stop_error:
                                            stop_failures.append(
                                                (pgagent_name, stop_error)
                                            )
                                            self.logger.error(
                                                "Could not stop %s: %s",
                                                pgagent_name,
                                                stop_error,
                                            )
                                        else:
                                            self.logger.info(
                                                "%s has been stopped successfully.",
                                                pgagent_name,
                                            )
                                    except Exception as e:
                                        stop_failures.append(
                                            (pgagent_name, "shutdown failed")
                                        )
                                        self.logger.error(
                                            "Error stopping %s: %s",
                                            pgagent_name,
                                            e,
                                        )
                            self._log_postgres_connections()
                        try:
                            stop_error = _process_stop_error(self.stop_process(name))
                            if stop_error:
                                stop_failures.append((name, stop_error))
                                self.logger.error(
                                    "Could not stop %s: %s", name, stop_error
                                )
                            else:
                                self.logger.info(
                                    "%s has been stopped successfully.", name
                                )
                        except Exception as e:
                            stop_failures.append((name, "shutdown failed"))
                            self.logger.error("Error stopping %s: %s", name, e)
                continue

            tier_names = []
            for key in keys:
                tier_names.extend(by_key.get(key, []))
            if tier_names:
                self.logger.info(
                    "Stopping %s tier: %s", tier_name, ", ".join(tier_names)
                )
            _stop_names(tier_names)

        remaining = [name for name in self.process_names.keys()]
        if remaining:
            self.logger.info("Stopping remaining processes: %s", ", ".join(remaining))
            with ThreadPoolExecutor() as executor:
                futures = {
                    executor.submit(self.stop_process, name): name
                    for name in remaining
                    if name in self.process_names
                }

                for future in as_completed(futures):
                    name = futures[future]
                    try:
                        stop_error = _process_stop_error(future.result())
                        if stop_error:
                            stop_failures.append((name, stop_error))
                            self.logger.error("Could not stop %s: %s", name, stop_error)
                        else:
                            self.logger.info("%s has been stopped successfully.", name)
                    except Exception as e:
                        stop_failures.append((name, "shutdown failed"))
                        self.logger.error("Error stopping %s: %s", name, e)
        self._update_running_processes_file()
        self.shutdown_threads()
        time.sleep(5)
        if stop_failures:
            self.logger.critical(
                "Skipping mount cleanup because managed services did not stop safely: %s",
                ", ".join(sorted({name for name, _reason in stop_failures})),
            )
        else:
            self.unmount_all()
        uvicorn.Server.should_exit = True
        self.logger.info("Shutdown complete.")
        sys.exit(exit_code)

    def unmount_all(self):
        rclone_instances = CONFIG_MANAGER.get("rclone", {}).get("instances", {})
        for instance_name, instance_config in rclone_instances.items():
            if suppress_rclone(
                (CONFIG_MANAGER.get("infinidysk") or {}), instance_config
            ):
                continue
            if instance_config.get("enabled", False):
                rclone_dir = instance_config.get("mount_dir")
                rclone_mount_name = instance_config.get("mount_name")
                rclone_mount_path = os.path.join(rclone_dir, rclone_mount_name)
                if os.path.ismount(rclone_mount_path):
                    self.logger.info(
                        f"Unmounting rclone mount for instance {instance_name} at {rclone_mount_path}..."
                    )
                    umount = subprocess.run(
                        ["umount", rclone_mount_path], capture_output=True, text=True
                    )
                    if umount.returncode == 0:
                        self.logger.info(
                            f"Successfully unmounted rclone mount for instance {instance_name}: {rclone_mount_path}"
                        )
                    else:
                        self.logger.error(
                            f"Failed to unmount rclone mount for instance {instance_name}: {rclone_mount_path}: {umount.stderr.strip()}"
                        )

    def start_auto_restart_monitor(self):
        if self.auto_restart_thread and self.auto_restart_thread.is_alive():
            return

        def monitor():
            monitor_started_at = None
            while not self.shutting_down:
                if not self.wait_for_startup_complete(timeout=5):
                    continue
                monitor_started_at = monitor_started_at or time.time()
                cfg = self._get_auto_restart_config()
                if not cfg.get("enabled", False):
                    time.sleep(5)
                    continue
                default_grace_period = cfg.get("grace_period_seconds", 30)
                with self.process_registry_lock:
                    process_snapshot = list(self.process_names.items())
                for process_name, process in process_snapshot:
                    if self.shutting_down:
                        break
                    healthcheck_started = False
                    try:
                        policy = self._get_service_restart_policy(process_name)
                        if not policy:
                            continue
                        if not policy.get("restart_on_unhealthy", True):
                            continue
                        if self._is_restart_disabled(process_name):
                            continue
                        if not process or process.poll() is not None:
                            continue
                        grace_period = policy.get(
                            "grace_period_seconds", default_grace_period
                        )
                        if not self._is_ready_for_healthcheck(
                            process_name, grace_period, monitor_started_at
                        ):
                            continue
                        if not self._is_healthcheck_due(process_name, policy):
                            continue
                        healthcheck_started = True
                        healthy, reason, pending_probe = self._check_process_health(
                            process_name, process.pid
                        )
                        if pending_probe:
                            continue
                        current, should_restart = (
                            self._record_healthcheck_result_for_process(
                                process_name, process, healthy, reason, policy
                            )
                        )
                        if not current:
                            continue
                        if should_restart and reason:
                            self._schedule_restart_from_monitor(
                                process_name, reason, expected_process=process
                            )
                    except Exception as error:
                        self.logger.error(
                            "Auto-restart monitor failed for %s (%s); continuing with remaining services.",
                            process_name,
                            type(error).__name__,
                        )
                        if healthcheck_started:
                            try:
                                with self.process_registry_lock:
                                    if self.process_names.get(process_name) is process:
                                        self._set_last_healthcheck_time(process_name)
                            except Exception as timestamp_error:
                                self.logger.error(
                                    "Auto-restart monitor could not record the failed check time for %s (%s).",
                                    process_name,
                                    type(timestamp_error).__name__,
                                )
                time.sleep(5)

        self.auto_restart_thread = threading.Thread(
            target=monitor, daemon=True, name="auto-restart-monitor"
        )
        self.auto_restart_thread.start()

    def _get_auto_restart_config(self):
        cfg = CONFIG_MANAGER.get("dumb", {}).get("auto_restart", {}) or {}
        defaults = {
            "enabled": False,
            "restart_on_unhealthy": True,
            "healthcheck_interval": 30,
            "unhealthy_threshold": 3,
            "max_restarts": 3,
            "window_seconds": 300,
            "backoff_seconds": [5, 15, 45, 120],
            "grace_period_seconds": 30,
            "services": [],
        }
        merged = defaults.copy()
        merged.update(cfg)
        return merged

    def _get_restart_state(self, process_name):
        return self.auto_restart_state.setdefault(
            process_name,
            {
                "restart_attempts": 0,
                "restart_successes": 0,
                "restart_failures": 0,
                "recent_attempts": [],
                "pending": False,
                "pending_process": None,
                "pending_token": None,
                "restart_request_generation": 0,
                "next_restart_time": None,
                "disabled": False,
                "last_restart_time": None,
                "last_failure_reason": None,
                "last_exit_time": None,
                "last_exit_reason": None,
                "last_healthcheck_time": None,
                "healthcheck_generation": 0,
                "last_healthy_generation": 0,
                "unhealthy_count": 0,
                "readiness_state": "pending",
                "ready_at": None,
                "awaiting_recovery": False,
            },
        )

    def _normalize_restart_process_name(self, name):
        return (name or "").strip().lower()

    def _get_service_restart_policy(self, process_name):
        cfg = self._get_auto_restart_config()
        if not cfg.get("enabled", False):
            return None

        services = cfg.get("services", [])
        if not services:
            return None

        target = self._normalize_restart_process_name(process_name)
        for entry in services:
            if not isinstance(entry, dict):
                continue
            entry_name = self._normalize_restart_process_name(entry.get("process_name"))
            if not entry_name or entry_name != target:
                continue
            merged = cfg.copy()
            merged.update(entry)
            key, service = self._get_silo_context(process_name)
            if key == "silo" and "grace_period_seconds" not in entry:
                from utils.silo_lifecycle import silo_startup_budget

                merged["grace_period_seconds"] = silo_startup_budget(service)
            return merged if merged.get("enabled", cfg.get("enabled", False)) else None
        return None

    def _is_healthcheck_due(self, process_name, policy):
        interval = policy.get("healthcheck_interval", 30)
        if interval <= 0:
            return False
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            last = state.get("last_healthcheck_time")
        if not last:
            return True
        return (time.time() - last) >= interval

    def _set_last_healthcheck_time(self, process_name):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state["last_healthcheck_time"] = time.time()

    def _record_healthcheck_result(self, process_name, healthy, reason, policy):
        if healthy is None:
            with self.auto_restart_lock:
                state = self._get_restart_state(process_name)
                state["unhealthy_count"] = 0
                state["readiness_state"] = "starting"
            return False

        if healthy:
            key, config = self._get_silo_context(process_name)
            if key == "silo":
                from utils.silo_lifecycle import mark_silo_healthy

                try:
                    mark_silo_healthy(config)
                except (OSError, ValueError):
                    self.mark_silo_startup_failure(
                        process_name, "Silo recovery state could not be verified."
                    )
                    return False
            recovered_restart = False
            with self.auto_restart_lock:
                state = self._get_restart_state(process_name)
                state["unhealthy_count"] = 0
                state["readiness_state"] = "ready"
                state["ready_at"] = state.get("ready_at") or time.time()
                if state.get("awaiting_recovery"):
                    state["awaiting_recovery"] = False
                    state["restart_successes"] += 1
                    state["last_restart_time"] = time.time()
                    state["last_failure_reason"] = None
                    recovered_restart = True
            if recovered_restart:
                self.logger.warning(
                    "Auto-restart recovery verified healthy for %s.", process_name
                )
                notify_event(
                    "service.auto_restart.succeeded",
                    "success",
                    f"Auto-restart succeeded for {process_name}",
                    "The restarted service passed its configured health checks.",
                    service_name=process_name,
                )
            return False

        threshold = policy.get("unhealthy_threshold", 3)
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state["readiness_state"] = "unhealthy"
            state["unhealthy_count"] += 1
            count = state["unhealthy_count"]
            if count >= threshold:
                state["unhealthy_count"] = 0
                if state.get("awaiting_recovery"):
                    state["awaiting_recovery"] = False
                    state["restart_failures"] += 1
                    state["last_failure_reason"] = reason
                notify_event(
                    "service.unhealthy",
                    "critical",
                    f"{process_name} is unhealthy",
                    reason or "The configured health check threshold was reached.",
                    service_name=process_name,
                    metadata={"unhealthy_threshold": threshold},
                )
                return True
        return False

    def _record_healthcheck_result_for_process(
        self, process_name, process, healthy, reason, policy
    ):
        """Apply a sample only while its managed process still owns the name."""
        with self.process_registry_lock:
            if self.process_names.get(process_name) is not process:
                return False, False
            should_restart = self._record_healthcheck_result(
                process_name, healthy, reason, policy
            )
            with self.auto_restart_lock:
                state = self._get_restart_state(process_name)
                state["healthcheck_generation"] = (
                    state.get("healthcheck_generation", 0) + 1
                )
                if healthy is True:
                    state["last_healthy_generation"] = state["healthcheck_generation"]
                    # Invalidate a delayed restart immediately after a verified
                    # recovery. A later unhealthy sample must earn a new
                    # threshold decision instead of reviving this request.
                    if state.get("pending") and state.get("pending_process") is process:
                        state["pending"] = False
                        state["pending_process"] = None
                        state["pending_token"] = None
                        state["next_restart_time"] = None
            self._set_last_healthcheck_time(process_name)
            return True, should_restart

    def _reset_healthcheck_state(self, process_name):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state["unhealthy_count"] = 0
            state["last_healthcheck_time"] = None
            state["readiness_state"] = "starting"
            state["ready_at"] = None

    def _set_restart_disabled(self, process_name, disabled):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state["disabled"] = disabled

    def _is_restart_disabled(self, process_name):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            return state.get("disabled", False)

    def _is_ready_for_healthcheck(
        self, process_name, grace_period, monitor_started_at=None
    ):
        with self.process_registry_lock:
            process_snapshot = list(self.processes.items())
        for pid, info in process_snapshot:
            if info.get("name") == process_name:
                start_time = info.get("start_time")
                if not start_time:
                    return True
                grace_started_at = max(start_time, monitor_started_at or start_time)
                elapsed = time.time() - grace_started_at
                key, _ = self._get_silo_context(process_name)
                if key == "silo" and elapsed < grace_period:
                    # Observe readiness during migration grace without counting
                    # a missing listener as a restart-triggering failure.
                    return (
                        self.get_service_readiness(process_name).get("state") == "ready"
                    )
                return elapsed >= grace_period
        return True

    @staticmethod
    def _migration_blocks_auto_restart(process_name):
        """Fail closed when a migration owns the affected service lifecycle."""

        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            infinidysk_namespace_migration_active,
            infinidysk_postgres_migration_active,
            infinidysk_v2_jobs_active,
            infinidysk_v2_recovery_pending,
        )

        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if infinidysk_v2_jobs_active() or infinidysk_v2_recovery_pending():
                return True
            if infinidysk_namespace_migration_active():
                return True
            try:
                service_key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            except Exception:
                service_key = None
            if not service_key:
                normalized = str(process_name or "").replace(" ", "").lower()
                if normalized in {"infinidysk", "postgres", "postgresql"}:
                    service_key = (
                        "postgres" if normalized != "infinidysk" else normalized
                    )
            return service_key in {"infinidysk", "postgres"} and bool(
                infinidysk_postgres_migration_active()
            )

    def _clear_pending_restart(
        self, process_name, request_token=None, expected_process=_UNSET_PROCESS
    ):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            if (
                request_token is not None
                and state.get("pending_token") != request_token
            ):
                return False
            if (
                expected_process is not _UNSET_PROCESS
                and state.get("pending_process") is not expected_process
            ):
                return False
            state["pending"] = False
            state["pending_process"] = None
            state["pending_token"] = None
            state["next_restart_time"] = None
            return True

    def _restart_transition_lock_for(self, internal_name):
        """Return the per-service lock that serializes restart and replacement."""
        with self.auto_restart_lock:
            return self._restart_transition_locks.setdefault(
                internal_name, threading.RLock()
            )

    def mark_silo_startup_failure(self, process_name, reason):
        key, config = self._get_silo_context(process_name)
        if key != "silo":
            return False
        from utils.silo_lifecycle import record_silo_phase

        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state.update(
                disabled=True,
                pending=False,
                pending_process=None,
                pending_token=None,
                next_restart_time=None,
                readiness_state="failed",
                last_failure_reason=str(reason),
            )
        try:
            record_silo_phase(config, "recovery_required", reason=reason)
        except (OSError, ValueError):
            self.logger.error(
                "Silo recovery state could not be persisted; preserve the selected runtime and database before manual recovery."
            )
        self.logger.error(
            "Silo startup needs manual recovery: %s. The selected runtime/database and any still-running child were preserved; no runtime-only rollback was attempted.",
            reason,
        )
        return True

    def _maybe_schedule_restart(
        self,
        process_name,
        reason,
        expected_process=_UNSET_PROCESS,
        expected_health_generation=None,
    ):
        from utils.installation_backup import installation_backup_blocker

        if installation_backup_blocker():
            return
        if (
            self.shutting_down
            or not self.is_startup_complete()
            or self._is_restart_disabled(process_name)
        ):
            return
        with self.process_registry_lock:
            internal_name = (
                process_name
                if process_name in self.process_names
                else self._prefixed_name(process_name)
            )
        if self._migration_blocks_auto_restart(process_name):
            self._clear_pending_restart(process_name, expected_process=expected_process)
            return
        policy = self._get_service_restart_policy(process_name)
        if not policy:
            return
        key, config = self._get_silo_context(process_name)
        if key == "silo":
            from utils.silo_lifecycle import assert_silo_launch_allowed

            # A replacement records its Silo starting receipt before it is
            # added to process_names. Fence the deferred exit callback across
            # that admission window, and also reject it after registration if
            # the process identity has already changed.
            with self._service_start_attempt_condition:
                while self._service_start_attempts.get(internal_name, 0):
                    self._service_start_attempt_condition.wait()
                with self.process_registry_lock:
                    current_process = self.process_names.get(internal_name)
                if (
                    expected_process is not _UNSET_PROCESS
                    and current_process is not None
                    and current_process is not expected_process
                ):
                    return
                try:
                    assert_silo_launch_allowed(config)
                except (OSError, ValueError):
                    self.mark_silo_startup_failure(process_name, reason)
                    return
                with self.auto_restart_lock:
                    ready = self._get_restart_state(process_name).get("ready_at")
                if ready is None:
                    self.mark_silo_startup_failure(process_name, reason)
                    return

        now = time.time()
        transition_lock = self._restart_transition_lock_for(internal_name)
        with transition_lock:
            # Re-read identity after acquiring the same per-service lock that
            # covers a restart worker's final check and start. A failure from
            # an older child must not enqueue work over a healthy replacement.
            with self.process_registry_lock:
                current_process = self.process_names.get(internal_name)
            if expected_process is _UNSET_PROCESS:
                expected_process = current_process
            elif (
                current_process is not None and current_process is not expected_process
            ):
                return

            with self.auto_restart_lock:
                state = self._get_restart_state(process_name)
                if expected_health_generation is not None and (
                    state.get("readiness_state") != "unhealthy"
                    or state.get("last_healthy_generation", 0)
                    > expected_health_generation
                ):
                    return
                window_seconds = policy.get("window_seconds", 300)
                recent = [
                    t for t in state["recent_attempts"] if now - t < window_seconds
                ]
                state["recent_attempts"] = recent
                if len(recent) >= policy.get("max_restarts", 3):
                    state["last_failure_reason"] = reason
                    self.logger.warning(
                        f"Auto-restart suppressed for {process_name}: restart limit reached."
                    )
                    notify_event(
                        "service.auto_restart.suppressed",
                        "critical",
                        f"Auto-restart suppressed for {process_name}",
                        "The configured restart limit was reached. Manual intervention may be required.",
                        service_name=process_name,
                        metadata={"reason": reason},
                    )
                    return
                if (
                    state["pending"]
                    and state.get("pending_process") is expected_process
                ):
                    return

                backoffs = policy.get("backoff_seconds", [5, 15, 45, 120])
                index = min(len(recent), max(len(backoffs) - 1, 0))
                delay = backoffs[index] if backoffs else 0
                state["restart_request_generation"] += 1
                request_token = state["restart_request_generation"]
                state["pending"] = True
                state["pending_process"] = expected_process
                state["pending_token"] = request_token
                state["next_restart_time"] = now + delay
                state["last_exit_time"] = now
                state["last_exit_reason"] = reason

        def do_restart():
            if delay:
                time.sleep(delay)
            from utils.infinidysk_migration_admission import (
                INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            )

            # Keep ownership from the final identity check through start
            # registration. A newer child failure waits here, then schedules
            # against the replacement instead of replacing the token in the
            # small gap between a check and start_process().
            # The migration lock keeps the lifecycle attempt atomic with
            # admission of InfiniDysk migrations.
            with transition_lock, INFINIDYSK_MIGRATION_ADMISSION_LOCK:
                with self.auto_restart_lock:
                    state = self._get_restart_state(process_name)
                    if state.get("pending_token") != request_token:
                        return
                    if expected_health_generation is not None and (
                        state.get("readiness_state") != "unhealthy"
                        or state.get("last_healthy_generation", 0)
                        > expected_health_generation
                    ):
                        state["pending"] = False
                        state["pending_process"] = None
                        state["pending_token"] = None
                        state["next_restart_time"] = None
                        return
                if (
                    self.shutting_down
                    or self._is_restart_disabled(process_name)
                    or self._migration_blocks_auto_restart(process_name)
                    or not self._get_service_restart_policy(process_name)
                ):
                    self._clear_pending_restart(process_name, request_token)
                    return
                with self.process_registry_lock:
                    current_process = self.process_names.get(internal_name)
                if (
                    current_process is not None
                    and current_process is not expected_process
                ):
                    self._clear_pending_restart(process_name, request_token)
                    self.logger.info(
                        "Auto-restart canceled for %s because its managed process changed while pending.",
                        process_name,
                    )
                    return
                if current_process is not None:
                    try:
                        stop_error = _process_stop_error(
                            self.stop_process(
                                process_name,
                                disable_restart=False,
                                expected_process=expected_process,
                                verify_expected_process=True,
                            )
                        )
                    except Exception:
                        stop_error = "Service shutdown failed; inspect backend logs."
                    if stop_error in {
                        "The managed service process changed before shutdown.",
                        "The managed service process changed before forced shutdown.",
                    }:
                        self._clear_pending_restart(process_name, request_token)
                        self.logger.info(
                            "Auto-restart canceled for %s because its managed process changed while pending.",
                            process_name,
                        )
                        return
                    if stop_error:
                        message = (
                            f"Could not stop {process_name} safely before auto-restart: "
                            f"{stop_error}"
                        )
                        with self.auto_restart_lock:
                            state = self._get_restart_state(process_name)
                            if state.get("pending_token") != request_token:
                                return
                            state["restart_attempts"] += 1
                            state["recent_attempts"].append(time.time())
                            state["restart_failures"] += 1
                            state["last_failure_reason"] = message
                            state["pending"] = False
                            state["pending_process"] = None
                            state["pending_token"] = None
                            state["next_restart_time"] = None
                        self.logger.error(message)
                        notify_event(
                            "service.auto_restart.failed",
                            "critical",
                            f"Auto-restart failed for {process_name}",
                            redact_sensitive_log_data(message),
                            service_name=process_name,
                        )
                        return

                with self.process_registry_lock:
                    current_process = self.process_names.get(internal_name)
                if (
                    current_process is not None
                    and current_process is not expected_process
                ):
                    self._clear_pending_restart(process_name, request_token)
                    return
                with self.auto_restart_lock:
                    state = self._get_restart_state(process_name)
                    if state.get("pending_token") != request_token:
                        return
                    state["restart_attempts"] += 1
                    state["recent_attempts"].append(time.time())

                notify_event(
                    "service.auto_restart.attempt",
                    "warning",
                    f"Auto-restarting {process_name}",
                    f"DUMB is attempting to restart the service after: {reason}",
                    service_name=process_name,
                )

                success, error = self.start_process(process_name)
                with self.auto_restart_lock:
                    state = self._get_restart_state(process_name)
                    if state.get("pending_token") == request_token:
                        state["pending"] = False
                        state["pending_process"] = None
                        state["pending_token"] = None
                        state["next_restart_time"] = None
                        if success:
                            state["awaiting_recovery"] = True
                            state["readiness_state"] = "starting"
                            state["ready_at"] = None
                        else:
                            state["restart_failures"] += 1
                            state["last_failure_reason"] = error
            if success:
                self.logger.warning(
                    "Auto-restart launched %s after failure; waiting for health verification.",
                    process_name,
                )
            else:
                self.logger.error(f"Auto-restart failed for {process_name}: {error}")
                notify_event(
                    "service.auto_restart.failed",
                    "critical",
                    f"Auto-restart failed for {process_name}",
                    redact_sensitive_log_data(str(error or "Unknown restart failure")),
                    service_name=process_name,
                )

        threading.Thread(
            target=do_restart, daemon=True, name=f"auto-restart-{process_name}"
        ).start()

    def _collect_config_ports(self, config):
        ports = set()
        for key in ("port", "frontend_port", "backend_port", "webdav_port"):
            value = config.get(key)
            if isinstance(value, int):
                ports.add(value)
        env = config.get("env", {})
        for key in ("PORT", "FRONTEND_PORT", "BACKEND_PORT", "WEBDAV_PORT"):
            value = env.get(key)
            if isinstance(value, str) and value.isdigit():
                ports.add(int(value))
        return sorted(ports)

    def _normalize_host(self, host):
        if not host or host in {"0.0.0.0", "::"}:
            return "127.0.0.1"
        return host

    def _is_port_open(self, host, port, timeout=1.5):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _get_process_context(self, process_name):
        if not CONFIG_MANAGER:
            return None, None
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        if not key and not instance_name:
            return None, None
        return key, CONFIG_MANAGER.get_instance(instance_name, key)

    def _get_silo_context(self, process_name):
        try:
            key, config = self._get_process_context(process_name)
        except (AttributeError, TypeError, ValueError):
            return None, None
        return (
            (key, config)
            if key == "silo" and isinstance(config, dict)
            else (None, None)
        )

    def _check_process_health(self, process_name, pid):
        health = self.get_process_health(process_name, pid)
        details = health.get("details")
        pending_probe = isinstance(details, dict) and details.get("pending") is True
        if health["status"] == "starting":
            return None, health["reason"], pending_probe
        # A degraded fallback can carry an explicit false health bit after a
        # probe timeout; restart and startup readiness must honor that decision.
        return (
            health.get("healthy", health["status"] != "unhealthy"),
            health["reason"],
            pending_probe,
        )

    def get_process_health(self, process_name, pid, force_probe=False):
        if not pid or not psutil.pid_exists(pid):
            return {
                "status": "unhealthy",
                "healthy": False,
                "reason": "Process PID not running",
                "details": {"probe": "process"},
            }

        try:
            proc = psutil.Process(pid)
            process_identity = (pid, proc.create_time())
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return {
                    "status": "unhealthy",
                    "healthy": False,
                    "reason": "Process not healthy",
                    "details": {"probe": "process"},
                }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return {
                "status": "unhealthy",
                "healthy": False,
                "reason": "Process could not be inspected",
                "details": {"probe": "process"},
            }

        config_key, config = self._get_process_context(process_name)
        if not config:
            return {
                "status": "healthy",
                "healthy": True,
                "reason": None,
                "details": {"probe": "process"},
            }

        host = self._normalize_host(config.get("host"))
        ports = (
            [config.get("port", 8070)]
            if config_key == "silo"
            else self._collect_config_ports(config)
        )
        for port in ports:
            if not self._is_port_open(host, port):
                return {
                    "status": "unhealthy",
                    "healthy": False,
                    "reason": f"Port {host}:{port} not responding",
                    "details": {
                        "probe": "port",
                        "host": host,
                        "port": port,
                    },
                }

        monitor = getattr(self, "service_health_monitor", None)
        if monitor is None:
            monitor = ServiceHealthMonitor(logger=getattr(self, "logger", None))
            self.service_health_monitor = monitor
        try:
            application_health = monitor.check(
                config_key,
                process_name,
                config,
                process_identity=process_identity,
                force=force_probe,
            )
        except Exception as error:
            self.logger.warning(
                "Application health probe failed safely for %s: %s",
                process_name,
                type(error).__name__,
            )
            timed_out = isinstance(error, TimeoutError)
            return {
                "status": "unhealthy" if config_key == "silo" else "degraded",
                "healthy": config_key != "silo" and not timed_out,
                "reason": (
                    "Application health probe timed out; using process and port "
                    "checks without marking the application healthy"
                    if timed_out
                    else "Application health probe could not be evaluated; "
                    "using process and port checks"
                ),
                "details": {
                    "probe": "application",
                    "error_type": type(error).__name__,
                },
            }
        if application_health is not None:
            return application_health
        if config_key == "silo":
            return {
                "status": "unhealthy",
                "healthy": False,
                "reason": "Silo native readiness could not be evaluated.",
                "details": {"probe": "application"},
            }

        return {
            "status": "healthy",
            "healthy": True,
            "reason": None,
            "details": {
                "probe": "process_and_ports",
                "ports": ports,
            },
        }

    def get_restart_stats(self, process_name):
        policy = self._get_service_restart_policy(process_name)
        if policy:
            unhealthy_threshold = policy.get("unhealthy_threshold", 3)
        else:
            unhealthy_threshold = self._get_auto_restart_config().get(
                "unhealthy_threshold", 3
            )
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            return {
                "restart_attempts": state["restart_attempts"],
                "restart_successes": state["restart_successes"],
                "restart_failures": state["restart_failures"],
                "recent_restart_attempts": len(state["recent_attempts"]),
                "pending": state["pending"],
                "next_restart_time": state["next_restart_time"],
                "disabled": state["disabled"],
                "last_restart_time": state["last_restart_time"],
                "last_failure_reason": state["last_failure_reason"],
                "last_exit_time": state["last_exit_time"],
                "last_exit_reason": state["last_exit_reason"],
                "unhealthy_count": state["unhealthy_count"],
                "unhealthy_threshold": unhealthy_threshold,
                "readiness_state": state.get("readiness_state", "pending"),
                "ready_at": state.get("ready_at"),
                "awaiting_recovery": state.get("awaiting_recovery", False),
            }
