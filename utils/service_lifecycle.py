"""Errors shared by process admission and destructive service lifecycle work."""


class ServiceLifecycleBusy(RuntimeError):
    """Raised when service lifecycle work cannot safely start yet."""
