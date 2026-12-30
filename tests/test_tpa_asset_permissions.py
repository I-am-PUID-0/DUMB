"""TPA must serve its Next.js assets as the managed user, not the builder."""

import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from utils import setup


class TpaAssetPermissionsTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        parent.chmod(0o711)
        self.root = parent / "tpa"
        self.build = self.root / ".next"
        self.source = self.build / "static"
        self.standalone = self.build / "standalone"
        self.target = self.standalone / ".next" / "static"
        self.css = self.source / "chunks" / "site.css"
        self.css.parent.mkdir(parents=True)
        self.css.write_bytes(b"body{color:red}")
        (self.css.parent / "app.js").write_bytes(b"app")
        (self.source / "media").mkdir()
        (self.source / "media" / "font.woff2").write_bytes(b"font")
        (self.build / "BUILD_ID").write_text("fixture", encoding="utf-8")
        self.target.parent.mkdir(parents=True)
        (self.standalone / "server.js").write_bytes(b"server")
        (self.root / "public").mkdir()
        (self.root / "public" / "logo.svg").write_bytes(b"<svg/>")
        self.uid, self.gid = os.geteuid() or 65534, os.getegid() or 65534
        if os.geteuid() == 0:
            os.chown(self.root, self.uid, self.gid)
        self.root.chmod(0o700)
        settings = {"puid": self.uid, "pgid": self.gid, "data_root": str(parent)}
        self.enterContext(patch.object(setup.CONFIG_MANAGER, "get", settings.get))

    def sync(self):
        return setup._sync_traefik_proxy_admin_standalone_assets(str(self.root))

    @unittest.skipUnless(os.geteuid() == 0, "requires a distinct service UID")
    def test_unprivileged_server_can_enumerate_and_read_after_each_sync(self):
        shutil.copytree(self.source, self.target)
        shutil.copytree(self.root / "public", self.standalone / "public")
        for path in (self.standalone, self.target.parent):
            os.chown(path, self.uid, self.gid)
            path.chmod(0o700)
        for tree in (self.source, self.target):
            for path in [*tree.rglob("*"), tree]:
                if tree == self.target:
                    os.chown(path, self.uid, self.gid)
                path.chmod(0)
        self.build.chmod(0)

        def read_as_service():
            # Globs exercise directory listing as well as traversal and file reads.
            return subprocess.run(
                [
                    "/bin/sh",
                    "-ec",
                    'cd "$1"; cat .next/static/*/* public/*',
                    "probe",
                    str(self.standalone),
                ],
                user=self.uid,
                group=self.gid,
                extra_groups=[],
                cwd="/",
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                timeout=5,
            )

        self.assertNotEqual(0, read_as_service().returncode)
        for _ in range(2):
            self.assertTrue(self.sync())
            result = read_as_service()
            self.assertEqual(0, result.returncode, result.stderr)
            for data in (b"body{color:red}", b"app", b"font", b"<svg/>"):
                self.assertIn(data, result.stdout)

    def test_repair_is_private_and_leaves_unrelated_paths_unchanged(self):
        self.css.chmod(0)
        healthy = self.css.parent / "app.js"
        healthy.chmod(0o640)
        unrelated = self.build / "cache" / "unrelated"
        unrelated.parent.mkdir()
        unrelated.write_bytes(b"leave alone")
        unrelated.chmod(0)
        before = unrelated.stat()
        for _ in range(2):
            self.assertTrue(self.sync())
            copied = self.target / "chunks" / "site.css"
            self.assertEqual(b"body{color:red}", copied.read_bytes())
            self.assertEqual(self.uid, copied.stat().st_uid)
            self.assertTrue(copied.stat().st_mode & stat.S_IRUSR)
            self.assertFalse(copied.stat().st_mode & 0o077)
            self.assertEqual(0o640, stat.S_IMODE(healthy.stat().st_mode))
            self.assertEqual(before.st_ctime_ns, unrelated.stat().st_ctime_ns)
            self.assertEqual(before, unrelated.stat())

    def test_existing_standalone_assets_survive_without_build_source_or_public(self):
        self.source.rename(self.target)
        shutil.rmtree(self.root / "public")
        css = self.target / "chunks" / "site.css"
        css.chmod(0)
        self.assertTrue(self.sync())
        self.assertEqual(b"body{color:red}", css.read_bytes())
        self.assertTrue(css.stat().st_mode & stat.S_IRUSR)

    def test_next_start_fallback_uses_build_assets_without_standalone(self):
        shutil.rmtree(self.standalone)
        self.css.chmod(0)
        self.assertFalse(self.sync())
        self.assertFalse(self.standalone.exists())
        self.assertTrue(self.css.stat().st_mode & stat.S_IRUSR)
        self.assertEqual(b"body{color:red}", self.css.read_bytes())

    def assert_rejected_before_replacement(self):
        self.target.mkdir(exist_ok=True)
        retained = self.target / "previous.css"
        retained.write_bytes(b"retained")
        before = retained.stat()
        with self.assertRaises(OSError):
            self.sync()
        self.assertEqual(before, retained.stat())
        self.assertEqual(b"retained", retained.read_bytes())

    def test_unsafe_source_entries_cannot_replace_previous_assets(self):
        outside = self.root.parent / "outside"
        outside.write_bytes(b"untouched")
        outside.chmod(0o600)
        entry = self.css.parent / "unsafe.css"
        for create in (entry.symlink_to, entry.hardlink_to, None):
            with self.subTest(create=create):
                if create:
                    create(outside)
                else:
                    os.mkfifo(entry)
                before = outside.stat()
                try:
                    self.assert_rejected_before_replacement()
                    self.assertEqual(before, outside.stat())
                finally:
                    entry.unlink()

    def test_symlinked_destination_parent_cannot_redirect_sync(self):
        outside = self.root.parent / "outside"
        self.target.parent.rename(outside)
        self.target.parent.symlink_to(outside)
        self.assert_rejected_before_replacement()

    def test_nested_mount_is_rejected_even_on_same_device(self):
        from utils import tpa_assets

        original = tpa_assets._mount_id
        nested = self.css.parent.stat()

        def mount_id(fd):
            return original(fd) + int(os.path.samestat(os.fstat(fd), nested))

        with patch.object(tpa_assets, "_mount_id", side_effect=mount_id):
            self.assert_rejected_before_replacement()

    def test_declared_alias_is_allowed_but_unexpected_redirect_is_not(self):
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root)
        with patch(
            "utils.security_targets.service_data_alias", return_value=(alias, self.root)
        ):
            self.assertTrue(
                setup._sync_traefik_proxy_admin_standalone_assets(str(alias))
            )
            alias.unlink()
            alias.symlink_to(self.build)
            with self.assertRaises(OSError):
                setup._sync_traefik_proxy_admin_standalone_assets(str(alias))

    def test_failed_publish_restores_old_assets(self):
        self.target.mkdir()
        rename = os.rename

        def fail_publish(source, target, **kwargs):
            if source == "new" and target == "static":
                raise OSError("simulated failure")
            rename(source, target, **kwargs)

        with patch("utils.tpa_assets.os.rename", side_effect=fail_publish):
            self.assert_rejected_before_replacement()
        self.assertEqual([self.target], list(self.target.parent.iterdir()))

    def test_empty_source_does_not_discard_working_copy(self):
        shutil.rmtree(self.source)
        self.source.mkdir()
        self.assert_rejected_before_replacement()

    def test_runtime_denial_is_not_success_even_when_controller_can_read(self):
        denied = subprocess.CompletedProcess([], 0, stdout=b"denied")
        with patch("utils.tpa_assets.subprocess.run", return_value=denied) as probe:
            with self.assertRaisesRegex(PermissionError, "cannot read"):
                self.sync()
        self.assertEqual(self.uid, probe.call_args.kwargs["user"])
        self.assertEqual(self.gid, probe.call_args.kwargs["group"])
        self.assertEqual({}, probe.call_args.kwargs["env"])

    @unittest.skipUnless(os.geteuid() == 0, "requires privileged copy")
    def test_unreadable_public_asset_repaired_only_in_generated_copy(self):
        logo = self.root / "public" / "logo.svg"
        logo.chmod(0)
        self.assertTrue(self.sync())
        self.assertEqual(0, stat.S_IMODE(logo.stat().st_mode))
        generated = self.standalone / "public" / "logo.svg"
        self.assertEqual(0o400, stat.S_IMODE(generated.stat().st_mode))
        self.assertEqual(self.uid, generated.stat().st_uid)

    @unittest.skipUnless(
        os.geteuid() == 0, "requires distinct build and runtime owners"
    )
    def test_group_access_and_standalone_only_public_assets(self):
        shutil.copytree(self.root / "public", self.standalone / "public")
        shutil.rmtree(self.root / "public")
        logo = self.standalone / "public" / "logo.svg"
        logo.chmod(0)
        os.chown(self.build, 0, self.gid)
        self.build.chmod(0o750)
        self.assertTrue(self.sync())
        self.assertEqual(0, self.build.stat().st_uid)
        self.assertEqual(0o750, stat.S_IMODE(self.build.stat().st_mode))
        self.assertEqual(0o400, stat.S_IMODE(logo.stat().st_mode))
        self.assertEqual(self.uid, logo.stat().st_uid)

        # Membership in a denied group overrides permissions granted to others.
        self.build.chmod(0o705)
        self.assertTrue(self.sync())
        self.assertEqual(self.uid, self.build.stat().st_uid)
        self.assertEqual(0o705, stat.S_IMODE(self.build.stat().st_mode))
