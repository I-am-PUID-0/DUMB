"""Recovered-startup presentation state cannot change legacy notice authority."""

from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.test_notice_preferences_boot import ownership_namespace
from tests import test_installation_recovery_boot as boot_fixtures
from utils.notice_preferences import (
    KIND_LIMITS,
    LOCK_NAME,
    ROOT_NAME,
    STATE_NAME,
    NoticePreferencesError,
    NoticePreferencesStore,
    NoticePrincipal,
    _validate_state,
)
from utils.startup_history_preferences import (
    STARTUP_HISTORY_ROOT_NAME,
    StartupHistoryPreferencesStore,
)


class StartupHistoryPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.fixture = Path(self.temporary.name)
        self.parent = self.fixture / "configuration"
        self.parent.mkdir(mode=0o700)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.config.chmod(0o600)
        self.store = self.new_store()
        self.legacy = NoticePreferencesStore(
            self.config, clock=lambda: 1000, persistence_work=lambda: nullcontext()
        )
        self.principal = NoticePrincipal.account("local", "fixture-account")
        self.root = self.parent / STARTUP_HISTORY_ROOT_NAME

    def new_store(self, **kwargs):
        return StartupHistoryPreferencesStore(
            self.config,
            clock=lambda: 1000,
            persistence_work=lambda: nullcontext(),
            **kwargs,
        )

    def send(self, subject="a" * 64, action="dismiss", *, principal=None, store=None):
        store, principal = store or self.store, principal or self.principal
        snapshot = store.get(principal)
        return store.patch(
            principal,
            [{"kind": "startup_history", "subject": subject, "action": action}],
            expected_installation_id=snapshot["installation_id"],
            expected_principal_id=snapshot["principal_id"],
        )

    def test_empty_and_persisted_contexts_are_distinct_from_legacy_notices(self):
        empty = self.store.get(self.principal)
        legacy_empty = self.legacy.get(self.principal)
        self.assertEqual([], empty["records"])
        self.assertFalse(self.root.exists())
        self.assertNotEqual(empty["principal_id"], legacy_empty["principal_id"])
        with self.assertRaises(NoticePreferencesError) as rejected:
            self.store.patch(
                self.principal,
                [{"kind": "startup_history", "subject": "a" * 64, "action": "dismiss"}],
                expected_installation_id=None,
                expected_principal_id=legacy_empty["principal_id"],
            )
        self.assertEqual(409, rejected.exception.status_code)
        self.assertFalse(self.root.exists())
        saved = self.send()
        self.assertEqual(
            saved, self.new_store(context_nonce="restarted").get(self.principal)
        )
        self.assertEqual(legacy_empty, self.legacy.get(self.principal))
        self.assertNotIn("startup_history", KIND_LIMITS)

    def test_new_subject_replaces_only_current_principals_obsolete_event(self):
        other = NoticePrincipal.account("oidc", "fixture-account")
        self.send(principal=other)
        self.send()
        replaced = self.send("b" * 64)
        self.assertEqual(["b" * 64], [row["subject"] for row in replaced["records"]])
        self.assertEqual("a" * 64, self.store.get(other)["records"][0]["subject"])
        revision = replaced["revision"]
        self.assertEqual(revision, self.send("b" * 64)["revision"])
        self.assertEqual([], self.send("b" * 64, "restore")["records"])
        self.assertEqual([], self.send("a" * 64, "forget")["records"])

    def test_concurrent_accounts_merge_without_replacing_each_others_choices(self):
        self.send()
        accounts = [
            NoticePrincipal.account("local", "second-fixture"),
            NoticePrincipal.account("oidc", "second-fixture"),
        ]
        barrier, errors = threading.Barrier(2), []

        def save(principal, subject):
            try:
                store = self.new_store()
                snapshot = store.get(principal)
                barrier.wait(timeout=5)
                store.patch(
                    principal,
                    [
                        {
                            "kind": "startup_history",
                            "subject": subject,
                            "action": "dismiss",
                        }
                    ],
                    expected_installation_id=snapshot["installation_id"],
                    expected_principal_id=snapshot["principal_id"],
                )
            except Exception as error:
                errors.append(error)

        threads = [
            threading.Thread(target=save, args=(principal, subject))
            for principal, subject in zip(accounts, ["b" * 64, "c" * 64])
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        for principal, subject in zip(accounts, ["b" * 64, "c" * 64]):
            self.assertEqual(
                subject, self.store.get(principal)["records"][0]["subject"]
            )
        self.assertEqual(
            "a" * 64, self.store.get(self.principal)["records"][0]["subject"]
        )

    def test_existing_legacy_bytes_and_wire_contract_never_contain_startup_kind(self):
        empty = self.legacy.get(self.principal)
        saved = self.legacy.patch(
            self.principal,
            [
                {
                    "kind": "project_update",
                    "subject": "release:example:2",
                    "action": "dismiss",
                }
            ],
            expected_installation_id=empty["installation_id"],
            expected_principal_id=empty["principal_id"],
        )
        legacy_file = self.parent / ROOT_NAME / STATE_NAME
        before = legacy_file.read_bytes()
        self.send()
        self.assertEqual(before, legacy_file.read_bytes())
        self.assertEqual(saved, self.legacy.get(self.principal))
        self.assertEqual(
            {LOCK_NAME, STATE_NAME},
            {path.name for path in legacy_file.parent.iterdir()},
        )
        _validate_state(json.loads(before))
        self.assertNotIn("startup_history", {row["kind"] for row in saved["records"]})

    def test_only_bounded_dismiss_restore_forget_and_hashed_subjects_are_allowed(self):
        for subject, action in (
            ("not-a-server-subject", "dismiss"),
            ("a" * 63, "dismiss"),
            ("A" * 64, "dismiss"),
            ("a" * 64, "seen"),
            ("a" * 64, "snooze"),
            ("a" * 64, "position"),
        ):
            with self.subTest(subject=subject, action=action):
                with self.assertRaises(NoticePreferencesError):
                    self.send(subject, action)
        self.assertFalse(self.root.exists())

    def test_private_root_is_registered_and_foreign_owners_are_not_reclaimed(self):
        self.send()
        namespace = ownership_namespace()
        for registry in (
            "PRIVATE_CONTROLLER_CONFIG_ENTRIES",
            "CONTROLLER_OWNED_CONFIG_ENTRIES",
        ):
            self.assertIn(STARTUP_HISTORY_ROOT_NAME, namespace[registry])
        before = (self.root / STATE_NAME).read_bytes()
        self.root.chmod(0o2750)
        success, error = namespace["_repair_private_controller_tree"](
            str(self.root), os.geteuid(), os.getegid(), 1001, 1001
        )
        self.assertTrue(success, error)
        self.assertEqual(before, (self.root / STATE_NAME).read_bytes())
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
        if os.geteuid() == 0:
            state = self.root / STATE_NAME
            os.chown(state, 1002, 1002)
            try:
                success, _error = namespace["_repair_private_controller_tree"](
                    str(self.root), os.geteuid(), os.getegid(), 1001, 1001
                )
                self.assertFalse(success)
                self.assertEqual(1002, state.stat().st_uid)
                self.assertEqual(before, state.read_bytes())
            finally:
                os.chown(state, os.geteuid(), os.getegid())

    def test_optional_startup_preferences_failure_does_not_hold_normal_boot(self):
        self.send()
        fixture = boot_fixtures.RecoveryBootTests()
        try:
            namespace, _controller, handler, manager, users, events, _hold = (
                fixture.namespace()
            )
            manager.file_path = str(self.config)
            users.PRIVATE_CONTROLLER_CONFIG_ENTRIES = ownership_namespace()[
                "PRIVATE_CONTROLLER_CONFIG_ENTRIES"
            ]

            def repair(path, *_unused):
                self.assertEqual(str(self.root), path)
                events.append("optional-startup-preference-review")
                return False, "Preserve optional startup presentation state."

            users._repair_private_controller_tree.side_effect = repair
            controller, hold = namespace["_initialize_installation_recovery"](
                manager, handler
            )
            self.assertIsNone(hold)
            self.assertIsNone(controller.boot_error)
            self.assertIn("optional-startup-preference-review", events)
        finally:
            fixture.doCleanups()

    def test_complete_config_backup_restores_private_startup_preferences(self):
        from utils.installation_backup_archive import (
            FORMAT,
            SCHEMA,
            inspect_archive,
            write_archive,
        )
        from utils.installation_backup_inventory import collect_roots
        from utils.installation_backup_restore import apply, prepare

        saved = self.send()
        before = (self.root / STATE_NAME).read_bytes()
        data, scratch, stage = (
            self.fixture / name for name in ("data", "archive-ledger", "restore-stage")
        )
        for directory in (data, scratch, stage):
            directory.mkdir(mode=0o700)
        with patch.dict(
            os.environ,
            {"DUMB_AUTH_CONFIG_PATH": str(self.parent / "absent-users.json")},
        ):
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
        self.assertEqual(
            before, (restored / STARTUP_HISTORY_ROOT_NAME / STATE_NAME).read_bytes()
        )
        self.send("b" * 64)
        transaction = prepare(selected, restored, "c" * 32, [], lambda _row: None)
        apply(transaction, lambda _row: None)
        recovered = self.new_store(context_nonce="restarted").get(self.principal)
        self.assertEqual(saved["records"], recovered["records"])
        self.assertEqual(saved["installation_id"], recovered["installation_id"])
        for path, mode in (
            (self.root, 0o700),
            (self.root / STATE_NAME, 0o600),
            (self.root / LOCK_NAME, 0o600),
        ):
            self.assertEqual(mode, stat.S_IMODE(path.stat().st_mode))
            self.assertEqual(
                (os.geteuid(), os.getegid()), (path.stat().st_uid, path.stat().st_gid)
            )
