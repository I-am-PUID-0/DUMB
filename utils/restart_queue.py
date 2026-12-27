"""Order automatic recoveries without serializing manual service actions."""

from contextlib import contextmanager
from threading import Condition
import time


class RestartQueue:
    def __init__(self):
        self._changed = Condition()
        self._waiting = {}
        self._busy = False
        self._next = 0.0

    def _first(self):
        # Prefer providers over their waiting consumers. Fall back to FIFO for cycles.
        keys = {key for key, _ in self._waiting.values()}
        for name, (_, deps) in self._waiting.items():
            if not keys.intersection(deps):
                return name
        return next(iter(self._waiting))

    @contextmanager
    def turn(self, name, key, dependencies):
        with self._changed:
            self._waiting[name] = (key, dependencies)
            while self._busy or self._first() != name or self._next > time.monotonic():
                self._changed.wait(timeout=1)
            self._busy = True
            del self._waiting[name]
        try:
            yield
        finally:
            with self._changed:
                self._busy = False
                self._next = time.monotonic() + 5
                self._changed.notify_all()
