"""Shared stop-result and start/removal admission contract for managed services."""

from contextlib import contextmanager
from functools import wraps
from threading import Lock


class StopRefused(RuntimeError):
    pass


def refused(result):
    # Historical ProcessHandler success is None, not a truthy response.
    return result is False or (
        isinstance(result, tuple) and bool(result) and result[0] is False
    )


def require_stopped(result, error_type=StopRefused):
    if refused(result):
        raise error_type(
            "Service stop was refused or incomplete. Check service logs before retrying."
        )


_lock = Lock()
_starting = {}
_cleaning = set()


def track_start(function):
    @wraps(function)
    def guarded(self, process_name, *args, **kwargs):
        with _lock:
            if process_name in _cleaning:
                return False, "Service reset or removal in progress."
            _starting[process_name] = _starting.get(process_name, 0) + 1
        try:
            return function(self, process_name, *args, **kwargs)
        finally:
            with _lock:
                _starting[process_name] -= 1
                if not _starting[process_name]:
                    del _starting[process_name]

    return guarded


@contextmanager
def reserve_cleanup(name, error_type):
    with _lock:
        if name in _starting or name in _cleaning:
            raise error_type("Service startup or cleanup is in progress. Retry later.")
        _cleaning.add(name)
    try:
        yield
    finally:
        with _lock:
            _cleaning.discard(name)


_actions = set()


@contextmanager
def reserve_action(name, error_type):
    """Reject duplicate requests before they can queue behind the migration lock."""
    key = name.strip().casefold()
    with _lock:
        if key in _actions:
            raise error_type(
                status_code=409, detail="Service action already in progress."
            )
        _actions.add(key)
    try:
        yield
    finally:
        with _lock:
            _actions.discard(key)
