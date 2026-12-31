"""One-shot, unprivileged projection of the managed InfiniDysk 2 provider pool.

Run in isolated Python with no inherited environment, a hard parent deadline
and no redirects. The only output is numeric endpoints (never hostnames), port,
limit and pool size. Neither credentials nor native response bodies leave here.
"""

from enum import IntEnum
import http.client
import ipaddress
import json
import os
import re
import socket
from pathlib import Path
import stat
import sys
import time


class ProbeStatus(IntEnum):
    """Only these fixed exit codes cross the reader boundary on failure."""

    UNAVAILABLE = 1
    SETTINGS = 20
    IDENTITY = 21
    STALE = 22
    CONNECTING = 23
    DNS = 24
    TIMEOUT = 25


class _ProbeFailure(ValueError):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def _key(directory):
    path = Path(directory)
    if not path.is_absolute() or path.anchor != "/" or ".." in path.parts:
        raise ValueError
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(
            ".dumb-native-auth.json",
            os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK,
            dir_fd=parent,
        )
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 8192
        ):
            raise ValueError
        key = json.loads(handle.read(8193))["api_key"]
        if (
            not isinstance(key, str)
            or not 32 <= len(key) <= 256
            or not all(33 <= ord(c) <= 126 for c in key)
        ):
            raise ValueError
        return key


def _owns_peer(request, client_port):
    # Check the *accepted* socket, not just a listener which could have
    # been replaced between sampling and connect. The client is already pinned.
    proc = Path("/proc") / str(request["pid"])
    server = f"0100007F:{request['port']:04X}"
    client = f"0100007F:{client_port:04X}"
    with open("/proc/self/net/tcp", encoding="ascii") as table:
        next(table)
        for line in table:
            fields = line.split()
            if fields[1:4] == [server, client, "01"]:
                inode = fields[9]
                break
        else:
            return False
    if not inode.isdecimal() or inode == "0":
        return False
    with os.scandir(proc / "fd") as handles:
        for entry in handles:
            try:
                if os.readlink(entry.path) != f"socket:[{inode}]":
                    continue
            except FileNotFoundError:
                continue
            fields = (proc / "stat").read_bytes().rsplit(b")", 1)[1].split()
            return (
                int(fields[19]) == request["ticks"]
                and os.readlink(proc / "exe") == request["image"]
            )
    return False


def _get(request, path):
    connection = http.client.HTTPConnection("127.0.0.1", request["port"], timeout=0.4)
    try:
        connection.connect()
        # Do not permit http.client to reconnect to an unchecked peer.
        connection.auto_open = False
        client_port = connection.sock.getsockname()[1]
        for _ in range(4):
            if _owns_peer(request, client_port):
                break
            time.sleep(0.01)
        else:
            raise PermissionError
        connection.request(
            "GET",
            path,
            headers={"X-Api-Key": _key(request["data"]), "Connection": "close"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise _ProbeFailure(ProbeStatus.UNAVAILABLE)
        data = response.read(262145)
        if len(data) > 262144:
            raise ValueError
        return json.loads(data)
    finally:
        connection.close()


def _resolve(names):
    """Use only absolute DNS names from verified settings, never observed peers."""
    if not isinstance(names, list) or not 1 <= len(names) <= 8:
        raise ValueError
    canonical = []
    for name in names:
        if not isinstance(name, str) or not name.isascii():
            raise ValueError
        host = name.removesuffix(".").lower()
        labels = host.split(".")
        if (
            len(host) > 253
            or len(labels) < 2
            or not labels[-1].isalpha()
            or labels[-1] in {"local", "localhost", "onion", "arpa"}
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in labels
            )
        ):
            raise ValueError
        canonical.append(host + ".")
    answers = {}
    for host in dict.fromkeys(canonical):
        try:
            addresses = sorted(
                {
                    str(ipaddress.ip_address(item[4][0]))
                    for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                }
            )
        except TimeoutError:
            raise
        except (OSError, ValueError, IndexError, TypeError):
            raise _ProbeFailure(ProbeStatus.DNS) from None
        if not 1 <= len(addresses) <= 32:
            raise _ProbeFailure(ProbeStatus.DNS)
        answers[host] = addresses
    return [answers[name] for name in canonical]


def _project(config, live, now, *, resolve=False):
    # An optional enrichment is never evidence if the native service
    # cannot positively identify a fresh, coherent set of provider pools.
    settings = config["settings"]
    if (
        config["restart_required"] is not False
        or settings["network"]["provider_proxy"]["enabled"] is not False
    ):
        raise ValueError
    at = live["at"]
    if type(at) is not int or not 0 <= now - at <= 6000:
        raise _ProbeFailure(ProbeStatus.STALE)
    providers = settings["providers"]
    pools = live["providers"]
    if (
        not isinstance(providers, list)
        or not isinstance(pools, list)
        or not 1 <= len(pools) <= len(providers) <= 64
    ):
        raise ValueError
    by_id = {p["key"]: p for p in pools}
    if len(by_id) != len(pools):
        raise ValueError
    result = []
    names = {}
    for provider in providers:
        if provider["enabled"] is False:
            continue
        if (
            provider["enabled"] is not True
            or not isinstance(provider["id"], str)
            or not provider["id"]
        ):
            raise ValueError
        pool = by_id.pop(provider["id"])
        limit, port, count = provider["max_connections"], provider["port"], pool["live"]
        if (
            type(port) is not int
            or not 1 <= port <= 65535
            or type(limit) is not int
            or not 1 <= limit <= 65535
            or type(pool["max_connections"]) is not int
            or pool["max_connections"] != limit
            or type(count) is not int
            or not 0 <= count <= limit
            or type(pool["connecting"]) is not int
            or pool["connecting"] < 0
        ):
            raise ValueError
        if pool["connecting"]:
            raise _ProbeFailure(ProbeStatus.CONNECTING)
        host = provider["hostname"]
        if not isinstance(host, str) or not host or "%" in host:
            raise ValueError
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            address = None
            if resolve:
                names[len(result)] = host
        result.append([address, port, limit, count])
    if by_id or not result:
        raise ValueError
    if names:
        for index, addresses in zip(names, _resolve(list(names.values())), strict=True):
            result[index][0] = addresses
    return result


def project(request):
    if not os.geteuid() or not os.getegid() or os.getgroups():
        raise PermissionError
    if set(request) == {"names"}:
        return _resolve(request["names"])
    first = _get(request, "/api/v1/settings")
    live = _get(request, "/api/v1/live")
    last = _get(request, "/api/v1/settings")
    if not first["revision"] or first["revision"] != last["revision"]:
        raise _ProbeFailure(ProbeStatus.STALE)
    return _project(
        last, live, int(time.time() * 1000), resolve=request.get("resolve") is True
    )


def main():
    """Never transmit upstream responses, exception text, paths or auth material."""
    try:
        json.dump(project(json.load(sys.stdin)), sys.stdout)
        return 0
    except _ProbeFailure as error:
        return error.status
    except TimeoutError:
        return ProbeStatus.TIMEOUT
    except PermissionError:
        return ProbeStatus.IDENTITY
    except (ValueError, KeyError, TypeError):
        return ProbeStatus.SETTINGS
    except Exception:
        return ProbeStatus.UNAVAILABLE


if __name__ == "__main__":
    sys.exit(main())
