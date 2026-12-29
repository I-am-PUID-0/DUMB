"""Explain exact listener transitions without changing detection or review."""

import ipaddress
import json

from utils.security_history import finding_key
from utils.security_listeners import valid_port

# One adjacent, complete network sample only (including standard's 10 s
# interval plus scheduler jitter). Never track by port, PID or timing alone.
_WINDOW = 12
_LIMIT = 128


def _identity(row):
    key = row["key"]
    parts = key.split(":")
    if (
        row.get("infinidysk_native") is not True
        or row.get("managed_socket") is not True
        or row.get("direction") != "listener"
        or row.get("state") != "LISTEN"
        or row.get("protocol") not in {"TCP", "TCP6"}
        or not row.get("image_id")
        or "guest_process" in row
        or len(parts) != 5
        or not parts[0].isdecimal()
        or not int(parts[0])
        or not parts[4].isdecimal()
        or not int(parts[4])
        or parts[1:4]
        != [str(row.get("pid")), str(row.get("start_ticks")), row["protocol"]]
        or not valid_port(row.get("port"))
        or row.get("local_port") != row["port"]
        or not isinstance(row.get("endpoint"), str)
        or row.get("local_address") != row.get("endpoint")
        or any(
            type(row.get(k)) is not int or row[k] <= 0
            for k in ("pid", "start_ticks", "user", "group")
        )
    ):
        return None
    try:
        address = ipaddress.ip_address(row.get("endpoint"))
    except ValueError:
        return None
    if not (getattr(address, "ipv4_mapped", None) or address).is_loopback:
        return None
    return (
        key,
        row["service"],
        row["image_id"],
        row["user"],
        row["group"],
        address,
        row["port"],
    )


def _annotate(db, warning, stamp, when, match):
    record = db.execute(
        """SELECT id, payload, last_seen FROM records
           WHERE section='findings' AND key=? ORDER BY id DESC LIMIT 1""",
        (finding_key(warning),),
    ).fetchone()
    if not record or record["last_seen"] != stamp:
        return
    payload = json.loads(record["payload"])
    if (
        payload.get("evidence_section") != "network"
        or payload.get("evidence_key") != warning["key"]
        or payload.get("ffprobe_match")
        or payload.get("listener_unpaired") is not True
        or _identity({**payload, "key": warning["key"]}) != _identity(warning)
    ):
        return
    direction = "previous" if match == "previous_sample" else "next"
    note = f"A direct FFprobe child connected to this exact loopback listener in the {direction} sample. Original warning retained."
    payload.update(
        ffprobe_match=match,
        ffprobe_at=when,
        context=" ".join(filter(None, (payload.get("context"), note))),
    )
    db.execute(
        "UPDATE records SET payload=? WHERE id=?", (json.dumps(payload), record["id"])
    )


def _listeners(rows):
    index = {}
    for row in rows:
        if row.get("direction") != "listener" or not row.get("infinidysk_native"):
            continue
        if row["key"] in index:
            return {}  # An ambiguous sample cannot identify a single observation.
        index[row["key"]] = row
    return index


def reconcile(db, previous, current, sample, now, clock):
    """Pair a verified FFprobe observation with an adjacent idle warning."""
    stamp, deadline, complete = sample
    if not complete or clock >= deadline or not 0 < now - stamp <= _WINDOW:
        return
    before = _listeners(previous)
    if not before:
        return
    checked = 0
    for key, row in _listeners(current).items():
        old = before.get(key)
        if not old:
            continue
        if old.get("ffprobe_match") == "same_sample":
            warning, proof, match = row, old, "previous_sample"
        elif row.get("ffprobe_match") == "same_sample":
            warning, proof, match = old, row, "next_sample"
        else:
            continue
        if (
            proof.get("rule")
            or warning.get("rule") != "unexpected-listener"
            or warning.get("listener_unpaired") is not True
        ):
            continue
        identity = _identity(proof)
        if identity and identity == _identity(warning):
            observed, when = (now, stamp) if warning is row else (stamp, now)
            _annotate(db, warning, observed, when, match)
            checked += 1
            if checked >= _LIMIT:
                break
