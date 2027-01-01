"""Private DUMB Agent v1 protocol. One bounded JSON exchange per pinned TLS session."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import ssl
import stat
import struct
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

SUPPORTS_CONDITIONAL_ROLLBACK = True
MAX_FRAME = 16384
READ = {"visibility", "status", "metrics", "logs"}
CHANGE = {"probe", "adopt", "start", "stop", "restart", "deploy", "update", "rollback"}
ACTIONS = {
    "storage": {"visibility", "probe"},
    "docker": (READ | CHANGE) - {"visibility", "probe"},
}
NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
DIGEST = re.compile("[a-f0-9]{64}")
ERRORS = {
    "offline",
    "unauthorized",
    "incompatible",
    "conflict",
    "unavailable",
    "uncertain",
    "invalid",
}


class AgentError(Exception):
    """Only the bounded error code, never the upstream diagnostic, is public."""

    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in ERRORS else "unavailable"
        super().__init__(self.code)


def require(condition, code="invalid"):
    if not condition:
        raise AgentError(code)


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def decode(raw):
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=lambda _: require(False),
        )
    except (ValueError, RecursionError):
        pass
    raise AgentError("invalid")


def encode(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def check_version(obj):
    require(isinstance(obj, dict))
    require(type(obj.get("version")) is int and obj["version"] == 1, "incompatible")


@contextmanager
def private_directory(path):
    """Use a trusted local operator path, never a value from a remote request."""
    path = Path(path)
    require(path.is_absolute() and path.name and ".." not in path.parts, "unauthorized")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            info = os.fstat(directory)
            require(
                info.st_uid in (0, os.geteuid())
                and (not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX),
                "unauthorized",
            )
            previous = directory
            directory = os.open(part, flags, dir_fd=previous)
            os.close(previous)
        info = os.fstat(directory)
        require(
            info.st_uid == os.geteuid() and info.st_mode == stat.S_IFDIR | 0o700,
            "unauthorized",
        )
        yield directory
    finally:
        os.close(directory)


@contextmanager
def private_file(directory, name, limit=65536):
    require(isinstance(name, str) and "/" not in name and name not in ("", ".", ".."))
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=directory,
    )
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        require(
            info.st_uid == os.geteuid()
            and info.st_mode == stat.S_IFREG | 0o600
            and info.st_nlink == 1
            and 0 < info.st_size <= limit,
            "unauthorized",
        )
        yield handle
        require(os.fstat(fd).st_ctime_ns == info.st_ctime_ns, "conflict")


def load(directory, name, limit=65536):
    with private_file(directory, name, limit) as handle:
        info = os.fstat(handle.fileno())
        raw = handle.read(limit + 1)
        require(len(raw) == info.st_size, "conflict")
        return raw, (info.st_dev, info.st_ino, info.st_ctime_ns)


def peer(directory):
    raw, identity = load(directory, "peer.json", 2048)
    record = decode(raw)
    check_version(record)
    require(set(record) == {"version", "node", "address", "port", "peer_sha256"})
    require(matches(NAME, record["node"]) and matches(DIGEST, record["peer_sha256"]))
    require(type(record["port"]) is int and 1024 <= record["port"] <= 65535)
    address = record["address"]
    require(isinstance(address, str) and "%" not in address)
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        ip = None
    require(
        ip
        and not (
            ip.is_multicast
            or ip.is_link_local
            or ip.is_unspecified
            or getattr(ip, "ipv4_mapped", None)
        )
    )
    return record, identity


def tls(directory, *, server):
    context = ssl.SSLContext(
        ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
    )
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    if not server:
        context.check_hostname = True
        context.hostname_checks_common_name = False
    ca, _ = load(directory, "ca.pem")
    context.load_verify_locations(cadata=ca.decode("ascii"))
    with ExitStack() as files:
        cert, key = [
            files.enter_context(private_file(directory, name))
            for name in ("cert.pem", "key.pem")
        ]
        # Never prompt the server process for a passphrase.
        context.load_cert_chain(
            f"/proc/self/fd/{cert.fileno()}",
            f"/proc/self/fd/{key.fileno()}",
            password=lambda: b"",
        )
    return context


def authenticate(channel, record):
    certificate = channel.getpeercert(binary_form=True)
    require(
        certificate
        and hmac.compare_digest(
            hashlib.sha256(certificate).hexdigest(), record["peer_sha256"]
        ),
        "unauthorized",
    )


def _exact(channel, size, deadline):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        channel.settimeout(remaining)
        chunk = channel.recv(size - len(data))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


def receive(channel, timeout):
    deadline = time.monotonic() + timeout
    size = struct.unpack("!I", _exact(channel, 4, deadline))[0]
    require(0 < size <= MAX_FRAME)
    return decode(_exact(channel, size, deadline))


def send(channel, obj):
    data = encode(obj)
    require(len(data) <= MAX_FRAME)
    channel.settimeout(5)
    channel.sendall(struct.pack("!I", len(data)) + data)


def target(row, *, policy=False):
    require(isinstance(row, dict) and matches(NAME, row.get("id")))
    kind = row.get("kind")
    require(isinstance(kind, str) and kind in ACTIONS)
    fields = {"id", "kind", "actions"}
    if policy and kind == "storage":
        fields |= {"source", "destination"}
        require(
            matches(NAME, row.get("source"))
            and matches(NAME, row.get("destination"))
            and row["source"] != row["destination"]
        )
    require(set(row) == fields)
    actions = row["actions"]
    require(
        isinstance(actions, list)
        and 0 < len(actions) <= len(ACTIONS[kind])
        and all(
            isinstance(action, str) and action in ACTIONS[kind] for action in actions
        )
        and len(set(actions)) == len(actions)
    )
    return {"id": row["id"], "kind": kind, "actions": actions}


def inventory(value):
    check_version(value)
    require(
        set(value) == {"version", "node", "arch", "targets"}
        and matches(NAME, value["node"])
    )
    require(value["arch"] in ("arm64", "amd64", "other"))
    rows = value["targets"]
    require(isinstance(rows, list) and len(rows) <= 32)
    for row in rows:
        target(row)
    require(len({row["id"] for row in rows}) == len(rows))
    return value


def result(action, value):
    """Reject unknown fields even from an authenticated host."""
    require(isinstance(value, dict))

    def count(name):
        number = value.get(name)
        return type(number) is int and 0 <= number < 2**63

    if action in ("probe", "visibility"):
        require(
            set(value)
            == {
                "source",
                "destination",
                "same_mount",
                "same_device",
                "hardlink",
                "symlink",
                "cleanup_complete",
            }
        )
        states = ("verified", "unknown", "missing", "blocked", "unsupported")
        for key in ("source", "destination"):
            obj = value[key]
            require(
                isinstance(obj, dict)
                and set(obj) == {"directory", "write", "readback"}
                and all(item in states for item in obj.values())
            )
        require(value["hardlink"] in states and value["symlink"] in states)
        require(
            type(value["cleanup_complete"]) is bool
            and all(
                value[key] is None or type(value[key]) is bool
                for key in ("same_device", "same_mount")
            )
        )
    elif action == "metrics":
        require(
            set(value) == {"cpu_percent", "memory_bytes"}
            and count("memory_bytes")
            and type(value["cpu_percent"]) in (float, int)
            and 0 <= value["cpu_percent"] <= 1000000
        )
    elif action == "logs":
        require(
            set(value) == {"lines", "errors", "warnings", "truncated"}
            and all(count(name) for name in ("lines", "errors", "warnings"))
            and type(value["truncated"]) is bool
        )
    else:
        fields = {"state", "adopted", "compose", "health"}
        if action != "status":
            fields.add("outcome")
            require(value.get("outcome") in ("applied", "rolled_back"))
        require(set(value) == fields)
        require(
            value["state"]
            in (
                "running",
                "created",
                "paused",
                "restarting",
                "removing",
                "exited",
                "dead",
                "missing",
                "unknown",
            )
        )
        require(
            value["health"] in ("healthy", "starting", "unhealthy", "unknown")
            and all(type(value[key]) is bool for key in ("adopted", "compose"))
        )
    return value
