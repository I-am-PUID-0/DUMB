"""Project a safe system-metrics allowlist into Prometheus exposition format."""

import time
from math import isfinite

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if isfinite(value) else None


class _SnapshotMetricCollector:
    def __init__(self):
        self._families = []

    def add(self, family):
        if family.samples:
            self._families.append(family)

    def collect(self):
        yield from self._families


def _set_gauge(collector, name, description, value):
    numeric = _number(value)
    if numeric is None:
        return
    collector.add(GaugeMetricFamily(name, description, value=numeric))


def _set_labeled_gauge(collector, name, description, label_name, values):
    metric = GaugeMetricFamily(name, description, labels=(label_name,))
    for label, value in values.items():
        numeric = _number(value)
        if numeric is not None:
            metric.add_metric([label], numeric)
    collector.add(metric)


def _set_counter(collector, name, description, values):
    metric = CounterMetricFamily(f"{name}_total", description, labels=("direction",))
    for direction, value in values.items():
        numeric = _number(value)
        if numeric is not None and numeric >= 0:
            metric.add_metric([direction], numeric)
    collector.add(metric)


def render_prometheus_system_metrics(system):
    """Render aggregate host/container metrics without sensitive labels or details."""
    registry = CollectorRegistry(auto_describe=True)
    collector = _SnapshotMetricCollector()
    system = system if isinstance(system, dict) else {}
    memory = system.get("mem") or {}
    swap = system.get("swap") or {}
    disk = system.get("disk") or {}
    inode = system.get("inode") or {}
    disk_io = system.get("disk_io") or {}
    net_io = system.get("net_io") or {}

    scope = system.get("scope")
    if isinstance(scope, str) and scope in {"host", "cgroup"}:
        _set_labeled_gauge(
            collector,
            "dumb_system_scope",
            "Active DUMB system metrics scope.",
            "scope",
            {scope: 1},
        )

    _set_gauge(
        collector,
        "dumb_system_cpu_usage_percent",
        "Current CPU usage percentage.",
        system.get("cpu_percent"),
    )
    _set_gauge(
        collector,
        "dumb_system_cpu_cores",
        "Available logical CPU cores or container CPU limit.",
        system.get("cpu_count"),
    )

    load_avg = system.get("load_avg") or []
    if isinstance(load_avg, (list, tuple)):
        _set_labeled_gauge(
            collector,
            "dumb_system_load_average",
            "System load average over the selected period.",
            "period",
            dict(zip(("1m", "5m", "15m"), load_avg)),
        )

    _set_labeled_gauge(
        collector,
        "dumb_system_memory_bytes",
        "System memory bytes by state.",
        "state",
        {"total": memory.get("total"), "used": memory.get("used")},
    )
    _set_gauge(
        collector,
        "dumb_system_memory_usage_percent",
        "System memory usage percentage.",
        memory.get("percent"),
    )
    _set_labeled_gauge(
        collector,
        "dumb_system_swap_bytes",
        "Swap bytes by state.",
        "state",
        {"total": swap.get("total"), "used": swap.get("used")},
    )
    _set_gauge(
        collector,
        "dumb_system_swap_usage_percent",
        "Swap usage percentage.",
        swap.get("percent"),
    )
    _set_labeled_gauge(
        collector,
        "dumb_system_primary_filesystem_bytes",
        "Primary filesystem bytes by state.",
        "state",
        {
            "total": disk.get("total"),
            "used": disk.get("used"),
            "free": disk.get("free"),
        },
    )
    _set_gauge(
        collector,
        "dumb_system_primary_filesystem_usage_percent",
        "Primary filesystem usage percentage.",
        disk.get("percent"),
    )
    _set_gauge(
        collector,
        "dumb_system_primary_filesystem_inode_usage_percent",
        "Primary filesystem inode usage percentage.",
        inode.get("percent"),
    )

    _set_counter(
        collector,
        "dumb_system_disk_io_bytes",
        "Cumulative disk I/O bytes by direction.",
        {"read": disk_io.get("read_bytes"), "write": disk_io.get("write_bytes")},
    )
    _set_counter(
        collector,
        "dumb_system_disk_io_operations",
        "Cumulative disk I/O operations by direction.",
        {"read": disk_io.get("read_count"), "write": disk_io.get("write_count")},
    )
    _set_counter(
        collector,
        "dumb_system_network_io_bytes",
        "Cumulative aggregate network I/O bytes by direction.",
        {"sent": net_io.get("sent_bytes"), "received": net_io.get("recv_bytes")},
    )
    _set_counter(
        collector,
        "dumb_system_network_packets",
        "Cumulative aggregate network packets by direction.",
        {
            "sent": net_io.get("sent_packets"),
            "received": net_io.get("recv_packets"),
        },
    )
    _set_counter(
        collector,
        "dumb_system_network_errors",
        "Cumulative aggregate network errors by direction.",
        {"in": net_io.get("errors_in"), "out": net_io.get("errors_out")},
    )
    _set_counter(
        collector,
        "dumb_system_network_drops",
        "Cumulative aggregate network drops by direction.",
        {"in": net_io.get("drops_in"), "out": net_io.get("drops_out")},
    )

    now = time.time()
    boot_time = _number(system.get("boot_time"))
    container_start = _number(system.get("container_start_time"))
    if boot_time is not None:
        _set_gauge(
            collector,
            "dumb_system_uptime_seconds",
            "Host or container system uptime in seconds.",
            max(0, now - boot_time),
        )
    if container_start is not None:
        _set_gauge(
            collector,
            "dumb_container_uptime_seconds",
            "DUMB controller uptime in seconds.",
            max(0, now - container_start),
        )

    registry.register(collector)
    return generate_latest(registry)
