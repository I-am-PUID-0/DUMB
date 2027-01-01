"""Order automatic recoveries without serializing manual service actions."""

from threading import Condition
import time


class RestartQueue:
    def __init__(self):
        self._changed = Condition()
        self._waiting = {}
        self._preparing = set()
        self._busy = False
        self._next = 0.0
        self._revision = 0

    def _eligible(self):
        # Keep preparing providers visible to consumers. If every remaining
        # item depends on another queued item, break the cycle in FIFO order.
        keys = {key for key, _ in self._waiting.values()}
        roots = [
            name
            for name, (_, deps) in self._waiting.items()
            if not keys.intersection(deps)
        ]
        return roots or list(self._waiting)[:1]

    def _first(self):
        return next(
            (name for name in self._eligible() if name not in self._preparing), None
        )

    def run(self, name, key, dependencies, prepare, execute):
        """Serialize actual recovery, not probes. Discard superseded observations."""
        with self._changed:
            self._waiting[name] = (key, dependencies)
            self._changed.notify_all()
        attempted = admitted = False
        try:
            while True:
                with self._changed:
                    while (
                        self._busy
                        or self._first() != name
                        or self._next > time.monotonic()
                    ):
                        self._changed.wait(timeout=1)
                    revision = self._revision
                    self._preparing.add(name)
                    self._changed.notify_all()

                # An independent crash can proceed even if this HTTP probe stalls.
                observation = prepare()
                with self._changed:
                    self._preparing.remove(name)
                    if observation is None:
                        return
                    if (
                        self._busy
                        or revision != self._revision
                        or name not in self._eligible()
                    ):
                        # A provider may have arrived or restarted while we
                        # probed. Keep our FIFO position but not stale evidence.
                        self._changed.notify_all()
                        continue
                    admitted = self._busy = True
                    break

            attempted = execute(observation)
        finally:
            with self._changed:
                self._preparing.discard(name)
                del self._waiting[name]
                if admitted:
                    self._busy = False
                if attempted:
                    self._revision += 1
                    self._next = time.monotonic() + 5
                self._changed.notify_all()
