"""Explicit, management-only admission for an external Arr service.

An adapter supplies a trusted principal, its current grants and private stores.
Preview does not persist anything. Only a short-lived, single-use confirmation
and a keyed fingerprint survive in memory; neither is a monitoring credential.
No setup plan, local process or remote setting participates in admission.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from utils.arrangement_http import ApiClient, ApiError
from utils.external_families import ARR_ACTIVITY, inspect_family
from utils.external_metadata import credential_in_metadata
from utils.external_credentials import (
    CredentialStore,
    ExternalAccess,
    CredentialCommitUncertain,
    CredentialError,
)
from utils.external_registry import (
    ExternalRegistry,
    RegistryCommitUncertain,
    validate_registration,
)


@dataclass(frozen=True, slots=True)
class EnrollmentReceipt:
    """Only the registered reference crosses the boundary, never private metadata."""

    id: str
    revision: str
    service_key: str


class EnrollmentError(ValueError):
    """No connection was admitted. Do not include upstream text in this error."""


@dataclass(frozen=True, slots=True)
class Candidate:
    service_key: str = field(repr=False)
    label: str = field(repr=False)
    url: str = field(repr=False)
    api_key: str = field(repr=False)
    allow_private: bool = False
    verify_tls: bool = True

    def validate(self):
        validate_registration(
            self.service_key, self.label, self.url, self.allow_private, self.verify_tls
        )
        if not isinstance(self.api_key, str) or not re.fullmatch(
            r"[!-~]{1,8192}", self.api_key
        ):
            raise EnrollmentError("Provide a valid Arr API key.")
        try:
            if not credential_in_metadata(
                self.service_key, self.api_key, (self.label, self.url)
            ):
                return
        except ValueError:
            pass
        raise EnrollmentError("Check the credential and connection metadata.")


@dataclass(frozen=True, slots=True)
class ConnectionPreview:
    service_key: str
    version: str
    root_count: int | None
    confirmation: str = field(repr=False)


def _inspect(candidate: Candidate, secret: bytes) -> tuple[str, int | None, bytes]:
    """Verify API compatibility and compare observed identity, not physical host ownership."""
    if candidate.service_key not in ARR_ACTIVITY:
        try:
            return inspect_family(candidate, secret)
        except ValueError:
            pass
        raise EnrollmentError("Unsupported application or invalid credential.")
    client = ApiClient(
        candidate.url,
        headers={"X-Api-Key": candidate.api_key},
        allow_private=candidate.allow_private,
        verify_tls=candidate.verify_tls,
        managed=False,
        timeout=5,
    )

    def read(path):
        try:
            response = client.get(
                path, response_limit=256 * 1024, json_node_limit=10000
            )
            if response.status_code != 200:
                raise ApiError(status_code=response.status_code)
            return response.json()
        except ApiError as exc:
            rejected = exc.status_code in (401, 403)
        except (ValueError, OSError):
            rejected = False
        if rejected:
            raise EnrollmentError("The external service rejected the credential.")
        raise EnrollmentError("Cannot verify the external service.")

    status = read("/api/v3/system/status")
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("appName"), str)
        or status["appName"].lower() != candidate.service_key
        or not isinstance(status.get("version"), str)
        or not re.fullmatch(r"[1-9][0-9]{0,3}(?:\.[0-9]{1,10}){1,3}", status["version"])
    ):
        raise EnrollmentError("Unsupported application identity or version.")
    # Verify the library interface, not just the status page. Never expose paths.
    roots = read("/api/v3/rootfolder")
    if not isinstance(roots, list) or not all(
        isinstance(row, dict) and isinstance(row.get("path"), str) and row["path"]
        for row in roots
    ):
        raise EnrollmentError("Unsupported library response.")
    name = status.get("instanceName")
    if name is not None and not isinstance(name, str):
        raise EnrollmentError("Unsupported instance identity.")
    observation = json.dumps([name, sorted(row["path"] for row in roots)]).encode()
    return status["version"], len(roots), hmac.digest(secret, observation, "sha256")


class Enrollment:
    """One controller-local review window. Restart forces a new preview.

    Commit errors from either store propagate: on uncertain publication the
    operator must reconcile current metadata and credential revisions before
    retrying. A credential without matching published metadata never enrolls
    a service. Only the registry is an inventory source.
    """

    def __init__(
        self,
        registry: ExternalRegistry,
        credentials: CredentialStore,
        *,
        clock=time.monotonic,
    ):
        self._registry = registry
        self._credentials = credentials
        self._clock = clock
        self._secret = secrets.token_bytes(32)
        self._pending: dict[str, tuple[float, bytes, str, int | None, bytes]] = {}
        self._lock = threading.Lock()

    def _binding(
        self, access: ExternalAccess, principal: str, candidate: Candidate
    ) -> bytes:
        access.require_manage()
        if not isinstance(principal, str) or not principal.strip():
            raise EnrollmentError("Missing enrollment principal.")
        candidate.validate()
        payload = json.dumps(
            [
                principal,
                candidate.service_key,
                candidate.label,
                candidate.url,
                candidate.api_key,
                candidate.allow_private,
                candidate.verify_tls,
            ]
        ).encode()
        return hmac.digest(self._secret, payload, "sha256")

    def preview(
        self, access: ExternalAccess, principal: str, candidate: Candidate
    ) -> ConnectionPreview:
        binding = self._binding(access, principal, candidate)
        version, roots, observation = _inspect(candidate, self._secret)
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._pending = {
                key: item for key, item in self._pending.items() if item[0] > now
            }
            if len(self._pending) >= 64:
                raise EnrollmentError("Too many pending reviews. Try again later.")
            self._pending[token] = (now + 300, binding, version, roots, observation)
        return ConnectionPreview(candidate.service_key, version, roots, token)

    def confirm(
        self,
        access: ExternalAccess,
        principal: str,
        candidate: Candidate,
        confirmation: str,
    ) -> EnrollmentReceipt:
        binding = self._binding(access, principal, candidate)
        with self._lock:
            pending = (
                self._pending.get(confirmation)
                if isinstance(confirmation, str)
                else None
            )
            if (
                not pending
                or self._clock() >= pending[0]
                or not hmac.compare_digest(pending[1], binding)
            ):
                raise EnrollmentError("Review this connection again before enrollment.")
            del self._pending[confirmation]
        if (
            _inspect(candidate, self._secret) != pending[2:]
            or self._clock() >= pending[0]
        ):
            raise EnrollmentError("The connection review changed or expired.")

        staged = None

        def prepare(row):
            nonlocal staged
            staged = row
            # Lock contention can outlive the confirmation.
            if self._clock() >= pending[0]:
                raise EnrollmentError("Connection review expired while waiting.")
            try:
                self._credentials.create(
                    access, row.id, row.revision, candidate.api_key
                )
            except CredentialCommitUncertain:
                # No metadata is published yet. Retire a visible staged key;
                # if durability is still uncertain, preserve the recovery ID.
                try:
                    self._credentials.revoke(access, row.id, row.revision)
                except CredentialError:
                    raise CredentialCommitUncertain(
                        f"Reconcile staged external credential {row.id} at revision {row.revision}."
                    ) from None
                raise CredentialError(
                    "Credential staging failed; preview again."
                ) from None
            return lambda: self._credentials.revoke(access, row.id, row.revision)

        try:
            row = self._registry.register(
                candidate.service_key,
                candidate.label,
                candidate.url,
                candidate.allow_private,
                candidate.verify_tls,
                on_register=prepare,
            )
        except RegistryCommitUncertain:
            if staged is None:
                raise
            # The key may be orphaned or published. Reconcile by ID, not label.
            raise RegistryCommitUncertain(
                f"Reconcile external service {staged.id} at revision {staged.revision}."
            ) from None
        return EnrollmentReceipt(row.id, row.revision, row.service_key)
