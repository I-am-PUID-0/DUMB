"""Narrow evidence rules for listeners owned by specific managed services."""

from collections import defaultdict
import ipaddress


def valid_port(value):
    return type(value) is int and 1 <= value <= 65535


def traefik_api_port(settings):
    # setup_traefik writes entryPoints.traefik.address = :<web port + 1>.
    # Never infer from a default or a stale/unsynchronised web address.
    web = settings.get("port")
    entries = settings.get("entrypoints")
    if not valid_port(web) or web == 65535 or not isinstance(entries, dict):
        return None
    entry = entries.get("web")
    address = entry.get("address") if isinstance(entry, dict) else None
    if not isinstance(address, str):
        return None
    host, sep, number = address.rpartition(":")
    if not sep or number != str(web):
        return None
    if host:
        try:
            if host.startswith("[") and host.endswith("]"):
                ipaddress.IPv6Address(host[1:-1])
            else:
                ipaddress.IPv4Address(host)
        except ValueError:
            return None
    return web + 1


def silo_compatibility(settings):
    # Match the validated launch settings, not optional environment overrides.
    port = settings.get("port")
    jf = settings.get("jellyfin_port")
    books = settings.get("audiobookshelf_port")
    if not all(valid_port(value) for value in (port, jf, books)):
        return {}
    if len({port, jf, books}) != 3:
        return {}
    return {
        jf: "Configured Silo Jellyfin compatibility listener",
        books: "Configured Silo Audiobookshelf compatibility listener",
    }


def _loopback(address):
    ip = ipaddress.ip_address(address)
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def probe_listeners(sockets, children):
    """Map exact native listener sockets to same-sample direct FFprobe evidence.

    A connected child may be visible before the server accepts its socket.
    An observed reverse socket, however, must agree with the attributed pair.
    """
    # Unpaired sockets can carry *adjacent* context only if this sample
    # shows no other client, accepted peer or competing listener at all.
    connected = set()
    listeners = defaultdict(set)
    clients = defaultdict(set)
    accepted = defaultdict(set)
    unrelated_clients = set()
    wildcards = set()
    for pid, inode, proto, status, local, remote in sockets:
        if proto not in ("TCP", "TCP6"):
            continue
        if status == "0A":
            if local[0] in {"0.0.0.0", "::"}:
                wildcards.add(local[1])
            elif _loopback(local[0]) and local[1]:
                listeners[proto, local].add((pid, inode))
        elif remote[1] and local[1]:
            connected.update(((proto, local), (proto, remote)))
            if status != "01":
                continue
            if _loopback(remote[0]):
                if pid in children and _loopback(local[0]):
                    clients[proto, remote].add((children[pid], local))
                else:
                    unrelated_clients.add((proto, remote))
            if _loopback(local[0]):
                accepted[proto, local].add((pid, remote))

    contexts = {}
    unpaired = set()
    for key, owners in listeners.items():
        if len(owners) != 1 or key[1][1] in wildcards:
            continue
        if key not in connected:
            unpaired.update(owners)
            continue
        if key in unrelated_clients or not clients[key]:
            continue
        owner, inode = next(iter(owners))
        if any(parent != owner for parent, _ in clients[key]):
            continue
        if not accepted[key].issubset(clients[key]):
            continue
        evidence = "paired sockets" if accepted[key] else "accepted peer not sampled"
        contexts[owner, inode] = (
            f"InfiniDysk 2: direct FFprobe child connected to this loopback listener ({evidence})"
        )
    return contexts, unpaired
