"""Opt-in Arr connection management. Not a monitoring or setup inventory."""

import fcntl
import os
import re
from contextlib import contextmanager
from functools import lru_cache, partial
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from utils import external_connection_policy as policy
from utils.external_arr_refresh import cancel_refresh
from utils.external_activity import activity, ViewUnavailable, StaleView
from utils.external_families import (
    ARR_ACTIVITY,
    FAMILIES,
    CredentialTooLong,
    form_secret,
)
from utils.external_mapping_policy import declarations, references
from utils.backup_storage import BackupStorageError
from utils.external_credentials import (
    AccessDenied,
    CredentialError,
    CredentialStore,
    CredentialCommitUncertain,
)
from utils.external_disconnect import (
    Disconnect,
    DisconnectConflict,
    DisconnectNotFound,
    DisconnectStale,
    DisconnectSurvivorConflict,
    DisconnectUnavailable,
    DisconnectUncertain,
)
from utils.external_enrollment import Candidate, Enrollment, EnrollmentError
from utils.external_metadata import (
    credential_in_metadata,
    public_connection_label,
    unsafe_connection_label,
)
from utils.external_registry import (
    ExternalRegistry,
    InvalidRegistration,
    RegistryCommitUncertain,
    RegistryConflict,
    RegistryError,
)


class PrivateRoute(APIRoute):
    body_limit = 32768

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                if request.method == "POST":
                    if (
                        request.headers.get("content-type", "")
                        .partition(";")[0]
                        .strip()
                        .lower()
                        != "application/json"
                    ):
                        raise HTTPException(415, "Supply a JSON connection request.")
                    raw = bytearray()
                    async for chunk in request.stream():
                        if len(raw) + len(chunk) > self.body_limit:
                            raise HTTPException(413, "Connection request too large.")
                        raw.extend(chunk)
                    request._body = bytes(raw)
                response = await original(request)
            except (RequestValidationError, RecursionError, InvalidRegistration):
                response = JSONResponse({"detail": "Invalid connection fields."}, 422)
            except HTTPException as exc:
                response = JSONResponse(
                    {"detail": exc.detail}, exc.status_code, headers=exc.headers
                )
            except AccessDenied:
                response = JSONResponse(
                    {"detail": "Connection permission required."}, 403
                )
            except DisconnectNotFound:
                response = JSONResponse({"detail": "Connection not found."}, 404)
            except DisconnectStale:
                response = JSONResponse(
                    {"detail": "Connection changed. Refresh and review."}, 412
                )
            except (
                CredentialCommitUncertain,
                RegistryCommitUncertain,
                DisconnectUncertain,
            ):
                response = JSONResponse(
                    {
                        "detail": "Outcome uncertain. Reconcile private credentials and connection metadata before retrying."
                    },
                    503,
                )
            except DisconnectSurvivorConflict as exc:
                detail = (
                    "No checks were saved for the other connections. Verify their "
                    "credential storage. Review dependencies before disconnecting "
                    "any remaining active connections, then retry."
                    if exc.legacy
                    else "Other connections were added or changed. Restore their "
                    "previously checked names and addresses or disconnect the new "
                    "or changed connections, then retry."
                )
                response = JSONResponse({"detail": detail}, 409)
            except (RegistryConflict, DisconnectConflict, BlockingIOError):
                response = JSONResponse(
                    {"detail": "Connection conflict. Refresh and review."}, 409
                )
            except EnrollmentError:
                response = JSONResponse(
                    {
                        "detail": "Verification failed or review expired. Test the connection again."
                    },
                    502,
                )
            except (
                RegistryError,
                CredentialError,
                DisconnectUnavailable,
                BackupStorageError,
                OSError,
                ValueError,
            ):
                response = JSONResponse(
                    {"detail": "Check connection storage and refresh before retrying."},
                    503,
                )
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Vary"] = "Authorization, Cookie"
            return response

        return handle


external_connections_router = APIRouter(route_class=PrivateRoute)


def _principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(
        HTTPBearer(auto_error=False)
    ),
):
    from utils.auth import decode_token
    from utils.auth_config import AuthConfigManager
    from utils.security_audit import annotate

    auth = AuthConfigManager()
    if not auth.is_auth_enabled():
        raise HTTPException(
            403, "Enable DUMB authentication to manage external connections."
        )
    payload = decode_token(credentials.credentials) if credentials else None
    if (
        payload is None
        or payload.type != "access"
        or not payload.sub
        or payload.provider not in ("local", "oidc")
        or not auth.validate_token_principal(payload)
    ):
        raise HTTPException(
            401, "Authentication required.", headers={"WWW-Authenticate": "Bearer"}
        )
    annotate(actor=payload.sub, provider=payload.provider)
    return f"{payload.provider}:{payload.sub}"


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    service_key: str = Field(max_length=32)
    label: str = Field(min_length=1, max_length=120, repr=False)
    url: str = Field(min_length=1, max_length=2048, repr=False)
    api_key: SecretStr = Field(min_length=1, max_length=8192, repr=False)
    allow_private: bool = False
    verify_tls: bool = True

    def candidate(self):
        if self.service_key not in FAMILIES:
            raise HTTPException(422, "Unsupported application.")
        try:
            key = form_secret(
                self.service_key, self.api_key.get_secret_value(), self.label
            )
        except CredentialTooLong:
            raise HTTPException(422, "Credential is too long after encoding.") from None
        except ValueError:
            raise HTTPException(422, "Invalid credentials.") from None
        # The label is visible to inspectors; never copy a key or endpoint into it.
        try:
            host = urlsplit(self.url).hostname
        except ValueError:
            host = None
        label = self.label.casefold()
        if (
            not host
            or unsafe_connection_label(self.label)
            or credential_in_metadata(self.service_key, key, (self.label, self.url))
            or (("." in host or ":" in host) and host.casefold().rstrip(".") in label)
        ):
            raise HTTPException(
                422,
                "Keep credentials out of names and addresses, and addresses out of display names.",
            )
        return Candidate(
            self.service_key,
            self.label,
            self.url,
            key,
            self.allow_private,
            self.verify_tls,
        )


