"""Bounded native identity checks. No automatic discovery or background work."""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import re

from utils.arrangement_http import ApiClient, ApiError

ARR_ACTIVITY = ("radarr", "sonarr")
# Keep a literal ordered tuple for static documentation capability discovery.
FAMILIES = (
    "radarr",
    "sonarr",
    "prowlarr",
    "lidarr",
    "whisparr",
    "plex",
    "jellyfin",
    "emby",
    "sabnzbd",
    "qbittorrent",
    "seerr",
)
_LIMITS = {"response_limit": 512 * 1024, "json_node_limit": 16000}


def _credentials(value, label):
    try:
        data = json.loads(value)
        if (
            isinstance(data, dict)
            and set(data) == {"username", "password"}
            and all(
                isinstance(s, str) and s and len(s) <= 2048 and s.isprintable()
                for s in data.values()
            )
        ):
            if data["password"] in label:
                raise ValueError
            return data
    except (ValueError, TypeError, RecursionError):
        pass
    raise ValueError("Invalid login fields.")


class CredentialTooLong(ValueError):
    """The private printable representation cannot fit in credential custody."""


def form_secret(family, value, label):
    """Use a printable representation for private custody, not encryption."""
    if family != "qbittorrent":
        return value
    fields = _credentials(value, label)
    raw = json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()
    encoded = base64.urlsafe_b64encode(raw).decode()
    if len(encoded) > 8192:
        raise CredentialTooLong
    return encoded


def _version(raw):
    match = isinstance(raw, str) and re.fullmatch(
        r"[vV]?([1-9][0-9]{0,3}(?:\.[0-9]{1,10}){1,3})(?:[-+][0-9a-zA-Z.-]{1,64})?", raw
    )
    if not match:
        raise ValueError
    return match[1]


def _ok(response):
    if response.status_code != 200:
        raise ApiError(status_code=response.status_code)
    return response


def _media_field(data, name):
    # A MediaBrowser authorization header can negotiate camelCase; legacy
    # versions return PascalCase. Never accept conflicting representations.
    alternate = name[0].lower() + name[1:]
    value = data.get(name, data.get(alternate))
    if alternate in data and value != data[alternate]:
        raise ValueError
    return value


def _probe(candidate):
    family = candidate.service_key
    key = candidate.api_key
    header = {
        "plex": "X-Plex-Token",
        "emby": "X-Emby-Token",
    }.get(family, "X-Api-Key")
    headers = {} if family in ("qbittorrent", "sabnzbd") else {header: key}
    if family == "jellyfin":
        if any(ch in key for ch in ('"', "\\", ",")):
            raise ValueError
        headers = {
            "Authorization": (
                'MediaBrowser Client="DUMB", Device="Controller", '
                f'DeviceId="DUMB-External", Version="1.0", Token="{key}"'
            )
        }
    client = ApiClient(
        candidate.url,
        headers=headers,
        allow_private=candidate.allow_private,
        verify_tls=candidate.verify_tls,
        managed=False,
        timeout=5,
    )

    def get(path):
        return _ok(client.get(path, **_LIMITS)).json()

    if family == "qbittorrent":
        fields = _credentials(
            base64.b64decode(key, altchars=b"-_", validate=True).decode(),
            candidate.label,
        )
        login = client.post("/api/v2/auth/login", data=fields, **_LIMITS)
        if login.status_code not in (200, 204) or not any(client.cookies.values()):
            raise ValueError
        try:
            if not (
                (login.status_code == 200 and login.text.strip() == "Ok.")
                or (login.status_code == 204 and not login.content)
            ):
                raise ValueError
            version = _ok(client.get("/api/v2/app/version", **_LIMITS)).text.strip()
            protocol = _ok(
                client.get("/api/v2/app/webapiVersion", **_LIMITS)
            ).text.strip()
            return _version(version), None, _version(protocol)
        finally:
            # Retire only the temporary session this check created.
            logout = client.post("/api/v2/auth/logout", **_LIMITS)
            if logout.status_code not in (200, 204):
                raise ApiError(status_code=logout.status_code)
    if family == "sabnzbd":
        response = _ok(
            client.post(
                "/api",
                data={"mode": "queue", "output": "json", "limit": "1", "apikey": key},
                **_LIMITS,
            )
        )
        queue = response.json()["queue"]
        if not isinstance(queue.get("slots"), list) or "noofslots" not in queue:
            raise ValueError
        return _version(queue["version"]), None, None
    if family == "plex":
        server = get("/")["MediaContainer"]
        if not server.get("machineIdentifier"):
            raise ValueError
        sections = get("/library/sections")["MediaContainer"]
        if type(sections.get("size")) is not int or not 0 <= sections["size"] <= 10000:
            raise ValueError
        return (
            _version(server["version"]),
            sections["size"],
            server["machineIdentifier"],
        )
    if family in ("emby", "jellyfin"):
        info = get("/System/Info")
        identity = _media_field(info, "Id")
        if not isinstance(identity, str) or not identity:
            raise ValueError
        product = _media_field(info, "ProductName")
        if product is None:
            public = get("/System/Info/Public")
            if _media_field(public, "Id") != identity:
                raise ValueError
            product = _media_field(public, "ProductName")
            if product is None and family == "emby":
                # Emby 4.10 omits ProductName from both info DTOs. Its ping
                # is a product marker only, never proof of authentication.
                product = _ok(client.get("/System/Ping", **_LIMITS)).text.strip()
        if product.lower() not in (family, family + " server"):
            raise ValueError
        return _version(_media_field(info, "Version")), None, identity
    if family == "seerr":
        identity = get("/api/v1/auth/me")
        status = get("/api/v1/status")
        if type(identity.get("id")) is not int or not isinstance(
            status.get("commitTag"), str
        ):
            raise ValueError
        return _version(status["version"]), None, identity["id"]
    if family not in ("prowlarr", "lidarr", "whisparr"):
        raise ValueError
    prefix = "/api/v3" if family == "whisparr" else "/api/v1"
    info = get(prefix + "/system/status")
    if info["appName"].lower() != family:
        raise ValueError
    if family == "prowlarr":
        if not isinstance(get(prefix + "/indexer"), list):
            raise ValueError
        return _version(info["version"]), None, info.get("instanceName")
    roots = get(prefix + "/rootfolder")
    if not isinstance(roots, list) or not all(
        isinstance(row.get("path"), str) and row["path"] for row in roots
    ):
        raise ValueError
    return (
        _version(info["version"]),
        len(roots),
        [info.get("instanceName"), sorted(r["path"] for r in roots)],
    )


def inspect_family(candidate, secret):
    """Compare bounded observations, not machine ownership. SABnzbd and
    qBittorrent expose versions here, and Seerr an account, not a unique host.
    Operator-controlled DNS and TLS trust remain authoritative.
    """
    try:
        version, count, identity = _probe(candidate)
        fingerprint = hmac.digest(
            secret, json.dumps(identity, sort_keys=True).encode(), "sha256"
        )
        return version, count, fingerprint
    except (
        ApiError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        binascii.Error,
        RecursionError,
    ):
        pass
    raise ValueError("Cannot verify this application and credential.")
