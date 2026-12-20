import asyncio
import threading
import unittest
from unittest.mock import patch

from api.routers import seerr_sync as seerr_sync_router


class SeerrSyncRouterConcurrencyTests(unittest.TestCase):
    def assert_event_loop_responsive(self, operation, release):
        async def verify_responsiveness():
            request = asyncio.create_task(operation())
            await asyncio.sleep(0.02)
            responsive = not release.is_set()
            release.set()
            return responsive, await request

        release_timer = threading.Timer(5, release.set)
        release_timer.start()
        try:
            responsive, response = asyncio.run(verify_responsiveness())
        finally:
            release.set()
            release_timer.cancel()
        self.assertTrue(responsive)
        return response

    def test_status_file_read_does_not_block_the_event_loop(self):
        release_read = threading.Event()
        state = {"last_poll_ts": None, "requests": {}, "failed": {}}

        def held_read():
            release_read.wait()
            return state

        with (
            patch.object(
                seerr_sync_router, "_get_sync_config", return_value={"enabled": True}
            ),
            patch.object(seerr_sync_router, "_load_sync_state", side_effect=held_read),
        ):
            response = self.assert_event_loop_responsive(
                lambda: seerr_sync_router.get_seerr_sync_status(None), release_read
            )

        self.assertTrue(response["enabled"])
        self.assertEqual(response["status"], "active")

    def test_connection_probe_does_not_block_the_event_loop(self):
        release_probe = threading.Event()

        def held_probe(*_args, **_kwargs):
            release_probe.wait()
            return {"version": "test"}

        payload = seerr_sync_router.SeerrSyncTestRequest(
            url="http://seerr.example.invalid", api_key="fixture-key"
        )
        with (
            patch.object(
                seerr_sync_router, "_join_url", return_value="http://seerr/status"
            ),
            patch.object(seerr_sync_router, "_seerr_req", side_effect=held_probe),
        ):
            response = self.assert_event_loop_responsive(
                lambda: seerr_sync_router.test_seerr_sync_connection(payload, None),
                release_probe,
            )

        self.assertEqual(response, {"ok": True, "status": {"version": "test"}})

    def test_failed_request_state_write_does_not_block_the_event_loop(self):
        release_write = threading.Event()
        state = {"failed": {"fixture||subordinate": {"error": "temporary"}}}

        def held_write(_state):
            release_write.wait()

        with (
            patch.object(seerr_sync_router, "_load_sync_state", return_value=state),
            patch.object(seerr_sync_router, "_save_sync_state", side_effect=held_write),
        ):
            response = self.assert_event_loop_responsive(
                lambda: seerr_sync_router.clear_failed_requests(None, None),
                release_write,
            )

        self.assertEqual(response["cleared"], 1)


if __name__ == "__main__":
    unittest.main()
