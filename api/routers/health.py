import asyncio
import subprocess
import sys

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from utils.runtime_paths import healthcheck_script

health_router = APIRouter()
_HEALTHCHECK_TIMEOUT_SECONDS = 8
_healthcheck_task: asyncio.Task | None = None


def _sanitize_health_output(details: str) -> str:
    safe = (details or "").replace("\x00", "")
    safe = " ".join(safe.splitlines())
    return safe[:200]


def _clear_finished_healthcheck(task: asyncio.Task) -> None:
    global _healthcheck_task

    if task.done() and not task.cancelled():
        task.exception()
    if _healthcheck_task is task:
        _healthcheck_task = None


async def _run_healthcheck():
    try:
        result = await run_in_threadpool(
            subprocess.run,
            [sys.executable, healthcheck_script()],
            capture_output=True,
            text=True,
            timeout=_HEALTHCHECK_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            return {
                "status": "unhealthy",
                "details": _sanitize_health_output(result.stderr),
            }
        return {"status": "healthy"}
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Healthcheck timed out")
    except Exception as e:
        raise HTTPException(
            status_code=500, detail="Failed to run health check. Please try again."
        ) from None


@health_router.get("")
async def health_check():
    """Return the container health result, sharing one in-flight subprocess.

    Health checks are read-only and identical for concurrent callers.  Sharing
    only the in-flight task avoids spawning a subprocess per poll while still
    allowing every completed or failed request to be retried normally.
    """
    global _healthcheck_task

    loop = asyncio.get_running_loop()
    task = _healthcheck_task
    if task is None or task.done() or task.get_loop() is not loop:
        task = loop.create_task(_run_healthcheck())
        task.add_done_callback(_clear_finished_healthcheck)
        _healthcheck_task = task

    try:
        return await asyncio.shield(task)
    finally:
        if task.done():
            _clear_finished_healthcheck(task)
