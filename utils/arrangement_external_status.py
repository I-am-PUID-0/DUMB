"""Bounded, read-only status polling for registered external Arr services."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import re
import threading
import time

from utils.arrangement_external import FAMILIES, ExternalInputError, resolve_target
from utils.arrangement_http import ApiClient, ApiError

STATUS_CACHE_TTL_SECONDS = 60.0
STATUS_WORKERS = 4
SAFE_VERSION = re.compile(r"\A\d+(?:\.\d+)*(?:[-+][A-Za-z0-9.-]+)?\Z")
HEALTH_ENTRY_LIMIT = 100


class ExternalArrStatusMonitor:
    """Return cached snapshots and probe stale registrations off the request path."""

    def __init__(self, coordinator, *, client_factory=ApiClient, clock=time.time):
        self.coordinator = coordinator
        self.client_factory = client_factory
        self.clock = clock
        self.lock = threading.RLock()
        self.cache = {}
        self.generations = {}
        self.inflight = set()
        self.closed = False
        self.pool = ThreadPoolExecutor(
            max_workers=STATUS_WORKERS, thread_name_prefix="external-arr-status"
        )

    def invalidate(self, stable_id):
        if not isinstance(stable_id, str):
            return
        with self.lock:
            self.cache.pop(stable_id, None)
            self.generations[stable_id] = self.generations.get(stable_id, 0) + 1

    def snapshot(self):
        now = self.clock()
        records = self.coordinator._external_arr_probe_records()
        services = []
        for record in records:
            stable_id = record["id"]
            plan_id = record["plan_id"]
            entry = record.get("entry")
            with self.lock:
                generation = self.generations.get(stable_id, 0)
                cached = self.cache.get(stable_id)
                if cached and (
                    cached.get("plan_id") != plan_id
                    or cached.get("generation") != generation
                ):
                    cached = None
                    self.cache.pop(stable_id, None)
                age = now - cached["checked_at_epoch"] if cached else None
                if age is None:
                    freshness = "unknown"
                    status = "unknown"
                    version = None
                    checked_at = None
                    health = self._unknown_health()
                else:
                    freshness = (
                        "fresh" if 0 <= age < STATUS_CACHE_TTL_SECONDS else "stale"
                    )
                    status = cached["status"]
                    version = cached["version"]
                    checked_at = cached["checked_at"]
                    health = cached.get("health", self._unknown_health())
            if entry is not None and freshness != "fresh":
                self._schedule(stable_id, plan_id, generation, entry)
            services.append(
                {
                    "id": f"external_arr.{stable_id}",
                    "label": self._safe_label(entry, stable_id),
                    "service_key": (
                        entry.get("service_key")
                        if entry and entry.get("service_key") in FAMILIES
                        else "unknown"
                    ),
                    "external": True,
                    "status": status,
                    "version": version,
                    "checked_at": checked_at,
                    "health": health,
                    "freshness": freshness,
                }
            )
        return {"services": services}

    @staticmethod
    def _safe_label(entry, stable_id):
        label = (entry or {}).get("label")
        if not isinstance(label, str) or not label.strip():
            return stable_id
        label = label.strip()
        key = entry.get("api_key")
        url = entry.get("url")
        if (isinstance(key, str) and key and key in label) or (
            isinstance(url, str) and url and url in label
        ):
            return stable_id
        if re.search(r"https?://", label, re.IGNORECASE):
            return stable_id
        return re.sub(r"[\x00-\x1f\x7f]", " ", label)[:120].strip() or stable_id

    def _schedule(self, stable_id, plan_id, generation, entry):
        key = (stable_id, plan_id, generation)
        with self.lock:
            if self.closed or key in self.inflight:
                return
            self.inflight.add(key)
            try:
                future = self.pool.submit(
                    self._probe, stable_id, plan_id, dict(entry), generation
                )
            except RuntimeError:
                self.inflight.discard(key)
                return
        future.add_done_callback(lambda completed: self._complete(key, completed))

    def _probe(self, stable_id, plan_id, entry, generation=0):
        payload = {"arrangement": {"values": {"setup::external_arrs": [entry]}}}
        health = self._unknown_health()
        try:
            target = resolve_target(
                payload,
                f"external_arr.{stable_id}",
                client_factory=self.client_factory,
            )
            version = target["version"]
            if not isinstance(version, str) or not SAFE_VERSION.fullmatch(version):
                version = None
            status = "connected"
            health = self._probe_health(target)
        except ApiError as error:
            status = (
                "unauthorized" if error.status_code in {401, 403} else "unreachable"
            )
            version = None
        except ExternalInputError as error:
            message = str(error)
            status = (
                "identity_mismatch"
                if "identity" in message.lower() or "different arr" in message.lower()
                else "unauthorized" if "api key" in message.lower() else "unreachable"
            )
            version = None
        except (OSError, TypeError, ValueError):
            status, version = "unreachable", None
        checked_at_epoch = self.clock()
        return {
            "plan_id": plan_id,
            "generation": generation,
            "status": status,
            "version": version,
            "checked_at": datetime.fromtimestamp(
                checked_at_epoch, timezone.utc
            ).isoformat(),
            "checked_at_epoch": checked_at_epoch,
            "health": health,
        }

    def _probe_health(self, target):
        checked_at_epoch = self.clock()
        checked_at = datetime.fromtimestamp(checked_at_epoch, timezone.utc).isoformat()
        try:
            response = target["client"].request("GET", target["api_prefix"] + "/health")
            response.raise_for_status()
            payload = response.json()
            return self._summarize_health(payload, checked_at)
        except Exception:
            # Health diagnostics are optional: keep the successful identity probe.
            return self._unknown_health(checked_at)

    @staticmethod
    def _unknown_health(checked_at=None):
        return {
            "status": "unknown",
            "checked_at": checked_at,
            "total": 0,
            "errors": 0,
            "warnings": 0,
            "notices": 0,
            "other": 0,
            "truncated": False,
        }

    @classmethod
    def _summarize_health(cls, payload, checked_at):
        if not isinstance(payload, list):
            return cls._unknown_health(checked_at)

        entries = payload[:HEALTH_ENTRY_LIMIT]
        counts = {"error": 0, "warning": 0, "notice": 0, "other": 0}
        for item in entries:
            if not isinstance(item, dict):
                return cls._unknown_health(checked_at)
            level = item.get("type")
            if not isinstance(level, str):
                level = "other"
            level = level.strip().lower()
            if level not in counts:
                level = "other"
            counts[level] += 1

        total = len(entries)
        return {
            "status": "issues" if total else "healthy",
            "checked_at": checked_at,
            "total": total,
            "errors": counts["error"],
            "warnings": counts["warning"],
            "notices": counts["notice"],
            "other": counts["other"],
            "truncated": len(payload) > HEALTH_ENTRY_LIMIT,
        }

    def _complete(self, key, future):
        stable_id, plan_id, generation = key
        try:
            result = future.result()
            current = self.coordinator._external_arr_reference_is_current(
                stable_id, plan_id
            )
        except Exception:
            result, current = None, False
        with self.lock:
            self.inflight.discard(key)
            if (
                current
                and result is not None
                and not self.closed
                and self.generations.get(stable_id, 0) == generation
            ):
                self.cache[stable_id] = result

    def shutdown(self):
        with self.lock:
            self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)
