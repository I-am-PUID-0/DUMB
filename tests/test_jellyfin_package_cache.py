import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from tests.test_emby_package_cache import Cache, Config, Response, State
from utils.jellyfin import JellyfinInstaller


class JellyfinPackageCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime, self.web = (
            self.root / "usr/lib/jellyfin",
            self.root / "usr/share/jellyfin/web",
        )
        self.config = Config()
        self.config.values["jellyfin"] = {}
        self.state = State()
        cache = self.root / "cache"
        cache.mkdir()
        self.cache = Cache(cache)
        self.version = "10.11.10+ubu2604"
        self.current = {}
        self.commands = []
        self.http = Mock()
        self.installer = JellyfinInstaller(
            config_manager=self.config,
            install_cache=self.cache,
            runtime_state=self.state,
            runtime_dir=str(self.runtime),
            web_dir=str(self.web),
            system_root=str(self.root),
            runner=self.runner,
            http=self.http,
        )
        self.installer._prepare_repository = Mock()
        self.architecture = self.installer._compatibility()["package_architecture"]
        self.http.get.side_effect = self.response
        self.fail_install = False

    def contents(self, name, version=None):
        return json.dumps(
            {
                "Package": name,
                "Version": version or self.version,
                "Architecture": self.architecture if name != "jellyfin-web" else "all",
            },
            sort_keys=True,
        ).encode()

    def response(self, url, **_):
        name = url.rsplit("/", 1)[1].removesuffix(".deb")
        return Response(self.contents(name))

    def write_runtime(self):
        for path in (
            self.runtime / "bin/jellyfin",
            self.runtime / "bin/jellyfin.dll",
            self.web / "index.html",
            self.root / "usr/bin/ffmpeg",
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("native fixture")
            path.chmod(0o755)

    def runner(self, command, **kwargs):
        self.commands.append(command)
        result = subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "dpkg-query":
            value = self.current.get(command[-1])
            result.returncode = 0 if value else 1
            architecture = "all" if command[-1] == "jellyfin-web" else self.architecture
            result.stdout = f"installed\t{value}\t{architecture}" if value else ""
        elif command[:2] == ["dpkg-deb", "--field"]:
            fields = json.loads(Path(command[2]).read_bytes())
            result.stdout = "\n".join(
                f"{key}: {value}" for key, value in fields.items()
            )
        elif command[:2] == ["apt-cache", "policy"]:
            result.stdout = f"  Candidate: {self.version}\n"
        elif command[:2] == ["dpkg", "--compare-versions"]:
            result = subprocess.run(command, **kwargs)
        elif command[0] == "apt-get" and "--download-only" in command:
            names = (
                "jellyfin",
                "jellyfin-server",
                "jellyfin-web",
                "fixture-dependency",
            )
            if "--print-uris" in command:
                result.stdout = "\n".join(
                    f"'https://repo.jellyfin.org/files/{name}.deb' {name}.deb 100 SHA256:fixture"
                    for name in names
                )
            else:
                archive = next(
                    value.split("=", 1)[1]
                    for value in command
                    if value.startswith("Dir::Cache::archives=")
                )
                for name in names:
                    (Path(archive) / (name + ".deb")).write_bytes(self.contents(name))
        elif command[:2] == ["dpkg", "-i"]:
            if self.fail_install:
                raise subprocess.CalledProcessError(1, "apt-get")
            for item in command:
                if item.endswith(".deb"):
                    fields = json.loads(Path(item).read_bytes())
                    self.current[fields["Package"]] = fields["Version"]
            self.write_runtime()
        elif command[0].endswith("/jellyfin"):
            result.stdout = "Jellyfin.Server 10.11.10.0\n"
        return result

    def install(self):
        self.assertEqual(self.installer.ensure_installed(), (True, None))
        return copy.deepcopy(self.state.value)

    def recreate(self):
        shutil.rmtree(self.runtime)
        shutil.rmtree(self.web)
        self.current.clear()
        self.installer._prepare_packages = Mock(
            side_effect=AssertionError("signed APT preparation forbidden offline")
        )
        self.http.get.side_effect = AssertionError("network forbidden")

    def test_signed_inputs_then_offline_same_package_set_without_network(self):
        accepted = self.install()
        self.assertEqual(len(accepted["packages"]), 4)
        self.recreate()
        self.assertEqual(self.installer.ensure_installed(), (True, None))
        self.assertEqual(self.installer.last_status, "restored")
        self.assertEqual(self.state.value, accepted)
        self.installer._prepare_packages.assert_not_called()
        self.http.get.assert_not_called()

    def test_every_initial_core_component_is_explicitly_pinned(self):
        self.install()
        downloads = [
            command for command in self.commands if "--download-only" in command
        ]
        self.assertEqual(len(downloads), 2)
        for command in downloads:
            for name in ("jellyfin", "jellyfin-server", "jellyfin-web"):
                self.assertIn(f"{name}={self.version}", command)
            self.assertIn("APT::Get::AllowUnauthenticated=false", command)
            self.assertIn("Acquire::AllowInsecureRepositories=false", command)

    def test_empty_runtime_directory_requires_install(self):
        self.runtime.mkdir(parents=True)
        self.install()
        self.assertEqual(self.installer.last_status, "downloaded")

    def test_configure_only_does_not_prepare_or_install_packages(self):
        self.assertFalse(self.installer.ensure_installed(allow_install=False)[0])
        self.installer._prepare_repository.assert_not_called()
        self.assertFalse(any(command[0] == "apt-get" for command in self.commands))

    def test_healthy_installed_package_reuses_without_latest(self):
        self.install()
        self.installer._prepare_packages = Mock(
            side_effect=AssertionError("latest forbidden")
        )
        self.assertEqual(self.installer.ensure_installed(), (True, None))
        self.assertEqual(self.installer.last_status, "reused")

    def test_partial_newer_dpkg_server_does_not_auto_restore_older_target(self):
        accepted = self.install()
        (self.web / "index.html").unlink()
        self.current["jellyfin-server"] = "99.0+ubu2604"
        self.commands.clear()
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value, accepted)
        self.assertFalse(
            any(
                command[:2] == ["dpkg", "-i"] or command[0] == "apt-get"
                for command in self.commands
            )
        )
        self.http.get.assert_not_called()

    def test_configured_pin_keeps_explicit_target_even_with_newer_partial_evidence(
        self,
    ):
        self.install()
        (self.web / "index.html").unlink()
        self.current["jellyfin-server"] = "99.0+ubu2604"
        self.config.values["jellyfin"]["pinned_version"] = self.version
        self.assertTrue(self.installer.ensure_installed()[0])
        self.assertEqual(self.current["jellyfin-server"], self.version)

    def test_pruned_package_cache_reacquires_same_accepted_input(self):
        accepted = self.install()
        row = accepted["packages"][0]
        (self.cache.root / row["sha256"]).unlink()
        self.recreate()
        self.http.get.side_effect = self.response
        self.assertTrue(self.installer.ensure_installed()[0])
        self.http.get.assert_called_once()
        self.assertEqual(self.http.get.call_args.args[0], row["url"])

    def test_changed_accepted_bytes_never_retarget_or_install(self):
        accepted = self.install()
        row = accepted["packages"][0]
        (self.cache.root / row["sha256"]).unlink()
        self.recreate()
        self.http.get.side_effect = lambda *_a, **_k: Response(b"changed")
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value, accepted)
        self.assertFalse(self.runtime.exists())

    def test_newer_installed_shared_dependency_is_never_downgraded(self):
        self.install()
        self.recreate()
        self.current["fixture-dependency"] = "99.0"
        self.assertTrue(self.installer.ensure_installed()[0])
        local = [command for command in self.commands if command[:2] == ["dpkg", "-i"]][
            -1
        ]
        self.assertFalse(any("fixture-dependency.deb" in item for item in local))
        self.assertEqual(self.current["fixture-dependency"], "99.0")

    def test_state_failure_prevents_native_package_install(self):
        self.state.fail = True
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertFalse(
            any(command[:2] == ["dpkg", "-i"] for command in self.commands)
        )
        self.assertFalse(self.runtime.exists())

    def test_apt_install_failure_keeps_exact_accepted_package_set(self):
        self.fail_install = True
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertEqual(self.state.value["identity"]["version"], self.version)
        self.assertEqual(len(self.state.value["packages"]), 4)
        self.assertFalse(self.runtime.exists())

    def test_invalid_retained_host_is_rejected_before_request(self):
        self.install()
        self.state.value["packages"][0]["url"] = "https://example.invalid/fixture.deb"
        self.recreate()
        self.assertFalse(self.installer.ensure_installed()[0])
        self.http.get.assert_not_called()

    def test_unknown_partial_runtime_does_not_resolve_latest(self):
        self.runtime.mkdir(parents=True)
        (self.runtime / "partial").write_text("incomplete")
        self.assertFalse(self.installer.ensure_installed()[0])
        self.installer._prepare_repository.assert_not_called()

    def test_source_only_legacy_receipt_restores_exact_version_not_latest(self):
        self.write_runtime()
        self.current.update(
            {
                name: self.version
                for name in ("jellyfin", "jellyfin-server", "jellyfin-web")
            }
        )
        self.install()
        self.assertIsNone(self.state.value["packages"])
        shutil.rmtree(self.runtime)
        shutil.rmtree(self.web)
        self.current.clear()
        self.assertTrue(self.installer.ensure_installed()[0])
        self.assertFalse(
            any(command[:2] == ["apt-cache", "policy"] for command in self.commands)
        )

    def dependency_runner(self, dependency, *, cycle=False):
        original = self.installer.run

        def runner(command, **kwargs):
            if command[:2] == ["dpkg-deb", "--field"] and command[-2:] == [
                "Depends",
                "Pre-Depends",
            ]:
                name = json.loads(Path(command[2]).read_bytes())["Package"]
                value = ""
                if name == "jellyfin-server":
                    value = "Pre-Depends: " + dependency + "\n"
                elif cycle and name == "fixture-dependency":
                    value = "Depends: jellyfin-server\n"
                return subprocess.CompletedProcess(command, 0, value, "")
            return original(command, **kwargs)

        self.installer.run = runner

    def test_native_predependency_is_configured_in_earlier_batch(self):
        self.dependency_runner("fixture-dependency")
        self.install()
        batches = [
            command for command in self.commands if command[:2] == ["dpkg", "-i"]
        ]
        dependency = next(
            index
            for index, command in enumerate(batches)
            if any("fixture-dependency" in item for item in command)
        )
        server = next(
            index
            for index, command in enumerate(batches)
            if any("jellyfin-server" in item for item in command)
        )
        self.assertLess(dependency, server)
        self.assertFalse(any("--force-depends" in command for command in self.commands))

    def test_unresolved_predependency_is_not_forced_or_guessed(self):
        self.dependency_runner("missing-fixture (>= 1)")
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertFalse(
            any(command[:2] == ["dpkg", "-i"] for command in self.commands)
        )

    def test_dependency_cycle_holds_before_first_program_mutation(self):
        self.dependency_runner("fixture-dependency", cycle=True)
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertFalse(
            any(command[:2] == ["dpkg", "-i"] for command in self.commands)
        )

    def test_private_package_mutation_before_dpkg_is_detected(self):
        original = self.cache.store_content_file

        def mutate(source, digest):
            original(source, digest)
            Path(source).write_bytes(b"changed after cache publication")

        self.cache.store_content_file = mutate
        self.assertFalse(self.installer.ensure_installed()[0])
        self.assertFalse(
            any(command[:2] == ["dpkg", "-i"] for command in self.commands)
        )

    def test_only_exact_canonical_stderr_version_allows_exit_one(self):
        valid = subprocess.CompletedProcess([], 1, "", "Jellyfin.Server 12.4.0.0\n")
        self.assertTrue(self.installer.native_version_matches(valid, "12.4+ubu2604"))
        for result in (
            subprocess.CompletedProcess([], 1, "", "error\nJellyfin.Server 12.4.0.0\n"),
            subprocess.CompletedProcess([], 1, "", "Jellyfin.Server 12.5.0.0\n"),
            subprocess.CompletedProcess([], 2, "", valid.stderr),
        ):
            self.assertFalse(
                self.installer.native_version_matches(result, "12.4+ubu2604")
            )

    def test_only_exact_packaged_allocator_link_is_allowed(self):
        self.runtime.mkdir(parents=True)
        triplet = {"arm64": "aarch64-linux-gnu", "amd64": "x86_64-linux-gnu"}[
            self.architecture
        ]
        target = self.root / "usr/lib" / triplet / "libjemalloc.so.2"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"signed distro library fixture")
        (self.runtime / "libjemalloc.so").symlink_to(target)
        self.installer._guard_destination()
        (self.runtime / "libjemalloc.so").unlink()
        outside = self.root / "appdata"
        outside.mkdir()
        (self.runtime / "libjemalloc.so").symlink_to(outside)
        with self.assertRaisesRegex(Exception, "escapes"):
            self.installer._guard_destination()
