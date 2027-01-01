"""Private definition export and review only. No restore route may enroll."""

from contextlib import contextmanager
from threading import BoundedSemaphore
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from api.routers.external_connections import PrivateRoute, _authorized, _principal
from utils import external_connection_policy as policy
from utils.external_credentials import CredentialStore
from utils.external_registry import ExternalRegistry
from utils.external_transfer import (
    MAX_ARCHIVE,
    TransferError,
    export_definitions,
    restore_definitions,
    setup_definitions,
)


class TransferRoute(PrivateRoute):
    body_limit = MAX_ARCHIVE + 8192


transfer_router = APIRouter(route_class=TransferRoute)
_slots = BoundedSemaphore(2)
Bearer = Annotated[
    HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
]


@contextmanager
def _review(credentials):
    principal = _principal(credentials)
    # Derivation is deliberately expensive. Limit parallel memory use but do
    # not hold a controller policy lease across it or setup filesystem I/O.
    with _authorized(principal, write=False) as (access, generation, _):
        access.require_manage()
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Connection recovery is busy.")
    try:
        yield access
        # Revalidate the original bearer, not just the principal's grants.
        # Account revocation and token expiry do not change the policy file.
        if _principal(credentials) != principal:
            raise HTTPException(401, "Authentication required.")
        with _authorized(principal, write=False) as (current, latest, _):
            current.require_manage()
            if latest != generation:
                raise HTTPException(409, "Connection state changed. Review again.")
    finally:
        _slots.release()


class BackupInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    passphrase: SecretStr = Field(min_length=12, max_length=256, repr=False)


class RestoreInput(BackupInput):
    archive: str = Field(min_length=1, max_length=MAX_ARCHIVE, repr=False)


class SetupInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    plan_id: str = Field(pattern="^[a-f0-9]{32}$")


@transfer_router.post("/export")
def export(body: BackupInput, credentials: Bearer):
    with _review(credentials) as access:
        registry = ExternalRegistry(policy.ROOT / "registry")
        try:
            return {
                "archive": export_definitions(
                    access,
                    registry,
                    body.passphrase.get_secret_value(),
                    credentials=CredentialStore(policy.ROOT / "credentials"),
                )
            }
        except TransferError:
            raise HTTPException(
                409, "Check saved addresses and credentials before exporting."
            ) from None


@transfer_router.post("/restore")
def restore(body: RestoreInput, credentials: Bearer):
    with _review(credentials) as access:
        try:
            return {
                "connections": restore_definitions(
                    access, body.archive, body.passphrase.get_secret_value()
                )
            }
        except TransferError:
            raise HTTPException(
                422, "Cannot verify this archive and passphrase."
            ) from None


@transfer_router.post("/setup")
def setup(body: SetupInput, credentials: Bearer):
    with _review(credentials) as access:
        try:
            definitions, unavailable = setup_definitions(access, body.plan_id)
            return {"connections": definitions, "unavailable": unavailable}
        except BlockingIOError:
            raise HTTPException(
                409, "Setup is busy. Retry after the current save."
            ) from None
        except FileNotFoundError:
            raise HTTPException(404, "Setup plan unavailable.") from None
        except TransferError:
            raise HTTPException(422, "Check the selected setup plan.") from None
