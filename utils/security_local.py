"""Evidence for grouping repeated managed loopback sockets, not traffic direction."""

from collections import defaultdict


def _candidate(row):
    return (
        (row.get("protocol"), row.get("endpoint"))
        in (("TCP", "127.0.0.1"), ("TCP6", "::1"))
        and row.get("local_address") == row.get("endpoint")
        and row.get("state") == "ESTABLISHED"
        and row.get("direction") == row.get("confidence") == "unknown"
        and row.get("scope") == "installation"
        and row.get("managed_socket") is True
        and all(
            type(row.get(k)) is int and row[k] > 0
            for k in ("pid", "start_ticks", "user")
        )
        and all(
            type(row.get(k)) is int and 1024 <= row[k] <= 65535
            for k in ("port", "local_port")
        )
    )


def verified_pair(row):
    """Never promote an older unmarked tuple by port, scope or service name."""
    peer = row.get("local_peer")
    return (
        isinstance(peer, dict)
        and peer.keys() == {"service", "pid", "start_ticks", "user"}
        and isinstance(peer["service"], str)
        and bool(peer["service"])
        and all(
            type(peer[k]) is int and peer[k] > 0 for k in ("pid", "start_ticks", "user")
        )
        and peer["pid"] != row.get("pid")
        and _candidate(row)
    )


def mark_local_peers(inventory, rows, configured_ports):
    """Require two owned endpoints and a unique listener in this same sample."""
    listeners = defaultdict(list)
    connections = defaultdict(list)
    for row in rows:
        if row["protocol"] not in ("TCP", "TCP6"):
            continue
        if row["direction"] == "listener":
            listeners[row["local_port"]].append(row)
        else:
            key = (
                row["protocol"],
                row["local_address"],
                row["local_port"],
                row["endpoint"],
                row["port"],
            )
            connections[key].append(row)

    def managed(row):
        pid = row["pid"]
        process = inventory.rows[pid]
        name = inventory.service_names.get(pid)
        profile = inventory.profiles.get(name, ("", {}))[1]
        manifest = inventory.managed.get(pid, {})
        return (
            row.get("managed_socket") is True
            and not row.get("rule")
            and not row.get("context")
            and len(inventory.fds[row["key"].rsplit(":", 1)[1]]) == 1
            and process["parent"] == inventory.pid
            and process.get("image_id")
            and process["user"] == inventory.config.get("puid")
            and process["group"] == inventory.config.get("pgid")
            and profile.get("enabled") is True
            and manifest.get("managed_service") is True
            and manifest.get("start_time")
            and inventory._service(pid) == (name, "managed")
        )

    for (proto, local, port, remote, peer_port), sources in connections.items():
        if len(sources) != 1 or not _candidate(sources[0]) or port in listeners:
            continue
        reverse = connections.get((proto, remote, peer_port, local, port), ())
        bound = listeners.get(peer_port, ())
        if len(reverse) != 1 or len(bound) != 1:
            continue
        source, peer, listener = sources[0], reverse[0], bound[0]
        if (
            peer["state"] != "ESTABLISHED"
            or peer["direction"] != "inbound"
            or peer["pid"] != listener["pid"]
            or peer["pid"] == source["pid"]
            or listener["protocol"] != proto
            or not all(managed(r) for r in (source, peer, listener))
        ):
            continue
        profile = inventory.profiles[inventory.service_names[peer["pid"]]][1]
        if peer_port in configured_ports(profile):
            source["local_peer"] = {
                k: peer[k] for k in ("service", "pid", "start_ticks", "user")
            }
