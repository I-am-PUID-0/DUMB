"""Installation-local security history. One short transaction per batch, no live handles."""

from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from uuid import uuid4

from utils.security_policy import Policy, RANK
from utils.security_storage_marker import (
    SECURITY_MARKER,
    has_security_marker,
    relocated,
)

DAY = 86400


def _require_private(info, directory=False):
    wanted = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not wanted(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or (not directory and info.st_nlink != 1)
    ):
        raise PermissionError("Unsafe security storage")


class StorageChanged(Exception):
    """Stale policy or different installation; never retarget a pending write."""


class History:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "history.sqlite3"
        self.evicted = 0
        self.identity = None
        self.revision = "initial"

    @contextmanager
    def transaction(self, *, loading=False):
        if relocated():
            raise StorageChanged
        creating = False
        if not loading and not self.identity:
            try:
                self.root.mkdir(mode=0o700)
                creating = True
            except FileExistsError:
                pass
        try:
            descriptor = os.open(
                self.root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
            )
        except FileNotFoundError:
            raise StorageChanged from None
        try:
            _require_private(os.fstat(descriptor), True)
            if creating:
                marker = os.open(
                    SECURITY_MARKER,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=descriptor,
                )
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
        finally:
            os.close(descriptor)

    def load(self):
        if relocated():
            raise StorageChanged
        if not os.path.lexists(self.root):
            return Policy(), None
        with self.transaction(loading=True) as db:
            meta = dict(db.execute("SELECT key,value FROM metadata"))
            self.identity = meta["installation_id"]
            self.revision = meta.get("revision", "initial")
            return (
                Policy.model_validate_json(meta.get("policy", "{}")),
                meta["installation_id"],
            )

    @staticmethod
    def size(db):
        return (
            db.execute("PRAGMA page_count").fetchone()[0]
            - db.execute("PRAGMA freelist_count").fetchone()[0]
        ) * db.execute("PRAGMA page_size").fetchone()[0]

    def prune(self, db, policy, now):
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
        db.execute(
            """DELETE FROM records WHERE section NOT IN ('audit','findings','exceptions')
                      AND last_seen<?""",
            (cutoff,),
        )
        # Anonymous clients must not be able to evict administrator evidence.
        # Store at most 256 time buckets across all unverified refusals.
        self.evicted += db.execute("""DELETE FROM records WHERE id IN (
            SELECT id FROM records WHERE section='audit' AND status='unverified'
            ORDER BY last_seen DESC,id DESC LIMIT -1 OFFSET 256)""").rowcount
        limit = policy.max_mb * 1024 * 1024
        if self.size(db) > limit:
            # Evict old observations before findings/audit. Keep active operator
            # exceptions; their count and length are separately limited.
            for condition in (
                "section='audit' AND status='unverified'",
                "section NOT IN ('audit','findings','exceptions')",
                "section!='exceptions'",
            ):
                while self.size(db) > limit * 0.9:
                    deleted = db.execute(
                        f"""DELETE FROM records WHERE id IN
                         (SELECT id FROM records WHERE {condition} ORDER BY last_seen,id LIMIT 512)"""
                    ).rowcount
                    self.evicted += deleted
                    if not deleted:
                        break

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
        exception = json.dumps([service, row["rule"]])
        if db.execute(
            """SELECT 1 FROM records WHERE section='exceptions' AND key=?
                         AND json_extract(payload,'$.expires')>?""",
            (exception, now),
        ).fetchone():
            return
        key = json.dumps(
            [
                service,
                row["rule"],
                row.get("indicator") or row.get("evidence_key", row["key"]),
            ]
        )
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
            key = json.dumps([row["service"], row["rule"]])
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
