"""Management-only, declaration-bound native path mapping reviews."""

from contextlib import contextmanager
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from api.routers.external_connections import _authorized, _principal, PrivateRoute
from utils import external_connection_policy as policy
from utils.external_credentials import CredentialStore
from utils.external_enrollment import EnrollmentReceipt
from utils.external_integrations import (
    ExternalIntegrations,
    MappingError,
    MappingUncertain,
)
from utils.external_mapping_policy import choices, declarations
from utils.external_registry import ExternalRegistry
from utils.external_families import ARR_ACTIVITY
from utils.service_instances import Provider, ServiceInstance
from utils.shared_storage import StorageError
from utils.storage_mapping import StorageBinding, StorageMappings

external_mappings_router = APIRouter(route_class=PrivateRoute)


class ReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    storage_id: str = Field(min_length=1, max_length=64)
    producer_family: str = Field(pattern="^(sabnzbd|qbittorrent)$")
    producer_key: str = Field(min_length=1, max_length=120, pattern=r"^\S(?:.*\S)?$")
    client_id: int = Field(ge=1, le=2147483647)


class ApplyInput(ReviewInput):
    confirmation: str = Field(min_length=1, max_length=128, repr=False)
    consent: bool


@lru_cache(maxsize=1)
def _reviews(root, generation):
    return ExternalIntegrations(
        ExternalRegistry(root / "registry"), CredentialStore(root / "credentials")
    )


@contextmanager
def _mapping(request, principal, service_id, *, write):
    with _authorized(principal, write=write) as (access, generation, directory):
        access.require_manage()
        if access.mappings is not True:
            raise HTTPException(403, "Mapping permission required.")
        tags = request.headers.getlist("if-match")
        if not tags:
            raise HTTPException(428, "Supply the selected connection revision.")
        row = next(
            (
                r
                for r in ExternalRegistry(policy.ROOT / "registry").list()
                if r.id == service_id
            ),
            None,
        )
        if row is not None and row.service_key not in ARR_ACTIVITY:
            raise HTTPException(409, "Unsupported mapping provider.")
        if row is None or tags != ['"' + row.revision + '"']:
            raise HTTPException(412, "Refresh the selected connection.")
        try:
            inventory = declarations(directory, read_only=not write)
            receipt = EnrollmentReceipt(row.id, row.revision, row.service_key)
            yield access, generation, inventory, receipt
        except MappingUncertain:
            raise HTTPException(
                503,
                "Mapping result uncertain. Check the native application before retrying.",
            ) from None
        except (MappingError, StorageError):
            raise HTTPException(
                409,
                "Review the selected client, paths and current storage declarations.",
            ) from None


@external_mappings_router.get("/{service_id}/mappings")
def options(service_id: str, request: Request, principal=Depends(_principal)):
    with _mapping(request, principal, service_id, write=False) as (
        _,
        _,
        inventory,
        receipt,
    ):
        return {"options": choices(inventory, receipt)}


def _binding(body, receipt):
    return StorageBinding(
        body.storage_id,
        ServiceInstance(Provider.LOCAL, body.producer_family, body.producer_key),
        receipt,
        body.client_id,
    )


@external_mappings_router.post("/{service_id}/mappings/preview")
def preview(
    service_id: str, request: Request, body: ReviewInput, principal=Depends(_principal)
):
    with _mapping(request, principal, service_id, write=True) as (
        access,
        generation,
        inventory,
        receipt,
    ):
        manager = StorageMappings(
            _reviews(policy.ROOT, generation), lambda: inventory, lambda _: (receipt,)
        )
        review = manager.preview(access, principal, _binding(body, receipt))
        return {
            "remote_path": review.change.remote_path,
            "local_path": review.change.local_path,
            "action": review.action,
            "confirmation": review.confirmation,
        }


@external_mappings_router.post("/{service_id}/mappings/apply")
def apply_mapping(
    service_id: str, request: Request, body: ApplyInput, principal=Depends(_principal)
):
    with _mapping(request, principal, service_id, write=True) as (
        access,
        generation,
        inventory,
        receipt,
    ):
        manager = StorageMappings(
            _reviews(policy.ROOT, generation), lambda: inventory, lambda _: (receipt,)
        )
        return manager.apply(
            access,
            principal,
            _binding(body, receipt),
            body.confirmation,
            consent=body.consent,
        )
