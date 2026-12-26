"""Management-only security API. Sensor credentials grant no read access."""

import secrets
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from utils.dependencies import get_optional_current_user
from utils.security_monitor import Monitor, sensor_token
from utils.security_history import StorageChanged
from utils.security_policy import SensorEvent, parse_policy


class SecurityRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                if request.method in {"POST", "PUT"}:
                    raw = bytearray()
                    async for chunk in request.stream():
                        if len(raw) + len(chunk) > 16384:
                            raise HTTPException(413, "Security request too large")
                        raw.extend(chunk)
                    request._body = bytes(raw)
                response = await original(request)
            except (RequestValidationError, ValueError, OverflowError, RecursionError):
                response = JSONResponse(
                    {
                        "detail": "Invalid security request. Check scope, fields and limits."
                    },
                    422,
                )
            except HTTPException as exc:
                response = JSONResponse(
                    {"detail": exc.detail}, exc.status_code, headers=exc.headers
                )
            except StorageChanged:
                response = JSONResponse(
                    {
                        "detail": "Security installation or policy changed. Refresh and review before retrying."
                    },
                    409,
                )
            except LookupError:
                response = JSONResponse({"detail": "Record no longer available"}, 404)
            except BlockingIOError:
                response = JSONResponse(
                    {"detail": "Monitoring busy or paused; retry later"}, 429
                )
            except (OSError, sqlite3.Error):
                response = JSONResponse(
                    {
                        "detail": "Security storage unavailable; check permissions and free space"
                    },
                    503,
                )
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Vary"] = "Authorization"
            return response

        return handle


security_router = APIRouter(route_class=SecurityRoute)


def start_monitor(app, config_path):
    from utils.dependencies import recovery_only_dependencies

    if recovery_only_dependencies():
        return
    try:
        manager = Monitor(Path(config_path).parent / ".dumb-security")
        app.state.security = manager
        manager.start()
    except Exception:
        # Optional monitoring must not break startup or expose storage details.
        from logging import getLogger

        getLogger(__name__).warning(
            "Security monitor unavailable. Check private storage and recovery state."
        )


def _monitor(request: Request) -> Monitor:
    manager = getattr(request.app.state, "security", None)
    if not manager or not manager.loaded:
        raise HTTPException(
            503,
            "Security monitoring unavailable. Check controller storage or recovery state.",
        )
    return manager


def _operator(user=Depends(get_optional_current_user)):
    if not user:
        raise HTTPException(
            403, "Enable DUMB authentication to manage security monitoring."
        )
    return user


@security_router.get("/status")
def status(request: Request, user=Depends(get_optional_current_user)):
    manager = getattr(request.app.state, "security", None)
    available = bool(user and manager and manager.loaded)
    reason = (
        ""
        if available
        else (
            "Enable DUMB authentication first."
            if not user
            else "Security storage unavailable or recovery active."
        )
    )
    return {
        "version": 1,
        "available": available,
        "enabled": bool(available and manager.policy.enabled),
        "reason": reason,
    }


@security_router.get("/overview")
def overview(user=Depends(_operator), manager=Depends(_monitor)):
    return manager.overview()


class PolicyEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_installation_id: str = Field(max_length=36)
    expected_revision: str = Field(min_length=1, max_length=36)
    settings: dict


@security_router.put("/settings")
def settings(body: PolicyEdit, user=Depends(_operator), manager=Depends(_monitor)):
    return manager.configure(
        parse_policy(body.settings),
        user,
        expected_installation_id=body.expected_installation_id,
        expected_revision=body.expected_revision,
    ).model_dump()


class HistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    section: str = Field(default="", max_length=40)
    service: str = Field(default="", max_length=128)
    q: str = Field(default="", max_length=256)
    rule: str = Field(default="", max_length=100)
    status: str = Field(default="", max_length=32)
    severity: str = Field(default="", max_length=12)
    since: int = Field(default=0, ge=0, le=2**40)
    until: int = Field(default=0, ge=0, le=2**40)
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=10000000)


@security_router.post("/history")
def history(query: HistoryQuery, user=Depends(_operator), manager=Depends(_monitor)):
    return manager.history(**query.model_dump())


class Action(BaseModel):
    expected_installation_id: str = Field(max_length=36)
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "acknowledge",
        "resolve",
        "reopen",
        "suppress",
        "reset_baseline",
        "purge",
        "scan_network",
        "remove_exception",
    ]
    id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    reason: str = Field(default="", max_length=120)
    hours: int | None = Field(default=None, ge=1, le=8760)


@security_router.post("/action")
def action(body: Action, user=Depends(_operator), manager=Depends(_monitor)):
    from utils.logger import redact_sensitive_log_data

    reason = redact_sensitive_log_data(body.reason)
    if not reason.isprintable() and reason:
        raise ValueError
    return manager.action(
        body.action,
        user,
        body.id,
        reason,
        body.hours,
        expected_installation_id=body.expected_installation_id,
    )


@security_router.post("/sensor")
def sensor(
    event: SensorEvent,
    credentials: HTTPAuthorizationCredentials | None = Depends(
        HTTPBearer(auto_error=False)
    ),
    manager=Depends(_monitor),
):
    token = sensor_token()
    if (
        not token
        or not credentials
        or not secrets.compare_digest(token.encode(), credentials.credentials.encode())
    ):
        raise HTTPException(401, "Sensor authorization required")
    if (
        not manager.auth()
        or not manager.policy.enabled
        or not manager.policy.sensors
        or manager.suspended
    ):
        raise HTTPException(403, "Sensor integration is disabled")
    return manager.sensor(event)
