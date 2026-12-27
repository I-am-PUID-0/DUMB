"""Read-only PSI sampling. No filesystem reads on status/maintenance requests."""

from pathlib import Path
import threading
import time

RESOURCES = ("io", "memory", "cpu")
SAMPLE_SECONDS = 5
MAX_AGE = 15


def _avg10(path):
    with path.open(encoding="ascii") as stream:
        line = stream.readline(256)
    label, *parts = line.split()
    fields = dict(part.split("=", 1) for part in parts)
    value = float(fields["avg10"])
    if label != "some" or not 0 <= value <= 100:
        raise ValueError("Invalid PSI sample")
    return value


def read_pressure(cgroup=Path("/sys/fs/cgroup"), proc=Path("/proc")):
    """Use one complete scope. Never mix host and container measurements."""
    try:
        membership = (proc / "self/cgroup").read_text(encoding="ascii")
        relative = next(
            row[3:] for row in membership.splitlines() if row.startswith("0::/")
        )
        if ".." not in Path(relative).parts:
            directory = cgroup / relative.lstrip("/")
            return "cgroup", {
                key: _avg10(directory / f"{key}.pressure") for key in RESOURCES
            }
    except (StopIteration, OSError, KeyError, ValueError):
        pass
    try:
        return "host", {key: _avg10(proc / "pressure" / key) for key in RESOURCES}
    except (OSError, KeyError, ValueError):
        return "unavailable", {}


class PressureMonitor:
    """One writer, many readers. Require sustained pressure and slower recovery."""

    def __init__(self):
        self._lock = threading.Lock()
        self._since = None
        self._last = None
        self._source = "unavailable"
        self._active = False
        self._values = {}

    def sample(self, settings):
        enter = settings.get("enter_percent", 15)
        leave = settings.get("exit_percent", 5)
        if not 0 <= leave < enter <= 100:
            enter, leave = 15, 5
        source, values = (
            read_pressure() if settings.get("enabled", True) else ("unavailable", {})
        )
        now = time.monotonic()
        with self._lock:
            if (
                source != self._source
                or self._last is None
                or now - self._last > MAX_AGE
            ):
                self._active = False
                self._since = None
            self._last = now
            self._source = source
            self._values = values
            if not values:
                return
            peak = max(values.values())
            crossing = peak <= leave if self._active else peak >= enter
            if not crossing:
                self._since = None
            elif self._since is None:
                self._since = now
            elif now - self._since >= (30 if self._active else 15):
                self._active = not self._active
                self._since = None

    def snapshot(self):
        with self._lock:
            age = time.monotonic() - self._last if self._last is not None else None
            fresh = age is not None and 0 <= age <= MAX_AGE
            return {
                "source": self._source if fresh else "unavailable",
                "active": self._active and fresh,
                "age_seconds": round(age, 1) if age is not None else None,
                **{key: self._values.get(key) if fresh else None for key in RESOURCES},
            }


_monitor = PressureMonitor()
pressure_snapshot = _monitor.snapshot


def watch_pressure(handler):
    """Keep telemetry independent of slow service probes and downloader requests."""
    from utils.pressure_maintenance import maintain_download_limit

    def maintain():
        while not handler.shutting_down:
            try:
                cfg = handler._get_auto_restart_config()
                options = cfg.get("pressure", {})
                limit = (
                    options.get("sabnzbd_limit_kib", 0)
                    if cfg.get("enabled") and options.get("enabled", True)
                    else 0
                )
                maintain_download_limit(pressure_snapshot()["active"], limit, handler)
            except Exception as error:
                handler.logger.warning(
                    "Download conservation unavailable (%s)", type(error).__name__
                )
            time.sleep(SAMPLE_SECONDS)
        maintain_download_limit(False, 0, handler)

    threading.Thread(target=maintain, name="pressure-maintenance", daemon=True).start()
    while not handler.shutting_down:
        try:
            cfg = handler._get_auto_restart_config()
            settings = (
                cfg.get("pressure", {}) if cfg.get("enabled") else {"enabled": False}
            )
            _monitor.sample(settings)
        except Exception as error:
            handler.logger.warning(
                "Pressure sample unavailable (%s)", type(error).__name__
            )
        time.sleep(SAMPLE_SECONDS)


def recovery_status(state, reason, *, deadline=None, retry=None):
    """Keep absolute monotonic deadlines internal, emit wall time for clients."""
    now = time.time()
    return {
        "state": state,
        "reason": reason,
        "next_check_at": now + retry if retry is not None else None,
        "deadline_at": (
            now + deadline - time.monotonic() if deadline is not None else None
        ),
    }


def recovery_decision(state, policy, health, *, blocked, in_grace=False):
    """Classify one *failed* observation under the restart-state lock.

    A deadline belongs to an incident, not a sample. Never stack a pressure
    extension on top of an already extended startup or reset it on a dip.
    """
    now = time.monotonic()
    options = policy.get("pressure", {})
    active = options.get("enabled", True) and pressure_snapshot()["active"]
    details = health.get("details") or {}
    waiting = health["status"] == "starting"
    progress = waiting or (details.get("probe") != "port" and "error_type" in details)
    explicit = not waiting and "http_status" in details
    grace = policy.get("grace_period_seconds", 30)
    budget = max(
        grace,
        policy.get(
            "startup_budget_seconds", options.get("startup_budget_seconds", 180)
        ),
    )
    started = state.get("started_monotonic")
    startup = started is not None and state.get("ready_at") is None
    deadline = state.get("defer_until")
    if in_grace:
        return recovery_status(
            "starting",
            "Within startup grace",
            retry=SAMPLE_SECONDS,
            deadline=started + grace if started is not None else None,
        )
    if startup and deadline is None and (active or progress) and not explicit:
        deadline = started + budget
        state["defer_until"] = deadline
        state["startup_extension"] = True
    if deadline is None and (blocked or (active and not explicit)):
        deadline = now + options.get("max_defer_seconds", 180)
        state["defer_until"] = deadline
    if deadline is None:
        return None
    if now >= deadline:
        if blocked:
            return recovery_status(
                "blocked",
                "Still blocked in kernel I/O; manual inspection required",
                deadline=deadline,
                retry=SAMPLE_SECONDS,
            )
        return recovery_status(
            "escalated",
            "Recovery deadline reached; verifying before restart",
            deadline=deadline,
        )
    if blocked or (active and not explicit):
        return recovery_status(
            "deferred",
            "Blocked in kernel I/O" if blocked else "Sustained resource pressure",
            deadline=deadline,
            retry=SAMPLE_SECONDS,
        )
    if startup and state.get("startup_extension") and not explicit:
        return recovery_status(
            "starting",
            "Waiting for application readiness",
            deadline=deadline,
            retry=SAMPLE_SECONDS,
        )
    return None
