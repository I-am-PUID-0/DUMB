"""Authenticated, opt-in NeutArr transition. No transition runs at startup."""

from __future__ import annotations
from typing import Literal
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from api.routers.setup import PrivateSetupRoute, _mutation_guard
from utils.config_loader import CONFIG_MANAGER
from utils.dependencies import (
    get_optional_current_user,
    get_process_handler,
    get_updater,
)
from utils.cleanuparr_transition import (
    TransitionConflict,
    cutover_transition,
    prepare_transition,
    preview_transition,
    rollback_transition,
    transition_status,
    transition_options,
)
from utils.arrangement_http import ApiError
from utils.cleanuparr_settings import CleanuparrSetupError, managed_native_credentials
from utils.cleanuparr_transition_jobs import begin_preparation
from utils.arrangement_state import SetupConflict
from utils.service_lifecycle import ServiceLifecycleBusy

cleanuparr_router = APIRouter(route_class=PrivateSetupRoute)


@contextmanager
def _admission():
    try:
        with _mutation_guard():
            yield
    except SetupConflict as error:
        raise HTTPException(
            409,
            detail=str(error),
            headers={"X-DUMB-Admission-Reason": error.reason_code},
        ) from None


@cleanuparr_router.get("/cleanuparr-native-credentials")
def native_credentials(
    response: Response,
    instance: str = Query(..., min_length=1, max_length=128),
    _user=Depends(get_optional_current_user),
):
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    try:
        return managed_native_credentials(CONFIG_MANAGER.config, instance)
    except (CleanuparrSetupError, OSError, ValueError):
        raise HTTPException(
            409,
            detail="A DUMB-created native login is not available for this exact instance. Existing native authentication was preserved.",
            headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
        ) from None


class TransitionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_instance: str = Field(min_length=1, max_length=128)
    target_instance: str | None = Field(default=None, max_length=128)
    target_mode: Literal["create", "existing"] | None = None
    recover_removed_target: bool = False


class TransitionPreparation(TransitionSelection):
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    target_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    recovery_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    confirm_removed_target_recreation: bool = False


class TransitionCutover(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prepared_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirm_policy_review: bool = False


class TransitionRollback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prepared_id: str = Field(pattern=r"^[a-f0-9]{32}$")


def _call(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except (TransitionConflict, CleanuparrSetupError) as error:
        raise HTTPException(409, detail=str(error)) from None
    except ServiceLifecycleBusy as error:
        raise HTTPException(409, detail=str(error)) from None
    except (ApiError, OSError, ValueError, TypeError):
        raise HTTPException(
            409,
            detail="The native transition could not be verified. Source files and retained recovery evidence were preserved; recheck native APIs and transition status before retrying.",
        ) from None


@cleanuparr_router.post("/cleanuparr-transition/preview")
def preview(
    payload: TransitionSelection,
    handler=Depends(get_process_handler),
    _user=Depends(get_optional_current_user),
):
    return _call(
        preview_transition,
        CONFIG_MANAGER.config,
        payload.source_instance,
        payload.target_instance,
        target_mode=payload.target_mode,
        manager=CONFIG_MANAGER,
        handler=handler,
        recover_removed_target=payload.recover_removed_target,
    )


@cleanuparr_router.get("/cleanuparr-transition/options")
def options(
    response: Response,
    source_instance: str | None = Query(None, min_length=1, max_length=128),
    source_process_name: str | None = Query(None, min_length=1, max_length=256),
    handler=Depends(get_process_handler),
    _user=Depends(get_optional_current_user),
):
    response.headers["Cache-Control"] = "no-store, private"
    return _call(
        transition_options,
        CONFIG_MANAGER.config,
        source_instance,
        source_process_name,
        manager=CONFIG_MANAGER,
        handler=handler,
    )


@cleanuparr_router.post("/cleanuparr-transition/prepare")
def prepare(
    payload: TransitionPreparation,
    handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    _user=Depends(get_optional_current_user),
):
    if payload.recover_removed_target and payload.target_mode != "create":
        raise HTTPException(
            409,
            detail="Removed-target recovery requires explicit create mode and its reviewed acknowledgment.",
        )
    target_name = payload.target_instance or payload.source_instance
    configured = (
        (CONFIG_MANAGER.config.get("cleanuparr") or {}).get("instances") or {}
    ).get(target_name)
    if payload.target_mode is not None or not isinstance(configured, dict):
        with _admission():
            return _call(
                begin_preparation,
                CONFIG_MANAGER,
                handler,
                updater,
                payload.source_instance,
                payload.target_instance,
                payload.source_fingerprint,
                target_mode=payload.target_mode,
                target_fingerprint=payload.target_fingerprint,
                guard_factory=_mutation_guard,
                recover_removed_target=payload.recover_removed_target,
                recovery_fingerprint=payload.recovery_fingerprint,
                confirm_removed_target_recreation=payload.confirm_removed_target_recreation,
            )
    with _admission():
        return _call(
            prepare_transition,
            CONFIG_MANAGER,
            handler,
            payload.source_instance,
            payload.target_instance,
            payload.source_fingerprint,
            target_mode=payload.target_mode,
            target_fingerprint=payload.target_fingerprint,
            updater=updater,
        )


@cleanuparr_router.post("/cleanuparr-transition/cutover")
def cutover(
    payload: TransitionCutover,
    handler=Depends(get_process_handler),
    _user=Depends(get_optional_current_user),
):
    with _admission():
        return _call(
            cutover_transition,
            CONFIG_MANAGER,
            handler,
            payload.prepared_id,
            payload.source_fingerprint,
            payload.confirm_policy_review,
        )


@cleanuparr_router.post("/cleanuparr-transition/rollback")
def rollback(
    payload: TransitionRollback,
    handler=Depends(get_process_handler),
    _user=Depends(get_optional_current_user),
):
    with _admission():
        return _call(rollback_transition, CONFIG_MANAGER, handler, payload.prepared_id)


@cleanuparr_router.get("/cleanuparr-transition/status")
def status(
    prepared_id: str | None = Query(None, pattern=r"^[a-f0-9]{32}$"),
    source_instance: str | None = Query(None, min_length=1, max_length=128),
    _user=Depends(get_optional_current_user),
):
    return _call(
        transition_status,
        prepared_id,
        source_instance=source_instance,
        configuration=CONFIG_MANAGER.config,
        manager=CONFIG_MANAGER,
    )
