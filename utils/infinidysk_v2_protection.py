"""Single-use, in-memory library protection reviews for native cutover."""

import secrets
import time
from dataclasses import dataclass

_SERVER_LABELS = {
    "plex": "Plex",
    "silo": "Silo",
    "jellyfin": "Jellyfin",
    "emby": "Emby",
}
_STATE_LABELS = {
    "idle": "idle",
    "busy": "busy",
    "unknown": "activity unknown",
    "stop_failed": "stop failed",
}
_REVIEW_AGAIN = (
    "Library protection approval is missing, expired or no longer matches. "
    "Retry Switch to PostgreSQL without an override to check the servers again."
)
_UNAVAILABLE = (
    "Library protection could not verify the media servers. "
    "Check DUMB's service logs, then retry Switch to PostgreSQL."
)


@dataclass(frozen=True)
class _Review:
    job_id: str
    process_name: str
    servers: tuple[tuple[str, str, str], ...]
    review_id: str | None
    expires: float


def _servers(preflight):
    """Retain the identities and observed states, never vendor diagnostics."""
    servers = []
    names = set()
    keys = set()
    for entry in preflight["media_servers"]:
        key, name = entry["key"], entry["process_name"]
        state = entry["activity"]["state"]
        if (
            key not in _SERVER_LABELS
            or key in keys
            or not isinstance(name, str)
            or not name
            or name in names
            or entry["running"] is not True
            or state not in {"idle", "busy", "unknown"}
        ):
            raise ValueError(_UNAVAILABLE)
        keys.add(key)
        names.add(name)
        if entry.get("stop_error") or preflight.get("stop_failed") == name:
            state = "stop_failed"
        servers.append((key, name, state))
    return tuple(sorted(servers))


def _syncing(job):
    return (
        isinstance(job, dict)
        and job.get("status") == "syncing"
        and isinstance(job.get("job_id"), str)
        and bool(job["job_id"])
        and not job.get("recovery_required")
        and not job.get("native_transfer_mismatch")
    )


class CutoverProtection:
    """Owned by one PostgreSQL manager; called under its operation lock."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._review = None

    def status(self, job):
        review = self._review
        if (
            not review
            or not _syncing(job)
            or job["job_id"] != review.job_id
            or self._clock() >= review.expires
        ):
            self._review = None
            return None
        return {
            "protocol": 1,
            "job_id": review.job_id,
            "blocked": True,
            "allow_stop_now": review.review_id is not None,
            "review_id": review.review_id,
            "media_servers": [
                {"key": key, "state": state} for key, _, state in review.servers
            ],
        }

    def begin(self, manager, process_name, job, request):
        # A new attempt always retires prior authority, even if it fails.
        review, self._review = self._review, None
        if not _syncing(job) or not isinstance(request, dict):
            raise ValueError(_REVIEW_AGAIN)
        override = request.get("protection_override", "safe")
        options = {}
        if override == "stop_now":
            supplied = request.get("protection_review_id")
            if (
                manager is None
                or not review
                or not review.review_id
                or not isinstance(supplied, str)
                or len(supplied) != len(review.review_id)
                or not supplied.isascii()
                or not secrets.compare_digest(supplied, review.review_id)
                or request.get("job_id") != job["job_id"]
                or job["job_id"] != review.job_id
                or process_name != review.process_name
                or self._clock() >= review.expires
            ):
                raise ValueError(_REVIEW_AGAIN)

            def validate(preflight):
                if (
                    _servers(preflight) != review.servers
                    or preflight.get("migration_blocked")
                    or preflight.get("stop_failed")
                    or preflight.get("stop_error")
                    or self._clock() >= review.expires
                ):
                    raise _ChangedReview(_REVIEW_AGAIN)

            options["validate_preflight"] = validate
        elif override != "safe" or "protection_review_id" in request:
            raise ValueError(_REVIEW_AGAIN)
        if manager is None:
            return None
        try:
            protection = manager.begin_planned(
                process_name, "native_postgres", override, **options
            )
            if protection["status"] == "not_applicable" and override == "safe":
                return protection
            if protection["status"] == "protected" and protection.get("token"):
                return protection
            if protection["status"] != "deferred":
                raise ValueError(_UNAVAILABLE)
            preflight = protection["preflight"]
            servers = _servers(preflight)
        except _ChangedReview:
            raise
        except Exception:
            # The router exposes ValueError text. Never pass through adapter,
            # process, filesystem or malformed preflight diagnostics.
            raise ValueError(_UNAVAILABLE) from None

        if not servers or preflight.get("migration_blocked"):
            raise ValueError(_UNAVAILABLE)
        failed = bool(preflight.get("stop_failed") or preflight.get("stop_error"))
        states = {state for _, _, state in servers}
        failed = failed or "stop_failed" in states
        can_stop = not failed and bool(states & {"busy", "unknown"})
        self._review = _Review(
            job["job_id"],
            process_name,
            servers,
            secrets.token_urlsafe(32) if can_stop else None,
            self._clock() + 300,
        )
        # Older dashboards show only the HTTP error, not structured status.
        summary = "; ".join(
            f"{_SERVER_LABELS[key]}: {_STATE_LABELS[state]}"
            for key, _, state in servers
        )
        if failed:
            raise ValueError(
                "Library protection could not stop a media server. "
                f"{summary}. Check service logs before retrying Switch to PostgreSQL."
            )
        if can_stop:
            raise ValueError(
                f"Library protection deferred PostgreSQL cutover. {summary}. "
                "Wait for idle servers or review the affected servers before stopping them."
            )
        raise ValueError(_UNAVAILABLE)


class _ChangedReview(ValueError):
    """Only the local review validator may supply a public refusal."""
