import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from tests import test_infinidysk_v2_postgres as postgres_fixtures
from utils import media_protection
from utils.infinidysk_v2_protection import CutoverProtection


class CutoverProtectionTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.job = {"job_id": "example-job", "status": "syncing"}
        self.protection = CutoverProtection(clock=lambda: self.now)
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.handler = Mock()
        self.handler.stop_process.return_value = (True, None)
        self.media = media_protection.MediaProtectionManager(
            self.handler, Mock(), state_path=Path(directory) / "state.json"
        )
        self.addCleanup(self.media.shutdown)
        self.enterContext(
            patch.object(
                media_protection,
                "infinidysk_namespace_migration_active",
                return_value=False,
            )
        )
        self.enterContext(patch.object(media_protection, "notify_event"))
        self.servers = {
            "silo": ("Private server", "unknown"),
            "plex": ("Private player", "idle"),
        }
        self.media.affected_media_servers = Mock(
            side_effect=lambda _: [
                {"key": key, "process_name": name, "running": True}
                for key, (name, _) in self.servers.items()
            ]
        )
        self.guard = Mock(return_value={"changed": ["scan"]})

        def adapter(key, name, logger):
            item = Mock()
            item.activity.return_value = {
                "state": self.servers[key][1],
                "reason": "private vendor reason",
            }
            item.enter_scan_guard = self.guard
            return item

        self.enterContext(
            patch.object(media_protection, "build_adapter", side_effect=adapter)
        )

    def begin(self, **options):
        return self.protection.begin(
            self.media,
            "InfiniDysk",
            self.job,
            {"job_id": self.job["job_id"], **options},
        )

    def review(self):
        with self.assertRaisesRegex(ValueError, "Library protection deferred"):
            self.begin()
        status = self.protection.status(self.job)
        self.assertTrue(status["allow_stop_now"])
        self.assertRegex(status["review_id"], r"^[a-zA-Z0-9_-]{32,160}$")
        return {
            "protection_override": "stop_now",
            "protection_review_id": status["review_id"],
        }

    def assert_untouched(self):
        self.handler.stop_process.assert_not_called()
        self.guard.assert_not_called()
        self.assertEqual({}, self.media.incidents)
        self.assertFalse(self.media.state_path.exists())

    def deferred_cutover(self):
        native = postgres_fixtures.NativePostgresTests()
        self.addCleanup(native.doCleanups)
        native.setUp()
        native.handler.media_protection_manager = self.media
        job = native.begin()
        native.view["migration"]["state"] = "syncing"
        request = native.action(job, "cutover")
        with self.assertRaisesRegex(ValueError, "Library protection deferred") as error:
            native.manager.cutover(request)
        self.assertIn(
            "Library protection deferred PostgreSQL cutover. Plex: idle; Silo: activity unknown.",
            str(error.exception),
        )
        self.assertNotIn("private", str(error.exception).lower())
        status = native.manager.status()
        self.assertEqual(status["job"]["status"], "syncing")
        self.assertTrue(status["actions"]["cutover"])
        self.assertEqual(status["protection"]["job_id"], job["job_id"])
        self.assertNotIn("private", json.dumps(status).lower())
        review = status["protection"]["review_id"]
        self.assertTrue(review)
        self.assertNotIn(review, json.dumps(native.manager._job()))
        self.assert_untouched()
        return native, {
            **request,
            "protection_override": "stop_now",
            "protection_review_id": review,
        }

    @staticmethod
    def native_switches(native):
        return [
            path
            for method, path, _ in native.calls
            if method == "POST" and path.endswith("/cutover")
        ]

    def test_reviewed_switch_stops_media_once_and_retains_protection_until_ready(self):
        native, request = self.deferred_cutover()
        native.delivery_ready = False
        result = native.manager.cutover(request)
        self.assertEqual("cutover", result["job"]["status"])
        self.assertEqual(["/api/v1/database/cutover"], self.native_switches(native))
        self.assertEqual(2, self.handler.stop_process.call_count)
        self.assertIsNone(native.manager.status()["protection"])
        token = native.manager._job()["protection_token_private"]
        self.assertTrue(self.media.incidents[token]["awaiting_operation_completion"])
        native.delivery_ready = True
        self.assertEqual("completed", native.manager.status()["job"]["status"])
        self.assertTrue(self.media.incidents[token]["operation_success"])
        self.assertFalse(self.media.incidents[token]["awaiting_operation_completion"])
        self.assertNotIn("protection_token_private", native.manager._job())

    def test_changed_media_scope_never_posts_to_native_cutover(self):
        native, request = self.deferred_cutover()
        self.servers["jellyfin"] = ("New player", "busy")
        with self.assertRaisesRegex(ValueError, "approval"):
            native.manager.cutover(request)
        self.assert_untouched()
        self.assertEqual([], self.native_switches(native))
        self.assertEqual("syncing", native.manager.status()["job"]["status"])
        self.assertIsNone(native.manager.status()["protection"])

    def test_transfer_leaving_sync_during_guard_does_not_post_native_switch(self):
        native, request = self.deferred_cutover()

        def change_transfer(_name):
            native.view["migration"]["state"] = "copying"
            return True, None

        self.handler.stop_process.side_effect = change_transfer
        with self.assertRaises(ValueError):
            native.manager.cutover(request)
        self.assertEqual([], self.native_switches(native))
        self.assertEqual("copying", native.manager.status()["job"]["status"])
        incident = next(iter(self.media.incidents.values()))
        self.assertFalse(incident["operation_success"])
        self.assertFalse(incident["awaiting_operation_completion"])

    def test_review_is_redacted_single_use_and_missing_after_controller_restart(self):
        options = self.review()
        status = self.protection.status(self.job)
        self.assertEqual(
            status,
            {
                "protocol": 1,
                "job_id": "example-job",
                "blocked": True,
                "allow_stop_now": True,
                "review_id": options["protection_review_id"],
                "media_servers": [
                    {"key": "plex", "state": "idle"},
                    {"key": "silo", "state": "unknown"},
                ],
            },
        )
        self.assertIsNone(CutoverProtection().status(self.job))
        self.assertNotIn("protection", json.dumps(self.job))
        self.assert_untouched()
        status["media_servers"].clear()
        self.assertEqual(2, len(self.protection.status(self.job)["media_servers"]))
        result = self.begin(**options)
        self.assertEqual("protected", result["status"])
        self.assertEqual(
            self.handler.stop_process.call_args_list,
            [call("Private server"), call("Private player")],
        )
        self.assertEqual(2, self.media.affected_media_servers.call_count)
        self.assertTrue(
            self.media.incidents[result["token"]]["awaiting_operation_completion"]
        )
        self.assertNotIn(
            options["protection_review_id"], self.media.state_path.read_text()
        )
        self.assertIsNone(self.protection.status(self.job))
        with self.assertRaisesRegex(ValueError, "approval"):
            self.begin(**options)
        self.assertEqual(2, self.handler.stop_process.call_count)

    def test_scope_or_activity_changes_abort_before_even_the_first_guard(self):
        for changed in (
            {},
            {"silo": ("Private server", "unknown")},
            {**self.servers, "emby": ("Another player", "idle")},
            {**self.servers, "silo": ("Renamed server", "unknown")},
            {**self.servers, "silo": ("Private server", "busy")},
            {**self.servers, "plex": ("Private player", "busy")},
            {**self.servers, "silo": ("Private server", "idle")},
        ):
            with self.subTest(changed=changed):
                options = self.review()
                with patch.object(self, "servers", changed):
                    with self.assertRaisesRegex(ValueError, "approval"):
                        self.begin(**options)
                self.assertIsNone(self.protection.status(self.job))
                self.assert_untouched()

    def test_cancelled_job_replaced_job_and_other_requests_cannot_replay(self):
        for change in (
            {"status": "cancelled"},
            {"job_id": "replacement"},
            {"status": "recovery_required"},
            {"native_transfer_mismatch": True},
        ):
            options = self.review()
            with patch.dict(self.job, change):
                self.assertIsNone(self.protection.status(self.job))
                with self.assertRaisesRegex(ValueError, "approval"):
                    self.begin(**options)
        first = self.review()
        self.assertNotEqual(first, self.review())
        with self.assertRaisesRegex(ValueError, "approval"):
            self.begin(**first)
        self.assert_untouched()

    def test_invalid_consent_never_falls_back_to_safe_even_if_now_idle(self):
        for invalid in (
            {"protection_override": "keep_running"},
            {"protection_override": False},
            {"protection_override": None},
            {"protection_override": "stop_now"},
            {"protection_review_id": "not-consented"},
            {"protection_override": "stop_now", "protection_review_id": []},
            {
                "protection_override": "stop_now",
                "protection_review_id": "not-ASCII-\u2603",
            },
        ):
            with self.subTest(invalid=invalid):
                self.review()
                with patch.object(
                    self, "servers", {"plex": ("Private player", "idle")}
                ):
                    with self.assertRaisesRegex(ValueError, "approval"):
                        self.begin(**invalid)
                self.assertIsNone(self.protection.status(self.job))
                self.assert_untouched()

    def test_expiry_rechecked_after_probes_and_before_stops(self):
        options = self.review()
        self.now += 300
        self.assertIsNone(self.protection.status(self.job))
        with self.assertRaisesRegex(ValueError, "approval"):
            self.begin(**options)
        options = self.review()
        self.now += 299
        self.assertIsNotNone(self.protection.status(self.job))
        preflight = self.media.preflight

        def slow_check(*args):
            result = preflight(*args)
            self.now += 1
            return result

        with patch.object(self.media, "preflight", side_effect=slow_check):
            with self.assertRaisesRegex(ValueError, "approval"):
                self.begin(**options)
        self.assert_untouched()

    def test_stop_failure_is_not_permission_to_retry_a_forced_stop(self):
        self.servers["silo"] = ("Private server", "busy")
        options = self.review()
        self.handler.stop_process.side_effect = [
            (True, None),
            (False, "private failure"),
        ]
        with self.assertRaisesRegex(ValueError, "could not stop") as failure:
            self.begin(**options)
        self.assertIn("Plex: stop failed; Silo: busy.", str(failure.exception))
        status = self.protection.status(self.job)
        self.assertFalse(status["allow_stop_now"])
        self.assertIsNone(status["review_id"])
        self.assertIn({"key": "plex", "state": "stop_failed"}, status["media_servers"])
        self.assertNotIn(
            "private", (json.dumps(status) + str(failure.exception)).lower()
        )
        incident = next(iter(self.media.incidents.values()))
        self.assertTrue(incident["media_servers"][0]["stopped_by_dumb"])
        self.assertFalse(incident["awaiting_operation_completion"])
        with self.assertRaisesRegex(ValueError, "approval"):
            self.begin(**options)
        self.assertEqual(2, self.handler.stop_process.call_count)

    def test_no_protection_no_blocker_and_safe_retry_keep_normal_behavior(self):
        options = self.review()
        self.servers.pop("silo")
        self.assertEqual("protected", self.begin()["status"])
        self.handler.stop_process.assert_called_once_with("Private player")
        self.assertIsNone(self.protection.status(self.job))
        self.servers.clear()
        self.assertEqual("not_applicable", self.begin()["status"])
        self.media = None
        self.assertIsNone(self.begin())
        with self.assertRaisesRegex(ValueError, "approval"):
            self.begin(**options)

    def test_unavailable_or_migration_blocked_preflight_never_authorizes_override(self):
        with patch.object(
            media_protection, "infinidysk_namespace_migration_active", return_value=True
        ):
            with self.assertRaisesRegex(ValueError, "could not verify"):
                self.begin()
        with patch.object(
            self.media, "preflight", side_effect=ValueError("private cause")
        ):
            with self.assertRaisesRegex(ValueError, "could not verify") as error:
                self.begin()
        self.assertNotIn("private", str(error.exception))
        self.assertIsNone(self.protection.status(self.job))
        self.assert_untouched()

    def test_native_override_cannot_bypass_review_in_media_coordinator(self):
        for override in ("stop_now", "keep_running"):
            with self.assertRaisesRegex(ValueError, "Review library protection"):
                self.media.begin_planned("InfiniDysk", "native_postgres", override)
        self.assert_untouched()

    def test_native_ui_switch_while_stopping_never_claims_controller_cutover(self):
        native, request = self.deferred_cutover()

        def external_switch(_name):
            if native.view["migration"]:
                native.native({}, "POST", "/api/v1/database/cutover")
                native.calls.clear()
            return True, None

        self.handler.stop_process.side_effect = external_switch
        with self.assertRaisesRegex(ValueError, "No switch was requested"):
            native.manager.cutover(request)
        self.assertEqual([], self.native_switches(native))
        receipt = native.manager._job()
        self.assertEqual("syncing", receipt["status"])
        self.assertNotIn("protection_token_private", receipt)
        result = native.manager.status()
        self.assertEqual("recovery_required", result["job"]["status"])
        self.assertFalse(result["actions"]["rollback"])
        self.assertFalse(
            next(iter(self.media.incidents.values()))["awaiting_operation_completion"]
        )

    def test_target_replaced_during_protection_cannot_be_switched(self):
        native, request = self.deferred_cutover()

        def replace(_name):
            native.identity["database_oid"] = "replaced"
            return True, None

        self.handler.stop_process.side_effect = replace
        with self.assertRaisesRegex(ValueError, "No switch was requested"):
            native.manager.cutover(request)
        self.assertEqual([], self.native_switches(native))
        self.assertEqual("syncing", native.manager._job()["status"])
