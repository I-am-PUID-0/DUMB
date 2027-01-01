"""Explicit, one-shot checks and confirmed revisions of enrolled connections."""

import hmac
import json
import secrets
import time
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from api.routers.external_connections import (
    PrivateRoute,
    ConnectionInput,
    _authorized,
    _principal,
)
from utils import external_connection_policy as policy
from utils.external_arr_refresh import cancel_refresh
from utils.external_credentials import (
    CredentialStore,
    CredentialError,
    CredentialCommitUncertain,
)
from utils.external_enrollment import (
    Candidate,
    EnrollmentError,
    EnrollmentReceipt,
    _inspect,
)
from utils.external_mapping_policy import declarations, references
from utils.external_metadata import credential_spans, unsafe_connection_label
from utils.external_registry import ExternalRegistry, RegistryConflict

edit_router = APIRouter(route_class=PrivateRoute)


class EditInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    label: str = Field(min_length=1, max_length=120, repr=False)
    api_key: SecretStr | None = Field(
        default=None, min_length=1, max_length=8192, repr=False
    )
    url: str | None = Field(default=None, min_length=1, max_length=2048, repr=False)
    allow_private: bool | None = None
    verify_tls: bool | None = None


class ConfirmEdit(EditInput):
    confirmation: str = Field(min_length=1, max_length=128, repr=False)
    consent: bool


def _row(request, identifier):
    tags = request.headers.getlist("if-match")
    if not tags:
        raise HTTPException(428, "Supply the current revision.")
    row = next(
        (
            r
            for r in ExternalRegistry(policy.ROOT / "registry").list()
            if r.id == identifier
        ),
        None,
    )
    if row is None:
        raise HTTPException(404, "Connection not found.")
    if tags != ['"' + row.revision + '"']:
        raise HTTPException(412, "Refresh the selected connection.")
    return row


def _fields(row, edit):
    if edit is None:
        return row.label, row.url, row.allow_private, row.verify_tls, None, False
    changing = bool(edit.model_fields_set & {"url", "allow_private", "verify_tls"})
    if changing and (
        edit.url is None
        or edit.allow_private is None
        or edit.verify_tls is None
        or edit.api_key is None
    ):
        raise HTTPException(
            422, "Supply a new key and all destination settings together."
        )
    try:
        url = edit.url if changing else row.url
        # Use the exact same provider-specific credential normalization as enrollment.
        key = None
        if edit.api_key is not None:
            key = (
                ConnectionInput(
                    service_key=row.service_key,
                    label=edit.label,
                    url=url,
                    api_key=edit.api_key,
                )
                .candidate()
                .api_key
            )
        host = urlsplit(url).hostname
        if (
            not host
            or unsafe_connection_label(edit.label)
            or (
                ("." in host or ":" in host)
                and host.casefold().rstrip(".") in edit.label.casefold()
            )
            or (key and key in edit.label)
        ):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Check the label, endpoint and credentials.") from None
    return (
        edit.label,
        url,
        edit.allow_private if changing else row.allow_private,
        edit.verify_tls if changing else row.verify_tls,
        key,
        changing,
    )


def _observe(access, row, fields, secret):
    label, url, private, tls, key, _ = fields
    observation = None

    def check(credential):
        nonlocal observation
        if credential in label:
            raise EnrollmentError("Invalid connection label.")
        candidate = Candidate(row.service_key, label, url, credential, private, tls)
        candidate.validate()
        observation = _inspect(candidate, secret)

    if key is not None:
        check(key)
    else:
        # A saved secret is never sent to a changed URL or weaker trust policy.
        if (url, private, tls) != (row.url, row.allow_private, row.verify_tls):
            raise HTTPException(422, "Supply a new credential for that target.")
        try:
            CredentialStore(policy.ROOT / "credentials").use(
                access, row.id, row.revision, check
            )
        except CredentialCommitUncertain:
            raise
        except CredentialError:
            pass
    if observation is None:
        raise EnrollmentError("Unable to verify the saved credential.")
    return observation


