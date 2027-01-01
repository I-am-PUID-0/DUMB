"""Demand-driven observations for the controller's registered Radarr/Sonarr apps.

This is an internal source, not an HTTP projection. Only an authenticated,
inspection-authorized caller may trigger a read. No discovery, setup fallback,
periodic worker or advertised capability is installed by importing this module.
"""

from __future__ import annotations

import fcntl
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import count

from utils import external_connection_policy as policy
from utils import external_credentials as custody
from utils.arrangement_http import ApiClient, ApiError
from utils.external_families import ARR_ACTIVITY
from utils.external_metadata import public_connection_label
from utils.external_registry import ExternalRegistry, RegistryUnavailable

_FRESH = 60
_DEADLINE = 30
_WORKERS = 4
_CAPACITY = 32
# Three seconds for DNS plus the transport's minimum one-second request.
_MIN_REQUEST = 4


@dataclass(frozen=True, slots=True)
class Health:
    checked_at: str
    errors: int
    warnings: int
    notices: int
    other: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class Result:
    status: str
    checked_at: str | None = None
    version: str | None = None
    health: Health | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    id: str
    revision: str
    service_key: str
    label: str = field(repr=False)
    freshness: str
    result: Result


@dataclass(slots=True)
class _Job:
    reference: tuple[str, str]
    generation: tuple
    principal: str = field(repr=False)
    deadline: float
    cancelled: bool = False


class _Superseded(Exception):
    """Stop without publishing anything from this lease."""


class _PolicyBusy(BlockingIOError):
    """A writer temporarily holds the policy lock; no data was revalidated."""


def _utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _health(records):
    if not isinstance(records, list):
        return None
    kinds = Counter()
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            return None
        kind = item["type"].casefold()
        kinds[kind if kind in ("error", "warning", "notice") else "other"] += 1
    remaining = 100
    counts = []
    for kind in ("error", "warning", "notice", "other"):
        counts.append(min(remaining, kinds[kind]))
        remaining -= counts[-1]
    return Health(_utc(), *counts, truncated=len(records) > 100)


@contextmanager
def _inventory(principal):
    # Re-read the grant and registry under the same shared lease as the API.
    # Never promote inspection to a management grant or cache an access object.
    with policy.policy_directory() as directory:
        try:
            fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise _PolicyBusy from exc
        _, identity = policy.authorize(directory, principal, write=False)
        rows = ExternalRegistry(policy.ROOT / "registry").list()
        selected = {
            (row.id, row.revision): row
            for row in rows
            if row.service_key in ARR_ACTIVITY
        }
        if len(selected) > _CAPACITY:
            raise RegistryUnavailable("Too many external Arr registrations.")
        yield identity, selected


@contextmanager
def _credential(row):
    # This private lease serves only the two fixed requests below. Inspectors
    # cannot supply a callback, receive a key or use CredentialStore.use().
    with custody._locked(policy.ROOT / "credentials", row.id) as fd:
        _, key = custody._active(fd, row.id, row.revision)
        info = os.stat(custody._RECORD, dir_fd=fd, follow_symlinks=False)
        yield key, (info.st_dev, info.st_ino, info.st_ctime_ns)


