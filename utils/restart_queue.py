"""Order automatic recoveries without serializing manual service actions."""

from threading import Condition
import time


class RestartQueue:
    def __init__(self):
        self._changed = Condition()
        self._waiting = {}
        self._preparing = {}
        self._busy = False
        self._next = 0.0
        self._revision = 0

    def _first(self):
        # Prefer providers over their waiting consumers. Fall back to FIFO for cycles.
        keys = {key for key, _ in self._waiting.values()}
        fallback = None
        for name, (_, deps) in self._waiting.items():
            if deps.intersection(self._preparing.values()):
                continue
            fallback = fallback or name
            if not keys.intersection(deps):
                return name
        return fallback

    def run(self, name, key, dependencies, prepare, execute):
        """Serialize actual recovery, not probes. Discard superseded observations."""
        while True:
            with self._changed:
                self._waiting[name] = (key, dependencies)
                while (
                    self._busy or self._first() != name or self._next > time.monotonic()
                ):
                    self._changed.wait(timeout=1)
                revision = self._revision
                del self._waiting[name]
                self._preparing[name] = key
                self._changed.notify_all()

            # An independent crash can proceed even if this HTTP probe stalls.
            try:
                observation = prepare()
            except BaseException:
                with self._changed:
                    del self._preparing[name]
                    self._changed.notify_all()
                raise
            with self._changed:
                del self._preparing[name]
                self._changed.notify_all()
                if observation is None:
                    return
                if self._busy or revision != self._revision:
                    # Another restart can restore a dependency. Re-probe after
                    # its cooldown instead of acting on pre-restart evidence.
                    continue
                self._busy = True
                break

        attempted = False
        try:
            attempted = execute(observation)
        finally:
            with self._changed:
                self._busy = False
                if attempted:
                    self._revision += 1
                    self._next = time.monotonic() + 5
                self._changed.notify_all()
