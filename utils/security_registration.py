"""Explain short service registration races, never suppress their evidence."""

from collections import Counter
from dataclasses import dataclass, replace
import json

from utils.security_history import finding_key
from utils.security_inventory import service_label, services

# The launcher's immediate-exit check normally takes two seconds. Keep a
# small allowance for startup work and one 30-second minimal-profile interval.
_LAUNCH_AGE = 10
_WINDOW = 35
_LIMIT = 256


@dataclass(frozen=True)
class _Pending:
    pid: int
    lineage: tuple
    stamp: int
    clock: float
    section: str
    record_id: int
    evidence_key: str
    last_seen: int

    def fresh(self, now, clock):
        return (
            self.last_seen <= now <= self.stamp + _WINDOW
            and 0 <= clock - self.clock <= _WINDOW
        )


def network_tick(pending, previous, rows, complete, now, clock):
    """Follow repeated findings only, without making a process match here."""
    before = {r["key"]: r for r in previous}
    after = {r["key"]: r for r in rows}
    unambiguous = len(before) == len(previous) and len(after) == len(rows)
    waiting = {}
    for key, candidate in pending.items():
        if not candidate.fresh(now, clock):
            continue
        if candidate.section != "network":
            waiting[key] = candidate
            continue
        if not complete or not unambiguous:
            continue
        current = after.get(candidate.evidence_key)
        if current is None or current.get("service") != "Unrecognized":
            # An ended warning can still be attributed to its original
            # process. Never advance it on a different owner or a gap.
            waiting[key] = candidate
        elif (
            current.get("rule")
            and before.get(candidate.evidence_key) == current
            and finding_key(current) == key
        ):
            # The bounded lease still starts at the original process sample.
            waiting[key] = replace(candidate, last_seen=now)
    return waiting


def _lineage(row, processes, identity):
    """Same generation and image path at every hop, not just the leaf PID."""
    chain = []
    generation = None
    for _ in range(8):
        if not row or "guest_process" in row:
            return None
        pid, ticks = row.get("pid"), row.get("start_ticks")
        key = row["key"]
        boot = key.partition(":")[0]
        if (
            not boot.isdecimal()
            or not int(boot)
            or generation not in (None, boot)
            or type(pid) is not int
            or pid <= 0
            or type(ticks) is not int
            or ticks <= 0
            or key != f"{boot}:{pid}:{ticks}"
        ):
            return None
        generation = boot
        if row.get("ownership") == "controller":
            return tuple(chain), key
        if (
            (row.get("user"), row.get("group")) != identity
            or not row.get("image_id")
            or not row.get("capabilities")
            or type(row.get("started")) not in (float, int)
            or row.get("rule") not in ("", None, "unknown-process")
            or row.get("ownership")
            not in ("managed", "child", "helper", "unrecognized")
        ):
            return None
        chain.append((key, row["image_id"], row["started"], row.get("capabilities")))
        row = processes.get(row.get("parent"))
    return None


def _registered(row, processes, managed, names, stamp, now):
    """Require a live, newly registered, unambiguous service launch."""
    label = row["service"]
    for _ in range(8):
        if row["service"] != label or row.get("rule"):
            return False
        if row.get("ownership") == "managed":
            entry = managed.get(row["pid"], {})
            obj = entry.get("process_obj")
            started = entry.get("start_time")
            name = entry.get("name")
            return (
                processes[row["parent"]].get("ownership") == "controller"
                and entry.get("managed_service") is True
                and getattr(obj, "pid", None) == row["pid"]
                and getattr(obj, "returncode", -1) is None
                and names[name] == 1
                and service_label(name) == label
                and type(started) in (float, int)
                and stamp - _LAUNCH_AGE <= started <= now + 1
                and -1 <= started - row["started"] <= _LAUNCH_AGE
            )
        if row.get("ownership") not in ("child", "helper"):
            return False
        row = processes[row["parent"]]
    return False


def _annotate(db, key, candidate, row, now, *, same_socket=False):
    # Only revisit the last exact finding from the captured sample. Do not
    # change original subjects, times, review state, counts or notifications.
    record = db.execute(
        """SELECT id,payload FROM records WHERE id=? AND section='findings'
           AND key=? AND last_seen=? AND service='Unrecognized'""",
        (candidate.record_id, key, candidate.last_seen),
    ).fetchone()
    if not record:
        return
    payload = json.loads(record["payload"])
    if (
        payload.get("evidence_section") != candidate.section
        or payload.get("evidence_key") != candidate.evidence_key
        or payload.get("registration_at")
    ):
        return
    label = row["service"]
    message = f"Later matched to {label} after service registration. Original observation retained; this does not establish safety."
    if same_socket:
        payload["registration_evidence"] = "same_socket"
    payload.update(
        registration_service=label,
        registration_ownership=row["ownership"],
        registration_at=now,
        context=" ".join(filter(None, (payload.get("context"), message))),
    )
    db.execute(
        "UPDATE records SET payload=? WHERE id=?", (json.dumps(payload), record["id"])
    )


