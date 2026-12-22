"""Errors shared by process admission and destructive service lifecycle work."""

from contextlib import contextmanager


class ServiceLifecycleBusy(RuntimeError):
    """Raised when service lifecycle work cannot safely start yet."""


@contextmanager
def service_start_admission(process_handler, process_name):
    """Admit setup/configuration work against concurrent service reset.

    A process handler's guard increments a short-lived lifecycle counter; it does
    not hold its mutex while callers perform I/O. Lightweight test doubles and
    external callers without a process handler remain compatible.
    """
    guard = getattr(type(process_handler), "service_start_guard", None)
    if process_handler is None or not callable(guard):
        yield
        return
    with guard(process_handler, process_name):
        yield
