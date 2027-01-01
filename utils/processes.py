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
from utils.resource_pressure import (
    pressure_snapshot,
    recovery_decision,
    recovery_status,
    watch_pressure,
    SAMPLE_SECONDS,
)
from utils.restart_queue import RestartQueue
from utils.startup_readiness import (
    CURRENT_READINESS_MAX_AGE_SECONDS,
    current_readiness_state,
    new_startup_id,
    readiness_roster,
    readiness_service_catalog,
    service_configuration_identity,
    retained_service_display,
    snapshot_context_is_current,
    snapshot_is_fresh,
    startup_failure_fingerprint,
    startup_history_subject,
)
from utils.service_lifecycle import ServiceLifecycleBusy
import copy
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager, nullcontext
from queue import Empty, SimpleQueue
from urllib.parse import urlsplit
import shlex, os, time, signal, threading, subprocess, sys, uvicorn, socket, psutil, requests
import pwd
from json import dump

_SUPERSEDED_STOP = (False, "Automatic stop was superseded.")

STARTUP_TERMINAL_PHASES = {"ready", "degraded", "recovery_required", "shutting_down"}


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
            cls._instance._start_child_reaper()
            signal.signal(signal.SIGTERM, cls._instance.shutdown)
            signal.signal(signal.SIGINT, cls._instance.shutdown)
            signal.signal(signal.SIGCHLD, cls._instance.reap_zombies)
        return cls._instance

    def init_attributes(self, logger):
        self.logger = logger
        self.processes = {}
        self.process_names = {}
        self._process_registry_lock = threading.RLock()
        self._child_reap_requests = SimpleQueue()
        self._child_reaper_thread = None
        self.external_processes = {}
        self._native_compatibility_proxies = {}
        self.subprocess_loggers = {}
        self._global_stdout = ""
        self._global_stderr = ""
        self._global_returncode = None
        self._thread_state = threading.local()
        self.shutting_down = False
        self.setup_tracker = set()
        self.setup_tracker_lock = threading.Lock()
        self.auto_restart_state = {}
        self.auto_restart_lock = threading.RLock()
        self._restart_queue = RestartQueue()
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

    def get_startup_status(self, *, deadline=None):
        refreshed = (
            self._refresh_startup_readiness()
            if deadline is None
            else self._refresh_startup_readiness(deadline=deadline)
        )
        status = self._startup_status_view()
        if deadline is not None:
            status["scan_confirmed"] = refreshed
        return status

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
            services = copy.deepcopy(self.startup_current_services)
            partial_current = (
                isinstance(current, dict)
                and current.get("scan_complete") is False
                and snapshot_context_is_current(current, context, now)
            )
            if not fresh and not partial_current:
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

    def _refresh_startup_readiness(self, *, force=False, blocking=False, deadline=None):
        if force and deadline is None:
            deadline = time.monotonic() + CURRENT_READINESS_MAX_AGE_SECONDS
        if deadline is not None and time.monotonic() >= deadline:
            return False
        if blocking and deadline is not None:
            acquired = self.startup_refresh_lock.acquire(
                timeout=max(0.0, deadline - time.monotonic())
            )
        else:
            acquired = self.startup_refresh_lock.acquire(blocking=blocking)
        if not acquired:
            return False

        # A timed-out scan returns an inconclusive result promptly, but still
        # owns the scan slot until its running probes settle. No accumulating
        # executors and no late publication of abandoned results.
        release_guard = threading.Lock()
        outstanding = 0
        scan_returned = False
        release_deferred = False

        def probe_settled(_future):
            nonlocal outstanding
            with release_guard:
                outstanding -= 1
                if scan_returned and outstanding == 0:
                    self.startup_refresh_lock.release()

        try:
            context = self._startup_context()
            if force and (
                context["phase"] not in {"ready", "degraded"} or self.shutting_down
            ):
                return False
            checked_at = time.time()
            if force:
                self.service_health_monitor.invalidate(context["expected_services"])
            services, identities = {}, {}
            pending_names = set()

            def unavailable(name):
                return (
                    name,
                    {
                        "state": "pending",
                        "reason": "Readiness check has not completed within its budget.",
                        "health_details": {"pending": True},
                    },
                    {"state": "pending", "pid": None, "process_created_at": None},
                )

            def probe(name):
                if deadline is not None and time.monotonic() >= deadline:
                    return unavailable(name)
                pid, _process = self._find_process_entry(name)
                before_created = None
                try:
                    if pid:
                        before_created = psutil.Process(pid).create_time()
                except (psutil.Error, OSError):
                    pass
                try:
                    if force or deadline is not None:
                        details = dict(
                            self.get_service_readiness(
                                name, fresh=force, deadline=deadline
                            )
                        )
                    else:
                        details = dict(self.get_service_readiness(name))
                    if deadline is not None and time.monotonic() >= deadline:
                        return unavailable(name)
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
                    },
                )

            # One bounded, non-overlapping scan. Sequential native timeouts can
            # otherwise age the first result past the freshness limit before a
            # large stack finishes. Never move checked_at to the end of a scan.
            executor = ThreadPoolExecutor(
                max_workers=min(32, len(context["expected_services"]) or 1),
                thread_name_prefix="startup-readiness-probe",
            )
            futures = {}
            pending_futures = set()
            submission_complete = False

            def submit_probe(name):
                # A pool can enqueue work before starting its next thread fails.
                # Do not run a probe unless we own its future for cleanup.
                recorded = threading.Event()

                def run():
                    recorded.wait()
                    if name in futures:
                        return probe(name)

                try:
                    futures[name] = executor.submit(run)
                finally:
                    recorded.set()

            try:
                try:
                    for name in context["expected_services"]:
                        submit_probe(name)
                    submission_complete = True
                except (OSError, RuntimeError) as error:
                    self.logger.warning(
                        "Readiness probe submission failed (%s).", type(error).__name__
                    )
                    return False
                if deadline is None:
                    completed = set(futures.values())
                else:
                    completed, pending_futures = wait(
                        futures.values(),
                        timeout=max(0.0, deadline - time.monotonic()),
                    )
                for expected_name, future in futures.items():
                    name, details, identity = (
                        future.result()
                        if future in completed
                        else unavailable(expected_name)
                    )
                    if (details.get("health_details") or {}).get("pending"):
                        pending_names.add(name)
                        details["state"] = "pending"
                        identity["state"] = "pending"
                    services[name] = details
                    identities[name] = identity
            finally:
                if not submission_complete:
                    pending_futures = set(futures.values())
                if pending_futures or not submission_complete:
                    for future in pending_futures:
                        future.cancel()
                    inflight = [
                        future for future in pending_futures if not future.done()
                    ]
                    if inflight:
                        outstanding = len(inflight)
                        release_deferred = True
                        for future in inflight:
                            future.add_done_callback(probe_settled)
                    executor.shutdown(wait=False, cancel_futures=True)
                else:
                    executor.shutdown(wait=True)
            current = {
                "protocol": 1,
                "startup_id": context["startup_id"],
                "phase": context["phase"],
                "checked_at": checked_at,
                "scan_complete": not pending_names,
                "expected_services": context["expected_services"],
                "boot_expected_services": context["boot_expected_services"],
                "roster_verified": context["roster_verified"],
                "roster_sha256": context["roster_sha256"],
                "history_sha256": startup_failure_fingerprint(context["failures"]),
                "services": identities,
                "state": current_readiness_state(
                    context["phase"],
                    context["expected_services"],
                    context["failures"],
                    identities,
                    boot_expected=context["boot_expected_services"],
                    roster_verified=context["roster_verified"],
                ),
            }
            if pending_names and context["phase"] in {"ready", "degraded"}:
                current["state"] = "unknown"
            with self.startup_lock:
                if self._startup_context() != context or self.shutting_down:
                    return False
                previous = self.startup_current_readiness or {}
                if pending_names and snapshot_context_is_current(
                    previous, context, checked_at
                ):
                    previous_identities = previous.get("services", {})
                    previous_details = self.startup_current_services or {}
                    for name in pending_names:
                        old_details = dict(previous_details.get(name) or {})
                        if "checked_at" not in old_details:
                            old_details["checked_at"] = previous.get("checked_at")
                        retained = retained_service_display(
                            previous_identities.get(name),
                            old_details,
                            identities[name],
                            checked_at,
                        )
                        if retained is not None:
                            services[name]["retained_display"] = retained
                if (previous.get("state") == "ready") != (current["state"] == "ready"):
                    self.startup_recovery_generation += 1
                self.startup_current_readiness = current
                self.startup_current_services = services
            self._write_startup_state()
            return not pending_names
        finally:
            if release_deferred:
                with release_guard:
                    scan_returned = True
                    if outstanding == 0:
                        self.startup_refresh_lock.release()
            else:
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
        for pid, info in list(self.processes.items()):
            if self._normalize_process_name(info.get("name")) == target:
                return pid, info.get("process_obj")
        for name, pid in list(self.external_processes.items()):
            if self._normalize_process_name(name) == target:
                return pid, None
        return None, None

    def get_service_readiness(self, process_name, *, fresh=False, deadline=None):
        def unconfirmed(reason):
            return {
                "state": "pending",
                "reason": reason,
                "health_details": {"pending": True},
            }

        if deadline is not None and time.monotonic() >= deadline:
            return unconfirmed("Readiness check exceeded its budget.")
        pid, process = self._find_process_entry(process_name)
        if not pid:
            with self.startup_lock:
                reason = self.startup_failures.get(process_name)
            if reason:
                return {"state": "failed", "reason": reason}
            return {"state": "pending", "reason": "Process has not started."}
        if process is not None and process.poll() is not None:
            return {"state": "failed", "reason": "Process exited during startup."}
        key, config = self._get_silo_context(process_name)
        if key == "silo":
            try:
                silo_created = psutil.Process(pid).create_time()
                silo_config = copy.deepcopy(config)
                with self.auto_restart_lock:
                    silo_generation = self._get_restart_state(process_name).get(
                        "generation", 0
                    )
            except (psutil.Error, OSError):
                return unconfirmed("Silo process identity could not be verified.")

        def silo_is_current():
            current_pid, current_process = self._find_process_entry(process_name)
            current_key, current_config = self._get_silo_context(process_name)
            if (
                current_pid != pid
                or current_process is not process
                or current_key != "silo"
                or current_config != silo_config
                or (deadline is not None and time.monotonic() >= deadline)
            ):
                return False
            try:
                if psutil.Process(pid).create_time() != silo_created:
                    return False
            except (psutil.Error, OSError):
                return False
            with self.auto_restart_lock:
                return (
                    self._get_restart_state(process_name).get("generation", 0)
                    == silo_generation
                )

        health = (
            self.get_process_health(process_name, pid, fresh=True)
            if fresh
            else self.get_process_health(process_name, pid)
        )
        if deadline is not None and time.monotonic() >= deadline:
            return unconfirmed("Readiness check exceeded its budget.")
        health_status = health["status"]
        if key == "silo":
            if not silo_is_current():
                return unconfirmed(
                    "Silo process or configuration changed during readiness checks."
                )
            from utils.silo_lifecycle import mark_silo_healthy, read_silo_receipt

            try:
                receipt = read_silo_receipt(silo_config)
                if receipt.get("status") == "recovery_required":
                    return {
                        "state": "failed",
                        "reason": "Silo startup requires manual database/runtime recovery; review its retained receipt.",
                    }
                if health_status in {"healthy", "degraded"}:
                    if not silo_is_current():
                        return unconfirmed(
                            "Silo process or configuration changed during readiness checks."
                        )
                    mark_silo_healthy(silo_config)
                    if not silo_is_current():
                        return unconfirmed(
                            "Silo process or configuration changed during readiness checks."
                        )
                    with self.auto_restart_lock:
                        state = self._get_restart_state(process_name)
                        if state.get("generation", 0) != silo_generation:
                            return unconfirmed(
                                "Silo process or configuration changed during readiness checks."
                            )
                        state["ready_at"] = state.get("ready_at") or time.time()
                        state["readiness_state"] = "ready"
            except (OSError, ValueError):
                return {
                    "state": "failed",
                    "reason": "Silo recovery state could not be verified.",
                }
        return {
            "state": (
                "ready" if health_status in {"healthy", "degraded"} else "starting"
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
            status = self.get_startup_status(deadline=deadline)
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
            if status.get("scan_confirmed") is False and not last_pending:
                reason = "Startup readiness could not be verified before the deadline."
                last_pending = {
                    name: reason
                    for name in status["services"]
                    if name not in launch_failures
                }
                if not last_pending and not launch_failures:
                    last_pending["DUMB"] = reason
            if not last_pending:
                stable_since = stable_since or time.monotonic()
                now = time.monotonic()
                if now <= deadline and now - stable_since >= max(
                    0, float(stabilization_seconds)
                ):
                    return launch_failures
            else:
                stable_since = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if launch_failures or last_pending:
                    return {**launch_failures, **last_pending}
                # A late ready result still needs the configured stability window.
                # Attribute the missed window to the actual services so fresh
                # observations can subsequently clear the degraded state.
                return {
                    name: "Startup readiness did not stabilize before the deadline."
                    for name in status["services"]
                } or {
                    "DUMB": "Startup readiness could not be verified before the deadline."
                }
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
        running_processes = {
            process_info["name"]: pid for pid, process_info in self.processes.items()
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
        self.external_processes[process_name] = pid
        self._update_running_processes_file()

    def unregister_external_process(self, process_name):
        if process_name in self.external_processes:
            del self.external_processes[process_name]
            self._update_running_processes_file()

    def _reconcile_cli_battery_runtime(self, cli_config):
        battery = CONFIG_MANAGER.get("cli_battery", {}) or {}
        if not cli_battery_is_managed(cli_config, battery):
            return True, None
        topology = cli_battery_topology(cli_config)
        battery_name = battery.get("process_name") or "CLI Battery"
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
        """Admit a managed process start unless service cleanup owns lifecycle."""
        with self._service_lifecycle_lock:
            if self._service_reset_in_progress:
                return (
                    False,
                    "A service removal is cleaning managed files; process starts are temporarily blocked.",
                )
            self._service_start_inflight += 1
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
                    process_details = {
                        details.get("internal_name"): details.get("name")
                        for details in list(self.processes.values())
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
        compatibility_proxy = None
        subprocess_logger = None
        logging_child = None
        registered = False
        retained_rclone = None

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
            if internal_name in self.process_names:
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
                if not (prepared_only and key == "rclone"):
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

            if prepared_only and key == "rclone":
                from utils.infinidysk_v2_rclone import (
                    REFUSED,
                    prepared_rclone_launch,
                    prepared_webdav_environment,
                    verify_prepared_rclone,
                )

                original = config_for_wait
                try:
                    command, config_for_wait = prepared_rclone_launch(
                        CONFIG_MANAGER, instance_name, config_for_wait, command
                    )
                    if config_for_wait is not original:
                        retained_rclone = copy.deepcopy(original)
                except (OSError, TypeError, ValueError, KeyError):
                    return False, REFUSED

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
            if retained_rclone is not None:
                try:
                    verify_prepared_rclone(
                        CONFIG_MANAGER,
                        instance_name,
                        retained_rclone,
                        command,
                        config_for_wait,
                        process_env,
                    )
                    process_env.update(prepared_webdav_environment(CONFIG_MANAGER))
                except (OSError, TypeError, ValueError, KeyError):
                    return False, REFUSED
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
                    from utils.rclone_command import without_log_file

                    command = without_log_file(command)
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
            # Reconcile only known, dedicated settings directories, not arbitrary
            # bind paths or everything owned by a service. Never run from scans.
            if (
                not prepared_only
                and key
                and isinstance(config_for_wait, dict)
                and config_for_wait.get("config_dir") == config_dir
            ):
                from utils.settings_inheritance import protect_settings_directory

                protect_settings_directory(
                    key,
                    config_for_wait,
                    getattr(CONFIG_MANAGER, "config", None),
                    self.logger,
                )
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

                with self._process_registry_lock:
                    previous = self._native_compatibility_proxies.pop(
                        internal_name, None
                    )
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
                compatibility_proxy = proxy

            # Do not start competing pipe readers until the immediate-exit
            # check has had a chance to capture short-lived helper failures.
            # Starting these threads first can consume compiler stderr before
            # _check_immediate_exit_and_log reads it, leaving setup callers
            # with an empty error message.
            if enable_subprocess_logging:
                logging_child = process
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

            with self._process_registry_lock:
                if compatibility_proxy is not None:
                    self._native_compatibility_proxies[internal_name] = (
                        compatibility_proxy
                    )
                if subprocess_logger is not None:
                    self.subprocess_loggers[internal_name] = subprocess_logger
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
                registered = True
            if key:
                with self.auto_restart_lock:
                    self._get_restart_state(internal_name)[
                        "started_monotonic"
                    ] = time.monotonic()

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
            # Also own the pre-registration child if attaching its log readers failed.
            rollback_child = native_child
            if rollback_child is None and not registered:
                rollback_child = logging_child
            if rollback_child is not None:
                with self._process_registry_lock:
                    if self.process_names.get(internal_name) is rollback_child:
                        self.process_names.pop(internal_name, None)
                        proxy = self._native_compatibility_proxies.pop(
                            internal_name, None
                        )
                        native_logger = self.subprocess_loggers.pop(internal_name, None)
                    else:
                        proxy = compatibility_proxy if not registered else None
                        native_logger = subprocess_logger if not registered else None
                    info = self.processes.get(rollback_child.pid)
                    if info is not None and info.get("process_obj") is rollback_child:
                        self.processes.pop(rollback_child.pid, None)
                # Reap first: log readers may be blocked waiting for the child's pipes.
                try:
                    if rollback_child.poll() is None:
                        self._signal_process_group(rollback_child, signal.SIGTERM)
                        try:
                            rollback_child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            self._signal_process_group(rollback_child, signal.SIGKILL)
                            rollback_child.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    self.logger.error(
                        "Native startup rollback could not verify child termination"
                    )
                try:
                    if proxy is not None:
                        proxy.close()
                except Exception:
                    self.logger.warning(
                        "Could not close the startup compatibility proxy."
                    )
                if native_logger is not None:
                    for stop in (
                        native_logger.stop_logging_stdout,
                        native_logger.stop_monitoring_stderr,
                    ):
                        try:
                            stop(timeout=0)
                        except Exception:
                            self.logger.warning("Could not stop a startup log reader.")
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

    def _start_child_reaper(self):
        if self._child_reaper_thread is not None:
            return

        def run():
            retry_pending = False
            while True:
                try:
                    requested = self._child_reap_requests.get(
                        timeout=1 if retry_pending else None
                    )
                except Empty:
                    # A different Popen observer collected the exit but may
                    # not have recorded its return code yet. Retry even when
                    # the automatic restart monitor is disabled.
                    requested = True
                if not requested:
                    return
                # Coalesce bursts while still bounding work per sweep. SIGCHLD
                # may arrive for a short-lived helper owned by another caller.
                stop_after_sweep = False
                for _ in range(256):
                    try:
                        if not self._child_reap_requests.get_nowait():
                            stop_after_sweep = True
                            break
                    except Empty:
                        break
                try:
                    retry_pending = self._reap_tracked_children()
                except Exception as error:
                    self.logger.error(
                        "Tracked child reaping failed (%s)", type(error).__name__
                    )
                if stop_after_sweep:
                    return

        self._child_reaper_thread = threading.Thread(
            target=run, daemon=True, name="tracked-child-reaper"
        )
        self._child_reaper_thread.start()

    def _stop_child_reaper(self):
        worker = self._child_reaper_thread
        if worker is not None:
            self._child_reap_requests.put(False)
            if worker is not threading.current_thread():
                worker.join(timeout=1)

    def reap_zombies(self, signum, frame):
        if signum == signal.SIGCHLD:
            # CPython SimpleQueue.put is reentrant and never blocks on a
            # capacity limit. No process registry, logger or lifecycle work
            # runs in the Python signal handler.
            self._child_reap_requests.put(True)
            return
        self._reap_tracked_children()

    def _reap_tracked_children(self):
        # Observe only children launched and tracked by this controller. A raw
        # waitpid races with Popen.wait()/poll() and can steal their exit status.
        # WNOWAIT observes an exit without consuming it; Popen owns collection.
        # If another observer collected it, only the recorded returncode is
        # evidence of exit. Retry a pending observation without depending on
        # watchdog/restart eligibility or interpreting ECHILD as an exit code.
        retry_pending = False
        with self._process_registry_lock:
            tracked = [
                (pid, identity, identity.get("process_obj"))
                for pid, identity in self.processes.items()
            ]
        for pid, identity, process_obj in tracked:
            if process_obj is None:
                continue
            with self._process_registry_lock:
                if (
                    self.processes.get(pid) is not identity
                    or identity.get("process_obj") is not process_obj
                ):
                    continue
                if process_obj.returncode is None:
                    try:
                        observed = os.waitid(
                            os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        )
                    except ChildProcessError:
                        # Another waiter may hold the Popen wait lock after
                        # reaping but before recording the return code.
                        retry_pending |= process_obj.returncode is None
                    else:
                        if observed is not None:
                            process_obj.poll()
                            retry_pending |= process_obj.returncode is None
                if process_obj.returncode is None:
                    continue
            self._retire_child(
                pid, expected_info=identity, expected_process=process_obj
            )
        return retry_pending

    def _retire_child(self, pid, *, expected_info=None, expected_process=None):
        with self._process_registry_lock:
            current_info = self.processes.get(pid)
            if (expected_info is not None and current_info is not expected_info) or (
                expected_process is not None
                and (
                    current_info is None
                    or current_info.get("process_obj") is not expected_process
                )
            ):
                return
            process_info = self.processes.pop(pid, None)
            if process_info is None:
                return
            process_name = process_info.get("name")
            internal_name = process_info.get("internal_name", process_name)
            process_obj = process_info.get("process_obj")
            managed_service = bool(process_info.get("managed_service"))
            if self.process_names.get(internal_name) is not process_obj:
                self._intentional_stop_pids.discard(pid)
                return
            proxy = self._native_compatibility_proxies.pop(internal_name, None)
            subprocess_logger = self.subprocess_loggers.pop(internal_name, None)
            intentional_stop = pid in self._intentional_stop_pids
            self._intentional_stop_pids.discard(pid)
            exit_code = process_obj.returncode if process_obj else None
            self.process_names.pop(internal_name, None)
        if proxy is not None:
            proxy.close()
        if subprocess_logger is not None:
            subprocess_logger.stop_logging_stdout(timeout=0)
            subprocess_logger.stop_monitoring_stderr(timeout=0)
        self.logger.debug(
            f"Reaped zombie process with PID: {pid}, "
            f"Description: {process_info.get('description', 'Unknown')}"
        )
        if (
            process_name
            and managed_service
            and not intentional_stop
            and not self.shutting_down
            and self.process_names.get(internal_name) is None
        ):
            reason = (
                f"Exited with code {exit_code}" if exit_code is not None else "Exited"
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
            self._maybe_schedule_restart(process_name, reason)

    def _detach_stopped_process(self, internal_name, process):
        # A signal-driven shutdown can wait for stop workers while the
        # interrupted thread owns the registry lock. Do not block those
        # workers on it. Ordinary waits/stops serialize with registration.
        guard = nullcontext() if self.shutting_down else self._process_registry_lock
        with guard:
            info = self.processes.get(process.pid)
            if info is not None and info.get("process_obj") is process:
                self.processes.pop(process.pid, None)
            current = self.process_names.get(internal_name)
            if current is not None and current is not process:
                return False, None, None
            if current is None:
                return True, None, None
            logger = self.subprocess_loggers.pop(internal_name, None)
            proxy = self._native_compatibility_proxies.pop(internal_name, None)
            self.process_names.pop(internal_name, None)
            return True, logger, proxy

    def wait(self, process_name):
        if self.shutting_down:
            self.logger.debug(f"Skipping wait for {process_name} due to shutdown mode.")
            return

        internal_name = self._prefixed_name(process_name)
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
            _, logger, proxy = self._detach_stopped_process(internal_name, process)
            if logger is not None:
                logger.stop_logging_stdout()
                logger.stop_monitoring_stderr()
            if proxy is not None:
                proxy.close()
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
        from utils.infinidysk_v2_fuse_tuning import cancel_fuse_tuning

        if (
            expected_process is not None
            and self.process_names.get(process_name) is not expected_process
        ):
            return _SUPERSEDED_STOP
        if not cancel_fuse_tuning(self, process_name):
            self.logger.error(
                "Native stop refused because its FUSE tuning helper could not be reaped."
            )
            return (
                False,
                "FUSE tuning helper termination requires review; the native process was not signalled.",
            )
        intentional_pid = None
        readiness_stop = None
        try:
            process_description = process_name
            self.logger.info(f"Initiating shutdown for {process_description}")

            internal_name = (
                process_name
                if process_name in self.process_names
                else self._prefixed_name(process_name)
            )
            process = self.process_names.get(internal_name)
            if expected_process is not None and process is not expected_process:
                return _SUPERSEDED_STOP
            if disable_restart:
                self._set_restart_disabled(internal_name, True)
            if process:
                if expected_process is None:
                    intentional_pid = process.pid
                    self._intentional_stop_pids.add(intentional_pid)
                policy_name = process_name
                if (
                    internal_name in self.process_names
                    and internal_name != process_name
                ):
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
                if expected_process is not None:
                    # Until the final guard admits an automatic signal, an exit
                    # is spontaneous. The reaper must be free to queue it on
                    # the pending worker even during shutdown policy lookup.
                    if (
                        self._is_restart_disabled(internal_name)
                        or self._blocked_in_io(process)
                        or self.process_names.get(internal_name) is not process
                    ):
                        return _SUPERSEDED_STOP
                    intentional_pid = process.pid
                    self._intentional_stop_pids.add(intentional_pid)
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
                detached, logger, proxy = self._detach_stopped_process(
                    internal_name, process
                )
                if not detached:
                    return False, "Service instance changed during shutdown."
                if logger is not None:
                    logger.stop_logging_stdout()
                    logger.stop_monitoring_stderr()
                    self.logger.debug(f"Stopped logging for {process_description}")
                if proxy is not None:
                    proxy.close()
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
        for info in self.processes.values():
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
        self._stop_child_reaper()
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

    def _monitor_service(self, name, process, policy, in_grace):
        with self.auto_restart_lock:
            state = self._get_restart_state(name)
            if state["pending"]:
                return False
            generation = state.get("generation", 0)
            rechecking = bool(state.get("defer_until"))
        health = (
            self.get_process_health(name, process.pid, fresh=True)
            if rechecking
            else self.get_process_health(name, process.pid)
        )
        if self.process_names.get(name) is not process or self._is_restart_disabled(
            name
        ):
            return False
        return self._evaluate_observation(
            name, process, policy, health, in_grace=in_grace, generation=generation
        )

    @staticmethod
    def _blocked_in_io(process):
        try:
            return psutil.Process(process.pid).status() == psutil.STATUS_DISK_SLEEP
        except (psutil.Error, OSError):
            return False

    def _evaluate_observation(
        self,
        name,
        process,
        policy,
        health,
        *,
        in_grace=False,
        final=False,
        generation=None,
    ):
        """True only when this exact observation warrants a restart."""
        details = health.get("details") or {}
        if (
            details.get("pending")
            or details.get("probe") == "application"
            and details.get("error_type")
        ):
            return False
        if health["status"] in {"healthy", "degraded"}:
            self._record_healthcheck_result(
                name,
                True,
                health["reason"],
                policy,
                expected=process,
                generation=generation,
            )
            return False
        if health["status"] == "starting":
            key, _ = CONFIG_MANAGER.find_key_for_process(name)
            if key in {"silo", "infinidysk"} or str(
                details.get("reported_status", "")
            ).casefold() in {"migration", "migrating"}:
                # These services can report a long-running data migration.
                return self._record_healthcheck_result(
                    name,
                    None,
                    health["reason"],
                    policy,
                    expected=process,
                    generation=generation,
                )
        blocked = self._blocked_in_io(process)
        with self._process_registry_lock, self.auto_restart_lock:
            if not self._health_observation_current(name, process, generation):
                return False
            state = self._get_restart_state(name)
            incident = state.get("pressure_incident")
            decision = recovery_decision(
                state, policy, health, blocked=blocked, in_grace=in_grace
            )
            state["recovery"] = decision
            if decision:
                status = decision["state"]
                if status in {"deferred", "blocked"} and incident != "blocked":
                    state["pressure_incident"] = status
                if not final and status in {"blocked", "deferred"}:
                    # Keep the configured failure threshold even if the
                    # pressure budget is shorter than a normal retry interval.
                    state["unhealthy_count"] = min(
                        state["unhealthy_count"] + 1,
                        max(0, policy.get("unhealthy_threshold", 3) - 1),
                    )
                state["readiness_state"] = (
                    "starting" if status == "starting" else "degraded"
                )
            else:
                status = None
        if (status == "blocked" and incident != "blocked") or (
            status == "deferred" and not incident
        ):
            notify_event(
                "service.auto_restart.suppressed",
                "warning" if status == "deferred" else "critical",
                f"Automatic recovery {status} for {name}",
                decision["reason"],
                service_name=name,
            )
        if status in {"blocked", "deferred", "starting"}:
            return False
        if final:
            return True
        return self._record_healthcheck_result(
            name,
            False,
            health["reason"],
            policy,
            expected=process,
            generation=generation,
        )

    def start_auto_restart_monitor(self):
        if self.auto_restart_thread and self.auto_restart_thread.is_alive():
            return

        def monitor():
            monitor_started_at = None
            sampling = False
            while not self.shutting_down:
                if not self.wait_for_startup_complete(timeout=5):
                    continue
                monitor_started_at = monitor_started_at or time.time()
                cfg = self._get_auto_restart_config()
                if not sampling and cfg.get("pressure"):
                    threading.Thread(
                        target=watch_pressure,
                        args=(self,),
                        name="resource-pressure",
                        daemon=True,
                    ).start()
                    sampling = True
                if not cfg.get("enabled", False):
                    time.sleep(5)
                    continue
                default_grace_period = cfg.get("grace_period_seconds", 30)
                for process_name, process in list(self.process_names.items()):
                    if self.shutting_down:
                        break
                    healthcheck_started = False
                    try:
                        policy = self._get_service_restart_policy(process_name)
                        if not policy:
                            continue
                        if self._is_restart_disabled(process_name) or not process:
                            continue
                        if process.poll() is not None:
                            with self._process_registry_lock:
                                info = self.processes.get(process.pid)
                                current = (
                                    self.process_names.get(process_name) is process
                                    and info is not None
                                    and info.get("process_obj") is process
                                )
                            if current:
                                self._retire_child(
                                    process.pid,
                                    expected_info=info,
                                    expected_process=process,
                                )
                            continue
                        if not policy.get("restart_on_unhealthy", True):
                            continue
                        grace_period = policy.get(
                            "grace_period_seconds", default_grace_period
                        )
                        ready = self._is_ready_for_healthcheck(
                            process_name, grace_period, monitor_started_at
                        )
                        if self.shutting_down or not self._is_healthcheck_due(
                            process_name, policy
                        ):
                            continue
                        healthcheck_started = True
                        should_restart = self._monitor_service(
                            process_name, process, policy, not ready
                        )
                        self._set_last_healthcheck_time(process_name, expected=process)
                        if (
                            should_restart
                            and self.process_names.get(process_name) is process
                        ):
                            self._maybe_schedule_restart(
                                process_name,
                                "Service health checks failed",
                                expected=process,
                            )
                    except Exception as error:
                        self.logger.error(
                            "Auto-restart monitor failed for %s (%s); continuing with remaining services.",
                            process_name,
                            type(error).__name__,
                        )
                        if healthcheck_started:
                            try:
                                self._set_last_healthcheck_time(
                                    process_name, expected=process
                                )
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
                "next_restart_time": None,
                "disabled": False,
                "last_restart_time": None,
                "last_failure_reason": None,
                "last_exit_time": None,
                "last_exit_reason": None,
                "last_healthcheck_time": None,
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
            if (state.get("recovery") or {}).get("next_check_at"):
                interval = min(interval, SAMPLE_SECONDS)
        if not last:
            return True
        return (time.time() - last) >= interval

    def _health_observation_current(self, process_name, expected, generation=None):
        # Caller holds the registry and restart locks for the identity check
        # and corresponding state mutation. No network probe holds them.
        return (
            not self.shutting_down
            and (expected is None or self.process_names.get(process_name) is expected)
            and (
                generation is None
                or self._get_restart_state(process_name).get("generation", 0)
                == generation
            )
        )

    def _set_last_healthcheck_time(self, process_name, *, expected=None):
        with self._process_registry_lock, self.auto_restart_lock:
            if not self._health_observation_current(process_name, expected):
                return
            state = self._get_restart_state(process_name)
            state["last_healthcheck_time"] = time.time()

    def _record_healthcheck_result(
        self, process_name, healthy, reason, policy, *, expected=None, generation=None
    ):
        if healthy is None:
            with self._process_registry_lock, self.auto_restart_lock:
                if not self._health_observation_current(
                    process_name, expected, generation
                ):
                    return False
                state = self._get_restart_state(process_name)
                state["unhealthy_count"] = 0
                state["readiness_state"] = "starting"
            return False

        if healthy:
            key, config = self._get_silo_context(process_name)
            if key == "silo":
                from utils.silo_lifecycle import mark_silo_healthy

                with self._process_registry_lock, self.auto_restart_lock:
                    if not self._health_observation_current(
                        process_name, expected, generation
                    ):
                        return False
                    try:
                        mark_silo_healthy(config)
                    except (OSError, ValueError):
                        self.mark_silo_startup_failure(
                            process_name, "Silo recovery state could not be verified."
                        )
                        return False
            recovered_restart = False
            with self._process_registry_lock, self.auto_restart_lock:
                if not self._health_observation_current(
                    process_name, expected, generation
                ):
                    return False
                state = self._get_restart_state(process_name)
                state["unhealthy_count"] = 0
                state["readiness_state"] = "ready"
                state["ready_at"] = state.get("ready_at") or time.time()
                previous = (state.get("recovery") or {}).get("state")
                recovered = bool(state.pop("pressure_incident", None)) or previous in {
                    "deferred",
                    "blocked",
                    "escalated",
                    "waiting",
                }
                state.pop("defer_until", None)
                state.pop("startup_extension", None)
                if previous == "recovered" and time.monotonic() >= state.get(
                    "recovered_until", 0
                ):
                    state["recovery"] = None
                if recovered or state.get("awaiting_recovery"):
                    state["recovered_until"] = time.monotonic() + 60
                if previous != "recovered":
                    state["recovery"] = (
                        recovery_status(
                            "recovered", "Service recovered without a restart"
                        )
                        if recovered
                        else None
                    )
                if state.get("awaiting_recovery"):
                    state["recovery"] = recovery_status(
                        "recovered", "Restart verified healthy"
                    )
                    state["awaiting_recovery"] = False
                    state["restart_successes"] += 1
                    state["last_restart_time"] = time.time()
                    state["last_failure_reason"] = None
                    recovered_restart = True
            if recovered and not recovered_restart:
                notify_event(
                    "recovery",
                    "success",
                    f"{process_name} recovered",
                    "Health verified without a restart.",
                    service_name=process_name,
                )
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
        with self._process_registry_lock, self.auto_restart_lock:
            if not self._health_observation_current(process_name, expected, generation):
                return False
            state = self._get_restart_state(process_name)
            state["readiness_state"] = "unhealthy"
            state["unhealthy_count"] += 1
            count = state["unhealthy_count"]
            if count >= threshold:
                state["unhealthy_count"] = 0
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

    def _reset_healthcheck_state(self, process_name):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state["unhealthy_count"] = 0
            state["last_healthcheck_time"] = None
            state["recovery"] = None
            state.pop("defer_until", None)
            state.pop("startup_extension", None)
            state["generation"] = state.get("generation", 0) + 1
            state.pop("queued_exit", None)
            state.pop("pressure_incident", None)
            state.pop("started_monotonic", None)
            state["readiness_state"] = "starting"
            state["ready_at"] = None

    def _set_restart_disabled(self, process_name, disabled):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            state["disabled"] = disabled
            if disabled:
                state["generation"] = state.get("generation", 0) + 1
                state["pending"] = False
                state["next_restart_time"] = None
                state.pop("pending_reservation", None)
                state.pop("queued_exit", None)
                state["recovery"] = None
                state.pop("pressure_incident", None)
                state["awaiting_recovery"] = False

    def _is_restart_disabled(self, process_name):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            return state.get("disabled", False)

    def _is_ready_for_healthcheck(
        self, process_name, grace_period, monitor_started_at=None
    ):
        for info in list(self.processes.values()):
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

    def _clear_pending_restart(self, process_name, reservation):
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            if state.get("pending_reservation") is not reservation:
                return None
            state.pop("pending_reservation", None)
            state["pending"] = False
            state["next_restart_time"] = None
            if (state.get("recovery") or {}).get("state") == "waiting":
                state["recovery"] = None
            return state.pop("queued_exit", None)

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
                next_restart_time=None,
                readiness_state="failed",
                last_failure_reason=str(reason),
            )
            state.pop("pending_reservation", None)
            state.pop("queued_exit", None)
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

    def _maybe_schedule_restart(self, process_name, reason, *, expected=None):
        from utils.installation_backup import installation_backup_blocker

        if installation_backup_blocker():
            return
        if (
            self.shutting_down
            or not self.is_startup_complete()
            or self._is_restart_disabled(process_name)
        ):
            return
        if self._migration_blocks_auto_restart(process_name):
            return
        policy = self._get_service_restart_policy(process_name)
        if not policy:
            return
        with self._process_registry_lock, self.auto_restart_lock:
            if self.process_names.get(process_name) is not expected:
                return
            generation = self._get_restart_state(process_name).get("generation", 0)
        key, config = self._get_silo_context(process_name)
        if key == "silo":
            from utils.silo_lifecycle import assert_silo_launch_allowed

            with self._process_registry_lock, self.auto_restart_lock:
                state = self._get_restart_state(process_name)
                if (
                    self.shutting_down
                    or self.process_names.get(process_name) is not expected
                    or state.get("generation", 0) != generation
                    or state.get("disabled")
                ):
                    return
                try:
                    assert_silo_launch_allowed(config)
                except (OSError, ValueError):
                    self.mark_silo_startup_failure(process_name, reason)
                    return
                if state.get("ready_at") is None:
                    self.mark_silo_startup_failure(process_name, reason)
                    return

        now = time.time()
        with self._process_registry_lock, self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            if (
                self.shutting_down
                or self.process_names.get(process_name) is not expected
                or state.get("generation", 0) != generation
                or state.get("disabled")
            ):
                return
            if state["pending"]:
                if expected is None:
                    state["queued_exit"] = reason
                return
            window_seconds = policy.get("window_seconds", 300)
            recent = [t for t in state["recent_attempts"] if now - t < window_seconds]
            state["recent_attempts"] = recent
            if len(recent) >= policy.get("max_restarts", 3):
                self._settle_failed_recovery(state)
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
            backoffs = policy.get("backoff_seconds", [5, 15, 45, 120])
            index = min(len(recent), max(len(backoffs) - 1, 0))
            delay = backoffs[index] if backoffs else 0
            reservation = object()
            state["pending_reservation"] = reservation
            state["pending"] = True
            state["next_restart_time"] = now + delay
            generation = state.get("generation", 0)
            state["recovery"] = recovery_status(
                "waiting", "Waiting for automatic recovery check", retry=delay
            )
            if expected is None:
                state["last_exit_time"] = now
                state["last_exit_reason"] = reason

        def do_restart():
            try:
                if delay:
                    time.sleep(delay)
                with self.auto_restart_lock:
                    if (
                        self._get_restart_state(process_name).get("pending_reservation")
                        is not reservation
                    ):
                        return
                if not self._get_service_restart_policy(process_name):
                    return
                from utils.dependency_map import build_conditional_dependency_map

                key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
                deps = (
                    build_conditional_dependency_map(
                        lambda k: CONFIG_MANAGER.get(k) or {}
                    ).get(key, set())
                    if key
                    else set()
                )
                self._restart_if_needed(
                    process_name,
                    generation,
                    expected,
                    reason,
                    key,
                    deps,
                    reservation=reservation,
                )
            except Exception as error:
                self.logger.error(
                    "Automatic recovery for %s failed (%s)",
                    process_name,
                    type(error).__name__,
                )
            finally:
                # A retired worker cannot clear a newer reservation. A confirmed
                # exit during this worker's queued check still takes precedence.
                exited = self._clear_pending_restart(process_name, reservation)
                if exited and process_name not in self.process_names:
                    self._maybe_schedule_restart(process_name, exited)

        try:
            threading.Thread(
                target=do_restart, daemon=True, name=f"auto-restart-{process_name}"
            ).start()
        except BaseException:
            self._clear_pending_restart(process_name, reservation)
            raise

    def _restart_if_needed(
        self, process_name, generation, expected, reason, key, deps, *, reservation=None
    ):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
        )
        from utils.installation_backup import installation_backup_blocker

        def eligible():
            current = self._get_service_restart_policy(process_name)
            if (
                self.shutting_down
                or not self.is_startup_complete()
                or not current
                or self._is_restart_disabled(process_name)
                or self.process_names.get(process_name) is not expected
                or installation_backup_blocker()
                or self._migration_blocks_auto_restart(process_name)
            ):
                return None
            if expected is not None and not current.get("restart_on_unhealthy", True):
                return None
            with self.auto_restart_lock:
                state = self._get_restart_state(process_name)
                if generation != state.get("generation", 0):
                    return None
                if (
                    reservation is not None
                    and state.get("pending_reservation") is not reservation
                ):
                    return None
                now = time.time()
                attempts = sum(
                    now - t < current.get("window_seconds", 300)
                    for t in state["recent_attempts"]
                )
                if attempts >= current.get("max_restarts", 3):
                    return None
            return current

        def prepare():
            policy = eligible()
            if not policy:
                return None
            # No queue turn or lifecycle lock across HTTP, database or port probes.
            health = None
            if expected is not None:
                health = self.get_process_health(process_name, expected.pid, fresh=True)
            return policy, health

        def execute(observation):
            policy, health = observation
            # Don't queue live evidence behind a long lifecycle operation.
            if not INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(
                blocking=expected is None
            ):
                return False
            try:
                if eligible() != policy:
                    return False
                if expected is not None and not self._evaluate_observation(
                    process_name,
                    expected,
                    policy,
                    health,
                    final=True,
                    generation=generation,
                ):
                    return False
                return self._perform_auto_restart(
                    process_name, generation, expected, reason
                )
            finally:
                INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()

        # A cancelled probe can still be draining when its replacement queues.
        # Keep queue cleanup local to this admission, not the service name.
        self._restart_queue.run(
            (process_name, generation, reservation), key, deps, prepare, execute
        )

    @staticmethod
    def _settle_failed_recovery(state):
        """Count an unverified launch once, not each subsequent rejection."""
        if state.get("awaiting_recovery"):
            state["restart_failures"] += 1
            state["awaiting_recovery"] = False

    def _perform_auto_restart(self, process_name, generation, expected, reason):
        """Called under migration admission. Only charge a real lifecycle attempt."""
        error = None
        if expected is not None:
            try:
                result = self.stop_process(
                    process_name, disable_restart=False, expected_process=expected
                )
                if result is _SUPERSEDED_STOP:
                    return False
                error = _process_stop_error(result)
            except Exception:
                error = "Service shutdown failed; inspect backend logs."
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            self._settle_failed_recovery(state)
            state["restart_attempts"] += 1
            state["recent_attempts"].append(time.time())

        success = False
        if not error:
            if (
                self.shutting_down
                or self._is_restart_disabled(process_name)
                or process_name in self.process_names
                or state.get("generation", 0) != generation
            ):
                return True
            notify_event(
                "service.auto_restart.attempt",
                "warning",
                f"Auto-restarting {process_name}",
                f"DUMB is attempting to restart the service after: {reason}",
                service_name=process_name,
            )
            try:
                success, error = self.start_process(process_name)
            except Exception:
                error = "Service start failed; inspect backend logs."
        with self.auto_restart_lock:
            state = self._get_restart_state(process_name)
            if success:
                state["awaiting_recovery"] = True
                state["readiness_state"] = "starting"
                state["ready_at"] = None
            else:
                state["restart_failures"] += 1
                state["last_failure_reason"] = redact_sensitive_log_data(
                    str(error or "Unknown restart failure")
                )
        if success:
            self.logger.warning(
                "Auto-restart launched %s after failure; waiting for health verification.",
                process_name,
            )
        else:
            self.logger.error(
                "Auto-restart failed for %s: %s",
                process_name,
                state["last_failure_reason"],
            )
            notify_event(
                "service.auto_restart.failed",
                "critical",
                f"Auto-restart failed for {process_name}",
                state["last_failure_reason"],
                service_name=process_name,
            )

        return True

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

    def get_process_health(self, process_name, pid, *, fresh=False):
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
                "details": {"probe": "process", "pending": True},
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
                **({"fresh": True} if fresh else {}),
            )
        except Exception as error:
            self.logger.warning(
                "Application health probe failed safely for %s: %s",
                process_name,
                type(error).__name__,
            )
            return {
                "status": "unhealthy" if config_key == "silo" else "degraded",
                "healthy": config_key != "silo",
                "reason": (
                    "Application health probe could not be evaluated; "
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
                "pressure": pressure_snapshot(),
                "recovery": state.get("recovery") if policy else None,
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
