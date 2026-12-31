import os, threading, time, uuid, json, re
from json import load
from utils.config_loader import CONFIG_MANAGER
from utils.project_metadata import get_project_version
from utils.notifications import notify_event
from utils.runtime_paths import pyproject_file


class APIState:
    def __init__(self, process_handler, logger, read_only=False):
        self.logger = logger
        self.process_handler = process_handler
        self.status_file_path = "/healthcheck/running_processes.json"
        os.makedirs(os.path.dirname(self.status_file_path), exist_ok=True)
        self._status_cache = (None, {})
        self._health_snapshot_lock = threading.Lock()
        self._health_snapshot = (None, 0.0, [])
        self.service_status = self._refresh_status_cache()
        self.shutdown_in_progress = set()
        self._update_cache = {}
        self._update_cache_lock = threading.Lock()
        self.update_notices_file_path = "/config/update_notices.json"
        self._update_notices_file_existed = os.path.exists(
            self.update_notices_file_path
        )
        self._update_notices_lock = threading.Lock()
        self._update_notices = self._load_update_notices()
        if not read_only:
            self._restore_project_update_statuses()
            self._ensure_first_run_update_notice()
        self._symlink_backup_cache = {}
        self._symlink_backup_cache_lock = threading.Lock()
        self._symlink_job_cache = {}
        self._symlink_job_cache_lock = threading.Lock()

    def _normalize_process_name(self, value):
        return str(value or "").replace(" ", "").replace("/ ", "/").strip().lower()

    def _load_update_notices(self):
        try:
            with open(self.update_notices_file_path, "r") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict):
                applied = payload.get("applied")
                info = payload.get("info")
                project_statuses = payload.get("project_statuses")
                return {
                    "applied": (
                        [item for item in applied if isinstance(item, dict)]
                        if isinstance(applied, list)
                        else []
                    ),
                    "info": (
                        [item for item in info if isinstance(item, dict)]
                        if isinstance(info, list)
                        else []
                    ),
                    "project_statuses": (
                        {
                            str(key): dict(value)
                            for key, value in project_statuses.items()
                            if isinstance(value, dict)
                        }
                        if isinstance(project_statuses, dict)
                        else {}
                    ),
                }
        except FileNotFoundError:
            pass
        except Exception as exc:
            self.logger.debug("Failed to load update notices: %s", exc)
        return {"applied": [], "info": [], "project_statuses": {}}

    def _restore_project_update_statuses(self):
        statuses = self._update_notices.get("project_statuses", {})
        if not isinstance(statuses, dict):
            return
        with self._update_cache_lock:
            for normalized, payload in statuses.items():
                if isinstance(payload, dict):
                    self._update_cache[str(normalized)] = dict(payload)

    def _is_project_update_process(self, process_name):
        normalized = self._normalize_process_name(process_name)
        if normalized in {"dumbapi", "dmbapi", "dumbfrontend", "dmbfrontend"}:
            return True
        try:
            key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
        except Exception:
            key = None
        return key in {"dumb_api_service", "dumb_frontend"}

    def _persist_project_update_status(self, process_name, payload):
        if not self._is_project_update_process(process_name):
            return
        if payload.get("status") not in {
            "update_available",
            "blocked",
            "no_update",
            "updated",
            "error",
            "failed",
            "disabled",
        }:
            return
        allowed_fields = {
            "process_name",
            "status",
            "reason",
            "message",
            "current_version",
            "previous_version",
            "available_version",
            "major_update_available",
            "major_update_version",
            "releases_behind",
            "configured_target_kind",
            "configured_target_installed",
            "checked_at",
            "applied_at",
            "release_url",
            "notes_label",
            "auto_update_enabled",
            "auto_update_mode",
            "auto_update_interval",
            "auto_update_start_time",
            "update_check_enabled",
            "update_check_required",
            "next_check_at",
            "last_check_error",
            "last_check_failed_at",
        }
        retained = {
            key: value
            for key, value in payload.items()
            if key in allowed_fields and value is not None
        }
        normalized = self._normalize_process_name(process_name)
        with self._update_notices_lock:
            statuses = self._update_notices.setdefault("project_statuses", {})
            statuses[normalized] = retained
            self._save_update_notices()

    def _current_dumb_version(self):
        env_version = (os.environ.get("DUMB_VERSION") or "").strip()
        if env_version:
            return env_version

        candidates = (
            pyproject_file(),
            os.path.join(os.getcwd(), "pyproject.toml"),
            "/workspace/pyproject.toml",
        )
        for candidate in candidates:
            version = get_project_version(candidate, default="")
            if version:
                return version
        return None

    def _is_dev_version(self, version):
        value = str(version or "").strip()
        return bool(re.match(r"^v?\d+(?:\.\d+){1,3}-dev\.\d+$", value))

    def _is_release_version(self, version):
        value = str(version or "").strip()
        return bool(
            value
            and not self._is_dev_version(value)
            and re.match(r"^v?\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9._-]+)?$", value)
        )

    def _branch_commit_marker(self, version):
        value = str(version or "").strip()
        match = re.match(r"^(.+)-([0-9a-fA-F]{7,40})$", value)
        if not match:
            return None
        return match.group(2).strip().lower() or None

    def _ensure_first_run_update_notice(self):
        if self._update_notices_file_existed:
            return

        version = self._current_dumb_version()
        release_url = "https://github.com/I-am-PUID-0/DUMB/releases"
        notes_label = "Release notes"
        branch_commit = self._branch_commit_marker(version)
        if branch_commit:
            release_url = f"https://github.com/I-am-PUID-0/DUMB/commit/{branch_commit}"
            notes_label = "View commit"
        elif self._is_dev_version(version):
            release_url = "https://github.com/I-am-PUID-0/DUMB/releases/tag/dev-build"
            notes_label = "View dev build"
        elif self._is_release_version(version):
            release_url = f"{release_url}/tag/{version}"

        now_ts = int(time.time())
        notice = {
            "id": f"update-notices-intro:{version or 'unknown'}",
            "type": "info",
            "process_name": "DUMB API",
            "display_name": "DUMB",
            "status": "info",
            "message": "Update notices are now available in this DUMB release. Future backend/frontend updates will show available and applied change notices here.",
            "current_version": version,
            "checked_at": now_ts,
            "applied_at": now_ts,
            "release_url": release_url,
            "notes_label": notes_label,
            "repo_url": "https://github.com/I-am-PUID-0/DUMB",
        }
        notice = {
            key: value for key, value in notice.items() if value not in (None, "")
        }
        with self._update_notices_lock:
            info = self._update_notices.setdefault("info", [])
            if any(
                item.get("id") == notice["id"]
                for item in info
                if isinstance(item, dict)
            ):
                return
            info.insert(0, notice)
            self._update_notices["info"] = info[:10]
            self._save_update_notices()

    def _save_update_notices(self):
        try:
            os.makedirs(os.path.dirname(self.update_notices_file_path), exist_ok=True)
            tmp_path = f"{self.update_notices_file_path}.tmp"
            with open(tmp_path, "w") as handle:
                json.dump(self._update_notices, handle, indent=2, sort_keys=True)
            os.replace(tmp_path, self.update_notices_file_path)
        except Exception as exc:
            self.logger.debug("Failed to save update notices: %s", exc)

    def _record_applied_update_notice(self, process_name, payload, previous):
        now_ts = int(time.time())
        previous = previous if isinstance(previous, dict) else {}
        notice = {
            "id": uuid.uuid4().hex,
            "type": "applied",
            "process_name": process_name,
            "display_name": process_name,
            "status": "updated",
            "message": payload.get("message") or f"Updated {process_name}.",
            "previous_version": payload.get("previous_version")
            or previous.get("current_version"),
            "current_version": payload.get("current_version")
            or previous.get("available_version"),
            "available_version": payload.get("available_version")
            or previous.get("available_version"),
            "applied_at": payload.get("applied_at")
            or payload.get("checked_at")
            or now_ts,
            "checked_at": payload.get("checked_at") or now_ts,
        }
        notice = {
            key: value for key, value in notice.items() if value not in (None, "")
        }
        with self._update_notices_lock:
            applied = self._update_notices.setdefault("applied", [])
            applied.insert(0, notice)
            self._update_notices["applied"] = applied[:30]
            self._save_update_notices()

    def set_update_status(self, process_name, payload):
        if not process_name or not isinstance(payload, dict):
            return
        normalized = self._normalize_process_name(process_name)
        now_ts = int(time.time())
        incoming_status = payload.get("status")
        with self._update_cache_lock:
            previous = self._update_cache.get(normalized)
            if not hasattr(self, "_scheduler_previous_update_statuses"):
                self._scheduler_previous_update_statuses = {}
            if payload.get("scheduler_state") in {
                "running",
                "deferred",
            } or incoming_status in {"installing", "protection_required"}:
                # Manual progress, like a scheduler heartbeat, is not a new
                # release check. Retain the last announced offer until the
                # next actual result, including across a protection prompt.
                self._scheduler_previous_update_statuses.setdefault(
                    normalized, previous
                )
                notification_previous = previous
            elif incoming_status in {"scheduled", "ok"}:
                # Schedule registration and endpoint acknowledgements aren't
                # version results, including while a check is still running.
                notification_previous = self._scheduler_previous_update_statuses.get(
                    normalized, previous
                )
            else:
                notification_previous = self._scheduler_previous_update_statuses.pop(
                    normalized, previous
                )
            update_payload = {
                "process_name": process_name,
                "checked_at": payload.get("checked_at") or now_ts,
                **payload,
            }
            if payload.get("scheduler_state") is not None:
                update_payload["scheduler_message"] = payload.get("message")
            scheduler_metadata = {
                key: value
                for key, value in update_payload.items()
                if key.startswith("scheduler_")
                or key in {"last_run_status", "retry_after_seconds", "next_retry_at"}
            }
            if payload.get("scheduler_state") in {"running", "deferred"} and isinstance(
                previous, dict
            ):
                # Progress isn't a new version check. Keep useful version/stage
                # metadata and the timestamp of the last actual result.
                update_payload = {
                    **previous,
                    **update_payload,
                    "checked_at": previous.get("checked_at") or now_ts,
                }
                if self._is_project_update_process(process_name) and previous.get(
                    "status"
                ) in {"update_available", "blocked", "no_update"}:
                    # Project availability notices survive transient checks and
                    # retries. Keep their result/message; live scheduler fields
                    # describe work without retriggering availability notices.
                    update_payload["status"] = previous["status"]
                    update_payload["message"] = previous.get("message")
            if (
                (
                    self._is_project_update_process(process_name)
                    or (
                        isinstance(previous, dict)
                        and previous.get("major_update_available")
                    )
                )
                and (
                    incoming_status == "scheduled"
                    or (
                        incoming_status == "ok"
                        and normalized in self._scheduler_previous_update_statuses
                    )
                )
                and isinstance(previous, dict)
                and previous.get("status")
                in {"update_available", "blocked", "no_update"}
            ):
                update_payload = {
                    **previous,
                    **{
                        key: value
                        for key, value in update_payload.items()
                        if key
                        in {
                            "auto_update_enabled",
                            "auto_update_mode",
                            "auto_update_interval",
                            "auto_update_start_time",
                            "next_check_at",
                        }
                    },
                    **scheduler_metadata,
                }
            if (
                self._is_project_update_process(process_name)
                and incoming_status in {"error", "failed"}
                and isinstance(previous, dict)
                and previous.get("status") in {"update_available", "blocked"}
            ):
                update_payload = {
                    **previous,
                    **scheduler_metadata,
                    "last_check_error": payload.get("message")
                    or "The latest update check failed.",
                    "last_check_failed_at": now_ts,
                }
            if (
                incoming_status in {"updated", "no_update"}
                and update_payload.get("timing_completed_at")
                and isinstance(notification_previous, dict)
                and (
                    notification_previous.get("status") == "update_available"
                    or notification_previous.get("reason")
                    == "major_update_requires_selection"
                )
                and notification_previous.get("major_update_available")
            ):
                # A follow-up can discover a different major than preflight.
                update_payload["preflight_major_version"] = notification_previous.get(
                    "major_update_version"
                )
            if update_payload.get("status") == "updated":
                update_payload.setdefault("applied_at", now_ts)
                if isinstance(previous, dict):
                    update_payload.setdefault(
                        "previous_version", previous.get("current_version")
                    )
                    update_payload.setdefault(
                        "available_version", previous.get("available_version")
                    )
                    update_payload.setdefault(
                        "current_version", previous.get("available_version")
                    )
            self._update_cache[normalized] = update_payload

        self._persist_project_update_status(process_name, update_payload)

        if update_payload.get("status") == "updated":
            self._record_applied_update_notice(process_name, update_payload, previous)
            notify_event(
                "update.succeeded",
                "success",
                f"Update completed for {process_name}",
                update_payload.get("message")
                or f"{process_name} was updated successfully.",
                service_name=process_name,
            )
        elif (
            update_payload.get("status") == "update_available"
            or (
                update_payload.get("status") == "blocked"
                and update_payload.get("reason") == "major_update_requires_selection"
                # A compatible patch may have just completed. Its preflight
                # already advertised the major; the follow-up only refreshes
                # the installed version in the cache.
                and not (
                    isinstance(notification_previous, dict)
                    and notification_previous.get("status") in {"updated", "no_update"}
                    and update_payload.get("timing_completed_at")
                    and notification_previous.get("timing_completed_at")
                    == update_payload["timing_completed_at"]
                    and notification_previous.get("preflight_major_version")
                    == update_payload.get("major_update_version")
                )
            )
        ) and (
            not isinstance(notification_previous, dict)
            or notification_previous.get("status") != update_payload.get("status")
            or notification_previous.get("major_update_version")
            != update_payload.get("major_update_version")
            or notification_previous.get("available_version")
            != update_payload.get("available_version")
        ):
            notify_event(
                "update.available",
                "info",
                f"Update available for {process_name}",
                update_payload.get("message")
                or f"Version {update_payload.get('available_version') or 'unknown'} is available.",
                service_name=process_name,
            )
        elif incoming_status in {"error", "failed"}:
            notify_event(
                "update.failed",
                "critical",
                f"Update operation failed for {process_name}",
                update_payload.get("message") or "Review DUMB logs for details.",
                service_name=process_name,
            )

    def get_update_status(self, process_name):
        normalized = self._normalize_process_name(process_name)
        with self._update_cache_lock:
            payload = self._update_cache.get(normalized)
            if not payload:
                return None
            return dict(payload)

    def get_update_statuses(self):
        with self._update_cache_lock:
            return [dict(payload) for payload in self._update_cache.values()]

    def get_update_notices(self):
        with self._update_notices_lock:
            return {
                "applied": [
                    dict(item)
                    for item in self._update_notices.get("applied", [])
                    if isinstance(item, dict)
                ],
                "info": [
                    dict(item)
                    for item in self._update_notices.get("info", [])
                    if isinstance(item, dict)
                ],
            }

    def set_symlink_backup_status(self, process_name, payload):
        if not process_name or not isinstance(payload, dict):
            return
        normalized = self._normalize_process_name(process_name)
        status_payload = {
            "process_name": process_name,
            "checked_at": payload.get("checked_at") or int(time.time()),
            **payload,
        }
        with self._symlink_backup_cache_lock:
            self._symlink_backup_cache[normalized] = status_payload

    def get_symlink_backup_status(self, process_name):
        normalized = self._normalize_process_name(process_name)
        with self._symlink_backup_cache_lock:
            payload = self._symlink_backup_cache.get(normalized)
            if not payload:
                return None
            return dict(payload)

    def _cleanup_symlink_jobs(self):
        max_jobs = 500
        now_ts = int(time.time())
        cutoff_ts = now_ts - 86400
        keys_to_remove = []
        for job_id, payload in self._symlink_job_cache.items():
            if not isinstance(payload, dict):
                keys_to_remove.append(job_id)
                continue
            status = str(payload.get("status") or "").strip().lower()
            updated_at = int(payload.get("updated_at") or 0)
            if (
                status in {"completed", "error"}
                and updated_at
                and updated_at < cutoff_ts
            ):
                keys_to_remove.append(job_id)
        for job_id in keys_to_remove:
            self._symlink_job_cache.pop(job_id, None)

        if len(self._symlink_job_cache) <= max_jobs:
            return
        sorted_jobs = sorted(
            self._symlink_job_cache.items(),
            key=lambda item: int((item[1] or {}).get("updated_at") or 0),
            reverse=True,
        )
        retained = dict(sorted_jobs[:max_jobs])
        self._symlink_job_cache = retained

    def create_symlink_job(self, process_name, operation, metadata=None):
        now_ts = int(time.time())
        job_id = uuid.uuid4().hex
        payload = {
            "job_id": job_id,
            "process_name": process_name,
            "operation": str(operation or "").strip() or "unknown",
            "status": "queued",
            "created_at": now_ts,
            "updated_at": now_ts,
            "metadata": metadata if isinstance(metadata, dict) else {},
            "result": None,
            "error": None,
        }
        with self._symlink_job_cache_lock:
            self._cleanup_symlink_jobs()
            self._symlink_job_cache[job_id] = payload
        return dict(payload)

    def update_symlink_job(self, job_id, updates):
        if not job_id or not isinstance(updates, dict):
            return None
        terminal_payload = None
        with self._symlink_job_cache_lock:
            payload = self._symlink_job_cache.get(job_id)
            if not payload:
                return None
            previous_status = str(payload.get("status") or "").strip().lower()
            payload.update(updates)
            payload["updated_at"] = int(time.time())
            self._symlink_job_cache[job_id] = payload
            next_status = str(payload.get("status") or "").strip().lower()
            if next_status in {"completed", "error"} and next_status != previous_status:
                terminal_payload = dict(payload)
            result = dict(payload)
        if terminal_payload:
            process_name = terminal_payload.get("process_name") or "DUMB"
            operation = terminal_payload.get("operation") or "symlink job"
            succeeded = terminal_payload.get("status") == "completed"
            notify_event(
                "symlink.job.succeeded" if succeeded else "symlink.job.failed",
                "success" if succeeded else "critical",
                f"Symlink {operation} {'completed' if succeeded else 'failed'} for {process_name}",
                (
                    "The background symlink operation completed successfully."
                    if succeeded
                    else terminal_payload.get("error")
                    or "Review DUMB logs for details."
                ),
                service_name=process_name,
                metadata={"job_id": job_id, "operation": operation},
            )
        return result

    def get_symlink_job(self, job_id):
        if not job_id:
            return None
        with self._symlink_job_cache_lock:
            payload = self._symlink_job_cache.get(job_id)
            if not payload:
                return None
            return dict(payload)

    def get_latest_symlink_job(
        self,
        process_name: str,
        operation: str | None = None,
        active_only: bool = True,
    ):
        normalized_process = self._normalize_process_name(process_name)
        operation_filter = str(operation or "").strip().lower()
        active_statuses = {"queued", "running"}
        with self._symlink_job_cache_lock:
            candidates = []
            for payload in self._symlink_job_cache.values():
                if not isinstance(payload, dict):
                    continue
                if (
                    self._normalize_process_name(payload.get("process_name"))
                    != normalized_process
                ):
                    continue
                op = str(payload.get("operation") or "").strip().lower()
                if operation_filter and op != operation_filter:
                    continue
                status = str(payload.get("status") or "").strip().lower()
                if active_only and status not in active_statuses:
                    continue
                candidates.append(payload)
            if not candidates:
                return None
            candidates.sort(
                key=lambda item: int(item.get("updated_at") or 0), reverse=True
            )
            return dict(candidates[0])

    def _get_status_mtime(self):
        try:
            return os.stat(self.status_file_path).st_mtime_ns
        except FileNotFoundError:
            return None

    def _load_status_from_file(self):
        try:
            with open(self.status_file_path, "r") as f:
                data = load(f)
            if not isinstance(data, dict):
                raise ValueError("Running processes status must be a JSON object.")
            return data
        except FileNotFoundError:
            self.logger.debug(
                f"Status file {self.status_file_path} not found. Initializing empty status."
            )
            with open(self.status_file_path, "w") as f:
                f.write("{}")
            return {}
        except Exception as e:
            self.logger.error(f"Error loading status file: {e}")
            cached = getattr(self, "_status_cache", (None, {}))
            if isinstance(cached, tuple) and len(cached) == 2:
                cached = cached[1]
            return cached if isinstance(cached, dict) else {}

    def _refresh_status_cache(self):
        mtime = self._get_status_mtime()
        cached_mtime, cached_data = self._status_cache
        if mtime is not None and mtime == cached_mtime:
            return cached_data
        data = self._load_status_from_file()
        # Bind parsed data to the mtime observed before reading. If an atomic
        # replace races with the read, the next poll sees the new mtime.
        self._status_cache = (mtime, data)
        return data

    def get_status(self, process_name):
        running_processes = self._refresh_status_cache()

        def normalize(name):
            return name.replace(" ", "").replace("/ ", "/").strip().lower()

        normalized_input = normalize(process_name)
        if normalized_input == "dumbapi" or normalized_input == "dmbapi":
            return "running"
        for stored_name in running_processes:
            if normalized_input == normalize(stored_name):
                return "running"
        if normalized_input in {"plexdbrepair", "dbrepair"}:
            plex_cfg = CONFIG_MANAGER.get("plex", {}) or {}
            if plex_cfg.get("dbrepair", {}).get("enabled"):
                return "idle"
        return "stopped"

    def get_running_processes(self):
        running_processes = self._refresh_status_cache()
        if isinstance(running_processes, dict):
            return list(running_processes.keys())
        return []

    def get_status_details(self, process_name, include_health=False):
        running_processes = self._refresh_status_cache()

        def normalize(name):
            return name.replace(" ", "").replace("/ ", "/").strip().lower()

        normalized_input = normalize(process_name)
        status = "stopped"
        matched_name = None
        pid = None

        if normalized_input in ("dumbapi", "dmbapi"):
            status = "running"
            matched_name = process_name
            pid = os.getpid()
        elif normalized_input in {"plexdbrepair", "dbrepair"}:
            plex_cfg = CONFIG_MANAGER.get("plex", {}) or {}
            if plex_cfg.get("dbrepair", {}).get("enabled"):
                status = "idle"
        else:
            for stored_name, stored_pid in running_processes.items():
                if normalized_input == normalize(stored_name):
                    status = "running"
                    matched_name = stored_name
                    pid = stored_pid
                    break

        if not include_health:
            return {"status": status}

        health = self._get_health_details(matched_name, pid, status)
        restart_stats = self.process_handler.get_restart_stats(
            matched_name or process_name
        )
        return self._status_with_recovery(status, health, restart_stats)

    @staticmethod
    def _status_with_recovery(status, health, restart_stats):
        # A probe can be successful before the watchdog has verified recovery.
        # Expose the outstanding decision, never mask a real unhealthy probe.
        recovery = (restart_stats or {}).get("recovery") or {}
        health_status = health["status"]
        if health_status == "healthy":
            if recovery.get("state") in {"deferred", "blocked", "escalated", "waiting"}:
                health_status = "degraded"
            elif recovery.get("state") == "starting":
                health_status = "starting"
        return {
            "status": status,
            "healthy": health["healthy"],
            "health_status": health_status,
            "health_reason": (
                health["reason"] or recovery.get("reason")
                if health_status != health["status"]
                else health["reason"]
            ),
            "health_details": health.get("details"),
            "restart": restart_stats,
        }

    def get_running_status_snapshot(self, include_health=False):
        if not include_health:
            running = self._refresh_status_cache()
            return list(running) if isinstance(running, dict) else []
        with self._health_snapshot_lock:
            running_processes = self._refresh_status_cache()
            if not isinstance(running_processes, dict):
                return []
            previous, until, snapshot = self._health_snapshot
            # A replaced status file invalidates the batch immediately.
            if running_processes is previous and time.monotonic() < until:
                return snapshot
            snapshot = self._build_health_snapshot(running_processes)
            self._health_snapshot = (
                running_processes,
                time.monotonic() + 0.5,
                snapshot,
            )
            return snapshot

    def _build_health_snapshot(self, running_processes):
        snapshot = []
        for name, pid in running_processes.items():
            health = self._get_health_details(name, pid, "running")
            snapshot.append(
                {
                    "process_name": name,
                    **self._status_with_recovery(
                        "running", health, self.process_handler.get_restart_stats(name)
                    ),
                }
            )
        return snapshot

    def _check_health(self, process_name, pid, status):
        health = self._get_health_details(process_name, pid, status)
        return health["healthy"], health["reason"]

    def _get_health_details(self, process_name, pid, status):
        if status == "idle":
            return {
                "status": "healthy",
                "healthy": True,
                "reason": "Process idle",
                "details": {"probe": "process"},
            }
        if status != "running" or not process_name:
            return {
                "status": "unhealthy",
                "healthy": False,
                "reason": "Process not running",
                "details": {"probe": "process"},
            }

        checker = getattr(self.process_handler, "get_process_health", None)
        if callable(checker):
            return checker(process_name, pid)

        return {
            "status": "healthy",
            "healthy": True,
            "reason": None,
            "details": {"probe": "process"},
        }

    def debug_state(self):
        self.logger.info(f"Current APIState: {self.service_status}")
