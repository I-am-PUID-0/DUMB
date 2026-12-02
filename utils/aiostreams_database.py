"""Readiness gates for AIOStreams using DUMB's local managed PostgreSQL."""

from contextlib import closing
import math
import select
import threading
import time
from urllib.parse import urlsplit

import psycopg2
from psycopg2.extensions import POLL_OK, POLL_READ, POLL_WRITE, parse_dsn

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_NOT_READY = (
    "AIOStreams requires its configured DUMB-managed PostgreSQL database "
    "to accept authenticated queries and finish recovery before launch."
)
_SHUTDOWN = "Shutdown requested before AIOStreams database readiness."


def managed_aiostreams_database_uri(database_uri, postgres):
    """Return the selected URI only when its effective endpoint is managed.

    Libpq parses query overrides too. Multi-host, socket and service-file
    selectors are deliberately not treated as DUMB's single local endpoint.
    """
    if not isinstance(database_uri, str) or not isinstance(postgres, dict):
        return None
    if postgres.get("enabled") is not True:
        return None
    try:
        if urlsplit(database_uri).scheme not in {"postgres", "postgresql"}:
            return None
        managed_host = str(postgres.get("host") or "127.0.0.1").lower()
        managed_port = int(postgres.get("port") or 5432)
        values = parse_dsn(database_uri)
        host = str(values.get("host") or "").lower()
        hostaddr = str(values.get("hostaddr") or "").lower()
        port = int(values.get("port") or 5432)
    except (TypeError, ValueError, psycopg2.Error):
        return None
    if (
        managed_host not in _LOOPBACK
        or host not in _LOOPBACK
        or (hostaddr and hostaddr not in {"127.0.0.1", "::1"})
        or not 1 <= managed_port <= 65535
        or port != managed_port
        or not values.get("dbname")
        or values.get("service")
        or values.get("servicefile")
    ):
        return None
    return database_uri


class _ProbeStopped(Exception):
    """The bounded readiness probe was cancelled or reached its deadline."""


def _poll(connection, deadline, shutdown_requested):
    while True:
        if shutdown_requested() or time.monotonic() >= deadline:
            raise _ProbeStopped
        state = connection.poll()
        if state == POLL_OK:
            return
        if state not in {POLL_READ, POLL_WRITE}:
            raise _ProbeStopped
        remaining = min(0.1, max(0, deadline - time.monotonic()))
        select.select(
            [connection.fileno()] if state == POLL_READ else [],
            [connection.fileno()] if state == POLL_WRITE else [],
            [],
            remaining,
        )


def check_managed_aiostreams_database(database_uri, postgres, shutdown_requested):
    """Perform one read-only native-protocol check with a four-second deadline."""
    uri = managed_aiostreams_database_uri(database_uri, postgres)
    if uri is None:
        return True, None
    if shutdown_requested():
        return False, _SHUTDOWN
    values = parse_dsn(uri)
    host = values["host"].lower()
    # Pin numeric loopback routing and ignore inherited libpq PGHOSTADDR.
    hostaddr = values.get("hostaddr") or (
        "::1"
        if host == "::1" or (host == "localhost" and postgres.get("host") == "::1")
        else "127.0.0.1"
    )
    deadline = time.monotonic() + 4
    try:
        with closing(
            psycopg2.connect(
                uri,
                async_=True,
                target_session_attrs="any",
                hostaddr=hostaddr,
                connect_timeout=2,
                options="-c statement_timeout=2000 -c default_transaction_read_only=on",
                application_name="dumb-aiostreams-readiness",
            )
        ) as connection:
            _poll(connection, deadline, shutdown_requested)
            with connection.cursor() as cursor:
                cursor.execute("SELECT NOT pg_catalog.pg_is_in_recovery()")
                _poll(connection, deadline, shutdown_requested)
                row = cursor.fetchone()
        if shutdown_requested():
            return False, _SHUTDOWN
        if row and row[0] is True:
            return True, None
    except (psycopg2.Error, OSError, _ProbeStopped):
        # Connection errors can include the URI, username or password.
        pass
    if shutdown_requested():
        return False, _SHUTDOWN
    return False, _NOT_READY


def wait_for_managed_aiostreams_database(
    service, postgres, shutdown_requested, *, timeout_seconds=300
):
    """Wait only during cold startup, outside lifecycle/admission locks.

    Each probe has a four-second client deadline and observes shutdown while
    polling. Between probes, shutdown is observed within one second. A final
    already-started probe can extend the startup budget by at most four seconds.
    """
    uri = service.get("database_uri")
    if managed_aiostreams_database_uri(uri, postgres) is None:
        return True, None
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds < 0
    ):
        timeout_seconds = 300
    deadline = time.monotonic() + timeout_seconds
    wake = threading.Event()
    while True:
        success, error = check_managed_aiostreams_database(
            uri, postgres, shutdown_requested
        )
        if shutdown_requested():
            return False, _SHUTDOWN
        if success:
            return True, None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return (
                False,
                "Timed out waiting for AIOStreams' managed PostgreSQL database.",
            )
        wake.wait(min(1, remaining))
