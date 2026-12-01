#!/usr/bin/env python3
"""Tune only a verified managed native FUSE mount from a private kernel view.

This standalone root child never runs the controller or native application code.
Its unprivileged settings reader stays in the original network namespace and
returns only two numeric settings and a revision over a private inherited socket.
"""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import http.client

STATE = "/run/dumb-infinidysk-fuse-tuning"
KEYS = ("read_ahead_kb", "max_background", "congestion_threshold")
OPATH = os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW
MAGIC = {"proc": 0x9FA0, "sysfs": 0x62656572, "fusectl": 0x65735543}


class Refused(RuntimeError):
    pass


class Absent(Refused):
    """An unambiguously stopped/absent target; a timer may safely skip it."""


def require(condition, message):
    if not condition:
        raise Refused(message)


def identity(fd):
    value = os.fstat(fd)
    return [
        value.st_dev,
        value.st_ino,
        stat.S_IFMT(value.st_mode),
        value.st_uid,
        value.st_gid,
    ]


def fs_magic(fd):
    buffer = ctypes.create_string_buffer(256)
    libc = ctypes.CDLL(None, use_errno=True)
    require(libc.fstatfs(fd, buffer) == 0, "Cannot verify kernel filesystem.")
    return ctypes.c_long.from_buffer(buffer).value & 0xFFFFFFFF


def open_tree(path, stack, protected_uid=None):
    """No symlink component, including the final directory."""
    require(
        path.startswith("/") and ".." not in PurePosixPath(path).parts,
        "Invalid fixed path.",
    )
    fd = os.open("/", OPATH | os.O_DIRECTORY)
    stack.callback(os.close, fd)
    if protected_uid is not None:
        require(
            os.fstat(fd).st_uid == protected_uid and not os.fstat(fd).st_mode & 0o022,
            "Private path ancestor is shared-writable or foreign-owned.",
        )
    for part in PurePosixPath(path).parts[1:]:
        fd = os.open(part, OPATH | os.O_DIRECTORY, dir_fd=fd)
        stack.callback(os.close, fd)
        if protected_uid is not None:
            require(
                os.fstat(fd).st_uid == protected_uid
                and not os.fstat(fd).st_mode & 0o022,
                "Private path ancestor is shared-writable or foreign-owned.",
            )
    return fd


