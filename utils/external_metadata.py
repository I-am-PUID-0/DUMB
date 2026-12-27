"""Keep protected application credentials out of portable connection metadata."""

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
