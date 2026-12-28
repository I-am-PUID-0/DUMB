"""Confirmed local retirement of a registered external service.

No remote request or setup change is involved. Retiring the active credential
does not erase historical archives. Never restore an old key to recover a
partial disconnect: reconcile by exact ID and revision, not display label.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from contextlib import AbstractContextManager

from utils.external_credentials import (
    CredentialCommitUncertain,
    CredentialStore,
    ExternalAccess,
    RevisionConflict,
    SurvivorConflict,
)
from utils.external_metadata import credential_in_metadata
from utils.external_registry import ExternalRegistry, RegistryConflict


class DisconnectError(Exception):
    """Safe, bounded failure without private metadata or underlying diagnostics."""


class DisconnectConflict(DisconnectError):
    """Confirmation or dependency requirements are not satisfied."""


class DisconnectSurvivorConflict(DisconnectConflict):
    """A previous retirement did not verify all currently remaining connections."""

    def __init__(self, *, legacy: bool):
        super().__init__(
            "Unverified connections remain after an interrupted disconnect."
        )
        self.legacy = legacy


class DisconnectNotFound(DisconnectConflict):
    """The requested instance no longer exists."""


class DisconnectStale(DisconnectConflict):
    """The requested revision no longer matches."""


class DisconnectUnavailable(DisconnectError):
    """Cannot verify or modify the local state."""


class DisconnectUncertain(DisconnectUnavailable):
    """Reconcile metadata and key retirement before reporting an outcome."""


class Disconnect:
    """The trusted guard holds a per-revision dependency and work fence.

    It must block new references, drain work and discard cached observations
    before yielding True, and keep the fence through publication. If there is
    no such authority, disconnect is unavailable. Do not run remote work or
    wait for a registry lock while holding a credential lease.
    """

    def __init__(
        self,
        registry: ExternalRegistry,
        credentials: CredentialStore,
        *,
        guard: Callable[[str, str], AbstractContextManager[bool]],
    ):
        self._registry = registry
        self._credentials = credentials
        self._guard = guard

    def confirm(
        self,
        access: ExternalAccess,
        service_id: str,
        revision: str,
        *,
        confirmed: bool = False,
    ) -> None:
        access.require_manage()
        if confirmed is not True or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
            for value in (service_id, revision)
        ):
            raise DisconnectConflict("Confirm the exact external service and revision.")

        retired = False

        def retire(row, remaining):
            nonlocal retired

            def check_previous(key):
                # Never discard the only evidence that another definition
                # contains this credential. A tombstone retry has no key.
                values = [text for item in remaining for text in (item.label, item.url)]
                if values and credential_in_metadata(row.service_key, key, values):
                    raise DisconnectConflict

            # Bind the decision to the exact display names and addresses,
            # not to the secret or to an order-dependent registry snapshot.
            survivors = {}
            for item in remaining:
                metadata = json.dumps([item.label, item.url]).encode()
                survivors[hashlib.sha256(metadata).hexdigest()] = (
                    item.id,
                    item.revision,
                )
            try:
                self._credentials.ensure_revoked(
                    access,
                    row.id,
                    row.revision,
                    check_previous=check_previous,
                    survivors=survivors,
                )
            except CredentialCommitUncertain:
                retired = True
                raise
            retired = True

        # Reject stale references before touching the work fence. Removal checks
        # the revision again while locked, before invoking the retirement callback.
        completed = False
        try:
            row = next((r for r in self._registry.list() if r.id == service_id), None)
            if row is None:
                raise DisconnectNotFound
            if row.revision != revision:
                raise DisconnectStale
            with self._guard(service_id, revision) as clear:
                if clear is not True:
                    raise DisconnectConflict
                self._registry.remove(service_id, revision, before_remove=retire)
                completed = True
        except DisconnectNotFound:
            failure = DisconnectNotFound("External service not found.")
        except (DisconnectStale, RegistryConflict, RevisionConflict):
            failure = DisconnectStale("External service revision changed.")
        except SurvivorConflict as exc:
            failure = DisconnectSurvivorConflict(legacy=exc.legacy)
        except DisconnectConflict:
            failure = DisconnectConflict("External service dependencies are not clear.")
        except Exception:
            failure = DisconnectUnavailable(
                "Cannot verify external service retirement."
            )
        else:
            if completed:
                return
            # Even a guard that suppresses an exception cannot fabricate success.
            failure = DisconnectUnavailable("External service retirement interrupted.")

        if retired:
            raise DisconnectUncertain("Reconcile external service retirement.")
        raise failure
