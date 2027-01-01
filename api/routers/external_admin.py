"""Dedicated, opt-in administration, separate from connection management."""

import json

from fastapi import APIRouter, Depends, HTTPException, Request

from api.routers.external_connections import PrivateRoute, _authorized, _principal
from utils import external_connection_policy as policy
from utils.external_admin import (
    Administration,
    InvalidEdit,
    ReviewConflict,
    UncertainEdit,
)
from utils.backup_storage import BackupStorageError
from utils.external_registry import RegistryError
from utils.external_storage_probe import ProbeUnavailable, diagnose


class AdminRoute(PrivateRoute):
    # The document cap is separate from the apply envelope and confirmation.
    body_limit = 256 * 1024 + 512


external_admin_router = APIRouter(route_class=AdminRoute)


async def _body(request: Request):
    try:
        data = json.loads(
            (await request.body()).decode(), object_pairs_hook=policy._unique
        )
        if isinstance(data, dict):
            return data
    except (ValueError, RecursionError):
        pass
    raise HTTPException(422, "Invalid administration request.")


def _check(request, snapshot):
    revisions = request.headers.getlist("if-match")
    if not revisions:
        raise HTTPException(428, "A current configuration revision is required.")
    if revisions != ['"' + snapshot.revision + '"']:
        raise HTTPException(412, "Reload the current administration settings.")


@external_admin_router.get("")
def settings(principal=Depends(_principal)):
    with _authorized(principal, write=False) as (access, _, directory):
        access.require_manage()
        return Administration(directory, principal).view()


@external_admin_router.post("/diagnostics")
def diagnostics(request: Request, principal=Depends(_principal), body=Depends(_body)):
    with _authorized(principal, write=False) as (access, _, directory):
        access.require_manage()
        snapshot = Administration(directory, principal)
        _check(request, snapshot)
    # Hold no policy lease across a filesystem wait. The worker only sees
    # the admitted paths and identity. Recheck authority before publishing.
    try:
        if set(body) != {"source", "destination", "allow_write", "consent"}:
            raise InvalidEdit
        result = diagnose(snapshot, **body)
        try:
            with _authorized(principal, write=False) as (access, _, directory):
                access.require_manage()
                _check(request, Administration(directory, principal))
                return result
        except (
            HTTPException,
            OSError,
            ValueError,
            RecursionError,
            RegistryError,
            BackupStorageError,
        ):
            # A 403/409/412 normally means no write took place. If cleanup
            # failed, withhold stale details but preserve the operator warning.
            if body["allow_write"] and not result["cleanup_complete"]:
                raise ProbeUnavailable from None
            raise
    except InvalidEdit:
        raise HTTPException(422, "Review the selected storage checks.") from None
    except ProbeUnavailable:
        raise HTTPException(
            503, "Storage check incomplete. Verify temporary marker cleanup."
        ) from None


@external_admin_router.post("/{kind}/preview")
def preview(
    kind: str, request: Request, principal=Depends(_principal), body=Depends(_body)
):
    with _authorized(principal) as (_, _, directory):
        snapshot = Administration(directory, principal)
        _check(request, snapshot)
        try:
            if set(body) != {"document"}:
                raise InvalidEdit
            return snapshot.preview(kind, body["document"])
        except InvalidEdit:
            raise HTTPException(422, "Review the proposed document.") from None
        except ReviewConflict:
            raise HTTPException(409, "Too many pending reviews.") from None


@external_admin_router.post("/{kind}")
def apply(
    kind: str, request: Request, principal=Depends(_principal), body=Depends(_body)
):
    with _authorized(principal) as (_, _, directory):
        snapshot = Administration(directory, principal)
        _check(request, snapshot)
        try:
            if set(body) != {"document", "confirmation", "consent"}:
                raise InvalidEdit
            return snapshot.apply(kind, **body)
        except InvalidEdit:
            raise HTTPException(
                422, "Review the proposed document and consent."
            ) from None
        except ReviewConflict:
            raise HTTPException(409, "Review these changes again.") from None
        except UncertainEdit:
            raise HTTPException(
                503, "Outcome uncertain. Check the current and previous documents."
            ) from None
