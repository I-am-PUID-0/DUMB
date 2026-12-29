"""Real DUMB configuration writers on temporary fixtures, outside discovery stubs."""

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.support.managed_config_runtime import config_loader
from api.routers import config as editor
from utils import setup, traefik_setup
from utils.auth_config import AuthConfigManager
from utils.arr_postgres import apply_arr_postgres_config


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class ManagedWriters(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.owner = (os.geteuid(), os.getegid())
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)

    def test_controller_template_migration_backup_and_repeat_save(self):
        template = self.root / "template.json"
        template.write_text('{"enabled":false}')
        template.chmod(0o644)
        schema = self.root / "schema.json"
        schema.write_text('{"type":"object"}')
        live = self.root / "controller.json"
        backup = self.root / "controller.json.bak"
        with patch.object(config_loader, "DEFAULT_CONFIG_PATH", str(template)):
            settings = config_loader.ConfigManager(str(live), str(schema))
            self.assertEqual(mode(live), 0o600)
            live.write_text('{"enabled":true,"legacy":"preserved in backup"}')
            live.chmod(0o644)
            settings = config_loader.ConfigManager(str(live), str(schema))
            self.assertEqual(mode(backup), 0o600)
            self.assertEqual(
                json.loads(backup.read_text())["legacy"], "preserved in backup"
            )
            self.assertEqual(mode(live), 0o640)
            self.assertEqual(json.loads(live.read_text()), {"enabled": True})
            live.chmod(0o400)
            settings.save_config()
            settings.save_config()
            self.assertEqual(mode(live), 0o400)
            self.assertEqual(mode(template), 0o644)

    def test_arr_backup_never_uses_defaults_for_rejected_native_evidence(self):
        from utils.arr_postgres import (
            ArrConfigurationUnavailable,
            arr_postgres_database_names,
        )
        from utils.service_backup_postgres import (
            service_databases,
            _ServiceDatabaseInventory,
        )
        from tests.test_service_backup_postgres import configuration

        cfg = configuration()
        real = self.root / "actual.xml"
        real.write_text(
            "<Config><PostgresHost>127.0.0.1</PostgresHost><PostgresMainDb>custom-main</PostgresMainDb><PostgresLogDb>custom-log</PostgresLogDb></Config>"
        )
        selected = cfg["radarr"]["instances"]["Default"]
        selected.update(config_file=str(real), postgres_enabled=False)
        self.assertEqual(
            arr_postgres_database_names("radarr", "Default", selected),
            ("custom-main", "custom-log"),
        )
        original_open = os.open

        def vanish(name, flags, *args, **kwargs):
            if name == real.name:
                raise FileNotFoundError
            return original_open(name, flags, *args, **kwargs)

        with (
            patch.object(os, "open", side_effect=vanish),
            self.assertRaises(ArrConfigurationUnavailable),
        ):
            service_databases(cfg, "radarr", "Default")
        alias = self.root / "alias.xml"
        alias.symlink_to(real)
        competing = {
            "enabled": False,
            "process_name": "Other",
            "postgres_enabled": False,
            "config_file": str(alias),
        }
        for explicit in (True, False):
            selected.update(config_file=str(alias), postgres_enabled=explicit)
            with self.assertRaises(ArrConfigurationUnavailable):
                arr_postgres_database_names("radarr", "Default", selected)
            with self.assertRaises(ArrConfigurationUnavailable):
                service_databases(cfg, "radarr", "Default")
        selected.update(config_file=str(real), postgres_enabled=True)
        cfg["radarr"]["instances"]["Other"] = competing
        with self.assertRaises(ArrConfigurationUnavailable):
            service_databases(cfg, "radarr", "Default")
        with self.assertRaises(ArrConfigurationUnavailable):
            _ServiceDatabaseInventory(cfg).selected("radarr", "Default")

    def test_unchanged_altmount_postgres_configuration_is_private(self):
        from utils.service_postgres import apply_service_postgres_config

        config = self.root / "config.yaml"
        config.write_text("database: {}")
        profile = {"config_dir": str(self.root), "config_file": str(config)}

        def apply():
            return apply_service_postgres_config(
                "altmount", profile, {}, "example", enabled=True
            )

        self.assertTrue(apply())
        before = config.stat()
        for initial in (0o644, 0o660, 0o400):
            config.chmod(initial)
            self.assertFalse(apply())
            self.assertEqual(mode(config), initial & 0o600)
            self.assertTrue(os.path.samestat(config.stat(), before))
            self.assertEqual(config.stat().st_mtime_ns, before.st_mtime_ns)

    def test_auth_first_use_restrictive_save_and_failed_replacement(self):
        path = self.root / "auth" / "users.json"
        manager = AuthConfigManager(str(path))
        self.assertEqual(mode(path), 0o600)
        before = path.read_bytes()
        path.chmod(0o644)
        manager = AuthConfigManager(str(path))
        self.assertEqual(mode(path), 0o600)
        path.chmod(0o400)
        manager.save_config()
        self.assertEqual(mode(path), 0o400)
        with (
            patch("os.replace", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            manager.save_config()
        self.assertEqual(
            json.loads(path.read_bytes())["jwt_secret"],
            json.loads(before)["jwt_secret"],
        )
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_auth_override_does_not_chmod_an_independent_mount(self):
        from utils.managed_config_files import AuthenticationStorageError

        path = self.root / "auth" / "users.json"
        AuthConfigManager(str(path))
        before = path.read_bytes()
        path.chmod(0o644)

        def mount(fd):
            return int(os.path.samestat(os.fstat(fd), path.stat()))

        with (
            patch("utils.managed_config_files._mount_id", side_effect=mount),
            self.assertRaises(AuthenticationStorageError),
        ):
            AuthConfigManager(str(path))
        self.assertEqual(mode(path), 0o644)
        self.assertEqual(path.read_bytes(), before)

    def test_auth_directory_drift_rolls_back_and_blocks_monitor(self):
        from utils.managed_config_files import AuthenticationStorageError
        from utils.security_monitor import _auth_enabled

        path = self.root / "auth" / "users.json"
        with patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(path)):
            manager = AuthConfigManager()
            manager.enable_auth()
            before = path.read_bytes()
            self.assertTrue(_auth_enabled())
            path.parent.chmod(0o777)
            self.assertFalse(_auth_enabled())
            with self.assertRaises(AuthenticationStorageError):
                manager.disable_auth()
            with self.assertRaises(AuthenticationStorageError):
                AuthConfigManager()
            self.assertTrue(manager.is_auth_enabled())
            self.assertEqual(path.read_bytes(), before)

    def test_auth_file_mount_and_corrupt_state_cannot_disable_authentication(self):
        from utils.managed_config_files import AuthenticationStorageError

        path = self.root / "auth" / "users.json"
        manager = AuthConfigManager(str(path))
        manager.enable_auth()
        before = path.read_bytes()
        with (
            patch("utils.managed_config_files._mount_id", side_effect=[2, 1]),
            self.assertRaisesRegex(AuthenticationStorageError, "writable parent"),
        ):
            manager.disable_auth()
        self.assertTrue(manager.is_auth_enabled())
        self.assertEqual(path.read_bytes(), before)
        path.write_bytes(b"{")
        with self.assertRaises(AuthenticationStorageError):
            AuthConfigManager(str(path))
        self.assertEqual(path.read_bytes(), b"{")

    def test_traefik_static_dynamic_ui_and_unrelated_files(self):
        folder = self.root / "gateway"
        folder.mkdir()
        static = folder / "traefik.yml"
        custom = folder / "unmanaged.yml"
        custom.write_text("custom")
        custom.chmod(0o640)
        external = self.root / "elsewhere"
        external.write_text("retained")
        external.chmod(0o600)
        symlink = folder / "alias"
        symlink.symlink_to(external)
        settings = {
            "enabled": True,
            "config_file": str(static),
            "config_dir": str(folder),
            "services": {"example": {"url": "http://127.0.0.1:8080"}},
        }
        cfg = {"traefik": settings, "puid": self.owner[0], "pgid": self.owner[1]}
        manager = Mock(config=cfg)
        manager.get = cfg.get
        # Hosted unprivileged jobs need not have a writable /log mount.
        # Redirect only the unrelated log-directory prerequisite.
        makedirs = os.makedirs

        def isolated_makedirs(path, *args, **kwargs):
            return makedirs(
                self.root / "log" if path == "/log" else path, *args, **kwargs
            )

        with (
            patch.object(traefik_setup.os, "makedirs", side_effect=isolated_makedirs),
            patch.object(traefik_setup, "CONFIG_MANAGER", manager),
            patch.object(traefik_setup, "_traefik_version_matches", return_value=True),
            patch.object(traefik_setup, "ensure_traefik_binary"),
            patch.object(traefik_setup, "build_ui_services", return_value=[]),
        ):
            for repeat in (False, True):
                ok, error = traefik_setup.setup_traefik(Mock())
                self.assertTrue(ok, error)
                for file in (
                    static,
                    folder / "dynamic" / "dynamic_config.yml",
                    folder / "dynamic" / "services.yaml",
                ):
                    self.assertEqual(mode(file), 0o400 if repeat else 0o600)
                    self.assertEqual(
                        (file.stat().st_uid, file.stat().st_gid), self.owner
                    )
                    file.chmod(0o400)
        self.assertTrue(symlink.is_symlink())
        self.assertEqual(mode(custom), 0o640)
        self.assertEqual(mode(external), 0o600)
        self.assertEqual(external.read_text(), "retained")

    def test_arr_credentials_and_no_change_reconciliation(self):
        with (
            patch.object(setup, "user_id", self.owner[0]),
            patch.object(setup, "group_id", self.owner[1]),
        ):
            for name in ("lidarr", "sonarr", "radarr", "prowlarr"):
                with self.subTest(service=name):
                    path = self.root / name / "config.xml"
                    setup.ensure_arr_config(name, str(path), 7878, "INFO")
                    self.assertEqual(mode(path), 0o600)
                    path.chmod(0o644)
                    before = path.stat()
                    setup.ensure_arr_config(name, str(path), 7878, "INFO")
                    self.assertEqual(mode(path), 0o640)
                    self.assertTrue(os.path.samestat(before, path.stat()))
                    path.chmod(0o600)
                    setup.ensure_arr_config(name, str(path), 8999, "DEBUG")
                    apply_arr_postgres_config(
                        name,
                        "Default",
                        {"postgres_enabled": True},
                        str(path),
                        {"password": "fixture"},
                    )
                    self.assertIn("PostgresPassword", path.read_text())
                    self.assertEqual(mode(path), 0o600)
                    self.assertEqual(
                        (path.stat().st_uid, path.stat().st_gid), self.owner
                    )

    def test_bazarr_and_seerr_touch_only_expected_settings(self):
        bazarr = self.root / "config.yaml"
        bazarr.write_text("general:\n  port: 6767\n")
        bazarr.chmod(0o644)
        self.assertEqual(setup._sync_bazarr_port(str(bazarr), 6767), (False, None))
        self.assertEqual(mode(bazarr), 0o640)
        bazarr.chmod(0o600)
        self.assertEqual(setup._sync_bazarr_port(str(bazarr), 6780), (True, None))
        self.assertEqual(mode(bazarr), 0o600)
        app = self.root / "seerr"
        path = app / "config" / "settings.json"
        path.parent.mkdir(parents=True)
        (app / "package.json").write_text("{}")
        instance = {
            "enabled": True,
            "config_dir": str(app),
            "config_file": str(path),
            "port": 5055,
            "env": {"PORT": "5055", "NODE_ENV": "production"},
        }
        cfg = {
            "seerr": {"instances": {"Default": instance}},
            "puid": self.owner[0],
            "pgid": self.owner[1],
        }
        manager = Mock(config=cfg)
        manager.get = cfg.get
        with (
            patch.object(setup, "CONFIG_MANAGER", manager),
            patch.object(setup, "_chown_recursive_if_needed"),
            patch.object(setup, "apply_service_postgres_config", return_value=False),
        ):
            self.assertEqual(
                setup.setup_seerr(Mock(), configure_only=True), (True, None)
            )
            self.assertFalse(path.exists())
            path.write_text("untouched settings")
            path.chmod(0o666)
            self.assertEqual(
                setup.setup_seerr(Mock(), configure_only=True), (True, None)
            )
            self.assertEqual(path.read_text(), "untouched settings")
            self.assertEqual(mode(path), 0o660)
            instance["config_file"] = str(bazarr)
            bazarr.chmod(0o644)
            self.assertEqual(
                setup.setup_seerr(Mock(), configure_only=True), (True, None)
            )
            self.assertEqual(mode(bazarr), 0o644)

    def test_service_config_editor_formats(self):
        for name, fmt, body in (
            ("settings.json", "json", {"enabled": False}),
            ("settings.yaml", "yaml", {"enabled": False}),
            ("settings.ini", "ini", {"main": {"enabled": False}}),
            ("config.xml", "xml", {"Config": {"Port": 8080}}),
            ("config.py", "python", {"PORT": 8080}),
            ("rclone.config", "rclone", {"remote": {"type": "local"}}),
        ):
            with self.subTest(name=name):
                path = self.root / name
                path.write_text("<Config/>" if fmt == "xml" else "")
                path.chmod(0o644)
                editor.save_config_file(path, body, fmt)
                self.assertEqual(mode(path), 0o640)
                path.chmod(0o600)
                editor.save_config_file(path, body, fmt)
                self.assertEqual(mode(path), 0o600)
                self.assertTrue(path.read_text())