class Confirmation(ConnectionInput):
    confirmation: str = Field(min_length=1, max_length=128, repr=False)


@lru_cache(maxsize=1)
def _window(root, generation):
    # Key the in-memory, single-use reviews to the approved installation,
    # policy and registry generation. Never cache grants or credentials.
    return Enrollment(
        ExternalRegistry(root / "registry"), CredentialStore(root / "credentials")
    )


@contextmanager
def _authorized(principal, *, write=True):
    with policy.policy_directory() as directory:
        # Serialize mutations across workers, including confirmations and
        # disconnects. Do not queue network work behind a slow operator request.
        lock = fcntl.LOCK_EX if write else fcntl.LOCK_SH
        fcntl.flock(directory, lock | fcntl.LOCK_NB)
        access, identity = policy.authorize(directory, principal, write=write)
        generation = os.stat(
            "registry", dir_fd=directory, follow_symlinks=False
        ).st_ctime_ns
        yield access, (identity, generation), directory


@external_connections_router.get("")
def inventory(request: Request, principal=Depends(_principal)):
    with _authorized(principal, write=False) as (access, _, _):
        return {
            "can_manage": access.manage,
            "can_view_activity": access.activity,
            "can_map": access.mappings,
            "services": [
                {
                    "id": row.id,
                    "revision": row.revision,
                    "service_key": row.service_key,
                    "label": public_connection_label(row),
                }
                for row in ExternalRegistry(policy.ROOT / "registry").list()
                if row.service_key in ARR_ACTIVITY
                or request.headers.getlist("x-dumb-inventory") == ["2"]
            ],
        }


@external_connections_router.post("/preview")
def preview(body: ConnectionInput, principal=Depends(_principal)):
    with _authorized(principal) as (access, generation, _):
        return _window(policy.ROOT, generation).preview(
            access, principal, body.candidate()
        )


@external_connections_router.post("/confirm", status_code=201)
def confirm(body: Confirmation, principal=Depends(_principal)):
    with _authorized(principal) as (access, generation, _):
        return _window(policy.ROOT, generation).confirm(
            access, principal, body.candidate(), body.confirmation
        )


@contextmanager
def _retirement_guard(directory, service_id, revision):
    # The exclusive policy lease covers both declarations and retirement.
    # Other controllers must still obtain an exclusive credential lease.
    if references(declarations(directory), service_id):
        raise DisconnectConflict("Remove storage references before disconnecting.")
    if not cancel_refresh(service_id, revision):
        raise DisconnectConflict("A connection check is draining. Retry disconnect.")
    _window.cache_clear()
    yield True


@external_connections_router.delete("/{service_id}", status_code=204)
def disconnect(service_id: str, request: Request, principal=Depends(_principal)):
    with _authorized(principal) as (access, _, directory):
        values = request.headers.getlist("if-match")
        if not values:
            raise HTTPException(428, "A current registration revision is required.")
        if len(values) != 1 or not re.fullmatch(r'"[0-9a-f]{32}"', values[0]):
            raise HTTPException(412, "Refresh the connection before disconnecting.")
        operation = Disconnect(
            ExternalRegistry(policy.ROOT / "registry"),
            CredentialStore(policy.ROOT / "credentials"),
            guard=partial(_retirement_guard, directory),
        )
        operation.confirm(
            access,
            service_id,
            values[0][1:-1],
            confirmed=request.headers.getlist("x-dumb-confirm") == ["disconnect"],
        )
        return Response(status_code=204)


@external_connections_router.get("/{service_id}/activity")
def embedded_activity(service_id: str, request: Request, principal=Depends(_principal)):
    with _authorized(principal, write=False) as (access, _, _):
        access.require_manage()
        if not access.activity:
            raise HTTPException(403, "External activity access is disabled.")
        if request.query_params:
            raise HTTPException(422, "Activity does not accept targets or parameters.")
        values = request.headers.getlist("if-match")
        if not values:
            raise HTTPException(428, "A current registration revision is required.")
        if len(values) != 1 or not re.fullmatch(r'"[0-9a-f]{32}"', values[0]):
            raise HTTPException(412, "Refresh the connection before viewing activity.")
        try:
            return activity(
                access,
                ExternalRegistry(policy.ROOT / "registry"),
                CredentialStore(policy.ROOT / "credentials"),
                service_id,
                values[0][1:-1],
            )
        except StaleView:
            raise HTTPException(
                412, "Connection unavailable or revision changed."
            ) from None
        except ViewUnavailable:
            raise HTTPException(502, "Cannot read activity for this service.") from None
