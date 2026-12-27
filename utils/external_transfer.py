"""Authenticated metadata snapshots for manual, one-by-one re-enrollment.

The envelope contains addresses and connection settings, but no credentials,
internal identities, grants or application data. Unpacking it never contacts a
service, imports setup credentials, creates files or modifies the registry.
"""

import base64
import json
import secrets
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from utils.external_registry import InvalidRegistration, validate_registration

SETUP_DIRECTORY = Path("/config/.dumb-setup")
_HEADER = b"DUMB-CONNECTIONS-1\x00"
_FIELDS = {"service_key", "label", "url", "allow_private", "verify_tls"}
MAX_ARCHIVE = 256 * 1024


class TransferError(ValueError):
    """No user input or decrypted data in the error."""


def _cipher(passphrase, salt):
    if not isinstance(passphrase, str) or not 12 <= len(passphrase) <= 256:
        raise TransferError("Use a passphrase of 12 to 256 characters.")
    kdf = Scrypt(salt=salt, length=32, n=2**15, r=8, p=3)
    return AESGCM(kdf.derive(passphrase.encode()))


def _validated(definitions):
    if not isinstance(definitions, list) or len(definitions) > 32:
        raise TransferError("Invalid definition list.")
    for item in definitions:
        if not isinstance(item, dict) or set(item) != _FIELDS:
            raise TransferError("Unsupported connection definition.")
        validate_registration(**item)
    return definitions


def export_definitions(access, registry, passphrase):
    access.require_manage()
    rows = [{name: getattr(row, name) for name in _FIELDS} for row in registry.list()]
    raw = json.dumps(
        _validated(rows), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    payload = _cipher(passphrase, salt).encrypt(nonce, raw, _HEADER)
    archive = base64.urlsafe_b64encode(_HEADER + salt + nonce + payload)
    if len(archive) > MAX_ARCHIVE:
        raise TransferError("Definition archive too large.")
    return archive.decode("ascii")


def restore_definitions(access, archive, passphrase):
    access.require_manage()
    try:
        if not isinstance(archive, str) or len(archive) > MAX_ARCHIVE:
            raise ValueError
        raw = base64.b64decode(archive, altchars=b"-_", validate=True)
        if (
            not raw.startswith(_HEADER)
            or base64.urlsafe_b64encode(raw).decode() != archive
        ):
            raise ValueError
        packed = raw[len(_HEADER) :]
        if len(packed) < 44:
            raise ValueError
        data = _cipher(passphrase, packed[:16]).decrypt(
            packed[16:28], packed[28:], _HEADER
        )
        return _validated(json.loads(data.decode()))
    except (InvalidTag, InvalidRegistration, ValueError, TypeError, RecursionError):
        pass
    raise TransferError(
        "Cannot read these definitions. Check the archive and passphrase."
    )


def setup_definitions(access, plan_id):
    """Read only an explicitly selected existing private input record."""
    from utils.arrangement_state import SetupStore
    from utils.arrangement_external import rows

    access.require_manage()
    store = SetupStore(SETUP_DIRECTORY, existing_only=True)
    try:
        record = store.read("inputs", UUID(hex=plan_id).hex)
    finally:
        store.close()
    try:
        definitions = []
        for row in rows(record["payload"]):
            url = row["url"]
            label = row.get("label") or row["id"]
            secret = row.get("api_key")
            if secret and (secret in label or secret in url):
                raise ValueError
            definitions.append(
                dict(
                    service_key=row["service_key"],
                    label=label,
                    url=url,
                    allow_private=row.get("allow_private", False),
                    verify_tls=row.get("verify_tls", True),
                )
            )
        return _validated(definitions)
    except (KeyError, ValueError, InvalidRegistration, TypeError, AttributeError):
        pass
    raise TransferError("Review the original setup definitions.")
