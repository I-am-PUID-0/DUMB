"""Keep protected application credentials out of portable connection metadata."""

import base64
from urllib.parse import unquote_to_bytes


def contains_secret(values, keys):
    """Check both original and URL-decoded text; never retain a credential."""
    folded = tuple(key.casefold() for key in keys if isinstance(key, str) and key)
    if not folded:
        return False
    for value in values:
        if not isinstance(value, str):
            continue
        raw = value.casefold()
        decoded = unquote_to_bytes(value).decode("utf-8", errors="replace").casefold()
        if any(key in raw or key in decoded for key in folded):
            return True
    return False


def credential_in_metadata(family, key, values):
    """Match a stored key or either field of a packaged downloader login."""
    parts = [key]
    if family == "qbittorrent":
        from utils.external_families import _credentials

        raw = base64.b64decode(key, altchars=b"-_", validate=True).decode()
        parts.extend(_credentials(raw, "").values())
    return contains_secret(values, parts)
