"""Keep protected application credentials out of portable connection metadata."""

import base64
import re
from urllib.parse import unquote_to_bytes


def _forms(value):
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


def _span(value, kind, part):
    # Match case-folded original and URL-decoded text. Only login fields
    # can coincide with fixed URL syntax or be one-letter account names.
    scheme = re.match(r"https?://", value, re.IGNORECASE)
    start = scheme.end() if scheme and kind != "key" else 0
    for variant, text in enumerate(_forms(value)):
        if kind == "username" and len(part) == 1:
            match = re.search(r"(?<!\w)" + re.escape(part) + r"(?!\w)", text[start:])
            if match:
                return [kind, variant, start + match.start(), 1]
        else:
            offset = text.rfind(part)
            if offset >= 0 and offset + len(part) > start:
                return [kind, variant, offset, len(part)]


def credential_spans(family, key, value):
    """Locate each distinct exposed field without copying it into a hold."""
    parts = {"key": key}
    if family == "qbittorrent":
        from utils.external_families import _credentials

        raw = base64.b64decode(key, altchars=b"-_", validate=True).decode()
        parts.update(_credentials(raw, ""))
    return [
        span
        for kind, part in parts.items()
        if (span := _span(value, kind, part.casefold()))
    ]


def credential_in_metadata(family, key, values):
    return any(credential_spans(family, key, value) for value in values)


def check_replacement(original, spans, values):
    """Recover only the matched text, from the still-published revision."""
    if not isinstance(spans, list) or not 1 <= len(spans) <= 3:
        raise ValueError
    forms = _forms(original)
    for kind, variant, offset, size in spans:
        if (
            kind not in ("username", "password", "key")
            or type(variant) is not int
            or variant not in (0, 1)
            or type(offset) is not int
            or type(size) is not int
            or offset < 0
            or size < 1
            or offset + size > len(forms[variant])
        ):
            raise ValueError
        part = forms[variant][offset : offset + size]
        if any(_span(value, kind, part) for value in values):
            raise ValueError
