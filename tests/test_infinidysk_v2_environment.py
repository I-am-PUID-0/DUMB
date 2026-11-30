"""Native file-backed settings keep authority without exposing their contents."""

import copy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from utils.infinidysk_v2_environment import (
    _read_database_secret,
    native_database_environment_url,
    validate_native_environment,
)
from utils import infinidysk_v2_runtime as runtime


class NativeEnvironmentAuthorityTests(unittest.TestCase):
    def test_managed_settings_do_not_rewrite_or_merge_custom_sections(self):
        for name in (
            "INFINIDYSK__AUTH",
            "INFINIDYSK__MOUNT_FILE",
            "INFINIDYSK__WEBDAV",
            "INFINIDYSK__AUTH__API_KEY_FILE",
        ):
            with self.subTest(name=name):
                service = {
                    "frontend_port": 3000,
                    "backend_port": 3000,
                    "env": {name: "private-fixture-content"},
                }
                before = copy.deepcopy(service)
                with (
                    patch.object(
                        runtime,
                        "native_auth",
                        return_value={
                            "api_key": "fixture-controller-key",
                            "webdav_username": "admin",
                            "webdav_password": "fixture-webdav-key",
                        },
                    ),
                    self.assertRaises(ValueError) as error,
                ):
                    runtime.build_v2_environment(service)
                self.assertNotIn("private-fixture-content", str(error.exception))
                self.assertIn("individual INFINIDYSK__ fields", str(error.exception))
                self.assertEqual(service, before)

    def test_nonoverlapping_native_values_and_files_are_preserved(self):
        environment = {
            "INFINIDYSK__AUTH__API_KEY": "fixture-controller-key",
            "INFINIDYSK__AUTH__SESSION_KEY_FILE": "/run/secrets/session",
            "INFINIDYSK__SAB__API_KEY_FILE": "/run/secrets/sab",
            "INFINIDYSK__MOUNT__DIR": "/mnt/media",
            "INFINIDYSK__MOUNT__FUSE": "false",
        }
        self.assertIs(validate_native_environment(environment), environment)

    def test_case_aliases_and_parent_file_collisions_are_refused(self):
        for environment in (
            {
                "INFINIDYSK__AUTH__MODE": "required",
                "INFINIDYSK__auth__mode": "required",
            },
            {
                "INFINIDYSK__MOUNT_FILE": "/run/secrets/mount",
                "INFINIDYSK__MOUNT__DIR": "/mnt/media",
            },
        ):
            with self.subTest(environment=environment), self.assertRaises(ValueError):
                validate_native_environment(environment)


class NativeDatabaseFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.secret = self.directory / "database-url"
        self.url = "postgresql://fixture-user:fixture-secret@127.0.0.1/fixture-db"
        self.secret.write_text(self.url + "\r\n")
        self.secret.chmod(0o600)
        self.service = {"env": {"INFINIDYSK_DATABASE_URL_FILE": str(self.secret)}}
        manager = SimpleNamespace(
            get=lambda name: {"puid": os.getuid(), "pgid": os.getgid()}.get(name)
        )
        self.identity = patch("utils.config_loader.CONFIG_MANAGER", manager)
        self.identity.start()
        self.addCleanup(self.identity.stop)

    def test_file_selects_provider_for_health_ordering_without_saving_plaintext(self):
        before = copy.deepcopy(self.service)
        self.assertEqual(native_database_environment_url(self.service), self.url)
        self.assertEqual(
            runtime._selected_database_url(self.service, self.directory, {}), self.url
        )
        self.assertEqual(
            runtime.native_database_dependency_urls(
                {**self.service, "v2_data_dir": str(self.directory)}
            ),
            (self.url,),
        )
        self.assertEqual(self.service, before)

    def test_direct_and_file_never_choose_different_databases_silently(self):
        self.service["env"]["INFINIDYSK_DATABASE_URL"] = self.url
        with self.assertRaises(ValueError) as error:
            native_database_environment_url(self.service)
        self.assertIn("not both", str(error.exception))
        self.assertNotIn("fixture-secret", str(error.exception))

    def test_secret_volume_alias_works_without_changing_file_or_service(self):
        alias = self.directory / "mounted-secret"
        alias.symlink_to(self.secret)
        self.service["env"]["INFINIDYSK_DATABASE_URL_FILE"] = str(alias)
        before = self.secret.read_bytes(), self.secret.stat().st_mode
        self.assertEqual(native_database_environment_url(self.service), self.url)
        self.assertEqual((self.secret.read_bytes(), self.secret.stat().st_mode), before)

    def test_bad_secret_inputs_are_bounded_and_never_leak_values(self):
        for contents in (
            b"fixture-secret-not-a-url",
            b"\xfffixture-secret",
            b"x" * 65537,
        ):
            with self.subTest(size=len(contents)):
                self.secret.write_bytes(contents)
                with self.assertRaises(ValueError) as error:
                    native_database_environment_url(self.service)
                self.assertNotIn("fixture-secret", str(error.exception))
        self.secret.unlink()
        os.mkfifo(self.secret)
        with self.assertRaises(ValueError):
            native_database_environment_url(self.service)

    def test_controller_cannot_read_a_file_the_native_uid_cannot_read(self):
        self.directory.chmod(0o755)
        self.secret.chmod(0o600)
        foreign_uid = os.getuid() + 12345
        with self.assertRaises(ValueError):
            _read_database_secret(str(self.secret), foreign_uid, foreign_uid)
        self.secret.chmod(0o640)
        self.assertEqual(
            _read_database_secret(str(self.secret), foreign_uid, os.getgid()), self.url
        )


if __name__ == "__main__":
    unittest.main()