class _Source:
    """One queue per controller. Only bounded observations outlive their jobs."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._waiting = OrderedDict()
        self._running = {}
        self._cache = {}
        self._workers = set()
        self._attempts = {}
        self._sequence = count()

    def cancel(self, reference):
        """Called under the exclusive policy lock. Never wait on a network call."""
        with self._lock:
            return self._discard(reference)

    def _discard(self, reference):
        self._waiting.pop(reference, None)
        self._cache.pop(reference, None)
        self._attempts.pop(reference, None)
        active = self._running.get(reference)
        if active is not None:
            active.cancelled = True
            return False
        return True

    def read(self, principal):
        with _inventory(principal) as (identity, rows):
            generations = {}
            for ref, row in rows.items():
                try:
                    with _credential(row) as (_, stamp):
                        generations[ref] = identity, stamp
                except custody.CredentialError:
                    continue
            with self._lock:
                known = (
                    self._cache.keys()
                    | self._waiting.keys()
                    | self._running.keys()
                    | self._attempts.keys()
                )
                for ref in known - generations.keys():
                    self._discard(ref)
                now = self._clock()
                # Expired work is not a new attempt. Refresh its admission on
                # this read rather than waiting for another dashboard cycle.
                for ref, pending in tuple(self._waiting.items()):
                    if pending.deadline - now < _MIN_REQUEST:
                        del self._waiting[ref]
                observations = []
                for ref, row in rows.items():
                    generation = generations.get(ref)
                    if generation is None:
                        freshness, result = "unknown", Result("unavailable")
                    else:
                        freshness, result = self._observe(
                            ref, generation, principal, now
                        )
                    observations.append(
                        Observation(
                            *ref,
                            row.service_key,
                            public_connection_label(row),
                            freshness,
                            result,
                        )
                    )
                # A batch of slow peers may exhaust the deadline before
                # later peers run. Serve never-attempted rows first, then
                # least recently attempted, independent of registry order.
                self._waiting = OrderedDict(
                    sorted(
                        self._waiting.items(),
                        key=lambda item: self._attempts.get(item[0], -1),
                    )
                )
                self._start()
                return tuple(observations)

    def _observe(self, ref, generation, principal, now):
        cached = self._cache.get(ref)
        job = self._waiting.get(ref) or self._running.get(ref)
        if (cached and cached[0] != generation) or (
            job and job.generation != generation
        ):
            self._discard(ref)
            cached = None
        if cached and now - cached[1] < _FRESH:
            return "fresh", cached[2]
        if (
            ref not in self._waiting
            and ref not in self._running
            and len(self._waiting) + len(self._running) < _CAPACITY
        ):
            self._waiting[ref] = _Job(ref, generation, principal, now + _DEADLINE)
        if cached:
            return "stale", cached[2]
        return "unknown", Result("unknown")

    def _start(self):
        # No unbounded executor queue or idle threads. Renew only on demand.
        target = min(_WORKERS, len(self._waiting) + len(self._running))
        while len(self._workers) < target:
            worker = threading.Thread(
                target=self._drain, name="arr-observe", daemon=True
            )
            try:
                worker.start()
            except RuntimeError:
                # Never strand jobs with no thread able to consume them.
                if not self._workers:
                    self._waiting.clear()
                return
            self._workers.add(worker)

    def _drain(self):
        while True:
            with self._lock:
                if not self._waiting:
                    self._workers.remove(threading.current_thread())
                    return
                ref, job = self._waiting.popitem(last=False)
                if job.deadline - self._clock() < _MIN_REQUEST:
                    continue
                self._attempts[ref] = next(self._sequence)
                self._running[ref] = job
            try:
                self._refresh(job)
            except _PolicyBusy:
                # Keep only the previous observation, with its original age.
                # The next read must reauthorize and verify its generation
                # before returning it stale and scheduling a new attempt.
                pass
            except Exception:
                # Fail closed on lost authority, changed inputs or unexpected
                # failures. Never log transport errors or raw upstream content.
                with self._lock:
                    self._cache.pop(ref, None)
            finally:
                with self._lock:
                    self._running.pop(ref)

    def _check(self, job):
        with self._lock:
            if job.cancelled or self._clock() >= job.deadline:
                raise _Superseded

    def _lease(self, stack, job, identity, rows):
        self._check(job)
        row = rows.get(job.reference)
        if row is None or identity != job.generation[0]:
            raise _Superseded
        key, stamp = stack.enter_context(_credential(row))
        if stamp != job.generation[1]:
            raise _Superseded
        return row, key

    def _request(self, job, resource):
        with ExitStack() as stack:
            with _inventory(job.principal) as (identity, rows):
                row, key = self._lease(stack, job, identity, rows)
            # Drop the global policy lock before I/O. This registration's
            # credential remains leased until the request is fully finished,
            # so a concurrent edit or disconnect cannot falsely report success.
            self._check(job)
            # The pinned transport budgets up to three seconds for DNS before
            # its own request timer. Do not start a request that cannot fit.
            remaining = job.deadline - self._clock() - 3
            if remaining < 1:
                if resource == "health":
                    return None
                raise _Superseded
            client = ApiClient(
                row.url,
                headers={"X-Api-Key": key},
                managed=False,
                allow_private=row.allow_private,
                verify_tls=row.verify_tls,
                timeout=min(5, remaining),
            )
            response = client.get(
                "/api/v3/" + resource, response_limit=256 * 1024, json_node_limit=10000
            )
            if response.status_code != 200:
                raise ApiError(status_code=response.status_code)
            data = response.json()
            if resource == "health":
                return _health(data)
            if not isinstance(data, dict) or not isinstance(data.get("appName"), str):
                return None
            version = data.get("version")
            if (
                data["appName"].lower() != row.service_key
                or not isinstance(version, str)
                or not re.fullmatch(r"[1-9][0-9]{0,3}(?:\.[0-9]{1,10}){1,3}", version)
                or key in version
            ):
                return None
            return version

    def _refresh(self, job):
        self._check(job)
        version = health = None
        try:
            version = self._request(job, "system/status")
        except ApiError as exc:
            status = "unauthorized" if exc.status_code in (401, 403) else "unreachable"
        except ValueError:
            status = "unreachable"
        else:
            status = "connected" if version is not None else "identity_mismatch"

        # The observation is as old as the identity check, not the later
        # diagnostics response or the time at which it enters the cache.
        sampled, checked = self._clock(), _utc()
        if version is not None:
            try:
                health = self._request(job, "health")
            except (ApiError, ValueError):
                pass
        result = Result(status, checked, version, health)

        # Do not publish a result if the grant, revision or active credential
        # changed between calls. Hold both local leases through cache insertion.
        with _inventory(job.principal) as (identity, rows), ExitStack() as stack:
            self._lease(stack, job, identity, rows)
            with self._lock:
                now = self._clock()
                if not job.cancelled and now < job.deadline:
                    self._cache[job.reference] = job.generation, sampled, result


_controller_lock = threading.Lock()
_controller = None


def observations(access: custody.ExternalAccess, principal: str):
    """The caller supplies the current authenticated session's qualified principal."""
    global _controller
    access.require_inspect()
    with _controller_lock:
        if _controller is None:
            _controller = _Source()
        source = _controller
    return source.read(principal)


def cancel_refresh(service_id, revision):
    """Cancel queued work and reject a mutation until any active probe drains."""
    with _controller_lock:
        return _controller is None or _controller.cancel((service_id, revision))
