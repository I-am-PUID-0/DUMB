"""Controller metadata reads and service-identity configuration validation."""

from contextlib import nullcontext
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import setup, versions
from utils.runtime_install_state import RuntimeInstallState


class NativeVersionIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config_path = self.root / "controller.json"
        self.configs = {}
        for service in ("zurg", "traefik"):
            directory = self.root / service
            directory.mkdir()
            (directory / service).write_text("untrusted legacy executable: never run")
            self.configs[service] = {
                "config_dir": str(directory),
                "command": [str(directory / service)],
            }
        manager = SimpleNamespace(
            file_path=self.config_path,
            get=lambda key, default=None: self.configs.get(key, default),
            get_instance=lambda _instance, key: self.configs.get(key),
        )
        self.enterContext(patch.object(versions, "CONFIG_MANAGER", manager))
        self.state = RuntimeInstallState(
            self.config_path, persistence_work=lambda: nullcontext()
        )
        self.reader = versions.Versions()

    def accepted(self, service):
        self.state.write(
            service,
            self.root / service / service,
            selector="latest",
            identity={
                "source_kind": "release",
                "version": "v1.2.3",
                "release_tag": "v1.2.3",
                "architecture": "linux-arm64",
            },
            compatibility={
                "system": "Linux",
                "machine": "fixture",
                "builder": "prebuilt-artifact-v1",
            },
        )

    def test_accepted_versions_are_read_without_executing_installed_programs(self):
        for service in self.configs:
            self.accepted(service)
            with (
                self.subTest(service=service),
                patch.object(versions.subprocess, "run") as execute,
            ):
                self.assertEqual(
                    ("v1.2.3", None), self.reader.version_check(service, key=service)
                )
                execute.assert_not_called()

    def test_safe_legacy_marker_is_read_but_unknown_legacy_is_not_executed(self):
        for service in self.configs:
            with (
                self.subTest(service=service),
                patch.object(versions.subprocess, "run") as execute,
            ):
                version, error = self.reader.version_check(service, key=service)
                self.assertIsNone(version)
                self.assertIn("unknown", error)
                marker = (
                    self.root
                    / service
                    / ("VERSION" if service == "traefik" else "version.txt")
                )
                marker.write_text("v0.9.3-final")
                self.assertEqual(
                    ("v0.9.3-final", None),
                    self.reader.version_check(service, key=service),
                )
                execute.assert_not_called()

    def test_bad_existing_controller_receipt_does_not_fall_back_to_legacy_hint(self):
        self.accepted("zurg")
        receipt = next((self.root / "runtime-installations").glob("zurg-*.json"))
        receipt.write_text("invalid retained receipt")
        (self.root / "zurg/version.txt").write_text("v9.9.9")
        with patch.object(versions.subprocess, "run") as execute:
            version, error = self.reader.version_check("zurg", key="zurg")
        self.assertIsNone(version)
        self.assertTrue(error)
        execute.assert_not_called()

    def test_symlinked_marker_is_unknown_without_reading_or_executing_it(self):
        protected = self.root / "private-source"
        protected.write_text("v99.99.99")
        (self.root / "zurg/version.txt").symlink_to(protected)
        with patch.object(versions.subprocess, "run") as execute:
            version, _error = self.reader.version_check("zurg", key="zurg")
        self.assertIsNone(version)
        execute.assert_not_called()


class AutheliaValidationIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.logs = self.root / "log"
        makedirs = os.makedirs

        def private_logs(path, *args, **kwargs):
            # Keep program/config creation real while isolating the one absolute
            # log directory that does not exist on unprivileged hosted runners.
            if os.fspath(path) == "/log":
                path = self.logs
            return makedirs(path, *args, **kwargs)

        self.enterContext(patch.object(setup.os, "makedirs", side_effect=private_logs))
        self.runtime = self.root / "program"
        self.runtime.mkdir()
        (self.runtime / "authelia").write_text("legacy service executable")
        self.data = self.root / "data"
        self.data.mkdir()
        self.config = {
            "enabled": True,
            "install_dir": str(self.runtime),
            "config_dir": str(self.data),
            "public_url": "https://auth.example.test",
            "cookie_domain": "example.test",
            "env": {},
        }
        self.manager = SimpleNamespace(
            get=lambda key, default=None: {
                "authelia": self.config,
                "postgres": {},
                "puid": 1000,
                "pgid": 1000,
            }.get(key, default),
            save_config=Mock(),
        )
        self.enterContext(patch.object(setup, "CONFIG_MANAGER", self.manager))
        for name in (
            "_ensure_traefik_enabled",
            "_ensure_postgres_enabled",
            "_ensure_postgres_database_config",
        ):
            self.enterContext(patch.object(setup, name, return_value=False))
        self.enterContext(
            patch.object(
                setup,
                "_initialize_postgres_databases_if_running",
                return_value=(True, None),
            )
        )
        self.enterContext(
            patch.object(
                setup,
                "render_authelia_configuration",
                return_value=str(self.data / "configuration.yml"),
            )
        )
        self.enterContext(patch.object(setup, "authelia_environment", return_value={}))
        self.enterContext(patch.object(setup.os, "geteuid", return_value=0))

    def test_validation_prepares_credentials_then_drops_uid_gid_and_groups(self):
        prepared = []

        def ownership(*args):
            prepared.append(args)
            return True, None

        def validate(_command, **kwargs):
            self.assertEqual([(str(self.data), 1000, 1000)], prepared)
            self.assertEqual(1000, kwargs["user"])
            self.assertEqual(1000, kwargs["group"])
            self.assertEqual([], kwargs["extra_groups"])
            self.assertEqual(str(self.data), kwargs["env"]["HOME"])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch.object(setup, "chown_recursive", side_effect=ownership),
            patch.object(setup.subprocess, "run", side_effect=validate) as execute,
        ):
            self.assertEqual(
                (True, None), setup.setup_authelia(object(), configure_only=True)
            )
        execute.assert_called_once()
        self.assertTrue(self.logs.is_dir())
        self.assertTrue(self.runtime.is_dir())
        self.assertTrue(self.data.is_dir())

    def test_failed_ownership_prevents_any_legacy_execution(self):
        with (
            patch.object(
                setup, "chown_recursive", return_value=(False, "ownership denied")
            ),
            patch.object(setup.subprocess, "run") as execute,
        ):
            success, error = setup.setup_authelia(object(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("ownership denied", error)
        execute.assert_not_called()

    def test_native_validation_errors_still_prefer_actionable_stdout(self):
        response = SimpleNamespace(
            returncode=1,
            stdout="Missing required storage setting",
            stderr="Generic usage",
        )
        with (
            patch.object(setup, "chown_recursive", return_value=(True, None)),
            patch.object(setup.subprocess, "run", return_value=response),
        ):
            success, error = setup.setup_authelia(object(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("Missing required storage setting", error)
        self.assertNotIn("Generic usage", error)

    def test_unprivileged_controller_cannot_silently_validate_as_another_identity(self):
        with (
            patch.object(setup.os, "geteuid", return_value=1001),
            patch.object(setup.os, "getegid", return_value=1001),
            patch.object(setup, "chown_recursive", return_value=(True, None)),
            patch.object(setup.subprocess, "run") as execute,
        ):
            success, error = setup.setup_authelia(object(), configure_only=True)
        self.assertFalse(success)
        self.assertIn("managed identity", error)
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
