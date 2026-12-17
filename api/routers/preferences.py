"""Caller-bound notice presentation state, independent of operational actions."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from utils.notice_preferences import (
    MAX_UPDATES,
    NoticePreferencesError,
    NoticePreferencesStore,
    NoticePrincipal,
)
from utils.startup_history_preferences import (
    StartupHistoryPreferencesStore,
    require_dismissible_startup_history,
    validate_startup_history_updates,
)
from utils.cleanuparr_preferences import CleanuparrNoticePreferencesStore
from utils.cleanuparr_native_signin_preferences import (
    CleanuparrNativeSigninPreferencesStore,
)


class NoticePreferenceRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def bounded_handler(request):
            try:
                if request.method == "PATCH":
                    chunks, length = [], 0
                    async for chunk in request.stream():
                        length += len(chunk)
                        if length > 32768:
                            raise HTTPException(
                                413, "The preference request is too large."
                            )
                        chunks.append(chunk)
                    request._body = b"".join(chunks)
                response = await original(request)
            except RequestValidationError:
                response = JSONResponse(
                    status_code=422,
                    content={
                        "detail": "Check the notice preference request fields. Supplied values are omitted."
                    },
                )
            except HTTPException as error:
                response = JSONResponse(
                    status_code=error.status_code,
                    content={"detail": error.detail},
                    headers=error.headers,
                )
            response.headers["Cache-Control"] = "no-store, private"
            response.headers["Vary"] = "Authorization, Cookie"
            return response

        return bounded_handler


preferences_router = APIRouter(route_class=NoticePreferenceRoute)


class NoticePreferencePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_installation_id: str | None = Field(..., strict=True, max_length=36)
    expected_principal_id: str = Field(
        ..., strict=True, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$"
    )
    updates: list[dict] = Field(..., min_length=1, max_length=MAX_UPDATES)


def get_notice_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(
        HTTPBearer(auto_error=False)
    ),
):
    from utils.auth import decode_token
    from utils.auth_config import AuthConfigManager

    auth = AuthConfigManager()
    if not auth.is_auth_enabled():
        return NoticePrincipal.shared()
    if credentials is None:
        raise HTTPException(401, "Authentication required")
    payload = decode_token(credentials.credentials)
    if (
        payload is None
        or payload.type != "access"
        or not auth.validate_token_principal(payload)
    ):
        raise HTTPException(401, "The authenticated principal is no longer authorized")
    return NoticePrincipal.account(payload.provider or "local", payload.sub)


def get_notice_preferences_store():
    from utils.config_loader import CONFIG_MANAGER

    try:
        return NoticePreferencesStore(CONFIG_MANAGER.file_path)
    except (NoticePreferencesError, TypeError, ValueError):
        raise HTTPException(503, "Notice preference storage is unavailable.") from None


def get_startup_history_preferences_store():
    from utils.config_loader import CONFIG_MANAGER

    try:
        return StartupHistoryPreferencesStore(CONFIG_MANAGER.file_path)
    except (NoticePreferencesError, TypeError, ValueError):
        raise HTTPException(
            503, "Startup history preferences are unavailable."
        ) from None


def get_cleanuparr_notice_preferences_store():
    from utils.config_loader import CONFIG_MANAGER

    try:
        return CleanuparrNoticePreferencesStore(CONFIG_MANAGER.file_path)
    except (NoticePreferencesError, TypeError, ValueError):
        raise HTTPException(
            503, "Migration notice preferences are unavailable."
        ) from None


def get_cleanuparr_native_signin_preferences_store():
    from utils.config_loader import CONFIG_MANAGER

    try:
        return CleanuparrNativeSigninPreferencesStore(CONFIG_MANAGER.file_path)
    except (NoticePreferencesError, TypeError, ValueError):
        raise HTTPException(
            503, "Native sign-in preferences are unavailable."
        ) from None


def get_startup_history_status():
    from utils.dependencies import get_process_handler

    return get_process_handler().get_startup_status()


def _preference_error(error):
    return HTTPException(
        error.status_code, detail={"code": error.code, "message": str(error)}
    )


@preferences_router.get("/notices")
def get_notice_preferences(
    principal=Depends(get_notice_principal),
    store=Depends(get_notice_preferences_store),
):
    try:
        return store.get(principal)
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.patch("/notices")
def patch_notice_preferences(
    request: NoticePreferencePatch,
    principal=Depends(get_notice_principal),
    store=Depends(get_notice_preferences_store),
):
    try:
        return store.patch(
            principal,
            request.updates,
            expected_installation_id=request.expected_installation_id,
            expected_principal_id=request.expected_principal_id,
        )
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.get("/startup-history")
def get_startup_history_preferences(
    principal=Depends(get_notice_principal),
    store=Depends(get_startup_history_preferences_store),
):
    try:
        return store.get(principal)
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.get("/cleanuparr-migration")
def get_cleanuparr_notice_preferences(
    principal=Depends(get_notice_principal),
    store=Depends(get_cleanuparr_notice_preferences_store),
):
    try:
        return store.get(principal)
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.patch("/cleanuparr-migration")
def patch_cleanuparr_notice_preferences(
    request: NoticePreferencePatch,
    principal=Depends(get_notice_principal),
    store=Depends(get_cleanuparr_notice_preferences_store),
):
    try:
        return store.patch(
            principal,
            request.updates,
            expected_installation_id=request.expected_installation_id,
            expected_principal_id=request.expected_principal_id,
        )
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.patch("/startup-history")
def patch_startup_history_preferences(
    request: NoticePreferencePatch,
    principal=Depends(get_notice_principal),
    store=Depends(get_startup_history_preferences_store),
    startup=Depends(get_startup_history_status),
):
    try:
        updates = validate_startup_history_updates(request.updates)
        require_dismissible_startup_history(updates, startup)
        return store.patch(
            principal,
            updates,
            expected_installation_id=request.expected_installation_id,
            expected_principal_id=request.expected_principal_id,
        )
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.get("/cleanuparr-native-signin")
def get_cleanuparr_native_signin_preferences(
    principal=Depends(get_notice_principal),
    store=Depends(get_cleanuparr_native_signin_preferences_store),
):
    try:
        return store.get(principal)
    except NoticePreferencesError as error:
        raise _preference_error(error) from None


@preferences_router.patch("/cleanuparr-native-signin")
def patch_cleanuparr_native_signin_preferences(
    request: NoticePreferencePatch,
    principal=Depends(get_notice_principal),
    store=Depends(get_cleanuparr_native_signin_preferences_store),
):
    try:
        return store.patch(
            principal,
            request.updates,
            expected_installation_id=request.expected_installation_id,
            expected_principal_id=request.expected_principal_id,
        )
    except NoticePreferencesError as error:
        raise _preference_error(error) from None
