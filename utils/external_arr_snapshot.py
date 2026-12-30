"""Availability checks for an injected, read-only external Arr snapshot."""

import inspect


def configured_source(app):
    """Return only an explicitly injected synchronous snapshot provider."""
    state = getattr(app, "state", None)
    source = getattr(state, "external_arr_snapshot_source", None)
    snapshot = getattr(source, "snapshot", None)
    if not callable(snapshot) or inspect.iscoroutinefunction(snapshot):
        return None
    return source


def snapshot_source_configured(app):
    return configured_source(app) is not None
