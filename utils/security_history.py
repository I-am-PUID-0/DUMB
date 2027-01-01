"""Installation-local security history. One short transaction per batch, no live handles."""

from contextlib import contextmanager, closing, suppress
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from uuid import UUID, uuid4

from utils import security_storage
from utils.security_inventory import MAX_ROWS
from utils.security_policy import Policy, RANK, SECTIONS
from utils.security_storage_marker import (
    SECURITY_MARKER,
    PENDING_MARKER,
    unpublished,
    has_security_marker,
    relocated,
)

DAY = 86400
# Keep each writer admission bounded even after a large budget reduction.
# Use the existing per-section time index to merge the oldest candidates.
# Scanning by_time while filtering sections can walk the entire audit log.
_ACTIVITY = (*security_storage.ACTIVITY, "baseline", "sensor", "intelligence")
_BATCH_SIZE = 512
_EVICTION_LIMIT = 4 * _BATCH_SIZE
# Even a burst of new observations, baselines, events and findings cannot
# grant unlimited cleanup work to one scan.
_MAX_SCAN_INSERTS = 4 * MAX_ROWS * len(SECTIONS)


def _valid_revision(value):
    try:
        return isinstance(value, str) and str(UUID(value, version=4)) == value
    except ValueError:
        return False


def _legacy_budget(amount):
    # Security v1 controllers originally accepted only this range on load.
    return min(1024, max(10, amount))


def _effective_policy(policy, revision, raw):
    """An older controller can replace the policy but not this extension."""
    try:
        saved = json.loads(raw)
        if not _valid_revision(saved["revision"]):
            raise ValueError
        if saved["revision"] != revision:
            return policy
        effective = Policy.model_validate(
            {**policy.model_dump(), "max_mb": saved["max_mb"]}
        )
        if policy.max_mb == _legacy_budget(effective.max_mb):
            return effective
    except (KeyError, TypeError, ValueError):
        pass
    # Never prune at the fallback limit on a broken active extension.
    raise sqlite3.DatabaseError("Invalid history budget metadata")


def _oldest(sections):
    branches = " UNION ALL ".join(
        "SELECT id,last_seen FROM records INDEXED BY retention WHERE section=?"
        for _ in sections
    )
    return (
        "DELETE FROM records WHERE id IN (SELECT id FROM ("
        + branches
        + " ORDER BY last_seen,id LIMIT ?))",
        sections,
    )


_EVICTION_ORDER = (
    (
        """DELETE FROM records WHERE id IN (
            SELECT id FROM records INDEXED BY by_status
            WHERE section='audit' AND status='unverified'
            ORDER BY last_seen,id LIMIT ?)""",
        (),
    ),
    _oldest(_ACTIVITY),
    _oldest(("audit", "findings")),
)


def _evict(db, limit, size, allowance):
    # Try for 10% headroom in the current tier, but never touch the next
    # tier once within budget. Resume on the next pass if still over budget.
    evicted = 0
    for statement, args in _EVICTION_ORDER:
        if size(db) <= limit:
            break
        while size(db) * 10 > limit * 9:
            # A sparse tier consumes only the rows actually removed.
            batch = min(_BATCH_SIZE, allowance - evicted)
            deleted = db.execute(statement, (*args, batch)).rowcount
            evicted += deleted
            if evicted >= allowance:
                return evicted
            if deleted < batch:
                break
    return evicted


def _require_private(info, directory=False):
    wanted = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not wanted(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or (not directory and info.st_nlink != 1)
    ):
        raise PermissionError("Unsafe security storage")


def finding_key(row):
    return json.dumps(
        [
            row["service"],
            row["rule"],
            row.get("indicator") or row.get("evidence_key", row["key"]),
        ]
    )


def _exception_key(row):
    # Preserve existing service-wide exceptions for attributed applications.
    subject = [row["service"], row["rule"]]
    if "guest_process" in row:
        subject.append(row["guest_process"])
    return json.dumps(subject)


class StorageChanged(Exception):
    """Stale policy or different installation; never retarget a pending write."""


