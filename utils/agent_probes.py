"""Agent-local probe leases. Never infer ownership or delete uncertain remnants."""

import fcntl
import os
import secrets
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath

from utils.agent_protocol import decode, encode, load, require, result
from utils.shared_storage import StorageInventory
from utils.storage_paths import CONTROLLER, root_for


def _overlap(a, b):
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

    def check(self, scope):
        with self.lock:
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

    def snapshot(self, action):
        return [self.record[1], self.data.dumps()]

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

    def _check_recovery(self):
        count = 0
        with os.scandir(self.directory) as entries:
            for entry in entries:
                if not entry.name.startswith("probe-") or not entry.name.endswith(
                    ".json"
                ):
                    continue
                count += 1
                require(count <= 32, "conflict")
                raw, _ = load(self.directory, entry.name)
                previous = decode(raw)
                require(
                    isinstance(previous, dict)
                    and set(previous) == {"locations", "roots", "scratch"}
                    and all(
                        isinstance(values, list)
                        and len(values) == 2
                        and all(isinstance(v, str) and v for v in values)
                        for values in previous.values()
                    ),
                    "conflict",
                )
                require(not _overlap(self.scope, previous), "conflict")

    def execute(self, action, snapshot):
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.workers.check(self.scope)
        self._check_recovery()
        active = action == "probe"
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
                load(self.directory, "storage.json", 256 * 1024) == self.record,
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
