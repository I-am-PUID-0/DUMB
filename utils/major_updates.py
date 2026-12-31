"""SemVer upgrade policy shared by update discovery and installation."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import re

# Match the entire tag, not the numeric prefix of an Arr build, package
# revision, image reference or branch. Numeric pre-release IDs forbid leading zeros.
_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRE = rf"(?:{_NUMBER}|[0-9]*[A-Za-z-][A-Za-z0-9-]*)"
_SEMVER = re.compile(
    rf"[vV]?({_NUMBER})\.({_NUMBER})\.({_NUMBER})"
    rf"(?:-{_PRE}(?:\.{_PRE})*)?(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)


def _major(value):
    if not isinstance(value, str) or len(value) > 160:
        return None
    match = _SEMVER.fullmatch(value.strip())
    if not match:
        return None
    major, minor, patch = map(int, match.groups())
    # Versions.compare_versions uses 0.0.0 when the installed version is
    # unknown. Calendar releases (including year.month.build) aren't SemVer.
    if (major, minor, patch) == (0, 0, 0) or 1900 <= major <= 2199:
        return None
    return major


def is_semver_release(value):
    """Can this installed marker identify a release for major-version review?"""
    return _major(value) is not None


def major_update_version(current, candidate):
    before, after = _major(current), _major(candidate)
    if before is not None and after is not None and after > before:
        return candidate.strip()
    return None


def major_update_status(payload):
    """Retain the eligible target, including any safer same-major fallback."""
    if payload.get("configured_target_kind") in {"branch", "commit"}:
        return payload
    if payload.get("status") not in {"update_available", "blocked", "no_update"}:
        return payload
    offered = payload.get("major_update_version")
    if not offered and payload["status"] == "no_update":
        return payload
    current = payload.get("current_version")
    version = major_update_version(current, offered or payload.get("available_version"))
    if not version:
        return payload
    result = {
        **payload,
        "major_update_available": True,
        "major_update_version": version,
    }
    if offered and offered != payload.get("available_version"):
        if payload["status"] == "no_update":
            result.update(status="blocked", reason="major_update_requires_selection")
        result["message"] = (
            f"Audiobookshelf {version} is available. Back up configuration and metadata "
            "and select the exact release to upgrade. Automatic updates stay on 2.x."
        )
    else:
        result["message"] = (
            f"Major upgrade available: {current} → {version}. "
            "Review breaking changes and back up your data before installing."
        )
    return result


def major_update_held(payload):
    # A separate advisory is not a reason to suppress an eligible patch.
    return bool(
        payload.get("major_update_available")
        and major_update_version(
            payload.get("current_version"), payload.get("available_version")
        )
    )


class MajorUpdateRequired(Exception):
    """A moving or explicitly selected release needs a fresh operator decision."""

    def __init__(self, current, candidate, *, changed):
        major = major_update_version(current, candidate)
        message = (
            "The selected release changed. Check for updates and review it again."
            if changed
            else f"Review potential breaking changes and confirm the upgrade from {current} to {major}."
        )
        super().__init__(message)
        self.payload = {
            "status": "blocked",
            "reason": (
                "major_update_target_changed"
                if changed
                else "major_update_confirmation_required"
            ),
            "message": message,
            "current_version": current,
            "available_version": candidate,
        }
        if major:
            self.payload.update(major_update_available=True, major_update_version=major)

    def available_status(self):
        """A scheduler hold is still actionable from the individual service."""
        return major_update_status(
            {**self.payload, "status": "update_available", "reason": None}
        )


# A review belongs to just one synchronous update operation. Do not put it in
# the shared service config (which setup may save) or on the shared updater.
@dataclass
class _Review:
    confirmed: str | None
    process_name: str | None
    current: str | None = None
    release: str | None = None


_review: ContextVar[_Review | None] = ContextVar("major_update_review", default=None)


@contextmanager
def major_update_scope(confirmed=None, *, process_name=None):
    token = _review.set(_Review(confirmed, process_name))
    try:
        yield
    finally:
        _review.reset(token)


def _matches(confirmed, version):
    return bool(
        version
        and _major(confirmed) is not None
        and version.lstrip("vV") == confirmed.lstrip("vV")
    )


def reviewed_release(process_name):
    """Return the tag already checked for this service, never for its siblings."""
    scope = _review.get()
    if scope and scope.process_name == process_name:
        return scope.release
    return None


def hold_automatic_major(process_name, current, candidate):
    """Setup may run independently of an update or visit sibling instances."""
    version = major_update_version(current, candidate)
    review = _review.get()
    return bool(
        version
        and not (
            review
            and review.process_name == process_name
            and _matches(review.confirmed, version)
        )
    )


def retain_installed_major(process_name, current, candidate):
    """Keep a working installation during boot, preinstall and repair passes."""
    if not hold_automatic_major(process_name, current, candidate):
        return False
    payload = major_update_status(
        {
            "status": "update_available",
            "current_version": current,
            "available_version": candidate,
        }
    )
    logger = logging.getLogger(__name__)
    logger.info("Keeping installed %s: %s", process_name, payload["message"])
    try:
        from utils.dependencies import get_api_state

        state = get_api_state()
        if state:
            state.set_update_status(process_name, payload)
    except Exception as error:
        logger.warning("Could not publish major update for %s: %s", process_name, error)
    return True


def accepted_release_for_startup(receipt, selector, force):
    """Removing a release pin need not discard a known-good cold start target.

    For first-party source installers a release identity also satisfies latest.
    Discovery (not cache restoration) decides whether a newer release may run.
    """
    return bool(
        not force
        and receipt
        and (
            receipt["selector"] == selector
            or (
                selector == "latest"
                and receipt["identity"].get("source_kind") == "release"
            )
        )
    )


def check_major_update(current, candidate):
    """Check the actual resolved release, not just a dashboard's earlier check."""
    review = _review.get()
    if review is None:
        return
    if _major(current) is not None:
        review.current = current
    else:
        current = review.current
    major = major_update_version(current, candidate)
    confirmed = review.confirmed
    if confirmed is not None:
        if not _matches(confirmed, major):
            raise MajorUpdateRequired(current, candidate, changed=True)
    elif major:
        raise MajorUpdateRequired(current, candidate, changed=False)
    review.release = candidate if _major(candidate) is not None else None
