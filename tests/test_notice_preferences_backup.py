"""Real preference backup/restore coverage using disposable configuration only."""

from contextlib import nullcontext
import io
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from utils.installation_backup_archive import (
    FORMAT,
    SCHEMA,
    inspect_archive,
    write_archive,
)
from utils.installation_backup_inventory import collect_roots
from utils.installation_backup_restore import apply, prepare
from utils.notice_preferences import (
    LOCK_NAME,
    ROOT_NAME,
    STATE_NAME,
    NoticePreferencesStore,
    NoticePrincipal,
)


class NoticePreferencesBackupTests(unittest.TestCase):
    def assert_private(self, root):
        for path, mode in (
            (root, 0o700),
            (root / STATE_NAME, 0o600),
            (root / LOCK_NAME, 0o600),
        ):
            with self.subTest(path=path):
                info = path.lstat()
                self.assertEqual(stat.S_IMODE(info.st_mode), mode)
                self.assertEqual(
                    (info.st_uid, info.st_gid), (os.geteuid(), os.getegid())
                )

    def test_custom_config_archive_restore_retains_account_and_walkthrough_state(self):
        with tempfile.TemporaryDirectory(prefix="notice-preferences-backup-") as tmp:
            fixture = Path(tmp)
            config_root = fixture / "relocated-controller" / "configuration"
            config_root.mkdir(parents=True, mode=0o700)
            config_path = config_root / "controller.json"
            config_path.write_text("{}")
            config_path.chmod(0o600)
            data_root, scratch, stage = (
                fixture / "managed-data",
                fixture / "archive-ledger",
                fixture / "restore-stage",
            )
            for directory in (data_root, scratch, stage):
                directory.mkdir(mode=0o700)

            def controller(context):
                return NoticePreferencesStore(
                    config_path,
                    clock=lambda: 1000,
                    persistence_work=lambda: nullcontext(),
                    context_nonce=context,
                )

            principal = NoticePrincipal.account("local", "fixture-account")
            store = controller("original-controller")
            initial = store.get(principal)
            self.assertFalse((config_root / ROOT_NAME).exists())
            run_id = "a" * 32
            subject = "update:v1:" + "b" * 64
            saved = store.patch(
                principal,
                [
                    {"kind": "project_update", "subject": subject, "action": "dismiss"},
                    {
                        "kind": "setup_checklist",
                        "subject": run_id,
                        "action": "snooze",
                        "duration_seconds": 86400,
                    },
                    {
                        "kind": "setup_walkthrough",
                        "subject": run_id,
                        "action": "position",
                        "value": {
                            "runId": run_id,
                            "activeActionId": "fixture-action",
                            "includeOptionalChecks": True,
                            "paused": True,
                        },
                    },
                ],
                expected_installation_id=initial["installation_id"],
                expected_principal_id=initial["principal_id"],
            )
            preferences = config_root / ROOT_NAME
            original_bytes = (preferences / STATE_NAME).read_bytes()
            self.assert_private(preferences)

            # Use the real installation collector, including its config-parent
            # coverage and normal exclusion of the backup operation's own state.
            with patch.dict(
                os.environ,
                {"DUMB_AUTH_CONFIG_PATH": str(config_root / "absent-users.json")},
            ):
                roots, exclusions = collect_roots(
                    {"data_root": str(data_root)},
                    config_path,
                    config_root / "installation-backups",
                    None,
                )
            selected = next(row for row in roots if row["path"] == str(config_root))
            self.assertIn("configuration", selected["roles"])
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
            restored_config = stage / selected["id"]
            self.assertEqual(
                (restored_config / ROOT_NAME / STATE_NAME).read_bytes(), original_bytes
            )
            self.assert_private(restored_config / ROOT_NAME)

            # Change live fixture preferences after the backup, then use the
            # actual restore transaction rather than copying its JSON manually.
            changed = store.patch(
                principal,
                [{"kind": "project_update", "subject": subject, "action": "restore"}],
                expected_installation_id=saved["installation_id"],
                expected_principal_id=saved["principal_id"],
            )
            self.assertNotEqual(changed["records"], saved["records"])
            transaction = prepare(
                selected, restored_config, "c" * 32, [], lambda _row: None
            )
            apply(transaction, lambda _row: None)

            restarted = controller("restarted-controller")
            recovered = restarted.get(principal)
            self.assertEqual(recovered["installation_id"], saved["installation_id"])
            self.assertEqual(recovered["principal_scope"], "account")
            self.assertEqual(recovered["records"], saved["records"])
            self.assertEqual((preferences / STATE_NAME).read_bytes(), original_bytes)
            self.assert_private(preferences)
            self.assertEqual(
                restarted.get(NoticePrincipal.account("local", "other-fixture"))[
                    "records"
                ],
                [],
            )


if __name__ == "__main__":
    unittest.main()
