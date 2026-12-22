import asyncio
import os
import secrets
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST
from utils.dependencies import (
    get_api_state,
    get_logger,
    get_metrics_collector,
    get_metrics_history_manager,
    get_optional_current_user,
    get_process_handler,
)
from utils.config_loader import CONFIG_MANAGER
from utils.metrics_history_reader import prepare_history_series
from utils.metrics_history_store import MetricsHistoryBusyError
from utils.metrics_postgres import (
    MetricsPostgresActivationError,
    activate_metrics_postgresql,
)
from utils.prometheus_metrics import render_prometheus_system_metrics

metrics_router = APIRouter()
_PROMETHEUS_TOKEN_SECRET_PATH = Path("/run/secrets/DUMB_PROMETHEUS_TOKEN")


def _get_prometheus_token():
    try:
        secret = _PROMETHEUS_TOKEN_SECRET_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        secret = ""
    except (OSError, UnicodeError):
        return ""
    return secret or os.environ.get("DUMB_PROMETHEUS_TOKEN", "").strip()


async def _history_request(operation, *args, **kwargs):
    try:
        return await run_in_threadpool(operation, *args, **kwargs)
    except MetricsHistoryBusyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@metrics_router.get("")
async def get_metrics_snapshot(
    collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    return await run_in_threadpool(collector.snapshot)


@metrics_router.get("/prometheus", summary="Prometheus system metrics")
async def get_prometheus_metrics(
    authorization: str | None = Header(default=None),
    collector=Depends(get_metrics_collector),
):
    token = _get_prometheus_token()
    if not token:
        raise HTTPException(status_code=404, detail="Prometheus metrics are disabled")

    scheme, separator, supplied_token = (authorization or "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or not supplied_token.strip()
        or not secrets.compare_digest(
            supplied_token.strip().encode("utf-8"), token.encode("utf-8")
        )
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid Prometheus bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    system = await run_in_threadpool(collector.system_metrics)
    return Response(
        content=render_prometheus_system_metrics(system),
        media_type=CONTENT_TYPE_LATEST,
    )


@metrics_router.get("/filesystems")
async def get_metrics_filesystems(
    collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    configured_paths = (
        CONFIG_MANAGER.get("dumb", {}).get("metrics", {}).get("filesystem_paths", ["/"])
    )
    return {
        "configured_paths": configured_paths,
        "candidates": await run_in_threadpool(collector.list_filesystem_candidates),
    }


@metrics_router.get("/network-interfaces")
async def get_metrics_network_interfaces(
    collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    configured_interfaces = (
        CONFIG_MANAGER.get("dumb", {})
        .get("metrics", {})
        .get("network_interfaces", ["all"])
    )
    return {
        "configured_interfaces": configured_interfaces,
        "candidates": await run_in_threadpool(
            collector.list_network_interface_candidates
        ),
    }


@metrics_router.get("/database-health")
async def get_database_health(
    refresh: bool = Query(default=False),
    process_name: str | None = Query(default=None),
    collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    if refresh:
        service_id = (
            collector.database_health.service_id_for_process(
                CONFIG_MANAGER.config, process_name
            )
            if process_name
            else None
        )
        if not process_name or service_id:
            collector.database_health.invalidate(service_id)
    return await run_in_threadpool(
        collector.database_health.snapshot,
        CONFIG_MANAGER.config,
        details=True,
        refresh_if_stale=True,
        process_name=process_name,
    )


@metrics_router.get("/plex-status")
async def get_plex_status(
    refresh: bool = Query(default=False),
    collector=Depends(get_metrics_collector),
    current_user: str = Depends(get_optional_current_user),
):
    if refresh:
        collector.plex_status.invalidate()
    return await run_in_threadpool(
        collector.plex_status.snapshot,
        CONFIG_MANAGER.config,
        True,
        True,
    )


# Share only concurrent reads. Never retain snapshots across requests or restores.
_history_reads = {}


async def _shared_history_read(manager, since, full, limit):
    key = (asyncio.get_running_loop(), id(manager), since, full, limit)
    task = _history_reads.get(key)
    if task is None:

        async def read():
            try:
                return await _history_request(
                    manager.read, since=since, full=full, limit=limit, default_hours=6
                )
            finally:
                _history_reads.pop(key, None)

        task = asyncio.create_task(read())
        _history_reads[key] = task
        # Retrieve exceptions even if every waiting client disconnects.
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
    return await asyncio.shield(task)


@metrics_router.get("/history")
async def get_metrics_history(
    since: float | None = Query(default=None),
    full: bool = Query(default=False),
    limit: int = Query(default=5000),
    history_manager=Depends(get_metrics_history_manager),
    current_user: str = Depends(get_optional_current_user),
):
    items, truncated = await _shared_history_read(history_manager, since, full, limit)
    return {"items": items, "truncated": truncated}


@metrics_router.get("/history_series")
async def get_metrics_history_series(
    since: float | None = Query(default=None),
    full: bool = Query(default=False),
    limit: int = Query(default=5000),
    bucket_seconds: int | None = Query(default=None),
    max_points: int = Query(default=600),
    history_manager=Depends(get_metrics_history_manager),
    current_user: str = Depends(get_optional_current_user),
):
    items, truncated = await _shared_history_read(history_manager, since, full, limit)
    items, series, truncated, stats, bucket_seconds = await run_in_threadpool(
        prepare_history_series,
        items,
        truncated=truncated,
        since=since,
        full=full,
        default_hours=6,
        bucket_seconds=bucket_seconds,
        max_points=max_points,
    )
    timestamps = [item.get("timestamp") for item in items]
    return {
        "items": items,
        "series": series,
        "timestamps": timestamps,
        "truncated": truncated,
        "stats": stats,
        "bucket_seconds": bucket_seconds,
    }


@metrics_router.get("/history/storage")
async def get_metrics_history_storage(
    probe_postgresql: bool = Query(default=False),
    history_manager=Depends(get_metrics_history_manager),
    current_user: str = Depends(get_optional_current_user),
):
    return await _history_request(
        history_manager.status, probe_postgresql=probe_postgresql
    )


@metrics_router.post("/history/migrate")
async def migrate_metrics_history(
    force: bool = Query(default=False),
    history_manager=Depends(get_metrics_history_manager),
    current_user: str = Depends(get_optional_current_user),
):
    return await _history_request(history_manager.migrate_legacy, force=force)


@metrics_router.post("/history/storage/activate-postgresql")
async def activate_metrics_history_postgresql(
    process_handler=Depends(get_process_handler),
    api_state=Depends(get_api_state),
    history_manager=Depends(get_metrics_history_manager),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    try:
        return await run_in_threadpool(
            activate_metrics_postgresql,
            CONFIG_MANAGER,
            process_handler,
            api_state,
            history_manager,
            logger,
        )
    except MetricsPostgresActivationError as exc:
        logger.error(
            "PostgreSQL Metrics activation failed during %s: %s",
            exc.stage,
            exc,
        )
        status_code = 409 if exc.stage == "busy" else 503
        raise HTTPException(
            status_code=status_code,
            detail=(
                "PostgreSQL Metrics activation is already running."
                if exc.stage == "busy"
                else f"PostgreSQL Metrics activation failed during {exc.stage}. "
                "SQLite remains active; check the DUMB logs and retry."
            ),
        ) from None
