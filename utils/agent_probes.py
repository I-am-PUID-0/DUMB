"""Agent-local probe leases. Never infer ownership or delete uncertain remnants."""

import fcntl
import hashlib
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager, ExitStack
from pathlib import Path, PurePosixPath

from utils.agent_protocol import (
    DIGEST,
    AgentError,
    decode,
    encode,
    load,
    matches,
    require,
    result,
)
from utils.shared_storage import StorageInventory
from utils.storage_paths import CONTROLLER, root_for

_MOUNT_LIMIT = 2 * 1024 * 1024


@contextmanager
def _slot(directory, active):
    """Inherited flocks bound survivors across listener restart.

    An active operation requires all slots free. Only one is inherited, so a
    stalled child cannot prevent independent reads using other slots.
    """
    with ExitStack() as stack:
        held = []
        for index in range(4):
            fd = os.open(
                f"worker-{index}.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            require(
                info.st_mode == stat.S_IFREG | 0o600
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1,
                "unauthorized",
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                require(not active, "conflict")
                continue
            held.append(fd)
            if not active:
                break
        require(held, "conflict")
        yield held[0]


def _lineages(value, *, legacy=False):
    require(
        isinstance(value, list)
        and len(value) == 2
        and all(
            isinstance(chain, list)
            and 0 < len(chain) <= 128
            and all(
                isinstance(pair, list)
                and (
                    len(pair) == (3 if index == len(chain) - 1 else 2)
                    or (legacy and len(pair) == 2)
                )
                and all(type(number) is int and number >= 0 for number in pair)
                for index, pair in enumerate(chain)
            )
            for chain in value
        ),
        "conflict",
    )
    return value


def _mount_witness(roots):
    """Only certify disjoint paths within one unchanged covering mount.

    Two distinct mount IDs can be bind aliases of the very same directory.
    Never stat a target from the supervising thread: it may already be stalled.
    """
    try:
        with open("/proc/self/mountinfo", "rb") as handle:
            raw = handle.read(_MOUNT_LIMIT + 1)
        if len(raw) > _MOUNT_LIMIT:
            return None
        mounts = {}
        for line in raw.splitlines():
            fields = line.split()
            if len(fields) < 10 or b"-" not in fields or not fields[0].isdigit():
                return None
            path = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
            mounts.setdefault(PurePosixPath(os.fsdecode(path)), []).append(line)
        covering = set()
        for root in roots:
            path = PurePosixPath(root)
            match = next((mounts[p] for p in (path, *path.parents) if p in mounts), ())
            if len(match) != 1:
                return None
            covering.add(match[0])
        if len(covering) == 1:
            return hashlib.sha256(covering.pop()).hexdigest()
    except (OSError, ValueError):
        pass
    return None


def _overlap(a, b):
    if not a.get("witness") or a["witness"] != b.get("witness"):
        return True
    if _mount_witness(a["roots"] + b["roots"]) != a["witness"]:
        return True
    return _declared_overlap(a, b)


def _declared_overlap(a, b):
    if set(a["locations"]) & set(b["locations"]):
        return True
    return any(
        x.is_relative_to(y) or y.is_relative_to(x)
        for x in map(PurePosixPath, a["roots"])
        for y in map(PurePosixPath, b["roots"])
    )


class ProbeWorkers:
    """Bound lingering children independently from requests and host actions."""

    def __init__(self):
        self.pending = {}
        self.lock = threading.Lock()

    def check(self, scope, *, active):
        with self.lock:
            # A same-mount rename can move a directory behind a different
            # declaration. Without trusted inode evidence, fence all writes.
            require(not active or not self.pending, "conflict")
            require(
                len(self.pending) < 4
                and not any(_overlap(scope, held) for held in self.pending.values()),
                "conflict",
            )

    def _reap(self, worker):
        # A process waiting for a filesystem can remain alive despite SIGKILL.
        # Only this background waiter can block indefinitely; the lease remains
        # until kernel-confirmed exit. Never discard active probe receipts here.
        worker.wait()
        for stream in (worker.stdin, worker.stdout):
            stream.close()
        with self.lock:
            del self.pending[worker]

    def run(self, request, scope, slot):
        return self._spawn(request, scope, slot)

    def identify(self, scope, slot):
        return _lineages(self._spawn({"identify": scope["roots"]}, scope, slot))

    def _spawn(self, request, scope, slot):
        worker = subprocess.Popen(
            [sys.executable, "-B", "-m", "utils.remote_agent", "--storage-worker"],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE,
            pass_fds=(slot,),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            output, _ = worker.communicate(encode(request), timeout=7)
        except BaseException:
            with self.lock:
                self.pending[worker] = scope
            try:
                worker.kill()
            finally:
                threading.Thread(target=self._reap, args=(worker,), daemon=True).start()
            raise
        require(worker.returncode == 0, "unavailable")
        return decode(output)


class StorageProbe:
    def __init__(self, directory, grant, workers):
        self.directory = directory
        self.grant = grant
        self.workers = workers
        self.record = load(directory, "storage.json", 256 * 1024)
        self.data = StorageInventory.loads(self.record[0])
        ids = [grant["source"], grant["destination"]]
        self.scope = {
            "locations": ids,
            "roots": [root_for(self.data, name, CONTROLLER) for name in ids],
        }
        self.scope["witness"] = _mount_witness(self.scope["roots"])

    def snapshot(self, action):
        # Establish directory identities in a supervised process, never by
        # traversing a potentially offline mount in the listener.
        self.workers.check(self.scope, active=True)
        self._check_recovery(active=True)
        require(
            load(self.directory, "storage.json", 256 * 1024) == self.record, "conflict"
        )
        with _slot(self.directory, True) as slot:
            self.scope["identities"] = self.workers.identify(self.scope, slot)
        # Receipt and slot files are mutable agent state. Do not probe their
        # directory or a descendant, including through a bind alias.
        info = os.fstat(self.directory)
        private = [info.st_dev, info.st_ino]
        require(
            all(
                private not in [entry[:2] for entry in chain]
                for chain in self.scope["identities"]
            ),
            "conflict",
        )
        return [self.record[1], self.data.dumps(), self.scope]

    def _reserve(self, token):
        # A durable host-only handoff precedes any scratch writes. A crash,
        # interrupted worker, or unverified cleanup leaves the exact receipt
        # for operator inspection. It is never a deletion authorization.
        name = f"probe-{token}.json"
        receipt = {**self.scope, "scratch": [f".dumb-check-{token}{i}" for i in (0, 1)]}
        staged = ".stage-" + token
        fd = os.open(
            staged,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=self.directory,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encode(receipt))
                stream.flush()
                os.fsync(fd)
                # The exclusive directory lock and recovery check precede this
                # publication. No worker starts until the final name is durable.
                os.replace(
                    staged, name, src_dir_fd=self.directory, dst_dir_fd=self.directory
                )
                identity = os.fstat(fd)
            os.fsync(self.directory)
        except BaseException:
            # Never discard a final receipt on an ambiguous publication.
            try:
                os.unlink(staged, dir_fd=self.directory)
            except OSError:
                pass
            raise
        return name, identity

    def _check_recovery(self, *, active):
        excluded = []
        count = 0
        with os.scandir(self.directory) as entries:
            for entry in entries:
                if not entry.name.startswith("probe-") or not entry.name.endswith(
                    ".json"
                ):
                    continue
                # A retained receipt outlives the worker and its open handles.
                # Names and mount IDs alone cannot prove a new write is safe.
                require(not active, "conflict")
                count += 1
                require(count <= 32, "conflict")
                try:
                    raw, _ = load(self.directory, entry.name)
                    previous = decode(raw)
                    require(
                        isinstance(previous, dict)
                        and (
                            previous.get("witness") is None
                            or matches(DIGEST, previous.get("witness"))
                        )
                        and set(previous)
                        == {"locations", "roots", "scratch", "witness", "identities"}
                        and all(
                            isinstance(values, list)
                            and len(values) == 2
                            and all(isinstance(v, str) and v for v in values)
                            for values in (
                                previous["locations"],
                                previous["roots"],
                                previous["scratch"],
                            )
                        ),
                        "conflict",
                    )
                    retained = _lineages(previous["identities"], legacy=True)
                except (AgentError, OSError):
                    # Presence alone already denied every active probe. Never
                    # clear corrupt evidence or derive a path from it. Bounded
                    # visibility can still read the current operator declaration.
                    continue
                # A retained probe has durable inode lineage. Its two roots
                # need not share a mount. Check actual aliases in the bounded
                # reader instead of requiring identical mount records here.
                require(not _declared_overlap(self.scope, previous), "conflict")
                excluded.extend(retained)
        return excluded

    def execute(self, action, snapshot):
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        active = action == "probe"
        if active:
            require(
                "identities" in self.scope
                and snapshot == [self.record[1], self.data.dumps(), self.scope],
                "conflict",
            )
        self.workers.check(self.scope, active=active)
        excluded = self._check_recovery(active=active)
        with _slot(self.directory, active) as slot:
            return self._dispatch(action, active, slot, excluded)

    def _dispatch(self, action, active, slot, excluded):
        token = secrets.token_hex(16) if active else None
        request = {
            "inventory": self.data.dumps(),
            "write": active,
            "token": token,
            "identities": self.scope.get("identities"),
            "excluded": excluded,
            "source": self.grant["source"],
            "destination": self.grant["destination"],
        }
        if active:
            name, identity = self._reserve(token)
        try:
            require(
                load(self.directory, "storage.json", 256 * 1024) == self.record
                and _mount_witness(self.scope["roots"]) == self.scope["witness"],
                "conflict",
            )
        except Exception:
            if active:
                self._finish(name, identity)
            raise
        response = self.workers.run(request, self.scope, slot)
        if (
            isinstance(response, dict)
            and set(response) == {"refused_before_write"}
            and response["refused_before_write"] is True
        ):
            if active:
                self._finish(name, identity)
            raise AgentError("conflict")
        observation = result(action, response)
        if active and observation["cleanup_complete"]:
            self._finish(name, identity)
        return observation

    def _finish(self, name, identity):
        current = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
        require(
            os.path.samestat(current, identity)
            and current.st_ctime_ns == identity.st_ctime_ns,
            "uncertain",
        )
        os.unlink(name, dir_fd=self.directory)
        os.fsync(self.directory)