def read_at(parent, leaf, limit=65536):
    fd = os.open(leaf, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent)
    try:
        require(
            stat.S_ISREG(os.fstat(fd).st_mode),
            "Expected a regular kernel/private file.",
        )
        data = bytearray()
        while len(data) <= limit:
            chunk = os.read(fd, min(8192, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        require(len(data) <= limit, "Observation exceeds its bound.")
        return data.decode("utf-8", errors="strict")
    finally:
        os.close(fd)


def private_file(fd, uid=0):
    value = os.fstat(fd)
    require(
        stat.S_ISREG(value.st_mode)
        and value.st_uid == uid
        and stat.S_IMODE(value.st_mode) == 0o600
        and value.st_nlink == 1,
        "Private file must be a directly owned, single-link mode0600 file.",
    )


def file_fingerprint(value):
    # Reading a relatime file may update atime without changing its contents.
    return tuple(
        getattr(value, field)
        for field in (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_uid",
            "st_gid",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
    )


def normalize_native_projection(value, page_size=None):
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "fuse_max_readahead_kb",
            "fuse_max_background",
            "revision",
            "restart_required",
        },
        "Malformed native performance projection.",
    )
    require(value["restart_required"] is False, "Native policy has a pending restart.")
    revision = value["revision"]
    require(
        isinstance(revision, str)
        and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", revision)
        is not None
        and str(uuid.UUID(revision)) == revision,
        "Native settings revision is invalid.",
    )
    readahead, background = value["fuse_max_readahead_kb"], value["fuse_max_background"]
    require(
        type(readahead) is int
        and 128 <= readahead <= 65536
        and type(background) is int
        and 1 <= background <= 1024,
        "Native performance policy exceeds bounds.",
    )
    page = os.sysconf("SC_PAGE_SIZE") if page_size is None else page_size
    require(
        type(page) is int and page >= 1024 and page % 1024 == 0,
        "Host page size is unsupported.",
    )
    rounded = ((readahead * 1000 + page - 1) // page) * page
    require(rounded <= 64 * 1024 * 1024, "Rounded native readahead exceeds64MiB.")
    return dict(zip(KEYS, (rounded // 1024, background, background * 3 // 4)))


def fd_mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as handle:
        raw = handle.read(4097)
    match = re.search(r"^mnt_id:\s*([0-9]+)$", raw, re.M)
    require(len(raw) <= 4096 and match is not None, "Cannot pin kernel mount identity.")
    return int(match[1])


def kernel_reopen(pin, flags):
    # Explicit kernel magic link: never a user-provided pathname. A fresh open
    # description is essential: fusectl files are nonseekable and reject ppos>0.
    fd = os.open(f"/proc/self/fd/{pin}", flags | os.O_CLOEXEC)
    try:
        require(
            identity(fd) == identity(pin) and fd_mount_id(fd) == fd_mount_id(pin),
            "Pinned control reopened as a different object.",
        )
        return fd
    except BaseException:
        os.close(fd)
        raise


class Control:
    def __init__(self, parent, name, stack, filesystem, owner):
        self.parent, self.name = parent, name
        self.fd = os.open(name, OPATH, dir_fd=parent)
        stack.callback(os.close, self.fd)
        self.object = identity(self.fd)
        self.mount_id = fd_mount_id(self.fd)
        require(
            self.object[2] == stat.S_IFREG
            and self.object[3] == owner
            and fs_magic(self.fd) == MAGIC[filesystem],
            "Control is not the expected kernel-owned leaf.",
        )

    def recheck(self):
        fresh = os.open(self.name, OPATH, dir_fd=self.parent)
        try:
            require(
                identity(fresh) == self.object and fd_mount_id(fresh) == self.mount_id,
                "Kernel control was replaced.",
            )
        finally:
            os.close(fresh)

    def read(self):
        fd = kernel_reopen(self.fd, os.O_RDONLY)
        try:
            raw = os.read(fd, 65)
            require(
                re.fullmatch(rb"[0-9]{1,10}\n?", raw) is not None,
                "Invalid numeric kernel control.",
            )
            return int(raw)
        finally:
            os.close(fd)

    def write(self, value):
        fd = kernel_reopen(self.fd, os.O_WRONLY)
        try:
            payload = f"{value}\n".encode("ascii")
            require(
                os.write(fd, payload) == len(payload),
                "Kernel control write was incomplete.",
            )
        finally:
            os.close(fd)


@dataclass
class Observation:
    identity: dict
    controls: dict
    verify: object
    source: object = None

    def recheck(self):
        self.verify()
        for control in self.controls.values():
            control.recheck()

    def values(self):
        return {key: self.controls[key].read() for key in KEYS}


class Journal:
    def __init__(self, directory=STATE, uid=0):
        # Constructor substitution is a test seam, not a CLI/deployment selector.
        self.directory, self.uid, self.fd = directory, uid, None

    @contextmanager
    def locked(self, writable):
        self.fd = None
        with ExitStack() as stack:
            parent = open_tree(
                str(PurePosixPath(self.directory).parent),
                stack,
                protected_uid=0 if self.uid == 0 else None,
            )
            leaf = PurePosixPath(self.directory).name
            if writable:
                try:
                    os.mkdir(leaf, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            try:
                self.fd = os.open(
                    leaf,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=parent,
                )
            except FileNotFoundError:
                yield self
                return
            stack.callback(os.close, self.fd)
            info = os.fstat(self.fd)
            require(
                info.st_uid == self.uid and stat.S_IMODE(info.st_mode) == 0o700,
                "State directory ownership/mode changed.",
            )
            try:
                lock = os.open(
                    "lock",
                    os.O_RDWR
                    | os.O_NOFOLLOW
                    | os.O_CLOEXEC
                    | (os.O_CREAT if writable else 0),
                    0o600,
                    dir_fd=self.fd,
                )
            except FileNotFoundError:
                require(not writable, "State lock is missing.")
                yield self
                return
            stack.callback(os.close, lock)
            private_file(lock, self.uid)
            try:
                fcntl.flock(
                    lock, (fcntl.LOCK_EX if writable else fcntl.LOCK_SH) | fcntl.LOCK_NB
                )
            except BlockingIOError:
                raise Refused("Another tuning helper owns the state lock.") from None
            yield self

    def load(self):
        if self.fd is None:
            return None
        try:
            fd = os.open(
                "state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self.fd
            )
        except FileNotFoundError:
            return None
        try:
            private_file(fd, self.uid)
            before = file_fingerprint(os.fstat(fd))
            raw = os.read(fd, 65537)
            require(
                len(raw) <= 65536 and file_fingerprint(os.fstat(fd)) == before,
                "State changed or exceeds its bound.",
            )
            record = json.loads(raw)
            require(
                record.get("schema") == 1
                and record.get("status")
                in {"applying", "applied", "rolling_back", "rolled_back", "conflict"},
                "State schema is unrecognized.",
            )
            return record
        finally:
            os.close(fd)

    def save(self, record):
        require(self.fd is not None, "State directory is unavailable.")
        raw = (
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        require(len(raw) <= 65536, "State exceeds its bound.")
        temporary = ".state-" + os.urandom(12).hex()
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=self.fd,
        )
        try:
            with os.fdopen(fd, "wb", closefd=False) as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(fd)
            os.rename(temporary, "state.json", src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            os.close(fd)
            try:
                os.unlink(temporary, dir_fd=self.fd)
            except FileNotFoundError:
                pass


def valid_values(values):
    require(
        isinstance(values, dict)
        and set(values) == set(KEYS)
        and all(type(value) is int for value in values.values()),
        "Malformed control receipt.",
    )
    require(
        0 <= values["read_ahead_kb"] <= 65536
        and 1 <= values["max_background"] <= 1024
        and 0 <= values["congestion_threshold"] <= values["max_background"],
        "Baseline or desired values exceed rollback bounds.",
    )


def write_checked(observation, key, expected, desired, source_guard=None):
    observation.recheck()
    if source_guard is not None:
        source_guard()
        observation.recheck()
    control = observation.controls[key]
    require(
        control.read() == expected,
        "Control changed before write; operator conflict preserved.",
    )
    control.write(desired)
    observation.recheck()
    require(
        control.read() == desired, "Control readback did not match; inspect receipt."
    )


def expected_values(record):
    baseline, desired = record["before"], record["desired"]
    start = record.get("from", baseline)
    valid_values(baseline)
    valid_values(start)
    valid_values(desired)
    require(
        set(record["order"]) == set(KEYS) and len(record["order"]) == 3,
        "Malformed transaction order.",
    )
    completed = record["completed"]
    require(
        isinstance(completed, list)
        and len(completed) == len(set(completed))
        and set(completed) <= set(KEYS)
        and record["pending"] in (*KEYS, None),
        "Malformed partial receipt.",
    )
    restored = record.get("rollback_completed", [])
    require(
        isinstance(restored, list)
        and len(restored) == len(set(restored))
        and set(restored) <= set(KEYS),
        "Malformed rollback progress.",
    )
    return {
        key: (
            baseline[key]
            if key in restored
            else desired[key] if key in completed else start[key]
        )
        for key in KEYS
    }


def receipt_values(record, actual):
    expected = expected_values(record)
    for index, key in enumerate((record["pending"], record.get("rollback_pending"))):
        require(key in (*KEYS, None), "Malformed pending control.")
        if key is not None:
            allowed = {
                record.get("from", record["before"])[key],
                record["desired"][key],
            }
            if index == 1:
                allowed.add(record["before"][key])
            require(
                actual[key] in allowed,
                "Interrupted write conflicts with operator state.",
            )
            expected[key] = actual[key]
    return expected


def rollback(observation, journal, record):
    require(
        record["observation"] == observation.identity,
        "Rollback observation changed; old numeric IDs will not be reused.",
    )
    observation.recheck()
    actual = observation.values()
    require(
        actual == receipt_values(record, actual),
        "Rollback conflicts with changed control values.",
    )
    record["status"] = "rolling_back"
    journal.save(record)
    for key in reversed(record["order"]):
        value = record["before"][key]
        if actual[key] != value:
            record["rollback_pending"] = key
            journal.save(record)
            write_checked(observation, key, actual[key], value)
            actual[key] = value
        if key not in record.setdefault("rollback_completed", []):
            record["rollback_completed"].append(key)
        record["completed"] = [name for name in record["completed"] if name != key]
        if record["pending"] == key:
            record["pending"] = None
        if record.get("rollback_pending") == key:
            record["rollback_pending"] = None
        journal.save(record)
    record["status"] = "rolled_back"
    journal.save(record)
    return {"status": "rolled_back", "values": actual}


def execute(action, policy, backend, journal):
    writable = action != "check"
    try:
        with backend.observe(policy) as observation:
            with journal.locked(writable):
                old = journal.load()
                observation.recheck()
                before = observation.values()
                valid_values(before)
                same = bool(old and old["observation"] == observation.identity)
                if action == "rollback":
                    require(
                        old is not None, "No saved observation exists for rollback."
                    )
                    return rollback(observation, journal, old)
                snapshot = None
                if policy.source == "native":
                    require(
                        observation.source is not None,
                        "Verified native source is unavailable.",
                    )
                    snapshot = observation.source.read()
                    desired = normalize_native_projection(snapshot)
                else:
                    desired = policy.desired()
                if same:
                    expected = receipt_values(old, before)
                    require(
                        before == expected,
                        "Same-object operator change conflicts with saved receipt.",
                    )
                    if old["status"] != "rolled_back" and old["desired"] != desired:
                        require(
                            policy.source == "native" and old["status"] == "applied",
                            "Policy changed during a transaction or fixed policy; review rollback first.",
                        )
                    if old["status"] == "applied" and old["desired"] == desired:
                        return {"status": "unchanged", "values": before}
                    require(
                        old["status"] not in {"conflict", "rolling_back"},
                        "Prior failure or interrupted rollback requires explicit review/rollback.",
                    )
                if action == "check":
                    return {
                        "status": "would_apply",
                        "values": before,
                        "desired": desired,
                        "same_observation": same,
                    }
                if same and old["status"] == "applying":
                    record = old
                    if record["pending"] is not None:
                        key = record["pending"]
                        if (
                            before[key] == desired[key]
                            and key not in record["completed"]
                        ):
                            record["completed"].append(key)
                        record["pending"] = None
                else:
                    order = ["read_ahead_kb"] + (
                        ["congestion_threshold", "max_background"]
                        if desired["max_background"] < before["max_background"]
                        else ["max_background", "congestion_threshold"]
                    )
                    baseline = (
                        old["before"] if same and old["status"] == "applied" else before
                    )
                    record = {
                        "schema": 1,
                        "status": "applying",
                        "observation": observation.identity,
                        "before": baseline,
                        "from": before,
                        "desired": desired,
                        "completed": [],
                        "pending": None,
                        "rollback_pending": None,
                        "rollback_completed": [],
                        "order": order,
                    }
                if snapshot is not None:
                    record["source_revision"] = snapshot["revision"]
                journal.save(record)  # All pins and originals exist before first write.
                try:
                    for key in record["order"]:
                        if key in record["completed"]:
                            continue
                        record["pending"] = key
                        journal.save(record)
                        initial = record.get("from", record["before"])[key]
                        if initial != desired[key]:
                            guard = (
                                (lambda: observation.source.verify(snapshot))
                                if snapshot is not None
                                else None
                            )
                            write_checked(
                                observation, key, initial, desired[key], guard
                            )
                        record["completed"].append(key)
                        record["pending"] = None
                        journal.save(record)
                    record["status"] = "applied"
                    journal.save(record)
                    return {"status": "applied", "values": observation.values()}
                except Exception:
                    if (
                        same
                        and old["status"] == "applied"
                        and policy.source == "native"
                    ):
                        try:
                            observation.recheck()
                            require(
                                observation.values()
                                == record["from"]
                                == old["desired"],
                                "Prior applied values are no longer intact.",
                            )
                            journal.save(old)
                        except Exception:
                            pass  # Uncertainty keeps the original guarded recovery path.
                        else:
                            raise Refused(
                                "Retune failed; prior applied values and receipt preserved."
                            ) from None
                    try:
                        rollback(observation, journal, record)
                    except Exception:
                        record["status"] = "conflict"
                        journal.save(record)
                    raise Refused(
                        "Apply failed; safe same-object rollback attempted. Inspect the private receipt."
                    ) from None
    except Absent as error:
        require(
            action != "rollback",
            "Rollback target is absent; saved IDs will not be reused.",
        )
        return {"status": "skipped", "reason": str(error)}


@dataclass(frozen=True)
class Request:
    native_pid: int
    controller_pid: int
    uid: int
    gid: int
    runtime_binary: str
    data_dir: str
    mount_path: str
    port: int
    source: str = "native"
    reader_groups: tuple = ()

    @classmethod
    def parse(cls, value):
        names = {
            "native_pid",
            "controller_pid",
            "uid",
            "gid",
            "runtime_binary",
            "data_dir",
            "mount_path",
            "port",
        }
        require(
            isinstance(value, dict) and set(value) == names,
            "Invalid managed launch description.",
        )
        result = cls(**value)
        for number in (
            result.native_pid,
            result.controller_pid,
            result.uid,
            result.gid,
        ):
            require(
                type(number) is int and 0 < number < 2**31,
                "Invalid managed process identity.",
            )
        require(
            result.native_pid != result.controller_pid
            and type(result.port) is int
            and 1 <= result.port <= 65535,
            "Invalid managed listener identity.",
        )
        for path in (result.runtime_binary, result.data_dir, result.mount_path):
            require(
                isinstance(path, str)
                and len(path) <= 4096
                and path.startswith("/")
                and "\x00" not in path
                and ".." not in PurePosixPath(path).parts
                and str(PurePosixPath(path)) == path
                and path != "/",
                "Invalid managed native path.",
            )
        return result

    def wire(self):
        return {
            name: getattr(self, name)
            for name in (
                "native_pid",
                "controller_pid",
                "uid",
                "gid",
                "runtime_binary",
                "data_dir",
                "mount_path",
                "port",
            )
        }


@contextmanager
def native_fsids(uid, gid):
    """The standalone root helper alone may alter its filesystem credentials."""
    require(
        os.geteuid() == 0 and len(os.listdir("/proc/self/task")) == 1,
        "Filesystem identity requires a single-threaded root helper.",
    )
    libc = ctypes.CDLL(None, use_errno=True)
    libc.setfsuid.argtypes = [ctypes.c_uint]
    libc.setfsgid.argtypes = [ctypes.c_uint]
    query = 0xFFFFFFFF
    require(
        libc.setfsuid(query) == 0 and libc.setfsgid(query) == 0,
        "Unexpected helper filesystem identity.",
    )
    try:
        libc.setfsgid(gid)
        libc.setfsuid(uid)
        require(
            libc.setfsuid(query) == uid and libc.setfsgid(query) == gid,
            "Cannot enter native filesystem identity.",
        )
        yield
    finally:
        libc.setfsuid(0)
        libc.setfsgid(0)
        require(
            libc.setfsuid(query) == 0 and libc.setfsgid(query) == 0,
            "Cannot restore root filesystem identity.",
        )


def root_fsids():
    libc = ctypes.CDLL(None, use_errno=True)
    require(
        os.geteuid() == 0
        and libc.setfsuid(0xFFFFFFFF) == 0
        and libc.setfsgid(0xFFFFFFFF) == 0,
        "Kernel writes require restored root filesystem identity.",
    )


def mount_rows(raw):
    def decode(value):
        return re.sub(
            r"\\(040|011|012|134)", lambda match: chr(int(match[1], 8)), value
        )

    rows = []
    for line in raw.splitlines():
        first, separator, second = line.partition(" - ")
        left, right = first.split(), second.split()
        require(
            separator and len(left) >= 6 and len(right) >= 3,
            "Malformed native mount observation.",
        )
        rows.append(
            {
                "id": int(left[0]),
                "parent": int(left[1]),
                "device": left[2],
                "root": decode(left[3]),
                "path": decode(left[4]),
                "options": left[5],
                "fs": right[0],
                "source": decode(right[1]),
                "super_options": right[2],
                "line": line,
            }
        )
    return rows


def select_mount(raw, request):
    rows = mount_rows(raw)
    selected = [row for row in rows if row["path"] == request.mount_path]
    if not selected:
        raise Absent("Native FUSE mount is not ready.")
    require(
        len(selected) == 1
        and not any(
            PurePosixPath(request.mount_path) in PurePosixPath(row["path"]).parents
            for row in rows
        ),
        "Native mount is stacked or contains another mount.",
    )
    row = selected[0]
    require(
        row["root"] == "/"
        and row["fs"] in {"fuse", "fuse.infinidysk"}
        and row["source"] == "infinidysk",
        "Native FUSE signature changed.",
    )
    options = {}
    for field in (row["options"] + "," + row["super_options"]).split(","):
        key, _, value = field.partition("=")
        require(
            key not in options or options[key] == value,
            "Conflicting native mount options.",
        )
        options[key] = value
    require(
        options.get("user_id") == str(request.uid)
        and options.get("group_id") == str(request.gid),
        "Native mount ownership changed.",
    )
    match = re.fullmatch(r"([0-9]{1,4}):([0-9]{1,7})", row["device"])
    require(match is not None, "Invalid native kernel device.")
    major, minor = map(int, match.groups())
    require(major < 4096 and minor < 1048576, "Native device exceeds its encoding.")
    return row, f"{major}:{minor}", str((major << 20) | minor)


def parse_groups(status):
    raw = status.get("Groups")
    require(isinstance(raw, str), "Native supplementary groups are unavailable.")
    parts = raw.split()
    require(
        len(parts) <= 64 and all(re.fullmatch("[0-9]{1,10}", value) for value in parts),
        "Native supplementary groups exceed their bound.",
    )
    groups = [int(value) for value in parts]
    require(
        all(0 < value < 2**31 for value in groups) and len(groups) == len(set(groups)),
        "Native supplementary groups are unsupported.",
    )
    return sorted(groups)


def native_groups(request):
    # Observe before spawning the reader and close every metadata descriptor;
    # only the socket endpoint is allowed through pass_fds.
    with native_fsids(request.uid, request.gid):
        with ExitStack() as stack:
            proc = open_tree(f"/proc/{request.native_pid}", stack)
            status = dict(
                line.split(":", 1)
                for line in read_at(proc, "status").splitlines()
                if ":" in line
            )
            require(
                status["Uid"].split() == [str(request.uid)] * 4
                and status["Gid"].split() == [str(request.gid)] * 4,
                "Native process credentials changed.",
            )
            return parse_groups(status)


class NativePin:
    def __init__(self, request, stack):
        self.request = request
        self.pidfd = os.pidfd_open(request.native_pid)
        stack.callback(os.close, self.pidfd)
        self.controller_pidfd = os.pidfd_open(request.controller_pid)
        stack.callback(os.close, self.controller_pidfd)
        self.original_mnt = os.open("/proc/self/ns/mnt", os.O_PATH | os.O_CLOEXEC)
        self.original_net = os.open("/proc/self/ns/net", os.O_PATH | os.O_CLOEXEC)
        stack.callback(os.close, self.original_mnt)
        stack.callback(os.close, self.original_net)
        self.original_mnt_identity = identity(self.original_mnt)
        self.original_net_identity = identity(self.original_net)
        with native_fsids(request.uid, request.gid):
            self.proc = open_tree(f"/proc/{request.native_pid}", stack)
            require(
                fs_magic(self.proc) == MAGIC["proc"],
                "Native observation is not procfs.",
            )
            self.root = os.open(
                "root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=self.proc
            )
            self.exe = os.open("exe", os.O_PATH | os.O_CLOEXEC, dir_fd=self.proc)
            stack.callback(os.close, self.root)
            stack.callback(os.close, self.exe)
            self.root_identity, self.exe_identity = identity(self.root), identity(
                self.exe
            )
            binary_parent = self.root
            for component in PurePosixPath(request.runtime_binary).parts[1:-1]:
                binary_parent = os.open(
                    component, OPATH | os.O_DIRECTORY, dir_fd=binary_parent
                )
                stack.callback(os.close, binary_parent)
            binary = os.open(
                PurePosixPath(request.runtime_binary).name, OPATH, dir_fd=binary_parent
            )
            stack.callback(os.close, binary)
            require(
                identity(binary) == self.exe_identity
                and stat.S_ISREG(os.fstat(binary).st_mode),
                "Managed native binary was replaced or is indirect.",
            )
        self.observed = self.snapshot()

    def snapshot(self):
        require(
            not select.select([self.pidfd, self.controller_pidfd], [], [], 0)[0],
            "Managed process exited.",
        )
        request = self.request
        with native_fsids(request.uid, request.gid):
            fields = read_at(self.proc, "stat", 8192).rsplit(")", 1)[1].split()
            require(
                len(fields) >= 20
                and fields[0] not in {"Z", "X"}
                and int(fields[1]) == request.controller_pid,
                "Native process ancestry changed.",
            )
            executable = os.readlink("exe", dir_fd=self.proc)
            require(
                executable == request.runtime_binary
                and not executable.endswith(" (deleted)"),
                "Managed native executable changed.",
            )
            status = dict(
                line.split(":", 1)
                for line in read_at(self.proc, "status").splitlines()
                if ":" in line
            )
            require(
                status["Uid"].split() == [str(request.uid)] * 4
                and status["Gid"].split() == [str(request.gid)] * 4,
                "Native process credentials changed.",
            )
            require(
                all(
                    int(status[name].strip(), 16) == 0
                    for name in ("CapInh", "CapPrm", "CapEff", "CapAmb")
                ),
                "Native process holds capabilities.",
            )
            fresh = []
            try:
                for path in ("root", "exe", "ns/mnt", "ns/net"):
                    fresh.append(
                        os.open(path, os.O_PATH | os.O_CLOEXEC, dir_fd=self.proc)
                    )
                require(
                    [identity(fd) for fd in fresh]
                    == [
                        self.root_identity,
                        self.exe_identity,
                        self.original_mnt_identity,
                        self.original_net_identity,
                    ],
                    "Native filesystem or namespaces changed.",
                )
            finally:
                for fd in fresh:
                    os.close(fd)
            return {
                "pid": request.native_pid,
                "controller_pid": request.controller_pid,
                "parent": int(fields[1]),
                "start": int(fields[19]),
                "executable": executable,
                "exe": self.exe_identity,
                "root": self.root_identity,
                "mount_namespace": self.original_mnt_identity,
                "network_namespace": self.original_net_identity,
                "uid": request.uid,
                "gid": request.gid,
                "groups": parse_groups(status),
            }

    def mount(self):
        with native_fsids(self.request.uid, self.request.gid):
            # Never inspect /proc/self/mountinfo after the helper unshares: its
            # copied native mount can survive a real remount in the owner.
            return select_mount(
                read_at(self.proc, "mountinfo", 4 * 1024 * 1024), self.request
            )

    def listener(self):
        with native_fsids(self.request.uid, self.request.gid):
            with ExitStack() as stack:
                net = os.open(
                    "net",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=self.proc,
                )
                stack.callback(os.close, net)
                listeners = []
                for name in ("tcp", "tcp6"):
                    try:
                        # Shared/host networking includes other services' sockets.
                        # Read both complete tables, with a bounded size and the
                        # helper-wide deadline; never accept a truncated scan.
                        raw = read_at(net, name, 16 * 1024 * 1024)
                    except FileNotFoundError:
                        require(
                            name == "tcp6",
                            "Native IPv4 listener observation is missing.",
                        )
                        continue
                    for line in raw.splitlines()[1:]:
                        fields = line.split()
                        require(
                            len(fields) >= 10, "Malformed native listener observation."
                        )
                        address, port = fields[1].rsplit(":", 1)
                        if fields[3] == "0A" and int(port, 16) == self.request.port:
                            listeners.append((name, address.upper(), fields[9]))
                require(
                    len(listeners) == 1
                    and listeners[0][0] == "tcp"
                    and listeners[0][1] in {"0100007F", "00000000"},
                    "Native loopback listener is absent or ambiguous.",
                )
                inode = listeners[0][2]
                fd_dir = os.open(
                    "fd",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=self.proc,
                )
                stack.callback(os.close, fd_dir)
                entries = os.listdir(fd_dir)
                require(
                    len(entries) <= 65536,
                    "Native descriptor observation exceeds its bound.",
                )
                owned = False
                for leaf in entries:
                    require(
                        re.fullmatch("[0-9]+", leaf),
                        "Malformed native descriptor observation.",
                    )
                    try:
                        owned |= (
                            os.readlink(leaf, dir_fd=fd_dir) == "socket:[" + inode + "]"
                        )
                    except FileNotFoundError:
                        continue
                require(owned, "Native process does not own the API listener.")

    def recheck(self):
        require(self.snapshot() == self.observed, "Managed native process changed.")


def _stable_secret(path, request, private=False):
    # This runs after the reader has dropped to the actual native UID/GID, so
    # readability includes kernel ACL decisions rather than a mode-bit guess.
    resolved = Path(path) if private else Path(path).resolve(strict=True)
    with ExitStack() as stack:
        parent = open_tree(str(resolved.parent), stack)
        fd = os.open(
            resolved.name,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent,
        )
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 8192,
            "Native credential file is unsupported.",
        )
        if private:
            require(
                info.st_uid == request.uid
                and info.st_gid == request.gid
                and stat.S_IMODE(info.st_mode) == 0o600,
                "Native controller credentials are not private.",
            )
        raw = os.read(fd, 8193)
        require(
            len(raw) <= 8192
            and file_fingerprint(info) == file_fingerprint(os.fstat(fd))
            and file_fingerprint(info)
            == file_fingerprint(
                os.stat(resolved.name, dir_fd=parent, follow_symlinks=False)
            ),
            "Native credential changed while read.",
        )
        return raw.decode("utf-8")


def reader_key(request):
    require(
        os.getuid() == os.geteuid() == request.uid
        and os.getgid() == os.getegid() == request.gid,
        "Reader identity changed.",
    )
    require(
        sorted(os.getgroups()) == list(request.reader_groups),
        "Reader supplementary groups changed.",
    )
    with open("/proc/self/status", encoding="ascii") as handle:
        status = dict(line.split(":", 1) for line in handle if ":" in line)
    require(
        all(
            int(status[name].strip(), 16) == 0
            for name in ("CapInh", "CapPrm", "CapEff", "CapAmb")
        ),
        "Reader holds capabilities.",
    )
    with ExitStack() as stack:
        proc = open_tree(f"/proc/{request.native_pid}", stack)
        raw = read_at(proc, "environ", 1024 * 1024)
    supplied = []
    for field in raw.split("\x00"):
        name, separator, value = field.partition("=")
        if not separator or not name.startswith("INFINIDYSK__"):
            continue
        path = name.removeprefix("INFINIDYSK__").lower()
        if path in {"auth", "auth_file"}:
            raise Refused("Native auth section authority is ambiguous.")
        if path in {"auth__api_key", "auth__api_key_file"}:
            supplied.append((path.endswith("_file"), value))
    require(len(supplied) <= 1, "Native auth overrides are ambiguous.")
    if supplied:
        file_backed, value = supplied[0]
        if file_backed:
            require(value.startswith("/"), "Native secret file must be absolute.")
            key = _stable_secret(value, request).removesuffix("\n").removesuffix("\r")
        else:
            key = value
    else:
        key = json.loads(
            _stable_secret(
                str(Path(request.data_dir) / ".dumb-native-auth.json"),
                request,
                private=True,
            )
        )["api_key"]
    require(
        isinstance(key, str)
        and 1 <= len(key) <= 256
        and all(33 <= ord(char) <= 126 for char in key),
        "Native auth key is invalid.",
    )
    return key


def reader_get(request, path, key):
    connection = http.client.HTTPConnection("127.0.0.1", request.port, timeout=1)
    try:
        connection.request(
            "GET",
            path,
            headers={
                "X-Api-Key": key,
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        require(response.status == 200, "Native settings are unavailable.")
        raw = response.read(262145)
        require(len(raw) <= 262144, "Native settings exceed their bound.")
        value = json.loads(raw)
        require(isinstance(value, dict), "Native settings are malformed.")
        return value
    finally:
        connection.close()


def project_native(request):
    key = reader_key(request)
    first = reader_get(request, "/api/v1/settings", key)
    performance = reader_get(request, "/api/v1/performance?dir=.", key)
    second = reader_get(request, "/api/v1/settings", key)
    revision = first["revision"]
    require(
        isinstance(revision, str)
        and str(uuid.UUID(revision)) == revision
        and second["revision"] == revision,
        "Native settings revision changed.",
    )
    require(
        first.get("restart_required") is False
        and second.get("restart_required") is False,
        "Native settings await restart.",
    )
    effective = performance["effective"]
    value = {
        name: effective[name]
        for name in ("fuse_max_readahead_kb", "fuse_max_background")
    }
    value.update(revision=revision, restart_required=False)
    normalize_native_projection(value)
    return value


def reader_main(fd):
    channel = socket.socket(fileno=fd)
    channel.settimeout(20)
    try:
        raw, _ancillary, flags, _address = channel.recvmsg(8193)
        require(
            not flags & socket.MSG_TRUNC and len(raw) <= 8192,
            "Reader launch exceeds its bound.",
        )
        launch = json.loads(raw)
        require(
            isinstance(launch, dict) and set(launch) == {"launch", "groups"},
            "Reader launch is malformed.",
        )
        request = Request.parse(launch["launch"])
        groups = launch["groups"]
        require(
            isinstance(groups, list) and all(type(value) is int for value in groups),
            "Reader groups are malformed.",
        )
        require(
            parse_groups({"Groups": " ".join(str(value) for value in groups)})
            == groups,
            "Reader groups are malformed.",
        )
        request = Request(**request.wire(), reader_groups=tuple(groups))
        while True:
            command = channel.recv(16)
            if not command:
                return 0
            require(command == b"read", "Invalid projection request.")
            try:
                signal.alarm(4)
                value = project_native(request)
                reply = json.dumps(value, separators=(",", ":")).encode()
                require(len(reply) <= 4096, "Native projection exceeds its bound.")
            except Exception:
                reply = b'{"error":"Native settings unavailable"}'
            finally:
                signal.alarm(0)
            require(channel.send(reply) == len(reply), "Projection IPC was incomplete.")
    finally:
        channel.close()


class NativeReader:
    def __init__(self, request):
        self.request = request
        self.channel = None
        self.child = None
        self.groups = None

    def __enter__(self):
        self.groups = native_groups(self.request)
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.channel = left
        try:
            self.child = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(Path(__file__).resolve()),
                    "--reader",
                    str(right.fileno()),
                ],
                pass_fds=(right.fileno(),),
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                user=self.request.uid,
                group=self.request.gid,
                extra_groups=self.groups,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                cwd="/",
            )
            right.close()
            left.settimeout(5)
            raw = json.dumps(
                {"launch": self.request.wire(), "groups": self.groups},
                separators=(",", ":"),
            ).encode()
            require(
                len(raw) <= 8192 and left.send(raw) == len(raw),
                "Reader launch exceeds its bound.",
            )
            return self
        except BaseException:
            right.close()
            self.__exit__(None, None, None)
            raise

    def read(self):
        require(self.child.poll() is None, "Native reader exited.")
        require(self.channel.send(b"read") == 4, "Projection request was incomplete.")
        raw, _ancillary, flags, _address = self.channel.recvmsg(4097)
        require(
            not flags & socket.MSG_TRUNC and len(raw) <= 4096,
            "Native projection exceeds its bound.",
        )
        value = json.loads(raw)
        normalize_native_projection(value)
        return value

    def __exit__(self, *_args):
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.child is not None:
            if self.child.poll() is None:
                self.child.terminate()
            try:
                self.child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=1)


class PrivateViews:
    def __init__(self):
        self.workspace = None
        self.mounted = []

    @staticmethod
    def mount(source, target, kind, flags):
        libc = ctypes.CDLL(None, use_errno=True)
        result = libc.mount(
            source.encode() if source else None,
            os.fsencode(target),
            kind.encode() if kind else None,
            ctypes.c_ulong(flags),
            None,
        )
        if result:
            raise OSError(ctypes.get_errno(), "Private kernel view is unavailable")

    def __enter__(self):
        root_fsids()
        with ExitStack() as stack:
            parent = open_tree("/run", stack, protected_uid=0)
            try:
                os.mkdir(PurePosixPath(STATE).name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            state = os.open(
                PurePosixPath(STATE).name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent,
            )
            stack.callback(os.close, state)
            info = os.fstat(state)
            require(
                info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
                "Controller tuning state is not private.",
            )
        self.workspace = Path(tempfile.mkdtemp(prefix="view-", dir=STATE))
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            require(
                libc.unshare(0x20000 | 0x40000000) == 0,
                "Private mount/network namespaces are unavailable.",
            )
            self.mount(None, "/", None, (1 << 18) | 16384)
            for name, kind in (("sys", "sysfs"), ("ctl", "fusectl")):
                path = self.workspace / name
                path.mkdir(mode=0o700)
                self.mount(kind, path, kind, 14)
                self.mounted.append(path)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_args):
        root_fsids()
        libc = ctypes.CDLL(None, use_errno=True)
        failures = False
        for path in reversed(self.mounted):
            if libc.umount2(os.fsencode(path), 0):
                failures = True
            else:
                path.rmdir()
        # Never recursively remove an active kernel view on an unmount failure.
        if self.workspace is not None and not failures:
            for child in self.workspace.iterdir():
                child.rmdir()
            self.workspace.rmdir()
        require(not failures, "A private kernel view did not unmount normally.")


class NativeSource:
    def __init__(self, reader, observation, native):
        self.reader, self.observation, self.native = reader, observation, native

    def read(self):
        self.observation.recheck()
        self.native.listener()
        value = self.reader.read()
        self.observation.recheck()
        self.native.listener()
        return value

    def verify(self, snapshot):
        require(self.read() == snapshot, "Native settings changed before write.")


class LinuxBackend:
    @contextmanager
    def observe(self, request):
        # The reader must be forked before opening any kernel controls and before
        # unshare, so it inherits only its IPC end and the original namespaces.
        with NativeReader(request) as reader:
            with ExitStack() as native_stack:
                native = NativePin(request, native_stack)
                require(
                    native.observed["groups"] == reader.groups,
                    "Native supplementary groups changed before reader launch.",
                )
                row, device, connection = native.mount()
                native.recheck()
                with PrivateViews() as views:
                    with ExitStack() as pins:
                        sysfs = open_tree(str(views.workspace / "sys"), pins)
                        fusectl = open_tree(str(views.workspace / "ctl"), pins)
                        require(
                            fs_magic(sysfs) == MAGIC["sysfs"]
                            and fs_magic(fusectl) == MAGIC["fusectl"],
                            "Private kernel views have the wrong type.",
                        )
                        bdi = sysfs
                        for name in ("devices", "virtual", "bdi", device):
                            bdi = os.open(name, OPATH | os.O_DIRECTORY, dir_fd=bdi)
                            pins.callback(os.close, bdi)
                        fuse = os.open(
                            connection, OPATH | os.O_DIRECTORY, dir_fd=fusectl
                        )
                        pins.callback(os.close, fuse)
                        controls = {
                            "read_ahead_kb": Control(
                                bdi, "read_ahead_kb", pins, "sysfs", 0
                            ),
                            "max_background": Control(
                                fuse, "max_background", pins, "fusectl", request.uid
                            ),
                            "congestion_threshold": Control(
                                fuse,
                                "congestion_threshold",
                                pins,
                                "fusectl",
                                request.uid,
                            ),
                        }

                        def verify():
                            native.recheck()
                            require(
                                native.mount()[0] == row,
                                "Original native mount changed; copied helper mount is not authority.",
                            )
                            root_fsids()

                        # Private sysfs/fusectl SBs and control inode/mount IDs
                        # change each run. They are pins, never durable receipt IDs.
                        observation = Observation(
                            {
                                "native": native.observed,
                                "mount": row,
                                "device": device,
                                "connection": connection,
                            },
                            controls,
                            verify,
                        )
                        observation.source = NativeSource(reader, observation, native)
                        observation.recheck()
                        yield observation


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    for action in ("apply", "check", "rollback"):
        actions.add_argument("--" + action, action="store_true")
    actions.add_argument("--reader", type=int)
    arguments = parser.parse_args(argv)
    if arguments.reader is not None:
        try:
            return reader_main(arguments.reader)
        except Exception:
            return 1
    try:
        require(
            os.geteuid() == 0 and len(os.listdir("/proc/self/task")) == 1,
            "Tuning requires a standalone root controller helper.",
        )
        signal.signal(
            signal.SIGALRM,
            lambda *_args: (_ for _ in ()).throw(Refused("Tuning deadline exceeded.")),
        )
        signal.alarm(15)
        raw = sys.stdin.buffer.read(8193)
        require(len(raw) <= 8192, "Managed launch description exceeds its bound.")
        request = Request.parse(json.loads(raw))
        result = execute(
            next(
                name
                for name in ("apply", "check", "rollback")
                if getattr(arguments, name)
            ),
            request,
            LinuxBackend(),
            Journal(),
        )
        print(json.dumps(result, separators=(",", ":")))
        return 0
    except Refused as error:
        print("Native FUSE tuning deferred: " + str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print(
            "Native FUSE tuning observation failed; current mount preserved.",
            file=sys.stderr,
        )
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    raise SystemExit(main())
