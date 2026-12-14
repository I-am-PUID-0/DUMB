"""Plex package restoration uses private accepted targets, never cache claims."""

from contextlib import nullcontext
import ast
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import plex
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState

FIRST = "1.40.0.1000-aaaa1111"
SECOND = "1.41.0.2000-bbbb2222"


def package(version, **changes):
    return json.dumps(
        {
            "Package": "plexmediaserver",
            "Version": version,
            "Architecture": "arm64",
            "payload": "official",
            **changes,
        },
        sort_keys=True,
    ).encode()


class Response:
    def __init__(self, *, content=b"", status=200, headers=None):
        self.content, self.status_code = content, status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, **_):
        yield self.content


class PlexPackageCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        self.config_path = self.config_root / "dumb_config.json"
        self.config_path.write_text("{}")
        self.settings = {
            "plex": {"pinned_version": ""},
            "dumb": {"install_cache": {"enabled": True}},
        }
        self.config = SimpleNamespace(
            file_path=str(self.config_path),
            get=lambda key, default=None: self.settings.get(key, default),
        )
        self.runtime = self.root / "runtime"
        self.cache = InstallCache(self.root / "cache")
        self.state = RuntimeInstallState(
            self.config_path, persistence_work=lambda: nullcontext(), clock=lambda: 1000
        )
        self.latest = FIRST
        self.http_calls = []
        self.packages = {FIRST: package(FIRST), SECOND: package(SECOND)}
        self.offline = False
        self.native_version = None
        self.native_status = "installed"
        self.installed = []
        self.fail_install = False
        self.download_hook = None
        self.addCleanup(patch.stopall)
        patch.object(plex.platform, "machine", return_value="aarch64").start()
        patch.object(plex.platform, "system", return_value="Linux").start()
        patch.object(plex, "run_locked", side_effect=self.install).start()

    def http(self, url, **_):
        self.http_calls.append(url)
        if self.offline:
            raise OSError("offline fixture")
        if url.startswith("https://plex.tv/"):
            return Response(
                content=f'<MediaContainer><Release version="{self.latest}"><Package url="https://downloads.plex.tv/unused.deb" /></Release></MediaContainer>'.encode()
            )
        version = url.split("/plex-media-server-new/")[1].split("/", 1)[0]
        if self.download_hook:
            self.download_hook()
        return Response(content=self.packages[version])

    def runner(self, command, **_):
        if command[0] == "dpkg-query":
            return subprocess.CompletedProcess(
                command,
                0 if self.native_version else 1,
                stdout=f"{self.native_status}\t{self.native_version}\tarm64",
            )
        if command[:2] == ["dpkg", "--print-architecture"]:
            return subprocess.CompletedProcess(command, 0, stdout="arm64\n")
        if command[0] == "dpkg-deb":
            value = json.loads(Path(command[2]).read_bytes())
            output = "\n".join(
                f"{key}: {value[key]}" for key in ("Package", "Version", "Architecture")
            )
            return subprocess.CompletedProcess(command, 0, stdout=output)
        return subprocess.CompletedProcess(
            command,
            0 if self.native_version else 1,
            stdout="v" + str(self.native_version),
        )

    def create_runtime(self, version):
        self.runtime.mkdir(exist_ok=True)
        for name in ("Plex Media Server", "Plex SQLite"):
            path = self.runtime / name
            path.write_bytes(b"native fixture executable")
            path.chmod(0o755)
        self.native_version = version

    def install(self, command, **_):
        private = Path(command[-1])
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        self.assertEqual(private.parent.stat().st_mode & 0o777, 0o700)
        value = json.loads(private.read_bytes())
        self.installed.append((value, str(private)))
        if self.fail_install:
            self.create_runtime(value["Version"])
            self.native_status = "unpacked"
            raise subprocess.CalledProcessError(1, command)
        self.create_runtime(value["Version"])
        self.native_status = "installed"
        return subprocess.CompletedProcess(command, 0)

    def installer(self, **options):
        result = plex.PlexInstaller(
            config_manager=self.config,
            install_cache=self.cache,
            runtime_state=self.state,
            runtime_dir=self.runtime,
            runner=self.runner,
            http=SimpleNamespace(get=self.http),
            versions=Mock(),
            **options,
        )
        result.logger = Mock()
        return result

    def recreate(self):
        shutil.rmtree(self.runtime)
        self.native_version = None
        self.native_status = "installed"
        self.http_calls.clear()

    def receipt(self):
        return self.state.read("plex", str(self.runtime))

    def test_fresh_to_recreated_container_uses_accepted_package_offline(self):
        self.assertEqual(self.installer().ensure_installed(), (True, None))
        digest = hashlib.sha256(self.packages[FIRST]).hexdigest()
        self.assertEqual(self.receipt()["package_sha256"], digest)
        self.assertTrue(self.cache.lookup_content(digest))
        self.recreate()
        self.latest, self.offline = SECOND, True
        self.assertEqual(self.installer().ensure_installed(), (True, None))
        self.assertEqual(self.http_calls, [])
        self.assertEqual(self.native_version, FIRST)
        self.assertFalse(
            Path(self.installed[-1][1]).exists(),
            "Private package copy is cleaned after dpkg",
        )

    def test_existing_verified_installation_is_reused_without_network_or_dpkg(self):
        self.create_runtime(FIRST)
        self.offline = True
        self.assertEqual(self.installer().ensure_installed(), (True, None))
        self.assertEqual(self.installed, [])
        self.assertEqual(self.http_calls, [])
        self.assertEqual(self.receipt()["identity"]["version"], FIRST)
        self.assertIsNone(
            self.receipt()["package_sha256"],
            "An installed package does not prove the input DEB digest",
        )

    def test_empty_runtime_directory_does_not_count_as_installed(self):
        self.runtime.mkdir()
        self.assertIsNone(self.installer().installed_version())
        self.assertEqual(self.installer().ensure_installed(), (True, None))
        self.assertEqual(len(self.installed), 1)

    def test_unbound_self_consistent_cache_is_not_package_authority(self):
        untrusted = self.root / "preseed.deb"
        untrusted.write_bytes(
            package(FIRST, payload="not downloaded from the publisher")
        )
        digest = hashlib.sha256(untrusted.read_bytes()).hexdigest()
        self.cache.store_content_file(untrusted, digest)
        self.assertEqual(self.installer().ensure_installed(), (True, None))
        self.assertEqual(len(self.http_calls), 2)
        self.assertNotEqual(self.receipt()["package_sha256"], digest)
        self.assertEqual(self.installed[-1][0]["payload"], "official")

    def test_corrupt_cached_bytes_cannot_install_offline(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        cached = self.cache.lookup_content(accepted["package_sha256"])
        cached.write_bytes(package(FIRST, payload="corrupt"))
        self.recreate()
        self.offline = True
        self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(len(self.installed), 1)
        self.assertEqual(self.receipt(), accepted)

    def test_cache_prune_preserves_choice_and_rejects_changed_publisher_bytes(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        shutil.rmtree(self.cache.root)
        self.recreate()
        self.latest = SECOND
        self.packages[FIRST] = package(FIRST, payload="changed at the same URL")
        success, error = self.installer().ensure_installed()
        self.assertFalse(success)
        self.assertIn("bytes changed", error)
        self.assertEqual(self.receipt(), accepted)
        self.assertTrue(
            all("plex.tv/downloads/details" not in url for url in self.http_calls)
        )
        self.assertEqual(len(self.installed), 1)

    def test_explicit_update_can_accept_replacement_bytes_and_target(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        before = self.receipt()["package_sha256"]
        shutil.rmtree(self.cache.root)
        self.packages[FIRST] = package(FIRST, payload="explicitly reviewed replacement")
        self.assertTrue(self.installer().install_plex_media_server(version=FIRST)[0])
        self.assertNotEqual(before, self.receipt()["package_sha256"])
        self.latest = SECOND
        self.assertTrue(self.installer().install_plex_media_server()[0])
        self.assertEqual(self.receipt()["identity"]["version"], SECOND)

    def test_changed_exact_pin_is_honored_and_cannot_be_bypassed(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        self.settings["plex"]["pinned_version"] = SECOND
        self.assertTrue(self.installer().ensure_installed()[0])
        self.assertEqual(self.native_version, SECOND)
        count = len(self.installed)
        self.assertFalse(self.installer().install_plex_media_server(version=FIRST)[0])
        self.assertEqual(len(self.installed), count)

    def test_changed_selector_without_pin_does_not_choose_latest_on_recreation(self):
        self.settings["dumb"]["plex_token"] = "fixture-release-credential"
        self.assertTrue(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        self.recreate()
        del self.settings["dumb"]["plex_token"]
        self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.http_calls, [])
        self.assertEqual(self.receipt(), accepted)

    def test_dpkg_failure_retains_accepted_target_and_exact_retry(self):
        self.fail_install = True
        self.assertFalse(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        self.assertEqual(accepted["identity"]["version"], FIRST)
        self.assertIsNone(self.installer().installed_version())
        self.fail_install = False
        self.offline = True
        self.http_calls.clear()
        self.assertTrue(self.installer().ensure_installed()[0])
        self.assertEqual(self.http_calls, [])
        self.assertEqual(self.receipt()["identity"], accepted["identity"])

    def test_receipt_write_failure_prevents_package_install(self):
        with patch.object(
            self.state, "write", side_effect=OSError("private metadata unavailable")
        ):
            self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.installed, [])
        self.assertIsNone(self.receipt())

    def test_failed_receipt_replacement_preserves_old_target_and_native_package(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        self.settings["plex"]["pinned_version"] = SECOND
        with patch.object(
            self.state, "write", side_effect=OSError("metadata unavailable")
        ):
            self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.native_version, FIRST)
        self.assertEqual(self.receipt(), accepted)
        self.assertEqual(len(self.installed), 1)

    def test_conflicting_verified_native_version_is_not_automatically_downgraded(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        self.create_runtime(SECOND)
        self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.native_version, SECOND)
        self.assertEqual(self.receipt(), accepted)
        self.assertEqual(len(self.installed), 1)

    def test_unknown_partial_install_is_not_silently_overwritten(self):
        self.runtime.mkdir()
        (self.runtime / "partial").write_text("preserve")
        self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.http_calls, [])
        self.assertEqual((self.runtime / "partial").read_text(), "preserve")

    def test_wrong_package_version_or_architecture_is_refused_before_acceptance(self):
        for changes in (
            {"Architecture": "amd64"},
            {"Version": SECOND},
            {"Package": "not-plex"},
        ):
            self.packages[FIRST] = package(FIRST, **changes)
            self.assertFalse(self.installer().ensure_installed()[0])
            self.assertEqual(self.installed, [])
            self.assertIsNone(self.receipt())

    def test_source_change_during_download_prevents_install_and_receipt_replacement(
        self,
    ):
        self.download_hook = lambda: self.settings["plex"].update(pinned_version=SECOND)
        self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.installed, [])
        self.assertIsNone(self.receipt())

    def test_mutable_cache_lookup_cannot_change_the_package_used_by_dpkg(self):
        self.assertTrue(self.installer().ensure_installed()[0])
        accepted = self.receipt()
        self.recreate()
        self.offline = True
        original = self.cache.lookup_content

        def raced(digest):
            path = original(digest)
            path.write_bytes(package(FIRST, payload="changed after lookup"))
            return path

        with patch.object(self.cache, "lookup_content", side_effect=raced):
            self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(len(self.installed), 1)
        self.assertEqual(self.receipt(), accepted)

    def test_private_copy_is_rehashed_after_cache_publication_before_dpkg(self):
        real = self.cache.store_content_file

        def raced(source, digest):
            result = real(source, digest)
            Path(source).write_bytes(
                package(FIRST, payload="changed private candidate")
            )
            return result

        with patch.object(self.cache, "store_content_file", side_effect=raced):
            self.assertFalse(self.installer().ensure_installed()[0])
        self.assertEqual(self.installed, [])
        self.assertEqual(
            self.receipt()["package_sha256"],
            hashlib.sha256(self.packages[FIRST]).hexdigest(),
        )

    def test_receipts_and_new_diagnostics_do_not_contain_account_secrets(self):
        secret = "dummy-private-fixture-release-token"
        self.settings["dumb"]["plex_token"] = secret
        self.settings["plex"]["plex_claim"] = "private-fixture-claim"
        installer = self.installer()
        self.assertTrue(installer.ensure_installed()[0])
        serialized = json.dumps(self.receipt())
        self.assertNotIn(secret, serialized)
        self.assertNotIn("private-fixture-claim", serialized)
        self.assertNotIn("X-Plex-Token", serialized)
        self.assertNotIn(secret, repr(installer.logger.mock_calls))
        self.assertNotIn("?", self.receipt()["identity"]["package_url"])

    def test_invalid_versions_are_not_interpolated_into_package_paths(self):
        for version in (True, 1, "../other", "1.2.3\nsecret", "1.2.3?token=secret"):
            self.assertFalse(self.installer().install_plex_media_server(version)[0])
        self.assertEqual(self.http_calls, [])

    def setup_entry(self, installer):
        source = Path(__file__).parents[1] / "utils" / "setup.py"
        tree = ast.parse(source.read_text())
        method = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "setup_plex"
        )
        ownership = Mock(return_value=(True, None))
        namespace = {
            "CONFIG_MANAGER": self.config,
            "logger": Mock(),
            "os": plex.os,
            "PlexInstaller": Mock(return_value=installer),
            "_ensure_plex_config_ownership": ownership,
            "chown_recursive": Mock(return_value=(True, None)),
        }
        exec(  # noqa: S102
            compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"),
            namespace,
        )
        return namespace["setup_plex"], ownership

    def test_configuration_phase_cannot_install_an_unverified_package(self):
        self.settings["plex"]["enabled"] = True
        installer = Mock()
        installer.installed_version.return_value = None
        installer.normalize_version.return_value = None
        setup, ownership = self.setup_entry(installer)
        success, error = setup(configure_only=True)
        self.assertFalse(success)
        self.assertIn("not verified", error)
        installer.ensure_installed.assert_not_called()
        installer.install_plex_media_server.assert_not_called()
        ownership.assert_not_called()

    def test_verified_configuration_phase_preserves_existing_ownership_and_command(
        self,
    ):
        self.create_runtime(FIRST)
        application = self.root / "application-data"
        application.mkdir()
        self.settings["plex"].update(
            enabled=True,
            plex_media_server_dir=str(self.runtime),
            config_dir=str(application),
            config_file=str(application / "Preferences.xml"),
            dbrepair={"install_dir": str(self.root / "dbrepair")},
        )
        self.settings.update(puid=plex.os.geteuid(), pgid=plex.os.getegid())
        installer = Mock()
        installer.installed_version.return_value = FIRST
        installer.normalize_version.return_value = None
        installer.ensure_installed.return_value = (True, None)
        setup, ownership = self.setup_entry(installer)
        self.assertEqual(setup(configure_only=True), (True, None))
        installer.ensure_installed.assert_called_once_with(allow_install=False)
        installer.install_plex_media_server.assert_not_called()
        ownership.assert_called_once_with(
            str(application), plex.os.geteuid(), plex.os.getegid()
        )
        self.assertEqual(
            self.settings["plex"]["command"],
            ["/usr/lib/plexmediaserver/Plex Media Server"],
        )

    def test_startup_update_bootstrap_uses_native_probe_and_restores_accepted_target(
        self,
    ):
        source = Path(__file__).parents[1] / "utils" / "auto_update.py"
        tree = ast.parse(source.read_text())
        update_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Update"
        )
        method = next(
            node
            for node in update_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "update_check_plex"
        )
        installer = Mock()
        installer.installed_version.return_value = None
        installer.normalize_version.side_effect = lambda value: value or None
        installer.install_plex_media_server.return_value = (True, None)
        installer.check_for_update.side_effect = AssertionError(
            "An empty directory is not an installed package"
        )
        namespace = {
            "PlexInstaller": lambda **_: installer,
            "setup_project": lambda *_: (True, None),
            "os": SimpleNamespace(path=SimpleNamespace(exists=lambda _: True)),
        }
        exec(  # noqa: S102
            compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"),
            namespace,
        )
        updater = SimpleNamespace(
            logger=Mock(),
            process_handler=SimpleNamespace(process_names=set()),
            start_process=Mock(return_value=(True, None)),
        )
        success, _ = namespace["update_check_plex"](
            updater, "Plex Media Server", {}, "plex", None
        )
        self.assertTrue(success)
        installer.installed_version.assert_called_once_with()
        installer.install_plex_media_server.assert_called_once_with(
            version=None, restore_accepted=True
        )


if __name__ == "__main__":
    unittest.main()
