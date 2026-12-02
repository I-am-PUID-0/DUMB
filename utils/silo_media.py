"""Native Silo library inventory and bounded scan protection.

Silo's empty-trash switch is captured at scanner construction and its autoscan
write API has no revision guard. Online protection therefore requires empty
trash already disabled with Silo restarted, and autoscan already disabled.
"""

from __future__ import annotations

import copy
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import re
import time

import requests

from utils.media_protection import MediaServerAdapter

_PREFIX = "/api/v2"
_SCAN_TASKS = {"scan_libraries", "autoscan_poll", "autoscan_webhook_retry"}
_ID = re.compile(r"[1-9][0-9]*")
_RATE_RETRIES = 3
_RATE_WAIT_BUDGET = 30


class SiloRateLimitError(RuntimeError):
    retryable = True

    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Silo native API is rate limited; retry after {retry_after_seconds} seconds"
        )


def _retry_after(value: str) -> int:
    value = str(value or "").strip()
    if value.isdigit():
        return max(1, int(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(1, math.ceil(date.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return 1


class SiloScanGuardError(RuntimeError):
    def __init__(self, message: str, snapshot: dict, *, retry_after_seconds=None):
        super().__init__(message)
        self.snapshot = copy.deepcopy(snapshot)
        self.retry_after_seconds = retry_after_seconds
        self.retryable = retry_after_seconds is not None


class SiloAdapter(MediaServerAdapter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        host = str(self.config.get("host") or "127.0.0.1")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        self.base_url = f"http://{host}:{int(self.config.get('port') or 8070)}"
        self.api_key = str(
            self.policy.get("api_key") or self.config.get("api_key") or ""
        ).strip()

    def _request(self, method: str, path: str, **kwargs) -> tuple[dict, str]:
        if not self.api_key or any(
            ord(char) < 33 or ord(char) > 126 for char in self.api_key
        ):
            raise RuntimeError(
                "Silo native administrator API key is not configured or is invalid"
            )
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Authorization"] = f"Bearer {self.api_key}"
        deadline = time.monotonic() + _RATE_WAIT_BUDGET
        for attempt in range(_RATE_RETRIES + 1):
            try:
                response = requests.request(
                    method,
                    self.base_url + path,
                    headers=headers,
                    timeout=8,
                    allow_redirects=False,
                    **kwargs,
                )
            except requests.RequestException:
                # An interrupted mutation may already have applied. Never
                # replay transport errors or other HTTP failures automatically.
                raise RuntimeError("Silo native API could not be reached") from None
            if response.status_code != 429:
                break
            delay = _retry_after(response.headers.get("Retry-After"))
            response.close()
            if attempt == _RATE_RETRIES or delay > deadline - time.monotonic():
                raise SiloRateLimitError(delay)
            # Native ratelimit.Middleware rejects 429 before next.ServeHTTP,
            # including these guarded writes: no mutation was admitted.
            time.sleep(delay)
        if not 200 <= response.status_code < 300:
            raise RuntimeError(
                f"Silo native API {method} {path} failed (HTTP {response.status_code})"
            )
        try:
            value = response.json()
        except (ValueError, requests.RequestException):
            raise RuntimeError("Silo native API returned invalid JSON") from None
        if not isinstance(value, dict):
            raise RuntimeError("Silo native API returned an unsupported response")
        return value, str(response.headers.get("ETag") or "")

    def _get(self, path: str, **kwargs) -> dict:
        return self._request("GET", _PREFIX + path, **kwargs)[0]

    def _collection(self, path: str, *, params: dict | None = None) -> list[dict]:
        rows = []
        seen = set()
        query = dict(params or {})
        for _ in range(100):
            value = self._get(path, params=query)
            items = value.get("items")
            if not isinstance(items, list) or not all(
                isinstance(item, dict) for item in items
            ):
                raise RuntimeError("Silo native API returned an invalid collection")
            rows.extend(items)
            page = value.get("page")
            if page is None:
                return rows
            if not isinstance(page, dict) or not isinstance(page.get("has_more"), bool):
                raise RuntimeError("Silo native API returned invalid pagination")
            cursor = page.get("next_cursor")
            if not page["has_more"]:
                if cursor:
                    raise RuntimeError(
                        "Silo native API returned inconsistent pagination"
                    )
                return rows
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise RuntimeError(
                    "Silo native API did not advance its collection cursor"
                )
            seen.add(cursor)
            query["cursor"] = cursor
        raise RuntimeError("Silo native API collection exceeded the bounded page limit")

    def server_identity(self) -> dict:
        identity = self._get("/system/identity")
        identifier = identity.get("server_id")
        if not isinstance(identifier, str) or not identifier:
            raise RuntimeError("Silo did not return its stable server identity")
        info = self._get("/system/info")
        return {
            "name": "Silo",
            "machine_identifier": identifier,
            "version": str(info.get("server_version") or ""),
        }

    def library_paths(self) -> list[dict]:
        rows = self._collection("/libraries")
        result = []
        seen = set()
        for row in rows:
            identifier = str(row.get("id") or "")
            paths = row.get("paths")
            if (
                not _ID.fullmatch(identifier)
                or identifier in seen
                or not isinstance(row.get("name"), str)
                or not isinstance(row.get("type"), str)
                or not isinstance(paths, list)
                or not paths
                or not all(
                    isinstance(path, str)
                    and path.startswith("/")
                    and "\x00" not in path
                    for path in paths
                )
            ):
                raise RuntimeError(
                    "Silo returned invalid or duplicate library identities or paths"
                )
            seen.add(identifier)
            result.append(
                {
                    "id": identifier,
                    "name": row["name"],
                    "type": row["type"],
                    "paths": list(paths),
                }
            )
        return result

    def _scan_rows(self) -> list[dict]:
        result = {}
        for status in ("accepted", "running"):
            for row in self._collection(
                "/admin/autoscan/scans", params={"status": status, "limit": 100}
            ):
                identifier = row.get("id")
                library_id = str(row.get("library_id") or "")
                if (
                    not isinstance(identifier, str)
                    or not identifier
                    or not _ID.fullmatch(library_id)
                    or row.get("status")
                    not in {"accepted", "running", "completed", "failed", "cancelled"}
                ):
                    raise RuntimeError("Silo returned an invalid scan observation")
                if row["status"] in {"accepted", "running"}:
                    result[identifier] = row
        return list(result.values())

    def _autoscan_status(self) -> dict:
        status = self._get("/admin/autoscan/status")
        if not isinstance(status.get("enabled"), bool) or not isinstance(
            status.get("running_polls"), list
        ):
            raise RuntimeError("Silo returned an unsupported autoscan runtime status")
        for field in ("active_scans", "accepted_scans", "running_scans"):
            if (
                not isinstance(status.get(field), int)
                or isinstance(status[field], bool)
                or status[field] < 0
            ):
                raise RuntimeError("Silo did not return complete scan activity")
        return status

    def activity(self) -> dict:
        try:
            sessions = self._collection("/admin/sessions", params={"limit": 100})
            if not all(
                isinstance(row.get("session_id"), str) and row["session_id"]
                for row in sessions
            ):
                raise RuntimeError(
                    "Silo returned an invalid playback session observation"
                )
            scans = self._scan_rows()
            autoscan = self._autoscan_status()
            active_scans = max(
                len(scans),
                autoscan["active_scans"],
                autoscan["accepted_scans"] + autoscan["running_scans"],
            )
            active_sessions = len({row["session_id"] for row in sessions})
            active_polls = len(autoscan["running_polls"])
            busy = bool(active_sessions or active_scans or active_polls)
            return {
                "state": "busy" if busy else "idle",
                "active_sessions": active_sessions,
                "active_scans": active_scans,
                "active_polls": active_polls,
                "reason": "Active playback or native library scan" if busy else None,
            }
        except Exception as error:
            return {
                "state": "unknown",
                "active_sessions": None,
                "active_scans": None,
                "reason": str(error),
            }

    def _prerequisites(self) -> tuple[dict, str]:
        values, etag = self._request("GET", _PREFIX + "/admin/settings/effective")
        if values.get("scanner.empty_trash_after_scan") != "false":
            raise RuntimeError(
                "Silo online scan protection requires native 'Empty trash after scan' disabled and Silo restarted before the outage or migration"
            )
        server_status = self._get("/admin/server/status")
        if server_status.get("restart_required") is not False:
            raise RuntimeError(
                "Restart Silo during a controlled idle window before online scan protection; native runtime settings have an unacknowledged restart"
            )
        if (
            values.get("scanner.realtime_monitoring") not in {"true", "false"}
            or not etag
        ):
            raise RuntimeError(
                "Silo native scanner settings or their revision validator are unavailable"
            )
        desired = self._get("/admin/autoscan/settings")
        runtime = self._autoscan_status()
        if desired.get("enabled") is not False or runtime["enabled"] is not False:
            raise RuntimeError(
                "Disable native Silo Autoscan before guarded storage work; its update API has no concurrency-safe revision guard"
            )
        return values, etag

    def _write_guard(
        self,
        snapshot: dict,
        *,
        read_path: str,
        write_path: str,
        original: dict,
        guarded: dict,
        etag: str,
        body: dict,
    ) -> None:
        if not etag:
            raise RuntimeError(
                "Silo did not supply a revision validator for scan protection"
            )
        record = {
            "read_path": read_path,
            "write_path": write_path,
            "original": original,
            "guarded": guarded,
            "guard_etag": "",
            "kind": "settings" if write_path == "/admin/settings" else "task",
        }
        snapshot["writes"].append(record)
        _, written_etag = self._request(
            "PUT", _PREFIX + write_path, headers={"If-Match": etag}, json=body
        )
        current, read_etag = self._request("GET", _PREFIX + read_path)
        record["guard_etag"] = written_etag or read_etag
        if not record["guard_etag"] or any(
            current.get(key) != value for key, value in guarded.items()
        ):
            raise RuntimeError(
                "Silo did not acknowledge the requested scan protection state"
            )

    def _cancel_and_verify(self, libraries: list[dict], tasks: list[dict]) -> None:
        for task in tasks:
            if task["key"] in _SCAN_TASKS and task.get("state") in {
                "running",
                "cancelling",
            }:
                self._request(
                    "POST", _PREFIX + f"/admin/tasks/{task['key']}/cancel", json={}
                )
        for library in libraries:
            self._request(
                "POST", _PREFIX + "/scan/cancel", json={"library_id": library["id"]}
            )
        for attempt in range(10):
            status = self._autoscan_status()
            running_tasks = [
                self._get(f"/admin/tasks/{task['key']}")
                for task in tasks
                if task["key"] in _SCAN_TASKS
            ]
            if any(
                task.get("state") not in {"idle", "running", "cancelling"}
                for task in running_tasks
            ):
                raise RuntimeError("Silo scan task state could not be confirmed")
            monitoring = self._get("/libraries/realtime-monitoring")
            if (
                not self._scan_rows()
                and not status["active_scans"]
                and not status["accepted_scans"]
                and not status["running_scans"]
                and not status["running_polls"]
                and all(task["state"] == "idle" for task in running_tasks)
                and monitoring.get("server_enabled") is False
            ):
                return
            if attempt < 9:
                time.sleep(0.2)
        raise RuntimeError(
            "Silo did not finish cancelling native scans or acknowledge disabled monitoring"
        )

    def enter_scan_guard(self) -> dict:
        values, etag = self._prerequisites()
        libraries = self.library_paths()
        tasks = self._collection("/admin/tasks", params={"include_hidden": "true"})
        if not any(task.get("key") == "scan_libraries" for task in tasks) or any(
            not isinstance(task.get("key"), str)
            or task.get("state") not in {"idle", "running", "cancelling"}
            for task in tasks
        ):
            raise RuntimeError(
                "Silo native scan task registry is unavailable or unsupported"
            )
        snapshot = {
            "format": 1,
            "writes": [],
            "server_id": self.server_identity()["machine_identifier"],
        }
        try:
            if values["scanner.realtime_monitoring"] == "true":
                self._write_guard(
                    snapshot,
                    read_path="/admin/settings/effective",
                    write_path="/admin/settings",
                    original={"scanner.realtime_monitoring": "true"},
                    guarded={"scanner.realtime_monitoring": "false"},
                    etag=etag,
                    body={"values": {"scanner.realtime_monitoring": "false"}},
                )
            for task in tasks:
                if task["key"] not in _SCAN_TASKS:
                    continue
                path = f"/admin/tasks/{task['key']}/triggers"
                schedule, schedule_etag = self._request("GET", _PREFIX + path)
                triggers = schedule.get("triggers")
                if not isinstance(triggers, list):
                    raise RuntimeError("Silo returned an invalid native scan schedule")
                if triggers:
                    self._write_guard(
                        snapshot,
                        read_path=path,
                        write_path=path,
                        original={"triggers": copy.deepcopy(triggers)},
                        guarded={"triggers": []},
                        etag=schedule_etag,
                        body={"triggers": []},
                    )
            self._cancel_and_verify(libraries, tasks)
            return snapshot
        except Exception as error:
            raise SiloScanGuardError(
                str(error),
                snapshot,
                retry_after_seconds=getattr(error, "retry_after_seconds", None),
            ) from error

    def restore_scan_guard(self, snapshot: dict) -> list[str]:
        if (
            snapshot.get("format") != 1
            or snapshot.get("server_id") != self.server_identity()["machine_identifier"]
        ):
            raise RuntimeError(
                "Silo scan protection snapshot belongs to another server or format"
            )
        restored = []
        for record in reversed(snapshot.get("writes") or []):
            read_path = record.get("read_path")
            write_path = record.get("write_path")
            allowed_tasks = {f"/admin/tasks/{key}/triggers" for key in _SCAN_TASKS}
            if not (
                (
                    read_path == "/admin/settings/effective"
                    and write_path == "/admin/settings"
                )
                or (read_path in allowed_tasks and write_path == read_path)
            ):
                raise RuntimeError(
                    "Silo scan protection snapshot contains an unsupported target"
                )
            original = record.get("original") or {}
            guarded = record.get("guarded") or {}
            if write_path == "/admin/settings":
                valid = (
                    record.get("kind") == "settings"
                    and original == {"scanner.realtime_monitoring": "true"}
                    and guarded == {"scanner.realtime_monitoring": "false"}
                )
            else:
                valid = (
                    record.get("kind") == "task"
                    and set(original) == {"triggers"}
                    and isinstance(original["triggers"], list)
                    and guarded == {"triggers": []}
                )
            if not valid:
                raise RuntimeError(
                    "Silo scan protection snapshot contains unsupported values"
                )
            current, etag = self._request("GET", _PREFIX + read_path)
            if all(current.get(key) == value for key, value in original.items()):
                continue
            if (
                not record.get("guard_etag")
                or etag != record["guard_etag"]
                or any(current.get(key) != value for key, value in guarded.items())
            ):
                raise RuntimeError(
                    "Silo scan settings changed concurrently; review the saved protection snapshot before restoring"
                )
            body = {"values": original} if record["kind"] == "settings" else original
            self._request(
                "PUT", _PREFIX + write_path, headers={"If-Match": etag}, json=body
            )
            restored.append(write_path)
        return restored

    def replace_library_paths(self, libraries: list[dict]) -> list[dict]:
        values, _ = self._prerequisites()
        if values["scanner.realtime_monitoring"] != "false":
            raise RuntimeError(
                "Enter Silo scan protection before changing library roots"
            )
        tasks = self._collection("/admin/tasks", params={"include_hidden": "true"})
        for task in tasks:
            if task.get("key") in _SCAN_TASKS:
                schedule = self._get(f"/admin/tasks/{task['key']}/triggers")
                if schedule.get("triggers") != []:
                    raise RuntimeError(
                        "Enter Silo scan protection before changing library roots"
                    )
        current = {item["id"]: item for item in self.library_paths()}
        desired_ids = set()
        changed = []
        for desired in libraries or []:
            identifier = str(desired.get("id") or "")
            existing = current.get(identifier)
            if (
                identifier in desired_ids
                or existing is None
                or desired.get("name") != existing["name"]
                or (
                    desired.get("type") is not None
                    and desired["type"] != existing["type"]
                )
            ):
                raise RuntimeError(
                    "Silo library identity changed; inventory its exact stable IDs again"
                )
            desired_ids.add(identifier)
            paths = desired.get("paths")
            if (
                not isinstance(paths, list)
                or not paths
                or not all(
                    isinstance(path, str)
                    and path.startswith("/")
                    and "\x00" not in path
                    for path in paths
                )
                or len(set(paths)) != len(paths)
            ):
                raise RuntimeError(
                    "Silo library paths must be a nonempty list of distinct absolute paths"
                )
            if paths == existing["paths"]:
                continue
            self._request(
                "PATCH",
                _PREFIX + f"/libraries/{identifier}",
                json={"paths": list(paths)},
            )
            # Upstream always queues a scan on changed roots. Cancellation
            # bounds this side effect; the API offers no atomic no-scan patch.
            self._cancel_and_verify([existing], [])
            actual = {item["id"]: item for item in self.library_paths()}.get(identifier)
            if (
                not actual
                or actual["paths"] != paths
                or actual["name"] != existing["name"]
            ):
                raise RuntimeError(
                    "Silo did not retain the exact requested library paths"
                )
            changed.append(actual)
        return changed