def reconcile(db, pending, result, complete, config, managed, now, clock):
    """Run inside the scheduled transaction; publish candidates only on commit."""
    if not complete.get("processes") or not result.get("processes"):
        return {}
    identity = config.get("puid"), config.get("pgid")
    if any(type(i) is not int or i <= 0 for i in identity):
        return {}
    processes = {row.get("pid"): row for row in result["processes"]}
    if len(processes) != len(result["processes"]):
        return {}
    network_ok = complete.get("network", False)
    waiting = {}
    names = None
    for key, candidate in pending.items():
        if not candidate.fresh(now, clock):
            continue
        if candidate.section == "network" and "network" in result and not network_ok:
            continue
        current = processes.get(candidate.pid)
        if _lineage(current, processes, identity) != candidate.lineage:
            continue
        if current["ownership"] == "unrecognized":
            waiting[key] = candidate
            continue
        if names is None:
            names = Counter(
                name
                for name, (_, settings) in services(config)
                if settings.get("enabled") is True
            )
        if _registered(current, processes, managed, names, candidate.stamp, now):
            _annotate(db, key, candidate, current, now)
    lookups = 0
    for section, rules in (
        ("network", {"unexpected-listener", "unknown-public-peer"}),
        ("processes", {"unknown-process"}),
    ):
        if section == "network" and not network_ok:
            continue
        for row in result.get(section, ()):
            if len(waiting) >= _LIMIT or lookups >= _LIMIT:
                break
            if row.get("rule") not in rules or row["service"] != "Unrecognized":
                continue
            process = processes.get(row.get("pid"))
            if (
                not process
                or process.get("ownership") != "unrecognized"
                or process.get("service") != "Unrecognized"
                or process.get("rule") != "unknown-process"
                or row.get("user") != process.get("user")
                or row.get("start_ticks") != process.get("start_ticks")
                or type(process.get("started")) not in (float, int)
                or not -1 <= now - process["started"] <= _LAUNCH_AGE
                or (
                    section == "network"
                    and not row["key"].startswith(process["key"] + ":")
                )
            ):
                continue
            chain = _lineage(process, processes, identity)
            if chain:
                key = finding_key(row)
                lookups += 1
                # A resolved finding can be followed by a new record with
                # the same key. Bind only the row observed in this batch.
                record = db.execute(
                    """SELECT id FROM records INDEXED BY by_section
                       WHERE section='findings' AND key=? AND last_seen=? AND status!='resolved'
                       ORDER BY id DESC LIMIT 1""",
                    (key, now),
                ).fetchone()
                if record:
                    waiting[key] = _Pending(
                        process["pid"],
                        chain,
                        now,
                        clock,
                        section,
                        record["id"],
                        row["key"],
                        now,
                    )
    return waiting


def _socket(row, process):
    """Positive identity for one TCP descriptor; never a guess from a port."""
    if not row or not process or row.get("verified_socket") is not True:
        return None
    key = row["key"]
    proto = row.get("protocol")
    inode = key.rpartition(":")[2]
    if (
        proto not in ("TCP", "TCP6")
        or not inode.isdecimal()
        or int(inode) <= 0
        or key != f"{process['key']}:{proto}:{inode}"
        or "guest_process" in row
        or any(
            row.get(k) != process.get(k)
            for k in ("service", "pid", "start_ticks", "user")
        )
        or any(
            type(row.get(k)) is not int or not 1 <= row[k] <= 65535
            for k in ("port", "local_port")
        )
        or not row.get("local_address")
        or not row.get("endpoint")
    ):
        return None
    return (key, row["local_address"], row["local_port"], row["endpoint"], row["port"])


def match_socket(db, previous, samples, result, complete, config, managed, now, clock):
    """A partial inventory can still prove the same exact socket at registration.

    Unlike full-sample reconciliation, never carry a candidate over a missing
    observation. Require consecutive co-sampled process and network evidence.
    """
    network, processes = samples.get("network"), samples.get("processes")
    if not network or not processes or network[0] != processes[0]:
        return
    stamp = network[0]
    if not 0 < now - stamp <= 12 or clock >= min(network[1], processes[1]):
        return
    if (
        network[2]
        and processes[2]
        and complete.get("network")
        and complete.get("processes")
    ):
        return  # handled by the normal registration lease
    identity = config.get("puid"), config.get("pgid")
    if any(type(n) is not int or n <= 0 for n in identity):
        return
    old_rows = previous.get("network", ())
    if not any(
        r.get("service") == "Unrecognized" and r.get("verified_socket")
        for r in old_rows
    ):
        return
    indexes = []
    for batch in (previous, result):
        for section, field in (("network", "key"), ("processes", "pid")):
            rows = batch.get(section, ())
            idx = {r.get(field): r for r in rows}
            if not idx or len(idx) != len(rows):
                return
            indexes.append(idx)
    before, old_processes, after, new_processes = indexes
    names = Counter(
        name
        for name, (_, settings) in services(config)
        if settings.get("enabled") is True
    )
    checked = 0
    for k, old in before.items():
        if old.get("service") != "Unrecognized" or old.get("rule") not in {
            "unexpected-listener",
            "unknown-public-peer",
        }:
            continue
        pid = old.get("pid")
        proc, current = old_processes.get(pid), new_processes.get(pid)
        new = after.get(k)
        socket = _socket(old, proc)
        if (
            not socket
            or socket != _socket(new, current)
            or new.get("managed_socket") is not True
            or proc.get("ownership") != "unrecognized"
            or proc.get("rule") != "unknown-process"
            or current.get("ownership") != "managed"
            or type(proc.get("started")) not in (int, float)
            or not -1 <= stamp - proc["started"] <= _LAUNCH_AGE
        ):
            continue
        chain = _lineage(proc, old_processes, identity)
        if not chain or chain != _lineage(current, new_processes, identity):
            continue
        if not _registered(current, new_processes, managed, names, stamp, now):
            continue
        key = finding_key(old)
        record = db.execute(
            "SELECT id FROM records WHERE section='findings' AND key=? AND last_seen=? ORDER BY id DESC LIMIT 1",
            (key, stamp),
        ).fetchone()
        if record:
            match = _Pending(
                pid, chain, stamp, clock, "network", record["id"], k, stamp
            )
            _annotate(db, key, match, current, now, same_socket=True)
        checked += 1
        if checked >= _LIMIT:
            break
