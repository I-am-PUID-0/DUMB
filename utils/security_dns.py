"""Local, numeric resolver evidence only. No lookups or packet inspection."""

import os
from pathlib import Path
import stat

RESOLV_CONF = Path("/etc/resolv.conf")
_ROOT_UID = 0
_LIMIT = 16384
_DOCKER_RESOLVER = "127.0.0.11"


def configured():
    """Check the controller's Docker resolver file once per candidate snapshot."""
    try:
        fd = os.open(RESOLV_CONF, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(fd)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != _ROOT_UID
                or before.st_mode & 0o022
                or before.st_size > _LIMIT
            ):
                return False
            content = handle.read(_LIMIT + 1)
            after = RESOLV_CONF.lstat()
            if (
                len(content) != before.st_size
                or not os.path.samestat(before, after)
                or before.st_ctime_ns != after.st_ctime_ns
            ):
                return False
    except OSError:
        return False
    return any(
        line.partition(b"#")[0].partition(b";")[0].split()
        == [b"nameserver", _DOCKER_RESOLVER.encode()]
        for line in content.splitlines()
    )


def resolver_peer(row):
    """A connected UDP socket is not evidence of a particular query or direction."""
    return (
        row.get("protocol") == "UDP"
        and row.get("state") == "PEER"
        and row.get("scope") == "host-local"
        and row.get("direction") == row.get("confidence") == "unknown"
        and row.get("endpoint") == _DOCKER_RESOLVER
        and row.get("port") == 53
        and row.get("local_address") == "127.0.0.1"
        and type(row.get("local_port")) is int
        and 1024 <= row["local_port"] <= 65535
        and all(
            type(row.get(k)) is int and row[k] > 0
            for k in ("user", "pid", "start_ticks")
        )
    )
