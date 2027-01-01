"""Full restores validate installation aliases without transacting at /."""

import hashlib
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import test_installation_backup as fixtures
from utils import installation_backup_aliases as aliases
from utils.backup_storage import BackupStorageError, _directory
from utils.installation_backup import InstallationBackupError
from utils.installation_backup_archive import (
    InstallationArchiveError,
    identity,
    inspect_archive,
    write_archive,
)


class InstalledAliasTests(unittest.TestCase):
    join_worker = fixtures.ManagerTests.join_worker
    start_backup = fixtures.ManagerTests.start_backup

    def setUp(self):
        fixtures.ManagerTests.setUp(self)
        self.physical = self.root / "data" / "plex"
        self.physical.mkdir()
        self.payload = self.physical / "state"
        self.payload.write_bytes(b"archived")
        self.link = self.root / "installed"
        self.link.symlink_to(self.physical)
        self.alias = {
            "id": "root_900",
            "path": "/plex",
            "kind": "symlink",
            "roles": ["plex:config_dir"],
            "link_only": False,
        }
        self.directory = {
            "id": "root_901",
            "path": str(self.physical),
            "kind": "directory",
        }
        self.proof = {
            "root_link_sha256": {
                self.alias["id"]: hashlib.sha256(os.fsencode(self.physical)).hexdigest()
            }
        }
        # Only the logical name lives at /. Read the real link in the fixture.
        read_link = aliases._link_state

        def installed(path):
            self.assertEqual(path, Path("/plex"))
            return read_link(self.link)

        self.stack.enter_context(patch.object(aliases, "_link_state", installed))

    def preview(self, *, archived_target=None):
        # Preserve a real manager-produced config, auth proof and root inventory.
        backup = self.start_backup()
        self.assertEqual(backup["status"], "completed", backup)
        scratch = self.manager._workspace("restore-preview")
        with self.storage.open_artifact(
            backup["result"]["archive"]["reference"]
        ) as stream:
            metadata = inspect_archive(stream, scratch)["metadata"]
        source = self.root / "source"
        source.symlink_to(archived_target or self.physical)
        physical_roots = metadata["roots"] + [
            dict(self.alias, path=str(source), identity=identity(source.lstat()))
        ]
        metadata["roots"].append(dict(self.alias, identity=identity(source.lstat())))
        archive = self.root / "installed.tar"
        with archive.open("wb") as stream:
            write_archive(
                stream, metadata, physical_roots, scratch, metadata["excluded_paths"]
            )
        archive.chmod(0o600)
        self.payload.write_bytes(b"current")
        self.handler.events.clear()
        return self.manager.restore_preview({"archive_path": str(archive)})

    def request(self):
        preview = self.preview()
        self.assertTrue(preview["ready"], preview["blockers"])
        self.assertTrue(preview["backup"]["verified"])
        return {
            "preview_token": preview["preview_token"],
            "confirmation": preview["confirmation_text"],
            "acknowledgements": dict.fromkeys(
                ("downtime", "replace_state", "external_state"), True
            ),
        }

    def test_restore_and_rollback_change_only_the_physical_directory(self):
        before = self.link.lstat()
        result = self.manager.restore_start(self.request())
        identifier = result["job"]["job_id"]
        self.join_worker()
        restored = self.manager.get_job(identifier)["job"]
        self.assertEqual(restored["status"], "completed", restored)
        self.assertEqual(self.payload.read_bytes(), b"archived")
        job = self.manager._job(identifier)
        self.assertIn(self.alias["id"], job["plan"]["aliases"])
        self.assertEqual(
            job["plan"]["proof"]["root_link_sha256"], self.proof["root_link_sha256"]
        )
        self.assertNotIn(
            "/plex", [row["root"]["path"] for row in job["rollback_journal"]]
        )
        self.assertEqual(self.link.lstat().st_ino, before.st_ino)
        result = self.manager.rollback(
            identifier, {"confirmation": restored["rollback_confirmation_text"]}
        )
        self.assertEqual(result["job"]["status"], "rolled_back")
        self.assertEqual(self.payload.read_bytes(), b"current")
        self.assertEqual(self.link.lstat().st_ino, before.st_ino)
        self.assertEqual(self.link.lstat().st_ctime_ns, before.st_ctime_ns)
        self.assertEqual(self.link.readlink(), self.physical)

    def test_retargeted_archive_rejected_before_quiescence(self):
        preview = self.preview(archived_target=self.application)
        self.assertFalse(preview["ready"])
        self.assertEqual(self.handler.events, [])
        self.assertEqual(self.payload.read_bytes(), b"current")

    def test_replaced_link_with_same_destination_invalidates_admission(self):
        request = self.request()
        self.link.rename(self.root / "retained")
        self.link.symlink_to(self.physical)
        with self.assertRaises(InstallationArchiveError):
            self.manager.restore_start(request)
        self.assertEqual(self.handler.events, [])
        self.assertEqual(self.payload.read_bytes(), b"current")

    def test_alias_drift_blocks_rollback_before_any_original_moves(self):
        result = self.manager.restore_start(self.request())
        identifier = result["job"]["job_id"]
        self.join_worker()
        restored = self.manager.get_job(identifier)["job"]
        self.assertEqual(restored["status"], "completed", restored)
        self.link.unlink()
        self.link.symlink_to(self.application)
        with self.assertRaises(InstallationBackupError):
            self.manager.rollback(
                identifier, {"confirmation": restored["rollback_confirmation_text"]}
            )
        recovery = self.manager.get_job(identifier)["job"]
        self.assertEqual(recovery["status"], "recovery_required")
        self.assertTrue(recovery["can_rollback"])
        self.assertEqual(self.payload.read_bytes(), b"archived")
        self.assertEqual(self.link.readlink(), self.application)

    def test_untrusted_or_incomplete_aliases_are_not_restore_authority(self):
        roots = [self.alias, self.directory]
        for invalid in (
            [self.alias],
            [dict(self.alias, path="//plex"), self.directory],
            [dict(self.alias, path="/plex/."), self.directory],
            [
                dict(self.alias, path="/unknown", roles=["managed_alias"]),
                self.directory,
            ],
            [self.alias, dict(self.directory, link_only=True)],
            [self.alias, dict(self.directory, kind="file")],
            [*roots, dict(self.alias, id="root_902")],
            [*roots, {"id": "root_902", "path": "/plex/nested", "kind": "file"}],
        ):
            with (
                self.subTest(roots=invalid),
                self.assertRaises(InstallationArchiveError),
            ):
                aliases.alias_bindings(self.config.config, invalid, self.proof)
        with self.assertRaises(InstallationArchiveError):
            aliases.alias_bindings(self.config.config, roots, {})
        stage = self.root / "stage"
        stage.mkdir()
        (stage / self.alias["id"]).symlink_to(self.application)
        with self.assertRaises(InstallationArchiveError):
            aliases.alias_bindings(self.config.config, roots, self.proof, stage=stage)
        self.physical.rename(self.root / "retained")
        with self.assertRaises(InstallationArchiveError):
            aliases.alias_bindings(self.config.config, roots, self.proof)
        (self.root / "retained").rename(self.physical)
        self.link.unlink()
        with self.assertRaises(InstallationArchiveError):
            aliases.alias_bindings(self.config.config, roots, self.proof)
        self.link.symlink_to(self.application)
        with self.assertRaises(InstallationArchiveError):
            aliases.alias_bindings(self.config.config, roots, self.proof)

    def test_filesystem_root_remains_unavailable_to_shared_storage(self):
        with self.assertRaises(BackupStorageError), _directory("/"):
            self.fail("The shared storage opener accepted the filesystem root")
