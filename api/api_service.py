import asyncio

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from anyio import CancelScope
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute, APIWebSocketRoute
from scalar_fastapi import get_scalar_api_reference
from fastapi.responses import HTMLResponse, JSONResponse
from contextlib import asynccontextmanager
from uvicorn.config import Config
from uvicorn.server import Server
from utils.dependencies import (
    get_api_state,
    get_process_handler,
    get_logger,
    get_websocket_manager,
    get_metrics_manager,
    get_metrics_collector,
    get_metrics_history_manager,
    get_notification_manager,
    get_rclone_optimizer_manager,
    get_media_protection_manager,
)
from api.routers.process import process_router
from api.routers.security import security_router, start_monitor
from api.routers.external_connections import external_connections_router
from api.routers.external_arr_status import external_arr_status_router
from api.routers.external_mappings import external_mappings_router
from api.routers.external_admin import external_admin_router
from utils.security_audit import audit_request
from api.routers.external_edits import edit_router
from api.routers.cleanuparr import cleanuparr_router
from api.routers.infinidysk_v2 import infinidysk_v2_router
from api.routers.backup_storage import backup_storage_router
from api.routers.installation_backup import installation_backup_router
from api.routers.setup import setup_router, shutdown_setup_coordinator
from api.routers.config import config_router
from api.routers.health import health_router
from api.routers.logs import logs_router
from api.routers.websocket_logs import websocket_router
from api.routers.metrics import metrics_router
from api.routers.websocket_metrics import websocket_metrics_router
from api.routers.websocket_status import websocket_status_router
from api.routers.auth import auth_router
from api.routers.seerr_sync import seerr_sync_router
from api.routers.ai import ai_router
from api.routers.remote_nodes import node_router
from api.routers.notifications import notifications_router
from api.routers.authelia import authelia_router
from api.routers.rclone_optimizer import rclone_optimizer_router
from api.routers.media_protection import media_protection_router
from api.routers.external_transfer import transfer_router
from api.routers.preferences import preferences_router
from api.routers.service_policies import service_policies_router
from utils.config_loader import CONFIG_MANAGER
from utils.managed_config_files import AuthenticationStorageError
from utils.project_metadata import get_project_version
from utils.runtime_paths import pyproject_file
import threading

_DEFAULT_ALLOWED_ORIGINS = ["http://localhost", "http://localhost:8000"]
_UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MIGRATION_OWNED_API_PREFIXES = (
    "/process/installation-backups/",
    "/process/infinidysk-v2/",
    "/process/infinidysk-migration/",
    "/process/postgres-migration/",
    "/process/arr-postgres-migration/",
)


