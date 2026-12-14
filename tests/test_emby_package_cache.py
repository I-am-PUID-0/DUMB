import copy
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils.emby import EmbyInstaller


class Config:
    def __init__(self):
        self.values = {
            "emby": {"repo_owner": "MediaBrowser", "repo_name": "Emby.Releases"},
            "dumb": {"install_cache": {"enabled": True}},
        }

    def get(self, key):
        return self.values.get(key)


class State:
    def __init__(self):
        self.value = None
        self.fail = False

    def read(self, *_):
        return copy.deepcopy(self.value)

    def write(self, service, runtime_dir, **record):
        if self.fail:
            raise OSError("private receipt unavailable")
        self.value = copy.deepcopy(record)


class Cache:
    def __init__(self, root):
        self.root = root

    def lookup_content(self, digest):
        path = self.root / digest
        return path if path.is_file() else None

    def store_content_file(self, source, digest):
        (self.root / digest).write_bytes(Path(source).read_bytes())


class Response:
    status_code = 200
    headers = {}

    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, **_):
        yield self.data


class EmbyPackageCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = Config()
        self.state = State()
        cache = self.root / "cache"
        cache.mkdir()
        self.cache = Cache(cache)
        self.runtime = self.root / "root/opt/emby-server"
        self.runtime.parent.mkdir(parents=True)
        self.http = Mock()
        self.downloader = Mock()
        self.downloader.get_headers.return_value = {}
        self.downloader.get_latest_release.return_value = ("4.10.3.0", None)
        self.payload = self.package("4.10.3.0")
        self.http.get.side_effect = lambda *_a, **_k: Response(self.payload)
        self.installer = EmbyInstaller(
            config_manager=self.config,
            runtime_state=self.state,
            install_cache=self.cache,
            runtime_dir=str(self.runtime),
            extraction_root=str(self.root / "root"),
            http=self.http,
            downloader=self.downloader,
        )

    def package(self, version, architecture=None, extra=None):
        source = self.root / ("package-" + version)
        source.mkdir(exist_ok=True)
        control = source / "DEBIAN"
        control.mkdir(exist_ok=True)
        architecture = (
            architecture
            or subprocess.check_output(
                ["dpkg", "--print-architecture"], text=True
            ).strip()
        )
        (control / "control").write_text(
            f"Package: emby-server\nVersion: {version}\nArchitecture: {architecture}\nMaintainer: Example <example@example.invalid>\nDescription: Test package\n"
        )
        runtime = source / "opt/emby-server"
        for relative in (
            "bin/emby-server",
            "bin/emby-ffdetect",
            "bin/emby-ffmpeg",
            "bin/ffprobe",
            "system/EmbyServer.dll",
            "system/dashboard-ui/index.html",
            "lib/private-runtime.so",
        ):
            path = runtime / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "#!/bin/sh\nexit 0\n" if relative.startswith("bin/") else version
            )
            path.chmod(0o755 if relative.startswith("bin/") else 0o644)
        if extra:
            path = source / extra
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("unexpected")
        package = self.root / (version + ".deb")
        subprocess.run(
            ["dpkg-deb", "--build", "--root-owner-group", str(source), str(package)],
            check=True,
            capture_output=True,
        )
        return package.read_bytes()

    def install(self):
        result = self.installer.ensure_installed()
        self.assertEqual(result, (True, None))
        return copy.deepcopy(self.state.value)

    def recreate(self):
        import shutil

        shutil.rmtree(self.runtime)
        self.http.get.side_effect = AssertionError("network forbidden")
        self.downloader.get_latest_release.side_effect = AssertionError(
            "latest forbidden"
        )

    def test_fresh_then_recreated_offline_exact_complete_package(self):
        accepted = self.install()
        self.assertEqual(self.installer.last_status, "downloaded")
        self.recreate()
        self.assertEqual(self.installer.ensure_installed(), (True, None))
        self.assertEqual(self.installer.last_status, "restored")
        self.assertEqual(self.installer.installed_version(), "4.10.3.0")
        self.assertEqual(self.state.value, accepted)
        self.assertTrue((self.runtime / "lib/private-runtime.so").is_file())
        self.assertEqual(self.http.get.call_count, 1)

    def test_healthy_reuse_does_not_resolve_latest_or_download(self):
        self.install()
        self.http.get.side_effect = AssertionError("network forbidden")
        self.downloader.get_latest_release.side_effect = AssertionError(
            "latest forbidden"
        )
        self.assertEqual(self.installer.ensure_installed(), (True, None))
        self.assertEqual(self.installer.last_status, "reused")

    def test_empty_mounted_directory_is_not_an_installation(self):
        self.runtime.mkdir()
        self.install()
        self.assertIsNotNone(self.installer.installed_version())

    def test_configure_only_never_downloads_or_extracts(self):
        self.runtime.mkdir()
        self.assertFalse(self.installer.ensure_installed(allow_install=False)[0])
        self.http.get.assert_not_called()
        self.downloader.get_latest_release.assert_not_called()

    def test_unbound_self_consistent_cache_is_not_first_install_authority(self):
        digest = hashlib.sha256(self.payload).hexdigest()
        (self.cache.root / digest).write_bytes(self.payload)
        self.install()
        self.http.get.assert_called_once()

    def test_corrupt_cache_reacquires_only_accepted_target(self):
        accepted = self.install()
        self.recreate()
        (self.cache.root / accepted["package_sha256"]).write_bytes(b"bad")
        self.http.get.side_effect = lambda *_a, **_k: Response(self.payload)
        self.assertTrue(self.installer.ensure_installed()[0])
        self.assertIn("4.10.3.0", self.http.get.call_args.args[0])

    def test_pruned_cache_does_not_lose_exact_version(self):
        accepted = self.install()
        (self.cache.root / accepted["package_sha256"]).unlink()
        self.recreate()
        self.http.get.side_effect = lambda *_a, **_k: Response(self.payload)
        self.assertTrue(self.installer.ensure_installed()[0])
        self.assertIn("4.10.3.0", self.http.get.call_args.args[0])

    def test_changed_bytes_on_accepted_version_hold(self):
        accepted = self.install()
        (self.cache.root / accepted["package_sha256"]).unlink()
        self.recreate()
        self.http.get.side_effect = lambda *_a, **_k: Response(
            self.payload + b"changed"
        )
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value, accepted)
        self.assertFalse(self.runtime.exists())

    def test_new_configured_pin_can_select_new_exact_release(self):
        self.install()
        self.config.values["emby"].update(
            release_version_enabled=True, release_version="4.10.4.0"
        )
        self.payload = self.package("4.10.4.0")
        self.assertTrue(self.installer.ensure_installed()[0])
        self.assertEqual(self.installer.installed_version(), "4.10.4.0")
        self.assertEqual(self.downloader.get_latest_release.call_count, 1)

    def test_explicit_update_keeps_real_selector(self):
        self.install()
        selector = self.state.value["selector"]
        self.payload = self.package("4.10.4.0")
        self.assertTrue(self.installer.install_emby_server("4.10.4.0")[0])
        self.assertEqual(self.state.value["selector"], selector)
        self.assertEqual(self.state.value["identity"]["version"], "4.10.4.0")

    def test_changed_repository_does_not_relabel_healthy_old_program(self):
        accepted = self.install()
        self.config.values["emby"]["repo_owner"] = "Example"
        self.http.get.reset_mock()
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value, accepted)
        self.http.get.assert_not_called()

    def test_raw_release_tag_is_preserved_while_package_version_is_normalized(self):
        self.downloader.get_latest_release.return_value = ("v4.10.3.0", None)
        self.install()
        self.assertEqual(self.state.value["identity"]["version"], "4.10.3.0")
        self.assertIn(
            "/download/v4.10.3.0/emby-server-deb_4.10.3.0_",
            self.http.get.call_args.args[0],
        )

    def test_v_prefixed_explicit_pin_does_not_trigger_latest_resolution(self):
        self.config.values["emby"].update(
            release_version_enabled=True, release_version="v4.10.3.0"
        )
        self.install()
        self.downloader.get_latest_release.assert_not_called()
        self.assertIn(
            "/download/v4.10.3.0/", self.state.value["identity"]["package_url"]
        )

    def test_unknown_partial_runtime_does_not_choose_latest(self):
        self.runtime.mkdir()
        (self.runtime / "partial").write_text("not complete")
        self.assertFalse(self.installer.ensure_installed()[0])
        self.http.get.assert_not_called()
        self.downloader.get_latest_release.assert_not_called()

    def test_state_failure_prevents_program_mutation(self):
        self.state.fail = True
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertFalse(self.runtime.exists())

    def test_extraction_failure_retains_accepted_target_and_not_health(self):
        original = self.installer.run

        def fail_final(command, **kwargs):
            if command[:2] == ["dpkg-deb", "-x"] and command[-1] == str(
                self.root / "root"
            ):
                raise subprocess.CalledProcessError(1, "dpkg-deb")
            return original(command, **kwargs)

        self.installer.run = fail_final
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value["identity"]["version"], "4.10.3.0")
        self.assertIsNone(self.installer.installed_version())

    def test_whole_program_manifest_detects_missing_bundled_library(self):
        self.install()
        (self.runtime / "lib/private-runtime.so").unlink()
        self.assertIsNone(self.installer.installed_version())

    def test_partial_newer_trusted_assembly_holds_before_older_restore(self):
        accepted = self.install()
        (self.runtime / "lib/private-runtime.so").unlink()
        self.http.get.reset_mock()
        with patch("utils.emby._assembly_version", return_value="4.10.4.0"):
            result = self.installer.ensure_installed()
        self.assertFalse(result[0])
        self.assertIn("newer", result[1])
        self.http.get.assert_not_called()
        self.assertEqual(self.state.value, accepted)

    def test_explicit_configured_pin_retains_operator_target_semantics(self):
        self.install()
        (self.runtime / "lib/private-runtime.so").unlink()
        self.config.values["emby"].update(
            release_version_enabled=True, release_version="4.10.3.0"
        )
        with patch("utils.emby._assembly_version", return_value="4.10.4.0"):
            self.assertTrue(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value["identity"]["version"], "4.10.3.0")

    def test_wrong_architecture_is_not_accepted(self):
        self.payload = self.package("4.10.3.0", architecture="all")
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertIsNone(self.state.value)

    def test_package_cannot_write_appdata(self):
        self.payload = self.package("4.10.3.0", extra="data/emby/library.db")
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertFalse((self.root / "root/data").exists())

    def test_receipt_never_contains_account_secrets_or_appdata(self):
        self.config.values["emby"]["api_key"] = "DO-NOT-PERSIST-SECRET"
        self.config.values["dumb"]["github_token"] = "OTHER-SECRET"
        self.downloader.get_headers.return_value = {
            "Authorization": "Bearer OTHER-SECRET"
        }
        self.install()
        self.assertEqual(
            self.http.get.call_args.kwargs["headers"]["Authorization"],
            "Bearer OTHER-SECRET",
        )
        record = json.dumps(self.state.value)
        self.assertNotIn("SECRET", record)
        self.assertNotIn("api_key", record)
        self.assertNotIn("config_dir", record)
