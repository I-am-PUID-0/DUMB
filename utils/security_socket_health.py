"""Bounded operational hints, independent of incident severity and review."""

from collections import defaultdict
from dataclasses import dataclass

WINDOW = 60
MIN_CHANGES = 50
CLOSE_WAIT_SECONDS = 600
MAX_ITEMS = 20


@dataclass(frozen=True)
class Sample:
    stamp: float
    sockets: dict
    waiting: dict
    changes: dict
    signals: dict
    recent: tuple


def _process(owner):
    service, guest, user, _, pid, ticks = owner
    fields = dict(service=service, pid=int(pid), start_ticks=int(ticks), user=user)
    if guest is not None:
        fields["guest_process"] = guest
    return fields


def sample(previous, rows, stamp, *, complete=True, timely=True):
    """Waits need positive socket evidence; turnover also needs evidence of absence.

    A late poll cannot contribute its elapsed interval. Keep accumulated time
    through brief scheduler jitter only, never through a missing socket.
    """
    if previous and (
        stamp <= previous.stamp or (not timely and stamp - previous.stamp > WINDOW)
    ):
        previous = None
    turnover_prior = (
        previous if complete and timely and previous and previous.recent else None
    )
    sockets = defaultdict(set)
    waiting = {}
    stalled = defaultdict(list)
    changes, signals = {}, {}
    for row in rows:
        if row.get("protocol") not in {"TCP", "TCP6"}:
            continue
        if not complete and (
            row.get("state") != "CLOSE_WAIT" or row.get("verified_socket") is not True
        ):
            continue
        parts = row["key"].split(":")
        if (
            len(parts) != 5
            or not all(p.isdecimal() and int(p) > 0 for p in (*parts[:3], parts[4]))
            or parts[1:4]
            != [str(row.get("pid")), str(row.get("start_ticks")), row["protocol"]]
            or type(row.get("user")) is not int
        ):
            continue
        owner = (row["service"], row.get("guest_process"), row["user"], *parts[:3])
        if row.get("state") == "LISTEN":
            sockets.setdefault(owner, set())
            continue
        if (
            not row.get("state")
            or not row.get("local_address")
            or not row.get("endpoint")
            or any(
                type(row.get(k)) is not int or not 1 <= row[k] <= 65535
                for k in ("port", "local_port")
            )
        ):
            continue
        socket = (
            row["key"],
            row["local_address"],
            row["local_port"],
            row["endpoint"],
            row["port"],
        )
        sockets[owner].add(socket)
        if row.get("state") == "CLOSE_WAIT":
            key = owner, socket
            elapsed = 0
            if previous and key in previous.waiting:
                elapsed = previous.waiting[key]
                if timely:
                    elapsed += stamp - previous.stamp
            waiting[key] = elapsed
            if elapsed >= CLOSE_WAIT_SECONDS:
                stalled[owner].append(int(elapsed))

    for owner, durations in stalled.items():
        signals[owner, "close_wait"] = dict(
            **_process(owner),
            kind="close_wait",
            count=len(durations),
            seconds=max(durations),
            summary="The remote side closed, but the application still holds the socket. Review service logs and resource use.",
        )

    for owner, current in sockets.items():
        if not turnover_prior or owner not in previous.sockets:
            continue
        old = previous.sockets[owner]
        # At most 30 scheduled intervals at the fastest supported cadence.
        window = [d for d in previous.changes.get(owner, ()) if stamp - d[0] <= WINDOW]
        if stamp - previous.stamp > WINDOW:
            continue
        window.append((previous.stamp, len(current - old), len(old - current)))
        changes[owner] = window[-30:]
        turnover = min(sum(d[i] for d in changes[owner]) for i in (1, 2))
        if turnover >= MIN_CHANGES and sum(d[1] > 0 for d in changes[owner]) >= 3:
            signals[owner, "connection_churn"] = dict(
                **_process(owner),
                kind="connection_churn",
                count=turnover,
                seconds=int(stamp - changes[owner][0][0]),
                summary="Repeated TCP socket turnover. Compare with downloads, retries and service restarts.",
            )
    # The configured interval alone cannot establish actual coverage: backoff
    # or a slow poll can make three intervals within a minute impossible.
    recent = (*turnover_prior.recent[-3:], stamp) if turnover_prior else (stamp,)
    if not complete:
        recent = ()
    return Sample(stamp, dict(sockets), waiting, changes, signals, recent)


def report(current):
    if current is None or (not current.recent and not current.signals):
        return {"state": "unavailable", "items": []}
    items = sorted(current.signals.values(), key=lambda item: -item["count"])
    return {
        "state": (
            "monitoring" if current.signals or len(current.recent) > 1 else "warming_up"
        ),
        "partial": not current.recent,
        "churn_available": len(current.recent) == 4
        and current.stamp - current.recent[0] <= WINDOW,
        "items": items[:MAX_ITEMS],
        "total": len(items),
    }


def onsets(current, previous):
    """Record the start only, never one history row per poll or a security alert."""
    if not current:
        return
    remaining = MAX_ITEMS
    for (owner, kind), item in current.signals.items():
        if previous and (owner, kind) in previous.signals:
            continue
        if not remaining:
            break
        remaining -= 1
        row = dict(item)
        # History reserves count for the number of observations.
        row["socket_count"] = row.pop("count")
        row["summary"] = (
            f"{'CLOSE_WAIT' if kind == 'close_wait' else 'TCP turnover'}: "
            f"{item['count']} over {item['seconds']}s. {item['summary']}"
        )
        yield dict(
            **row,
            key=f"socket-health:{kind}:{owner[3]}:{owner[4]}:{owner[5]}",
            rule="socket-health",
            severity="info",
        )
