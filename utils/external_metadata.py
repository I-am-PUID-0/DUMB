"""Keep protected application credentials out of portable connection metadata."""

import base64
import re
from urllib.parse import unquote_to_bytes


def _forms(value, *, skip_scheme=False):
    if skip_scheme and value.casefold().startswith(("https://", "http://")):
        value = value.partition("://")[2]
    return (
        value.casefold(),
        unquote_to_bytes(value).decode("utf-8", errors="replace").casefold(),
    )


def contains_secret(values, keys):
    """Check both original and URL-decoded text; never retain a credential."""
    folded = tuple(key.casefold() for key in keys if isinstance(key, str) and key)
    if not folded:
        return False
    for value in values:
        if not isinstance(value, str):
            continue
        raw, decoded = _forms(value)
        if any(key in raw or key in decoded for key in folded):
            return True
    return False


def credential_in_metadata(family, key, values):
    """Match a stored key or either field of a packaged downloader login."""
    parts = [key]
    if family == "qbittorrent":
        from utils.external_families import _credentials

        raw = base64.b64decode(key, altchars=b"-_", validate=True).decode()
        login = _credentials(raw, "")
        parts.append(login["password"])
        username = login["username"].casefold()
        # A login may be a single letter. Do not turn the mandatory URL
        # scheme or an incidental letter in a hostname into a permanent
        # ban on rotating that account. Still reject a standalone login.
        for value in values:
            for text in _forms(value, skip_scheme=True):
                if len(username) == 1:
                    if re.search(r"(?<!\w)" + re.escape(username) + r"(?!\w)", text):
                        return True
                elif username in text:
                    return True
    return contains_secret(values, parts)
