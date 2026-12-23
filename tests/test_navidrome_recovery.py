import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import utils.service_reset as service_reset
from utils import navidrome_settings
from utils.service_reset import build_service_reset_preview


class ConfigManager:
    def __init__(self, root: Path, config: dict):
        self.file_path = str(root / "dumb_config.json")
        self.default_config_path = str(root / "defaults.json")
        self.config = copy.deepcopy(config)
        Path(self.default_config_path).write_text(json.dumps(config), encoding="utf-8")
        self.save_config()

    def find_key_for_process(self, process_name):
        for key, section in self.config.items():
            if not isinstance(section, dict):
                continue
            if section.get("process_name") == process_name:
                return key, None
            instances = section.get("instances")
            if isinstance(instances, dict):
                for instance_name, instance in instances.items():
                    if (
                        isinstance(instance, dict)
                        and instance.get("process_name") == process_name
                    ):
                        return key, instance_name
        return None, None

    def save_config(self):
        Path(self.file_path).write_text(json.dumps(self.config), encoding="utf-8")


@unittest.skipIf(os.name != "posix", "uses Linux mount identities and openat APIs")
class NavidromeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dumb-navidrome-recovery-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.data_root.mkdir()
        self.database_parent = self.data_root / "navidrome"
        self.database_parent.mkdir()
        self.database_path = self.database_parent / "navidrome.db"
        self.paths = [
            self.database_path,
            Path(f"{self.database_path}-wal"),
            Path(f"{self.database_path}-shm"),
            Path(f"{self.database_path}-journal"),
        ]
        self.contents = {}
        for path in self.paths:
            content = f"original:{path.name}\n".encode("utf-8")
            path.write_bytes(content)
            self.contents[path] = content

        service_root = self.root / "navidrome-service"
        config_dir = service_root / "config"
        data_dir = config_dir / "data"
        music_dir = self.root / "music"
        data_dir.mkdir(parents=True)
        music_dir.mkdir()
        self.config = {
            "data_root": str(self.data_root),
            "navidrome": {
                "enabled": True,
                "process_name": "Navidrome",
                "runtime_dir": str(service_root / "runtime"),
                "config_dir": str(config_dir),
                "data_dir": str(data_dir),
                "music_folder": str(music_dir),
                "port": 4533,
                "env": {"ND_DBPATH": str(self.database_path)},
            },
        }
        self.manager = ConfigManager(self.root, self.config)
        navidrome_settings.ensure_navidrome_password_key(config_dir, data_dir)

    def _create_crash_journal(self):
        preview = build_service_reset_preview(
            self.manager,
            "Navidrome",
            "remove",
            _include_private_target_metadata=True,
        )
        targets = [
            target
            for target in preview["file_targets"]
            if str(target.get("source", "")).startswith("navidrome_database")
        ]
        snapshot_dir, entries = service_reset._snapshot_navidrome_database_targets(
            targets, self.manager
        )
        self.assertEqual(len(self.paths), len(entries))
        # Model a process kill after the DB and WAL unlinks but before cleanup or
        # rollback. The durable prepared marker and all snapshots remain.
        service_reset._delete_navidrome_database_target(targets[0])
        service_reset._delete_navidrome_database_target(targets[1])
        return snapshot_dir

    def test_new_process_recovers_database_and_sidecars_before_child_environment(self):
        snapshot_dir = self._create_crash_journal()
        self.assertFalse(self.database_path.exists())
        self.assertFalse(self.paths[1].exists())
        restarted_manager = ConfigManager(self.root, self.config)

        with mock.patch("utils.config_loader.CONFIG_MANAGER", restarted_manager):
            child_env = navidrome_settings.navidrome_process_environment(
                {"CUSTOM": "1"}, self.config["navidrome"]["config_dir"]
            )

        self.assertEqual("1", child_env["CUSTOM"])
        self.assertIn("ND_PASSWORDENCRYPTIONKEY", child_env)
        for path, content in self.contents.items():
            self.assertEqual(content, path.read_bytes())
        self.assertFalse(Path(snapshot_dir).exists())
        recovery_root = self.root / service_reset._NAVIDROME_RECOVERY_DIRECTORY
        self.assertEqual([], list(recovery_root.iterdir()))

    def test_recovery_conflict_fails_closed_and_keeps_journal(self):
        conflict = b"new unrelated database\n"
        replacement = self.database_path.with_name("replacement.db")
        replacement.write_bytes(conflict)
        snapshot_dir = self._create_crash_journal()
        os.replace(replacement, self.database_path)
        restarted_manager = ConfigManager(self.root, self.config)

        with mock.patch("utils.config_loader.CONFIG_MANAGER", restarted_manager):
            with self.assertRaisesRegex(
                service_reset.ServiceResetError, "replaced during cleanup"
            ):
                navidrome_settings.navidrome_process_environment(
                    {}, self.config["navidrome"]["config_dir"]
                )

        self.assertEqual(conflict, self.database_path.read_bytes())
        self.assertTrue(Path(snapshot_dir).is_dir())
        self.assertTrue((Path(snapshot_dir) / "manifest.json").is_file())
        for path in self.paths[1:]:
            self.assertEqual(self.contents[path], path.read_bytes())


if __name__ == "__main__":
    unittest.main()
