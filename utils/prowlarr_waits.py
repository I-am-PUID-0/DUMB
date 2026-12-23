"""Read-only launch view of obsolete generated local Arr ping dependencies."""

from copy import deepcopy

_ARRS = ("sonarr", "radarr", "lidarr", "sportarr", "whisparr")
_LOCAL = {"127.0.0.1", "localhost", "::1", "[::1]"}


def effective_prowlarr_waits(wait_entries, config_getter):
    """Ignore only exact generated pings whose managed owners are disabled.

    Extra row fields denote custom probes. External, unknown and ambiguous
    endpoints remain authoritative. Saved configuration and migration bindings
    are never rewritten, including during a prepared recovery start.
    """
    if not isinstance(wait_entries, list):
        return deepcopy(wait_entries)
    owners = {}
    for family in _ARRS:
        section = config_getter(family) or {}
        if not isinstance(section, dict):
            continue
        instances = section.get("instances") or {}
        if not isinstance(instances, dict):
            continue
        for instance in instances.values():
            if not isinstance(instance, dict):
                continue
            host = instance.get("host") or "127.0.0.1"
            port = instance.get("port")
            if (
                not isinstance(host, str)
                or host.lower() not in _LOCAL
                or isinstance(port, bool)
                or not (
                    type(port) is int
                    or isinstance(port, str)
                    and port.isascii()
                    and port.isdecimal()
                )
                or not 1 <= int(port) <= 65535
            ):
                continue
            base = instance.get("base_url") or instance.get("url_base") or ""
            if not isinstance(base, str):
                continue
            base = base.strip()
            if any(char in base for char in "?#\\\r\n"):
                continue
            base = "" if base in {"", "/"} else "/" + base.lstrip("/")
            url = f"http://{host}:{port}{base}/ping"
            # An unknown enable value must not authorize removing a dependency.
            enabled = instance.get("enabled")
            owners.setdefault(url, []).append(enabled is False)
    return [
        deepcopy(entry)
        for entry in wait_entries
        if not (
            isinstance(entry, dict)
            and set(entry) == {"url"}
            and isinstance(entry["url"], str)
            and entry["url"] in owners
            and all(owners[entry["url"]])
        )
    ]