def _requires_namespace_mutation_reservation(method: str, path: str) -> bool:
    """Return whether an API request can overlap namespace-owned state."""

    normalized_method = str(method or "").upper()
    normalized_path = str(path or "")
    if normalized_method not in _UNSAFE_HTTP_METHODS:
        return False
    if normalized_path == "/auth" or normalized_path.startswith("/auth/"):
        # Authentication remains available so the operator can inspect and
        # recover a blocked migration through the DUMB control plane.
        return False
    return not any(
        normalized_path.startswith(prefix) for prefix in _MIGRATION_OWNED_API_PREFIXES
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    await run_in_threadpool(start_monitor, app, CONFIG_MANAGER.file_path)
    try:
        yield
    finally:
        manager = getattr(app.state, "security", None)
        if manager:
            await run_in_threadpool(manager.close)
    shutdown_setup_coordinator()
    from utils.installation_backup import get_installation_backup_manager

    get_installation_backup_manager(CONFIG_MANAGER).shutdown()
    from utils.dependencies import recovery_only_dependencies

    if recovery_only_dependencies():
        return
    media_protection_manager = get_media_protection_manager()
    media_protection_manager.shutdown()
    rclone_optimizer_manager = get_rclone_optimizer_manager()
    rclone_optimizer_manager.shutdown()
    notification_manager = get_notification_manager()
    logger = get_logger()
    logger.info("Shutting down notification utility...")
    notification_manager.shutdown()
    websocket_manager = get_websocket_manager()
    logger.info("Shutting down WebSocket manager...")
    await websocket_manager.shutdown()
    logger.info("WebSocket manager shutdown complete.")


def get_version_from_pyproject(path=None) -> str:
    return get_project_version(path or pyproject_file())


def _normalize_cors_origins(origins):
    if origins is None:
        return list(_DEFAULT_ALLOWED_ORIGINS)

    if isinstance(origins, str):
        origins = [origins]
    elif not isinstance(origins, list):
        return list(_DEFAULT_ALLOWED_ORIGINS)

    normalized = []
    seen = set()
    for origin in origins:
        if not isinstance(origin, str):
            continue
        value = origin.strip()
        if not value or value == "*":
            continue
        if value not in seen:
            normalized.append(value)
            seen.add(value)

    if not normalized:
        return list(_DEFAULT_ALLOWED_ORIGINS)

    return normalized


def create_app() -> FastAPI:
    app = FastAPI(
        title="Distributed Unlimited Media Bridge",
        version=get_version_from_pyproject(),
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(AuthenticationStorageError)
    async def authentication_storage_unavailable(_request, error):
        return JSONResponse(
            status_code=503,
            content={"detail": str(error)},
            headers={"Cache-Control": "no-store"},
        )

    app.dependency_overrides[get_process_handler] = get_process_handler
    app.dependency_overrides[get_logger] = get_logger
    app.dependency_overrides[get_api_state] = get_api_state
    app.dependency_overrides[get_websocket_manager] = get_websocket_manager
    app.dependency_overrides[get_metrics_manager] = get_metrics_manager
    app.dependency_overrides[get_metrics_collector] = get_metrics_collector
    app.dependency_overrides[get_metrics_history_manager] = get_metrics_history_manager
    app.dependency_overrides[get_notification_manager] = get_notification_manager
    app.dependency_overrides[get_rclone_optimizer_manager] = (
        get_rclone_optimizer_manager
    )
    app.dependency_overrides[get_media_protection_manager] = (
        get_media_protection_manager
    )

    # A disconnected request must not abandon an acquired migration fence while
    # its cleanup is queued behind other worker-pool work.
    admission_cleanups: set[asyncio.Task] = set()

    async def namespace_mutation_admission(request, call_next):
        """Serialize unsafe API work with full InfiniDysk namespace jobs.

        The reservation is recorded only while holding the short shared RLock,
        then remains as an opaque token while the async request runs. This
        avoids holding a thread-owned RLock across ``await`` while still making
        namespace admission bidirectionally atomic with every API mutation.
        """

        from utils.installation_backup import installation_backup_blocker

        held = await run_in_threadpool(installation_backup_blocker)
        safe_reads = {
            "/process",
            "/process/",
            "/process/capabilities",
            "/process/processes",
            "/process/startup-status",
            "/openapi.json",
            "/scalar",
        }
        if (
            held
            and request.method.upper() in {"GET", "HEAD"}
            and not (
                request.url.path in safe_reads
                or request.url.path.startswith("/process/installation-backups/")
                or request.url.path == "/process/backup-storage"
                or request.url.path.startswith("/auth")
            )
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "An installation backup, restore or recovery is controlling persistence. Use Backup and restore for status."
                },
            )
        if (
            request.method.upper() in _UNSAFE_HTTP_METHODS
            and not request.url.path.startswith("/process/installation-backups/")
            and request.url.path not in {"/auth/login", "/auth/refresh", "/auth/logout"}
            and not (
                request.method.upper() == "POST" and request.url.path == "/auth/verify"
            )
            and await run_in_threadpool(installation_backup_blocker)
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "An installation backup, restore or recovery is controlling persistence. Use Backup and restore for status."
                },
            )
        if not _requires_namespace_mutation_reservation(
            request.method, request.url.path
        ):
            return await call_next(request)

        from utils.infinidysk_migration_admission import (
            ACTIVE_NAMESPACE_MIGRATION_BLOCKER,
            InfiniDyskMigrationAdmissionError,
            release_infinidysk_external_mutation,
            reserve_infinidysk_external_mutation,
        )

        reservation_state = {"closed": False, "token": None}
        reservation_lock = threading.Lock()

        def reserve_request():
            token = reserve_infinidysk_external_mutation(
                f"API {request.method} {request.url.path}"
            )
            with reservation_lock:
                if not reservation_state["closed"]:
                    reservation_state["token"] = token
                    return
            # A direct task cancellation can abandon a worker despite AnyIO's
            # shield. The worker then owns cleanup of its late reservation.
            release_infinidysk_external_mutation(token)

        try:
            try:
                # Admission can wait for another controller thread. Keep that
                # wait off the event loop and preserve token ownership on cancel.
                with CancelScope(shield=True):
                    await run_in_threadpool(reserve_request)
            except InfiniDyskMigrationAdmissionError:
                return JSONResponse(
                    status_code=409,
                    content={"detail": ACTIVE_NAMESPACE_MIGRATION_BLOCKER},
                )
            return await call_next(request)
        finally:
            with reservation_lock:
                reservation_state["closed"] = True
                reservation = reservation_state["token"]
                reservation_state["token"] = None
            if reservation is not None:
                cleanup = asyncio.create_task(
                    run_in_threadpool(release_infinidysk_external_mutation, reservation)
                )
                admission_cleanups.add(cleanup)
                cleanup.add_done_callback(admission_cleanups.discard)
                with CancelScope(shield=True):
                    await asyncio.shield(cleanup)

    # Preserve one middleware/task boundary for admission cancellation. An
    # additional BaseHTTPMiddleware layer would change cleanup ownership.
    @app.middleware("http")
    async def admitted_request(request, call_next):
        async def admitted(current):
            return await namespace_mutation_admission(current, call_next)

        return await audit_request(request, admitted)

    # Node names may themselves be "activity" or "mappings". Match the
    # literal namespace before the /{service_id}/... application routes.
    app.include_router(
        node_router,
        prefix="/process/external-connections/nodes",
        tags=["Remote agents"],
    )
    app.include_router(
        external_connections_router,
        prefix="/process/external-connections",
        tags=["External connections"],
    )
    app.include_router(
        external_arr_status_router,
        prefix="/process",
        tags=["External Arr status"],
    )
    app.include_router(
        external_mappings_router,
        prefix="/process/external-connections",
        tags=["External connections"],
    )
    app.include_router(
        external_admin_router,
        prefix="/process/external-connections/admin",
        tags=["External connection administration"],
    )
    app.include_router(security_router, prefix="/security", tags=["Security"])
    app.include_router(
        edit_router,
        prefix="/process/external-connections",
        tags=["External connection edits"],
    )
    app.include_router(auth_router, prefix="/auth", tags=["Authentication"])
    app.include_router(process_router, prefix="/process", tags=["Process Management"])
    app.include_router(
        cleanuparr_router, prefix="/process", tags=["Cleanuparr Migration"]
    )
    app.include_router(infinidysk_v2_router, prefix="/process", tags=["InfiniDysk 2.x"])
    app.include_router(
        backup_storage_router, prefix="/process", tags=["Backup storage"]
    )
    app.include_router(
        installation_backup_router, prefix="/process", tags=["Installation backups"]
    )
    app.include_router(
        setup_router, prefix="/process/setup", tags=["Arrangement Setup"]
    )
    app.include_router(
        rclone_optimizer_router,
        prefix="/process",
        tags=["Rclone Optimizer"],
    )
    app.include_router(
        media_protection_router,
        prefix="/process",
        tags=["Media Protection"],
    )
    app.include_router(config_router, prefix="/config", tags=["Configuration"])
    app.include_router(
        service_policies_router, prefix="/config", tags=["Service Policies"]
    )
    app.include_router(
        transfer_router,
        prefix="/process/external-connections/transfer",
        tags=["External definitions"],
    )
    app.include_router(preferences_router, prefix="/preferences", tags=["Preferences"])
    app.include_router(health_router, prefix="/health", tags=["Health"])
    app.include_router(logs_router, prefix="/logs", tags=["Logs"])
    app.include_router(metrics_router, prefix="/metrics", tags=["Metrics"])
    app.include_router(seerr_sync_router, prefix="/seerr-sync", tags=["Seerr Sync"])
    app.include_router(ai_router, prefix="/ai", tags=["AI Assistant"])
    app.include_router(
        notifications_router, prefix="/notifications", tags=["Notifications"]
    )
    app.include_router(
        authelia_router, prefix="/integrations/authelia", tags=["Authelia"]
    )
    app.include_router(websocket_router, prefix="/ws", tags=["WebSocket Logs"])
    app.include_router(
        websocket_metrics_router, prefix="/ws", tags=["WebSocket Metrics"]
    )
    app.include_router(websocket_status_router, prefix="/ws", tags=["WebSocket Status"])

    @app.get("/scalar", include_in_schema=False)
    async def scalar_docs():
        return get_scalar_api_reference(
            openapi_url="openapi.json",
            title=app.title,
        )

    logger = get_logger()
    for route in app.routes:
        if isinstance(route, APIRoute):
            logger.debug(f"Route: {route.path} | Methods: {route.methods}")
        elif isinstance(route, APIWebSocketRoute):
            logger.debug(f"WebSocket Route: {route.path}")

    origin_from_config = (
        CONFIG_MANAGER.config.get("dumb", {}).get("frontend", {}).get("origins", None)
    )
    origins = _normalize_cors_origins(origin_from_config)

    configured_values = [
        v
        for v in (
            origin_from_config
            if isinstance(origin_from_config, list)
            else [origin_from_config]
        )
        if isinstance(v, str)
    ]
    configured_set = set(
        value.strip() for value in configured_values if value is not None
    )
    allow_credentials = "*" not in configured_set
    if not allow_credentials:
        logger.warning(
            "Disabling CORS credentials because wildcard origins are not safe with cookies"
        )
    logger.info(f"Allowed CORS origins set to: {origins}")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    return app


def start_fastapi_process():
    app = create_app()

    host = (
        CONFIG_MANAGER.config.get("dumb", {})
        .get("api_service", {})
        .get("host", "0.0.0.0")
    )
    port = (
        CONFIG_MANAGER.config.get("dumb", {}).get("api_service", {}).get("port", 8000)
    )
    log_level = (
        CONFIG_MANAGER.config.get("dumb", {})
        .get("api_service", {})
        .get("log_level", "info")
        .lower()
    )
    logger = get_logger()

    def run_server():
        config = Config(
            app=app,
            host=host,
            port=port,
            log_config=None,
            log_level=log_level,
        )
        server = Server(config)
        server.run()

    uvicorn_thread = threading.Thread(target=run_server, daemon=True)
    uvicorn_thread.start()
    logger.info(f"Started FastAPI server at {host}:{port}")
