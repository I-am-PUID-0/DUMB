"""One local, observation-only monitor per controller; independent of dashboard viewers."""

from collections import deque
from contextlib import contextmanager
import json
import os
from threading import Event, Lock, RLock, Thread
import time

from utils import security_probe_context, security_registration, security_storage
from utils.security_audit import audit_row
from utils import security_socket_health
from uuid import uuid4
from utils.security_bursts import burst_events
from utils.security_evidence import annotate_findings
from utils.security_history import History, StorageChanged
from utils.security_lxc import GuestScopeLost, lxc_guest_available
from utils.security_policy import PRESETS, Policy, RANK, SECTIONS

# Imported at controller bootstrap, before managed children inherit os.environ.
_SENSOR_TOKEN = os.environ.pop("DUMB_SECURITY_SENSOR_TOKEN", "")


def sensor_token():
    value = _SENSOR_TOKEN
    return (
        value
        if 32 <= len(value) <= 512
        and value.isascii()
        and value.isprintable()
        and not any(c.isspace() for c in value)
        else ""
    )


def _inputs(policy, listeners_only):
    from utils.config_loader import CONFIG_MANAGER
    from utils.dependencies import get_api_state, get_process_handler

    updates = get_api_state().get_update_statuses()
    now = time.time()
    active = {
        u["process_name"]
        for u in updates
        if u.get("process_name")
        and (
            u.get("status") in {"updating", "updated"}
            and 0 <= now - (u.get("applied_at") or u.get("checked_at") or 0) < 300
        )
    }
    versions = {
        u["process_name"]: u["current_version"]
        for u in updates
        if u.get("process_name") and u.get("current_version")
    }
    config = dict(
        CONFIG_MANAGER.config,
        _versions=versions,
        _controller_config_path=CONFIG_MANAGER.file_path,
        _auth_enabled=True,
        _updating=active,
        _listeners_only=listeners_only,
        _integrity_expanded=policy.expanded,
        _lxc_guest=policy.lxc_guest,
    )
    return config, get_process_handler().processes.copy()


def _auth_enabled():
    from utils.auth_config import (
        AUTH_CONFIG_PATH_ENV,
        DEFAULT_AUTH_CONFIG_PATH,
        UserConfig,
    )
    from utils.controller_storage import check_auth_storage
    from utils.managed_config_files import read_config

    # AuthConfigManager initializes missing files. Observers must never do so.
    path = os.environ.get(AUTH_CONFIG_PATH_ENV) or DEFAULT_AUTH_CONFIG_PATH
    try:
        check_auth_storage(path)
        raw = read_config(path)
        return len(raw) <= 1024 * 1024 and UserConfig.model_validate_json(raw).enabled
    except (OSError, ValueError):
        return False


def _notify(severity):
    from utils.notifications import notify_event

    notify_event(
        "security.finding",
        "critical" if severity == "critical" else "warning",
        "DUMB security finding",
        f"Review {severity} severity activity in Security.",
        metadata={"condition_key": severity},
    )


@contextmanager
def _admission():
    from utils.installation_backup import installation_persistence_work

    with installation_persistence_work("Security monitoring") as admitted:
        if not admitted:
            raise BlockingIOError("Persistence paused")
        yield


class SensorDisabled(Exception):
    """Ingestion policy is closed, distinct from a storage access error."""


