import asyncio
import threading
import types
import unittest
from unittest.mock import patch

from api.routers import health as health_router


class HealthRouterTests(unittest.TestCase):
    def test_health_returns_healthy_when_healthcheck_succeeds(self):
        result = types.SimpleNamespace(returncode=0, stderr="")

        with patch.object(health_router.subprocess, "run", return_value=result) as run:
            response = asyncio.run(health_router.health_check())

        run.assert_called_once()
        called_args, called_kwargs = run.call_args
        self.assertEqual(called_args[0][0], health_router.sys.executable)
        self.assertEqual(called_args[0][1], health_router.healthcheck_script())
        self.assertTrue(called_kwargs["capture_output"])
        self.assertTrue(called_kwargs["text"])
        self.assertEqual(called_kwargs["timeout"], 8)
        self.assertEqual(response, {"status": "healthy"})

    def test_health_reports_unhealthy_on_non_zero_exit_code(self):
        result = types.SimpleNamespace(returncode=1, stderr="boom")

        with patch.object(health_router.subprocess, "run", return_value=result) as run:
            response = asyncio.run(health_router.health_check())

        run.assert_called_once()
        self.assertEqual(response, {"status": "unhealthy", "details": "boom"})

    def test_health_enforces_timeout(self):
        result = types.SimpleNamespace(returncode=0, stderr="")

        with patch.object(health_router.subprocess, "run", return_value=result) as run:
            asyncio.run(health_router.health_check())

        called_kwargs = run.call_args.kwargs
        self.assertEqual(called_kwargs["timeout"], 8)

    def test_healthcheck_subprocess_does_not_block_event_loop(self):
        release_subprocess = threading.Event()
        result = types.SimpleNamespace(returncode=0, stderr="")

        def wait_for_release(*_args, **_kwargs):
            release_subprocess.wait()
            return result

        async def verify_responsiveness():
            health_request = asyncio.create_task(health_router.health_check())
            heartbeat = asyncio.create_task(asyncio.sleep(0.02))
            await heartbeat
            responsive = not release_subprocess.is_set()
            release_subprocess.set()
            response = await health_request
            return responsive, response

        release_timer = threading.Timer(1, release_subprocess.set)
        release_timer.start()
        try:
            with patch.object(
                health_router.subprocess, "run", side_effect=wait_for_release
            ):
                responsive, response = asyncio.run(verify_responsiveness())
        finally:
            release_subprocess.set()
            release_timer.cancel()

        self.assertTrue(responsive)
        self.assertEqual(response, {"status": "healthy"})

    def test_health_sanitizes_newlines_in_stderr(self):
        result = types.SimpleNamespace(returncode=1, stderr="boom\nline2\nline3")

        with patch.object(health_router.subprocess, "run", return_value=result) as run:
            response = asyncio.run(health_router.health_check())

        run.assert_called_once()
        self.assertNotIn("\n", response["details"])

    def test_health_coalesces_concurrent_subprocesses(self):
        started = threading.Event()
        release_subprocess = threading.Event()
        result = types.SimpleNamespace(returncode=0, stderr="")

        def wait_for_release(*_args, **_kwargs):
            started.set()
            release_subprocess.wait()
            return result

        async def run_concurrent_checks():
            try:
                first = asyncio.create_task(health_router.health_check())
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                remaining = [
                    asyncio.create_task(health_router.health_check()) for _ in range(7)
                ]
                await asyncio.sleep(0)
                release_subprocess.set()
                return await asyncio.gather(first, *remaining)
            finally:
                release_subprocess.set()

        with patch.object(
            health_router.subprocess, "run", side_effect=wait_for_release
        ) as run:
            responses = asyncio.run(run_concurrent_checks())

        self.assertEqual(run.call_count, 1)
        self.assertEqual(responses, [{"status": "healthy"}] * 8)

    def test_health_clears_finished_task_after_waiter_cancellation(self):
        started = threading.Event()
        release_subprocess = threading.Event()
        result = types.SimpleNamespace(returncode=0, stderr="")

        def wait_for_release(*_args, **_kwargs):
            started.set()
            release_subprocess.wait()
            return result

        async def cancel_and_wait_for_cleanup():
            health_request = asyncio.create_task(health_router.health_check())
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            health_request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await health_request

            unfinished_task = health_router._healthcheck_task
            self.assertIsNotNone(unfinished_task)
            release_subprocess.set()
            await asyncio.wait_for(asyncio.shield(unfinished_task), timeout=2)
            await asyncio.sleep(0)
            self.assertIsNone(health_router._healthcheck_task)
            return await health_router.health_check()

        try:
            with patch.object(
                health_router.subprocess, "run", side_effect=wait_for_release
            ) as run:
                response = asyncio.run(cancel_and_wait_for_cleanup())
        finally:
            release_subprocess.set()

        self.assertEqual(response, {"status": "healthy"})
        self.assertEqual(run.call_count, 2)

    def test_health_retrieves_failure_after_sole_waiter_cancellation(self):
        started = threading.Event()
        release_subprocess = threading.Event()
        finished = threading.Event()
        loop_errors = []

        def fail_after_release(*_args, **_kwargs):
            started.set()
            release_subprocess.wait()
            raise RuntimeError("fixture failure")

        async def cancel_and_observe_failure():
            loop = asyncio.get_running_loop()
            loop.set_exception_handler(
                lambda _loop, context: loop_errors.append(context)
            )
            health_request = asyncio.create_task(health_router.health_check())
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            health_request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await health_request

            shared_task = health_router._healthcheck_task
            self.assertIsNotNone(shared_task)
            shared_task.add_done_callback(lambda _task: finished.set())
            release_subprocess.set()
            self.assertTrue(await asyncio.to_thread(finished.wait, 2))
            await asyncio.sleep(0)

        try:
            with patch.object(
                health_router.subprocess, "run", side_effect=fail_after_release
            ):
                asyncio.run(cancel_and_observe_failure())
        finally:
            release_subprocess.set()

        self.assertFalse(
            any(
                "Task exception was never retrieved" in str(error.get("message"))
                for error in loop_errors
            )
        )

    def test_health_failure_allows_a_subsequent_retry(self):
        result = types.SimpleNamespace(returncode=0, stderr="")

        async def run_failed_checks():
            checks = [
                asyncio.create_task(health_router.health_check()) for _ in range(8)
            ]
            return await asyncio.gather(*checks, return_exceptions=True)

        with patch.object(
            health_router.subprocess,
            "run",
            side_effect=RuntimeError("fixture failure"),
        ) as run:
            failures = asyncio.run(run_failed_checks())
            self.assertEqual(run.call_count, 1)
            self.assertTrue(
                all(
                    isinstance(error, health_router.HTTPException)
                    and error.status_code == 500
                    for error in failures
                )
            )

            run.side_effect = None
            run.return_value = result
            self.assertEqual(
                asyncio.run(health_router.health_check()), {"status": "healthy"}
            )
            self.assertEqual(run.call_count, 2)

    def test_health_maps_timeout_to_504(self):
        with patch.object(
            health_router.subprocess,
            "run",
            side_effect=health_router.subprocess.TimeoutExpired(
                cmd=[
                    health_router.sys.executable,
                    health_router.healthcheck_script(),
                ],
                timeout=8,
            ),
        ):
            with self.assertRaises(health_router.HTTPException) as exc:
                asyncio.run(health_router.health_check())

        self.assertEqual(exc.exception.status_code, 504)


if __name__ == "__main__":
    unittest.main()
