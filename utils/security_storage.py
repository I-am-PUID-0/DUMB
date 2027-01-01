"""Bounded history maintenance inside the monitor's existing SQLite transaction."""

from collections import defaultdict
import hashlib
import json

from utils.security_dns import resolver_peer
from utils.security_local import verified_pair

DAY = 86400
MAX_SAFE_INTEGER = 2**53 - 1
BUCKET = 300
DETAIL = 900
PAGE = 512
WINDOW = 24 * 3600
MIN_WINDOW = 3600
ACTIVITY = ("network", "processes", "accounts", "integrity", "files", "posture")


def _load(db, key):
    row = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except (ValueError, TypeError):
            pass
    return None


def _save(db, key, value):
    db.execute(
        "INSERT OR REPLACE INTO metadata VALUES (?,?)",
        (key, json.dumps(value, separators=(",", ":"))),
    )


def _identity(record):
    """Only routine TCP or verified local resolver sockets, never old UDP rows."""
    try:
        row = json.loads(record["payload"])
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(row, dict)
        or row.get("managed_socket") is not True
        or row.get("rule")
        or row.get("context")
        or row.get("guest_process")
        or record["first_seen"] // BUCKET != record["last_seen"] // BUCKET
        or record["first_seen"] > record["last_seen"]
        or not all(
            row.get(field) is not None
            for field in (
                "pid",
                "start_ticks",
                "user",
                "port",
                "local_port",
                "endpoint",
                "local_address",
                "confidence",
                "scope",
            )
        )
    ):
        return None
    dns = row.get("dns_resolver_socket") is True
    paired = "local_peer" in row
    if paired:
        if dns or not verified_pair(row):
            return None
    elif dns:
        if not resolver_peer(row):
            return None
    elif (
        row.get("state") != "ESTABLISHED"
        or row.get("protocol") not in ("TCP", "TCP6")
        or row.get("direction") not in ("inbound", "outbound")
    ):
        return None
    inbound = row["direction"] == "inbound"
    # Keep external ingress and non-ephemeral client endpoints individually.
    if any(
        type(row[k]) is not int or not 1 <= row[k] <= 65535
        for k in ("port", "local_port")
    ):
        return None
    if (inbound and row["scope"] not in {"installation", "host-local", "guest"}) or row[
        "port" if inbound else "local_port"
    ] < 1024:
        return None
    # Include boot, PID and start ticks, but not the ephemeral socket inode.
    parts = record["key"].split(":")
    if (
        len(parts) != 5
        or parts[1:4] != [str(row["pid"]), str(row["start_ticks"]), row["protocol"]]
        or not parts[0].isdecimal()
        or int(parts[0]) <= 0
    ):
        return None
    summary = {
        field: row[field]
        for field in (
            "pid",
            "start_ticks",
            "user",
            "endpoint",
            "local_address",
            "direction",
            "protocol",
            "state",
            "scope",
            "confidence",
        )
    }
    fixed = "local_port" if inbound else "port"
    summary[fixed] = row[fixed]
    summary["service"] = record["service"]
    if paired:
        summary["local_peer"] = row["local_peer"]
    if dns:
        summary["dns_resolver_socket"] = True
    if row.get("infinidysk_native") is True:
        summary["infinidysk_native"] = True
    signature = json.dumps(
        [record["last_seen"] // BUCKET, parts[0], summary], sort_keys=True
    )
    key = "group:" + hashlib.sha256(signature.encode()).hexdigest()
    description = "local resolver" if dns else row["direction"]
    if paired:
        description = "managed loopback pair (direction unknown)"
    summary["summary"] = (
        f"{row['protocol']} {description} · {row['endpoint']} · {'local' if inbound else 'remote'} port {row[fixed]}"
    )
    return key, summary


def _cursor(db, now):
    cursor = _load(db, "network_cursor")
    if (
        not isinstance(cursor, list)
        or len(cursor) != 3
        or not all(type(i) is int and 0 <= i < 2**63 for i in cursor)
        or not 0 <= cursor[1] <= cursor[0] <= now
    ):
        return None
    return cursor


def _lag(db, now, cursor):
    # A quiet service can leave the checkpoint unchanged for days. Measure
    # the first retained row still waiting for examination, not cursor age.
    if not cursor:
        return None
    until = (now - DETAIL) // BUCKET * BUCKET
    next_row = db.execute(
        """SELECT last_seen FROM records INDEXED BY by_status
           WHERE section='network' AND status='last observed'
           AND (last_seen,id)>(?,?) AND last_seen<?
           ORDER BY last_seen LIMIT 1""",
        (cursor[1], cursor[2], until),
    ).fetchone()
    return until - next_row[0] if next_row else 0


def compact(db, now):
    """One bounded page per pass; catch up without a long write transaction."""
    cursor = _cursor(db, now)
    last, stamp, record_id = cursor or (0, 0, 0)
    # While over a full bucket behind, allow up to three pages per 30s.
    if last and now - last < 30:
        if now - last < 10 or _lag(db, now, cursor) <= BUCKET:
            return
    # Finish whole five-minute buckets only. An indexed seek, not a scan
    # of all historical sockets on every dashboard poll.
    until = (now - DETAIL) // BUCKET * BUCKET
    rows = db.execute(
        """
        SELECT id,key,service,first_seen,last_seen,count,payload,severity,rule
        FROM records INDEXED BY by_status WHERE section='network' AND status='last observed'
          AND (last_seen,id)>(?,?) AND last_seen<?
        ORDER BY last_seen,id LIMIT ?
        """,
        (stamp, record_id, until, PAGE),
    ).fetchall()
    groups = defaultdict(list)
    for row in rows:
        if row["rule"] or row["severity"] != "info":
            continue
        identity = _identity(row)
        if identity is None:
            continue
        key, data = identity
        groups[key].append((row, data))
    for key, items in groups.items():
        prior = db.execute(
            "SELECT id,first_seen,last_seen,count,payload FROM records WHERE section='network' AND key=? AND status='grouped'",
            (key,),
        ).fetchone()
        if len(items) == 1 and not prior:
            continue
        # Do not fold a changed connection, first-seen evidence or a
        # reappearing observation that has other history under the same key.
        keep = [
            r
            for r, _ in items
            if not db.execute(
                "SELECT 1 FROM records WHERE section='network' AND key=? AND id!=? LIMIT 1",
                (r["key"], r["id"]),
            ).fetchone()
        ]
        if len(keep) + int(prior is not None) < 2:
            continue
        data = items[0][1]
        data["occurrences"] = len(keep) + (
            json.loads(prior["payload"])["occurrences"] if prior else 0
        )
        combined = keep + ([prior] if prior else [])
        target = prior or keep[0]
        db.execute(
            """UPDATE records SET key=?,first_seen=?,last_seen=?,count=?,status='grouped',payload=? WHERE id=?""",
            (
                key,
                min(r["first_seen"] for r in combined),
                max(r["last_seen"] for r in combined),
                sum(r["count"] for r in combined),
                json.dumps(data, separators=(",", ":")),
                target["id"],
            ),
        )
        db.executemany(
            "DELETE FROM records WHERE id=? AND section='network' AND status='last observed'",
            [(r["id"],) for r in keep if r["id"] != target["id"]],
        )
    if rows:
        stamp, record_id = rows[-1]["last_seen"], rows[-1]["id"]
    _save(db, "network_cursor", [now, stamp, record_id])


def reset(db):
    db.execute(
        "DELETE FROM metadata WHERE key IN ('network_cursor','usage_samples','usage_limit','last_pressure')"
    )


def note_limit(db, now):
    """Do not mistake discarded evidence for low growth."""
    db.execute("DELETE FROM metadata WHERE key='usage_samples'")
    _save(db, "usage_limit", now)


def note_pressure(db, now, before, after, evicted):
    """Persist the latest budget pass atomically with its deletions, not age expiry."""
    _save(
        db,
        "last_pressure",
        dict(at=now, before_bytes=before, after_bytes=after, evicted=evicted),
    )


def _pressure(db, now, budget):
    value = _load(db, "last_pressure")
    if (
        isinstance(value, dict)
        and value.keys() == {"at", "before_bytes", "after_bytes", "evicted"}
        and all(type(n) is int and 0 <= n < 2**63 for n in value.values())
        and 0 < value["at"] <= now
        and value["before_bytes"] > budget
    ):
        return value
    return None


def _samples(db):
    data = _load(db, "usage_samples")
    if not isinstance(data, list) or len(data) > WINDOW // BUCKET + 1:
        return []
    if any(
        not isinstance(r, list)
        or len(r) != 2
        or not all(type(i) is int and 0 <= i < 2**63 for i in r)
        for r in data
    ):
        return []
    if any(not BUCKET <= b[0] - a[0] <= 2 * BUCKET for a, b in zip(data, data[1:])):
        return []
    return data


def sample_usage(db, used, now):
    """Keep at most a day of five-minute measurements, including across restart."""
    samples = _samples(db)
    if samples and (now < samples[-1][0] or now - samples[-1][0] > 2 * BUCKET):
        samples = []
    if samples and now - samples[-1][0] < BUCKET:
        return
    _save(
        db,
        "usage_samples",
        [s for s in samples if now - s[0] <= WINDOW] + [[now, used]],
    )


def storage(db, policy, used, now):
    """Net database growth is a planning estimate, never a duration guarantee."""
    oldest = min(
        (
            t
            for (t,) in (
                db.execute(
                    "SELECT min(last_seen) FROM records WHERE section=?", (section,)
                ).fetchone()
                for section in ACTIVITY
            )
            if t is not None
        ),
        default=None,
    )
    budget = policy.max_mb * 1024 * 1024
    result = dict(
        used_bytes=used,
        budget_bytes=budget,
        minimum_budget_mb=1,
        compaction_lag_seconds=None,
        history_days=policy.history_days,
        oldest_activity=oldest,
        growth_bytes_per_day=None,
        estimated_days=None,
        seconds_to_budget=None,
        last_pressure=_pressure(db, now, budget),
        measured_seconds=0,
        state="measuring",
    )
    if not policy.enabled or not policy.history_days:
        return dict(result, state="off")
    if policy.network_sec:
        result["compaction_lag_seconds"] = _lag(db, now, _cursor(db, now))
    limited = _load(db, "usage_limit")
    if used >= budget or (type(limited) is int and 0 <= now - limited < MIN_WINDOW):
        return dict(result, state="limited")
    samples = _samples(db)
    if not samples or not 0 <= now - samples[-1][0] <= 2 * BUCKET:
        return result
    duration = samples[-1][0] - samples[0][0]
    result["measured_seconds"] = duration
    if duration < MIN_WINDOW:
        return result
    growth = samples[-1][1] - samples[0][1]
    if growth < 65536:
        return dict(result, state="stable")
    daily = round(growth * DAY / duration)
    # Cap before converting to float. Very large whole-MiB policies must
    # never overflow or publish a countdown that JS cannot represent.
    days = min(policy.history_days * daily, budget) / daily
    remaining = ((budget - used) * DAY + daily - 1) // daily
    return dict(
        result,
        state="estimating",
        growth_bytes_per_day=daily,
        estimated_days=days,
        seconds_to_budget=remaining if remaining <= MAX_SAFE_INTEGER else None,
    )