class Monitor:
    def __init__(
        self,
        root,
        *,
        collector=None,
        inputs=_inputs,
        auth=_auth_enabled,
        notify=_notify,
        admission=_admission,
    ):
        if collector is None:
            from utils.security_collectors import Collector

            collector = Collector()
        self.collector = collector
        self.store = History(root)
        self.inputs = inputs
        self.auth = auth
        self.notify = notify
        self.admission = admission
        self.policy = Policy()
        self.installation_id = None
        self.lock = RLock()
        self.scan_lock = Lock()
        self.watch_guest = False
        self.wake = Event()
        self.stop = Event()
        self.worker = None
        self.reference = {}
        self.inventory = {}
        self.samples = {}
        self.socket_health = None
        self.guest_active = False
        self.coverage = {}
        self.due = {}
        self.record_ids = {}
        self.registrations = {}
        self.retirement_pending = False
        self.queue = deque(maxlen=512)
        self.failures = deque(maxlen=5)
        self.rate = deque(maxlen=120)
        self.suspended = False
        self.generation = 0
        self.pruned_at = 0
        self.last_network_commit = None
        self.next_manual_scan = 0
        self.next_watch_check = 0
        self.integrity_retry = 0
        self.watch_pending = False
        self.health = dict(
            state="disabled",
            last_scan=0,
            duration_ms=0,
            dropped=0,
            errors=0,
            size_bytes=0,
            sensor_last_seen=0,
            skipped=0,
            interval_multiplier=1,
            collection_ms=None,
            storage_ms=None,
            network_gap_seconds=None,
            cpu_ms=0,
        )
        self.loaded = False

    def start(self):
        with self.lock, self.admission():
            self.policy, self.installation_id = self.store.load()
            if self.installation_id:
                with self.store.transaction() as db:
                    self._expire(db, int(time.time()), True)
                    self.reference = {
                        key: json.loads(value)
                        for key, value in db.execute(
                            "SELECT key,value FROM metadata WHERE key IN ('integrity','accounts')"
                        )
                    }
                    self._retire_observations(db)
            self._schedule()
            self.loaded = True

    def _schedule(self):
        self.health["state"] = "starting" if self.policy.enabled else "disabled"
        if self.policy.enabled and not self.worker:
            self.worker = Thread(target=self._run, name="security-monitor", daemon=True)
            self.worker.start()
        self.wake.set()

    @property
    def auditing(self):
        return (
            self.policy.enabled
            and self.policy.audit
            and not self.suspended
            and not self.stop.is_set()
        )

    def enqueue(self, row):
        with self.lock:
            if self.auditing:
                # Reserve queue capacity for authenticated actions.
                unverified = (
                    row.get("provider") == "unknown"
                    and row.get("outcome") == "rejected"
                )
                if len(self.queue) == self.queue.maxlen or (
                    unverified and len(self.queue) >= 128
                ):
                    self.health["dropped"] += 1
                else:
                    self.queue.append((int(time.time()), row))
                    self.wake.set()

    def _drain(self):
        """Commit rows accepted before suspension or shutdown, never resume collection."""
        if not self.queue and not self.retirement_pending:
            return
        with self.admission(), self.store.transaction() as db:
            # Suspended workers do not tick. Retry this with the audit drain
            # on every wake, even when the policy does not collect audit rows.
            if self.retirement_pending:
                self._retire_observations(db)
            failures = self._flush(
                db, set(), self.policy.model_copy(update={"notify": "off"})
            )
            self.store.prune(db, self.policy, int(time.time()))
        self.retirement_pending = False
        self._committed(failures)

    def close(self):
        with self.lock:
            self.stop.set()
            try:
                self._drain()
            except Exception:
                self.health["dropped"] += len(self.queue)
                self.health["errors"] += 1
        self.wake.set()
        worker = self.worker
        if worker:
            worker.join(timeout=3)
        if not self.worker:
            self.collector.close()

    def _expire(self, db, now, force=False, *, scan_start=None):
        if force or not 0 <= now - self.pruned_at < 60:
            self.store.prune(db, self.policy, now, scan_start)
            self.pruned_at = now

    @staticmethod
    def _retire_observations(db):
        db.execute("UPDATE records SET status='last observed' WHERE status='observed'")

    def _set_scope(self, guest):
        # Drop the old view immediately, even during a backup hold. Don't
        # admit new observations until the old ones have been retired on disk.
        if guest != self.guest_active:
            self._clear(retire=True)
            self.guest_active = guest
            if not guest:
                self.wake.set()
        if self.watch_guest != guest:
            # Never wait for ongoing collection under the state lock. A
            # busy collector must be reset before the next scheduled sample,
            # even when the boundary recovers in the meantime.
            if self.scan_lock.acquire(blocking=False):
                try:
                    self.collector.close()
                    self.watch_guest = guest
                finally:
                    self.scan_lock.release()
            else:
                self.watch_guest = None
        if self.retirement_pending:
            with self.admission(), self.store.transaction() as db:
                self._retire_observations(db)
            self.retirement_pending = False

    def _clear(self, *, retire=False):
        if retire and self.record_ids:
            self.retirement_pending = True
        self.generation += 1
        self.integrity_retry = 0
        self.watch_pending = False
        self.guest_active = False
        self.inventory.clear()
        self.samples.clear()
        self.socket_health = None
        self.record_ids.clear()
        self.registrations.clear()
        self.coverage.clear()
        self.failures.clear()
        self.due.clear()
        self.last_network_commit = None
        self.health.update(
            collection_ms=None, storage_ms=None, network_gap_seconds=None
        )
        self.health["last_scan"] = 0
        self.health["sensor_last_seen"] = 0

    def _check_snapshot(self, expected_installation_id, expected_revision=None):
        if expected_installation_id is not None and expected_installation_id != (
            self.installation_id or ""
        ):
            raise StorageChanged
        if expected_revision is not None and expected_revision != self.store.revision:
            raise StorageChanged

    def configure(
        self, policy, actor, *, expected_installation_id=None, expected_revision=None
    ):
        notices = set()
        with self.lock, self.admission():
            self._check_snapshot(expected_installation_id, expected_revision)
            if policy.lxc_guest and not lxc_guest_available():
                raise ValueError("The dedicated LXC boundary is unavailable")
            with self.store.transaction() as db:
                revision = str(uuid4())
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES('revision',?)", (revision,)
                )
                previous = self.policy
                failures = self._flush(
                    db,
                    notices,
                    previous.model_copy(
                        update={"notify": policy.notify if policy.enabled else "off"}
                    ),
                )
                # Switching off collection must not retroactively erase history.
                if not policy.enabled:
                    policy = policy.model_copy(
                        update={
                            k: getattr(previous, k)
                            for k in (
                                "history_days",
                                "audit_days",
                                "findings_days",
                                "max_mb",
                            )
                        }
                    )
                self.store.save_policy(db, policy, revision)
                installation_id = db.execute(
                    "SELECT value FROM metadata WHERE key='installation_id'"
                ).fetchone()[0]
                self._retire_observations(db)
                if policy.audit or previous.audit:
                    self.store.add(
                        db,
                        "audit",
                        audit_row(
                            "security_policy",
                            "changed",
                            actor=actor,
                            provider="unknown",
                            source="API",
                            fields=[
                                k
                                for k in policy.model_dump()
                                if getattr(previous, k) != getattr(policy, k)
                            ],
                        ),
                        int(time.time()),
                    )
                self.store.prune(db, policy, int(time.time()))
            self._committed(failures)
            self.installation_id = installation_id
            self.store.identity = installation_id
            self.store.revision = revision
            self.policy = policy
            self.retirement_pending = False
            self._clear()
            self.loaded = True
            self._schedule()
            generation = self.generation
        self._dispatch(notices, generation)
        return policy

    def record_suspension(self, row):
        # Record the authenticated disabling request even if the scheduler
        # has already noticed that authentication is now off.
        with self.lock:
            if not self.policy.enabled or not self.policy.audit:
                return
            # Queue before writing, even when ordinary capture is already off.
            # On a transient lock/backup hold, _drain retries on the next wake.
            if len(self.queue) == self.queue.maxlen:
                self.queue.popleft()
                self.health["dropped"] += 1
            self.queue.append((int(time.time()), row))
            try:
                self._drain()
            except Exception:
                self.health["errors"] += 1
                self.wake.set()

    def _poll_delay(self):
        """Wake for the next scheduled collector, without replaying missed ticks."""
        with self.lock:
            normal = 2 * self.health["interval_multiplier"]
            now = time.monotonic()
            # Deadlines are based on the *start* of the scan. Sleeping a full
            # poll after a slow commit would add its duration to every interval.
            # Do not spin on overdue or hour-gated collectors.
            return min((normal, *(at - now for at in self.due.values() if at > now)))

    def _run(self):
        try:
            while True:
                self.wake.clear()
                with self.lock:
                    if not self.policy.enabled or self.stop.is_set():
                        self.collector.close()
                        self.worker = None
                        return
                delay = None
                try:
                    if not self.auth():
                        with self.lock:
                            if not self.suspended:
                                self.suspended = True
                                self._clear(retire=True)
                                self.collector.close()
                            self._drain()
                            self.health["state"] = "suspended"
                    else:
                        self.suspended = False
                        self.tick()
                        delay = self._poll_delay()
                except BlockingIOError:
                    self.health["skipped"] += 1
                    self.health["state"] = "paused"
                except Exception:
                    # No raw exception strings: paths, endpoints and request data
                    # must not escape through controller logs.
                    self.health["errors"] += 1
                    self.health["state"] = "degraded"
                    self.health["interval_multiplier"] = min(
                        8, 2 * self.health["interval_multiplier"]
                    )
                self.wake.wait(
                    delay
                    if delay is not None
                    else 2 * self.health["interval_multiplier"]
                )
        finally:
            if self.stop.is_set():
                self.collector.close()

    @contextmanager
    def _scan(self, generation, *, manual=False):
        if not self.scan_lock.acquire(blocking=not manual):
            raise BlockingIOError
        try:
            with self.lock:
                if generation != self.generation:
                    raise BlockingIOError
            yield
        except GuestScopeLost:
            # Invalidate before another scan can commit a recovered sample.
            # _set_scope never waits for the collector while holding state.
            with self.lock:
                if generation == self.generation:
                    self._set_scope(False)
            raise
        finally:
            self.scan_lock.release()

    def tick(self):
        started = time.monotonic()
        cpu = time.thread_time()
        with self.lock:
            policy = self.policy
            if not policy.enabled:
                return
            guest = policy.lxc_guest and lxc_guest_available()
            self._set_scope(guest)
            if self.watch_guest is None:
                raise BlockingIOError
            generation = self.generation
            due = {
                s
                for s in SECTIONS
                if policy.interval(s) and self.due.get(s, 0) <= started
            }
            # Only complete, committed account polls and successfully inspected
            # targets can serve as evidence of change, including at cold start.
            network_sample = self.samples.get("network")
            previous = {
                **self.inventory,
                "accounts": [],
                "integrity": [],
                **self.reference,
            }
        with self._scan(generation):
            collection_started = time.monotonic()
            if not policy.integrity_sec:
                self.collector.close()
            else:
                if policy.integrity_hour not in {-1, time.gmtime().tm_hour}:
                    due.discard("integrity")
                if started >= self.next_watch_check:
                    self.next_watch_check = started + max(
                        2, min(10, policy.processes_sec or 5)
                    )
                    if self.collector.files_changed():
                        self.watch_pending = True
                if self.watch_pending:
                    due.add("integrity")
                if self.integrity_retry and started < self.integrity_retry:
                    due.discard("integrity")
            if policy.profile == "minimal" and "processes" in due:
                due.add("network")
            result = {}
            bursts = []
            if due:
                config, managed = self.inputs(policy, policy.profile == "minimal")
                config["_lxc_guest"] = guest
                result = self.collector.collect(due, config, managed, previous)
                # A missing socket in a partial baseline is not evidence of
                # an idle service. Re-establish coverage before measuring growth.
                if (
                    "network" in due
                    and policy.network_sec
                    and result.get("network")
                    and network_sample
                    and network_sample[2]
                ):
                    # Collection can outlive consent. Admit enrichment against
                    # the current revision, not the one at the start of the poll.
                    # No resolver work runs under the monitor or database lock.
                    with self.lock:
                        if (
                            self.stop.is_set()
                            or generation != self.generation
                            or not self.auth()
                        ):
                            return
                        if guest and not lxc_guest_available():
                            self._set_scope(False)
                            return
                        resolve = (
                            self.policy.provider_dns
                            and time.monotonic() < network_sample[1]
                        )

                    def dns_permitted():
                        # A previous reader or settings inspection may have
                        # taken time. Admit each new DNS-capable reader separately.
                        with self.lock:
                            return (
                                generation == self.generation
                                and self.policy.enabled
                                and self.policy.provider_dns
                                and not self.stop.is_set()
                                and not self.suspended
                                and self.auth()
                                and (not guest or lxc_guest_available())
                                and time.monotonic() < network_sample[1]
                            )

                    bursts = burst_events(
                        {
                            **config,
                            "_security_provider_dns": resolve,
                            "_dns_permitted": dns_permitted,
                        },
                        previous.get("network", []),
                        result["network"],
                        result.get("_complete", {}).get("network", False),
                    )
        collection_finished = time.monotonic()
        now = int(time.time())
        if not due and not self.queue and 0 <= now - self.pruned_at < 60:
            return
        notices = set()
        with self.lock:
            if self.stop.is_set() or generation != self.generation or not self.auth():
                return
            if guest and not lxc_guest_available():
                self._set_scope(False)
                return
            storage_started = time.monotonic()
            with self.admission(), self.store.transaction() as db:
                scan_start = self.store.record_sequence(db) if due else None
                ids = self.record_ids.copy()
                coverage = result.pop("coverage", {})
                complete = result.pop("_complete", {})
                references = {}
                operational = self.socket_health
                if "network" in due:
                    # Keep a short grace period for late wakeups, but never
                    # count an overdue interval as observed time.
                    prior = (
                        self.socket_health
                        if network_sample and started < network_sample[1] + 2
                        else None
                    )
                    operational = None
                    if policy.network_sec and "network" in result:
                        operational = security_socket_health.sample(
                            prior,
                            result["network"],
                            started,
                            complete=complete.get("network") is True,
                            timely=bool(network_sample and started < network_sample[1]),
                        )
                        if policy.history_days:
                            for event in security_socket_health.onsets(
                                operational, prior
                            ):
                                self.store.add(db, "network", event, now)
                for section, rows in result.items():
                    if section in due:
                        if section == "integrity" and not rows:
                            # Unavailable mount scope is not evidence of removal.
                            # Preserve live record links for a successful retry.
                            continue
                        self._observations(db, section, rows, ids, now, notices)
                        if (
                            section == "accounts"
                            and coverage.get(section) != "Available"
                        ):
                            # Current evidence is still visible, but a partial read
                            # must not erase the last complete comparison set.
                            continue
                        if section in {"integrity", "accounts"} and rows:
                            # Retain original hashes across restarts, settings edits,
                            # temporary service stops and behavioral baseline resets.
                            if section == "integrity":
                                by_key = {
                                    r["key"]: r for r in self.reference.get(section, [])
                                }
                                by_key.update(
                                    {
                                        r["key"]: r
                                        for r in rows
                                        if r.get("state") != "unavailable"
                                    }
                                )
                                rows = list(by_key.values())[-512:]
                            references[section] = rows
                            if rows != self.reference.get(section):
                                db.execute(
                                    "INSERT OR REPLACE INTO metadata VALUES(?,?)",
                                    (section, json.dumps(rows)),
                                )
                if (
                    "network" in due
                    and policy.network_sec
                    and complete.get("network")
                    and network_sample
                ):
                    security_probe_context.reconcile(
                        db,
                        self.inventory.get("network", ()),
                        result.get("network", ()),
                        network_sample,
                        now,
                        time.monotonic(),
                    )
                if "network" in due and "processes" in due:
                    security_registration.match_socket(
                        db,
                        self.inventory,
                        self.samples,
                        result,
                        complete,
                        config,
                        managed,
                        now,
                        started,
                    )
                registrations = self.registrations
                if "network" in due and registrations:
                    registrations = security_registration.network_tick(
                        registrations,
                        self.inventory.get("network", ()),
                        result.get("network", ()),
                        complete.get("network", False),
                        now,
                        started,
                    )
                if "processes" in due:
                    registrations = security_registration.reconcile(
                        db,
                        registrations,
                        result,
                        complete,
                        config,
                        managed,
                        now,
                        started,
                    )
                for event in bursts:
                    if event["rule"] == "provider-pool":
                        if policy.history_days:
                            self.store.add(db, "network", event, now)
                    else:
                        self._flag(db, event, now, notices)
                failures = self._flush(db, notices, policy)
                if policy.history_days and "network" in result and policy.network_sec:
                    security_storage.compact(db, now)
                if policy.history_days:
                    security_storage.sample_usage(db, self.store.size(db), now)
                self._expire(
                    db, now, bool(result) or bool(self.queue), scan_start=scan_start
                )
            committed = time.monotonic()
            if "network" in due and "network" in result and policy.network_sec:
                previous_commit = self.last_network_commit
                self.health["network_gap_seconds"] = (
                    round(committed - previous_commit, 3)
                    if previous_commit is not None and committed > previous_commit
                    else None
                )
                self.last_network_commit = committed
            self._committed(failures)
            self.socket_health = operational
            if result.get("integrity"):
                self.collector.committed()
                self.watch_pending = False
                self.integrity_retry = 0
            elif "integrity" in due:
                self.watch_pending = True
                self.integrity_retry = time.monotonic() + 60
                self.health["skipped"] += 1
            self.reference.update(references)
            self.record_ids = ids
            self.registrations = registrations
            self.inventory.update(result)
            self.coverage.update(coverage)
            if policy.lxc_guest and not guest:
                self.coverage["scope"] = (
                    "Guest boundary unavailable: controller descendants only"
                )
            elapsed = time.monotonic() - started
            multiplier = self.health["interval_multiplier"]
            if due:
                minimum = min(
                    (policy.interval(s) for s in due if policy.interval(s)), default=30
                )
                if elapsed > minimum * 0.5:
                    multiplier = min(8, multiplier * 2)
                    self.health["skipped"] += 1
                elif elapsed < minimum * 0.2:
                    multiplier = max(1, multiplier // 2)
                for s in due:
                    interval = policy.interval(s)
                    if s == "network" and policy.profile == "minimal":
                        interval = policy.processes_sec
                    self.due[s] = started + interval * multiplier
                    # Allow one worker wake for scheduler jitter. Only promote
                    # a supplied section after its storage transaction commits.
                    if s in result:
                        self.samples[s] = (
                            now,
                            self.due[s] + 2 * multiplier,
                            complete.get(s, coverage.get(s) == "Available"),
                        )
                    else:
                        self.samples.pop(s, None)
                self.health.update(
                    last_scan=now,
                    duration_ms=round(1000 * elapsed, 2),
                    cpu_ms=round(1000 * (time.thread_time() - cpu), 2),
                    interval_multiplier=multiplier,
                    collection_ms=round(
                        1000 * (collection_finished - collection_started), 2
                    ),
                    storage_ms=round(1000 * (committed - storage_started), 2),
                )
            self.health["state"] = (
                "degraded"
                if self.integrity_retry
                else ("monitoring" if multiplier == 1 else "backoff")
            )
        self._dispatch(notices, generation)

    def _dispatch(self, notices, generation):
        if (
            notices
            and generation == self.generation
            and self.policy.enabled
            and self.auth()
        ):
            self.notify(max(notices, key=RANK.get))

    def _committed(self, failures):
        self.queue.clear()
        self.failures = failures

    def _flush(self, db, notices, policy):
        # Called under self.lock. Keep both the queue and detection window
        # unchanged until commit, including on a disk-full rollback.
        failures = self.failures.copy()
        for stamp, accepted in self.queue:
            row = accepted.copy()
            if (
                row["operation"] in {"login", "exchange_oidc_code", "oidc_callback"}
                and row["outcome"] == "rejected"
            ):
                failures.append(stamp)
                if len(failures) == 5 and 0 <= stamp - failures[0] <= 300:
                    row.update(
                        severity="high",
                        rule="repeated-signin-failure",
                        evidence_key="authentication",
                        remediation="Review sign-in sources and verify the configured identity provider.",
                    )
                    notification = self.store.finding(db, row, policy, stamp)
                    if notification:
                        notices.add(notification)
            self.store.audit(db, row, stamp)
        return failures

    def _flag(self, db, row, now, notices):
        notification = self.store.finding(db, row, self.policy, now)
        if notification:
            notices.add(notification)

    def _observations(self, db, section, rows, ids, now, notices):
        previous = self.inventory.get(section, [])
        if section == "integrity" and not previous:
            previous = self.reference.get(section, [])
        old = {r["key"]: r for r in previous}
        seen = {}

        def subject(row):
            return row["service"], row.get("guest_process")

        previous_binds = {
            (subject(r), r.get("protocol"), r.get("port"))
            for r in old.values()
            if r.get("direction") == "listener"
            and r.get("endpoint") in {"127.0.0.1", "::1"}
        }
        for row in rows:
            key = row["key"]
            service = row["service"]
            prior = old.get(key)
            identity = None
            if section == "network" and row.get("scope") == "public":
                identity = [
                    section,
                    service,
                    row.get("protocol"),
                    row["endpoint"],
                    row.get("direction"),
                ]
            elif section == "processes":
                identity = [section, service, row.get("image_id"), row.get("user")]
            if identity and "guest_process" in row:
                identity.append(row["guest_process"])
            if self.policy.history_days:
                if self.policy.baseline and identity:
                    novel = self.store.learn(db, json.dumps(identity), row, now)
                    if novel and self.inventory.get(section) and not row.get("rule"):
                        event = {
                            **row,
                            "rule": "first-seen-" + section,
                            "severity": "low",
                            "summary": "New to this installation: " + row["summary"],
                            "remediation": "Compare with configured integrations and recent updates. First seen does not mean unsafe.",
                        }
                        self._flag(db, event, now, notices)
                        self.store.add(db, section, event, now, "first seen")
                previous_id = self.record_ids.get(section, {}).get(key)
                if prior != row and previous_id:
                    db.execute(
                        "UPDATE records SET status='changed' WHERE id=?", (previous_id,)
                    )
                    previous_id = None
                seen[key] = self.store.observe(db, section, row, now, previous_id)
            if row.get("rule"):
                evidence = {**row, "evidence_section": section, "evidence_key": key}
                self._flag(db, evidence, now, notices)
                if (
                    section == "integrity"
                    and row["rule"] == "controller-package-mismatch"
                    and row.get("baseline_changed") is True
                ):
                    # One observation, two comparisons. Neither rule's exception
                    # or review state may swallow the other rule's warning.
                    self._flag(
                        db,
                        {
                            **evidence,
                            "rule": "executable-integrity",
                            "severity": "high",
                            "context": "Controller file differs from both the saved baseline and the local Docker image manifest.",
                            "remediation": "Verify the saved baseline and expected controller release independently.",
                        },
                        now,
                        notices,
                    )
            if (
                section == "network"
                and prior is None
                and (subject(row), row.get("protocol"), row.get("port"))
                in previous_binds
                and row.get("endpoint") in {"0.0.0.0", "::"}
                and row["direction"] == "listener"
            ):
                self._flag(
                    db,
                    {
                        **row,
                        "severity": "high",
                        "rule": "listener-widened",
                        "summary": "Listener changed from loopback to wildcard",
                        "remediation": "Check the service bind address and network access rules.",
                    },
                    now,
                    notices,
                )
        ended = [
            (value,)
            for key, value in self.record_ids.get(section, {}).items()
            if key not in seen
        ]
        db.executemany("UPDATE records SET status='last observed' WHERE id=?", ended)
        ids[section] = seen

    def _annotate_findings(self, rows):
        live = (
            self.policy.enabled
            and not self.suspended
            and not self.stop.is_set()
            and self.health["state"] in {"monitoring", "backoff", "degraded"}
        )
        annotate_findings(
            rows,
            self.samples if live else {},
            self.inventory,
            guest=self.guest_active,
            listeners_only=self.policy.profile == "minimal",
            now=time.monotonic(),
        )

    def _current_socket_health(self, now):
        network = self.samples.get("network")
        if (
            self.policy.enabled
            and self.policy.network_sec
            and not self.suspended
            and not self.stop.is_set()
            and network
            and now < network[1]
        ):
            return self.socket_health
        return None

    def overview(self):
        with self.lock:
            available = lxc_guest_available()
            expired = self.guest_active and not available
            if expired:
                self._set_scope(False)
            health = dict(self.health)
            counts = dict.fromkeys(RANK, 0)
            findings = []
            baseline = {"since": 0, "count": 0}
            if self.installation_id:
                with self.admission(), self.store.transaction() as db:
                    self._expire(db, int(time.time()))
                    health["size_bytes"] = self.store.size(db)
                    health["storage"] = security_storage.storage(
                        db, self.policy, health["size_bytes"], int(time.time())
                    )
                    counts.update(
                        dict(
                            db.execute(
                                "SELECT severity,count(*) FROM records WHERE section='findings' AND status!='resolved' GROUP BY severity"
                            )
                        )
                    )
                    findings = [
                        self.store.row(r)
                        for r in db.execute(
                            "SELECT * FROM records WHERE section='findings' AND status!='resolved' ORDER BY last_seen DESC,id DESC LIMIT 1000"
                        )
                    ]
                    baseline = dict(
                        db.execute(
                            "SELECT coalesce(min(first_seen),0) AS since,count(*) AS count FROM records WHERE section='baseline'"
                        ).fetchone()
                    )
            # Separate unresolved review totals from the condition now. Bound
            # both the classification work and the rows sent to older clients.
            self._annotate_findings(findings)
            total = sum(counts.values())
            evidence = dict(current=0, historical=0, event=0, unknown=0)
            current = []
            for row in findings:
                state = row["observation_state"]
                evidence[state] += 1
                if state == "current":
                    current.append(row)
            current.sort(key=lambda row: -RANK.get(row["severity"], 0))
            evidence.update(
                total=total, assessed=len(findings), truncated=total > len(findings)
            )
            health["evicted"] = self.store.evicted
            health["storage_sync_pending"] = self.store.sync_pending
            if self.store.sync_pending:
                health["state"] = "degraded"
            health["backlog"] = len(self.queue)
            if self.policy.sensors:
                last = health["sensor_last_seen"]
                health["sensor_state"] = (
                    "current"
                    if last and 0 <= time.time() - last < 300
                    else "stale or offline"
                )
            return dict(
                settings=self.policy.model_dump(),
                lxc_guest_available=available,
                presets={k: v.model_dump() for k, v in PRESETS.items()},
                health=health,
                operational=security_socket_health.report(
                    self._current_socket_health(time.monotonic())
                    if health["state"] in {"monitoring", "backoff", "degraded"}
                    else None
                ),
                counts=counts,
                coverage=(
                    {"scope": "Guest boundary unavailable; refreshing controller scope"}
                    if expired
                    else dict(self.coverage)
                ),
                inventory={} if expired else dict(self.inventory),
                findings=findings[:50],
                current_findings=current[:50],
                evidence_counts=evidence,
                baseline=baseline,
                installation_id=self.installation_id or "",
                revision=self.store.revision,
                sensor_configured=bool(sensor_token()),
            )

    def history(self, **filters):
        with self.lock:
            if not self.installation_id:
                return {"items": [], "total": 0}
            # A read can be admitted after a backup hold but before the
            # next worker tick. Never report invalidated rows as current.
            if self.retirement_pending or (
                self.guest_active and not lxc_guest_available()
            ):
                self._set_scope(False)
            with self.admission(), self.store.transaction() as db:
                self._expire(db, int(time.time()))
                page = self.store.search(db, **filters)
            self._annotate_findings(page["items"])
            return page

    def action(
        self,
        action,
        actor,
        record_id=None,
        reason="",
        hours=None,
        *,
        expected_installation_id=None,
    ):
        with self.lock:
            self._check_snapshot(expected_installation_id)
            if not self.installation_id:
                raise ValueError("No security store")
        if action == "scan_network":
            with self.lock:
                self._check_snapshot(expected_installation_id)
                policy = self.policy
                if not policy.enabled or self.suspended or self.stop.is_set():
                    raise BlockingIOError
                guest = policy.lxc_guest and lxc_guest_available()
                if self.guest_active and not guest:
                    self._set_scope(False)
                generation = self.generation
            with self._scan(generation, manual=True):
                if time.monotonic() < self.next_manual_scan:
                    raise BlockingIOError
                self.next_manual_scan = time.monotonic() + 5
                config, managed = self.inputs(policy, False)
                config["_lxc_guest"] = guest
                result = self.collector.collect({"network"}, config, managed, {})
            with self.lock:
                self._check_snapshot(expected_installation_id)
                if generation != self.generation:
                    raise StorageChanged
                if guest and not lxc_guest_available():
                    self._set_scope(False)
                    raise StorageChanged
                if (
                    self.suspended
                    or not self.policy.enabled
                    or self.stop.is_set()
                    or not self.auth()
                ):
                    raise StorageChanged
                result.pop("_complete", None)
                return {"ok": True, **result}
        with self.lock, self.admission(), self.store.transaction() as db:
            self._check_snapshot(expected_installation_id)
            if not self.installation_id or (
                not self.policy.enabled and action != "purge"
            ):
                raise ValueError("Not enabled")
            now = int(time.time())
            self.store.act(db, action, record_id, now, reason, hours)
            if self.auditing and action != "purge":
                self.store.add(
                    db,
                    "audit",
                    audit_row(
                        "security_" + action,
                        "accepted",
                        actor,
                        "unknown",
                        target=str(record_id or "DUMB"),
                        source="API",
                    ),
                    now,
                )
            if action == "purge":
                db.commit()
                self.reference.clear()
                self.queue.clear()
                self._clear()
                self.wake.set()
            elif action == "reset_baseline":
                db.commit()
                self.socket_health = None
                self.last_network_commit = None
                self.health["network_gap_seconds"] = None
                self.inventory.pop("network", None)
                self.inventory.pop("processes", None)
                self.registrations.clear()
                self.due.clear()
                self.wake.set()
            return {"ok": True}

    def sensor(self, event):
        now = int(time.time())
        notices = set()
        with self.lock:
            if (
                not self.policy.enabled
                or not self.policy.sensors
                or self.suspended
                or self.stop.is_set()
                or not self.auth()
            ):
                raise SensorDisabled
            generation = self.generation
            if (
                len(self.rate) == self.rate.maxlen
                and time.monotonic() - self.rate[0] < 60
            ):
                raise BlockingIOError
            self.rate.append(time.monotonic())
            services = {
                r["service"]
                for r in self.inventory.get("processes", [])
                if r.get("ownership") in {"controller", "managed"}
            }
            row = event.observation(now, self.installation_id, services)
            with self.admission(), self.store.transaction() as db:
                if not db.execute(
                    "INSERT OR IGNORE INTO received VALUES (?,?)",
                    (row["key"], now + 601),
                ).rowcount:
                    raise ValueError("Duplicate event")
                section = (
                    "intelligence"
                    if event.kind in {"advisory", "reputation"}
                    else "sensor"
                )
                if self.policy.history_days:
                    self.store.add(db, section, row, now)
                self._flag(db, {**row, "evidence_key": event.kind}, now, notices)
                self._expire(db, now, True)
            self.health["sensor_last_seen"] = now
        self._dispatch(notices, generation)
        return {"ok": True}
