from utils.major_updates import (
    MajorUpdateRequired,
    check_major_update,
    major_update_held,
    major_update_scope,
    major_update_status,
    reviewed_release,
)
from utils.lifecycle_guard import StopRefused
from utils.service_lifecycle import ServiceLifecycleBusy, service_start_admission
from utils.whisparr_settings import (
    WhisparrConfigurationError,
    read_whisparr_version,
    resolve_whisparr_version,
    whisparr_release_selector,
)
from utils.tautulli_update import tautulli_persistent_excludes
from utils.global_logger import logger
from utils.resource_pressure import pressure_snapshot
from utils.logger import format_time
from utils.versions import Versions, display_version
from utils.download import Downloader
from utils.infinidysk_release_line import validate_infinidysk_source
from utils.infinidysk_release_controls import selected_release, set_release_selection
from utils import infinidysk_v2_runtime
from utils.backup_storage import selected_backup_destination
from utils.setup import (
    SERVICE_MANAGED_SOURCE_KEYS,
    setup_project,
    setup_release_version,
    setup_branch_version,
    configure_project,
    _resolve_arr_install_dir,
    _get_install_lock,
    _prepare_whisparr_profile_config,
    _audiobookshelf_launch_configuration,
    _chaptarr_launch_configuration,
    _navidrome_launch_configuration,
)
from utils.plex import PlexInstaller
from utils.arr import ArrInstaller
from utils.jellyfin import JellyfinInstaller
from utils.config_loader import CONFIG_MANAGER
from utils.mediastorm_installer import (
    MEDIASTORM_OCI_REFERENCE,
    MediaStormInstallError,
    mediastorm_install_selector,
    mediastorm_runtime_matches_selection,
    mediastorm_target_status,
)
from utils.silo_installer import (
    SiloInstallError,
    silo_install_selector,
    silo_runtime_ready,
    silo_runtime_matches_selection,
    silo_target_status,
    install_silo_runtime,
)
from utils.silo_settings import SiloConfigurationError, silo_launch_config
from utils.silo_lifecycle import (
    SiloRecoveryRequired,
    assert_silo_launch_allowed,
    record_silo_phase,
    mark_silo_healthy,
    silo_startup_budget,
)
from utils.audiobookshelf_installer import (
    AudiobookshelfInstallError,
    audiobookshelf_install_selector,
    audiobookshelf_runtime_ready,
    audiobookshelf_runtime_matches_selection,
    audiobookshelf_target_status,
    install_audiobookshelf_runtime,
)
from utils.chaptarr_installer import (
    ChaptarrInstallError,
    chaptarr_install_selector,
    chaptarr_runtime_ready,
    chaptarr_runtime_matches_selection,
    chaptarr_target_status,
    install_chaptarr_runtime,
)
from utils.audiobookshelf_settings import (
    AudiobookshelfConfigurationError,
    audiobookshelf_paths,
)
from utils.chaptarr_settings import ChaptarrConfigurationError
from utils.sabnzbd_installer import (
    SABNZBD_INSTALL_LOCK,
    SABnzbdInstallError,
    sabnzbd_install_selector,
    sabnzbd_runtime_ready,
    sabnzbd_runtime_matches_selection,
    sabnzbd_target_status,
    install_sabnzbd_runtime,
)
from utils.cleanuparr_installer import (
    CleanuparrInstallError,
    cleanuparr_install_selector,
    cleanuparr_runtime_ready,
    cleanuparr_runtime_matches_selection,
    cleanuparr_target_status,
    install_cleanuparr_runtime,
)
from utils.cleanuparr_runtime import (
    CleanuparrConfigurationError,
    cleanuparr_launch_config,
)
from utils.sabnzbd_settings import (
    SABnzbdConfigurationError,
    sabnzbd_launch_config,
    sabnzbd_paths,
)
from utils.aiostreams_installer import (
    AIOSTREAMS_OCI_REFERENCE,
    AIOStreamsInstallError,
    aiostreams_install_selector,
    aiostreams_runtime_matches_selection,
    aiostreams_runtime_ready,
    aiostreams_target_status,
)
from utils.navidrome_installer import (
    NavidromeInstallError,
    navidrome_install_selector,
    navidrome_runtime_ready,
    navidrome_runtime_matches_selection,
    navidrome_target_status,
    install_navidrome_runtime,
)
from utils.navidrome_settings import (
    NavidromeConfigurationError,
    ensure_navidrome_password_key,
    navidrome_paths,
)
from utils.kavita_installer import (
    KavitaInstallError,
    install_kavita_runtime,
    kavita_install_selector,
    kavita_runtime_matches_selection,
    kavita_runtime_ready,
    kavita_target_status,
)
from utils.kavita_settings import KavitaConfigurationError, kavita_paths
from utils.wait_for_url import wait_for_urls
from utils.prowlarr_waits import effective_prowlarr_waits
from utils.install_cache import INSTALL_CACHE
from utils.transactional_install import RuntimeRollbackSnapshot
from utils.transactional_install import DirectoryReleaseTransaction, TransactionError
from datetime import datetime
from contextlib import nullcontext
from pathlib import Path
import copy
from glob import glob
import threading, time, os, schedule, subprocess, shutil


class ScheduledUpdateFailed(RuntimeError):
    def __init__(self, payload):
        super().__init__(payload.get("message"))
        self.payload = payload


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


