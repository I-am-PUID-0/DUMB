"""Permission and object identity proofs; never use the active installation."""

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import patch

from utils import managed_config_files as files


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class ManagedConfigurationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "settings.json"
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)

    def test_first_creation_and_staging_ignore_permissive_or_restrictive_masks(self):
        original = os.fsync
        inspected = []

        def inspect(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode):
                inspected.append(stat.S_IMODE(info.st_mode))
            original(fd)

        with patch.object(os, "fsync", side_effect=inspect):
            for mask in (0, 0o002, 0o077, 0o777):
                os.umask(mask)
                target = self.root / str(mask)
                files.write_config(target, "settings", exclusive=True)
                self.assertEqual(mode(target), 0o600)
        self.assertEqual(inspected, [0o600] * 4)

    def test_first_publication_is_exclusive_with_no_two_link_window(self):
        rendezvous = Barrier(2)
        publish = files._publish_new

        def finish(parent, temporary, name):
            rendezvous.wait(timeout=5)
            publish(parent, temporary, name)
            self.assertEqual(os.stat(name, dir_fd=parent).st_nlink, 1)

        def create(value):
            try:
                files.write_config(self.path, value, exclusive=True)
                return value
            except FileExistsError:
                return None

        with (
            patch.object(files, "_publish_new", side_effect=finish),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(create, ["one", "two"]))
        self.assertEqual(results.count(None), 1)
        self.assertIn(self.path.read_text(), results)
        self.assertEqual(self.path.stat().st_nlink, 1)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_invalid_auth_does_not_prevent_public_health_or_expose_manage_routes(self):
        auth = self.root / "malformed.json"
        auth.write_text("{")
        auth.chmod(0o600)
        script = """
from pathlib import Path
from unittest.mock import patch,Mock
import os
import json
from api.api_service import create_app
from tests.test_notice_preferences_api import AsgiClient
from utils import dependencies
dependencies._shared_instances.update(logger=Mock())
with patch("api.api_service.get_logger",return_value=Mock()):
    client=AsgiClient(create_app())
with patch("api.routers.health.subprocess.run",return_value=Mock(returncode=0)):
    assert client.get("/health").status_code==200
for path in ("/auth/status","/process/capabilities","/auth/users"):
    response=client.get(path)
    assert response.status_code==503, (path,response.status_code)
    assert "Authentication storage unavailable" in response.text
path=Path(os.environ["DUMB_AUTH_CONFIG_PATH"])
assert path.read_text()=="{"
path.write_text(json.dumps({"enabled":True,"users":[]}))
assert client.get("/auth/status").json()["enabled"]
assert client.get("/process/capabilities").status_code==401
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            env={
                **os.environ,
                "DUMB_AUTH_CONFIG_PATH": str(auth),
                "DUMB_LOG_DIR": str(self.root / "logs"),
            },
            cwd=Path(__file__).resolve().parents[1],
            timeout=60,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_updates_retain_owner_and_never_broaden_access(self):
        self.path.write_text("old")
        for original in (0o666, 0o644, 0o660, 0o640, 0o600, 0o400):
            with self.subTest(original=oct(original)):
                self.path.chmod(original)
                before = self.path.stat()
                for n in range(2):
                    files.write_config(self.path, str(n))
                    self.assertEqual(mode(self.path), original & 0o660)
                    self.assertEqual(self.path.read_text(), str(n))
                    self.assertEqual(
                        (self.path.stat().st_uid, self.path.stat().st_gid),
                        (before.st_uid, before.st_gid),
                    )
        files.write_config(self.path, "private", private=True)
        self.assertEqual(mode(self.path), 0o400)

    def test_nas_permission_refusal_prevents_publication_and_preserves_original(self):
        self.path.write_text("old")
        self.path.chmod(0o640)
        before = self.path.stat()
        with (
            patch.object(os, "fchmod"),
            self.assertRaisesRegex(PermissionError, "did not retain"),
        ):
            files.write_config(self.path, "new")
        self.assertTrue(os.path.samestat(self.path.stat(), before))
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_refuse_links_directories_devices_and_unverified_parent_aliases(self):
        self.path.write_text("retained")
        self.path.chmod(0o644)
        link = self.root / "link"
        link.symlink_to(self.path)
        sub = self.root / "sub"
        sub.symlink_to(self.root, target_is_directory=True)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        for target in (
            link,
            sub / self.path.name,
            fifo,
            self.root,
            self.root / ".." / self.root.name / self.path.name,
        ):
            with self.subTest(target=target):
                with self.assertRaises(OSError):
                    files.write_config(target, "new")
                with self.assertRaises(OSError):
                    files.restrict_config(target)
        hard = self.root / "hard"
        os.link(self.path, hard)
        with self.assertRaises(PermissionError):
            files.write_config(hard, "changed")
        with self.assertRaises(PermissionError):
            files.restrict_config(hard)
        self.assertEqual(mode(self.path), 0o644)
        self.assertEqual(self.path.read_text(), "retained")

    def test_declared_alias_must_match_direct_destination_without_a_second_link(self):
        alias = self.root / "application"
        data = self.root / "data"
        target = data / "application"
        target.mkdir(parents=True)
        alias.symlink_to(target, target_is_directory=True)
        with patch.object(
            files, "MANAGED_DATA_ALIASES", (("app", str(alias), "application"),)
        ):
            with files._directory(alias, data_root=data) as held:
                self.assertTrue(os.path.samestat(os.fstat(held), target.stat()))
            alias.unlink()
            alias.symlink_to(self.root)
            with (
                self.assertRaises(PermissionError),
                files._directory(alias, data_root=data),
            ):
                self.fail("A different alias was followed")
            alias.unlink()
            alias.symlink_to(target)
            target.rmdir()
            target.symlink_to(self.root)
            with (
                self.assertRaises(PermissionError),
                files._directory(alias, data_root=data),
            ):
                self.fail("A chain was followed")

    def test_permission_repair_does_not_replace_content_or_claim_unrelated_siblings(
        self,
    ):
        self.path.write_text("keep")
        sibling = self.root / "unrelated"
        sibling.write_text("other")
        sibling.chmod(0o666)
        before = self.path.stat()
        self.assertTrue(files.restrict_config(self.path))
        self.assertFalse(files.restrict_config(self.path))
        self.assertTrue(os.path.samestat(self.path.stat(), before))
        self.assertEqual(self.path.read_text(), "keep")
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(mode(sibling), 0o666)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(PermissionError, "prevent the service"):
            files.restrict_config(self.path, owner=(os.geteuid() + 1, os.getegid() + 1))
        self.assertEqual(mode(self.path), 0o644)

    def test_retained_group_access_and_foreign_owner_refusal(self):
        self.path.write_text("fixture")
        self.path.chmod(0o640)
        uid, gid = os.geteuid(), os.getegid()
        self.assertFalse(
            files.restrict_config(self.path, owner=(uid + 1, gid), managed_owner=True)
        )
        self.assertEqual((self.path.stat().st_uid, self.path.stat().st_gid), (uid, gid))
        with (
            patch.object(os, "geteuid", return_value=uid + 2),
            self.assertRaises(PermissionError),
        ):
            files.restrict_config(
                self.path, owner=(uid + 1, gid + 1), managed_owner=True
            )
        self.assertEqual(mode(self.path), 0o640)
        with self.assertRaisesRegex(PermissionError, "search access"):
            files.ensure_config_directory(self.root, owner=(uid + 1, gid + 1))
        self.assertEqual(mode(self.root), 0o700)

    def test_failed_serializer_or_replace_does_not_truncate_target(self):
        self.path.write_text("old")
        with self.assertRaises(ValueError), files.config_writer(self.path) as handle:
            handle.write("partial")
            raise ValueError("fixture")
        with (
            patch.object(os, "replace", side_effect=OSError("denied")),
            self.assertRaises(OSError),
        ):
            files.write_config(self.path, "new")
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.assertEqual(self.path.read_text(), "old")

    def test_reject_rebound_leaf_before_publication(self):
        self.path.write_text("old")
        aside = self.root / "original"

        def replace(_):
            self.path.rename(aside)
            self.path.write_text("concurrent update")

        with (
            patch.object(os, "fsync", side_effect=replace),
            self.assertRaises(PermissionError),
        ):
            files.write_config(self.path, "partial")
        self.assertEqual(self.path.read_text(), "concurrent update")
        self.assertEqual(aside.read_text(), "old")

    def test_file_mount_preserves_inode_and_recovers_failed_write(self):
        self.path.write_text("old")
        self.path.chmod(0o640)
        original = self.path.stat()

        def mount(fd):
            return 1 if stat.S_ISREG(os.fstat(fd).st_mode) else 2

        with patch.object(files, "_mount_id", side_effect=mount):
            files.write_config(self.path, "replacement")
            self.assertEqual(self.path.read_text(), "replacement")
            with (
                patch.object(os, "fsync", side_effect=[OSError("failed"), None]),
                self.assertRaises(OSError),
            ):
                files.write_config(self.path, "new")
            self.assertEqual(self.path.read_text(), "replacement")
            self.assertEqual(mode(self.path), 0o640)
            self.assertTrue(os.path.samestat(original, self.path.stat()))
            with self.assertRaises(PermissionError):
                files.write_config(
                    self.path, "refused", owner=(os.geteuid() + 1, os.getegid() + 1)
                )
            self.assertEqual(self.path.read_text(), "replacement")

    def test_real_controller_and_application_writers(self):
        # Legacy test modules replace framework and singleton imports in discovery.
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "unittest",
                "-v",
                "tests.support.managed_config_cases",
            ],
            env={
                **os.environ,
                "DUMB_AUTH_CONFIG_PATH": str(self.root / "users.json"),
                "DUMB_LOG_DIR": str(self.root / "logs"),
            },
            cwd=Path(__file__).resolve().parents[1],
            timeout=75,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test_traefik", result.stderr)
