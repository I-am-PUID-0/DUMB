import copy
import os
from pathlib import Path
import tempfile
import struct
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import psycopg2

from utils import silo_settings as settings
from utils import user_management
from types import SimpleNamespace


class SiloSettingsTests(unittest.TestCase):
    def test_native_backups_default_on_and_keep_explicit_operator_choice(self):
        self.assertEqual(
            settings.silo_launch_config(self.config)["env"]["SILO_BACKUP_ENABLED"],
            "true",
        )
        configured = {**self.config, "env": {"SILO_BACKUP_ENABLED": "false"}}
        self.assertEqual(
            settings.silo_launch_config(configured)["env"]["SILO_BACKUP_ENABLED"],
            "false",
        )

    def test_controller_severity_names_map_to_supported_native_levels(self):
        for configured, native in (
            ("WARNING", "warn"),
            ("CRITICAL", "error"),
            ("DEBUG", "debug"),
        ):
            with self.subTest(configured=configured):
                launch = settings.silo_launch_config(
                    {**self.config, "log_level": configured}
                )
                self.assertEqual(launch["env"]["SILO_LOG_LEVEL"], native)
        with self.assertRaises(settings.SiloConfigurationError):
            settings.silo_launch_config({**self.config, "log_level": "unsupported"})

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-silo-settings-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.native = self.root / "native" / "silo"
        self.cache = self.root / "cache"
        self.config = {
            "config_dir": str(self.state),
            "runtime_dir": str(self.root / "runtime"),
            "postgres_enabled": True,
            "port": 8070,
            "jellyfin_port": 8071,
            "audiobookshelf_port": 8072,
            "env": {},
        }
        self.controller = {
            "puid": os.geteuid(),
            "pgid": os.getegid(),
            "postgres": {
                "host": "127.0.0.1",
                "port": 5432,
                "user": "fixture-user",
                "password": "fixture-password",
            },
        }
        self.connection = Mock(server_version=160000)
        self.connection.__enter__ = Mock(return_value=self.connection)
        self.connection.__exit__ = Mock(return_value=False)
        self.cursor = Mock()
        self.cursor.__enter__ = Mock(return_value=self.cursor)
        self.cursor.__exit__ = Mock(return_value=False)
        self.connection.cursor.return_value = self.cursor
        self.cursor.fetchone.side_effect = lambda: next(self.rows)
        self.rows = iter([(True,), (False,)])
        self.connect = self.enterContext(
            patch.object(settings.psycopg2, "connect", return_value=self.connection)
        )
        self.enterContext(patch.object(settings, "NATIVE_STATE_ROOT", self.native))
        self.filesystem = self.enterContext(
            patch("utils.user_management._filesystem_type", return_value="ext4")
        )
        self.enterContext(
            patch.object(
                settings.shutil, "which", return_value="/usr/lib/jellyfin-ffmpeg/ffmpeg"
            )
        )
        launch = settings.silo_launch_config(self.config)
        launch["env"]["SILO_TRANSCODE_DIR"] = str(self.cache / "transcode")
        launch["env"]["SILO_DOWNLOAD_ARTIFACT_DIR"] = str(self.cache / "downloads")
        self.launch = launch
        original_launch = settings.silo_launch_config
        self.enterContext(
            patch.object(
                settings,
                "silo_launch_config",
                side_effect=lambda config: {
                    **original_launch(config),
                    "env": {
                        **original_launch(config)["env"],
                        "SILO_TRANSCODE_DIR": str(self.cache / "transcode"),
                        "SILO_DOWNLOAD_ARTIFACT_DIR": str(self.cache / "downloads"),
                    },
                },
            )
        )

    def _private(self, path, content):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o600)
        return path

    def test_first_setup_creates_private_original_key_and_native_alias(self):
        original = copy.deepcopy(self.config)
        launch = settings.prepare_silo_configuration(self.config, self.controller)
        self.assertEqual(original, self.config)
        key = self.state / ".secret_key"
        db = self.state / ".database_url"
        self.assertGreaterEqual(len(key.read_text().strip()), 32)
        self.assertEqual(0o600, key.stat().st_mode & 0o777)
        self.assertEqual(0o600, db.stat().st_mode & 0o777)
        self.assertEqual(str(key), launch["env"]["SECRET_KEY_FILE"])
        self.assertEqual(str(db), launch["env"]["DATABASE_URL_FILE"])
        self.assertNotIn("SECRET_KEY", launch["env"])
        self.assertNotIn("DATABASE_URL", launch["env"])
        self.assertEqual(self.state.resolve(), self.native.resolve())
        self.assertEqual("false", launch["env"]["POSTGRES_TUNE"])
        self.assertEqual("integrated", launch["env"]["MODE"])
        self.assertTrue((self.state / "userdb").is_dir())
        self.assertTrue((self.state / "compat").is_dir())
        self.assertTrue((self.cache / "transcode").is_dir())
        self.assertTrue((self.cache / "downloads").is_dir())

    def _mapped_prepare(self, *, default_acl=False, legacy=False):
        data_root = self.root / "data"
        data_root.mkdir()
        data_root.chmod(0o2775)
        acl = None
        if default_acl:
            data_root.chmod(0o755)
            acl = struct.pack("<I", 2) + b"".join(
                struct.pack("<HHI", tag, 7, 0xFFFFFFFF) for tag in (1, 4, 32)
            )
            try:
                os.setxattr(data_root, "system.posix_acl_default", acl)
            except OSError as error:
                self.skipTest(f"POSIX default ACL fixture unavailable: {error.errno}")
            old_umask = os.umask(0o022)
            try:
                (data_root / "ordinary-fixture").mkdir()
            finally:
                os.umask(old_umask)
            self.assertEqual(
                (data_root / "ordinary-fixture").stat().st_mode & 0o777, 0o777
            )
        if legacy:
            (data_root / "silo").mkdir()
            (data_root / "silo").chmod(0o777)
            if (
                (data_root / "silo").stat().st_uid,
                (data_root / "silo").stat().st_gid,
            ) != (self.controller["puid"], self.controller["pgid"]):
                os.chown(
                    data_root / "silo", self.controller["puid"], self.controller["pgid"]
                )
        alias = self.root / "silo"
        alias.mkdir()
        self.config["config_dir"] = str(alias)
        self.controller["data_root"] = str(data_root)
        before = (
            data_root.stat().st_uid,
            data_root.stat().st_gid,
            data_root.stat().st_mode,
        )
        manager = SimpleNamespace(
            get=lambda key, default=None: {
                "data_root": str(data_root),
                "infinidysk": {"runtime_generation": "2"},
            }.get(key, default),
            uses_legacy_infinidysk_identity=lambda: False,
        )
        migrate = user_management.migrate_and_symlink

        def mapped(original, target, **kwargs):
            if original == "/silo":
                return migrate(str(alias), target, **kwargs)

        with (
            patch.object(user_management, "config", manager),
            patch.object(user_management, "user_id", self.controller["puid"]),
            patch.object(user_management, "group_id", self.controller["pgid"]),
            patch.object(
                user_management,
                "is_mount",
                side_effect=lambda path: str(path) == str(data_root),
            ),
            patch.object(user_management, "_prepare_managed_cli_runtime"),
            patch.object(user_management, "cleanup_broken_symlinks"),
            patch.object(
                user_management, "_major_migration_recovery_pending", return_value=False
            ),
            patch.object(user_management, "migrate_and_symlink", side_effect=mapped),
            patch.object(settings, "MANAGED_STATE_ALIAS", alias),
        ):
            original_umask = os.umask(0o022 if default_acl else 0o002)
            try:
                user_management.migrate_symlinks()
            finally:
                os.umask(original_umask)
            self.assertTrue(alias.is_symlink())
            self.assertEqual(
                (data_root / "silo").stat().st_mode & 0o7777, 0o777 if legacy else 0o700
            )
            launch = settings.prepare_silo_configuration(self.config, self.controller)
        target = data_root / "silo"
        self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(
            before,
            (
                data_root.stat().st_uid,
                data_root.stat().st_gid,
                data_root.stat().st_mode,
            ),
        )
        self.assertEqual(alias.resolve(), target)
        self.assertEqual(target.resolve(), self.native.resolve())
        self.assertEqual((target / ".secret_key").stat().st_mode & 0o7777, 0o600)
        self.assertEqual(launch["env"]["SECRET_KEY_FILE"], str(alias / ".secret_key"))
        if acl is not None:
            self.assertEqual(os.getxattr(data_root, "system.posix_acl_default"), acl)
            self.assertEqual(os.getxattr(target, "system.posix_acl_default"), acl)
        return data_root, alias, target, launch

    def test_clean_managed_mapper_then_prepare_keeps_silo_private_under_shared_sgid_root(
        self,
    ):
        self._mapped_prepare()

    def test_basic_default_acl_does_not_make_clean_silo_state_or_key_shared(self):
        self._mapped_prepare(default_acl=True)

    def test_owned_empty_legacy_777_default_acl_leaf_is_hardened_without_acl_removal(
        self,
    ):
        self._mapped_prepare(default_acl=True, legacy=True)

    def test_empty_leaf_permission_repair_never_replaces_a_missing_existing_catalog_key(
        self,
    ):
        self.rows = iter([(True,), (True,)])
        with self.assertRaisesRegex(
            settings.SiloConfigurationError, "original SECRET_KEY"
        ):
            self._mapped_prepare(default_acl=True, legacy=True)
        target = self.root / "data" / "silo"
        self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
        self.assertFalse((target / ".secret_key").exists())

    def _managed_empty_leaf(self):
        data = self.root / "data"
        data.mkdir()
        leaf = data / "silo"
        leaf.mkdir()
        leaf.chmod(0o777)
        self.controller["data_root"] = str(data)
        self.config["config_dir"] = str(leaf)
        return leaf

    def test_populated_owned_state_is_not_automatically_hardened_or_reassigned(self):
        leaf = self._managed_empty_leaf()
        key = leaf / ".secret_key"
        key.write_text("original-" + "x" * 48)
        key.chmod(0o600)
        before = (key.read_bytes(), key.stat().st_uid, key.stat().st_gid)
        with self.assertRaisesRegex(
            settings.SiloConfigurationError, "not group or other writable"
        ):
            settings.prepare_silo_configuration(self.config, self.controller)
        self.assertEqual(leaf.stat().st_mode & 0o7777, 0o777)
        self.assertEqual(
            before, (key.read_bytes(), key.stat().st_uid, key.stat().st_gid)
        )
        self.connect.assert_not_called()

    def test_entry_inserted_during_empty_leaf_hardening_is_preserved_and_refused(self):
        leaf = self._managed_empty_leaf()
        chmod = os.fchmod
        inserted = leaf / ".secret_key"

        def race(descriptor, mode):
            chmod(descriptor, mode)
            inserted.write_text("preserved-original-key-" + "x" * 48)
            inserted.chmod(0o600)

        with patch.object(settings.os, "fchmod", side_effect=race):
            with self.assertRaisesRegex(
                settings.SiloConfigurationError, "became populated"
            ):
                settings.prepare_silo_configuration(self.config, self.controller)
        self.assertEqual(inserted.read_text(), "preserved-original-key-" + "x" * 48)
        self.assertEqual(leaf.stat().st_mode & 0o7777, 0o700)
        self.connect.assert_not_called()

    def test_nonlocal_or_unexpected_mounted_empty_leaf_is_not_repaired(self):
        leaf = self._managed_empty_leaf()
        self.filesystem.return_value = "nfs4"
        with patch.object(settings.os, "fchmod") as change:
            with self.assertRaisesRegex(
                settings.SiloConfigurationError, "local storage"
            ):
                settings.prepare_silo_configuration(self.config, self.controller)
        change.assert_not_called()
        self.filesystem.return_value = "ext4"
        with patch.object(settings, "_mount_id", side_effect=[1, 2]):
            with self.assertRaisesRegex(
                settings.SiloConfigurationError, "mounted state root"
            ):
                settings.prepare_silo_configuration(self.config, self.controller)
        self.assertEqual(leaf.stat().st_mode & 0o7777, 0o777)
        self.connect.assert_not_called()

    def test_unknown_access_acl_metadata_refuses_empty_leaf_repair(self):
        leaf = self._managed_empty_leaf()
        with patch.object(
            settings.os, "listxattr", return_value=["system.posix_acl_access"]
        ):
            with self.assertRaisesRegex(settings.SiloConfigurationError, "ACL"):
                settings.prepare_silo_configuration(self.config, self.controller)
        self.assertEqual(leaf.stat().st_mode & 0o7777, 0o777)
        self.connect.assert_not_called()

    @unittest.skipUnless(
        os.geteuid() == 0, "requires actual distinct managed service UID"
    )
    def test_root_controller_repairs_legacy_acl_leaf_and_service_can_read_original_key(
        self,
    ):
        self.root.chmod(0o711)
        self.controller.update(puid=1001, pgid=1001)
        _, alias, target, launch = self._mapped_prepare(default_acl=True, legacy=True)
        key = target / ".secret_key"
        before = key.read_bytes()
        self.assertEqual((target.stat().st_uid, target.stat().st_gid), (1001, 1001))
        self.assertEqual((key.stat().st_uid, key.stat().st_gid), (1001, 1001))
        read = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "from pathlib import Path; import sys; assert len(Path(sys.argv[1]).read_text().strip()) >= 32",
                str(alias / ".secret_key"),
            ],
            user=1001,
            group=1001,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(read.returncode, 0, read.stderr)
        self.rows = iter([(True,), (True,)])
        with patch.object(settings, "MANAGED_STATE_ALIAS", alias):
            settings.prepare_silo_configuration(
                {**self.config, "env": launch["env"]}, self.controller
            )
        self.assertEqual(key.read_bytes(), before)

    def test_next_start_preserves_key_and_refreshes_managed_db_file(self):
        first = settings.prepare_silo_configuration(self.config, self.controller)
        key = (self.state / ".secret_key").read_text()
        updated = {**self.config, "env": first["env"]}
        self.assertTrue(settings.silo_uses_managed_postgres(updated))
        controller = copy.deepcopy(self.controller)
        controller["postgres"]["port"] = 5433
        self.rows = iter([(True,), (True,)])
        second = settings.prepare_silo_configuration(updated, controller)
        self.assertEqual(key, (self.state / ".secret_key").read_text())
        self.assertIn(":5433/silo", (self.state / ".database_url").read_text())
        self.connect.assert_called_with(
            settings.silo_database_url(updated, controller), connect_timeout=5
        )
        self.assertEqual(
            first["env"]["SECRET_KEY_FILE"], second["env"]["SECRET_KEY_FILE"]
        )

    def test_health_reads_running_generated_target_until_explicit_launch_refresh(self):
        current = settings.prepare_silo_configuration(self.config, self.controller)
        running = {**self.config, "env": current["env"]}
        previous = (self.state / ".database_url").read_text().strip()
        changed = copy.deepcopy(self.controller)
        changed["postgres"]["port"] = 5544
        self.assertEqual(previous, settings.silo_database_url(running, changed))
        refreshed = settings.silo_database_url(
            running, changed, regenerate_managed=True
        )
        self.assertIn(":5544/silo", refreshed)
        self.assertEqual(previous, (self.state / ".database_url").read_text().strip())

    def test_existing_catalog_with_missing_original_key_refuses_without_new_alias(self):
        self.rows = iter([(True,), (True,)])
        with self.assertRaisesRegex(
            settings.SiloConfigurationError, "original SECRET_KEY"
        ):
            settings.prepare_silo_configuration(self.config, self.controller)
        self.assertFalse(self.native.exists())
        self.assertFalse((self.state / ".secret_key").exists())

    def test_existing_original_key_is_preserved_and_cannot_be_replaced_by_override(
        self,
    ):
        original = "a" * 48
        key = self._private(self.state / ".secret_key", original + "\n")
        self.rows = iter([(True,), (True,)])
        with self.assertRaisesRegex(
            settings.SiloConfigurationError, "differs from its preserved original"
        ):
            settings.prepare_silo_configuration(
                {**self.config, "env": {"SECRET_KEY": "b" * 48}}, self.controller
            )
        self.assertEqual(original + "\n", key.read_text())
        self.assertFalse(self.native.exists())

    def test_external_url_and_secret_file_are_used_without_managed_db_changes(self):
        url = "postgresql://fixture:encoded%40password@database.example:5544/catalog?sslmode=require"
        key = self._private(
            self.root / "external-key", "external-original-key-" + "x" * 40
        )
        config = {
            **self.config,
            "env": {"DATABASE_URL": url, "SECRET_KEY_FILE": str(key)},
        }
        self.rows = iter([(True,), (True,)])
        launch = settings.prepare_silo_configuration(config, self.controller)
        self.connect.assert_called_once_with(url, connect_timeout=5)
        self.assertEqual(url, launch["env"]["DATABASE_URL"])
        self.assertEqual(str(key), launch["env"]["SECRET_KEY_FILE"])
        self.assertFalse((self.state / ".database_url").exists())
        statements = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertNotIn("CREATE EXTENSION IF NOT EXISTS vector", statements)

    def test_external_database_url_file_remains_exact_and_private(self):
        url = "postgresql://fixture:encoded%23password@database.example:5544/catalog?sslmode=verify-full"
        db = self._private(self.root / "external-db", url + "\n")
        config = {
            **self.config,
            "postgres_enabled": False,
            "env": {"DATABASE_URL_FILE": str(db), "SECRET_KEY": "original-" + "x" * 48},
        }
        self.rows = iter([(True,), (True,)])
        launch = settings.prepare_silo_configuration(config, self.controller)
        self.connect.assert_called_once_with(url, connect_timeout=5)
        self.assertEqual(url + "\n", db.read_text())
        self.assertEqual(str(db), launch["env"]["DATABASE_URL_FILE"])
        self.assertNotIn("DATABASE_URL", launch["env"])

    def test_conflicting_native_alias_is_preserved_before_new_state_is_created(self):
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "original").write_text("preserve")
        self.native.parent.mkdir()
        self.native.symlink_to(unrelated, target_is_directory=True)
        with self.assertRaisesRegex(
            settings.SiloConfigurationError, "preserve and migrate"
        ):
            settings.prepare_silo_configuration(self.config, self.controller)
        self.assertFalse(self.state.exists())
        self.assertEqual(unrelated.resolve(), self.native.resolve())
        self.assertEqual("preserve", (unrelated / "original").read_text())
        self.connect.assert_not_called()

    def test_child_symlinks_are_rejected_without_changing_their_targets(self):
        self.state.mkdir()
        unrelated = self.root / "outside"
        unrelated.mkdir()
        (self.state / "artwork").symlink_to(unrelated, target_is_directory=True)
        with self.assertRaisesRegex(settings.SiloConfigurationError, "symbolic links"):
            settings.prepare_silo_configuration(self.config, self.controller)
        self.assertEqual([], list(unrelated.iterdir()))
        self.assertFalse(self.native.exists())

    def test_swapped_leaf_cannot_redirect_descriptor_chown(self):
        parent = self.root / "pinned-parent"
        parent.mkdir()
        leaf = parent / "plugins"
        leaf.mkdir()
        original_inode = leaf.stat().st_ino
        detached = parent / "original-directory"
        outside = self.root / "unrelated"
        outside.mkdir()
        outside_owner = (outside.stat().st_uid, outside.stat().st_gid)
        actual_open = os.open
        changed_inodes = []

        def swap_after_open(path, flags, **kwargs):
            descriptor = actual_open(path, flags, **kwargs)
            if path == "plugins" and kwargs.get("dir_fd") is not None:
                self.assertTrue(flags & os.O_NOFOLLOW)
                leaf.rename(detached)
                leaf.symlink_to(outside, target_is_directory=True)
            return descriptor

        def record_chown(descriptor, uid, gid):
            del uid, gid
            changed_inodes.append(os.fstat(descriptor).st_ino)

        with (
            patch.object(settings.os, "open", side_effect=swap_after_open),
            patch.object(settings.os, "fchown", side_effect=record_chown),
            patch.object(settings.os, "chown") as path_chown,
        ):
            settings._private_directory(leaf, (os.geteuid(), os.getegid() + 1))
        self.assertEqual([original_inode], changed_inodes)
        self.assertEqual(outside_owner, (outside.stat().st_uid, outside.stat().st_gid))
        path_chown.assert_not_called()

    def test_declared_data_root_alias_keeps_its_target_and_blocks_nested_links(self):
        data_root = self.root / "data-root"
        target = data_root / "silo"
        target.mkdir(parents=True)
        alias = self.root / "declared-silo-alias"
        alias.symlink_to(target, target_is_directory=True)
        controller = {**self.controller, "data_root": str(data_root)}
        config = {**self.config, "config_dir": str(alias)}
        with patch.object(settings, "MANAGED_STATE_ALIAS", alias):
            launch = settings.prepare_silo_configuration(config, controller)
        self.assertEqual(str(alias), launch["config_dir"])
        self.assertEqual(target, self.native.resolve())
        self.assertTrue(alias.is_symlink())
        outside = self.root / "outside-state"
        outside.mkdir()
        target.rename(data_root / "preserved-state")
        target.symlink_to(outside, target_is_directory=True)
        with (
            patch.object(settings, "MANAGED_STATE_ALIAS", alias),
            patch.object(settings.os, "fchown") as chown,
        ):
            with self.assertRaises(OSError):
                settings.prepare_silo_configuration(config, controller)
        chown.assert_not_called()
        self.assertEqual([], list(outside.iterdir()))

    def test_network_state_and_invalid_db_prerequisites_fail_without_alias_or_key(self):
        for filesystem in ("nfs4", "cifs", "fuse.rclone", "fuse.sshfs", "9p", None):
            self.filesystem.return_value = filesystem
            with (
                self.subTest(filesystem=filesystem),
                self.assertRaisesRegex(
                    settings.SiloConfigurationError, "local storage"
                ),
            ):
                settings.prepare_silo_configuration(self.config, self.controller)
        self.connect.assert_not_called()
        self.assertFalse(self.native.exists())
        self.filesystem.return_value = "ext4"
        self.connection.server_version = 150000
        with self.assertRaisesRegex(settings.SiloConfigurationError, "PostgreSQL 16"):
            settings.prepare_silo_configuration(self.config, self.controller)
        self.assertFalse((self.state / ".secret_key").exists())
        self.assertFalse(self.native.exists())

    def test_external_missing_vector_is_not_installed_implicitly(self):
        self.rows = iter([(False,)])
        with self.assertRaisesRegex(
            settings.SiloConfigurationError, "requires the pgvector"
        ):
            settings.prepare_silo_configuration(
                {
                    **self.config,
                    "env": {
                        "DATABASE_URL": "postgresql://fixture@database.example/catalog"
                    },
                },
                self.controller,
            )
        self.assertFalse(
            any(
                "CREATE EXTENSION" in call.args[0]
                for call in self.cursor.execute.call_args_list
            )
        )

    def test_connection_errors_do_not_echo_the_database_secret(self):
        self.connect.side_effect = psycopg2.OperationalError("fixture-password")
        with self.assertRaises(settings.SiloConfigurationError) as caught:
            settings.prepare_silo_configuration(self.config, self.controller)
        self.assertNotIn("fixture-password", str(caught.exception))
        self.assertFalse(self.native.exists())

    def test_ports_and_state_boundaries_are_validated(self):
        for config in (
            {**self.config, "port": True},
            {**self.config, "port": 0},
            {**self.config, "port": 65536},
            {**self.config, "port": 8071},
            {**self.config, "runtime_dir": str(self.state / "runtime")},
            {**self.config, "config_dir": "/config"},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(settings.SiloConfigurationError),
            ):
                settings.silo_launch_config(config)

    def test_url_requires_one_valid_postgresql_target(self):
        for env in (
            {"DATABASE_URL": "postgresql://fixture@database.example:bad/catalog"},
            {"DATABASE_URL": "postgresql://fixture@database.example:70000/catalog"},
            {"DATABASE_URL": "postgresql://fixture@database.example/catalog#fragment"},
            {"DATABASE_URL": "http://database.example/catalog"},
            {"DATABASE_URL": "postgresql://database.example/"},
            {
                "DATABASE_URL": "postgresql://fixture@database.example/catalog",
                "DATABASE_URL_FILE": "/unused",
            },
        ):
            with (
                self.subTest(env=env),
                self.assertRaises(settings.SiloConfigurationError),
            ):
                settings.silo_database_url({**self.config, "env": env}, self.controller)


class SiloFFmpegSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-silo-ffmpeg-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.system = self.root / "system"
        self.bundle = self.root / "jellyfin-ffmpeg"
        self.system.mkdir()
        self.bundle.mkdir()
        self.enterContext(
            patch.object(settings, "JELLYFIN_FFMPEG_DIR", str(self.bundle), create=True)
        )
        self.enterContext(
            patch.dict(os.environ, {"PATH": str(self.system), "SILO_FFMPEG_PATH": ""})
        )
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "state"),
            "env": {},
        }

    @staticmethod
    def _executable(directory, name="ffmpeg"):
        executable = directory / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        return str(executable)

    def test_packaged_ffmpeg_precedes_system_without_enabling_jellyfin(self):
        self._executable(self.system)
        packaged = self._executable(self.bundle)
        self._executable(self.bundle, "ffprobe")
        launch = settings.silo_launch_config(self.config)
        self.assertEqual(packaged, launch["env"]["SILO_FFMPEG_PATH"])
        self.assertNotIn("LIBVA_DRIVER_NAME", launch["env"])
        self.assertNotIn("LIBVA_DRIVERS_PATH", launch["env"])
        self.assertEqual({}, self.config["env"])

    def test_newly_available_bundle_replaces_automatic_system_fallback(self):
        system = self._executable(self.system)
        self.assertEqual(
            system, settings.silo_launch_config(self.config)["env"]["SILO_FFMPEG_PATH"]
        )
        packaged = self._executable(self.bundle)
        self.assertEqual(
            packaged,
            settings.silo_launch_config(self.config)["env"]["SILO_FFMPEG_PATH"],
        )
        self.assertNotIn("SILO_FFMPEG_PATH", self.config["env"])

    def test_explicit_override_does_not_require_a_default_ffmpeg(self):
        custom = self.root / "custom"
        custom.mkdir()
        override = self._executable(custom)
        self.config["env"] = {
            "SILO_FFMPEG_PATH": override,
            "LIBVA_DRIVER_NAME": "operator-driver",
            "LIBVA_DRIVERS_PATH": "/operator/driver-directory",
        }
        launch = settings.silo_launch_config(self.config)
        for key, value in self.config["env"].items():
            self.assertEqual(value, launch["env"][key])

    def test_explicit_missing_override_is_not_silently_replaced(self):
        self._executable(self.bundle)
        override = str(self.root / "operator-missing-ffmpeg")
        self.config["env"]["SILO_FFMPEG_PATH"] = override
        self.assertEqual(
            override,
            settings.silo_launch_config(self.config)["env"]["SILO_FFMPEG_PATH"],
        )

    def test_native_environment_override_needs_no_default_and_is_not_saved(self):
        custom = self.root / "custom"
        custom.mkdir()
        inherited = self._executable(custom)
        with patch.dict(os.environ, {"SILO_FFMPEG_PATH": inherited}):
            self.assertEqual(
                inherited,
                settings.silo_launch_config(self.config)["env"]["SILO_FFMPEG_PATH"],
            )
        self.assertNotIn("SILO_FFMPEG_PATH", self.config["env"])

    def test_configured_choice_precedes_native_environment_and_packaged_default(self):
        packaged = self._executable(self.bundle)
        configured = str(self.root / "configured-ffmpeg")
        self.config["env"]["SILO_FFMPEG_PATH"] = configured
        with patch.dict(os.environ, {"SILO_FFMPEG_PATH": packaged}):
            self.assertEqual(
                configured,
                settings.silo_launch_config(self.config)["env"]["SILO_FFMPEG_PATH"],
            )

    def test_empty_override_uses_software_fallback_and_missing_default_refuses(self):
        self.config["env"]["SILO_FFMPEG_PATH"] = ""
        with self.assertRaisesRegex(settings.SiloConfigurationError, "requires FFmpeg"):
            settings.silo_launch_config(self.config)
        system = self._executable(self.system)
        self.assertEqual(
            system, settings.silo_launch_config(self.config)["env"]["SILO_FFMPEG_PATH"]
        )


if __name__ == "__main__":
    unittest.main()