class Update:
    # Every Update instance registers with the same scheduler and runner.
    _scheduler = schedule.Scheduler()
    _scheduler_lock = threading.RLock()
    _scheduled_work_lock = threading.Lock()
    _active_scheduled_work = {}
    _scheduled_work_limits = {"update": 1, "api": 1, "symlink_backup": 1}
    _scheduled_report_interval = 60
    _pressure_deferred_updates = set()
    _next_resume_at = 0.0
    _scheduled_long_running_seconds = 300
    _jobs = {}
    _next_check_at = {}
    _symlink_backup_jobs = {}
    _symlink_backup_next_at = {}
    _schedule_thread_started = False
    _schedule_thread_count = 0
    _schedule_thread_lock = threading.Lock()
    _api_update_job = None
    _api_next_check_at = None
    _api_update_interval_hours = 24
    _api_update_start_time = "04:00"

    def __init__(self, process_handler):
        self.process_handler = process_handler
        self.logger = process_handler.logger
        self.updating = threading.Lock()
        self.downloader = Downloader()
        self._rollback_snapshots = {}
        self._active_install_operation = None
        self._manual_update_request_lock = threading.Lock()
        self._active_manual_update_request = None
        self._update_timing_lock = threading.Lock()
        self._update_timings = {}

        self.scheduler = Update._scheduler

    def _cancel_scheduler_job(self, job):
        with Update._scheduler_lock:
            self.scheduler.cancel_job(job)

    def _scheduled_work_payload(self, kind, process_name, state, record=None, **extra):
        payload = {
            "status": ("checking" if kind != "symlink_backup" else "running"),
            "scheduler_state": state,
            "scheduler_job": kind,
            **extra,
        }
        if state != "running":
            payload["status"] = state
        if record is not None:
            elapsed = max(0.0, time.monotonic() - record["started_monotonic"])
            payload.update(
                scheduler_started_at=record["started_at"],
                scheduler_elapsed_seconds=round(elapsed, 3),
                scheduler_long_running=elapsed
                >= Update._scheduled_long_running_seconds,
            )
        if state == "deferred":
            payload.update(retry_after_seconds=60, next_retry_at=int(time.time()) + 60)
        if kind == "update":
            payload["next_check_at"] = Update._next_check_at.get(process_name)
        elif kind == "api":
            payload["next_check_at"] = Update._api_next_check_at
        else:
            payload["next_backup_at"] = Update._symlink_backup_next_at.get(process_name)
        return payload

    def _publish_scheduled_work_status(self, kind, process_name, payload):
        if kind == "symlink_backup":
            self._safe_record_symlink_backup_status(process_name, payload)
        else:
            # Install timing deliberately buffers terminal update statuses.
            # A running worker must remain visible before that timing finishes.
            self._write_update_status(process_name, payload)

    def _finish_scheduled_work_status(self, kind, process_name, payload):
        with Update._scheduled_work_lock:
            record = Update._active_scheduled_work.get((kind, process_name))
        state = payload.get("status")
        state = (
            state
            if state in {"deferred", "error", "blocked", "disabled"}
            else "completed"
        )
        metadata = self._scheduled_work_payload(kind, process_name, state, record)
        payload = {
            **metadata,
            **payload,
            "scheduler_state": state,
            "scheduler_job": kind,
        }
        lock = record["status_lock"] if record is not None else threading.Lock()
        with lock:
            if record is not None:
                # Serialize against heartbeat publication so the terminal result
                # always wins even when a worker completes during a report.
                record["reporting"] = False
            if kind == "symlink_backup":
                self._safe_record_symlink_backup_status(process_name, payload)
            else:
                self._safe_record_update_status(process_name, payload)
        return payload

    def _dispatch_scheduled_work(self, kind, process_name, callback, *args):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
        )
        from utils.installation_backup import installation_backup_blocker

        # run_pending invokes this while owning the scheduler registry lock.
        # Lifecycle callbacks can reschedule while holding migration admission;
        # never wait here in the reverse order. Keep the due marker unchanged
        # so the recurring job retries, honoring any cancellation/reschedule.
        if not INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(blocking=False):
            return False
        try:
            if installation_backup_blocker():
                return False
            return self._dispatch_scheduled_work_admitted(
                kind, process_name, callback, *args
            )
        finally:
            INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()

    @classmethod
    def _update_pressure_reason(cls, process_name, busy):
        # Under the scheduled work lock. Track names for pacing, never saved
        # callbacks: the regular scheduler still owns cancellation and due times.
        restart = (CONFIG_MANAGER.get("dumb") or {}).get("auto_restart") or {}
        if not (restart.get("pressure") or {}).get("defer_updates", True):
            cls._pressure_deferred_updates.clear()
            cls._next_resume_at = 0.0
            return None
        if pressure_snapshot()["active"]:
            cls._pressure_deferred_updates.add(process_name)
            return "resource_pressure"
        if process_name in cls._pressure_deferred_updates:
            now = time.monotonic()
            if now < cls._next_resume_at:
                return "pressure_recovery"
            if not busy:
                cls._pressure_deferred_updates.discard(process_name)
                cls._next_resume_at = now + 5
        return None

    def _dispatch_scheduled_work_admitted(self, kind, process_name, callback, *args):
        if self.process_handler.shutting_down:
            return False
        identity = (kind, process_name)
        with Update._scheduled_work_lock:
            if identity in Update._active_scheduled_work:
                return False
            running = [
                name
                for (active_kind, name) in Update._active_scheduled_work
                if active_kind == kind
            ]
            busy = len(running) >= Update._scheduled_work_limits[kind]
            reason = (
                self._update_pressure_reason(process_name, busy)
                if kind == "update"
                else None
            )
            if busy or reason:
                record = None
            else:
                record = {
                    "owner": self,
                    "started_at": int(time.time()),
                    "started_monotonic": time.monotonic(),
                    "last_report_at": time.monotonic(),
                    "status_lock": threading.Lock(),
                    "reporting": True,
                }
                Update._active_scheduled_work[identity] = record
        if record is None:
            payload = self._scheduled_work_payload(
                kind,
                process_name,
                "deferred",
                reason=reason or "scheduled_worker_busy",
                message=(
                    "Scheduled update deferred during resource pressure or recovery. "
                    "Will retry on the next scheduler tick."
                    if reason
                    else f"Scheduled {kind} deferred while {', '.join(running)} is running. "
                    "Will retry on the next scheduler tick."
                ),
            )
            self._publish_scheduled_work_status(kind, process_name, payload)
            return False

        def run():
            try:
                # A shutdown or config change after dispatch must not admit a
                # new mutation. Due callbacks also reread live configuration.
                if self.process_handler.shutting_down:
                    self._finish_scheduled_work_status(
                        kind,
                        process_name,
                        {
                            "status": "deferred",
                            "reason": "shutting_down",
                            "message": "Scheduled work stopped before execution during shutdown.",
                        },
                    )
                    return
                callback(*args)
                self.logger.info(
                    "Scheduled %s worker finished for %s.", kind, process_name
                )
            except Exception as error:
                self.logger.error(
                    "Scheduled %s worker failed for %s: %s",
                    kind,
                    process_name,
                    error,
                    exc_info=True,
                )
                self._finish_scheduled_work_status(
                    kind,
                    process_name,
                    {"status": "error", "message": str(error)},
                )
            finally:
                # A watchdog never releases a slot held by a live writer.
                with Update._scheduled_work_lock:
                    if Update._active_scheduled_work.get(identity) is record:
                        Update._active_scheduled_work.pop(identity)

        thread = threading.Thread(
            target=run, name=f"scheduled-{kind}-{process_name}", daemon=True
        )
        record["thread"] = thread
        self._publish_scheduled_work_status(
            kind,
            process_name,
            self._scheduled_work_payload(
                kind,
                process_name,
                "running",
                record,
                message=f"Scheduled {kind} is running for {process_name}.",
            ),
        )
        try:
            thread.start()
        except Exception as error:
            try:
                self._finish_scheduled_work_status(
                    kind, process_name, {"status": "error", "message": str(error)}
                )
            finally:
                with Update._scheduled_work_lock:
                    Update._active_scheduled_work.pop(identity, None)
            return False
        return True

    def _report_running_scheduled_work(self):
        now = time.monotonic()
        with Update._scheduled_work_lock:
            reports = []
            for (kind, process_name), record in Update._active_scheduled_work.items():
                if now - record["last_report_at"] >= Update._scheduled_report_interval:
                    record["last_report_at"] = now
                    reports.append((kind, process_name, record))
        for kind, process_name, record in reports:
            with record["status_lock"]:
                if not record["reporting"]:
                    continue
                owner = record["owner"]
                payload = owner._scheduled_work_payload(
                    kind,
                    process_name,
                    "running",
                    record,
                    message=(
                        f"Scheduled {kind} is still running for {process_name}; "
                        "the worker remains active and has not reported completion."
                    ),
                )
                owner._publish_scheduled_work_status(kind, process_name, payload)
                if payload["scheduler_long_running"]:
                    owner.logger.warning(
                        "Scheduled %s for %s is still running after %.1f seconds; "
                        "no timeout or successful completion is implied.",
                        kind,
                        process_name,
                        payload["scheduler_elapsed_seconds"],
                    )

    def _dispatch_scheduled_update_if_due(
        self, process_name, config, key, instance_name
    ):
        due_at = Update._next_check_at.get(process_name)
        if due_at is not None and int(time.time()) >= due_at:
            return self._dispatch_scheduled_work(
                "update",
                process_name,
                self._run_scheduled_update_if_due,
                process_name,
                config,
                key,
                instance_name,
            )
        return False

    def _dispatch_api_update_check_if_due(self, process_name):
        due_at = Update._api_next_check_at
        if due_at is not None and int(time.time()) >= due_at:
            return self._dispatch_scheduled_work(
                "api", process_name, self._run_api_update_check_if_due, process_name
            )
        return False

    def _dispatch_scheduled_symlink_backup_if_due(
        self, process_name, key, instance_name
    ):
        due_at = Update._symlink_backup_next_at.get(process_name)
        if due_at is not None and int(time.time()) >= due_at:
            return self._dispatch_scheduled_work(
                "symlink_backup",
                process_name,
                self._run_scheduled_symlink_backup_if_due,
                process_name,
                key,
                instance_name,
            )
        return False

    def _fetch_branch_head_sha(self, repo_owner: str, repo_name: str, branch: str):
        return self.downloader.get_ref_commit_sha(repo_owner, repo_name, branch)

    def _resolve_nzbdav_release_marker(self, config):
        release = str(config.get("release_version") or "").strip()
        if not release:
            return None, "InfiniDysk release tag is required."
        sha, error = self.downloader.get_ref_commit_sha(
            config.get("repo_owner"), config.get("repo_name"), release
        )
        if not sha:
            return None, error or "Failed to resolve InfiniDysk release tag commit SHA."
        return f"{release}-{sha[:8]}", None

    def supports_manual_update(self, key, config):
        if key in {
            "aiostreams",
            "audiobookshelf",
            "chaptarr",
            "kavita",
            "navidrome",
            "sabnzbd",
            "silo",
            "cleanuparr",
        }:
            return True
        if key in {
            "plex",
            "jellyfin",
            "emby",
            "sonarr",
            "radarr",
            "sportarr",
            "lidarr",
            "prowlarr",
            "readarr",
            "whisparr",
            "whisparr-v3",
        }:
            return True
        if config and config.get("repo_owner") and config.get("repo_name"):
            return True
        return False

    @staticmethod
    def _is_nzbdav_named_release_channel(key, config):
        if key != "infinidysk" or not config.get("release_version_enabled"):
            return False
        release = str(config.get("release_version") or "").strip().lower()
        if not release or release in {"latest", "nightly", "prerelease"}:
            return False
        return not any(character.isdigit() for character in release)

    def _get_update_block_reason(self, config, key=None):
        if key == "silo":
            try:
                return silo_install_selector(config).split(":", 1)[0]
            except SiloInstallError:
                return "branch" if config.get("branch_enabled") else "commit"
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
            try:
                selector = selected_release(config)
            except ValueError:
                # Status still needs to report an invalid native selection;
                # never turn malformed controls into a moving release.
                return "release"
            return None if selector == "latest" else "release"
        if config.get("pinned_version"):
            return "pinned_version"
        if str(config.get("commit_sha") or "").strip():
            return "commit"
        if config.get("branch_enabled") and key not in {"whisparr", "whisparr-v3"}:
            return "branch"
        if config.get("release_version_enabled"):
            release = str(config.get("release_version") or "").strip().lower()
            # Blank enabled selectors are a legacy/config-editor representation
            # of the moving latest channel, not an immutable release pin.
            if not release:
                return None
            if self._is_nzbdav_named_release_channel(key, config):
                return None
            if release == "latest":
                return None
            if not self._release_is_nightly_or_prerelease(config):
                return "release"
        return None

    @staticmethod
    def _configured_versions_match(current_version, configured_version):
        current = str(current_version or "").strip().lower()
        configured = str(configured_version or "").strip().lower()
        if not current or not configured:
            return False
        if current == configured:
            return True
        return current.removeprefix("v") == configured.removeprefix("v")

    @staticmethod
    def _configured_target_label(config, block_reason, key=None):
        if key == "silo":
            try:
                kind, reference = silo_install_selector(config).split(":", 1)
                return f"{kind} {reference[:12] if kind == 'commit' else reference}"
            except SiloInstallError:
                return "invalid source selection"
        if infinidysk_v2_runtime.is_v2(config):
            try:
                return f"release {selected_release(config)}"
            except ValueError:
                return "invalid release selection"
        if block_reason == "commit":
            commit_sha = str(config.get("commit_sha") or "").strip().lower()
            return f"commit {commit_sha[:12]}"
        if block_reason == "branch":
            branch = str(config.get("branch") or "main").strip() or "main"
            return f"branch {branch}"
        if block_reason == "release":
            release = str(config.get("release_version") or "latest").strip() or "latest"
            return f"release {release}"
        if block_reason == "pinned_version":
            version = str(config.get("pinned_version") or "").strip()
            return f"version {version}"
        return str(block_reason or "target").replace("_", " ")

    def _immutable_artifact_identity(self, config, hint):
        """Resolve cache identity to a commit when the source can move."""
        commit_sha = str(config.get("commit_sha") or "").strip().lower()
        if len(commit_sha) == 40:
            return f"commit:{commit_sha}"
        if config.get("branch_enabled"):
            reference = str(config.get("branch") or "main").strip() or "main"
        elif config.get("release_version_enabled"):
            reference = (
                str(config.get("release_version") or "latest").strip() or "latest"
            )
        else:
            reference = str(hint or "latest").strip() or "latest"
        owner = str(config.get("repo_owner") or "").strip()
        repository = str(config.get("repo_name") or "").strip()
        if owner and repository:
            sha, _ = self.downloader.get_ref_commit_sha(owner, repository, reference)
            if sha:
                return f"git:{owner}/{repository}:{reference}:{sha.lower()}"
        # A moving ref must never share a build artifact when its immutable
        # revision could not be established.
        return f"unresolved:{reference}:{time.time_ns()}"

    def _ensure_update_timing_state(self):
        # A few focused unit tests construct Update without calling __init__.
        # Keep the timing helpers safe for those instances as well as normal
        # runtime construction.
        if not hasattr(self, "_update_timing_lock"):
            self._update_timing_lock = threading.Lock()
        if not hasattr(self, "_update_timings"):
            self._update_timings = {}

    def _begin_update_timing(self, process_name):
        self._ensure_update_timing_state()
        with self._update_timing_lock:
            if process_name in self._update_timings:
                return False
            self._update_timings[process_name] = {
                "started_at": time.monotonic(),
                "downtime_started_at": None,
                "downtime_seconds": 0.0,
                "downtime_observed": False,
                "pending_payload": None,
            }
        return True

    def _mark_update_downtime_started(self, process_name):
        self._ensure_update_timing_state()
        with self._update_timing_lock:
            timing = self._update_timings.get(process_name)
            if timing is None or timing["downtime_started_at"] is not None:
                return
            timing["downtime_started_at"] = time.monotonic()
            timing["downtime_observed"] = True

    def _mark_update_service_ready(self, process_name):
        self._ensure_update_timing_state()
        with self._update_timing_lock:
            timing = self._update_timings.get(process_name)
            if timing is None or timing["downtime_started_at"] is None:
                return
            timing["downtime_seconds"] += max(
                0.0, time.monotonic() - timing["downtime_started_at"]
            )
            timing["downtime_started_at"] = None

    @staticmethod
    def _update_timing_metrics(timing, now):
        downtime_seconds = float(timing.get("downtime_seconds") or 0.0)
        downtime_started_at = timing.get("downtime_started_at")
        if downtime_started_at is not None:
            downtime_seconds += max(0.0, now - downtime_started_at)
        if not timing.get("downtime_observed"):
            downtime_status = "not_observed"
        elif downtime_started_at is not None:
            downtime_status = "ongoing"
        else:
            downtime_status = "completed"
        return {
            "install_duration_seconds": round(max(0.0, now - timing["started_at"]), 3),
            "downtime_seconds": round(downtime_seconds, 3),
            "downtime_status": downtime_status,
            "timing_completed_at": datetime.now().astimezone().isoformat(),
        }

    def _finish_update_timing(self, process_name, payload=None):
        self._ensure_update_timing_state()
        with self._update_timing_lock:
            timing = self._update_timings.pop(process_name, None)
        if timing is None:
            return {}
        metrics = self._update_timing_metrics(timing, time.monotonic())
        final_payload = payload or timing.get("pending_payload")
        if isinstance(final_payload, dict):
            final_payload.update(metrics)
            self._write_update_status(process_name, final_payload)
            # Record the completed patch as applied, then expose the separate
            # major offer against the newly verified version. Schedule metadata
            # must not make the completed patch appear installable again.
            if final_payload.get("status") in {"updated", "no_update"} and timing.get(
                "remaining_major"
            ):
                self._write_update_status(
                    process_name, {**metrics, **timing["remaining_major"]}
                )
        return metrics

    def _write_update_status(self, process_name, payload):
        try:
            from utils.dependencies import get_api_state

            api_state = get_api_state()
            if api_state:
                api_state.set_update_status(process_name, payload)
        except Exception:
            return

    def _safe_record_update_status(self, process_name, payload):
        self._ensure_update_timing_state()
        with self._update_timing_lock:
            timing = self._update_timings.get(process_name)
            if timing is not None:
                timing["pending_payload"] = payload
                return
        self._write_update_status(process_name, payload)

    def _safe_record_symlink_backup_status(self, process_name, payload):
        try:
            from utils.dependencies import get_api_state

            api_state = get_api_state()
            if api_state:
                api_state.set_symlink_backup_status(process_name, payload)
        except Exception:
            return

    def supports_symlink_backup(self, key):
        return key in {"decypharr", "infinidysk", "cli_debrid", "riven_backend"}

    def symlink_backup_enabled(self, process_name, config, key):
        if not self.supports_symlink_backup(key):
            return False
        return bool(config.get("symlink_backup_enabled", False))

    def symlink_backup_interval(self, process_name, config):
        default_interval = 168
        try:
            interval = int(config.get("symlink_backup_interval", default_interval))
        except Exception as e:
            self.logger.error(
                f"Failed to retrieve symlink_backup_interval for {process_name}: {e}"
            )
            interval = default_interval
        return max(1, interval)

    def symlink_backup_start_time(self, process_name, config):
        default_start_time = "04:00"
        try:
            raw_value = str(config.get("symlink_backup_start_time", default_start_time))
            normalized = raw_value.strip()
            datetime.strptime(normalized, "%H:%M")
            return normalized
        except Exception:
            self.logger.warning(
                "Invalid symlink_backup_start_time for %s. Falling back to %s",
                process_name,
                default_start_time,
            )
            return default_start_time

    def symlink_backup_path(self, process_name, config):
        process_slug = self._normalize_process_slug(process_name)
        default_path = (
            f"/config/symlink-repair/snapshots/{process_slug}-{{timestamp}}.json"
        )
        value = str(config.get("symlink_backup_path", default_path) or "").strip()
        return value or default_path

    def symlink_backup_include_broken(self, config):
        return bool(config.get("symlink_backup_include_broken", True))

    def symlink_backup_roots(self, config):
        raw = config.get("symlink_backup_roots")
        if isinstance(raw, list):
            roots = [str(v).strip() for v in raw if str(v).strip()]
            return roots or None
        if isinstance(raw, str):
            roots = [
                entry.strip()
                for entry in raw.replace(",", "\n").split("\n")
                if entry.strip()
            ]
            return roots or None
        return None

    def symlink_backup_retention_count(self, process_name, config):
        default_count = 1
        try:
            count = int(config.get("symlink_backup_retention_count", default_count))
        except Exception as e:
            self.logger.error(
                f"Failed to retrieve symlink_backup_retention_count for {process_name}: {e}"
            )
            count = default_count
        return max(0, count)

    def _normalize_process_slug(self, process_name):
        return (
            "".join(
                ch.lower() if ch.isalnum() else "-" for ch in str(process_name or "")
            ).strip("-")
            or "service"
        )

    def _symlink_manifest_glob_pattern(self, process_name, template):
        raw_template = str(template or "").strip()
        if not raw_template:
            raw_template = f"/config/symlink-repair/snapshots/{self._normalize_process_slug(process_name)}-{{timestamp}}.json"
        replacements = {
            "{timestamp}": "*",
            "{date}": "*",
            "{time}": "*",
            "{process_name}": str(process_name or ""),
            "{process_slug}": self._normalize_process_slug(process_name),
        }
        pattern = raw_template
        for token, value in replacements.items():
            pattern = pattern.replace(token, value)
        return pattern

    def _prune_symlink_backup_manifests(
        self, process_name, path_template, retention_count
    ):
        keep_count = max(0, int(retention_count))
        if keep_count <= 0:
            return {"pruned": 0, "kept": 0, "errors": []}

        pattern = self._symlink_manifest_glob_pattern(process_name, path_template)
        manifest_candidates = []
        errors = []
        for path in glob(pattern):
            if not os.path.isfile(path):
                continue
            try:
                mtime = int(os.path.getmtime(path))
            except Exception:
                mtime = 0
            manifest_candidates.append((path, mtime))

        manifest_candidates.sort(key=lambda item: item[1], reverse=True)
        stale = manifest_candidates[keep_count:]
        pruned = 0
        for stale_path, _ in stale:
            try:
                os.remove(stale_path)
                pruned += 1
            except Exception as e:
                errors.append({"path": stale_path, "error": str(e)})

        return {"pruned": pruned, "kept": keep_count, "errors": errors}

    def _resolve_symlink_backup_path(self, process_name, path_template, run_ts):
        dt = datetime.utcfromtimestamp(run_ts)
        replacements = {
            "{timestamp}": dt.strftime("%Y%m%dT%H%M%SZ"),
            "{date}": dt.strftime("%Y%m%d"),
            "{time}": dt.strftime("%H%M%S"),
            "{process_name}": str(process_name or ""),
            "{process_slug}": self._normalize_process_slug(process_name),
        }
        resolved = str(path_template or "").strip()
        for token, value in replacements.items():
            resolved = resolved.replace(token, value)
        return resolved

    def manual_update_check(self, process_name, force: bool = False):
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key)
        if not config:
            payload = {
                "status": "error",
                "reason": "config_not_found",
                "message": f"Configuration for {process_name} not found.",
            }
            self._safe_record_update_status(process_name, payload)
            return payload
        if key == "dumb_api_service":
            return self.check_api_update(process_name)
        if not self.supports_manual_update(key, config):
            payload = {
                "status": "unsupported",
                "reason": "unsupported",
                "message": f"Manual updates are not supported for {process_name}.",
            }
            self._safe_record_update_status(process_name, payload)
            return payload

        with self.updating:
            payload = self._manual_update_check_internal(
                process_name, config, key, instance_name
            )
            self._safe_record_update_status(process_name, payload)
            return payload

    def _api_update_config(self):
        configured = CONFIG_MANAGER.get_instance(None, "dumb_api_service") or {}
        return {
            **configured,
            "repo_owner": "I-am-PUID-0",
            "repo_name": "DUMB",
            "auto_update": False,
            "auto_update_mode": "check_only",
            "auto_update_interval": self._api_update_interval_hours,
            "auto_update_start_time": self._api_update_start_time,
        }

    def check_api_update(self, process_name="DUMB API", *, record_status=True):
        """Check the controller image version without attempting self-installation."""
        config = self._api_update_config()
        payload = self._manual_update_check_internal(
            process_name,
            config,
            "dumb_api_service",
            None,
        )
        next_check_at = self._calculate_next_run_at(
            self._api_update_interval_hours,
            self._api_update_start_time,
            int(time.time()) + 1,
        )
        Update._api_next_check_at = next_check_at
        payload = {
            **payload,
            "update_check_enabled": True,
            "update_check_required": True,
            "auto_update_enabled": False,
            "auto_update_mode": "check_only",
            "auto_update_interval": self._api_update_interval_hours,
            "auto_update_start_time": self._api_update_start_time,
            "next_check_at": next_check_at,
        }
        if record_status:
            self._safe_record_update_status(process_name, payload)
        return payload

    def _run_api_update_check_if_due(self, process_name):
        now_ts = int(time.time())
        due_at = Update._api_next_check_at
        if due_at is None:
            due_at = self._calculate_next_run_at(
                self._api_update_interval_hours,
                self._api_update_start_time,
                now_ts,
            )
            Update._api_next_check_at = due_at
        if now_ts < due_at:
            return self._finish_scheduled_work_status(
                "api",
                process_name,
                {
                    "status": "scheduled",
                    "last_run_status": "rescheduled",
                    "message": "Scheduled work was rescheduled before execution.",
                    "next_check_at": due_at,
                },
            )
        try:
            payload = self.check_api_update(process_name, record_status=False)
        except Exception as error:
            payload = {"status": "error", "message": str(error)}
            Update._api_next_check_at = self._calculate_next_run_at(
                self._api_update_interval_hours,
                self._api_update_start_time,
                now_ts + 1,
            )
            self.logger.warning("Scheduled DUMB API update check failed: %s", error)
        payload["next_check_at"] = Update._api_next_check_at
        return self._finish_scheduled_work_status("api", process_name, payload)

    def start_api_update_monitor(self, process_name="DUMB API"):
        """Always monitor DUMB API releases; installation remains operator-owned."""
        if Update._api_update_job:
            try:
                self._cancel_scheduler_job(Update._api_update_job)
            except Exception:
                pass
        Update._api_next_check_at = self._calculate_next_run_at(
            self._api_update_interval_hours,
            self._api_update_start_time,
            int(time.time()) + 1,
        )
        with Update._scheduler_lock:
            Update._api_update_job = self.scheduler.every(1).minutes.do(
                self._dispatch_api_update_check_if_due,
                process_name,
            )
        self._ensure_scheduler_running(process_name)

        def initial_check():
            try:
                payload = self.check_api_update(process_name, record_status=False)
            except Exception as error:
                self.logger.warning(
                    "Initial DUMB API update check failed: %s",
                    error,
                )
                payload = {"status": "error", "message": str(error)}
            self._finish_scheduled_work_status("api", process_name, payload)

        self._dispatch_scheduled_work("api", process_name, initial_check)

    def _manual_update_check_internal(self, process_name, config, key, instance_name):
        payload = self._check_service_target(process_name, config, key, instance_name)
        return major_update_status(payload)

    def _check_service_target(self, process_name, config, key, instance_name):
        block_reason = self._get_update_block_reason(config, key)
        checked_at = int(time.time())
        auto_update_enabled = bool(config.get("auto_update"))
        interval_hours = self.auto_update_interval(process_name, config)
        start_time = self.auto_update_start_time(process_name, config)
        next_check_at = (
            self._calculate_next_check_at(process_name, config, checked_at)
            if auto_update_enabled
            else None
        )

        if key in {"whisparr", "whisparr-v3"}:
            return self._manual_check_whisparr(
                process_name,
                config,
                key,
                instance_name,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "plex":
            return self._manual_check_plex(
                process_name,
                config,
                instance_name,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "jellyfin":
            return self._manual_check_jellyfin(
                process_name,
                config,
                instance_name,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "emby":
            return self._manual_check_emby(
                process_name,
                config,
                instance_name,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "mediastorm":
            return self._manual_check_mediastorm(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "silo":
            return self._manual_check_silo(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "sabnzbd":
            return self._manual_check_sabnzbd(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "audiobookshelf":
            return self._manual_check_audiobookshelf(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "navidrome":
            return self._manual_check_navidrome(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "kavita":
            return self._manual_check_kavita(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "chaptarr":
            return self._manual_check_chaptarr(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "cleanuparr":
            return self._manual_check_cleanuparr(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key == "aiostreams":
            return self._manual_check_aiostreams(
                process_name,
                config,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )
        if key in [
            "sonarr",
            "radarr",
            "sportarr",
            "lidarr",
            "prowlarr",
            "readarr",
            "whisparr",
            "whisparr-v3",
        ]:
            release_enabled = config.get("release_version_enabled")
            branch_enabled = config.get("branch_enabled")
            repo_owner = config.get("repo_owner")
            repo_name = config.get("repo_name")
            has_repo = repo_owner and repo_name

            if branch_enabled:
                self.logger.warning(
                    "%s has 'branch_enabled' set, but branch builds are disabled for arr services. "
                    "Set 'release_version_enabled' instead.",
                    process_name,
                )
                branch_enabled = False

            # Check for conflicting flags - release_version_enabled takes priority
            if release_enabled and branch_enabled:
                self.logger.warning(
                    "%s has both 'release_version_enabled' and 'branch_enabled' set. "
                    "Using 'release_version_enabled'.",
                    process_name,
                )
                branch_enabled = False

            # Determine if using a custom fork
            official_repos = {
                "sonarr": ("Sonarr", "Sonarr"),
                "radarr": ("Radarr", "Radarr"),
                "sportarr": ("Sportarr", "Sportarr"),
                "lidarr": ("Lidarr", "Lidarr"),
                "prowlarr": ("Prowlarr", "Prowlarr"),
                "readarr": ("Readarr", "Readarr"),
                "whisparr": ("Whisparr", "Whisparr"),
                "whisparr-v3": ("Whisparr", "Whisparr"),
            }
            # Use GitHub for release_version_enabled OR branch_enabled (both need GitHub checks)
            use_github = has_repo and (release_enabled or branch_enabled)
            if use_github:
                return self._manual_check_generic_repo(
                    process_name,
                    config,
                    key,
                    instance_name,
                    block_reason,
                    checked_at,
                    auto_update_enabled,
                    interval_hours,
                    start_time,
                    next_check_at,
                )
            return self._manual_check_arr(
                process_name,
                config,
                key,
                instance_name,
                block_reason,
                checked_at,
                auto_update_enabled,
                interval_hours,
                start_time,
                next_check_at,
            )

        return self._manual_check_generic_repo(
            process_name,
            config,
            key,
            instance_name,
            block_reason,
            checked_at,
            auto_update_enabled,
            interval_hours,
            start_time,
            next_check_at,
        )

    def _manual_check_mediastorm(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        try:
            target = mediastorm_target_status(config)
        except MediaStormInstallError as error:
            return {
                "status": "error",
                "reason": "oci_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        selector = target["selector"]
        installed = target["installed"]
        current_version = target["current_version"] or "unknown"
        digest_label = target["available_digest"].removeprefix("sha256:")[:12]
        available_version = (
            current_version
            if installed
            else (
                f"latest@{digest_label}"
                if selector == MEDIASTORM_OCI_REFERENCE
                else selector
            )
        )
        status = "no_update" if installed else "update_available"
        message = (
            "No OCI image updates available"
            if installed
            else "OCI image update available"
        )
        if block_reason and not installed:
            status = "blocked"
            message = "Configured OCI target is ready to install"

        payload = {
            "status": status,
            "reason": block_reason,
            "message": message,
            "current_version": current_version,
            "available_version": available_version,
            "checked_at": checked_at,
            "auto_update_enabled": (False if block_reason else auto_update_enabled),
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if block_reason:
            payload.update(
                {
                    "configured_target_kind": "release",
                    "configured_target_installed": installed,
                }
            )
        return payload

    def _manual_check_silo(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        del process_name
        try:
            target = silo_target_status(config)
        except SiloInstallError as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        payload = {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                "Configured Silo source is installed"
                if installed
                else "Configured Silo source is ready to install"
            ),
            "current_version": target["current_version"] or "unknown",
            "available_version": target["available_version"],
            "current_commit_sha": target.get("current_commit_sha") or "",
            "available_commit_sha": target["commit_sha"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if block_reason:
            payload.update(
                configured_target_kind=block_reason,
                configured_target_installed=installed,
            )
        return payload

    def _update_silo(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        try:
            silo_launch_config(config)
            if not force:
                return False, f"{process_name} source updates require a manual install."
            assert_silo_launch_allowed(config)
            target = silo_target_status(config)

            def before_activate():
                record_silo_phase(
                    config,
                    "prepared",
                    previous_commit=target.get("current_commit_sha") or "",
                    selected_commit=target.get("commit_sha") or "",
                )
                running = self.process_handler.process_names.get(process_name)
                if running is not None:
                    if self.stop_process(process_name) is False:
                        raise SiloInstallError(
                            "Silo could not be stopped safely; runtime replacement was refused."
                        )
                    if running.poll() is None:
                        raise SiloInstallError(
                            "Silo could not be stopped; its existing runtime was preserved."
                        )
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with _get_install_lock("silo"):
                result = install_silo_runtime(
                    config, before_activate=before_activate, force=True
                )
            record_silo_phase(
                config,
                "prepared",
                selected_commit=result.get("commit_sha")
                or target.get("commit_sha")
                or "",
            )
        except (
            SiloInstallError,
            SiloConfigurationError,
            SiloRecoveryRequired,
            OSError,
        ) as error:
            return False, f"Failed Silo update: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        version = (
            result.get("display_version") or result.get("version") or "selected source"
        )
        return True, f"Updated {process_name} to {version}."

    def _manual_check_audiobookshelf(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        del process_name
        try:
            target = audiobookshelf_target_status(config)
        except AudiobookshelfInstallError as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        payload = {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                "Configured Audiobookshelf source is installed"
                if installed
                else "Configured Audiobookshelf source is ready to install"
            ),
            "current_version": self._audiobookshelf_current_version(target)
            or "unknown",
            "available_version": target["available_version"],
            "current_commit_sha": target.get("current_commit_sha") or "",
            "available_commit_sha": target["commit_sha"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if target.get("major_update_version"):
            payload["major_update_version"] = target["major_update_version"]
        elif target.get("source_kind") == "release" and target.get("release_tag"):
            # The displayed package version can omit the tag's leading v.
            payload["release_tag"] = target["release_tag"]
        if block_reason:
            payload.update(
                configured_target_kind=block_reason,
                configured_target_installed=installed,
            )
        return payload

    @staticmethod
    def _audiobookshelf_current_version(target):
        if target.get("source_kind") == "release":
            return target.get("current_package_version") or target.get(
                "current_version"
            )
        return target.get("current_version")

    def _record_remaining_major(self, process_name, installed, major):
        if not major:
            return
        advisory = major_update_status(
            {
                "status": "no_update",
                "current_version": installed,
                "available_version": installed,
                "major_update_version": major,
            }
        )
        if not advisory.get("major_update_available"):
            return
        self._ensure_update_timing_state()
        with self._update_timing_lock:
            timing = self._update_timings.get(process_name)
            if timing is not None:
                timing["remaining_major"] = advisory
                return
        self._safe_record_update_status(process_name, advisory)

    def _update_audiobookshelf(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        try:
            _audiobookshelf_launch_configuration(config)
            target = audiobookshelf_target_status(config)
            check_major_update(
                self._audiobookshelf_current_version(target),
                target.get("available_version"),
            )
            if target["installed"]:
                self._record_remaining_major(
                    process_name,
                    self._audiobookshelf_current_version(target),
                    target.get("major_update_version"),
                )
            if not force and (
                target["installed"]
                or audiobookshelf_install_selector(config) != "latest"
            ):
                return False, f"No updates available for {process_name}."

            def before_activate():
                if process_name in self.process_handler.process_names:
                    if self.stop_process(process_name) is False:
                        raise AudiobookshelfInstallError(
                            "Audiobookshelf could not be stopped; runtime replacement was refused."
                        )
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with _get_install_lock("audiobookshelf"):
                result = install_audiobookshelf_runtime(
                    config, before_activate=before_activate, force=True
                )
        except (AudiobookshelfInstallError, AudiobookshelfConfigurationError) as error:
            return False, f"Failed Audiobookshelf update: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        self._record_remaining_major(
            process_name, result["version"], target.get("major_update_version")
        )
        version = result.get("display_version", result["version"])
        return True, f"Updated {process_name} to {version}."

    def _manual_check_chaptarr(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        del process_name
        try:
            target = chaptarr_target_status(config)
        except ChaptarrInstallError as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        payload = {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                "Configured Chaptarr source is installed"
                if installed
                else "Configured Chaptarr source is ready to install"
            ),
            "current_version": target["current_version"] or "unknown",
            "available_version": target["available_version"],
            "current_commit_sha": target.get("current_commit_sha") or "",
            "available_commit_sha": target["commit_sha"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if block_reason:
            payload.update(
                configured_target_kind=block_reason,
                configured_target_installed=installed,
            )
        return payload

    def _update_chaptarr(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        stopped_previous = False
        try:
            _chaptarr_launch_configuration(config)
            target = chaptarr_target_status(config)
            check_major_update(
                target.get("current_version"), target.get("available_version")
            )
            if not force and (
                target["installed"] or chaptarr_install_selector(config) != "latest"
            ):
                return False, f"No updates available for {process_name}."

            def before_activate():
                nonlocal stopped_previous
                if process_name in self.process_handler.process_names:
                    registered = self.process_handler.process_names
                    previous = (
                        registered.get(process_name)
                        if isinstance(registered, dict)
                        else None
                    )
                    previous_group = None
                    if previous is not None:
                        try:
                            previous_group = os.getpgid(previous.pid)
                        except ProcessLookupError:
                            pass
                    if self.stop_process(process_name) is False:
                        raise ChaptarrInstallError(
                            "Existing Chaptarr process refused to stop; runtime replacement was refused."
                        )
                    if previous is not None and (
                        previous.poll() is None
                        or (
                            previous_group is not None
                            and self.process_handler._process_group_alive(
                                previous_group
                            )
                        )
                    ):
                        raise ChaptarrInstallError(
                            "Existing Chaptarr process did not stop; runtime replacement was refused."
                        )
                    stopped_previous = True
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with _get_install_lock("chaptarr"):
                result = install_chaptarr_runtime(
                    config, before_activate=before_activate, force=True
                )
        except (
            ChaptarrInstallError,
            ChaptarrConfigurationError,
            TransactionError,
            OSError,
        ) as error:
            recovery = ""
            if stopped_previous:
                # Candidate validation precedes the stop. An activation error
                # restores the previous runtime transactionally; restart it
                # without comparing it with the newly requested source pin.
                process, restart_error = self.start_process(
                    process_name, config, key, instance_name
                )
                if getattr(error, "runtime_activated", False):
                    recovery = (
                        " Retained managed runtime restarted; transaction recovery is required."
                        if process
                        else f" Retained transaction runtime requires recovery: {restart_error}"
                    )
                else:
                    recovery = (
                        " Previous runtime restarted."
                        if process
                        else f" Previous runtime requires recovery: {restart_error}"
                    )
            return False, f"Failed Chaptarr update: {error}.{recovery}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, (
                f"Failed to configure updated {process_name}: {error}. "
                "Runtime and database were not automatically rolled back; review service logs and backup recovery."
            )
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, (
                f"Failed to start {process_name}: {error}. "
                "Runtime and database were not automatically rolled back; review service logs and backup recovery."
            )
        version = result.get("display_version") or result["version"]
        return True, f"Updated {process_name} to {version}."

    def _manual_check_cleanuparr(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        del process_name
        try:
            target = cleanuparr_target_status(config)
        except CleanuparrInstallError as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        payload = {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                "Configured Cleanuparr source is installed"
                if installed
                else "Configured Cleanuparr source is ready to install"
            ),
            "current_version": target["current_version"] or "unknown",
            "available_version": target["available_version"],
            "current_commit_sha": target.get("current_commit_sha") or "",
            "available_commit_sha": target["commit_sha"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if block_reason:
            payload.update(
                configured_target_kind=block_reason,
                configured_target_installed=installed,
            )
        return payload

    def _update_cleanuparr(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        stopped_previous = False
        try:
            cleanuparr_launch_config(config)
            target = cleanuparr_target_status(config)
            check_major_update(
                target.get("current_version"), target.get("available_version")
            )
            if not force and (
                target["installed"] or cleanuparr_install_selector(config) != "latest"
            ):
                return False, f"No updates available for {process_name}."

            def before_activate():
                nonlocal stopped_previous
                if process_name in self.process_handler.process_names:
                    registered = self.process_handler.process_names
                    previous = (
                        registered.get(process_name)
                        if isinstance(registered, dict)
                        else None
                    )
                    previous_group = None
                    if previous is not None:
                        try:
                            previous_group = os.getpgid(previous.pid)
                        except ProcessLookupError:
                            pass
                    if self.stop_process(process_name) is False:
                        raise CleanuparrInstallError(
                            "Existing Cleanuparr process refused to stop; runtime replacement was refused."
                        )
                    if previous is not None and (
                        previous.poll() is None
                        or (
                            previous_group is not None
                            and self.process_handler._process_group_alive(
                                previous_group
                            )
                        )
                    ):
                        raise CleanuparrInstallError(
                            "Existing Cleanuparr process did not stop; runtime replacement was refused."
                        )
                    stopped_previous = True
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with _get_install_lock(f"cleanuparr:{config.get('runtime_dir')}"):
                result = install_cleanuparr_runtime(
                    config, before_activate=before_activate, force=True
                )
        except (
            CleanuparrInstallError,
            CleanuparrConfigurationError,
            TransactionError,
            OSError,
        ) as error:
            recovery = ""
            if stopped_previous:
                # Candidate validation precedes the stop. An activation error
                # restores the previous runtime transactionally; restart it
                # without comparing it with the newly requested source pin.
                process, restart_error = self.start_process(
                    process_name, config, key, instance_name
                )
                if getattr(error, "runtime_activated", False):
                    recovery = (
                        " Retained managed runtime restarted; transaction recovery is required."
                        if process
                        else f" Retained transaction runtime requires recovery: {restart_error}"
                    )
                else:
                    recovery = (
                        " Previous runtime restarted."
                        if process
                        else f" Previous runtime requires recovery: {restart_error}"
                    )
            return False, f"Failed Cleanuparr update: {error}.{recovery}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, (
                f"Failed to configure updated {process_name}: {error}. "
                "Runtime and database were not automatically rolled back; review service logs and backup recovery."
            )
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, (
                f"Failed to start {process_name}: {error}. "
                "Runtime and database were not automatically rolled back; review service logs and backup recovery."
            )
        version = result.get("display_version") or result["version"]
        return True, f"Updated {process_name} to {version}."

    def _manual_check_sabnzbd(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        del process_name
        try:
            target = sabnzbd_target_status(config)
        except SABnzbdInstallError as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        payload = {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                "Configured SABnzbd source is installed"
                if installed
                else "Configured SABnzbd source is ready to install"
            ),
            "current_version": target["current_version"] or "unknown",
            "available_version": target["available_version"],
            "current_commit_sha": target.get("current_commit_sha") or "",
            "available_commit_sha": target["commit_sha"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if block_reason:
            payload.update(
                configured_target_kind=block_reason,
                configured_target_installed=installed,
            )
        return payload

    def _update_sabnzbd(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        try:
            sabnzbd_launch_config(config)
            target = sabnzbd_target_status(config)
            check_major_update(
                target.get("current_version"), target.get("available_version")
            )
            if not force and (
                target["installed"] or sabnzbd_install_selector(config) != "latest"
            ):
                return False, f"No updates available for {process_name}."

            def before_activate():
                process = self.process_handler.process_names.get(process_name)
                if process is not None:
                    if self.stop_process(process_name) is False:
                        raise SABnzbdInstallError(
                            "SABnzbd could not be stopped safely; runtime replacement was refused."
                        )
                    if (
                        process.poll() is None
                        or self.process_handler._process_group_alive(process.pid)
                    ):
                        raise SABnzbdInstallError(
                            "SABnzbd did not fully stop; the current runtime was preserved."
                        )
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with SABNZBD_INSTALL_LOCK:
                result = install_sabnzbd_runtime(
                    config, before_activate=before_activate, force=True
                )
        except (SABnzbdInstallError, SABnzbdConfigurationError) as error:
            return False, f"Failed SABnzbd update: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        version = result.get("display_version", result["version"])
        return True, f"Updated {process_name} to {version}."

    def _manual_check_aiostreams(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        try:
            target = aiostreams_target_status(config)
        except AIOStreamsInstallError as error:
            return {
                "status": "error",
                "reason": "oci_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        selector = target["selector"]
        installed = target["installed"]
        current_version = target["current_version"] or "unknown"
        digest_label = target["available_digest"].removeprefix("sha256:")[:12]
        available_version = (
            current_version
            if installed
            else (
                f"latest@{digest_label}"
                if selector == AIOSTREAMS_OCI_REFERENCE
                else selector
            )
        )
        status = "no_update" if installed else "update_available"
        message = (
            "No OCI image updates available"
            if installed
            else "OCI image update available"
        )
        if block_reason and not installed:
            status = "blocked"
            message = "Configured OCI target is ready to install"
        payload = {
            "status": status,
            "reason": block_reason,
            "message": message,
            "current_version": current_version,
            "available_version": available_version,
            "checked_at": checked_at,
            "auto_update_enabled": (False if block_reason else auto_update_enabled),
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }
        if block_reason:
            payload.update(
                {
                    "configured_target_kind": "release",
                    "configured_target_installed": installed,
                }
            )
        return payload

    def _manual_check_generic_repo(
        self,
        process_name,
        config,
        key,
        instance_name,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
            return self._native_runtime_update_status(
                process_name,
                config,
                checked_at=checked_at,
                interval_hours=interval_hours,
                start_time=start_time,
                next_check_at=next_check_at,
            )
        versions = Versions()
        repo_owner = config.get("repo_owner")
        repo_name = config.get("repo_name")
        if not repo_owner or not repo_name:
            return {
                "status": "unsupported",
                "reason": "repo_missing",
                "message": f"{process_name} missing repo configuration.",
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        if key == "infinidysk":
            supported, source_error = validate_infinidysk_source(
                config, self.downloader
            )
            if not supported:
                return {
                    "status": "error",
                    "reason": "unsupported_source",
                    "message": source_error,
                    "checked_at": checked_at,
                    "auto_update_enabled": auto_update_enabled,
                    "auto_update_interval": interval_hours,
                    "auto_update_start_time": start_time,
                    "next_check_at": next_check_at,
                }

        commit_sha = str(config.get("commit_sha") or "").strip().lower()
        if commit_sha:
            current_version, _ = versions.version_check(
                process_name, instance_name, key
            )
            configured_version = f"commit-{commit_sha[:12]}"
            return {
                "status": "blocked",
                "reason": "commit",
                "message": (
                    f"{process_name} is pinned to commit {commit_sha[:12]}. "
                    "Change or clear commit_sha to select another source revision."
                ),
                "current_version": current_version or "unknown",
                "available_version": configured_version,
                "configured_target_kind": "commit",
                "configured_target_installed": current_version == configured_version,
                "checked_at": checked_at,
                "auto_update_enabled": False,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": None,
            }

        release_value = str(config.get("release_version") or "").strip()
        named_release_channel = self._is_nzbdav_named_release_channel(key, config)
        if (
            (block_reason == "release" or named_release_channel)
            and release_value
            and release_value.lower() != "latest"
        ):
            release_is_blocked = block_reason == "release"
            current_version, current_error = versions.version_check(
                process_name, instance_name, key
            )
            if not current_version:
                return {
                    "status": "error",
                    "reason": "version_check_failed",
                    "message": current_error,
                    "checked_at": checked_at,
                    "auto_update_enabled": (
                        False if release_is_blocked else auto_update_enabled
                    ),
                    "auto_update_interval": interval_hours,
                    "auto_update_start_time": start_time,
                    "next_check_at": None if release_is_blocked else next_check_at,
                }
            available_version = release_value
            if key == "infinidysk":
                available_version, ref_error = self._resolve_nzbdav_release_marker(
                    config
                )
                if not available_version:
                    return {
                        "status": "error",
                        "reason": "version_check_failed",
                        "message": ref_error,
                        "current_version": current_version,
                        "checked_at": checked_at,
                        "auto_update_enabled": auto_update_enabled,
                        "auto_update_interval": interval_hours,
                        "auto_update_start_time": start_time,
                        "next_check_at": next_check_at,
                    }
                configured_target_installed = current_version == available_version
                display_current_version = display_version(key, current_version)
                display_available_version = display_version(key, available_version)
            else:
                configured_target_installed = self._configured_versions_match(
                    current_version, release_value
                )
                display_current_version = current_version
                display_available_version = available_version
            return {
                "status": (
                    "no_update"
                    if configured_target_installed
                    else "blocked" if release_is_blocked else "update_available"
                ),
                "reason": "release" if release_is_blocked else None,
                "message": (
                    "Configured release is installed"
                    if configured_target_installed
                    else (
                        "Configured release is ready to install"
                        if release_is_blocked
                        else "Release channel update is ready to install"
                    )
                ),
                "current_version": display_current_version,
                "available_version": display_available_version,
                "configured_target_kind": "release",
                "configured_target_installed": configured_target_installed,
                "checked_at": checked_at,
                "auto_update_enabled": (
                    False if release_is_blocked else auto_update_enabled
                ),
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": None if release_is_blocked else next_check_at,
            }

        branch_enabled = bool(config.get("branch_enabled"))
        if branch_enabled:
            current_version, current_error = versions.version_check(
                process_name, instance_name, key
            )
            if not current_version:
                return {
                    "status": "error",
                    "reason": "version_check_failed",
                    "message": current_error,
                    "checked_at": checked_at,
                    "auto_update_enabled": auto_update_enabled,
                    "auto_update_interval": interval_hours,
                    "auto_update_start_time": start_time,
                    "next_check_at": next_check_at,
                }
            branch_name = (config.get("branch") or "main").strip() or "main"
            head_sha, head_error = self._fetch_branch_head_sha(
                repo_owner, repo_name, branch_name
            )
            if not head_sha:
                return {
                    "status": "error",
                    "reason": "version_check_failed",
                    "message": head_error or "Failed to resolve branch head SHA.",
                    "checked_at": checked_at,
                    "auto_update_enabled": auto_update_enabled,
                    "auto_update_interval": interval_hours,
                    "auto_update_start_time": start_time,
                    "next_check_at": next_check_at,
                }

            available_version = f"{branch_name}-{head_sha[:8]}"
            if current_version == available_version:
                return {
                    "status": "no_update",
                    "current_version": current_version,
                    "available_version": available_version,
                    "message": "No updates available",
                    "configured_target_kind": "branch",
                    "configured_target_installed": True,
                    "checked_at": checked_at,
                    "auto_update_enabled": auto_update_enabled,
                    "auto_update_interval": interval_hours,
                    "auto_update_start_time": start_time,
                    "next_check_at": next_check_at,
                }

            status = "update_available"
            if block_reason:
                status = "blocked"

            return {
                "status": status,
                "current_version": current_version,
                "available_version": available_version,
                "reason": block_reason,
                "message": "Branch update available",
                "configured_target_kind": "branch",
                "configured_target_installed": False,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        nightly = False
        prerelease = False
        release_value = (config.get("release_version") or "").lower()
        if config.get("release_version_enabled"):
            if "nightly" in release_value:
                nightly = True
            elif "prerelease" in release_value:
                prerelease = True

        update_needed, update_info = versions.compare_versions(
            process_name,
            repo_owner,
            repo_name,
            instance_name,
            key,
            nightly=nightly,
            prerelease=prerelease,
            source_config=config,
        )
        if isinstance(update_info, str):
            return {
                "status": "error",
                "reason": "version_check_failed",
                "message": update_info,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        current_version = update_info.get("current_version")
        latest_version = update_info.get("latest_version")
        if not update_needed:
            payload = {
                "status": "no_update",
                "current_version": current_version,
                "available_version": latest_version,
                "releases_behind": update_info.get("releases_behind"),
                "message": update_info.get("message"),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
            if block_reason == "release":
                payload.update(
                    {
                        "reason": "release",
                        "configured_target_kind": "release",
                        "configured_target_installed": True,
                    }
                )
            return payload

        status = "update_available"
        if block_reason:
            status = "blocked"

        payload = {
            "status": status,
            "current_version": current_version,
            "available_version": latest_version,
            "releases_behind": update_info.get("releases_behind"),
            "reason": block_reason,
            "message": update_info.get("message"),
            "checked_at": checked_at,
            "auto_update_enabled": auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": next_check_at,
        }
        if block_reason == "release":
            payload.update(
                {
                    "configured_target_kind": "release",
                    "configured_target_installed": False,
                }
            )
        return payload

    def _whisparr_installer(self, config, key, instance_name):
        resolve_whisparr_version(config)
        whisparr_release_selector(config)
        install_dir, _ = _resolve_arr_install_dir(
            key, instance_name or "Default", config
        )
        return ArrInstaller("whisparr", install_dir=install_dir, whisparr_config=config)

    @staticmethod
    def _whisparr_current_version(config, installer):
        command = config.get("command")
        if isinstance(command, list) and command and isinstance(command[0], str):
            version = read_whisparr_version(command[0])
            if version:
                return version
        binary = installer._find_whisparr_binary(installer.install_dir)
        return read_whisparr_version(binary) if binary else None

    @staticmethod
    def _whisparr_target_is_active(config, installer, version):
        binary = installer._find_whisparr_binary(installer.install_dir)
        command = config.get("command")
        return bool(
            binary
            and read_whisparr_version(binary) == version
            and isinstance(command, list)
            and command
            and isinstance(command[0], str)
            and os.path.realpath(command[0]) == os.path.realpath(binary)
        )

    def _manual_check_whisparr(
        self,
        process_name,
        config,
        key,
        instance_name,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        payload = {
            "checked_at": checked_at,
            "auto_update_enabled": auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": next_check_at,
        }
        try:
            installer = self._whisparr_installer(config, key, instance_name)
            target, error = installer.get_latest_version()
            if not target:
                raise WhisparrConfigurationError(
                    error or "Failed to resolve Whisparr release."
                )
            current = self._whisparr_current_version(config, installer)
            installed = self._whisparr_target_is_active(config, installer, target)
        except WhisparrConfigurationError as error:
            return {
                **payload,
                "status": "error",
                "reason": "whisparr_configuration",
                "message": str(error),
            }
        payload.update(
            {
                "status": (
                    "no_update"
                    if installed
                    else ("blocked" if block_reason else "update_available")
                ),
                "reason": block_reason,
                "current_version": current,
                "available_version": target,
            }
        )
        if block_reason:
            payload.update(
                {
                    "configured_target_kind": block_reason,
                    "configured_target_installed": installed,
                }
            )
        return payload

    def _update_whisparr(
        self, process_name, config, key, instance_name, force=False, target_config=None
    ):
        try:
            _prepare_whisparr_profile_config(config, process_name)
            if target_config is not None and config.get("whisparr_profiles"):
                target_config = copy.deepcopy(target_config)
                target_config["whisparr_profiles"] = copy.deepcopy(
                    config["whisparr_profiles"]
                )
            installer = self._whisparr_installer(
                target_config if target_config is not None else config,
                key,
                instance_name,
            )
            target, error = installer.get_latest_version()
            if not target:
                raise WhisparrConfigurationError(
                    error or "Failed to resolve Whisparr release."
                )
            check_major_update(
                self._whisparr_current_version(config, installer), target
            )
            if not force and self._whisparr_target_is_active(config, installer, target):
                return False, f"No updates available for {process_name}."
        except WhisparrConfigurationError as error:
            return False, f"Failed Whisparr update preflight: {error}"

        def before_activate():
            if process_name in self.process_handler.process_names:
                if self.stop_process(process_name) is False:
                    raise WhisparrConfigurationError(
                        "Whisparr could not be stopped safely; runtime replacement was refused."
                    )
            with self.process_handler.setup_tracker_lock:
                self.process_handler.setup_tracker.discard(process_name)

        with _get_install_lock("whisparr"):
            success, error = installer.install(
                force=True, before_activate=before_activate
            )
        if not success:
            return False, f"Failed to update {process_name}: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        return True, f"Updated {process_name} to {target}."

    def _manual_check_arr(
        self,
        process_name,
        config,
        key,
        instance_name,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        versions = Versions()
        install_dir = config.get("install_dir")
        if install_dir:
            current_version, error = versions.read_arr_version_from_dir(
                key, install_dir
            )
        else:
            current_version, error = versions.version_check(
                process_name, instance_name, key
            )
        installer = ArrInstaller(
            key,
            install_dir=install_dir,
            branch=config.get("branch"),
            repo_owner=config.get("repo_owner"),
            repo_name=config.get("repo_name"),
        )
        latest_version, latest_error = installer.get_latest_version()
        if not latest_version:
            return {
                "status": "error",
                "reason": "version_check_failed",
                "message": latest_error or error,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        if current_version == latest_version:
            return {
                "status": "no_update",
                "current_version": current_version,
                "available_version": latest_version,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        status = "update_available"
        if block_reason:
            status = "blocked"

        return {
            "status": status,
            "current_version": current_version,
            "available_version": latest_version,
            "reason": block_reason,
            "checked_at": checked_at,
            "auto_update_enabled": auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": next_check_at,
        }

    def _manual_check_navidrome(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        try:
            target = navidrome_target_status(config)
        except (NavidromeInstallError, NavidromeConfigurationError) as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        return {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                f"Configured Navidrome {target['release_tag']} is installed"
                if installed
                else f"Configured Navidrome {target['release_tag']} is ready to install"
            ),
            "current_version": target["current_version"] or "unknown",
            "available_version": target["available_version"],
            "current_digest": target.get("current_digest") or "",
            "available_digest": target["digest"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }

    def _update_navidrome(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        try:
            launch = _navidrome_launch_configuration(config)
            if not os.path.isdir(launch["music_folder"]):
                return False, (
                    f"Failed Navidrome update: MusicFolder {launch['music_folder']} "
                    "does not exist; create or mount it before updating."
                )
            ensure_navidrome_password_key(
                launch["config_dir"],
                launch["data_dir"],
                env=launch["env"],
                uid=CONFIG_MANAGER.get("puid"),
                gid=CONFIG_MANAGER.get("pgid"),
                runtime_dir=launch["runtime_dir"],
                music_folder=launch["music_folder"],
            )
            target = navidrome_target_status(config)
            check_major_update(
                target.get("current_version"), target.get("available_version")
            )
            if not force and (
                target["installed"] or navidrome_install_selector(config) != "latest"
            ):
                return False, f"No updates available for {process_name}."

            def before_activate():
                if process_name in self.process_handler.process_names:
                    if self.stop_process(process_name) is False:
                        raise NavidromeInstallError(
                            "Navidrome could not be stopped safely; runtime replacement was refused."
                        )
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with _get_install_lock("navidrome"):
                result = install_navidrome_runtime(
                    config, before_activate=before_activate, force=True, target=target
                )
        except (NavidromeInstallError, NavidromeConfigurationError) as error:
            return False, f"Failed Navidrome update: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        return True, f"Updated {process_name} to {result['version']}."

    def _manual_check_kavita(
        self,
        process_name,
        config,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        try:
            target = kavita_target_status(
                config,
                service_uid=CONFIG_MANAGER.get("puid"),
                service_gid=CONFIG_MANAGER.get("pgid"),
            )
        except (KavitaInstallError, KavitaConfigurationError) as error:
            return {
                "status": "error",
                "reason": "source_check_failed",
                "message": str(error),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        installed = target["installed"]
        return {
            "status": (
                "no_update"
                if installed
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                f"Configured Kavita {target['release_tag']} is installed"
                if installed
                else f"Configured Kavita {target['release_tag']} is ready to install"
            ),
            "current_version": target["current_version"] or "unknown",
            "available_version": target["available_version"],
            "current_digest": target.get("current_digest") or "",
            "available_digest": target["digest"],
            "checked_at": checked_at,
            "auto_update_enabled": False if block_reason else auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": None if block_reason else next_check_at,
        }

    def _update_kavita(
        self,
        process_name,
        config,
        key,
        instance_name,
        *,
        force=False,
    ):
        try:
            from utils.setup import _kavita_launch_configuration

            _kavita_launch_configuration(config)
            target = kavita_target_status(
                config,
                service_uid=CONFIG_MANAGER.get("puid"),
                service_gid=CONFIG_MANAGER.get("pgid"),
            )
            check_major_update(
                target.get("current_version"), target.get("available_version")
            )
            if not force and (
                target["installed"] or kavita_install_selector(config) != "latest"
            ):
                return False, f"No updates available for {process_name}."

            def before_activate():
                if process_name in self.process_handler.process_names:
                    if self.stop_process(process_name) is False:
                        raise KavitaInstallError(
                            "Kavita could not be stopped safely; runtime replacement was refused."
                        )
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)

            with _get_install_lock("kavita"):
                result = install_kavita_runtime(
                    config,
                    before_activate=before_activate,
                    force=True,
                    target=target,
                    service_uid=CONFIG_MANAGER.get("puid"),
                    service_gid=CONFIG_MANAGER.get("pgid"),
                )
        except (KavitaInstallError, KavitaConfigurationError) as error:
            return False, f"Failed Kavita update: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        return True, f"Updated {process_name} to {result['version']}."

    def _manual_check_jellyfin(
        self,
        process_name,
        config,
        instance_name,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        versions = Versions()
        current_version, error = versions.version_check(
            process_name, instance_name, "jellyfin"
        )
        latest_version, latest_error = self.get_jellyfin_latest_version()
        if not latest_version:
            return {
                "status": "error",
                "reason": "version_check_failed",
                "message": latest_error or error,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        if current_version == latest_version:
            return {
                "status": "no_update",
                "current_version": current_version,
                "available_version": latest_version,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        status = "update_available"
        if block_reason:
            status = "blocked"

        return {
            "status": status,
            "current_version": current_version,
            "available_version": latest_version,
            "reason": block_reason,
            "checked_at": checked_at,
            "auto_update_enabled": auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": next_check_at,
        }

    def _manual_check_emby(
        self,
        process_name,
        config,
        instance_name,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        versions = Versions()
        current_version, error = versions.version_check(
            process_name, instance_name, "emby"
        )
        latest_version, latest_error = self.get_emby_latest_version(config)
        if not latest_version:
            return {
                "status": "error",
                "reason": "version_check_failed",
                "message": latest_error or error,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        if current_version == latest_version:
            return {
                "status": "no_update",
                "current_version": current_version,
                "available_version": latest_version,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        status = "update_available"
        if block_reason:
            status = "blocked"

        return {
            "status": status,
            "current_version": current_version,
            "available_version": latest_version,
            "reason": block_reason,
            "checked_at": checked_at,
            "auto_update_enabled": auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": next_check_at,
        }

    def _manual_check_plex(
        self,
        process_name,
        config,
        instance_name,
        block_reason,
        checked_at,
        auto_update_enabled,
        interval_hours,
        start_time,
        next_check_at,
    ):
        plex_media_server_dir = config.get(
            "plex_media_server_dir", "/usr/lib/plexmediaserver"
        )
        if not os.path.exists(plex_media_server_dir):
            return {
                "status": "not_installed",
                "message": "Plex Media Server not installed.",
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        installer = PlexInstaller()
        versions = Versions()
        current_version, error = versions.version_check(
            process_name, instance_name, "plex"
        )
        current_version = installer.normalize_version(current_version or "")
        build = installer.get_architecture()
        if not build:
            return {
                "status": "error",
                "reason": "unsupported_arch",
                "message": "Unsupported architecture.",
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        try:
            latest_version, _ = installer.get_download_info(build)
        except Exception as e:
            return {
                "status": "error",
                "reason": "version_check_failed",
                "message": str(e),
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }
        latest_version = installer.normalize_version(latest_version or "")

        if current_version == latest_version:
            return {
                "status": "no_update",
                "current_version": current_version,
                "available_version": latest_version,
                "checked_at": checked_at,
                "auto_update_enabled": auto_update_enabled,
                "auto_update_interval": interval_hours,
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            }

        status = "update_available"
        if block_reason:
            status = "blocked"

        return {
            "status": status,
            "current_version": current_version,
            "available_version": latest_version,
            "reason": block_reason,
            "checked_at": checked_at,
            "auto_update_enabled": auto_update_enabled,
            "auto_update_interval": interval_hours,
            "auto_update_start_time": start_time,
            "next_check_at": next_check_at,
        }

    def manual_update_install(
        self,
        process_name,
        allow_override=False,
        target=None,
        protection_override=None,
        confirm_major_version=None,
    ):
        if not hasattr(self, "_manual_update_request_lock"):
            self._manual_update_request_lock = threading.Lock()
            self._active_manual_update_request = None
        signature = (
            str(process_name or "").strip(),
            bool(allow_override),
            str(target or "").strip().lower(),
            str(protection_override or "").strip().lower(),
            confirm_major_version,
        )
        request = None
        with self._manual_update_request_lock:
            active = self._active_manual_update_request
            if active is None:
                active = {
                    "signature": signature,
                    "event": threading.Event(),
                    "payload": None,
                }
                self._active_manual_update_request = active
            elif active["signature"] != signature:
                active_name = active["signature"][0] or "another service"
                return {
                    "status": "installing",
                    "reason": "update_in_progress",
                    "message": f"An update for {active_name} is already in progress.",
                }
            else:
                request = active

        if request is not None:
            self.logger.info(
                "Coalescing duplicate manual update install request for %s.",
                process_name,
            )
            request["event"].wait()
            if isinstance(request.get("payload"), dict):
                return dict(request["payload"])
            return {
                "status": "error",
                "reason": "coalesced_update_failed",
                "message": f"The update request for {process_name} failed before producing a result.",
            }

        payload = None
        try:
            with major_update_scope(confirm_major_version, process_name=process_name):
                payload = self._manual_update_install_once(
                    process_name,
                    allow_override=allow_override,
                    target=target,
                    protection_override=protection_override,
                )
            return payload
        except MajorUpdateRequired as error:
            payload = error.payload
            self._safe_record_update_status(process_name, payload)
            return payload
        finally:
            with self._manual_update_request_lock:
                active["payload"] = payload
                active["event"].set()
                if self._active_manual_update_request is active:
                    self._active_manual_update_request = None

    def _manual_update_install_once(
        self,
        process_name,
        allow_override=False,
        target=None,
        protection_override=None,
    ):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
        )

        native_key, native_instance = CONFIG_MANAGER.find_key_for_process(process_name)
        native_config = (
            CONFIG_MANAGER.get_instance(native_instance, native_key)
            if native_key
            else {}
        )
        native_blocker = self._native_provider_update_blocker(
            process_name, native_key, native_config
        )
        if native_blocker:
            return {
                "status": "blocked",
                "reason": "native_provider_migration",
                "message": native_blocker,
            }

        if native_key == "infinidysk" and infinidysk_v2_runtime.is_v2(native_config):
            # The native updater reserves the shared lifecycle lane only for
            # admission checks; downloads and dependency waits run outside it.
            return self._manual_update_install_once_admitted(
                process_name,
                allow_override=allow_override,
                target=target,
                protection_override=protection_override,
            )

        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            blocker = self._infinidysk_migration_update_blocker(key)
            if blocker:
                payload = {
                    "status": "blocked",
                    "reason": "infinidysk_migration_active",
                    "message": blocker,
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            return self._manual_update_install_once_admitted(
                process_name,
                allow_override=allow_override,
                target=target,
                protection_override=protection_override,
            )

    def _manual_update_install_once_admitted(
        self,
        process_name,
        allow_override=False,
        target=None,
        protection_override=None,
    ):
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key) if key else None
        native = key == "infinidysk" and infinidysk_v2_runtime.is_v2(config or {})
        native_recovery = False
        if native:
            from utils.infinidysk_migration_admission import (
                INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            )
            from utils.infinidysk_v2_update import native_update_state

            valid, error = infinidysk_v2_runtime.validate_active_v2_selection(config)
            if not valid:
                payload = {
                    "status": "error",
                    "reason": "unsupported_source",
                    "message": error,
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
                blocker = self._native_runtime_policy_blocker(allow_unlock=True)
                if blocker:
                    payload = {
                        "status": "blocked",
                        "reason": "native_migration_pending",
                        "message": blocker,
                    }
                    self._safe_record_update_status(process_name, payload)
                    return payload
                config = CONFIG_MANAGER.get_instance(instance_name, key)
            state = native_update_state(config, self._native_runtime_journal_root())
            native_recovery = bool(state and state.get("recovery_required"))
        requested_target = str(target or "").strip().lower()
        block_reason = self._get_update_block_reason(config, key) if config else None
        request_is_actionable = bool(
            config
            and self.supports_manual_update(key, config)
            and not (
                block_reason and not allow_override and requested_target != "configured"
            )
            and not (requested_target == "configured" and not block_reason)
        )
        if native_recovery:
            request_is_actionable = True
        if not request_is_actionable:
            if native:
                payload = {
                    "status": "blocked" if block_reason else "error",
                    "reason": block_reason or "configured_target_missing",
                    "message": (
                        "Use Install configured release or explicitly choose latest."
                        if block_reason
                        else "No configured pinned native release is selected."
                    ),
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            return self._manual_update_install_unprotected(
                process_name, allow_override, target
            )
        if key in {"whisparr", "whisparr-v3"}:
            selected = dict(config)
            if allow_override and requested_target != "configured":
                selected.update(
                    {
                        "pinned_version": "",
                        "commit_sha": "",
                        "release_version_enabled": False,
                        "release_version": "",
                        "branch_enabled": False,
                    }
                )
            if requested_target in {"prerelease", "nightly"}:
                selected.update(
                    {
                        "release_version_enabled": True,
                        "release_version": requested_target,
                    }
                )
            try:
                resolve_whisparr_version(selected)
                whisparr_release_selector(selected)
            except WhisparrConfigurationError as error:
                payload = {
                    "status": "error",
                    "reason": "whisparr_configuration",
                    "message": str(error),
                }
                self._safe_record_update_status(process_name, payload)
                return payload
        protection = None
        manager = getattr(self, "media_protection_manager", None)
        if manager is not None:
            # Protection may stop dependent media servers. Review the effective
            # target first, without changing the live source selection.
            if not native and key not in {"silo", "mediastorm", "aiostreams"}:
                selected = dict(config)
                if allow_override and requested_target != "configured":
                    selected.update(
                        pinned_version="",
                        commit_sha="",
                        branch_enabled=False,
                        release_version_enabled=False,
                        release_version="latest",
                    )
                if requested_target in {"prerelease", "nightly"}:
                    selected.update(
                        release_version_enabled=True, release_version=requested_target
                    )
                preview = self._manual_update_check_internal(
                    process_name, selected, key, instance_name
                )
                if preview.get("status") == "error":
                    self._safe_record_update_status(process_name, preview)
                    return preview
                if preview.get("status") in {
                    "update_available",
                    "blocked",
                    "no_update",
                }:
                    check_major_update(
                        preview.get("current_version"), preview.get("available_version")
                    )
            protection = manager.begin_planned(
                process_name, "update", protection_override
            )
            if protection["status"] == "deferred":
                payload = {
                    "status": "protection_required",
                    "message": "Update deferred by media library protection.",
                    "media_protection": protection["preflight"],
                }
                self._safe_record_update_status(process_name, payload)
                return payload
        success = False
        operation_id = INSTALL_CACHE.begin_operation(process_name)
        self._active_install_operation = operation_id
        timing_started = self._begin_update_timing(process_name)
        payload = None
        try:
            INSTALL_CACHE.update_operation(operation_id, stage="preflight")
            try:
                payload = self._manual_update_install_unprotected(
                    process_name, allow_override, target
                )
            except MajorUpdateRequired as error:
                payload = error.payload
                self._safe_record_update_status(process_name, payload)
            success = payload.get("status") in {"updated", "no_update"}
            INSTALL_CACHE.update_operation(
                operation_id,
                stage="complete" if success else "failed",
                status="completed" if success else "failed",
                message=str(payload.get("message") or "")[:1000],
            )
            if protection is not None:
                payload["media_protection"] = protection
            return payload
        finally:
            if not success and not (
                key == "infinidysk" and infinidysk_v2_runtime.is_v2(config)
            ):
                try:
                    self._recover_pending_snapshot(process_name)
                except StopRefused:
                    self.logger.error(
                        "Rollback blocked for %s; retained snapshot for recovery.",
                        process_name,
                    )
            if timing_started:
                self._finish_update_timing(process_name, payload)
            self._active_install_operation = None
            if manager is not None and protection is not None:
                manager.complete_planned(protection.get("token"), success=success)

    def _manual_update_install_unprotected(
        self, process_name, allow_override=False, target=None
    ):
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        requested_target = str(target or "").strip().lower()
        apply_configured_target = requested_target == "configured"
        self.logger.info(
            "Manual update install requested for %s (override=%s, target=%s).",
            process_name,
            bool(allow_override),
            target or "default",
        )
        with self.updating:
            # Resolve the live configuration after acquiring the update lock. A
            # queued manual update must not act on source settings captured
            # before an earlier install completed.
            config = CONFIG_MANAGER.get_instance(instance_name, key)
            if not config:
                payload = {
                    "status": "error",
                    "reason": "config_not_found",
                    "message": f"Configuration for {process_name} not found.",
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            if not self.supports_manual_update(key, config):
                payload = {
                    "status": "unsupported",
                    "reason": "unsupported",
                    "message": f"Manual updates are not supported for {process_name}.",
                }
                self._safe_record_update_status(process_name, payload)
                return payload

            if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
                payload = self._update_native_runtime(
                    process_name,
                    config,
                    key,
                    instance_name,
                    allow_override=allow_override,
                    target=target,
                    manual=True,
                )
                self._safe_record_update_status(process_name, payload)
                return payload

            block_reason = self._get_update_block_reason(config, key)
            if apply_configured_target and not block_reason:
                payload = {
                    "status": "error",
                    "reason": "configured_target_missing",
                    "message": f"No configured pinned source target for {process_name}.",
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            if block_reason and not allow_override and not apply_configured_target:
                payload = {
                    "status": "blocked",
                    "reason": block_reason,
                    "message": f"Updates blocked for {process_name}.",
                }
                self._safe_record_update_status(process_name, payload)
                return payload

            # This transient marker must bypass timing-result buffering so a
            # frontend reconnect cannot observe the previous terminal result.
            self._write_update_status(
                process_name,
                {
                    "status": "installing",
                    "message": f"Installing update for {process_name}.",
                },
            )
            original = {
                "pinned_version": config.get("pinned_version"),
                "commit_sha": config.get("commit_sha"),
                "release_version_enabled": config.get("release_version_enabled"),
                "release_version": config.get("release_version"),
                "branch_enabled": config.get("branch_enabled"),
                "branch": config.get("branch"),
            }
            original_fields = set(config)
            temporary_source_guard = original.copy()
            temporary_selection = not apply_configured_target and (
                allow_override or requested_target in {"prerelease", "nightly"}
            )
            native_override = (
                key in {"navidrome", "kavita"}
                and allow_override
                and not apply_configured_target
            )
            try:
                if apply_configured_target:
                    success, message = self._install_configured_target(
                        process_name,
                        config,
                        key,
                        instance_name,
                        block_reason,
                    )
                else:
                    if allow_override:
                        if not native_override:
                            config["pinned_version"] = ""
                            config["commit_sha"] = ""
                            config["branch_enabled"] = False
                        config["release_version_enabled"] = False
                        # Service setup can persist this temporary selection.
                        # Native installers require a nonempty release selector.
                        config["release_version"] = (
                            "latest" if key in {"navidrome", "kavita"} else ""
                        )
                        temporary_source_guard.update(
                            {
                                source_key: config.get(source_key)
                                for source_key in temporary_source_guard
                            }
                        )
                    if target:
                        target_value = str(target).lower()
                        if target_value in {"prerelease", "nightly"}:
                            config["release_version_enabled"] = True
                            config["release_version"] = target_value
                            temporary_source_guard["release_version_enabled"] = True
                            temporary_source_guard["release_version"] = target_value

                    success, message = self.update_check(
                        process_name, config, key, instance_name
                    )
                if not success:
                    status = "no_update"
                    if isinstance(message, str) and any(
                        marker in message.lower() for marker in ("failed", "error")
                    ):
                        status = "error"
                    payload = {
                        "status": status,
                        "message": message,
                    }
                    self._safe_record_update_status(process_name, payload)
                    return payload

                payload = {
                    "status": "updated",
                    "message": message,
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            finally:
                source_changed_during_update = bool(
                    any(
                        config.get(source_key) != expected_value
                        for source_key, expected_value in temporary_source_guard.items()
                    )
                )
                if source_changed_during_update:
                    self.logger.info(
                        "Preserving newer source selection for %s saved during manual update.",
                        process_name,
                    )
                else:
                    for field, value in original.items():
                        if field in original_fields:
                            config[field] = value
                        else:
                            config.pop(field, None)
                    # Setup can save a temporary override during configuration.
                    # Restore the original selection only on the same live object.
                    if (
                        temporary_selection
                        and CONFIG_MANAGER.get_instance(instance_name, key) is config
                    ):
                        CONFIG_MANAGER.save_config(process_name)

    def _install_configured_target(
        self,
        process_name,
        config,
        key,
        instance_name,
        block_reason,
    ):
        if key in {"dumb_frontend", "cli_debrid", "zilean"}:
            result = self._update_image_runtime_override(
                process_name, config, key, instance_name, force=True
            )
            if result is not None:
                return result
        if key == "bazarr":
            return self._update_bazarr(
                process_name, config, key, instance_name, force=True
            )
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
            payload = self._update_native_runtime(
                process_name,
                config,
                key,
                instance_name,
                target="configured",
                manual=True,
            )
            return payload.get("status") == "updated", payload.get("message")
        if key in {"whisparr", "whisparr-v3"}:
            return self._update_whisparr(
                process_name, config, key, instance_name, force=True
            )
        if key in {"sonarr", "radarr", "lidarr", "sportarr", "prowlarr", "readarr"}:
            return self.update_check_arr_latest(
                process_name, config, key, instance_name, force=True
            )

        if key == "silo":
            return self._update_silo(
                process_name, config, key, instance_name, force=True
            )

        if key == "sabnzbd":
            return self._update_sabnzbd(
                process_name, config, key, instance_name, force=True
            )

        if key == "audiobookshelf":
            return self._update_audiobookshelf(
                process_name, config, key, instance_name, force=True
            )

        if key == "navidrome":
            return self._update_navidrome(
                process_name, config, key, instance_name, force=True
            )

        if key == "kavita":
            return self._update_kavita(
                process_name, config, key, instance_name, force=True
            )

        if key == "chaptarr":
            return self._update_chaptarr(
                process_name, config, key, instance_name, force=True
            )

        if key == "cleanuparr":
            return self._update_cleanuparr(
                process_name, config, key, instance_name, force=True
            )

        if block_reason in {"release", "pinned_version"} and key not in {
            "infinidysk",
            "aiostreams",
            "mediastorm",
        }:
            current, _ = Versions().version_check(process_name, instance_name, key)
            selected = config.get(
                "pinned_version"
                if block_reason == "pinned_version"
                else "release_version"
            )
            check_major_update(current, selected)

        def install_selected_source():
            # Manual fixed-release installs must bypass the scheduled-update
            # guard and same-version skip. Dedicated service installers retain
            # ownership of their source selection and installation layout.
            candidate_first = key in {"dumb_frontend", "traefik_proxy_admin"}
            explicit_source = candidate_first or key in {"infinidysk", "tautulli"}
            if block_reason == "release" and key not in SERVICE_MANAGED_SOURCE_KEYS:
                success, error = setup_release_version(
                    self.process_handler, config, process_name, key
                )
            elif explicit_source and block_reason in {"branch", "commit"}:
                success, error = setup_branch_version(
                    self.process_handler, config, process_name, key
                )
            else:
                return setup_project(self.process_handler, process_name)

            if not success or candidate_first:
                return success, error
            return configure_project(self.process_handler, process_name)

        if key in {"dumb_frontend", "traefik_proxy_admin"}:
            source_identity = self._configured_target_label(config, block_reason, key)

            def install_candidate():
                return install_selected_source()

            if key == "dumb_frontend":
                return self._transactional_frontend_update(
                    process_name,
                    config,
                    key,
                    instance_name,
                    source_identity,
                    install_candidate,
                )
            return self._transactional_tpa_update(
                process_name,
                config,
                key,
                instance_name,
                source_identity,
                install_candidate,
            )

        if key == "infinidysk":
            supported, error = validate_infinidysk_source(config, self.downloader)
            if not supported:
                return False, error

        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            if process_name in self.process_handler.setup_tracker:
                self.process_handler.setup_tracker.remove(process_name)

        success, error = install_selected_source()
        if not success:
            return (
                False,
                f"Failed to install configured target for {process_name}: {error}",
            )

        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"

        target_label = self._configured_target_label(config, block_reason, key)
        return True, f"Installed configured {target_label} for {process_name}."

    def _transactional_frontend_update(
        self,
        process_name,
        config,
        key,
        instance_name,
        source_identity,
        installer,
    ):
        """Build the replacement UI while the currently served UI stays online."""
        original_dir = os.path.realpath(config.get("config_dir") or "/dumb/frontend")
        transaction = DirectoryReleaseTransaction(original_dir, process_name)
        operation_id = self._active_install_operation
        original_excludes = list(config.get("exclude_dirs") or [])
        original_env = dict(config.get("env") or {})
        candidate_dir = transaction.prepare()

        try:
            if operation_id:
                INSTALL_CACHE.update_operation(operation_id, stage="building")
            transaction.mark_building()
            config["config_dir"] = candidate_dir
            config["exclude_dirs"] = [
                str(value).replace(original_dir, candidate_dir, 1)
                for value in original_excludes
            ]
            success, error = installer()
            if not success:
                transaction.abandon(str(error))
                return (
                    False,
                    f"Candidate build failed; existing frontend retained: {error}",
                )

            required = (
                os.path.join(candidate_dir, "package.json"),
                os.path.join(candidate_dir, ".output", "server", "index.mjs"),
            )
            invalid_required = [
                os.path.relpath(path, candidate_dir)
                for path in required
                if not os.path.isfile(path) or os.path.getsize(path) <= 0
            ]
            if invalid_required:
                invalid_summary = ", ".join(invalid_required)
                self.logger.error(
                    "Frontend candidate verification failed at %s; missing or "
                    "empty required artifacts: %s",
                    candidate_dir,
                    invalid_summary,
                )
                transaction.abandon("candidate verification failed")
                return (
                    False,
                    "Candidate verification failed; missing or empty artifacts: "
                    f"{invalid_summary}. Existing frontend retained.",
                )
        finally:
            config["config_dir"] = original_dir
            config["exclude_dirs"] = original_excludes
            restored_env = dict(config.get("env") or original_env)
            config["env"] = {
                env_key: (
                    env_value.replace(candidate_dir, original_dir)
                    if isinstance(env_value, str)
                    else env_value
                )
                for env_key, env_value in restored_env.items()
            }
            CONFIG_MANAGER.save_config(process_name)

        try:
            if operation_id:
                INSTALL_CACHE.update_operation(operation_id, stage="activating")
            if process_name in self.process_handler.process_names:
                stop_error = _process_stop_error(
                    self.process_handler.stop_process(process_name)
                )
                if stop_error:
                    if operation_id:
                        INSTALL_CACHE.update_operation(
                            operation_id,
                            stage="activation_refused",
                            rollback_performed=0,
                        )
                    return (
                        False,
                        f"Candidate frontend activation was refused because {process_name} could not be stopped safely; rollback was not attempted: {stop_error}",
                    )
                self._mark_update_downtime_started(process_name)
            transaction.activate()
            with self.process_handler.setup_tracker_lock:
                self.process_handler.setup_tracker.discard(process_name)
            configured, error = configure_project(self.process_handler, process_name)
            if not configured:
                raise RuntimeError(f"candidate configuration failed: {error}")
            process, error = self.start_process(
                process_name, config, key, instance_name
            )
            if not process:
                raise RuntimeError(error or "candidate process failed to start")
            healthy, health_error = self._wait_for_update_health(process_name)
            if not healthy:
                raise RuntimeError(
                    f"candidate failed health stabilization: {health_error}"
                )
            transaction.commit()
            return (
                True,
                f"Updated {process_name} transactionally ({source_identity}).",
            )
        except StopRefused as error:
            # A refusal before activation is terminal for this attempt. Do not
            # retry stop or roll back files while the old process may be live.
            if operation_id:
                INSTALL_CACHE.update_operation(
                    operation_id,
                    stage="activation_refused",
                    rollback_performed=0,
                )
            return (
                False,
                f"Candidate frontend activation was refused because {process_name} could not be stopped safely; rollback was not attempted: {error}",
            )
        except Exception as error:
            process_was_tracked = process_name in self.process_handler.process_names
            stop_error = _process_stop_error(
                self.process_handler.stop_process(process_name)
            )
            if stop_error:
                if operation_id:
                    INSTALL_CACHE.update_operation(
                        operation_id,
                        stage="rollback_failed",
                        rollback_performed=0,
                    )
                return (
                    False,
                    f"Candidate activation failed ({error}); {process_name} could not be stopped safely, so rollback was not attempted: {stop_error}",
                )
            if process_was_tracked:
                self._mark_update_downtime_started(process_name)
            rolled_back = transaction.rollback()
            if operation_id:
                INSTALL_CACHE.update_operation(
                    operation_id,
                    stage="rolled_back" if rolled_back else "rollback_failed",
                    rollback_performed=1,
                )
            rollback_healthy = False
            if rolled_back:
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)
                configured, configure_error = configure_project(
                    self.process_handler, process_name
                )
                if configured:
                    restored_process, _ = self.start_process(
                        process_name, config, key, instance_name
                    )
                    if restored_process:
                        rollback_healthy, _ = self._wait_for_update_health(process_name)
                else:
                    self.logger.error(
                        "Failed to configure restored frontend %s: %s",
                        process_name,
                        configure_error,
                    )
            return (
                False,
                f"Candidate activation failed ({error}); "
                + (
                    "previous frontend restored."
                    if rollback_healthy
                    else (
                        "previous frontend files restored, but readiness was not confirmed."
                        if rolled_back
                        else "automatic rollback also failed."
                    )
                ),
            )
        finally:
            if not transaction.activated:
                transaction.abandon()

    def _transactional_tpa_update(
        self,
        process_name,
        config,
        key,
        instance_name,
        source_identity,
        installer,
    ):
        """Build TPA off-line, then atomically activate and health-check it."""
        original_dir = os.path.realpath(
            config.get("config_dir") or "/traefik-proxy-admin"
        )
        transaction = DirectoryReleaseTransaction(original_dir, process_name)
        operation_id = self._active_install_operation
        original_excludes = list(config.get("exclude_dirs") or [])
        original_env = dict(config.get("env") or {})
        candidate_dir = transaction.prepare()
        artifact_identity = self._immutable_artifact_identity(config, source_identity)
        toolchain = {}
        for name, command in (
            ("node", ["node", "--version"]),
            ("pnpm", ["pnpm", "--version"]),
        ):
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, timeout=10
                )
                toolchain[name] = (result.stdout or "unknown").strip()
            except (OSError, subprocess.SubprocessError):
                toolchain[name] = "unknown"
        build_key = INSTALL_CACHE.build_key(
            key,
            artifact_identity,
            inputs=[__file__, os.path.join(os.path.dirname(__file__), "setup.py")],
            toolchain=toolchain,
        )
        artifact_hit = False
        try:
            if operation_id:
                INSTALL_CACHE.update_operation(operation_id, stage="artifact_restore")
            artifact_hit, _ = INSTALL_CACHE.restore_artifact(
                key, build_key, candidate_dir
            )
            if artifact_hit and not (
                os.path.isfile(os.path.join(candidate_dir, "package.json"))
                and os.path.isfile(os.path.join(candidate_dir, ".next", "BUILD_ID"))
                and os.path.isfile(
                    os.path.join(candidate_dir, ".next", "standalone", "server.js")
                )
            ):
                artifact_hit = False
                shutil.rmtree(candidate_dir)
                os.makedirs(candidate_dir)

            if not artifact_hit:
                if operation_id:
                    INSTALL_CACHE.update_operation(
                        operation_id, stage="building", cache_misses=1
                    )
                transaction.mark_building()
                config["config_dir"] = candidate_dir
                config["exclude_dirs"] = [
                    str(value).replace(original_dir, candidate_dir, 1)
                    for value in original_excludes
                ]
                success, error = installer()
                if not success:
                    transaction.abandon(str(error))
                    return (
                        False,
                        f"Candidate build failed; existing runtime retained: {error}",
                    )
                required = (
                    os.path.join(candidate_dir, "package.json"),
                    os.path.join(candidate_dir, ".next", "BUILD_ID"),
                )
                if not all(
                    os.path.isfile(path) and os.path.getsize(path) > 0
                    for path in required
                ):
                    transaction.abandon("candidate verification failed")
                    return (
                        False,
                        "Candidate verification failed; existing runtime retained.",
                    )
                if os.path.isfile(
                    os.path.join(candidate_dir, ".next", "standalone", "server.js")
                ):
                    try:
                        INSTALL_CACHE.store_artifact(
                            key,
                            build_key,
                            candidate_dir,
                            excluded=("node_modules", "cache", ".git"),
                        )
                    except (OSError, ValueError) as error:
                        self.logger.warning(
                            "TPA artifact cache write failed safely: %s", error
                        )
            elif operation_id:
                INSTALL_CACHE.update_operation(
                    operation_id, stage="artifact_restored", cache_hits=1
                )
        finally:
            config["config_dir"] = original_dir
            config["exclude_dirs"] = original_excludes
            restored_env = dict(config.get("env") or original_env)
            config["env"] = {
                env_key: (
                    env_value.replace(candidate_dir, original_dir)
                    if isinstance(env_value, str)
                    else env_value
                )
                for env_key, env_value in restored_env.items()
            }
            CONFIG_MANAGER.save_config(process_name)

        try:
            if operation_id:
                INSTALL_CACHE.update_operation(operation_id, stage="activating")
            if process_name in self.process_handler.process_names:
                stop_error = _process_stop_error(
                    self.process_handler.stop_process(process_name)
                )
                if stop_error:
                    if operation_id:
                        INSTALL_CACHE.update_operation(
                            operation_id,
                            stage="activation_refused",
                            rollback_performed=0,
                        )
                    return (
                        False,
                        f"Candidate runtime activation was refused because {process_name} could not be stopped safely; rollback was not attempted: {stop_error}",
                    )
                self._mark_update_downtime_started(process_name)
            transaction.activate()
            with self.process_handler.setup_tracker_lock:
                self.process_handler.setup_tracker.discard(process_name)
            configured, error = configure_project(self.process_handler, process_name)
            if not configured:
                raise RuntimeError(f"candidate configuration failed: {error}")
            process, error = self.start_process(
                process_name, config, key, instance_name
            )
            if not process:
                raise RuntimeError(error or "candidate process failed to start")
            healthy, health_error = self._wait_for_update_health(process_name)
            if not healthy:
                raise RuntimeError(
                    f"candidate failed health stabilization: {health_error}"
                )
            transaction.commit()
            return (
                True,
                f"Updated {process_name} transactionally ({artifact_identity}).",
            )
        except StopRefused as error:
            # A refusal before activation is terminal for this attempt. Do not
            # retry stop or roll back files while the old process may be live.
            if operation_id:
                INSTALL_CACHE.update_operation(
                    operation_id,
                    stage="activation_refused",
                    rollback_performed=0,
                )
            return (
                False,
                f"Candidate runtime activation was refused because {process_name} could not be stopped safely; rollback was not attempted: {error}",
            )
        except Exception as error:
            process_was_tracked = process_name in self.process_handler.process_names
            stop_error = _process_stop_error(
                self.process_handler.stop_process(process_name)
            )
            if stop_error:
                if operation_id:
                    INSTALL_CACHE.update_operation(
                        operation_id,
                        stage="rollback_failed",
                        rollback_performed=0,
                    )
                return (
                    False,
                    f"Candidate activation failed ({error}); {process_name} could not be stopped safely, so rollback was not attempted: {stop_error}",
                )
            if process_was_tracked:
                self._mark_update_downtime_started(process_name)
            rolled_back = transaction.rollback()
            if operation_id:
                INSTALL_CACHE.update_operation(
                    operation_id,
                    stage="rolled_back" if rolled_back else "rollback_failed",
                    rollback_performed=1,
                )
            if rolled_back:
                with self.process_handler.setup_tracker_lock:
                    self.process_handler.setup_tracker.discard(process_name)
                configure_project(self.process_handler, process_name)
                self.start_process(process_name, config, key, instance_name)
            return (
                False,
                f"Candidate activation failed ({error}); "
                + (
                    "previous runtime restored."
                    if rolled_back
                    else "automatic rollback also failed."
                ),
            )
        finally:
            if not transaction.activated:
                transaction.abandon()

    def _cancel_auto_update_job(self, process_name):
        existing_job = Update._jobs.get(process_name)
        if existing_job:
            try:
                self._cancel_scheduler_job(existing_job)
            except Exception:
                pass
            Update._jobs.pop(process_name, None)
        Update._next_check_at.pop(process_name, None)
        with Update._scheduled_work_lock:
            Update._pressure_deferred_updates.discard(process_name)

    def update_schedule(self, process_name, config, key, instance_name):
        commit_sha = str(config.get("commit_sha") or "").strip().lower()
        if commit_sha:
            self._cancel_auto_update_job(process_name)
            self._safe_record_update_status(
                process_name,
                {
                    "status": "blocked",
                    "reason": "commit",
                    "message": (
                        f"{process_name} is pinned to commit {commit_sha[:12]}. "
                        "Automatic updates are disabled until the pin is changed or cleared."
                    ),
                    "auto_update_enabled": False,
                    "next_check_at": None,
                },
            )
            return

        interval_minutes = int(self.auto_update_interval(process_name, config) * 60)
        start_time = self.auto_update_start_time(process_name, config)
        self.logger.debug(
            f"Scheduling automatic update check every {interval_minutes} minutes for {process_name} (start time: {start_time})"
        )

        existing_job = Update._jobs.get(process_name)
        if existing_job:
            try:
                self._cancel_scheduler_job(existing_job)
            except Exception:
                pass
        next_check_at = self._calculate_next_check_at(process_name, config)
        Update._next_check_at[process_name] = next_check_at
        with Update._scheduler_lock:
            job = self.scheduler.every(1).minutes.do(
                self._dispatch_scheduled_update_if_due,
                process_name,
                config,
                key,
                instance_name,
            )
        Update._jobs[process_name] = job
        self.logger.debug(
            f"Scheduled automatic update check for {process_name}, w/ key: {key}, and job ID: {id(job)}"
        )
        self._safe_record_update_status(
            process_name,
            {
                "status": "scheduled",
                "auto_update_enabled": True,
                "auto_update_mode": self.auto_update_mode(config),
                "auto_update_interval": self.auto_update_interval(process_name, config),
                "auto_update_start_time": start_time,
                "next_check_at": next_check_at,
            },
        )

        self._ensure_scheduler_running(process_name)

    def _ensure_scheduler_running(self, process_name):
        with Update._schedule_thread_lock:
            if Update._schedule_thread_started:
                self.logger.debug(
                    "Scheduler loop already active; skipping duplicate for %s. Active loops: %d, jobs: %d, thread: %s",
                    process_name,
                    Update._schedule_thread_count,
                    len(self.scheduler.jobs),
                    threading.current_thread().name,
                )
                return
            Update._schedule_thread_started = True
            Update._schedule_thread_count += 1
            thread = threading.Thread(
                target=self._run_scheduler_loop, name="update-scheduler", daemon=True
            )
            try:
                thread.start()
            except Exception:
                Update._schedule_thread_started = False
                Update._schedule_thread_count -= 1
                raise
            self.logger.debug(
                "Scheduler loop started for %s. Active loops: %d, jobs: %d, thread: %s",
                process_name,
                Update._schedule_thread_count,
                len(self.scheduler.jobs),
                thread.name,
            )

    def _run_scheduler_loop(self):
        try:
            while not self.process_handler.shutting_down:
                try:
                    with Update._scheduler_lock:
                        self.scheduler.run_pending()
                except Exception as error:
                    self.logger.error("Scheduler tick failed: %s", error, exc_info=True)
                try:
                    self._report_running_scheduled_work()
                except Exception as error:
                    self.logger.error(
                        "Scheduler progress report failed: %s", error, exc_info=True
                    )
                time.sleep(1)
        finally:
            with Update._scheduled_work_lock:
                outstanding = list(Update._active_scheduled_work)
            if outstanding:
                self.logger.warning(
                    "Scheduler stopped dispatching during shutdown; running workers "
                    "retain their safety locks until they return: %s",
                    outstanding,
                )
            with Update._schedule_thread_lock:
                Update._schedule_thread_started = False
                if Update._schedule_thread_count > 0:
                    Update._schedule_thread_count -= 1
                self.logger.debug(
                    "Scheduler loop stopped. Active loops: %d, jobs: %d, thread: %s",
                    Update._schedule_thread_count,
                    len(self.scheduler.jobs),
                    threading.current_thread().name,
                )

    def reschedule_auto_update(self, process_name):
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key)
        if not config:
            return False, "Configuration not found"
        if config.get("enabled") is False:
            self._cancel_auto_update_job(process_name)
            self._safe_record_update_status(
                process_name,
                {
                    "status": "disabled",
                    "reason": "service_disabled",
                    "message": "The saved policy applies when this service is enabled.",
                    "auto_update_enabled": False,
                    "next_check_at": None,
                },
            )
            return True, "Policy saved for the next service start"
        block_reason = self._get_update_block_reason(config, key)
        if not config.get("auto_update") or block_reason:
            self._cancel_auto_update_job(process_name)
            blocked_by_source = bool(block_reason)
            target_label = (
                self._configured_target_label(config, block_reason, key)
                if block_reason
                else None
            )
            self._safe_record_update_status(
                process_name,
                {
                    "status": "blocked" if blocked_by_source else "disabled",
                    "reason": block_reason,
                    "message": (
                        f"{process_name} is pinned to {target_label}. "
                        "Automatic updates are disabled until the source selection is changed."
                        if blocked_by_source
                        else "Auto-update disabled"
                    ),
                    "auto_update_enabled": False,
                    "auto_update_mode": self.auto_update_mode(config),
                    "auto_update_interval": self.auto_update_interval(
                        process_name, config
                    ),
                    "auto_update_start_time": self.auto_update_start_time(
                        process_name, config
                    ),
                    "next_check_at": None,
                },
            )
            if blocked_by_source:
                if block_reason == "commit":
                    return True, "Auto-update disabled by commit pin"
                return True, f"Auto-update disabled by {target_label}"
            return True, "Auto-update disabled"

        self.update_schedule(process_name, config, key, instance_name)
        return True, "Auto-update rescheduled"

    def _cancel_symlink_backup_job(self, process_name, *, preserve_next_at=False):
        existing_job = Update._symlink_backup_jobs.get(process_name)
        if existing_job:
            try:
                self._cancel_scheduler_job(existing_job)
            except Exception:
                pass
            Update._symlink_backup_jobs.pop(process_name, None)
        if not preserve_next_at:
            Update._symlink_backup_next_at.pop(process_name, None)

    def cancel_service_schedules(self, process_name):
        """Cancel schedules and return their exact jobs for failure recovery."""
        with Update._scheduler_lock:
            with Update._scheduled_work_lock:
                symlink_backup_in_flight = (
                    "symlink_backup",
                    process_name,
                ) in Update._active_scheduled_work
            snapshot = {
                "auto_update_job": Update._jobs.get(process_name),
                "auto_update_next_at": Update._next_check_at.get(process_name),
                "symlink_backup_job": Update._symlink_backup_jobs.get(process_name),
                "symlink_backup_next_at": Update._symlink_backup_next_at.get(
                    process_name
                ),
                "symlink_backup_in_flight": symlink_backup_in_flight,
            }
            self._cancel_auto_update_job(process_name)
            self._cancel_symlink_backup_job(
                process_name, preserve_next_at=symlink_backup_in_flight
            )
        return snapshot

    def reschedule_service_schedules(self, process_name, snapshot=None):
        """Restore cancelled schedule jobs after a failed service reset."""
        if isinstance(snapshot, dict):
            refresh_symlink_schedule = bool(snapshot.get("symlink_backup_in_flight"))
            with Update._scheduler_lock:
                for job_key, due_key, jobs, due_times in (
                    (
                        "auto_update_job",
                        "auto_update_next_at",
                        Update._jobs,
                        Update._next_check_at,
                    ),
                    (
                        "symlink_backup_job",
                        "symlink_backup_next_at",
                        Update._symlink_backup_jobs,
                        Update._symlink_backup_next_at,
                    ),
                ):
                    job = snapshot.get(job_key)
                    if job is None:
                        continue
                    current = jobs.get(process_name)
                    if current is not None and current is not job:
                        self._cancel_scheduler_job(current)
                    if job not in self.scheduler.jobs:
                        self.scheduler.jobs.append(job)
                    jobs[process_name] = job
                    if job_key == "symlink_backup_job" and refresh_symlink_schedule:
                        # Keep the live deadline: the worker may not have
                        # consumed it yet, or may already have advanced it.
                        # Reset recovery must not replace either state with the
                        # stale snapshot deadline.
                        continue
                    due_at = snapshot.get(due_key)
                    if due_at is None:
                        due_times.pop(process_name, None)
                    else:
                        due_times[process_name] = due_at
            if refresh_symlink_schedule:
                try:
                    self.reschedule_symlink_backup(process_name, preserve_next_at=True)
                except Exception as error:
                    self.logger.error(
                        "Failed to refresh the symlink backup schedule for %s "
                        "after a service reset: %s",
                        process_name,
                        error,
                    )
            return

        # Compatibility for callers without a captured snapshot.
        for schedule_name, reschedule in (
            ("auto-update", self.reschedule_auto_update),
            ("symlink backup", self.reschedule_symlink_backup),
        ):
            try:
                reschedule(process_name)
            except Exception as error:
                self.logger.error(
                    "Failed to restore %s schedule for %s after service reset: %s",
                    schedule_name,
                    process_name,
                    error,
                )

    def schedule_symlink_backup(
        self, process_name, config, key, instance_name, *, preserve_next_at=False
    ):
        if not self.supports_symlink_backup(key):
            return
        self._cancel_symlink_backup_job(process_name, preserve_next_at=preserve_next_at)
        interval_hours = self.symlink_backup_interval(process_name, config)
        start_time = self.symlink_backup_start_time(process_name, config)
        retention_count = self.symlink_backup_retention_count(process_name, config)
        next_backup_at = (
            Update._symlink_backup_next_at.get(process_name)
            if preserve_next_at
            else None
        )
        if next_backup_at is None:
            next_backup_at = self._calculate_next_run_at(interval_hours, start_time)
            Update._symlink_backup_next_at[process_name] = next_backup_at
        with Update._scheduler_lock:
            job = self.scheduler.every(1).minutes.do(
                self._dispatch_scheduled_symlink_backup_if_due,
                process_name,
                key,
                instance_name,
            )
        Update._symlink_backup_jobs[process_name] = job
        self._safe_record_symlink_backup_status(
            process_name,
            {
                "status": "scheduled",
                "symlink_backup_enabled": True,
                "symlink_backup_interval": interval_hours,
                "symlink_backup_start_time": start_time,
                "symlink_backup_path": self.symlink_backup_path(process_name, config),
                "symlink_backup_include_broken": self.symlink_backup_include_broken(
                    config
                ),
                "symlink_backup_roots": self.symlink_backup_roots(config),
                "symlink_backup_retention_count": retention_count,
                "next_backup_at": next_backup_at,
            },
        )
        self.logger.debug(
            "Scheduled symlink backup for %s every %s hours (start time: %s, next: %s).",
            process_name,
            interval_hours,
            start_time,
            next_backup_at,
        )
        self._ensure_scheduler_running(process_name)

    def _run_scheduled_symlink_backup_if_due(self, process_name, key, instance_name):
        latest_config = CONFIG_MANAGER.get_instance(instance_name, key)
        if not latest_config or not self.symlink_backup_enabled(
            process_name, latest_config, key
        ):
            self._cancel_symlink_backup_job(process_name)
            return self._finish_scheduled_work_status(
                "symlink_backup",
                process_name,
                {
                    "status": "disabled",
                    "reason": "symlink_backup_disabled",
                    "next_backup_at": None,
                },
            )

        now_ts = int(time.time())
        due_at = Update._symlink_backup_next_at.get(process_name)
        if due_at is None:
            due_at = self._calculate_next_symlink_backup_at(
                process_name, latest_config, now_ts
            )
            Update._symlink_backup_next_at[process_name] = due_at
        if now_ts < due_at:
            return self._finish_scheduled_work_status(
                "symlink_backup",
                process_name,
                {
                    "status": "scheduled",
                    "last_run_status": "rescheduled",
                    "message": "Scheduled work was rescheduled before execution.",
                    "next_backup_at": due_at,
                },
            )

        next_due_at = self._calculate_next_symlink_backup_at(
            process_name, latest_config, now_ts + 1
        )
        Update._symlink_backup_next_at[process_name] = next_due_at
        self._run_symlink_backup(
            process_name, latest_config, key, instance_name, now_ts, next_due_at
        )

    def _run_symlink_backup(
        self, process_name, config, key, instance_name, run_ts=None, next_backup_at=None
    ):
        if run_ts is None:
            run_ts = int(time.time())
        from utils.symlink_repair import (
            backup_symlink_manifest,
            prune_symlink_backup_manifests,
        )

        path_template = self.symlink_backup_path(process_name, config)
        backup_path = self._resolve_symlink_backup_path(
            process_name, path_template, run_ts
        )
        include_broken = self.symlink_backup_include_broken(config)
        roots = self.symlink_backup_roots(config)
        interval_hours = self.symlink_backup_interval(process_name, config)
        start_time = self.symlink_backup_start_time(process_name, config)
        retention_count = self.symlink_backup_retention_count(process_name, config)
        if next_backup_at is None:
            next_backup_at = self._calculate_next_symlink_backup_at(
                process_name, config, run_ts + 1
            )
            Update._symlink_backup_next_at[process_name] = next_backup_at

        backup_destination_id = selected_backup_destination(config)
        try:
            backup_options = {
                "roots": roots,
                "backup_path": backup_path,
                "include_broken": include_broken,
            }
            if backup_destination_id:
                backup_options.update(
                    backup_destination_id=backup_destination_id,
                    process_name=process_name,
                    scheduled=True,
                )
            report = backup_symlink_manifest(**backup_options)
            if backup_destination_id:
                prune_report = prune_symlink_backup_manifests(
                    backup_destination_id,
                    process_name,
                    retention_count,
                    latest_reference=report.get("backup_manifest"),
                )
            else:
                prune_report = self._prune_symlink_backup_manifests(
                    process_name=process_name,
                    path_template=path_template,
                    retention_count=retention_count,
                )
            payload = {
                "status": "completed",
                "message": "Symlink backup completed.",
                "symlink_backup_enabled": True,
                "symlink_backup_interval": interval_hours,
                "symlink_backup_start_time": start_time,
                "symlink_backup_path": path_template,
                "symlink_backup_include_broken": include_broken,
                "symlink_backup_roots": roots,
                "symlink_backup_retention_count": retention_count,
                "next_backup_at": next_backup_at,
                "last_backup_at": run_ts,
                "last_backup_manifest": report.get("backup_manifest"),
                "backup_destination_id": backup_destination_id or "",
                "sha256": report.get("sha256"),
                "verified": report.get("verified"),
                "scanned_symlinks": report.get("scanned_symlinks"),
                "recorded_entries": report.get("recorded_entries"),
                "pruned_backups": prune_report.get("pruned"),
                "retention_errors": prune_report.get("errors"),
                "errors": report.get("errors"),
            }
            return self._finish_scheduled_work_status(
                "symlink_backup", process_name, payload
            )
        except Exception as e:
            self.logger.error(
                "Scheduled symlink backup failed for %s: %s", process_name, e
            )
            return self._finish_scheduled_work_status(
                "symlink_backup",
                process_name,
                {
                    "status": "error",
                    "message": str(e),
                    "backup_destination_id": backup_destination_id or "",
                    "symlink_backup_enabled": True,
                    "symlink_backup_interval": interval_hours,
                    "symlink_backup_start_time": start_time,
                    "symlink_backup_path": path_template,
                    "symlink_backup_include_broken": include_broken,
                    "symlink_backup_roots": roots,
                    "symlink_backup_retention_count": retention_count,
                    "next_backup_at": next_backup_at,
                    "last_backup_at": run_ts,
                },
            )

    def reschedule_symlink_backup(self, process_name, *, preserve_next_at=False):
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key)
        if not config:
            return False, "Configuration not found"

        if not self.supports_symlink_backup(key):
            self._cancel_symlink_backup_job(process_name)
            self._safe_record_symlink_backup_status(
                process_name,
                {
                    "status": "unsupported",
                    "message": "Symlink backup scheduling is not supported for this service.",
                    "symlink_backup_enabled": False,
                    "next_backup_at": None,
                },
            )
            return False, "Symlink backup scheduling not supported for this service"

        if not self.symlink_backup_enabled(process_name, config, key):
            self._cancel_symlink_backup_job(process_name)
            self._safe_record_symlink_backup_status(
                process_name,
                {
                    "status": "disabled",
                    "symlink_backup_enabled": False,
                    "symlink_backup_interval": self.symlink_backup_interval(
                        process_name, config
                    ),
                    "symlink_backup_start_time": self.symlink_backup_start_time(
                        process_name, config
                    ),
                    "symlink_backup_path": self.symlink_backup_path(
                        process_name, config
                    ),
                    "symlink_backup_include_broken": self.symlink_backup_include_broken(
                        config
                    ),
                    "symlink_backup_roots": self.symlink_backup_roots(config),
                    "symlink_backup_retention_count": self.symlink_backup_retention_count(
                        process_name, config
                    ),
                    "next_backup_at": None,
                },
            )
            return True, "Symlink backup schedule disabled"

        self.schedule_symlink_backup(
            process_name,
            config,
            key,
            instance_name,
            preserve_next_at=preserve_next_at,
        )
        return True, "Symlink backup schedule rescheduled"

    def auto_update_interval(self, process_name, config):
        default_interval = 24
        try:
            interval = config.get("auto_update_interval", default_interval)
        except Exception as e:
            self.logger.error(
                f"Failed to retrieve auto_update_interval for {process_name}: {e}"
            )
            interval = default_interval

        return interval

    @staticmethod
    def auto_update_mode(config):
        """Return the scheduled update action, preserving install as the legacy default."""
        mode = str((config or {}).get("auto_update_mode") or "install").strip()
        if mode == "check_only":
            return mode
        return "install"

    def auto_update_start_time(self, process_name, config):
        default_start_time = "04:00"
        try:
            raw_value = str(config.get("auto_update_start_time", default_start_time))
            normalized = raw_value.strip()
            datetime.strptime(normalized, "%H:%M")
            return normalized
        except Exception:
            self.logger.warning(
                "Invalid auto_update_start_time for %s. Falling back to %s",
                process_name,
                default_start_time,
            )
            return default_start_time

    def _calculate_next_run_at(self, interval_hours, start_time, now_ts=None):
        if now_ts is None:
            now_ts = int(time.time())
        interval_seconds = max(60, int(interval_hours * 3600))
        hour, minute = [int(part) for part in start_time.split(":", 1)]
        now_dt = datetime.fromtimestamp(now_ts)
        anchor_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        anchor_ts = int(anchor_dt.timestamp())

        if now_ts <= anchor_ts:
            return anchor_ts

        elapsed = now_ts - anchor_ts
        intervals_elapsed = (elapsed + interval_seconds - 1) // interval_seconds
        return anchor_ts + intervals_elapsed * interval_seconds

    def _calculate_next_check_at(self, process_name, config, now_ts=None):
        interval_hours = self.auto_update_interval(process_name, config)
        start_time = self.auto_update_start_time(process_name, config)
        return self._calculate_next_run_at(interval_hours, start_time, now_ts)

    def _should_run_install_phase_for_preinstalled(
        self, process_name, key, instance_name, config
    ):
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
            return not bool(infinidysk_v2_runtime.installed_active_v2_version(config))
        if key == "silo":
            try:
                selector = silo_install_selector(config)
            except SiloInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/silo"
            return not (
                silo_runtime_ready(runtime)
                and silo_runtime_matches_selection(runtime, selector)
            )
        if key == "sabnzbd":
            try:
                selector = sabnzbd_install_selector(config)
            except SABnzbdInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/sabnzbd"
            return not (
                sabnzbd_runtime_ready(runtime)
                and sabnzbd_runtime_matches_selection(runtime, selector)
            )
        if key == "audiobookshelf":
            try:
                selector = audiobookshelf_install_selector(config)
            except AudiobookshelfInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/audiobookshelf"
            return not (
                audiobookshelf_runtime_ready(runtime)
                and audiobookshelf_runtime_matches_selection(runtime, selector)
            )
        if key == "navidrome":
            try:
                selector = navidrome_install_selector(config)
            except NavidromeInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/navidrome"
            return not (
                navidrome_runtime_ready(runtime)
                and navidrome_runtime_matches_selection(runtime, selector)
            )
        if key == "kavita":
            try:
                selector = kavita_install_selector(config)
            except KavitaInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/kavita"
            data_dir = config.get("data_dir") or "/data/kavita"
            service_uid = CONFIG_MANAGER.get("puid")
            service_gid = CONFIG_MANAGER.get("pgid")
            return not (
                kavita_runtime_ready(
                    runtime,
                    data_dir,
                    service_uid=service_uid,
                    service_gid=service_gid,
                )
                and kavita_runtime_matches_selection(
                    runtime,
                    selector,
                    data_dir,
                    service_uid=service_uid,
                    service_gid=service_gid,
                )
            )
        if key == "chaptarr":
            try:
                selector = chaptarr_install_selector(config)
            except ChaptarrInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/chaptarr"
            return not (
                chaptarr_runtime_ready(runtime)
                and chaptarr_runtime_matches_selection(runtime, selector)
            )
        if key == "cleanuparr":
            try:
                selector = cleanuparr_install_selector(config)
            except CleanuparrInstallError:
                return True
            runtime = config.get("runtime_dir") or "/opt/cleanuparr/default"
            return not (
                cleanuparr_runtime_ready(runtime)
                and cleanuparr_runtime_matches_selection(runtime, selector)
            )
        try:
            versions = Versions()
            current_version, _ = versions.version_check(
                process_name, instance_name, key
            )
            current_version = (current_version or "").strip()
        except Exception:
            current_version = ""

        commit_sha = str(config.get("commit_sha") or "").strip().lower()
        if commit_sha:
            return current_version != f"commit-{commit_sha[:12]}"

        if config.get("branch_enabled") and key in {
            "decypharr",
            "infinidysk",
            "profilarr",
        }:
            branch_name = (config.get("branch") or "main").strip() or "main"
            # Source builds persist as "<branch>-<short_sha>" in version.txt.
            if key in {"decypharr", "profilarr"}:
                head_sha, head_err = self._fetch_branch_head_sha(
                    config.get("repo_owner"), config.get("repo_name"), branch_name
                )
                if head_sha:
                    expected = f"{branch_name}-{head_sha[:8]}"
                    if current_version == expected:
                        return False
                    return True
                if head_err:
                    self.logger.debug(
                        "%s branch SHA lookup failed for preinstall check: %s",
                        process_name,
                        head_err,
                    )
                if current_version.startswith(f"{branch_name}-"):
                    return False
                return True
            # InfiniDysk branch installs persist as "<branch>-<short_sha>" (or fallback "branch-<name>").
            if key == "infinidysk":
                head_sha, head_err = self._fetch_branch_head_sha(
                    config.get("repo_owner"), config.get("repo_name"), branch_name
                )
                if head_sha:
                    expected = f"{branch_name}-{head_sha[:8]}"
                    if current_version == expected:
                        return False
                    return True
                if head_err:
                    self.logger.debug(
                        "InfiniDysk branch SHA lookup failed for preinstall check: %s",
                        head_err,
                    )
                if current_version.startswith(f"{branch_name}-"):
                    return False
                if current_version == f"branch-{branch_name}":
                    return False
                return True
            # For other branch-enabled services, prefer install phase so branch source is applied.
            return True

        if config.get("release_version_enabled"):
            requested_release = (config.get("release_version") or "").strip()
            requested_lower = requested_release.lower()
            if not requested_release:
                return True
            if (
                self._is_nzbdav_named_release_channel(key, config)
                and not config.get("auto_update")
                and current_version
            ):
                # Preinstall already validated and retained the installed runtime.
                # A moving named channel such as rc must advance only through an
                # enabled automatic update or an explicit manual update action.
                return False
            if key == "mediastorm":
                try:
                    selector = mediastorm_install_selector(config)
                except MediaStormInstallError:
                    return True
                runtime_dir = os.path.join(
                    config.get("config_dir", "/mediastorm"), "runtime"
                )
                return not mediastorm_runtime_matches_selection(runtime_dir, selector)
            if key == "aiostreams":
                try:
                    selector = aiostreams_install_selector(config)
                except AIOStreamsInstallError:
                    return True
                runtime_dir = os.path.join(
                    config.get("config_dir", "/aiostreams"), "runtime"
                )
                return not (
                    aiostreams_runtime_ready(runtime_dir)
                    and aiostreams_runtime_matches_selection(runtime_dir, selector)
                )
            if (
                requested_lower in {"latest", "prerelease"}
                or "nightly" in requested_lower
            ):
                return False
            if key == "infinidysk":
                expected, ref_error = self._resolve_nzbdav_release_marker(config)
                if expected:
                    return current_version != expected
                if ref_error:
                    self.logger.debug(
                        "InfiniDysk release tag SHA lookup failed for preinstall check: %s",
                        ref_error,
                    )
                return True
            return current_version != requested_release

        pinned_version = (config.get("pinned_version") or "").strip()
        if pinned_version:
            return current_version != pinned_version

        return False

    def _calculate_next_symlink_backup_at(self, process_name, config, now_ts=None):
        interval_hours = self.symlink_backup_interval(process_name, config)
        start_time = self.symlink_backup_start_time(process_name, config)
        return self._calculate_next_run_at(interval_hours, start_time, now_ts)

    def _run_scheduled_update_if_due(self, process_name, config, key, instance_name):
        latest_config = CONFIG_MANAGER.get_instance(instance_name, key)
        if not latest_config:
            self._cancel_auto_update_job(process_name)
            return self._finish_scheduled_work_status(
                "update",
                process_name,
                {
                    "status": "disabled",
                    "reason": "config_not_found",
                    "next_check_at": None,
                },
            )
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(latest_config):
            if infinidysk_v2_runtime.validate_active_v2_selection(latest_config)[0]:
                self._native_runtime_policy_blocker(allow_unlock=True)
            latest_config = CONFIG_MANAGER.get_instance(instance_name, key)
        block_reason = self._get_update_block_reason(latest_config, key)
        if block_reason:
            self._cancel_auto_update_job(process_name)
            target_label = self._configured_target_label(
                latest_config, block_reason, key
            )
            self._finish_scheduled_work_status(
                "update",
                process_name,
                {
                    "status": "blocked",
                    "reason": block_reason,
                    "message": (
                        f"{process_name} is pinned to {target_label}. "
                        "Automatic updates are disabled until the source selection is changed."
                    ),
                    "auto_update_enabled": False,
                    "next_check_at": None,
                },
            )
            return
        if not latest_config.get("auto_update"):
            self._cancel_auto_update_job(process_name)
            return self._finish_scheduled_work_status(
                "update",
                process_name,
                {
                    "status": "disabled",
                    "reason": "auto_update_disabled",
                    "next_check_at": None,
                },
            )

        now_ts = int(time.time())
        due_at = Update._next_check_at.get(process_name)
        if due_at is None:
            due_at = self._calculate_next_check_at(process_name, latest_config, now_ts)
            Update._next_check_at[process_name] = due_at
        if now_ts < due_at:
            return self._finish_scheduled_work_status(
                "update",
                process_name,
                {
                    "status": "scheduled",
                    "last_run_status": "rescheduled",
                    "message": "Scheduled work was rescheduled before execution.",
                    "next_check_at": due_at,
                },
            )

        next_due_at = self._calculate_next_check_at(
            process_name, latest_config, now_ts + 1
        )
        Update._next_check_at[process_name] = next_due_at
        try:
            update_status = self.scheduled_update_check(
                process_name, latest_config, key, instance_name
            )
        except Exception as error:
            # The install path already marked the operation failed and ran
            # rollback; an exception here must not end the scheduler loop.
            self.logger.warning(
                "Scheduled update failed for %s: %s", process_name, error
            )
            # The failure payload carries the install timing fields by now.
            payload = getattr(error, "payload", None) or {
                "status": "error",
                "message": str(error),
            }
            self._finish_scheduled_work_status(
                "update",
                process_name,
                {
                    **payload,
                    "auto_update_enabled": True,
                    "next_check_at": next_due_at,
                },
            )
            return
        if isinstance(update_status, dict) and update_status.get("status") in {
            "blocked",
            "error",
            "deferred",
        }:
            if update_status.get("status") == "deferred":
                next_due_at = now_ts + 60
                Update._next_check_at[process_name] = next_due_at
                update_status = {
                    **update_status,
                    "retry_after_seconds": 60,
                    "next_retry_at": next_due_at,
                }
            update_status = {
                **update_status,
                "auto_update_enabled": True,
                "next_check_at": next_due_at,
            }
            self._finish_scheduled_work_status("update", process_name, update_status)
            return
        schedule_status = {
            "status": "scheduled",
            "auto_update_enabled": True,
            "auto_update_mode": self.auto_update_mode(latest_config),
            "auto_update_interval": self.auto_update_interval(
                process_name, latest_config
            ),
            "auto_update_start_time": self.auto_update_start_time(
                process_name, latest_config
            ),
            "next_check_at": next_due_at,
        }
        if isinstance(update_status, dict):
            schedule_status["last_run_status"] = update_status.get("status")
        if isinstance(update_status, dict) and (
            self.auto_update_mode(latest_config) == "check_only"
            or update_status.get("major_update_available")
        ):
            schedule_status = {**update_status, **schedule_status}
            schedule_status["status"] = update_status.get("status", "scheduled")
        return self._finish_scheduled_work_status(
            "update", process_name, schedule_status
        )

    @staticmethod
    def _native_runtime_journal_root():
        return Path(CONFIG_MANAGER.file_path).parent / "updates" / "infinidysk-v2"

    @staticmethod
    def _native_runtime_managers():
        from utils.infinidysk_v2_migration import INFINIDYSK_V2_MIGRATION_MANAGER
        from utils.infinidysk_v2_postgres import INFINIDYSK_V2_POSTGRES_MANAGER

        return INFINIDYSK_V2_MIGRATION_MANAGER, INFINIDYSK_V2_POSTGRES_MANAGER

    def _native_runtime_policy_blocker(self, *, allow_unlock=False):
        try:
            major, postgres = self._native_runtime_managers()
            blocker = postgres.runtime_update_blocker()
            if blocker:
                return blocker
            if allow_unlock:
                # The coordinator independently refuses active/unsettled jobs,
                # and can finish its own pending selector intent after restart.
                major.unlock_runtime_updates()
            return major.runtime_update_blocker()
        except (OSError, ValueError, TypeError):
            return "Native migration and recovery state could not be verified; runtime updates are deferred."

    def release_completed_native_migration(self):
        """Release the migration-only selector after the controller becomes ready.

        This hook changes no runtime and performs no release discovery. Existing
        disabled/check-only update choices remain owned by the service config.
        """
        if getattr(self.process_handler, "startup_phase", None) != "ready":
            return False
        service = CONFIG_MANAGER.get_instance(None, "infinidysk") or {}
        if (
            not infinidysk_v2_runtime.is_v2(service)
            or not infinidysk_v2_runtime.validate_active_v2_selection(service)[0]
            or not infinidysk_v2_runtime.installed_active_v2_version(service)
        ):
            return False
        try:
            major, postgres = self._native_runtime_managers()
            if postgres.runtime_update_blocker():
                return False
            changed = major.unlock_runtime_updates()
            if changed:
                current = CONFIG_MANAGER.get_instance(None, "infinidysk") or {}
                self.reschedule_auto_update(current.get("process_name") or "InfiniDysk")
            return bool(changed)
        except (OSError, ValueError, TypeError):
            self.logger.warning(
                "Completed native migration still needs review before its release selector can be unlocked."
            )
            return False

    @staticmethod
    def _native_runtime_recovery_status(state=None, service=None):
        state = state or {}
        metadata = state.get("release_metadata") or {}
        release = state.get("release") or (
            metadata.get("release") if isinstance(metadata, dict) else None
        )
        retained = bool(
            service
            and release
            and infinidysk_v2_runtime.installed_active_v2_version(service) == release
        )
        retry = (
            retained
            and state.get("launched") is True
            and type(state.get("was_running")) is bool
        )
        return {
            "status": "error",
            "reason": "native_runtime_recovery",
            "can_retry_update": retry,
            "message": (
                "The runtime update needs recovery. Retry Update to start and verify the retained replacement. Keep both runtime directories and all database backups; the previous binary will not be restarted against potentially upgraded data."
                if retry
                else "The runtime update needs inspection. Its exact replacement is missing, changed, or not authorized for automatic retry. Review the retained update journal and restore only its recorded replacement; do not install an older binary against potentially upgraded data. Keep all database backups."
            ),
        }

    def _native_runtime_update_status(
        self,
        process_name,
        config,
        *,
        checked_at=None,
        interval_hours=None,
        start_time=None,
        next_check_at=None,
    ):
        from utils.infinidysk_v2_update import native_update_state

        block_reason = self._get_update_block_reason(config, "infinidysk")
        payload = {
            "checked_at": int(time.time()) if checked_at is None else checked_at,
            "auto_update_enabled": bool(config.get("auto_update")) and not block_reason,
            "auto_update_mode": self.auto_update_mode(config),
            "auto_update_interval": interval_hours
            or self.auto_update_interval(process_name, config),
            "auto_update_start_time": start_time
            or self.auto_update_start_time(process_name, config),
            "next_check_at": None if block_reason else next_check_at,
        }
        supported, error = infinidysk_v2_runtime.validate_active_v2_selection(config)
        if not supported:
            return {
                **payload,
                "status": "error",
                "reason": "unsupported_source",
                "message": error,
            }
        state = native_update_state(config, self._native_runtime_journal_root())
        if state and state.get("recovery_required"):
            return {**payload, **self._native_runtime_recovery_status(state, config)}
        blocker = self._native_runtime_policy_blocker()
        if blocker:
            return {
                **payload,
                "status": "blocked",
                "reason": "native_migration_pending",
                "message": blocker,
            }
        current = infinidysk_v2_runtime.installed_active_v2_version(config)
        if not current:
            return {
                **payload,
                "status": "error",
                "reason": "native_runtime_unverified",
                "message": "The installed native runtime could not be verified. Complete its setup before updating.",
            }
        try:
            plan = infinidysk_v2_runtime.resolve_v2_release(config)
            order = infinidysk_v2_runtime.compare_v2_releases(plan["release"], current)
        except (OSError, ValueError, TypeError) as error:
            return {
                **payload,
                "status": "error",
                "reason": "version_check_failed",
                "message": str(error),
            }
        payload.update(current_version=current, available_version=plan["release"])
        if order < 0:
            return {
                **payload,
                "status": "error",
                "reason": "native_downgrade_unsupported",
                "message": "The selected release is older than the installed runtime. Native database downgrades are not supported.",
            }
        if block_reason:
            payload.update(
                configured_target_kind="release",
                configured_target_value=selected_release(config),
                configured_target_installed=order == 0,
            )
        return {
            **payload,
            "status": (
                "no_update"
                if order == 0
                else ("blocked" if block_reason else "update_available")
            ),
            "reason": block_reason,
            "message": (
                "No updates available for native InfiniDysk."
                if order == 0
                else "A verified official InfiniDysk 2 release is available. Installing it retires the old migration and provider-conversion rollback actions; retained backups are kept."
            ),
        }

    def _update_native_runtime(
        self,
        process_name,
        config,
        key="infinidysk",
        instance_name=None,
        *,
        allow_override=False,
        target=None,
        manual=False,
    ):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_NATIVE_SETTINGS_LOCK,
        )

        if not INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(blocking=False):
            return {
                "status": "deferred",
                "reason": "update_in_progress",
                "message": "InfiniDysk settings synchronization or a native runtime update is already running. Retry after it finishes.",
            }
        try:
            return self._update_native_runtime_admitted(
                process_name,
                config,
                key,
                instance_name,
                allow_override=allow_override,
                target=target,
                manual=manual,
            )
        finally:
            INFINIDYSK_NATIVE_SETTINGS_LOCK.release()

    def _update_native_runtime_admitted(
        self,
        process_name,
        config,
        key="infinidysk",
        instance_name=None,
        *,
        allow_override=False,
        target=None,
        manual=False,
    ):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            reserve_infinidysk_external_mutation,
            release_infinidysk_external_mutation,
        )
        from utils.infinidysk_v2_update import (
            NativeUpdateError,
            NativeUpdatePreflightError,
            NativeUpdateRecoveryRequired,
            native_update_state,
            perform_native_update,
            resume_native_update,
            validate_native_update_launch,
        )

        token = None
        requested = str(target or "").strip().lower()
        if requested not in {"", "configured", "latest"}:
            return {
                "status": "error",
                "reason": "unsupported_source",
                "message": "Choose the configured official v2 release or latest.",
            }
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            config = CONFIG_MANAGER.get_instance(instance_name, key)
            if not config or not infinidysk_v2_runtime.is_v2(config):
                return {
                    "status": "error",
                    "reason": "config_changed",
                    "message": "Native configuration changed before the update.",
                }
            # Release checks and media protection can outlive a settings edit.
            # Honor the live policy before selector unlock or runtime mutation.
            if not manual:
                if not config.get("auto_update"):
                    return {
                        "status": "disabled",
                        "reason": "auto_update_disabled",
                        "message": "Automatic native runtime updates are disabled.",
                    }
                if self.auto_update_mode(config) == "check_only":
                    return {
                        "status": "no_update",
                        "reason": "check_only",
                        "message": "Native update checks are enabled without automatic installation.",
                    }
            valid, error = infinidysk_v2_runtime.validate_active_v2_selection(config)
            if not valid:
                return {
                    "status": "error",
                    "reason": "unsupported_source",
                    "message": error,
                }
            blocker = self._native_runtime_policy_blocker(allow_unlock=True)
            if blocker:
                return {
                    "status": "blocked",
                    "reason": "native_migration_pending",
                    "message": blocker,
                }
            config = CONFIG_MANAGER.get_instance(instance_name, key)
            original = copy.deepcopy(config)
            state = native_update_state(original, self._native_runtime_journal_root())
            recovering = bool(state and state.get("recovery_required"))
            if recovering and (
                not manual
                or not state.get("launched")
                or type(state.get("was_running")) is not bool
            ):
                return self._native_runtime_recovery_status(state, original)
            selected = copy.deepcopy(original)
            if recovering:
                set_release_selection(selected, state["target_selector"])
            elif allow_override and requested != "configured":
                set_release_selection(selected, "latest")
            block_reason = self._get_update_block_reason(original, key)
            if (
                not recovering
                and block_reason
                and not allow_override
                and requested != "configured"
            ):
                return {
                    "status": "blocked",
                    "reason": block_reason,
                    "message": "Use Install configured release or explicitly choose latest.",
                }
            valid, error = infinidysk_v2_runtime.validate_active_v2_selection(selected)
            if not valid:
                return {
                    "status": "error",
                    "reason": "unsupported_source",
                    "message": error,
                }
            blocker = self._infinidysk_migration_update_blocker(key)
            if blocker:
                return {
                    "status": "blocked",
                    "reason": "native_migration_pending",
                    "message": blocker,
                }
            token = reserve_infinidysk_external_mutation(
                f"native runtime update: {process_name}"
            )
        was_running = (
            state["was_running"]
            if recovering
            else process_name in self.process_handler.process_names
        )
        stopped = recovering
        stop_attempted = False

        def verify_admission():
            with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
                if CONFIG_MANAGER.get_instance(instance_name, key) != original:
                    raise ValueError(
                        "Native configuration changed during the update; retained files were not reused."
                    )
                blocker = (
                    self._native_runtime_policy_blocker()
                    or self._infinidysk_migration_update_blocker(key)
                )
                if blocker:
                    raise ValueError(blocker)
                if (
                    not stopped
                    and (process_name in self.process_handler.process_names)
                    != was_running
                ):
                    raise ValueError(
                        "The native running state changed during release preparation."
                    )

        def stop_current():
            nonlocal stopped, stop_attempted
            stop_attempted = True
            if process_name in self.process_handler.process_names:
                result = self.process_handler.stop_process(
                    process_name, disable_restart=True
                )
                if result is False or (isinstance(result, tuple) and not result[0]):
                    raise ValueError("The native service could not be stopped safely.")
            if process_name in self.process_handler.process_names:
                raise ValueError("The native service still has registered writers.")
            stopped = True
            if was_running:
                self._mark_update_downtime_started(process_name)

        def prepare_launch():
            success, error = infinidysk_v2_runtime.configure_v2_runtime(
                self.process_handler, process_name, copy.deepcopy(selected)
            )
            if not success:
                raise ValueError(error or "Native launch preparation failed.")

        def start_candidate():
            if was_running:
                result = self.process_handler.start_prepared_process(process_name)
                process = result[0] if isinstance(result, tuple) else result
                if not process:
                    raise ValueError("The selected native runtime did not start.")

        def wait_ready():
            if was_running:
                healthy, error = self._wait_for_update_health(process_name)
                if not healthy:
                    raise ValueError(error or "Native readiness checks failed.")

        def save_selection(metadata):
            if CONFIG_MANAGER.get_instance(instance_name, key) != original:
                raise ValueError(
                    "Native configuration changed before the release selection was saved."
                )
            live = CONFIG_MANAGER.get_instance(instance_name, key)
            set_release_selection(
                live,
                selected_release(selected),
                enabled=(
                    selected.get("release_version_enabled")
                    if "v2_release_version" not in selected
                    else None
                ),
            )
            CONFIG_MANAGER.save_config(process_name)

        def retire_rollback(receipt):
            for manager in self._native_runtime_managers():
                manager.retire_runtime_rollback(receipt)

        try:
            if recovering:
                resume_native_update(
                    original,
                    journal_root=self._native_runtime_journal_root(),
                    data_root=CONFIG_MANAGER.get("data_root") or "/data",
                    prepare_launch=prepare_launch,
                    start_candidate=start_candidate,
                    wait_ready=wait_ready,
                    save_selection=save_selection,
                    verify_admission=verify_admission,
                )
                return {
                    "status": "updated",
                    "message": "The retained native replacement was verified; runtime update recovery is complete.",
                }
            current = infinidysk_v2_runtime.installed_active_v2_version(original)
            if not current:
                return {
                    "status": "error",
                    "reason": "native_runtime_unverified",
                    "message": "The installed native runtime could not be verified.",
                }
            plan = infinidysk_v2_runtime.resolve_v2_release(selected)
            order = infinidysk_v2_runtime.compare_v2_releases(plan["release"], current)
            if order <= 0:
                return {
                    "status": "no_update" if order == 0 else "error",
                    "reason": None if order == 0 else "native_downgrade_unsupported",
                    "message": (
                        "No updates available for native InfiniDysk."
                        if order == 0
                        else "Native database downgrades are not supported; the installed runtime was preserved."
                    ),
                }
            uid = int(CONFIG_MANAGER.get("puid") or 1000)
            gid = int(CONFIG_MANAGER.get("pgid") or 1000)
            with infinidysk_v2_runtime.stage_v2_runtime_update(
                selected, plan, uid=uid, gid=gid
            ) as (candidate, metadata):
                perform_native_update(
                    original,
                    candidate,
                    metadata,
                    journal_root=self._native_runtime_journal_root(),
                    data_root=CONFIG_MANAGER.get("data_root") or "/data",
                    stop_current=stop_current,
                    prepare_launch=prepare_launch,
                    start_candidate=start_candidate,
                    wait_ready=wait_ready,
                    save_selection=save_selection,
                    verify_admission=verify_admission,
                    retire_rollback=retire_rollback,
                    was_running=was_running,
                    target_selector=selected_release(selected),
                )
            return {
                "status": "updated",
                "message": f"Updated native InfiniDysk to {plan['release']}.",
                "current_version": plan["release"],
            }
        except (NativeUpdatePreflightError, NativeUpdateRecoveryRequired) as error:
            if (
                isinstance(error, NativeUpdatePreflightError)
                and not recovering
                and not stop_attempted
                and not error.launched
                and not error.receipt
            ):
                # Only a refused journal admission can preserve the running
                # process. Re-read accepted state: an interrupted update or
                # changed artifact must still follow the recovery path below.
                try:
                    fresh = native_update_state(
                        original, self._native_runtime_journal_root()
                    )
                    terminal = fresh is None or (
                        fresh.get("state") in {"completed", "restored"}
                        and fresh.get("recovery_required") is False
                    )
                    if terminal and validate_native_update_launch(
                        original,
                        self._native_runtime_journal_root(),
                        data_root=CONFIG_MANAGER.get("data_root") or "/data",
                    ):
                        self.logger.warning(
                            "Native update preflight refused for %s: %s",
                            process_name,
                            error,
                        )
                        return {
                            "status": "error",
                            "reason": "native_update_preflight",
                            "message": (
                                f"{error} The installed runtime was preserved; "
                                "no replacement was launched."
                            ),
                        }
                except (OSError, ValueError, TypeError):
                    pass
            stop_error = None
            try:
                if process_name in self.process_handler.process_names:
                    stop_error = _process_stop_error(
                        self.process_handler.stop_process(
                            process_name, disable_restart=True
                        )
                    )
            except Exception as stop_exception:
                stop_error = "The native runtime shutdown failed; inspect backend logs."
                self.logger.error(
                    "Native replacement shutdown failed for %s: %s",
                    process_name,
                    stop_exception,
                )
            try:
                disable = getattr(self.process_handler, "_set_restart_disabled", None)
                if callable(disable):
                    disable(process_name, True)
            except Exception as disable_error:
                self.logger.error(
                    "Could not disable automatic restart for native service %s: %s",
                    process_name,
                    disable_error,
                )
            status = self._native_runtime_recovery_status(
                {
                    **(error.receipt or {}),
                    "launched": error.launched,
                    "was_running": was_running,
                },
                original,
            )
            if stop_error:
                status["stop_error"] = stop_error
                status["message"] = (
                    f"{status.get('message') or 'Native update recovery is required.'} "
                    f"The current runtime shutdown was not verified: {stop_error}"
                )
            return status
        except NativeUpdateError as error:
            if was_running and error.receipt.get("state") == "restored":
                try:
                    self.process_handler.start_prepared_process(process_name)
                except Exception:
                    self.logger.error(
                        "The previous native runtime was restored but needs a manual restart."
                    )
            return {
                "status": "error",
                "reason": "native_update_failed",
                "message": str(error),
            }
        except (OSError, ValueError, TypeError) as error:
            return {
                "status": "error",
                "reason": "native_update_failed",
                "message": str(error),
            }
        finally:
            release_infinidysk_external_mutation(token)

    def _native_provider_update_blocker(self, process_name, key, config):
        if key != "infinidysk" or not infinidysk_v2_runtime.is_v2(config):
            return None
        running = any(
            info.get("name") == process_name
            and info.get("process_obj") is not None
            and getattr(info["process_obj"], "returncode", 0) is None
            for info in self.process_handler.processes.values()
        )
        if not running:
            return None
        try:
            response = infinidysk_v2_runtime.native_api_request(
                config,
                "GET",
                "/api/v1/database",
                timeout=2,
                data_root=CONFIG_MANAGER.get("data_root") or "/data",
            )
            body = response.get("body") or {}
            if response.get("status") != 200 or not isinstance(body, dict):
                return "Native provider state cannot be verified; no runtime mutation was attempted"
            if body.get("migration"):
                # Refresh the manager's persisted external-operation observation
                # outside the global lifecycle lock before checking admission.
                from utils.infinidysk_v2_postgres import INFINIDYSK_V2_POSTGRES_MANAGER

                try:
                    INFINIDYSK_V2_POSTGRES_MANAGER.status()
                except (OSError, ValueError):
                    pass
                return "A native provider migration is active; runtime updates are deferred"
        except (OSError, ValueError):
            return "Native provider state cannot be verified; no runtime mutation was attempted"
        return None

    def auto_update(
        self, process_name, enable_update, force_update_check: bool = False
    ):
        """Admit every direct updater caller against service reset/removal."""
        try:
            with service_start_admission(
                getattr(self, "process_handler", None), process_name
            ):
                return self._auto_update_with_admission(
                    process_name, enable_update, force_update_check
                )
        except ServiceLifecycleBusy as error:
            return None, str(error)

    def _auto_update_with_admission(
        self, process_name, enable_update, force_update_check: bool = False
    ):
        """Run boot/update setup atomically with migration admission."""

        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            infinidysk_namespace_pre_mutation_interrupted,
            infinidysk_recovery_blocks_service,
            release_infinidysk_external_mutation,
            reserve_infinidysk_external_mutation,
        )

        native_key, native_instance = CONFIG_MANAGER.find_key_for_process(process_name)
        native_config = (
            CONFIG_MANAGER.get_instance(native_instance, native_key)
            if native_key
            else {}
        )
        native_blocker = self._native_provider_update_blocker(
            process_name, native_key, native_config
        )
        if native_blocker:
            return None, native_blocker
        if native_key == "infinidysk" and infinidysk_v2_runtime.is_v2(native_config):
            from utils.infinidysk_v2_update import native_update_state

            state = native_update_state(
                native_config, self._native_runtime_journal_root()
            )
            if state and state.get("recovery_required"):
                return (
                    None,
                    self._native_runtime_recovery_status(state, native_config)[
                        "message"
                    ],
                )
        mutation_token = None
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            blocker = infinidysk_recovery_blocks_service(key, process_name)
            if blocker:
                self.logger.warning(
                    "Startup/update blocked for %s while migration recovery is pending.",
                    process_name,
                )
                return None, blocker
            pre_mutation_recovery = infinidysk_namespace_pre_mutation_interrupted()
            active_blocker = self._infinidysk_migration_update_blocker(
                key,
                allow_pre_mutation_cold_boot=True,
            )
            if active_blocker:
                return None, active_blocker
            if pre_mutation_recovery:
                # Restore only the already-installed legacy topology. Moving source
                # checks/installs remain blocked until a fresh migration preflight
                # safely replaces the interrupted job.
                enable_update = False
                force_update_check = False
            else:
                # Register this long-running lifecycle operation while holding the
                # short admission lock, then release the lock before setup can wait
                # for another managed service. Namespace migration admission checks
                # this reservation without serializing parallel service startup.
                mutation_token = reserve_infinidysk_external_mutation(
                    f"service startup/update: {process_name}"
                )
        try:
            handler = getattr(self, "process_handler", None)
            attempt = getattr(type(handler), "admitted_startup_attempt", None)
            scope = (
                attempt(handler, process_name) if callable(attempt) else nullcontext()
            )
            with scope:
                return self._auto_update_admitted(
                    process_name, enable_update, force_update_check
                )
        finally:
            release_infinidysk_external_mutation(mutation_token)

    def _auto_update_admitted(
        self, process_name, enable_update, force_update_check: bool = False
    ):
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key)
        if not config:
            return None, f"Configuration for {process_name} not found."
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
            if infinidysk_v2_runtime.validate_active_v2_selection(config)[0]:
                self._native_runtime_policy_blocker(allow_unlock=True)
            config = CONFIG_MANAGER.get_instance(instance_name, key)
            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return None, error
            process, error = self.start_process(
                process_name, config, key, instance_name
            )
            if process and enable_update:
                self.reschedule_auto_update(process_name)
            return process, error
        try:
            self.reschedule_symlink_backup(process_name)
        except Exception as e:
            self.logger.warning(
                "Failed to reschedule symlink backup for %s: %s", process_name, e
            )

        commit_sha = str(config.get("commit_sha") or "").strip().lower()
        if commit_sha:
            enable_update = False
            self._cancel_auto_update_job(process_name)
            self.logger.info(
                "Automatic updates disabled for %s because it is pinned to commit %s.",
                process_name,
                commit_sha[:12],
            )
        elif (
            config.get("pinned_version")
            or (
                config.get("release_version_enabled")
                and str(config.get("release_version") or "").strip().lower() != "latest"
            )
            or config.get("branch_enabled")
        ):
            if not self._release_is_nightly_or_prerelease(
                config
            ) and not self._is_nzbdav_named_release_channel(key, config):
                enable_update = False
                self.logger.info(
                    "Automatic updates disabled for %s due to pinned, release, or branch configuration.",
                    process_name,
                )

        if enable_update:
            self.logger.info(
                f"Automatic updates set to {format_time(self.auto_update_interval(process_name, config))} for {process_name}"
            )
            self.schedule_thread = threading.Thread(
                target=self.update_schedule,
                args=(process_name, config, key, instance_name),
            )
            self.schedule_thread.start()

            if (
                not force_update_check
                and self.process_handler.preinstall_complete
                and process_name in self.process_handler.preinstalled_processes
            ):
                self.logger.info(
                    "Skipping initial update check for preinstalled %s.",
                    process_name,
                )
                if self.process_handler.preinstall_complete:
                    run_install_phase = self._should_run_install_phase_for_preinstalled(
                        process_name, key, instance_name, config
                    )
                    if run_install_phase:
                        self.logger.info(
                            "Preinstalled %s requires install phase to apply branch/release/pinned source settings.",
                            process_name,
                        )
                        success, setup_error = setup_project(
                            self.process_handler, process_name
                        )
                    else:
                        success, setup_error = configure_project(
                            self.process_handler, process_name
                        )
                    if not success:
                        self.logger.warning(
                            "Configure-only setup failed for %s (%s). Falling back to full setup.",
                            process_name,
                            setup_error,
                        )
                        success, setup_error = setup_project(
                            self.process_handler, process_name
                        )
                else:
                    success, setup_error = setup_project(
                        self.process_handler, process_name
                    )
                if not success:
                    return None, setup_error

                return self.start_process(process_name, config, key, instance_name)

            success, error = self.initial_update_check(
                process_name, config, key, instance_name
            )
            if success:
                return success, error
            self.logger.warning(
                "Initial update check failed for %s: %s. Continuing startup without update.",
                process_name,
                error,
            )
            if self.process_handler.preinstall_complete:
                success, setup_error = configure_project(
                    self.process_handler, process_name
                )
                if not success:
                    self.logger.warning(
                        "Configure-only setup failed for %s (%s). Falling back to full setup.",
                        process_name,
                        setup_error,
                    )
                    success, setup_error = setup_project(
                        self.process_handler, process_name
                    )
            else:
                success, setup_error = setup_project(self.process_handler, process_name)
            if not success:
                return None, setup_error

            return self.start_process(process_name, config, key, instance_name)
        else:
            self.logger.info(f"Automatic update disabled for {process_name}")
            if (
                self.process_handler.preinstall_complete
                and process_name in self.process_handler.preinstalled_processes
            ):
                run_install_phase = self._should_run_install_phase_for_preinstalled(
                    process_name, key, instance_name, config
                )
                if run_install_phase:
                    self.logger.info(
                        "Preinstalled %s requires install phase to apply branch/release/pinned source settings.",
                        process_name,
                    )
                    success, setup_error = setup_project(
                        self.process_handler, process_name
                    )
                else:
                    success, setup_error = configure_project(
                        self.process_handler, process_name
                    )
                if not success:
                    self.logger.warning(
                        "Configure-only setup failed for %s (%s). Falling back to full setup.",
                        process_name,
                        setup_error,
                    )
                    success, setup_error = setup_project(
                        self.process_handler, process_name
                    )
            else:
                success, setup_error = setup_project(self.process_handler, process_name)
            if not success:
                return None, setup_error

            return self.start_process(process_name, config, key, instance_name)

    def _release_is_nightly_or_prerelease(self, config):
        if not config.get("release_version_enabled"):
            return False
        release_value = (config.get("release_version") or "").lower()
        return "nightly" in release_value or "prerelease" in release_value

    def initial_update_check(self, process_name, config, key, instance_name):
        with self.updating:
            self.logger.info(f"Performing initial update check for {process_name}")
            if self.auto_update_mode(config) == "check_only":
                update_status = self._manual_update_check_internal(
                    process_name, config, key, instance_name
                )
                self._safe_record_update_status(process_name, update_status)
                if update_status.get("status") == "error":
                    return None, update_status.get("message") or (
                        f"Update check failed for {process_name}."
                    )

                success, error = configure_project(self.process_handler, process_name)
                if not success:
                    return None, f"Failed to configure {process_name}: {error}"
                return self.start_process(process_name, config, key, instance_name)

            try:
                with major_update_scope(process_name=process_name):
                    success, error = self.update_check(
                        process_name, config, key, instance_name
                    )
            except MajorUpdateRequired as review:
                self._safe_record_update_status(process_name, review.available_status())
                success, error = configure_project(self.process_handler, process_name)
                if not success:
                    return None, f"Failed to configure {process_name}: {error}"
                return self.start_process(process_name, config, key, instance_name)
            if not success:
                if "No updates available" in error:
                    self.logger.info(error)
                    success, error = setup_project(self.process_handler, process_name)
                    if not success:
                        return None, f"Failed to set up {process_name}: {error}"

                    return self.start_process(process_name, config, key, instance_name)
                else:
                    return None, error

            return True, error

    @staticmethod
    def _infinidysk_migration_update_blocker(
        key, *, allow_pre_mutation_cold_boot: bool = False
    ):
        from utils.installation_backup import installation_backup_blocker

        installation = installation_backup_blocker()
        if installation:
            return installation
        """Return a safe reason while the shared admission lock is held."""

        from utils.infinidysk_migration_admission import (
            ACTIVE_NAMESPACE_MIGRATION_BLOCKER,
            ACTIVE_POSTGRES_MIGRATION_BLOCKER,
            infinidysk_namespace_migration_active,
            infinidysk_namespace_pre_mutation_interrupted,
            infinidysk_namespace_recovery_pending,
            infinidysk_postgres_migration_active,
            infinidysk_v2_jobs_active,
            infinidysk_v2_recovery_pending,
        )

        if infinidysk_v2_jobs_active() or infinidysk_v2_recovery_pending():
            return "An InfiniDysk native migration owns the service lifecycle"
        if infinidysk_namespace_migration_active():
            if (
                allow_pre_mutation_cold_boot
                and infinidysk_namespace_pre_mutation_interrupted()
            ):
                # Cold boot may restore the unchanged legacy topology so the
                # operator can run a fresh live preflight. Config/manual
                # lifecycle and new migration admission remain blocked.
                return None
            if key in {"dumb", "dumb_frontend", "traefik"} and (
                infinidysk_namespace_recovery_pending()
            ):
                return None
            return ACTIVE_NAMESPACE_MIGRATION_BLOCKER
        if key in {"infinidysk", "postgres"} and infinidysk_postgres_migration_active():
            return ACTIVE_POSTGRES_MIGRATION_BLOCKER
        return None

    def scheduled_update_check(self, process_name, config, key, instance_name):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
        )

        if not INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(blocking=False):
            return {
                "status": "deferred",
                "reason": "update_admission_busy",
                "message": "Scheduled update deferred while lifecycle admission is busy.",
            }
        try:
            blocker = self._infinidysk_migration_update_blocker(key)
            if blocker:
                payload = {
                    "status": "blocked",
                    "reason": "infinidysk_migration_active",
                    "message": blocker,
                }
                self._safe_record_update_status(process_name, payload)
                return payload
            if not (key == "infinidysk" and infinidysk_v2_runtime.is_v2(config)):
                return self._scheduled_update_check_admitted(
                    process_name, config, key, instance_name
                )
        finally:
            INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()
        return self._scheduled_update_check_admitted(
            process_name, config, key, instance_name
        )

    def _scheduled_update_check_admitted(
        self, process_name, config, key, instance_name
    ):
        try:
            update_status = self._manual_update_check_internal(
                process_name, config, key, instance_name
            )
            self._safe_record_update_status(process_name, update_status)
            if (
                update_status.get("status") != "update_available"
                or self.auto_update_mode(config) == "check_only"
                or major_update_held(update_status)
            ):
                return update_status
        except Exception as error:
            self.logger.warning(
                "Scheduled update preflight failed for %s: %s", process_name, error
            )
            return {
                "status": "error",
                "message": f"Scheduled update check failed for {process_name}.",
            }
        # Avoid starting planned maintenance when a manual/boot update already
        # owns this updater. The install path rechecks atomically before creating
        # any install operation, covering a contender arriving after this probe.
        if not self.updating.acquire(blocking=False):
            return {
                "status": "deferred",
                "reason": "update_in_progress",
                "message": "Scheduled update deferred while another update is running.",
            }
        self.updating.release()
        manager = getattr(self, "media_protection_manager", None)
        protection = None
        if manager is not None:
            protection = manager.begin_planned(process_name, "scheduled_update", "safe")
            if protection["status"] == "deferred":
                payload = {
                    "status": "deferred",
                    "reason": "media_protection",
                    "message": "Scheduled update deferred by media library protection.",
                    "media_protection": protection["preflight"],
                }
                self._safe_record_update_status(process_name, payload)
                return payload
        success = False
        try:
            install_status = self._scheduled_update_check_unprotected(
                process_name, config, key, instance_name
            )
            success = isinstance(install_status, dict) and install_status.get(
                "status"
            ) in {
                "updated",
                "no_update",
            }
        finally:
            if manager is not None and protection is not None:
                manager.complete_planned(protection.get("token"), success=success)
        return install_status or update_status

    def _scheduled_update_check_unprotected(
        self, process_name, config, key, instance_name
    ):
        if not self.updating.acquire(blocking=False):
            return {
                "status": "deferred",
                "reason": "update_in_progress",
                "message": "Scheduled update deferred while another update is running.",
            }
        try:
            operation_id = INSTALL_CACHE.begin_operation(process_name)
            self._active_install_operation = operation_id
            success = False
            payload = None
            timing_started = self._begin_update_timing(process_name)
            try:
                self.logger.info(
                    f"Performing scheduled update check for {process_name}"
                )
                INSTALL_CACHE.update_operation(operation_id, stage="checking")
                if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
                    payload = self._update_native_runtime(
                        process_name, config, key, instance_name
                    )
                    success = payload.get("status") in {"updated", "no_update"}
                    INSTALL_CACHE.update_operation(
                        operation_id,
                        stage="complete" if success else "failed",
                        status="completed" if success else "failed",
                        message=str(payload.get("message") or "")[:1000],
                    )
                    self._safe_record_update_status(process_name, payload)
                    return payload
                try:
                    with major_update_scope(process_name=process_name):
                        success, error = self.update_check(
                            process_name, config, key, instance_name
                        )
                except MajorUpdateRequired as review:
                    payload = review.available_status()
                    INSTALL_CACHE.update_operation(
                        operation_id,
                        stage="complete",
                        status="completed",
                        message=str(review),
                    )
                    self._safe_record_update_status(process_name, payload)
                    return payload
                if not success:
                    if "No updates available" in error:
                        self.logger.info(error)
                        payload = {"status": "no_update", "message": error}
                        INSTALL_CACHE.update_operation(
                            operation_id,
                            stage="complete",
                            status="completed",
                            message=error,
                        )
                    else:
                        payload = {"status": "error", "message": str(error)}
                        INSTALL_CACHE.update_operation(
                            operation_id,
                            stage="failed",
                            status="failed",
                            message=str(error)[:1000],
                        )
                        raise ScheduledUpdateFailed(payload)
                else:
                    payload = {"status": "updated", "message": str(error)}
                    INSTALL_CACHE.update_operation(
                        operation_id,
                        stage="complete",
                        status="completed",
                        message=str(error)[:1000],
                    )
                self._safe_record_update_status(process_name, payload)
                return payload
            finally:
                try:
                    if not success and not (
                        key == "infinidysk" and infinidysk_v2_runtime.is_v2(config)
                    ):
                        try:
                            self._recover_pending_snapshot(process_name)
                        except Exception as recovery_error:
                            self.logger.error(
                                "Rollback failed for %s: %s",
                                process_name,
                                recovery_error,
                                exc_info=True,
                            )
                finally:
                    try:
                        if timing_started:
                            self._finish_update_timing(process_name, payload)
                    finally:
                        self._active_install_operation = None
        finally:
            self.updating.release()

    def update_check(self, process_name, config, key, instance_name):
        if key in {"dumb_frontend", "cli_debrid", "zilean"}:
            result = self._update_image_runtime_override(
                process_name, config, key, instance_name
            )
            if result is not None:
                return result
        if key == "bazarr":
            return self._update_bazarr(process_name, config, key, instance_name)
        if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
            payload = self._update_native_runtime(
                process_name, config, key, instance_name
            )
            self._safe_record_update_status(process_name, payload)
            return (
                payload.get("status") == "updated",
                payload.get("message") or "Native runtime update failed.",
            )
        if key == "silo":
            return self._update_silo(process_name, config, key, instance_name)
        if key == "sabnzbd":
            return self._update_sabnzbd(process_name, config, key, instance_name)
        if key == "audiobookshelf":
            return self._update_audiobookshelf(process_name, config, key, instance_name)
        if key == "chaptarr":
            return self._update_chaptarr(process_name, config, key, instance_name)
        if key == "cleanuparr":
            return self._update_cleanuparr(process_name, config, key, instance_name)
        if key in {"whisparr", "whisparr-v3"}:
            return self._update_whisparr(process_name, config, key, instance_name)
        commit_sha = str(config.get("commit_sha") or "").strip().lower()
        if commit_sha:
            return (
                False,
                f"No updates available for {process_name}: pinned to commit {commit_sha[:12]}.",
            )
        if key == "infinidysk":
            supported, error = validate_infinidysk_source(config, self.downloader)
            if not supported:
                return False, error

        if key == "audiobookshelf":
            return self._update_audiobookshelf(process_name, config, key, instance_name)
        if key == "navidrome":
            return self._update_navidrome(process_name, config, key, instance_name)
        if key == "kavita":
            return self._update_kavita(process_name, config, key, instance_name)

        if key == "plex":
            return self.update_check_plex(process_name, config, key, instance_name)
        if key == "jellyfin":
            pinned_version = config.get("pinned_version")
            if pinned_version:
                return self.update_check_pinned_version(
                    process_name,
                    config,
                    key,
                    instance_name,
                    pinned_version,
                )
            return self.update_check_jellyfin_latest(
                process_name, config, key, instance_name
            )
        if key == "emby":
            target_release = None
            if config.get("release_version_enabled"):
                target_release = config.get("release_version")
            if target_release:
                return self.update_check_pinned_version(
                    process_name, config, key, instance_name, target_release
                )
            return self.update_check_emby_latest(
                process_name, config, key, instance_name
            )
        if key == "mediastorm":
            return self.update_check_mediastorm(
                process_name, config, key, instance_name
            )
        if key == "aiostreams":
            return self.update_check_aiostreams(
                process_name, config, key, instance_name
            )
        if key in {"sonarr", "radarr", "lidarr", "sportarr", "prowlarr", "readarr"}:
            return self.update_check_arr_latest(
                process_name, config, key, instance_name
            )
        if key in [
            "sonarr",
            "radarr",
            "sportarr",
            "lidarr",
            "prowlarr",
            "readarr",
            "whisparr",
            "whisparr-v3",
        ]:
            release_enabled = config.get("release_version_enabled")
            branch_enabled = config.get("branch_enabled")
            repo_owner = config.get("repo_owner")
            repo_name = config.get("repo_name")
            has_repo = repo_owner and repo_name

            if branch_enabled:
                self.logger.warning(
                    "%s has 'branch_enabled' set, but branch builds are disabled for arr services. "
                    "Set 'release_version_enabled' instead.",
                    process_name,
                )
                branch_enabled = False

            # Check for conflicting flags - release_version_enabled takes priority
            if release_enabled and branch_enabled:
                self.logger.warning(
                    "%s has both 'release_version_enabled' and 'branch_enabled' set. "
                    "Using 'release_version_enabled'.",
                    process_name,
                )
                branch_enabled = False

            # Use GitHub for release_version_enabled OR branch_enabled (both need GitHub)
            use_github = has_repo and (release_enabled or branch_enabled)
            if use_github:
                # Fall through to the generic repo-based update flow below
                pass
            else:
                pinned_version = config.get("pinned_version")
                if pinned_version:
                    return self.update_check_pinned_version(
                        process_name,
                        config,
                        key,
                        instance_name,
                        pinned_version,
                    )
                return self.update_check_arr_latest(
                    process_name, config, key, instance_name
                )

        if config.get("branch_enabled"):
            repo_owner = config.get("repo_owner")
            repo_name = config.get("repo_name")
            if not repo_owner or not repo_name:
                return False, f"{process_name} missing repo configuration."

            branch_name = (config.get("branch") or "main").strip() or "main"
            head_sha, head_error = self._fetch_branch_head_sha(
                repo_owner, repo_name, branch_name
            )
            if not head_sha:
                return False, head_error or "Failed to resolve branch head SHA."

            versions = Versions()
            current_version, version_error = versions.version_check(
                process_name, instance_name, key
            )
            if not current_version:
                return False, version_error or "Failed to read current version."

            target_version = f"{branch_name}-{head_sha[:8]}"
            if current_version == target_version:
                return False, f"No updates available for {process_name}."

            self.logger.info(
                "Updating %s branch %s from %s to %s.",
                process_name,
                branch_name,
                current_version,
                target_version,
            )
            if key in {"dumb_frontend", "traefik_proxy_admin"}:
                if key == "dumb_frontend":
                    return self._transactional_frontend_update(
                        process_name,
                        config,
                        key,
                        instance_name,
                        target_version,
                        lambda: setup_branch_version(
                            self.process_handler, config, process_name, key
                        ),
                    )
                return self._transactional_tpa_update(
                    process_name,
                    config,
                    key,
                    instance_name,
                    target_version,
                    lambda: setup_project(self.process_handler, process_name),
                )
            stop_error = self._stop_service_for_update(process_name)
            if stop_error:
                return False, stop_error
            with self.process_handler.setup_tracker_lock:
                if process_name in self.process_handler.setup_tracker:
                    self.process_handler.setup_tracker.remove(process_name)

            if key != "profilarr":
                success, error = setup_branch_version(
                    self.process_handler, config, process_name, key
                )
                if not success:
                    return (
                        False,
                        f"Failed to update {process_name} to {target_version}: {error}",
                    )
            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return (
                    False,
                    f"Failed to complete setup for {process_name}: {error}",
                )
            return self.start_process(process_name, config, key, instance_name)

        release_value = (config.get("release_version") or "").lower()
        if config.get("release_version_enabled"):
            if "nightly" in release_value:
                nightly = True
                prerelease = False
                self.logger.info(f"Checking for nightly updates for {process_name}.")
            elif "prerelease" in release_value:
                nightly = False
                prerelease = True
                self.logger.info(f"Checking for prerelease updates for {process_name}.")
            else:
                nightly = False
                prerelease = False
                self.logger.info(f"Checking for stable updates for {process_name}.")
        else:
            nightly = False
            prerelease = False
            self.logger.info(f"Checking for stable updates for {process_name}.")

        if (
            key == "infinidysk"
            and config.get("release_version_enabled")
            and not nightly
            and not prerelease
            and release_value != "latest"
        ):
            target_version, ref_error = self._resolve_nzbdav_release_marker(config)
            if not target_version:
                return False, ref_error
            versions = Versions()
            current_version, version_error = versions.version_check(
                process_name, instance_name, key
            )
            if not current_version:
                return False, version_error or "Failed to read current version."
            if current_version == target_version:
                return False, f"No updates available for {process_name}."

            self.logger.info(
                "Updating %s release tag %s from %s to %s.",
                process_name,
                config.get("release_version"),
                current_version,
                target_version,
            )
            stop_error = self._stop_service_for_update(process_name)
            if stop_error:
                return False, stop_error
            with self.process_handler.setup_tracker_lock:
                if process_name in self.process_handler.setup_tracker:
                    self.process_handler.setup_tracker.remove(process_name)
            success, error = setup_release_version(
                self.process_handler, config, process_name, key
            )
            if not success:
                return (
                    False,
                    f"Failed to update {process_name} to {target_version}: {error}",
                )
            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return (
                    False,
                    f"Failed to complete setup for {process_name}: {error}",
                )
            process, error = self.start_process(
                process_name, config, key, instance_name
            )
            if not process:
                return False, f"Failed to start {process_name}: {error}"
            return True, f"Updated {process_name} to {target_version}."

        versions = Versions()
        try:
            repo_owner = config["repo_owner"]
            repo_name = config["repo_name"]
            update_needed, update_info = versions.compare_versions(
                process_name,
                repo_owner,
                repo_name,
                instance_name,
                key,
                nightly=nightly,
                prerelease=prerelease,
            )

            if not isinstance(update_info, dict):
                return (
                    False,
                    f"Failed to check updates for {process_name}: "
                    f"{update_info or 'unknown version comparison error'}",
                )
            check_major_update(
                update_info.get("current_version"), update_info.get("latest_version")
            )
            if not update_needed:
                return False, f"{update_info.get('message')} for {process_name}."

            self.logger.info(
                f"Updating {process_name} from {update_info.get('current_version')} to {update_info.get('latest_version')}."
            )
            release_version = f"{update_info.get('latest_version')}"

            # Bind the reviewed release without converting a saved moving
            # channel into a pin. Frontend staging changes config_dir before
            # invoking this callback, so copy the selection at invocation time.
            def install_release():
                if key in {
                    "phalanx_db",
                    "riven_frontend",
                    "riven_backend",
                } and reviewed_release(process_name):
                    # Node binds the reviewed tag itself and must observe any
                    # concurrent changes to the real source or storage paths.
                    selected = config
                else:
                    selected = {**config, "release_version": release_version}
                return setup_release_version(
                    self.process_handler, selected, process_name, key
                )

            if key in {"dumb_frontend", "traefik_proxy_admin"}:
                if key == "dumb_frontend":
                    return self._transactional_frontend_update(
                        process_name,
                        config,
                        key,
                        instance_name,
                        release_version,
                        install_release,
                    )
                return self._transactional_tpa_update(
                    process_name,
                    config,
                    key,
                    instance_name,
                    release_version,
                    lambda: setup_project(self.process_handler, process_name),
                )
            stop_error = self._stop_service_for_update(process_name)
            if stop_error:
                return False, stop_error
            with self.process_handler.setup_tracker_lock:
                if process_name in self.process_handler.setup_tracker:
                    self.process_handler.setup_tracker.remove(process_name)
            if key != "profilarr":
                success, error = install_release()
                if not success:
                    return (
                        False,
                        f"Failed to update {process_name} to {release_version}: {error}",
                    )
            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return (
                    False,
                    f"Failed to update {process_name} to {release_version}: {error}",
                )
            process, start_error = self.start_process(
                process_name, config, key, instance_name
            )
            if not process:
                return False, f"Failed to start {process_name}: {start_error}"
            return True, f"Updated {process_name} to {release_version}."

        except MajorUpdateRequired:
            raise
        except Exception as e:
            return False, f"Update check failed for {process_name}: {e}"

    def update_check_mediastorm(self, process_name, config, key, instance_name):
        try:
            target = mediastorm_target_status(config)
        except MediaStormInstallError as error:
            return False, f"Failed to check mediastorm OCI updates: {error}"

        selector = target["selector"]
        if selector != MEDIASTORM_OCI_REFERENCE:
            return False, (
                f"No updates available for {process_name}: configured OCI target "
                f"{selector} does not move automatically."
            )
        if target["installed"]:
            return False, f"No updates available for {process_name}."

        current_version = target["current_version"] or "unknown"
        digest_label = target["available_digest"].removeprefix("sha256:")[:12]
        self.logger.info(
            "Updating %s from %s to OCI latest digest %s.",
            process_name,
            current_version,
            digest_label,
        )
        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            self.process_handler.setup_tracker.discard(process_name)

        success, error = setup_release_version(
            self.process_handler, config, process_name, key
        )
        if not success:
            return (
                False,
                f"Failed to update {process_name} from OCI latest: {error}",
            )
        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to complete setup for {process_name}: {error}"

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        installed_version, _ = Versions().version_check(
            process_name, instance_name, key
        )
        installed_label = installed_version or f"OCI latest digest {digest_label}"
        return True, f"Updated {process_name} to {installed_label}."

    def update_check_aiostreams(self, process_name, config, key, instance_name):
        try:
            target = aiostreams_target_status(config)
        except AIOStreamsInstallError as error:
            return False, f"Failed to check AIOStreams OCI updates: {error}"

        selector = target["selector"]
        if selector != AIOSTREAMS_OCI_REFERENCE:
            return False, (
                f"No updates available for {process_name}: configured OCI target "
                f"{selector} does not move automatically."
            )
        if target["installed"]:
            return False, f"No updates available for {process_name}."

        current_version = target["current_version"] or "unknown"
        digest_label = target["available_digest"].removeprefix("sha256:")[:12]
        self.logger.info(
            "Updating %s from %s to OCI latest digest %s.",
            process_name,
            current_version,
            digest_label,
        )
        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            self.process_handler.setup_tracker.discard(process_name)

        success, error = setup_release_version(
            self.process_handler, config, process_name, key
        )
        if not success:
            return False, f"Failed to update {process_name} from OCI latest: {error}"
        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to complete setup for {process_name}: {error}"

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        installed_version, _ = Versions().version_check(
            process_name, instance_name, key
        )
        installed_label = installed_version or f"OCI latest digest {digest_label}"
        return True, f"Updated {process_name} to {installed_label}."

    def update_check_pinned_version(
        self, process_name, config, key, instance_name, target_version
    ):
        if not target_version:
            return False, f"No updates available for {process_name}."
        if key in {"whisparr", "whisparr-v3"}:
            selected = {
                **config,
                "pinned_version": target_version,
                "release_version_enabled": False,
            }
            return self._update_whisparr(
                process_name, config, key, instance_name, target_config=selected
            )

        versions = Versions()
        install_dir = config.get("install_dir")
        if install_dir and key in (
            "sonarr",
            "radarr",
            "sportarr",
            "lidarr",
            "prowlarr",
            "readarr",
            "whisparr",
            "whisparr-v3",
        ):
            current_version, error = versions.read_arr_version_from_dir(
                key, install_dir
            )
        else:
            current_version, error = versions.version_check(
                process_name, instance_name, key
            )
        self.logger.info(
            f"{process_name} pinned version: {target_version} (current: {current_version or 'unknown'})."
        )
        check_major_update(current_version, target_version)
        if current_version == target_version:
            return False, f"No updates available for {process_name}."
        if not current_version:
            self.logger.warning(
                f"Failed to read current version for {process_name}: {error}"
            )

        self.logger.info(
            f"Updating {process_name} from {current_version or 'unknown'} to {target_version}."
        )
        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            if process_name in self.process_handler.setup_tracker:
                self.process_handler.setup_tracker.remove(process_name)

        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return (
                False,
                f"Failed to update {process_name} to {target_version}: {error}",
            )

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        return True, f"Updated {process_name} to {target_version}."

    def update_check_jellyfin_latest(self, process_name, config, key, instance_name):
        installer = JellyfinInstaller()
        current_version = installer.installed_version()
        if not current_version:
            if process_name in self.process_handler.process_names:
                return (
                    False,
                    "The running Jellyfin packages could not be verified; review them before replacement.",
                )
            success, error = installer.ensure_installed()
            if not success:
                return False, f"Failed to restore {process_name}: {error}"
            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return False, f"Failed to configure {process_name}: {error}"
            process, error = self.start_process(
                process_name, config, key, instance_name
            )
            return (
                (True, f"Restored {process_name} from its accepted/configured target.")
                if process
                else (False, f"Failed to start {process_name}: {error}")
            )
        if config.get("pinned_version"):
            latest_version, latest_error = config["pinned_version"], None
        else:
            latest_version, latest_error = self.get_jellyfin_latest_version()
        if not latest_version:
            return False, f"Failed to get latest Jellyfin version: {latest_error}"
        self.logger.info(
            f"Jellyfin latest version: {latest_version} (current: {current_version or 'unknown'})."
        )
        check_major_update(current_version, latest_version)
        if current_version == latest_version:
            return False, f"No updates available for {process_name}."

        self.logger.info(
            f"Updating {process_name} from {current_version or 'unknown'} to {latest_version}."
        )
        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            if process_name in self.process_handler.setup_tracker:
                self.process_handler.setup_tracker.remove(process_name)

        success, error = installer.install_jellyfin_server(version=latest_version)
        if not success:
            return (
                False,
                f"Failed to update {process_name} to {latest_version}: {error}",
            )

        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return (
                False,
                f"Failed to update {process_name} to {latest_version}: {error}",
            )

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        return True, f"Updated {process_name} to {latest_version}."

    def update_check_emby_latest(self, process_name, config, key, instance_name):
        from utils.emby import EmbyInstaller

        installer = EmbyInstaller()
        current_version = installer.installed_version()
        if not current_version:
            if process_name in self.process_handler.process_names:
                return (
                    False,
                    "The running Emby program could not be verified; review it before replacement.",
                )
            success, error = installer.ensure_installed()
            if not success:
                return False, f"Failed to restore {process_name}: {error}"
            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return False, f"Failed to configure {process_name}: {error}"
            process, error = self.start_process(
                process_name, config, key, instance_name
            )
            return (
                (True, f"Restored {process_name} from its accepted/configured target.")
                if process
                else (False, f"Failed to start {process_name}: {error}")
            )
        if config.get("release_version_enabled"):
            latest_version, latest_error = config.get("release_version"), None
        else:
            latest_version, latest_error = self.get_emby_latest_version(config)
        if not latest_version:
            return False, f"Failed to get latest Emby version: {latest_error}"
        self.logger.info(
            f"Emby latest version: {latest_version} (current: {current_version or 'unknown'})."
        )
        check_major_update(current_version, latest_version)
        if current_version == latest_version:
            return False, f"No updates available for {process_name}."

        self.logger.info(
            f"Updating {process_name} from {current_version or 'unknown'} to {latest_version}."
        )
        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            if process_name in self.process_handler.setup_tracker:
                self.process_handler.setup_tracker.remove(process_name)

        # Keep the real configured selector. A temporary config pin would bind
        # the accepted receipt to a selector that disappears after the update.
        success, error = installer.install_emby_server(version=latest_version)
        if not success:
            return False, f"Failed to update {process_name}: {error}"
        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure {process_name}: {error}"

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        return True, f"Updated {process_name} to {latest_version}."

    def _update_image_runtime_override(
        self, process_name, config, key, instance_name, *, force=False
    ):
        from utils.image_runtime_overrides import (
            ImageRuntimeOverrideError,
            ensure_image_runtime_override,
            image_runtime_override_target_status,
        )

        stopped = []

        def before_activate():
            names = [process_name]
            if key == "cli_debrid":
                battery = CONFIG_MANAGER.get("cli_battery") or {}
                names.append(battery.get("process_name") or "CLI Battery")
            for name in names:
                if name in self.process_handler.process_names:
                    if self.stop_process(name) is False:
                        raise ImageRuntimeOverrideError(
                            "The shared runtime could not be stopped; activation was refused."
                        )
                    stopped.append(name)
            with self.process_handler.setup_tracker_lock:
                for name in names:
                    self.process_handler.setup_tracker.discard(name)

        try:
            result = None
            if not force:
                with _get_install_lock(key):
                    prepared = ensure_image_runtime_override(
                        key, config, before_activate=before_activate
                    )
                if prepared is None:
                    return None
                status = prepared.get("runtime_cache_status")
                if status in {"restored", "built"}:
                    result = prepared
                elif status == "reused_uncached":
                    return (
                        False,
                        f"No updates applied for {process_name}: untracked legacy runtime retained.",
                    )
            if result is None:
                target = image_runtime_override_target_status(key, config)
                if target is None:
                    return None
                check_major_update(
                    target.get("current_version"), target.get("available_version")
                )
                if not force and config.get("commit_sha"):
                    return (
                        False,
                        f"No updates available for {process_name}: source commit is pinned.",
                    )
                if not force and target["installed"]:
                    return False, f"No updates available for {process_name}."
                with _get_install_lock(key):
                    result = ensure_image_runtime_override(
                        key, config, force=True, before_activate=before_activate
                    )
                    if result is None:
                        raise ImageRuntimeOverrideError(
                            "The image-runtime layout changed during preparation."
                        )
        except (ImageRuntimeOverrideError, OSError) as error:
            for name in stopped:
                if name == process_name:
                    self.start_process(name, config, key, instance_name)
                else:
                    self.start_process(
                        name,
                        CONFIG_MANAGER.get("cli_battery") or {},
                        "cli_battery",
                        None,
                    )
            return False, f"Failed image-runtime update: {error}"
        configured, error = configure_project(self.process_handler, process_name)
        if not configured:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        for name in stopped:
            if name != process_name:
                started, error = self.start_process(
                    name, CONFIG_MANAGER.get("cli_battery") or {}, "cli_battery", None
                )
                if not started:
                    return (
                        False,
                        f"Shared runtime updated, but {name} could not restart: {error}",
                    )
        return True, f"Updated {process_name} to {result['identity']['version']}."

    def _update_bazarr(self, process_name, config, key, instance_name, *, force=False):
        from utils.bazarr_runtime import (
            BazarrRuntimeError,
            bazarr_target_status,
            install_bazarr_runtime,
        )

        stopped = False

        def before_activate():
            nonlocal stopped
            if process_name in self.process_handler.process_names:
                if self.stop_process(process_name) is False:
                    raise BazarrRuntimeError(
                        "Bazarr could not be stopped; activation was refused."
                    )
                stopped = True
            with self.process_handler.setup_tracker_lock:
                self.process_handler.setup_tracker.discard(process_name)

        try:
            target = bazarr_target_status(config)
            check_major_update(
                target.get("current_version"), target.get("available_version")
            )
            if not force and target["installed"]:
                return False, f"No updates available for {process_name}."
            with _get_install_lock("bazarr"):
                result = install_bazarr_runtime(
                    config, force=True, before_activate=before_activate
                )
        except (BazarrRuntimeError, OSError) as error:
            if stopped:
                self.start_process(process_name, config, key, instance_name)
            return False, f"Failed Bazarr update: {error}"
        success, error = configure_project(self.process_handler, process_name)
        if not success:
            return False, f"Failed to configure updated {process_name}: {error}"
        process, error = self.start_process(process_name, config, key, instance_name)
        if not process:
            return False, f"Failed to start {process_name}: {error}"
        return True, f"Updated {process_name} to {result['identity']['version']}."

    def update_check_arr_latest(
        self, process_name, config, key, instance_name, *, force=False
    ):
        if key in {"whisparr", "whisparr-v3"}:
            return self._update_whisparr(process_name, config, key, instance_name)
        versions = Versions()
        install_dir = config.get("install_dir")
        if install_dir:
            current_version, error = versions.read_arr_version_from_dir(
                key, install_dir
            )
        else:
            current_version, error = versions.version_check(
                process_name, instance_name, key
            )
        installer = ArrInstaller(
            key,
            version=config.get("pinned_version") or "4",
            install_dir=install_dir,
            branch=config.get("branch"),
            repo_owner=config.get("repo_owner"),
            repo_name=config.get("repo_name"),
            release_selector=(
                str(config.get("release_version") or "latest")
                if config.get("release_version_enabled")
                and config.get("repo_owner")
                and config.get("repo_name")
                else None
            ),
            application_config=config,
        )
        if installer.release_selector:
            try:
                latest_version = installer._resolve_runtime_release()["version"]
                latest_error = None
            except Exception as error:
                return False, f"Failed to resolve {key} release: {error}"
        elif config.get("pinned_version"):
            latest_version, latest_error = config["pinned_version"], None
        else:
            latest_version, latest_error = installer.get_latest_version()
        if not latest_version:
            return False, f"Failed to get latest {key} version: {latest_error}"
        self.logger.info(
            f"{key.capitalize()} latest version: {latest_version} (current: {current_version or 'unknown'})."
        )
        check_major_update(current_version, latest_version)
        if not force and current_version == latest_version:
            return False, f"No updates available for {process_name}."

        self.logger.info(
            f"Updating {process_name} from {current_version or 'unknown'} to {latest_version}."
        )
        stopped = False

        def before_activate():
            nonlocal stopped
            if process_name in self.process_handler.process_names:
                if self.stop_process(process_name) is False:
                    raise RuntimeError(
                        f"Failed to stop {process_name}; runtime activation was refused."
                    )
                stopped = True
            with self.process_handler.setup_tracker_lock:
                self.process_handler.setup_tracker.discard(process_name)

        success, error = installer.install(force=True, before_activate=before_activate)
        if not success:
            if stopped:
                self.start_process(process_name, config, key, instance_name)
            return (
                False,
                f"Failed to update {process_name} to {latest_version}: {error}",
            )

        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return (
                False,
                f"Failed to update {process_name} to {latest_version}: {error}",
            )

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        return True, f"Updated {process_name} to {latest_version}."

    def get_jellyfin_latest_version(self):
        try:
            result = subprocess.run(
                ["apt-cache", "policy", "jellyfin"],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line.startswith("Candidate:"):
                        candidate = line.split(":", 1)[1].strip()
                        if candidate and candidate != "(none)":
                            return candidate, None
        except Exception as e:
            return None, str(e)
        return None, "Candidate version not found"

    def get_emby_latest_version(self, config):
        try:
            repo_owner = config.get("repo_owner")
            repo_name = config.get("repo_name")
            if not repo_owner or not repo_name:
                return None, "Emby repo owner/name not configured"
            downloader = Versions().downloader
            latest_release_version, error = downloader.get_latest_release(
                repo_owner, repo_name, nightly=False
            )
            if not latest_release_version:
                return None, error
            return latest_release_version, None
        except Exception as e:
            return None, str(e)

    def update_check_plex(self, process_name, config, key, instance_name):
        installer = PlexInstaller()
        if not installer.installed_version():
            if process_name in self.process_handler.process_names:
                return (
                    False,
                    "The running Plex installation could not be verified; review its runtime before attempting replacement.",
                )
            pinned_version = installer.normalize_version(config.get("pinned_version"))
            install_label = pinned_version or "the accepted/configured target"
            self.logger.info(
                f"Plex Media Server runtime missing or incomplete; restoring {install_label} for {process_name}."
            )
            success, error = installer.install_plex_media_server(
                version=pinned_version, restore_accepted=True
            )
            if not success:
                return (
                    False,
                    f"Failed to install {process_name} ({install_label}): {error}",
                )

            success, error = setup_project(self.process_handler, process_name)
            if not success:
                return (
                    False,
                    f"Failed to install {process_name} ({install_label}): {error}",
                )

            process, start_error = self.start_process(
                process_name, config, key, instance_name
            )
            if not process:
                return False, f"Failed to start {process_name}: {start_error}"
            return True, f"Installed {process_name} ({install_label})."

        update_needed, update_info = installer.check_for_update(
            process_name, instance_name
        )
        if isinstance(update_info, dict):
            check_major_update(
                update_info.get("current_version"), update_info.get("latest_version")
            )
        if not update_needed:
            return False, f"{update_info} for {process_name}."

        pinned_version = config.get("pinned_version")
        if pinned_version:
            if update_info.get("current_version") == pinned_version:
                return False, f"Plex pinned to {pinned_version} for {process_name}."
            if update_info.get("latest_version") != pinned_version:
                return (
                    False,
                    f"Plex pinned to {pinned_version}; latest is {update_info.get('latest_version')} for {process_name}.",
                )

        self.logger.info(
            f"Updating {process_name} from {update_info.get('current_version')} to {update_info.get('latest_version')}."
        )
        stop_error = self._stop_service_for_update(process_name)
        if stop_error:
            return False, stop_error
        with self.process_handler.setup_tracker_lock:
            if process_name in self.process_handler.setup_tracker:
                self.process_handler.setup_tracker.remove(process_name)

        success, error = installer.install_plex_media_server(
            version=update_info["latest_version"]
        )
        if not success:
            return (
                False,
                f"Failed to update {process_name} to {update_info.get('latest_version')}: {error}",
            )

        success, error = setup_project(self.process_handler, process_name)
        if not success:
            return (
                False,
                f"Failed to update {process_name} to {update_info.get('latest_version')}: {error}",
            )

        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            return False, f"Failed to start {process_name}: {start_error}"
        return True, f"Updated {process_name} to {update_info.get('latest_version')}."

    @staticmethod
    def _rollback_persistent_paths(key, config, target_dir):
        values = list(config.get("exclude_dirs") or [])
        defaults = {
            "infinidysk": [
                "blobs",
                "data",
                "data-protection",
                "backups",
                "logs",
                ".dotnet-sdk",
            ],
            "maintainerr": ["data"],
            "aiostreams": ["data"],
            "tautulli": ["data"],
            "seerr": ["config"],
            "pulsarr": ["data"],
            "profilarr": ["config"],
            "riven_backend": ["data"],
            "zilean": ["data"],
            "traefik_proxy_admin": [".next/cache"],
        }
        values.extend(defaults.get(key, []))
        normalized = []
        for value in values:
            text = str(value or "").strip()
            if not text:
                continue
            if os.path.isabs(text):
                try:
                    relative = os.path.relpath(text, target_dir)
                except ValueError:
                    continue
                if relative == ".." or relative.startswith(f"..{os.sep}"):
                    continue
                normalized.append(relative)
            else:
                normalized.append(text)
        if key == "tautulli":
            return tautulli_persistent_excludes(target_dir, normalized)
        return normalized

    def _snapshot_target(self, key, config):
        if key == "silo":
            # Its PostgreSQL migrations cannot be undone by runtime-only copies.
            return None
        if key == "sabnzbd":
            try:
                runtime = sabnzbd_paths(config)["runtime_dir"]
            except SABnzbdConfigurationError:
                return None
            return os.path.realpath(runtime) if sabnzbd_runtime_ready(runtime) else None
        if key == "navidrome":
            try:
                runtime = navidrome_paths(config)["runtime_dir"]
            except Exception:
                return None
            return os.path.realpath(runtime) if os.path.isdir(runtime) else None
        if key == "audiobookshelf":
            try:
                runtime = audiobookshelf_paths(config)["runtime_dir"]
            except AudiobookshelfConfigurationError:
                return None
            return (
                os.path.realpath(runtime)
                if audiobookshelf_runtime_ready(runtime)
                else None
            )
        if key == "cleanuparr":
            # Native SQLite/PG migrations require a complete state backup, not a runtime-only rewind.
            return None
        if key == "chaptarr":
            # Native startup may migrate SQLite. Runtime-only rollback cannot
            # restore that database; use a verified installation/service backup.
            return None
        if key in {
            "plex",
            "jellyfin",
            "emby",
            "postgres",
            "pgadmin",
            "mediastorm",
            "cloudflared",
            "authelia",
            "rclone",
            "traefik",
        }:
            return None
        target_dir = config.get("install_dir") or config.get("config_dir")
        if not target_dir or not os.path.isdir(target_dir):
            return None
        return os.path.realpath(target_dir)

    @staticmethod
    def _silo_lifecycle_config(process_name):
        lookup = getattr(CONFIG_MANAGER, "find_key_for_process", None)
        context = lookup(process_name) if callable(lookup) else None
        if (
            isinstance(context, (tuple, list))
            and len(context) == 2
            and context[0] == "silo"
        ):
            config = CONFIG_MANAGER.get_instance(context[1], "silo")
            return config if isinstance(config, dict) else None
        return None

    def _capture_rollback_snapshot(self, process_name):
        if self._silo_lifecycle_config(process_name) is not None:
            return
        if process_name in self._rollback_snapshots:
            return
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key) if key else None
        install_cache = (CONFIG_MANAGER.get("dumb") or {}).get("install_cache") or {}
        if not config or not install_cache.get("enabled", True):
            return
        target_dir = self._snapshot_target(key, config)
        if not target_dir:
            return
        snapshot = RuntimeRollbackSnapshot(
            target_dir,
            process_name,
            self._rollback_persistent_paths(key, config, target_dir),
        )
        try:
            if snapshot.capture():
                self._rollback_snapshots[process_name] = snapshot
                active = getattr(
                    self.process_handler, "transactional_update_snapshots", set()
                )
                active.add(process_name)
                self.process_handler.transactional_update_snapshots = active
                if self._active_install_operation:
                    INSTALL_CACHE.update_operation(
                        self._active_install_operation, stage="snapshot"
                    )
                self.logger.info(
                    "Captured rollback-safe runtime snapshot for %s.", process_name
                )
        except OSError as error:
            self.logger.warning(
                "Unable to capture runtime snapshot for %s; refusing destructive update: %s",
                process_name,
                error,
            )
            raise RuntimeError(
                f"Unable to protect the existing {process_name} runtime: {error}"
            ) from error

    def _recover_pending_snapshot(self, process_name):
        if self._silo_lifecycle_config(process_name) is not None:
            if process_name in self._rollback_snapshots:
                self.process_handler.mark_silo_startup_failure(
                    process_name,
                    "A runtime-only rollback was refused because Silo may have migrated its database. Retained snapshot material requires manual recovery.",
                )
            return False
        snapshot = self._rollback_snapshots.get(process_name)
        if snapshot is None:
            return False
        self.logger.warning("Restoring previous runtime for %s.", process_name)
        stop_error = _process_stop_error(
            self.process_handler.stop_process(process_name)
        )
        if stop_error:
            self.logger.error(
                "Previous runtime for %s was retained because the current runtime could not be stopped safely: %s",
                process_name,
                stop_error,
            )
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation,
                    stage="rollback_failed",
                    rollback_performed=0,
                )
            return False
        self._mark_update_downtime_started(process_name)
        self._rollback_snapshots.pop(process_name, None)
        active = getattr(self.process_handler, "transactional_update_snapshots", set())
        active.discard(process_name)
        restored = snapshot.rollback()
        if not restored:
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation,
                    stage="rollback_failed",
                    rollback_performed=1,
                )
            return False
        snapshot.commit()
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        config = CONFIG_MANAGER.get_instance(instance_name, key) if key else None
        if not config:
            self.logger.error(
                "Previous runtime restored for %s but its configuration could not be resolved.",
                process_name,
            )
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation,
                    stage="rollback_failed",
                    rollback_performed=1,
                )
            return False
        with self.process_handler.setup_tracker_lock:
            self.process_handler.setup_tracker.discard(process_name)
        configured, error = configure_project(self.process_handler, process_name)
        if not configured:
            self.logger.error(
                "Previous runtime restored for %s but configuration failed: %s",
                process_name,
                error,
            )
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation,
                    stage="rollback_failed",
                    rollback_performed=1,
                )
            return False
        process, start_error = self.start_process(
            process_name, config, key, instance_name
        )
        if not process:
            self.logger.error(
                "Previous runtime restored for %s but failed to start: %s",
                process_name,
                start_error,
            )
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation,
                    stage="rollback_failed",
                    rollback_performed=1,
                )
            return False
        healthy, health_error = self._wait_for_update_health(process_name)
        if not healthy:
            self.logger.error(
                "Previous runtime restored for %s but failed health stabilization: %s",
                process_name,
                health_error,
            )
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation,
                    stage="rollback_failed",
                    rollback_performed=1,
                )
            return False
        if self._active_install_operation:
            INSTALL_CACHE.update_operation(
                self._active_install_operation,
                stage="rolled_back",
                rollback_performed=1,
            )
        return True

    def _wait_for_update_health(self, process_name):
        settings = (CONFIG_MANAGER.get("dumb") or {}).get("install_cache") or {}
        timeout = max(5, int(settings.get("activation_health_timeout_seconds", 120)))
        stabilization = max(
            0, int(settings.get("activation_stabilization_seconds", 15))
        )
        silo_config = self._silo_lifecycle_config(process_name)
        if silo_config is not None:
            timeout = silo_startup_budget(silo_config, stabilization)
        deadline = time.monotonic() + timeout
        ready_since = None
        last_reason = "Service did not become ready."
        while time.monotonic() < deadline:
            readiness = self.process_handler.get_service_readiness(process_name)
            if (readiness.get("health_details") or {}).get("pending"):
                time.sleep(2)
                continue
            state = readiness.get("state")
            last_reason = readiness.get("reason") or last_reason
            # Application probes are expected to be unhealthy briefly while a
            # newly launched process binds its port and initializes its data.
            # get_service_readiness() deliberately represents that condition
            # as "starting". Only a terminal process failure should bypass the
            # configured readiness timeout; otherwise transactional activation
            # would roll back every service that needs more than one probe to
            # become ready.
            if state == "failed":
                return False, last_reason
            if state == "ready":
                # Downtime ends when the application first answers its
                # readiness probe. The remaining stable-health window is still
                # included in total install time, but is not service outage.
                self._mark_update_service_ready(process_name)
                if ready_since is None:
                    ready_since = time.monotonic()
                if time.monotonic() - ready_since >= stabilization:
                    return True, None
            else:
                # If a replacement briefly became ready and then regressed
                # during stabilization, begin a new observed outage interval.
                self._mark_update_downtime_started(process_name)
                ready_since = None
            time.sleep(2)
        return False, last_reason

    def _finalize_runtime_snapshot(self, process_name, process):
        silo_config = self._silo_lifecycle_config(process_name)
        if silo_config is not None:
            healthy, error = (
                self._wait_for_update_health(process_name)
                if process
                else (False, "The replacement process did not start.")
            )
            if healthy:
                try:
                    mark_silo_healthy(silo_config)
                except (OSError, ValueError):
                    healthy, error = (
                        False,
                        "Silo's recovery receipt could not be finalized.",
                    )
            if not healthy:
                self.process_handler.mark_silo_startup_failure(process_name, error)
                return (
                    False,
                    f"Silo startup did not reach stable native readiness ({error}). The selected runtime/database and any still-running child were preserved. Automatic runtime-only rollback is unsafe after possible schema migration; review the retained recovery receipt and restore the matching database/key/runtime before retrying.",
                )
            return process, None
        snapshot = self._rollback_snapshots.get(process_name)
        if snapshot is None:
            if not process:
                return process, None
            if self._active_install_operation:
                INSTALL_CACHE.update_operation(
                    self._active_install_operation, stage="health_check"
                )
            healthy, error = self._wait_for_update_health(process_name)
            if not healthy:
                return (
                    False,
                    f"Replacement failed health stabilization ({error}); "
                    "no automatic runtime rollback is available for this service.",
                )
            return process, None
        if not process:
            recovered = self._recover_pending_snapshot(process_name)
            if not recovered:
                return (
                    False,
                    "Replacement process failed to start; rollback was attempted, "
                    "but the previous runtime did not return to stable health.",
                )
            return (
                False,
                "Replacement process failed to start; previous runtime restored.",
            )
        if self._active_install_operation:
            INSTALL_CACHE.update_operation(
                self._active_install_operation, stage="health_check"
            )
        healthy, error = self._wait_for_update_health(process_name)
        if not healthy:
            recovered = self._recover_pending_snapshot(process_name)
            if not recovered:
                return (
                    False,
                    f"Replacement failed health stabilization ({error}); rollback "
                    "was attempted, but the previous runtime did not return to "
                    "stable health.",
                )
            return (
                False,
                f"Replacement failed health stabilization ({error}); previous runtime restored.",
            )
        snapshot = self._rollback_snapshots.pop(process_name, None)
        if snapshot:
            snapshot.commit()
        active = getattr(self.process_handler, "transactional_update_snapshots", set())
        active.discard(process_name)
        return process, None

    def stop_process(self, process_name):
        existing = process_name in self._rollback_snapshots
        self._capture_rollback_snapshot(process_name)
        try:
            stop_error = _process_stop_error(
                self.process_handler.stop_process(process_name)
            )
        except Exception:
            stop_error = "Service shutdown failed; inspect backend logs."
        if stop_error:
            if not existing:
                snapshot = self._rollback_snapshots.pop(process_name, None)
                if snapshot is not None:
                    snapshot.commit()
            active = getattr(
                self.process_handler, "transactional_update_snapshots", set()
            )
            if not existing:
                active.discard(process_name)
            self.process_handler.transactional_update_snapshots = active
            self.logger.warning(
                "Runtime update for %s stopped before activation because shutdown was refused: %s",
                process_name,
                stop_error,
            )
            return False
        self._mark_update_downtime_started(process_name)
        return True

    def _stop_service_for_update(self, process_name):
        if process_name not in self.process_handler.process_names:
            return None
        if self.stop_process(process_name) is False:
            return (
                f"Could not stop {process_name} safely; runtime update failed "
                "because shutdown was refused."
            )
        return None

    def start_process(self, process_name, config, key, instance_name):
        refreshed_key, refreshed_instance = CONFIG_MANAGER.find_key_for_process(
            process_name
        )
        if refreshed_key:
            config = (
                CONFIG_MANAGER.get_instance(refreshed_instance, refreshed_key) or config
            )
            key = refreshed_key
            instance_name = refreshed_instance

        if config.get("wait_for_dir", False):
            sleep_s = 10
            while not os.path.exists(wait_dir := config["wait_for_dir"]):
                if self.process_handler.shutting_down:
                    self.logger.info(
                        "Shutdown requested; skipping wait for directory %s.",
                        wait_dir,
                    )
                    return False, "Shutdown requested"
                self.logger.info(
                    f"Waiting for directory {wait_dir} to become available before starting {process_name}"
                )
                time.sleep(sleep_s)
                sleep_s = min(60, int(sleep_s * 1.5))

        wait_mounts = config.get("wait_for_mounts") or []
        if wait_mounts:
            sleep_s = 10
            while True:
                if self.process_handler.shutting_down:
                    self.logger.info(
                        "Shutdown requested; skipping wait for mounts before %s.",
                        process_name,
                    )
                    return False, "Shutdown requested"
                missing = [
                    mount_path
                    for mount_path in wait_mounts
                    if not os.path.ismount(mount_path)
                ]
                if not missing:
                    break
                self.logger.info(
                    "Waiting for mounts to become available before starting %s: %s",
                    process_name,
                    ", ".join(missing),
                )
                time.sleep(sleep_s)
                sleep_s = min(60, int(sleep_s * 1.5))

        wait_url_entries = config.get("wait_for_url") or []
        if key == "prowlarr":
            wait_url_entries = effective_prowlarr_waits(
                wait_url_entries, CONFIG_MANAGER.get
            )
        if wait_url_entries:
            result, error = wait_for_urls(
                wait_url_entries,
                process_name,
                logger,
                lambda: self.process_handler.shutting_down,
                dependency_failure=getattr(
                    self.process_handler, "failed_url_dependency", None
                ),
            )
            if not result:
                return False, error

        command = config["command"]
        config_dir = config["config_dir"]

        if config.get("suppress_logging", False):
            self.logger.info(f"Suppressing {process_name} logging")
            suppress_logging = True
        else:
            suppress_logging = False

        if key == "riven_backend":
            if not os.path.exists(os.path.join(config_dir, "data", "settings.json")):
                from utils.riven_settings import set_env_variables

                logger.info("Riven initial setup for first run")
                threading.Thread(target=set_env_variables).start()

        env = os.environ.copy()
        env.update(config.get("env", {}))

        process, error = self.process_handler.start_process(
            process_name,
            config_dir,
            command,
            instance_name,
            suppress_logging=suppress_logging,
            env=env,
        )
        if not process:
            finalized, snapshot_error = self._finalize_runtime_snapshot(
                process_name, process
            )
            return finalized, snapshot_error or error
        if self.process_handler.shutting_down:
            return process, "Shutdown requested"
        if key == "riven_backend":
            from utils.riven_settings import load_settings

            time.sleep(10)
            load_settings()

        if key == "decypharr":
            if self.process_handler.shutting_down:
                return process, "Shutdown requested"
            from utils.decypharr_settings import patch_decypharr_config

            time.sleep(10)
            patched, error = patch_decypharr_config()
            if patched:
                self.logger.info("Restarting Decypharr to apply new config")
                stop_error = _process_stop_error(
                    self.process_handler.stop_process(process_name)
                )
                if stop_error:
                    return None, f"Failed to restart {process_name}: {stop_error}"
                self.process_handler.start_process(
                    process_name,
                    config_dir,
                    command,
                    instance_name,
                    suppress_logging=suppress_logging,
                    env=env,
                )
            elif error:
                self.logger.warning("Decypharr config patch failed: %s", error)

        if key == "infinidysk" and not infinidysk_v2_runtime.is_v2(config):
            if self.process_handler.shutting_down:
                return process, "Shutdown requested"
            from utils.nzbdav_settings import patch_nzbdav_config

            time.sleep(10)
            patched, error = patch_nzbdav_config()
            if patched:
                self.logger.info("Restarting InfiniDysk to apply new config")
                stop_error = _process_stop_error(
                    self.process_handler.stop_process(process_name)
                )
                if stop_error:
                    return None, f"Failed to restart {process_name}: {stop_error}"
                self.process_handler.start_process(
                    process_name,
                    config_dir,
                    command,
                    instance_name,
                    suppress_logging=suppress_logging,
                    env=env,
                )
            elif error:
                self.logger.warning("InfiniDysk config patch failed: %s", error)

        if key in [
            "prowlarr",
            "sonarr",
            "radarr",
            "sportarr",
            "lidarr",
            "readarr",
            "whisparr",
            "whisparr-v3",
        ]:
            if self.process_handler.shutting_down:
                return process, "Shutdown requested"
            prowlarr_cfg = CONFIG_MANAGER.get("prowlarr") or {}
            if isinstance(prowlarr_cfg.get("instances"), dict):
                prowlarr_enabled = any(
                    isinstance(inst, dict) and inst.get("enabled")
                    for inst in prowlarr_cfg["instances"].values()
                )
            else:
                prowlarr_enabled = bool(prowlarr_cfg.get("enabled"))
            if not prowlarr_enabled:
                return self._finalize_runtime_snapshot(process_name, process)

            from utils.prowlarr_settings import patch_prowlarr_apps

            time.sleep(10)
            ok, err = patch_prowlarr_apps()
            if not ok and err:
                self.logger.warning("Prowlarr app sync failed: %s", err)

        if key == "plex":
            if self.process_handler.shutting_down:
                return process, "Shutdown requested"
            from utils.plex_settings import patch_plex_config

            time.sleep(10)
            patched, error = patch_plex_config()
            if patched:
                self.logger.info("Restarting Plex to apply new config")
                stop_error = _process_stop_error(
                    self.process_handler.stop_process(process_name)
                )
                if stop_error:
                    return None, f"Failed to restart {process_name}: {stop_error}"
                self.process_handler.start_process(
                    process_name,
                    config_dir,
                    command,
                    instance_name,
                    suppress_logging=suppress_logging,
                    env=env,
                )

        finalized, finalize_error = self._finalize_runtime_snapshot(
            process_name, process
        )
        return finalized, finalize_error or error
