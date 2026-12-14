"""Disposable presentation state, identity binding and hostile-filesystem proofs."""

from contextlib import contextmanager, nullcontext
import errno
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from utils import notice_preferences as preferences


class NoticePreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.now = 1000
        self.principal = preferences.NoticePrincipal.account("local", "example-account")
        self.store = self.new_store()
        self.root = self.parent / preferences.ROOT_NAME
        self.state = self.root / preferences.STATE_NAME

    def new_store(self, **kwargs):
        return preferences.NoticePreferencesStore(
            self.config,
            clock=lambda: self.now,
            persistence_work=lambda: nullcontext(),
            **kwargs,
        )

    @staticmethod
    def update(
        kind="project_update",
        subject="release:example:2.0.0",
        action="dismiss",
        **extra,
    ):
        return {"kind": kind, "subject": subject, "action": action, **extra}

    def send(self, updates=None, *, principal=None, snapshot=None, store=None):
        store, principal = store or self.store, principal or self.principal
        snapshot = snapshot or store.get(principal)
        return store.patch(
            principal,
            updates or [self.update()],
            expected_installation_id=snapshot["installation_id"],
            expected_principal_id=snapshot["principal_id"],
        )

    def assert_error(self, callback, status):
        with self.assertRaises(preferences.NoticePreferencesError) as raised:
            callback()
        self.assertEqual(status, raised.exception.status_code)
        return raised.exception

    def test_get_has_no_persistence_and_empty_binding_is_stable_only_in_context(self):
        first = self.store.get(self.principal)
        self.assertIsNone(first["installation_id"])
        self.assertEqual([], first["records"])
        self.assertEqual(first, self.new_store().get(self.principal))
        self.assertFalse(self.root.exists())
        other = self.new_store(context_nonce="different-controller").get(self.principal)
        self.assertNotEqual(first["principal_id"], other["principal_id"])
        self.assert_error(lambda: self.send(snapshot=other), 409)
        self.assertFalse(self.root.exists())

    def test_first_write_persists_private_state_and_survives_new_store_context(self):
        before = self.store.get(self.principal)
        result = self.send()
        self.assertIsNotNone(result["installation_id"])
        self.assertNotEqual(before["principal_id"], result["principal_id"])
        self.assertEqual(1, result["revision"])
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
        for path in (self.state, self.root / preferences.LOCK_NAME):
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertEqual(os.geteuid(), path.stat().st_uid)
            self.assertEqual(os.getegid(), path.stat().st_gid)
        restarted = self.new_store(context_nonce="new-process")
        self.assertEqual(result, restarted.get(self.principal))
        self.assertNotIn("example-account", self.state.read_text())

    def test_stale_installation_account_and_first_write_bindings_cannot_mutate(self):
        empty = self.store.get(self.principal)
        saved = self.send()
        original = self.state.read_bytes()
        self.assert_error(lambda: self.send(snapshot=empty), 409)
        other = preferences.NoticePrincipal.account("oidc", "example-account")
        self.assert_error(lambda: self.send(principal=other, snapshot=saved), 409)
        changed = {**saved, "installation_id": "00000000-0000-0000-0000-000000000000"}
        self.assert_error(lambda: self.send(snapshot=changed), 409)
        self.assertEqual(original, self.state.read_bytes())

    def test_accounts_providers_and_shared_installation_are_isolated(self):
        saved = self.send()
        for principal in (
            preferences.NoticePrincipal.account("local", "second-account"),
            preferences.NoticePrincipal.account("oidc", "example-account"),
            preferences.NoticePrincipal.shared(),
        ):
            snapshot = self.store.get(principal)
            self.assertEqual([], snapshot["records"])
            self.assertNotEqual(saved["principal_id"], snapshot["principal_id"])
            self.send([self.update(subject="other-release")], principal=principal)
        current = self.store.get(self.principal)
        self.assertEqual(saved["records"], current["records"])

    def test_record_deltas_preserve_other_browser_choices_and_are_idempotent(self):
        snapshot = self.send([self.update(action="restore")])
        self.send([self.update()], snapshot=snapshot)
        result = self.send([self.update(action="seen")], snapshot=snapshot)
        self.assertTrue(result["records"][0]["dismissed"])
        self.assertEqual(self.now, result["records"][0]["seen_at"])
        revision = result["revision"]
        self.now += 10
        again = self.send([self.update(), self.update(action="seen")])
        self.assertEqual(revision, again["revision"])
        self.assertEqual(result["records"], again["records"])

    def test_snooze_uses_server_time_and_retries_do_not_extend_an_active_choice(self):
        update = self.update(action="snooze", duration_seconds=86400)
        result = self.send([update])
        self.assertEqual(87400, result["records"][0]["snoozed_until"])
        self.now += 100
        repeated = self.send([update])
        self.assertEqual(result["revision"], repeated["revision"])
        self.assertEqual(result["records"], repeated["records"])
        raw = self.state.read_bytes()
        self.now = 87401
        expired = self.store.get(self.principal)
        self.assertLess(expired["records"][0]["snoozed_until"], expired["server_time"])
        self.assertEqual(raw, self.state.read_bytes())

    def test_restore_removes_only_the_selected_presentation_record(self):
        invitation = self.update("infinidysk_invitation", "infinidysk-v2")
        self.send([invitation, self.update()])
        result = self.send([self.update(action="restore")])
        self.assertEqual(1, len(result["records"]))
        self.assertEqual("infinidysk_invitation", result["records"][0]["kind"])
        self.assertTrue(self.config.exists())
        self.assertEqual("{}", self.config.read_text())

    def test_forget_navigation_cannot_complete_setup_or_resolve_recovery(self):
        setup = self.parent / "setup-run.json"
        recovery = self.parent / "recovery-job.json"
        setup.write_text('{"status":"pending","verified":false}')
        recovery.write_text('{"status":"recovery_required"}')
        before = setup.read_bytes(), recovery.read_bytes()
        value = {
            "runId": "run-example",
            "activeActionId": "action/" + "a" * 500,
            "includeOptionalChecks": True,
            "paused": False,
        }
        self.send(
            [self.update("setup_walkthrough", "run-example", "position", value=value)]
        )
        result = self.send([self.update("setup_walkthrough", "run-example", "forget")])
        self.assertEqual([], result["records"])
        self.assertEqual(before, (setup.read_bytes(), recovery.read_bytes()))
        self.assertEqual("{}", self.config.read_text())

    def test_walkthrough_position_is_bound_to_one_run_without_completing_anything(self):
        value = {
            "runId": "run-example",
            "activeActionId": None,
            "includeOptionalChecks": False,
            "paused": True,
        }
        result = self.send(
            [self.update("setup_walkthrough", "run-example", "position", value=value)]
        )
        self.assertEqual(value, result["records"][0]["value"])
        self.assertFalse(result["records"][0]["dismissed"])
        self.assertEqual("{}", self.config.read_text())
        wrong = {**value, "runId": "different-run"}
        self.assert_error(
            lambda: self.send(
                [
                    self.update(
                        "setup_walkthrough", "run-example", "position", value=wrong
                    )
                ]
            ),
            400,
        )

    def test_supported_long_action_id_is_preserved_but_controls_are_refused(self):
        value = {
            "runId": "run-example",
            "activeActionId": "a" * 512,
            "includeOptionalChecks": False,
            "paused": True,
        }
        saved = self.send(
            [self.update("setup_walkthrough", "run-example", "position", value=value)]
        )
        self.assertEqual(value, saved["records"][0]["value"])
        for invalid in ("a" * 513, "action\nname"):
            update = self.update(
                "setup_walkthrough",
                "run-example",
                "position",
                value={**value, "activeActionId": invalid},
            )
            self.assert_error(lambda: self.send([update]), 400)

    def test_exclusive_locks_have_write_access_for_network_filesystems(self):
        self.send()
        original = fcntl.flock

        def network_lock(descriptor, operation):
            if (
                operation & fcntl.LOCK_EX
                and (fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE) != os.O_RDWR
            ):
                raise OSError(
                    errno.EBADF, "Exclusive network locks require write access"
                )
            return original(descriptor, operation)

        with patch.object(preferences.fcntl, "flock", side_effect=network_lock):
            result = self.send([self.update(subject="second-release")])
        self.assertEqual(2, len(result["records"]))

    def test_invalid_record_schema_is_an_optional_storage_failure(self):
        self.send()
        value = json.loads(self.state.read_text())
        principal = value["principals"][self.principal.key]
        principal["records"][0]["kind"] = "unsupported-kind"
        self.state.write_text(json.dumps(value))
        original = self.state.read_bytes()
        self.assert_error(lambda: self.store.get(self.principal), 503)
        self.assertEqual(original, self.state.read_bytes())

    def test_invalid_actions_shapes_snoozes_and_free_values_are_rejected(self):
        invalid = [
            self.update(action="complete"),
            self.update(action="migrate"),
            self.update(action="install"),
            self.update(action="delete"),
            self.update(kind="unknown"),
            self.update(kind=[]),
            self.update(subject="\x00"),
            self.update(subject="a" * 513),
            self.update(action="snooze", duration_seconds=True),
            self.update(action="snooze", duration_seconds=0),
            self.update(
                action="snooze", duration_seconds=preferences.MAX_SNOOZE_SECONDS + 1
            ),
            self.update(duration_seconds=60),
            self.update(value={"path": "/example"}),
            self.update("setup_checklist", "../example"),
            self.update("infinidysk_invitation", "different-invitation"),
            {**self.update(), "principal_id": "other-account"},
        ]
        for update in invalid:
            with self.subTest(update=update):
                self.assert_error(lambda: self.send([update]), 400)
        self.assert_error(lambda: self.send([self.update()] * 33), 400)
        self.assertFalse(self.root.exists())

    def test_concurrent_store_instances_merge_distinct_record_updates(self):
        snapshot = self.send([self.update(action="restore")])
        barrier, errors = threading.Barrier(3), []

        def write(subject):
            try:
                barrier.wait(timeout=3)
                self.send(
                    [self.update(subject=subject)],
                    snapshot=snapshot,
                    store=self.new_store(),
                )
            except Exception as error:
                errors.append(error)

        workers = [
            threading.Thread(target=write, args=(name,)) for name in ("first", "second")
        ]
        for worker in workers:
            worker.start()
        barrier.wait(timeout=3)
        for worker in workers:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(
            {"first", "second"},
            {row["subject"] for row in self.store.get(self.principal)["records"]},
        )

    def test_kind_capacity_never_evicts_a_permanent_invitation(self):
        self.send([self.update("infinidysk_invitation", "infinidysk-v2")])
        with patch.dict(preferences.KIND_LIMITS, {"project_update": 2}):
            self.send([self.update(subject="one"), self.update(subject="two")])
            before = self.state.read_bytes()
            error = self.assert_error(
                lambda: self.send([self.update(subject="three")]), 409
            )
            self.assertEqual("preferences_capacity", error.code)
            self.assertEqual(before, self.state.read_bytes())
            self.send(
                [
                    self.update(subject="one", action="restore"),
                    self.update(subject="three"),
                ]
            )
        rows = self.store.get(self.principal)["records"]
        self.assertTrue(
            next(row for row in rows if row["kind"] == "infinidysk_invitation")[
                "dismissed"
            ]
        )

    def test_principal_capacity_does_not_remove_an_existing_account(self):
        self.send()
        original = self.state.read_bytes()
        with patch.object(preferences, "MAX_PRINCIPALS", 1):
            other = preferences.NoticePrincipal.account("local", "another-account")
            self.assert_error(lambda: self.send(principal=other), 409)
        self.assertEqual(original, self.state.read_bytes())

    def test_clearing_last_record_releases_principal_capacity_but_keeps_installation(
        self,
    ):
        saved = self.send()
        with patch.object(preferences, "MAX_PRINCIPALS", 1):
            cleared = self.send([self.update(action="forget")])
            self.assertEqual(saved["installation_id"], cleared["installation_id"])
            self.assertEqual(saved["principal_id"], cleared["principal_id"])
            other = preferences.NoticePrincipal.account("local", "new-account")
            result = self.send(principal=other)
            self.assertEqual(saved["installation_id"], result["installation_id"])
        self.assertEqual([], self.store.get(self.principal)["records"])

    def test_persistence_reservation_covers_write_and_releases_after_failure(self):
        events = []

        @contextmanager
        def guard():
            events.append("reserved")
            try:
                yield
            finally:
                events.append("released")

        self.store.persistence_work = guard
        replace = os.replace

        def publish(*args, **kwargs):
            self.assertEqual(["reserved"], events)
            return replace(*args, **kwargs)

        with patch.object(preferences.os, "replace", side_effect=publish):
            self.send()
        self.assertEqual(["reserved", "released"], events)

    def test_unsafe_root_state_or_lock_is_not_read_or_repaired(self):
        self.send()
        original = self.state.read_bytes()
        for path, mode in (
            (self.root, 0o750),
            (self.state, 0o640),
            (self.root / preferences.LOCK_NAME, 0o640),
        ):
            previous = stat.S_IMODE(path.stat().st_mode)
            path.chmod(mode)
            self.assert_error(lambda: self.store.get(self.principal), 503)
            self.assertEqual(mode, stat.S_IMODE(path.stat().st_mode))
            path.chmod(previous)
        self.assertEqual(original, self.state.read_bytes())

    def test_links_and_special_files_are_refused_without_following_them(self):
        self.send()
        saved = self.state.read_bytes()
        outside = self.parent / "retained.json"
        outside.write_bytes(saved)
        outside.chmod(0o600)
        for kind in ("symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind):
                self.state.unlink()
                if kind == "symlink":
                    self.state.symlink_to(outside)
                elif kind == "hardlink":
                    os.link(outside, self.state)
                else:
                    os.mkfifo(self.state, 0o600)
                self.assert_error(lambda: self.store.get(self.principal), 503)
                self.assertEqual(saved, outside.read_bytes())
                self.state.unlink()
                self.state.write_bytes(saved)
                self.state.chmod(0o600)

    def test_symlinked_config_parent_or_preference_root_is_refused(self):
        alias = self.parent / "alias"
        alias.symlink_to(self.parent, target_is_directory=True)
        redirected = preferences.NoticePreferencesStore(alias / "controller.json")
        self.assert_error(lambda: redirected.get(self.principal), 503)
        self.root.symlink_to(self.parent, target_is_directory=True)
        self.assert_error(lambda: self.store.get(self.principal), 503)

    def test_nested_mount_identity_is_refused(self):
        self.send()
        original = preferences._mount_id

        def different(descriptor):
            info = os.fstat(descriptor)
            return original(descriptor) + (
                1 if info.st_ino == self.root.stat().st_ino else 0
            )

        with patch.object(preferences, "_mount_id", side_effect=different):
            self.assert_error(lambda: self.store.get(self.principal), 503)

    def test_malformed_duplicate_or_oversized_state_remains_retained(self):
        self.send()
        for content in (
            b'{"schema_version":1,"schema_version":1}',
            b'{"schema_version":NaN}',
            b"x" * (preferences.MAX_FILE_BYTES + 1),
        ):
            with self.subTest(size=len(content)):
                self.state.write_bytes(content)
                self.assert_error(lambda: self.store.get(self.principal), 503)
                self.assertEqual(content, self.state.read_bytes())

    def test_state_replacement_during_publication_is_detected_and_not_overwritten(self):
        self.send()
        original_sync, changed = os.fsync, []
        before = self.state.read_bytes()

        def mutate(descriptor):
            if not changed and stat.S_ISREG(os.fstat(descriptor).st_mode):
                with self.state.open("ab") as handle:
                    handle.write(b" ")
                changed.append(True)
            return original_sync(descriptor)

        with patch.object(preferences.os, "fsync", side_effect=mutate):
            self.assert_error(
                lambda: self.send([self.update(subject="replacement")]), 409
            )
        self.assertEqual(before + b" ", self.state.read_bytes())
        self.assertEqual(
            {preferences.STATE_NAME, preferences.LOCK_NAME},
            {path.name for path in self.root.iterdir()},
        )

    def test_private_root_replacement_is_detected_before_publication(self):
        self.send()
        original_sync, changed = os.fsync, []
        retained = self.parent / "retained-preferences"

        def replace_root(descriptor):
            if not changed and stat.S_ISREG(os.fstat(descriptor).st_mode):
                self.root.rename(retained)
                self.root.mkdir(mode=0o700)
                changed.append(True)
            return original_sync(descriptor)

        with patch.object(preferences.os, "fsync", side_effect=replace_root):
            self.assert_error(
                lambda: self.send([self.update(subject="replacement")]), 409
            )
        self.assertFalse((self.root / preferences.STATE_NAME).exists())
        self.assertEqual(
            {preferences.STATE_NAME, preferences.LOCK_NAME},
            {path.name for path in retained.iterdir()},
        )

    def test_root_privacy_change_during_read_or_write_is_refused(self):
        self.send()
        original_read = self.store._read
        before = self.state.read_bytes()

        def change_after_read(root):
            result = original_read(root)
            self.root.chmod(0o750)
            return result

        with patch.object(self.store, "_read", side_effect=change_after_read):
            self.assert_error(lambda: self.store.get(self.principal), 503)
        self.root.chmod(0o700)
        original_sync = os.fsync

        def change_before_publication(descriptor):
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                self.root.chmod(0o750)
            return original_sync(descriptor)

        with patch.object(
            preferences.os, "fsync", side_effect=change_before_publication
        ):
            self.assert_error(
                lambda: self.send([self.update(subject="not-published")]), 503
            )
        self.assertEqual(before, self.state.read_bytes())
        self.assertEqual(0o750, stat.S_IMODE(self.root.stat().st_mode))
