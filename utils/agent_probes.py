"""Agent-local probe leases. Never infer ownership or delete uncertain remnants."""

import fcntl
import hashlib
import os
import re
import secrets
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath

from utils.agent_protocol import decode, encode, load, require, result
from utils.shared_storage import StorageInventory
from utils.storage_paths import CONTROLLER, root_for

# A fresh process cannot establish that an earlier mount namespace survived.
# Unreconciled receipts then fence all storage, not inventory or Docker work.
_PROCESS = secrets.token_bytes(32)
_MOUNT_LIMIT = 2 * 1024 * 1024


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
            return hashlib.sha256(_PROCESS + covering.pop()).hexdigest()
    except (OSError, ValueError):
        pass
    return None


def _overlap(a, b):
    if not a.get("witness") or a["witness"] != b.get("witness"):
        return True
    if _mount_witness(a["roots"] + b["roots"]) != a["witness"]:
        return True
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

    def run(self, request, scope):
        worker = subprocess.Popen(
            [sys.executable, "-B", "-m", "utils.remote_agent", "--storage-worker"],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE,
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
        return [self.record[1], self.data.dumps(), self.scope["witness"]]

    def _reserve(self, token):
        # A durable host-only handoff precedes any scratch writes. A crash,
        # interrupted worker, or unverified cleanup leaves the exact receipt
        # for operator inspection. It is never a deletion authorization.
        name = f"probe-{token}.json"
        receipt = {**self.scope, "scratch": [f".dumb-check-{token}{i}" for i in (0, 1)]}
        fd = os.open(
            name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=self.directory,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(encode(receipt))
            stream.flush()
            os.fsync(fd)
            identity = os.fstat(fd)
        os.fsync(self.directory)
        return name, identity

    def _check_recovery(self, *, active):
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
                raw, _ = load(self.directory, entry.name)
                previous = decode(raw)
                require(
                    isinstance(previous, dict)
                    and set(previous) == {"locations", "roots", "scratch", "witness"}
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
                require(not _overlap(self.scope, previous), "conflict")

    def execute(self, action, snapshot):
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        active = action == "probe"
        self.workers.check(self.scope, active=active)
        self._check_recovery(active=active)
        token = secrets.token_hex(16) if active else None
        request = {
            "inventory": self.data.dumps(),
            "write": active,
            "token": token,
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
        observation = result(action, self.workers.run(request, self.scope))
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