class History:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "history.sqlite3"
        self.evicted = 0
        self.identity = None
        self.revision = "initial"
        self.expected = os.environ.get(
            "DUMB_SECURITY_EXPECTED_INSTALLATION_ID", ""
        ).strip()
        self.sync_pending = False

    @contextmanager
    def _directory(self, creating):
        """Publish first-use state only after SQLite has closed successfully."""
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        parent = os.open(self.root.parent, flags)
        name = f".security-init-{uuid4().hex}" if creating else self.root.name
        owned = {}
        descriptor = None
        published = False
        try:
            if creating:
                os.mkdir(name, 0o700, dir_fd=parent)
            try:
                descriptor = os.open(name, flags, dir_fd=parent)
            except FileNotFoundError:
                raise StorageChanged from None
            initial = os.fstat(descriptor)
            _require_private(initial, True)
            yield descriptor, owned
            if creating:
                # Both the binding and the destination can change independently
                # of this controller. Never overwrite a concurrent installation.
                os.fsync(descriptor)
                if not os.path.samestat(
                    initial, os.stat(name, dir_fd=parent, follow_symlinks=False)
                ):
                    raise StorageChanged
                rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
                if rename is None:
                    raise OSError("Atomic security initialization unsupported")
                if rename(
                    parent, os.fsencode(name), parent, os.fsencode(self.root.name), 1
                ):
                    raise OSError(ctypes.get_errno(), "Cannot publish security store")
                published = True
            if not os.path.samestat(
                initial, os.stat(self.root.name, dir_fd=parent, follow_symlinks=False)
            ):
                raise StorageChanged
            if creating or self.sync_pending or unpublished(descriptor):
                # The committed database is already visible. A failed directory
                # sync is a durability warning, not evidence the rename failed.
                # Keep the verified state active and retry on the next access.
                try:
                    if unpublished(descriptor):
                        os.rename(
                            PENDING_MARKER,
                            SECURITY_MARKER,
                            src_dir_fd=descriptor,
                            dst_dir_fd=descriptor,
                        )
                    os.fsync(descriptor)
                    os.fsync(parent)
                    self.sync_pending = False
                except OSError:
                    self.sync_pending = True
                if not os.path.samestat(
                    initial,
                    os.stat(self.root.name, dir_fd=parent, follow_symlinks=False),
                ):
                    raise StorageChanged
        finally:
            if descriptor is not None:
                if creating and not published:
                    # Never recurse or remove unrelated entries, even if a
                    # failed attempt's staging name was replaced or moved.
                    for filename, info in owned.items():
                        with suppress(OSError):
                            if os.path.samestat(
                                info,
                                os.stat(
                                    filename, dir_fd=descriptor, follow_symlinks=False
                                ),
                            ):
                                os.unlink(filename, dir_fd=descriptor)
                    with suppress(OSError):
                        if os.path.samestat(
                            os.fstat(descriptor),
                            os.stat(name, dir_fd=parent, follow_symlinks=False),
                        ):
                            os.rmdir(name, dir_fd=parent)
                os.close(descriptor)
            os.close(parent)

    @contextmanager
    def transaction(self, *, loading=False):
        if relocated():
            raise StorageChanged
        creating = not loading and self.identity is None
        if creating and (self.expected or os.path.lexists(self.root)):
            raise StorageChanged
        with self._directory(creating) as (descriptor, owned):
            if creating:
                marker = os.open(
                    PENDING_MARKER,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=descriptor,
                )
                try:
                    owned[PENDING_MARKER] = os.fstat(marker)
                finally:
                    os.close(marker)
            if not has_security_marker(descriptor):
                raise sqlite3.DatabaseError("Unrecognized security storage")
            fd = os.open(
                self.path.name,
                os.O_RDWR
                | (os.O_CREAT | os.O_EXCL if creating else 0)
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
                0o600,
                dir_fd=descriptor,
            )
            try:
                _require_private(os.fstat(fd))
                if creating:
                    owned[self.path.name] = os.fstat(fd)
            finally:
                os.close(fd)
            path = Path(f"/proc/self/fd/{descriptor}") / self.path.name
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)
            ) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA secure_delete=ON")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version != (0 if creating else 1):
                    raise sqlite3.DatabaseError("Unsupported security schema")
                if not version:
                    db.executescript("""
                    PRAGMA auto_vacuum=FULL;
                    BEGIN;
                    CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT);
                    CREATE TABLE records (
                      id INTEGER PRIMARY KEY AUTOINCREMENT, section TEXT, key TEXT,
                      first_seen INTEGER, last_seen INTEGER, count INTEGER, status TEXT,
                      service TEXT, severity TEXT, rule TEXT, payload TEXT, notified INTEGER DEFAULT 0
                    );
                    CREATE INDEX retention ON records(section,last_seen);
                    CREATE INDEX by_section ON records(section,key,status);
                    CREATE INDEX by_time ON records(last_seen DESC,id DESC);
                    CREATE INDEX by_status ON records(section,status,last_seen DESC);
                    CREATE TABLE received (id TEXT PRIMARY KEY, expires INTEGER);
                    PRAGMA user_version=1;
                    COMMIT;
                    """)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    state = dict(
                        db.execute(
                            "SELECT key,value FROM metadata WHERE key IN ('installation_id','revision')"
                        )
                    )
                    identity = state.get("installation_id")
                    revision = state.get("revision", "initial")
                    if self.expected and identity != self.expected:
                        raise StorageChanged
                    if not loading and (
                        self.identity != identity or self.revision != revision
                    ):
                        raise StorageChanged
                    if not identity:
                        if not creating:
                            raise StorageChanged
                        identity = str(uuid4())
                        db.execute(
                            "INSERT INTO metadata VALUES('installation_id',?)",
                            (identity,),
                        )
                    yield db
                    # The process counter is not durable. A temporary tally follows
                    # SQLite savepoints; publish it only after the outer commit.
                    evicted = 0
                    if (
                        db.total_changes
                        and db.execute(
                            "SELECT 1 FROM temp.sqlite_master WHERE name='evictions'"
                        ).fetchone()
                    ):
                        evicted = db.execute(
                            "SELECT coalesce(sum(amount),0) FROM temp.evictions"
                        ).fetchone()[0]
                self.evicted += evicted

    def load(self):
        if relocated():
            raise StorageChanged
        if not os.path.lexists(self.root):
            if self.expected:
                raise StorageChanged
            return Policy(), None
        with self.transaction(loading=True) as db:
            meta = dict(db.execute("SELECT key,value FROM metadata"))
            self.identity = meta["installation_id"]
            self.revision = meta.get("revision", "initial")
            policy = Policy.model_validate_json(meta.get("policy", "{}"))
            # Never let missing or malformed metadata compare equal to a
            # missing consent record. Revisions are canonical, generated UUIDs.
            valid = _valid_revision(self.revision)
            if "storage_budget" in meta:
                if not valid:
                    raise sqlite3.DatabaseError("Invalid budget revision")
                policy = _effective_policy(
                    policy, self.revision, meta["storage_budget"]
                )
            consent = (
                policy.enabled
                and valid
                and meta.get("lxc_guest_revision") == self.revision
            )
            provider_dns = bool(
                policy.enabled
                and policy.network_sec
                and valid
                and meta.get("provider_dns_revision") == self.revision
            )
            return (
                policy.model_copy(
                    update={"lxc_guest": consent, "provider_dns": provider_dns}
                ),
                self.identity,
            )

    @staticmethod
    def save_policy(db, policy, revision):
        security_storage.reset(db)
        # Older Security v1 readers reject unknown policy fields. Store consent
        # separately, bound to this revision so a policy saved by a downgraded
        # controller cannot silently opt back into guest scope or DNS lookups.
        fallback = _legacy_budget(policy.max_mb)
        compatible = policy.model_copy(update={"max_mb": fallback})
        db.execute(
            "INSERT OR REPLACE INTO metadata VALUES('policy',?)",
            (compatible.model_dump_json(exclude={"lxc_guest", "provider_dns"}),),
        )
        if fallback == policy.max_mb:
            db.execute("DELETE FROM metadata WHERE key='storage_budget'")
        else:
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES('storage_budget',?)",
                (json.dumps({"revision": revision, "max_mb": policy.max_mb}),),
            )
        if policy.provider_dns:
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES('provider_dns_revision',?)",
                (revision,),
            )
        else:
            db.execute("DELETE FROM metadata WHERE key='provider_dns_revision'")
        if policy.lxc_guest:
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES('lxc_guest_revision',?)",
                (revision,),
            )
        else:
            db.execute("DELETE FROM metadata WHERE key='lxc_guest_revision'")

    @staticmethod
    def size(db):
        return (
            db.execute("PRAGMA page_count").fetchone()[0]
            - db.execute("PRAGMA freelist_count").fetchone()[0]
        ) * db.execute("PRAGMA page_size").fetchone()[0]

    @staticmethod
    def record_sequence(db):
        # The records AUTOINCREMENT sequence is transaction-local under our
        # writer lock. Unlike total_changes, it excludes updates and deletions.
        row = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='records'"
        ).fetchone()
        return row[0] if row else 0

    def prune(self, db, policy, now, scan_start=None):
        db.execute("DELETE FROM received WHERE expires < ?", (now,))
        db.execute(
            "DELETE FROM records WHERE section='exceptions' AND json_extract(payload,'$.expires')<=?",
            (now,),
        )
        for section, days in (
            ("audit", policy.audit_days),
            ("findings", policy.findings_days),
        ):
            db.execute(
                "DELETE FROM records WHERE section=? AND last_seen<?",
                (section, now - days * DAY),
            )
        cutoff = now - policy.history_days * DAY if policy.history_days else 2**62
        # In particular with history disabled, a negative section filter
        # would revisit all retained audit records on every sample.
        expired = db.executemany(
            "DELETE FROM records WHERE section=? AND last_seen<?",
            ((section, cutoff) for section in _ACTIVITY),
        ).rowcount
        # Anonymous clients must not be able to evict administrator evidence.
        # Store at most 256 time buckets across all unverified refusals.
        excess = db.execute("""DELETE FROM records WHERE id IN (
            SELECT id FROM records INDEXED BY by_status WHERE section='audit' AND status='unverified'
            ORDER BY last_seen DESC,id DESC LIMIT -1 OFFSET 256)""").rowcount
        limit = policy.max_mb * 1024 * 1024
        before = self.size(db)
        over_limit = before > limit
        if policy.enabled and policy.history_days and (expired or over_limit):
            security_storage.note_limit(db, now)
        evicted = 0
        if over_limit:
            allowance = _EVICTION_LIMIT
            if scan_start is not None:
                # Match this scan's writes plus one catch-up page. A large
                # pre-existing backlog alone must never increase the allowance.
                inserted = min(_MAX_SCAN_INSERTS, self.record_sequence(db) - scan_start)
                allowance = max(allowance, inserted + _BATCH_SIZE)
            evicted = _evict(db, limit, self.size, allowance)
            security_storage.note_pressure(db, now, before, self.size(db), evicted)
        if excess or evicted:
            db.execute("CREATE TEMP TABLE IF NOT EXISTS evictions(amount INTEGER)")
            db.execute("INSERT INTO temp.evictions VALUES(?)", (excess + evicted,))

    @staticmethod
    def row(record):
        return {
            **json.loads(record["payload"]),
            **{
                k: record[k]
                for k in (
                    "id",
                    "section",
                    "key",
                    "first_seen",
                    "last_seen",
                    "count",
                    "status",
                    "severity",
                    "service",
                    "rule",
                )
            },
        }

    @staticmethod
    def add(db, section, row, now, status="recorded"):
        return db.execute(
            """INSERT INTO records(section,key,first_seen,last_seen,count,status,service,severity,rule,payload)
                            VALUES(?,?,?,?,1,?,?,?,?,?)""",
            (
                section,
                row["key"],
                now,
                now,
                status,
                row.get("service", "DUMB"),
                row["severity"],
                row.get("rule") or "",
                json.dumps(row, separators=(",", ":")),
            ),
        ).lastrowid

    def audit(self, db, row, now):
        if row.get("outcome") == "rejected" and row.get("provider") == "unknown":
            key = f"refused:{row['operation']}:{now//3600}"
            if db.execute(
                """UPDATE records SET last_seen=?,count=count+1
                   WHERE section='audit' AND status='unverified' AND key=?""",
                (now, key),
            ).rowcount:
                return
            self.add(db, "audit", {**row, "key": key}, now, "unverified")
        else:
            self.add(db, "audit", row, now)

    def observe(self, db, section, row, now, previous_id=None):
        if (
            previous_id
            and db.execute(
                """UPDATE records SET count=count+1,last_seen=? WHERE id=?
                            AND section=? AND status='observed' AND last_seen<=?""",
                (now, previous_id, section, now),
            ).rowcount
        ):
            return previous_id
        return self.add(db, section, row, now, "observed")

    def learn(self, db, key, row, now):
        if db.execute(
            """UPDATE records SET count=count+1,last_seen=? WHERE section='baseline' AND key=?""",
            (now, key),
        ).rowcount:
            return False
        self.add(db, "baseline", {**row, "key": key, "severity": "info"}, now)
        return True

    def finding(self, db, row, policy, now):
        severity = row["severity"]
        if (
            not row.get("rule")
            or RANK[severity]
            < {"strict": 1, "balanced": 2, "high_only": 3}[policy.sensitivity]
        ):
            return
        service = row["service"]
        exception = _exception_key(row)
        if db.execute(
            """SELECT 1 FROM records WHERE section='exceptions' AND key=?
                         AND json_extract(payload,'$.expires')>?""",
            (exception, now),
        ).fetchone():
            return
        key = finding_key(row)
        prior = db.execute(
            "SELECT * FROM records WHERE section='findings' AND key=? ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        notify_at = 0
        if prior and prior["status"] != "resolved":
            escalated = RANK[severity] > RANK[prior["severity"]]
            notify_at = 0 if escalated else prior["notified"]
            if not escalated:
                severity = prior["severity"]
            record_id = prior["id"]
            db.execute(
                """UPDATE records SET count=count+1,last_seen=?,severity=?,payload=?,status=? WHERE id=?""",
                (
                    now,
                    severity,
                    json.dumps(row),
                    "open" if escalated else prior["status"],
                    record_id,
                ),
            )
            if not escalated and prior["status"] == "acknowledged":
                return
        else:
            record_id = self.add(db, "findings", {**row, "key": key}, now, "open")
        if (
            policy.notify != "off"
            and RANK[severity] >= RANK[policy.notify]
            and (not notify_at or now - notify_at >= policy.cooldown_min * 60)
        ):
            db.execute("UPDATE records SET notified=? WHERE id=?", (now, record_id))
            return severity

    def search(
        self,
        db,
        *,
        section="",
        service="",
        severity="",
        rule="",
        status="",
        q="",
        since=0,
        until=0,
        offset=0,
        limit=50,
    ):
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        where = []
        values = []
        for key, value in (
            ("section", section),
            ("service", service),
            ("severity", severity),
            ("rule", rule),
            ("status", status),
        ):
            if value:
                where.append(key + "=?")
                values.append(value)
        if q:
            # Search displayed scalar values, not JSON quoting or escaped Unicode.
            where.append("""EXISTS (SELECT 1 FROM json_each(records.payload) AS field
                WHERE instr(lower(CAST(field.value AS TEXT)),lower(?))>0)""")
            values.append(q)
        if since:
            where.append("last_seen>=?")
            values.append(since)
        if until:
            where.append("first_seen<=?")
            values.append(until)
        clause = " WHERE " + " AND ".join(where) if where else ""
        total = db.execute("SELECT count(*) FROM records" + clause, values).fetchone()[
            0
        ]
        rows = db.execute(
            "SELECT * FROM records"
            + clause
            + " ORDER BY last_seen DESC,id DESC LIMIT ? OFFSET ?",
            (*values, limit, offset),
        )
        return {"total": total, "items": [self.row(r) for r in rows]}

    def act(self, db, action, record_id, now, reason, hours):
        if action == "purge":
            security_storage.reset(db)
            db.execute("DELETE FROM records")
            db.execute("DELETE FROM metadata WHERE key IN ('integrity','accounts')")
            return
        if action == "reset_baseline":
            db.execute("DELETE FROM records WHERE section='baseline'")
            return
        if action == "remove_exception":
            if db.execute(
                "DELETE FROM records WHERE section='exceptions' AND id=?", (record_id,)
            ).rowcount:
                return
            raise LookupError
        row = db.execute(
            "SELECT * FROM records WHERE section='findings' AND id=?", (record_id,)
        ).fetchone()
        if not row:
            raise LookupError
        if action == "suppress":
            if not 3 <= len(reason.strip()) <= 120 or not hours:
                raise ValueError("Missing reason or expiry")
            finding = self.row(row)
            key = _exception_key(finding)
            scope = {}
            if "guest_process" in finding:
                scope = {
                    field: finding[field]
                    for field in ("guest_process", "pid", "start_ticks")
                    if field in finding
                }
            db.execute(
                "DELETE FROM records WHERE section='exceptions' AND key=?", (key,)
            )
            if (
                db.execute(
                    "SELECT count(*) FROM records WHERE section='exceptions'"
                ).fetchone()[0]
                >= 256
            ):
                raise ValueError("Exception limit reached")
            self.add(
                db,
                "exceptions",
                {
                    "key": key,
                    "rule": row["rule"],
                    "service": row["service"],
                    **scope,
                    "summary": reason,
                    "severity": "info",
                    "expires": now + 3600 * hours,
                },
                now,
                "active",
            )
            return
        status = {
            "resolve": "resolved",
            "acknowledge": "acknowledged",
            "reopen": "open",
        }[action]
        db.execute("UPDATE records SET status=? WHERE id=?", (status, record_id))
