"""Native sign-in visibility is private presentation, not native auth state."""

from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from utils import notice_preferences as legacy
from utils.cleanuparr_native_signin_preferences import (
    CleanuparrNativeSigninPreferencesStore,
    ROOT_NAME,
    native_signin_notice_subject,
)
from utils.cleanuparr_preferences import CleanuparrNoticePreferencesStore
from utils.installation_backup_archive import (
    FORMAT,
    SCHEMA,
    inspect_archive,
    write_archive,
)
from utils.installation_backup_inventory import collect_roots


class NativeSigninPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}\n")
        self.principal = legacy.NoticePrincipal.account("local", "example-account")
        self.store = self.new_store()

    def new_store(self):
        return CleanuparrNativeSigninPreferencesStore(
            self.config, clock=lambda: 1000, persistence_work=lambda: nullcontext()
        )

    @staticmethod
    def update(instance="Default", action="dismiss", **extra):
        return {
            "kind": "cleanuparr_native_signin",
            "subject": native_signin_notice_subject(instance),
            "action": action,
            **extra,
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

    def test_read_is_nonmutating_and_legacy_kind_budget_is_unchanged(self):
        snapshot = self.store.get(self.principal)
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["records"], [])
        self.assertIsNone(snapshot["installation_id"])
        self.assertFalse((self.parent / ROOT_NAME).exists())
        self.assertNotIn("cleanuparr_native_signin", legacy.KIND_LIMITS)

    def test_exact_instance_subject_does_not_normalize_or_accept_config_objects(self):
        subjects = [
            native_signin_notice_subject(name)
            for name in ("Default", "default", "Audio Books", "Audio_Books")
        ]
        self.assertEqual(len(set(subjects)), 4)
        self.assertTrue(all(len(value) == 64 for value in subjects))
        self.assertEqual(subjects[0], native_signin_notice_subject("Default"))
        for invalid in (None, "", {}, 1, "a" * 4097):
            with self.subTest(invalid=type(invalid)), self.assertRaises(ValueError):
                native_signin_notice_subject(invalid)

    def test_dismiss_survives_store_recreation_and_account_provider_boundaries(self):
        saved = self.send([self.update(), self.update("Books")])
        self.assertEqual(saved, self.new_store().get(self.principal))
        self.assertTrue(all(row["dismissed"] for row in saved["records"]))
        for principal in (
            legacy.NoticePrincipal.account("local", "other-account"),
            legacy.NoticePrincipal.account("oidc", "example-account"),
            legacy.NoticePrincipal.shared(),
        ):
            with self.subTest(principal=principal):
                self.assertEqual(self.store.get(principal)["records"], [])
                with self.assertRaises(legacy.NoticePreferencesError) as refused:
                    self.send([self.update()], principal=principal, snapshot=saved)
                self.assertEqual(refused.exception.status_code, 409)
        self.assertEqual(self.config.read_text(), "{}\n")

    def test_restore_and_forget_affect_only_the_selected_instance(self):
        saved = self.send([self.update(), self.update("Books")])
        restored = self.send([self.update(action="restore")], snapshot=saved)
        self.assertEqual(
            [row["subject"] for row in restored["records"]],
            [native_signin_notice_subject("Books")],
        )
        self.assertEqual(
            self.send([self.update("Books", "forget")], snapshot=restored)["records"],
            [],
        )

    def test_only_strict_bounded_presentation_updates_are_accepted(self):
        for update in (
            self.update(action="snooze", duration_seconds=60),
            self.update(action="seen"),
            self.update(action="position", value={}),
            self.update(action="cutover"),
            self.update(value=None),
            self.update(duration_seconds=0),
            self.update(instance_name="Default"),
            {**self.update(), "subject": "cleanuparr:" + "a" * 64},
            {**self.update(), "subject": "A" * 64},
            {**self.update(), "kind": "cleanuparr_migration"},
        ):
            with (
                self.subTest(update=update),
                self.assertRaises(legacy.NoticePreferencesError),
            ):
                self.send([update])
        self.assertFalse((self.parent / ROOT_NAME).exists())

    def test_sixty_four_instance_budget_refuses_without_evicting_choices(self):
        for start in (0, 32):
            saved = self.send([self.update(str(i)) for i in range(start, start + 32)])
        before = (self.parent / ROOT_NAME / "state.json").read_bytes()
        with self.assertRaises(legacy.NoticePreferencesError) as refused:
            self.send([self.update("overflow")])
        self.assertEqual(refused.exception.code, "preferences_capacity")
        self.assertEqual(len(saved["records"]), 64)
        self.assertEqual(before, (self.parent / ROOT_NAME / "state.json").read_bytes())

    def test_legacy_and_migration_namespaces_and_contexts_remain_untouched(self):
        originals = []
        for store in (
            legacy.NoticePreferencesStore(
                self.config, clock=lambda: 1000, persistence_work=nullcontext
            ),
            CleanuparrNoticePreferencesStore(
                self.config, clock=lambda: 1000, persistence_work=nullcontext
            ),
        ):
            snapshot = store.get(self.principal)
            with self.assertRaises(legacy.NoticePreferencesError):
                self.send([self.update()], snapshot=snapshot)
            self.assertFalse((self.parent / store.root_name).exists())
            migration = isinstance(store, CleanuparrNoticePreferencesStore)
            saved = store.patch(
                self.principal,
                [
                    {
                        "kind": (
                            "cleanuparr_migration" if migration else "project_update"
                        ),
                        "subject": (
                            "cleanuparr:" + "a" * 64
                            if migration
                            else "release:example:1"
                        ),
                        "action": "dismiss",
                    }
                ],
                expected_installation_id=snapshot["installation_id"],
                expected_principal_id=snapshot["principal_id"],
            )
            state_path = self.parent / store.root_name / "state.json"
            originals.append((store, saved, state_path.read_bytes()))
        saved = self.send([self.update()])
        self.assertEqual(saved["records"][0]["subject"], self.update()["subject"])
        self.assertEqual(
            {path.name for path in self.parent.iterdir()},
            {
                self.config.name,
                ROOT_NAME,
                *(store.root_name for store, _, _ in originals),
            },
        )
        for store, snapshot, content in originals:
            self.assertEqual(store.get(self.principal), snapshot)
            self.assertEqual(
                (self.parent / store.root_name / "state.json").read_bytes(), content
            )

    def test_real_config_parent_backup_retains_private_state_and_account_identity(self):
        saved = self.send([self.update()])
        original = (self.parent / ROOT_NAME / "state.json").read_bytes()
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary)
            data, scratch, stage = (
                fixture / name for name in ("data", "scratch", "stage")
            )
            for directory in (data, scratch, stage):
                directory.mkdir(mode=0o700)
            roots, exclusions = collect_roots(
                {"data_root": str(data)},
                self.config,
                self.parent / "installation-backups",
                None,
            )
            selected = next(row for row in roots if row["path"] == str(self.parent))
            archive = io.BytesIO()
            write_archive(
                archive,
                {"format": FORMAT, "schema_version": SCHEMA, "roots": roots},
                roots,
                scratch,
                exclusions,
            )
            proof = inspect_archive(
                io.BytesIO(archive.getvalue()), scratch, extract_root=stage
            )
            self.assertTrue(proof["verified"])
            restored = stage / selected["id"]
            state = restored / ROOT_NAME / "state.json"
            self.assertEqual(state.read_bytes(), original)
            for path, mode in (
                (state.parent, 0o700),
                (state, 0o600),
                (state.parent / ".lock", 0o600),
            ):
                self.assertEqual(path.stat().st_mode & 0o777, mode)
            restarted = CleanuparrNativeSigninPreferencesStore(
                restored / self.config.name,
                clock=lambda: 1000,
                persistence_work=nullcontext,
            )
            self.assertEqual(restarted.get(self.principal), saved)

    def test_unsupported_persisted_record_is_rejected_without_rewriting_it(self):
        self.send([self.update()])
        state_path = self.parent / ROOT_NAME / "state.json"
        original = json.loads(state_path.read_text())
        for changes in (
            {"dismissed": False},
            {"snoozed_until": 2000},
            {"seen_at": 1000},
            {"snooze_duration_seconds": 0},
            {"subject": "cleanuparr:" + "a" * 64},
        ):
            state = json.loads(json.dumps(original))
            next(iter(state["principals"].values()))["records"][0].update(changes)
            content = json.dumps(state)
            state_path.write_text(content)
            with (
                self.subTest(changes=changes),
                self.assertRaises(legacy.NoticePreferencesError),
            ):
                self.store.get(self.principal)
            self.assertEqual(state_path.read_text(), content)

    def test_private_store_stays_controller_owned_during_startup(self):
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