class Reviews:
    """Access is serialized by the exclusive controller lease. No secret is retained."""

    def __init__(self):
        self.secret = secrets.token_bytes(32)
        self.pending = {}

    def binding(self, principal, row, fields):
        payload = json.dumps([principal, row.id, row.revision, fields]).encode()
        return hmac.digest(self.secret, payload, "sha256")

    def preview(self, principal, row, fields, access):
        observation = _observe(access, row, fields, self.secret)
        now = time.monotonic()
        self.pending = {token: v for token, v in self.pending.items() if v[0] > now}
        if len(self.pending) >= 64:
            raise HTTPException(409, "Too many outstanding reviews.")
        token = secrets.token_urlsafe(32)
        self.pending[token] = (
            now + 300,
            self.binding(principal, row, fields),
            observation,
        )
        return {
            "service_key": row.service_key,
            "version": observation[0],
            "root_count": observation[1],
            "confirmation": token,
        }

    def confirm(self, principal, row, fields, access, token):
        review = self.pending.get(token)
        if (
            not review
            or review[0] <= time.monotonic()
            or not hmac.compare_digest(review[1], self.binding(principal, row, fields))
        ):
            raise RegistryConflict("Review the connection again.")
        if not cancel_refresh(row.id, row.revision):
            raise RegistryConflict("A connection check is draining. Retry the edit.")
        del self.pending[token]
        if _observe(access, row, fields, self.secret) != review[2]:
            raise RegistryConflict("The application changed.")
        label, url, private, tls, key, explicit_target = fields

        def check_previous(previous, published, inventory, hold):
            if not published and not explicit_target:
                raise HTTPException(
                    422,
                    "Re-enter the full address, trust settings and credentials to recover this connection.",
                )
            for item in inventory:
                if not published and item.id != row.id:
                    # The missing key cannot prove any peer clean. Require
                    # independent full review, even if another edit intervenes.
                    hold(item.id, "definition")
                if previous is None:
                    continue
                for field in ("label", "url"):
                    spans = credential_spans(
                        row.service_key, previous, getattr(item, field)
                    )
                    if not spans:
                        continue
                    if item.id == row.id or not explicit_target:
                        raise HTTPException(
                            422,
                            "Remove credentials from saved names and addresses before rotation.",
                        )
                    # A full edit can break a cycle of crossed legacy keys.
                    # The other field must be replaced before any export.
                    hold(item.id, field, spans)

        def stage(updated, inventory, hold):
            if time.monotonic() >= review[0]:
                raise RegistryConflict("Review expired.")
            return CredentialStore(policy.ROOT / "credentials").stage_edit(
                access,
                row.id,
                row.revision,
                updated.revision,
                key,
                check_previous=lambda previous, published: check_previous(
                    previous, published, inventory, hold
                ),
            )

        record = ExternalRegistry(policy.ROOT / "registry").revise(
            row,
            label=label,
            url=url,
            allow_private=private,
            verify_tls=tls,
            prepare=stage,
            full_review=explicit_target,
        )
        return EnrollmentReceipt(record.id, record.revision, record.service_key)


@lru_cache(maxsize=1)
def _window(root, generation):
    return Reviews()


@edit_router.post("/{service_id}/test")
def retest(service_id: str, request: Request, principal=Depends(_principal)):
    with _authorized(principal) as (access, _, _):
        row = _row(request, service_id)
        version, roots, _ = _observe(
            access, row, _fields(row, None), secrets.token_bytes(32)
        )
        return {"service_key": row.service_key, "version": version, "root_count": roots}


def _editable(request, identifier, directory):
    row = _row(request, identifier)
    if references(declarations(directory), row.id):
        raise RegistryConflict("Detach storage views before editing.")
    return row


@edit_router.post("/{service_id}/edit/preview")
def preview_edit(
    service_id: str, request: Request, body: EditInput, principal=Depends(_principal)
):
    with _authorized(principal) as (access, generation, directory):
        row = _editable(request, service_id, directory)
        return _window(policy.ROOT, generation).preview(
            principal, row, _fields(row, body), access
        )


@edit_router.post("/{service_id}/edit/confirm")
def confirm_edit(
    service_id: str, request: Request, body: ConfirmEdit, principal=Depends(_principal)
):
    with _authorized(principal) as (access, generation, directory):
        if not body.consent:
            raise HTTPException(422, "Confirm the reviewed change.")
        row = _editable(request, service_id, directory)
        return _window(policy.ROOT, generation).confirm(
            principal, row, _fields(row, body), access, body.confirmation
        )
