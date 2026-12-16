"""Docker data-root compatibility without relaxing private native state."""

import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from utils import cleanuparr_runtime as runtime


class CleanuparrStateBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-state-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.data.mkdir(mode=0o770)
        self.data.chmod(0o770)
        (self.data / "cleanuparr").mkdir(mode=0o755)
        self.alias = self.root / "cleanuparr"
        self.alias.symlink_to(self.data / "cleanuparr", target_is_directory=True)
        self.state = self.data / "cleanuparr" / "replacement"
        self.controller = {
            "data_root": str(self.data),
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "postgres": {},
        }
        self.config = {
            "runtime_dir": str(self.root / "program"),
            "config_dir": str(self.alias / "replacement"),
            "port": 11012,
        }
        self.addCleanup(self.data.chmod, 0o700)
        # Map only the fixed Docker alias into this disposable namespace. All
        # alias links, parent permissions and fd-based walks below are real.
        self.enterContext(
            patch.object(
                runtime,
                "Path",
                side_effect=lambda value, *parts: (
                    self.alias if value == "/cleanuparr" else Path(value, *parts)
                ),
            )
        )
        self.enterContext(
            patch("utils.user_management._filesystem_type", return_value="ext4")
        )

    def prepare(self):
        return runtime.prepare_cleanuparr_configuration(self.config, self.controller)

    def test_docker_alias_group_writable_service_root_creates_only_private_named_leaf(
        self,
    ):
        before = self.data.stat()
        parent = (self.data / "cleanuparr").stat()
        self.assertFalse(self.state.exists())
        launch = self.prepare()
        after = self.data.stat()
        self.assertEqual(
            (after.st_uid, after.st_gid, after.st_mode),
            (before.st_uid, before.st_gid, before.st_mode),
        )
        self.assertEqual((self.data / "cleanuparr").stat().st_mode, parent.st_mode)
        self.assertTrue(self.alias.is_symlink())
        self.assertEqual(launch["env"]["CLEANUPARR_CONFIG_PATH"], str(self.state))
        for path in (self.state, self.state / "tmp"):
            info = path.stat()
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
            self.assertEqual(
                (info.st_uid, info.st_gid),
                (self.controller["puid"], self.controller["pgid"]),
            )

    def test_world_writable_configured_boundary_is_refused_without_chmod(self):
        for mode in (0o777, 0o1777):
            with self.subTest(mode=oct(mode)):
                self.data.chmod(mode)
                with self.assertRaisesRegex(
                    runtime.CleanuparrConfigurationError, "owned parents"
                ):
                    self.prepare()
                self.assertFalse(self.state.exists())
                self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), mode)

    def test_group_writable_boundary_requires_exact_configured_service_group_and_user(
        self,
    ):
        for field in ("puid", "pgid"):
            with self.subTest(field=field):
                original = self.controller[field]
                self.controller[field] = original + 1
                try:
                    with self.assertRaisesRegex(
                        runtime.CleanuparrConfigurationError, "owned parents"
                    ):
                        self.prepare()
                finally:
                    self.controller[field] = original
                self.assertFalse(self.state.exists())
                self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o770)

    def test_group_writable_non_boundary_parent_is_not_authorized(self):
        (self.data / "cleanuparr").chmod(0o770)
        marker = self.data / "cleanuparr" / "operator-state"
        marker.write_text("retained")
        with self.assertRaisesRegex(
            runtime.CleanuparrConfigurationError, "owned parents"
        ):
            self.prepare()
        self.assertFalse(self.state.exists())
        self.assertEqual(marker.read_text(), "retained")
        self.assertEqual(stat.S_IMODE(marker.parent.stat().st_mode), 0o770)

    def test_group_writable_unconfigured_data_root_is_not_authorized(self):
        self.config["config_dir"] = str(self.state)
        self.controller["data_root"] = str(self.root / "different-data")
        with self.assertRaisesRegex(
            runtime.CleanuparrConfigurationError, "owned parents"
        ):
            self.prepare()
        self.assertFalse(self.state.exists())

    def test_symlink_below_trusted_boundary_is_still_refused(self):
        outside = self.root / "unrelated"
        outside.mkdir()
        self.state.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(
            runtime.CleanuparrConfigurationError, "safely prepare"
        ):
            self.prepare()
        self.assertTrue(self.state.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_configured_data_root_symlink_is_not_a_trusted_boundary(self):
        linked_root = self.root / "linked-data"
        linked_root.symlink_to(self.data, target_is_directory=True)
        self.controller["data_root"] = str(linked_root)
        self.config["config_dir"] = str(linked_root / "cleanuparr" / "replacement")
        with self.assertRaisesRegex(
            runtime.CleanuparrConfigurationError, "safely prepare"
        ):
            self.prepare()
        self.assertTrue(linked_root.is_symlink())
        self.assertFalse(self.state.exists())

    def test_boundary_permissions_are_rechecked_after_leaf_preparation(self):
        original = runtime._open_state

        def changed_after_open(*args, **kwargs):
            descriptor = original(*args, **kwargs)
            if kwargs.get("create"):
                self.data.chmod(0o777)
            return descriptor

        with patch.object(runtime, "_open_state", side_effect=changed_after_open):
            with self.assertRaisesRegex(
                runtime.CleanuparrConfigurationError, "owned parents"
            ):
                self.prepare()
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o777)


if __name__ == "__main__":
    unittest.main()
