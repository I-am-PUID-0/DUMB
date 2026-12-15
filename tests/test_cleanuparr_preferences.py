"""Migration prompt visibility is not migration or legacy-notice authority."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest

from utils import notice_preferences as legacy
from utils.cleanuparr_preferences import CleanuparrNoticePreferencesStore, ROOT_NAME


class CleanuparrPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.now = 1000
        self.principal = legacy.NoticePrincipal.account("local", "fixture-account")
        self.store = self.new_store()

    def new_store(self, **options):
        return CleanuparrNoticePreferencesStore(
            self.config,
            clock=lambda: self.now,
            persistence_work=lambda: nullcontext(),
            **options,
        )

    @staticmethod
    def update(subject="a" * 64, action="dismiss", **options):
        return {
            "kind": "cleanuparr_migration",
            "subject": "cleanuparr:" + subject,
            "action": action,
            **options,
        }

    def send(self, updates, *, principal=None, snapshot=None):
        principal = principal or self.principal
        snapshot = snapshot or self.store.get(principal)
        return self.store.patch(
            principal,
            updates,
            expected_installation_id=snapshot["installation_id"],
            expected_principal_id=snapshot["principal_id"],
        )

    def test_read_is_nonmutating_and_schema_is_legacy_compatible(self):
        snapshot = self.store.get(self.principal)
        self.assertIsNone(snapshot["installation_id"])
        self.assertEqual(snapshot["records"], [])
        self.assertFalse((self.parent / ROOT_NAME).exists())
        self.assertNotIn("cleanuparr_migration", legacy.KIND_LIMITS)

    def test_choices_persist_per_source_and_account(self):
        saved = self.send(
            [self.update(), self.update("b" * 64, "snooze", duration_seconds=86400)]
        )
        self.assertEqual(saved, self.new_store().get(self.principal))
        rows = {row["subject"]: row for row in saved["records"]}
        self.assertTrue(rows["cleanuparr:" + "a" * 64]["dismissed"])
        self.assertFalse(rows["cleanuparr:" + "b" * 64]["dismissed"])
        self.assertEqual(
            rows["cleanuparr:" + "b" * 64]["snoozed_until"], self.now + 86400
        )
        other = legacy.NoticePrincipal.account("local", "other-fixture-account")
        self.assertEqual(self.store.get(other)["records"], [])
        self.now += 86401
        snapshot = self.store.get(self.principal)
        self.assertGreater(
            snapshot["server_time"], rows["cleanuparr:" + "b" * 64]["snoozed_until"]
        )
        self.assertTrue(
            next(
                row for row in snapshot["records"] if row["subject"].endswith("a" * 64)
            )["dismissed"]
        )

    def test_restore_and_forget_do_not_change_other_choices_or_workflows(self):
        saved = self.send(
            [self.update(), self.update("b" * 64, "snooze", duration_seconds=86400)]
        )
        restored = self.send([self.update(action="restore")], snapshot=saved)
        self.assertEqual(
            [row["subject"] for row in restored["records"]], ["cleanuparr:" + "b" * 64]
        )
        forgotten = self.send([self.update("b" * 64, "forget")], snapshot=restored)
        self.assertEqual(forgotten["records"], [])
        self.assertNotIn("prepared_id", json.dumps(saved))
        self.assertNotIn("source_fingerprint", json.dumps(saved))
        self.assertEqual(self.config.read_text(), "{}")

    def test_legacy_notice_state_and_context_remain_unchanged(self):
        store = legacy.NoticePreferencesStore(
            self.config, clock=lambda: self.now, persistence_work=lambda: nullcontext()
        )
        snapshot = store.get(self.principal)
        snapshot = store.patch(
            self.principal,
            [
                {
                    "kind": "project_update",
                    "subject": "release:fixture:1.0.0",
                    "action": "dismiss",
                }
            ],
            expected_installation_id=snapshot["installation_id"],
            expected_principal_id=snapshot["principal_id"],
        )
        original = (self.parent / legacy.ROOT_NAME / legacy.STATE_NAME).read_bytes()
        with self.assertRaises(legacy.NoticePreferencesError) as rejected:
            self.send([self.update()], snapshot=snapshot)
        self.assertEqual(rejected.exception.status_code, 409)
        self.send([self.update()])
        self.assertEqual(
            original, (self.parent / legacy.ROOT_NAME / legacy.STATE_NAME).read_bytes()
        )
        self.assertEqual(snapshot, store.get(self.principal))

    def test_only_bounded_presentation_actions_and_hashed_sources_are_accepted(self):
        for options in (
            self.update(action="snooze", duration_seconds=0),
            self.update(action="snooze", duration_seconds=90 * 86400 + 1),
            self.update(action="seen"),
            self.update(action="cutover"),
            self.update(action="dismiss", prepared_id="not-presentation-state"),
            {**self.update(), "subject": "NeutArr source display name"},
        ):
            with (
                self.subTest(options=options),
                self.assertRaises(legacy.NoticePreferencesError),
            ):
                self.send([options])
        self.assertFalse((self.parent / ROOT_NAME).exists())

    def test_private_migration_choices_remain_controller_owned_during_startup(self):
        from tests.test_notice_preferences_boot import ownership_namespace

        saved = self.send([self.update()])
        root = self.parent / ROOT_NAME
        before = (root / "state.json").read_bytes()
        namespace = ownership_namespace()
        for registry in (
            "PRIVATE_CONTROLLER_CONFIG_ENTRIES",
            "CONTROLLER_OWNED_CONFIG_ENTRIES",
        ):
            self.assertIn(ROOT_NAME, namespace[registry])
        root.chmod(0o2750)
        success, error = namespace["_repair_private_controller_tree"](
            str(root), os.geteuid(), os.getegid(), 1001, 1001
        )
        self.assertTrue(success, error)
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(before, (root / "state.json").read_bytes())
        self.assertEqual(saved, self.store.get(self.principal))


if __name__ == "__main__":
    unittest.main()
