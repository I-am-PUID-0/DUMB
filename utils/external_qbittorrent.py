"""Read-only monitoring for an explicitly configured external qBittorrent."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import time

from utils.arrangement_http import ApiClient, ApiError

API_KEY = re.compile(r"\Aqbt_[A-Za-z0-9]{28}\Z")
VERSION = re.compile(
    r"\Av?(\d+)\.(\d+)\.(\d+)(?:-([A-Za-z0-9._-]+))?(?:\+([A-Za-z0-9._-]+))?\Z"
)
MINIMUM_API_KEY_VERSION = (5, 2, 0)
MAX_SPEED_BYTES_PER_SECOND = 10**15
CONNECTION_STATES = {"connected", "firewalled", "disconnected"}


def _checked_at(clock):
    return datetime.fromtimestamp(clock(), timezone.utc).isoformat()


def _snapshot(status, *, version=None, checked_at=None, transfer=None):
    return {
        "service_key": "qbittorrent",
        "configured": status != "not_configured",
        "status": status,
        "version": version,
        "checked_at": checked_at,
        "transfer": transfer,
    }


def _parse_version(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    match = VERSION.fullmatch(value.strip())
    if not match:
        return None
    parts = tuple(int(part) for part in match.groups()[:3])
    return parts, bool(match.group(4))


def _speed(value):
    if type(value) is not int or not 0 <= value <= MAX_SPEED_BYTES_PER_SECOND:
        return None
    return value


def snapshot(config, *, client_factory=ApiClient, clock=time.time):
    """Return a bounded public snapshot; never return torrent data or credentials."""
    if not isinstance(config, dict):
        return _snapshot("invalid_configuration")
    if config.get("enabled") is False or "enabled" not in config:
        return _snapshot("not_configured")
    if config.get("enabled") is not True:
        return _snapshot("invalid_configuration")

    url = config.get("url")
    api_key = config.get("api_key")
    allow_private = config.get("allow_private", False)
    verify_tls = config.get("verify_tls", True)
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 2048
        or not isinstance(api_key, str)
        or not API_KEY.fullmatch(api_key)
        or type(allow_private) is not bool
        or type(verify_tls) is not bool
    ):
        return _snapshot("invalid_configuration")

    checked_at = _checked_at(clock)
    try:
        client = client_factory(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            managed=False,
            allow_private=allow_private,
            verify_tls=verify_tls,
            timeout=5,
        )
        version_response = client.get("/api/v2/app/version", response_limit=256)
        version_response.raise_for_status()
        version = version_response.text.strip()
        version_info = _parse_version(version)
        if version_info is None:
            return _snapshot("unavailable", checked_at=checked_at)
        version_parts, is_prerelease = version_info
        if is_prerelease or version_parts < MINIMUM_API_KEY_VERSION:
            return _snapshot("unsupported", version=version, checked_at=checked_at)

        transfer_response = client.get(
            "/api/v2/transfer/info", response_limit=16 * 1024
        )
        transfer_response.raise_for_status()
        try:
            data = transfer_response.json()
        except (ApiError, TypeError, ValueError):
            return _snapshot("unavailable", version=version, checked_at=checked_at)
        if not isinstance(data, dict):
            return _snapshot("unavailable", version=version, checked_at=checked_at)
        connection_status = data.get("connection_status")
        if (
            not isinstance(connection_status, str)
            or connection_status not in CONNECTION_STATES
        ):
            connection_status = "unknown"
        return _snapshot(
            "connected",
            version=version,
            checked_at=checked_at,
            transfer={
                "download_bps": _speed(data.get("dl_info_speed")),
                "upload_bps": _speed(data.get("up_info_speed")),
                "connection_status": connection_status,
            },
        )
    except ApiError as error:
        status = "unauthorized" if error.status_code in {401, 403} else "unreachable"
        return _snapshot(status, checked_at=checked_at)
    except (OSError, TypeError, ValueError):
        # URL validation and DNS policy failures stay generic; never expose input.
        return _snapshot("invalid_configuration", checked_at=checked_at)
