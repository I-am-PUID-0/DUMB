import asyncio
import json
import threading
import tempfile
import unittest
import io
import urllib.error
from pathlib import Path
from unittest.mock import patch

from api.routers import seerr_sync as seerr_sync_router
from utils import seerr_sync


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

        def held_clear(_fingerprint=None):
            release_write.wait()
            return 0

        with (
            patch.object(
                seerr_sync_router,
                "clear_failed_sync_requests",
                side_effect=held_clear,
            ),
        ):
            response = self.assert_event_loop_responsive(
                lambda: seerr_sync_router.clear_failed_requests(None, None),
                release_write,
            )

        self.assertEqual(response["cleared"], 0)


class SeerrSyncPersistentStateTests(unittest.TestCase):
    def test_only_explicit_duplicate_conflicts_use_the_daily_recheck(self):
        for message, reason in [
            ("Request for this media already exists", "already_exists"),
            ("Unexpected conflict", "HTTP 409"),
        ]:
            error = urllib.error.HTTPError(
                "https://example.invalid",
                409,
                "Conflict",
                {},
                io.BytesIO(json.dumps({"message": message}).encode()),
            )
            with patch.object(seerr_sync, "safe_urlopen", side_effect=error):
                self.assertEqual(
                    seerr_sync._create_request(
                        "https://example.invalid",
                        "test",
                        {"media": {"mediaType": "movie", "tmdbId": 42}},
                    ),
                    (None, reason),
                )

    def test_idless_responses_do_not_create_owned_mappings(self):
        covered = {"message": "No seasons available to request"}
        for kind, seasons, response, expected in [
            ("tv", [{"seasonNumber": 1}], covered, "already_exists"),
            ("tv", [], covered, "response missing id"),
            ("movie", [1], covered, "response missing id"),
            ("tv", [1], {"media": {"private": True}}, "response missing id"),
        ]:
            with (
                self.subTest(kind=kind, seasons=seasons),
                patch.object(seerr_sync, "_seerr_req", return_value=response),
            ):
                request = {
                    "media": {"mediaType": kind, "tmdbId": 42},
                    "seasons": seasons,
                }
                self.assertEqual(
                    seerr_sync._create_request(
                        "https://example.invalid", "test", request
                    ),
                    (None, expected),
                )

    def test_incomplete_page_is_not_a_deletion(self):
        page = {"results": [{"status": 2}], "pageInfo": {"results": 2}}
        with patch.object(
            seerr_sync, "_seerr_req", side_effect=[page, None]
        ) as request:
            self.assertIsNone(
                seerr_sync._poll_requests("https://example.invalid", "test", {})
            )
            self.assertEqual(request.call_count, 2)

    def test_clear_all_failed_requests_preserves_other_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "seerr_sync_state.json"
            initial = {
                "last_poll_ts": "before-clear",
                "requests": {"movie:42:False": {"primary_id": 42}},
                "failed": {
                    "movie:42:False||first": {"error": "temporary"},
                    "tv:101:False||second": {"error": "unavailable"},
                },
            }
            with patch.object(seerr_sync, "_SYNC_STATE_FILE", str(state_path)):
                seerr_sync._save_sync_state(initial)
                cleared = seerr_sync.clear_failed_sync_requests()
                saved = seerr_sync._load_sync_state()

            self.assertEqual(cleared, 2)
            self.assertEqual(saved["failed"], {})
            self.assertEqual(saved["last_poll_ts"], "before-clear")
            self.assertIn("movie:42:False", saved["requests"])

    def test_cycle_save_does_not_restore_failures_cleared_during_remote_work(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "seerr_sync_state.json"
            initial = {
                "last_poll_ts": "before-cycle",
                "requests": {},
                "failed": {
                    "movie:42:False||subordinate": {
                        "error": "temporary",
                        "failed_at": "2026-12-20T07:00:00Z",
                    }
                },
            }
            with patch.object(seerr_sync, "_SYNC_STATE_FILE", str(state_path)):
                seerr_sync._save_sync_state(initial)
                cycle_state = seerr_sync._load_sync_state()

                cleared = seerr_sync.clear_failed_sync_requests("movie:42:False")
                cycle_state["last_poll_ts"] = "after-cycle"
                cycle_state["requests"]["movie:99:False"] = {
                    "primary_id": 99,
                    "subordinates": {},
                }
                cycle_state["failed"]["tv:101:False||subordinate"] = {
                    "error": "new failure",
                    "failed_at": "2026-12-20T08:00:00Z",
                }
                seerr_sync._save_sync_state(cycle_state, initial)

                saved = seerr_sync._load_sync_state()

            self.assertEqual(cleared, 1)
            self.assertEqual(saved["last_poll_ts"], "after-cycle")
            self.assertIn("movie:99:False", saved["requests"])
            self.assertNotIn("movie:42:False||subordinate", saved["failed"])
            self.assertEqual(
                saved["failed"]["tv:101:False||subordinate"]["error"],
                "new failure",
            )
            self.assertEqual(json.loads(state_path.read_text()), saved)


if __name__ == "__main__":
    unittest.main()
