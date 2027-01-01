"""Authenticated metadata snapshots for manual, one-by-one re-enrollment.

The envelope contains addresses and connection settings, but no credentials,
internal identities, grants or application data. Unpacking it never contacts a
service, imports setup credentials, creates files or modifies the registry.
"""

import base64
from collections import Counter
import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from utils.external_credentials import CredentialError
from utils.external_metadata import credential_in_metadata, unsafe_connection_label
from utils.external_registry import (
    InvalidRegistration,
    RegistryConflict,
    validate_registration,
)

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


def _validated(definitions, *, restoring=False):
    if not isinstance(definitions, list) or len(definitions) > 32:
        raise TransferError("Invalid definition list.")
    destinations = set()
    reviewed = []
    for position, item in enumerate(definitions, 1):
        if not isinstance(item, dict) or set(item) != _FIELDS:
            raise TransferError("Unsupported connection definition.")
        destination = validate_registration(**item)
        if unsafe_connection_label(item["label"]):
            if not restoring:
                raise TransferError(
                    "Review the saved connection labels before transfer."
                )
            # An older authenticated archive may predate label protection.
            # Preserve unrelated definitions and validate every destination.
            item = {**item, "label": f"External service {position}"}
        if destination in destinations:
            raise TransferError("Duplicate external destination.")
        destinations.add(destination)
        reviewed.append(item)
    return reviewed


def _check_retained(access, credentials, row, values):
    # Existing records predate exports. Do not assume their proxy paths or
    # labels are safe just because the credential field itself is excluded.
    def validate(key):
        if credential_in_metadata(row.service_key, key, values):
            raise ValueError

    try:
        credentials.use(access, row.id, row.revision, validate)
        return
    except (CredentialError, OSError):
        pass
    raise TransferError("Check saved addresses and credentials before exporting.")


def export_definitions(access, registry, passphrase, *, credentials):
    access.require_manage()
    try:
        instances = registry.exportable()
    except RegistryConflict:
        raise TransferError("Review saved connections before exporting.") from None
    values = [text for row in instances for text in (row.label, row.url)]
    for row in instances:
        _check_retained(access, credentials, row, values)
    rows = [{name: getattr(row, name) for name in _FIELDS} for row in instances]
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
        return _validated(json.loads(data.decode()), restoring=True)
    except (InvalidTag, InvalidRegistration, ValueError, TypeError, RecursionError):
        pass
    raise TransferError(
        "Cannot read these definitions. Check the archive and passphrase."
    )


def setup_definitions(access, plan_id):
    """Read only an explicitly selected existing private input record."""
    from utils.arrangement_state import SetupStore, unsafe_setup_metadata
    from utils.arrangement_external import rows
    from utils.external_registry import _destination

    access.require_manage()
    store = SetupStore(SETUP_DIRECTORY, existing_only=True)
    try:
        identifier = UUID(hex=plan_id).hex
        # Setup writes inputs first, and prunes them before the plan. Require
        # the published plan as well; never adopt a stranded private input.
        with store.state_lock(read_only=True):
            record = store.read("inputs", identifier)
            plan = store.read("plan", identifier)
            if plan.get("plan_id") != identifier:
                raise TransferError("Check the selected setup plan.")
    finally:
        store.close()
    try:
        sources = rows(record["payload"])
        # A legacy record cannot prove whether a key was replaced before
        # metadata checks existed. Never infer safety from a missing flag.
        if sources and record.get("external_metadata_unsafe") is not False:
            raise ValueError
        # A run may update private inputs under an existing plan ID. Only
        # offer metadata from the immutable plan the operator selected.
        # A lock excludes live writers but not an interrupted input update.
        published = rows({"arrangement": {"values": plan["values"]}})
        if len(sources) != len(published):
            raise ValueError
        # Metadata from one entry can contain another one's credential. Check
        # the complete source, including entries this version cannot enroll.
        if unsafe_setup_metadata(sources, published):
            raise ValueError
        candidates = []
        counts = Counter()
        for row, approved in zip(sources, published, strict=True):
            if any(
                row.get(name) != approved.get(name) for name in ("id", "service_key")
            ):
                raise ValueError
            # Setup intentionally redacts URL-like private content in public
            # fields. Do not substitute the private value for that placeholder.
            hidden = {
                name
                for name in ("url", "label")
                if approved.get(name) == "[configured URL]"
            }
            if any(row.get(name) != approved.get(name) for name in _FIELDS - hidden):
                raise ValueError
            # A comparable published URL still conflicts even if the row's
            # label or family makes it ineligible. Never use a redacted URL.
            if "url" not in hidden:
                try:
                    counts[_destination(approved.get("url"))] += 1
                except ValueError:
                    pass  # Missing or invalid URL: no destination to compare.
            if hidden:
                continue
            url = row.get("url")
            original = row.get("label") or ""
            if not isinstance(url, str) or not isinstance(original, str):
                continue
            label = original.strip()[:120].rstrip() or row["id"]
            item = dict(
                service_key=row["service_key"],
                label=label,
                url=url,
                allow_private=row.get("allow_private", False),
                verify_tls=row.get("verify_tls", True),
            )
            try:
                destination = validate_registration(**item)
            except InvalidRegistration:
                # Setup has its own family and syntax rules. Never offer an
                # incompatible record or discard unrelated eligible entries.
                continue
            host = urlsplit(url).hostname
            if unsafe_connection_label(label) or (
                host
                and ("." in host or ":" in host)
                and host.casefold().rstrip(".") in label.casefold()
            ):
                # Enrollment doesn't permit endpoints in inspector-visible names.
                item["label"] = row["id"]
            candidates.append((destination, item))
        # Never select a winner for conflicting destinations. Keep unrelated
        # services available and count both sides of each conflict.
        definitions = [
            item for destination, item in candidates if counts[destination] == 1
        ]
        return _validated(definitions), len(sources) - len(definitions)
    except (KeyError, ValueError, InvalidRegistration, TypeError, AttributeError):
        pass
    raise TransferError("Review the original setup definitions.")
