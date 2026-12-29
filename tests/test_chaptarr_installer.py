import json
from contextlib import nullcontext
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import tarfile
import unittest
from unittest.mock import Mock, patch

from utils import chaptarr_installer as installer
from utils.runtime_install_state import RuntimeInstallState


class ChaptarrInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-chaptarr-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "state"),
        }
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.enterContext(
            patch.object(installer, "runtime_install_state", return_value=self.state)
        )
        self.enterContext(
            patch.object(
                installer,
                "chaptarr_compatibility",
                return_value={
                    "system": "Linux",
                    "machine": "fixture",
                    "dotnet_major": 10,
                    "builder": "chaptarr-artifact-v1",
                },
            )
        )
        self.native_probe = installer._probe_candidate
        self.enterContext(patch.object(installer, "_probe_candidate"))
        self.enterContext(patch.object(installer, "validate_chaptarr_dotnet_runtime"))
        self.downloader = Mock()
        self.downloader.get_latest_release.return_value = ("v0.9.1000", None)
        self.downloader.fetch_github_release_info.return_value = (
            {"tag_name": "v0.9.1000", "draft": False, "prerelease": False},
            None,
        )
        self.downloader.get_ref_commit_sha.return_value = ("a" * 40, None)
        self.downloader.get_headers.return_value = {}
        response = Mock(status_code=200)
        response.json.return_value = {"name": "chaptarr", "version": "0.9.1000"}
        self.downloader.fetch_with_retries.return_value = response
        self.downloader.download_and_extract.side_effect = self._download
        for module in (
            installer,
            __import__("utils.transactional_install", fromlist=["*"]),
        ):
            self.enterContext(
                patch.object(
                    module, "install_cache_root", return_value=self.root / "cache"
                )
            )

    def _compiled(self, runtime):
        runtime = Path(runtime)
        for relative in (
            "Chaptarr.dll",
            "Chaptarr.runtimeconfig.json",
            "Chaptarr.deps.json",
            "UI/index.html",
            "dotnet/dotnet",
            "libe_sqlite3.so",
            "LICENSE",
            "COPYRIGHT.md",
            "corresponding-source.tar.gz",
            "BUILD.md",
        ):
            path = runtime / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        for name in (
            "shared/Microsoft.AspNetCore.App",
            "shared/Microsoft.NETCore.App",
            "host/fxr",
        ):
            (runtime / "dotnet" / name / "10.0.13").mkdir(parents=True, exist_ok=True)
        (runtime / "package.json").write_text(
            json.dumps({"name": "chaptarr", "version": "0.9.1000"})
        )

    def _installed(self, kind="release", selector="latest", commit="a" * 40, branch=""):
        runtime = Path(self.config["runtime_dir"])
        self._compiled(runtime)
        metadata = {
            "version": "0.9.1000",
            "node_major": 24,
            "dotnet_major": 10,
            "commit_sha": commit,
            "source_kind": kind,
            "install_selector": selector,
            "release_tag": "v0.9.1000" if kind == "release" else "",
            "branch": branch,
        }
        (runtime / installer._MARKER).write_text(json.dumps(metadata))
        return runtime

    def _download(self, url, destination, **kwargs):
        self.assertEqual(
            "https://github.com/Chaptarr/chaptarr/archive/" + "a" * 40 + ".tar.gz", url
        )
        self.assertEqual("chaptarr-" + "a" * 40, kwargs["zip_folder_name"])
        destination = Path(destination)
        (destination / "source-evidence").write_text("preserve until compiled")
        kwargs["verified_content_sha256"]("f" * 64)
        return True, None

    def _build(self, candidate, env, version):
        self.assertEqual("0.9.1000", version)
        self.assertEqual("0", env["DOTNET_CLI_USE_MSBUILD_SERVER"])
        self.assertEqual("1", env["MSBUILDDISABLENODEREUSE"])
        self.assertNotIn("Chaptarr__Auth__ApiKey", env)
        self._compiled(candidate)

    def test_selectors_precedence_and_untrusted_repository_rejection(self):
        self.assertEqual("latest", installer.chaptarr_install_selector({}))
        self.assertEqual(
            "branch:feature/books",
            installer.chaptarr_install_selector(
                {"branch_enabled": True, "branch": "feature/books"}
            ),
        )
        self.assertEqual(
            "commit:" + "a" * 40,
            installer.chaptarr_install_selector(
                {"commit_sha": "A" * 40, "branch_enabled": True, "branch": "bad~ref"}
            ),
        )
        for config in (
            {"repo_owner": "other"},
            {"commit_sha": "abc123"},
            {"branch_enabled": True, "branch": "develop~1"},
            {"branch_enabled": True, "branch": "feature/.hidden"},
            {"release_version_enabled": True, "release_version": "develop"},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(installer.ChaptarrInstallError),
            ):
                installer.chaptarr_install_selector(config)

    def test_release_resolves_published_stable_tag_namespace(self):
        status = installer.chaptarr_target_status(
            self.config, downloader=self.downloader
        )
        self.downloader.get_ref_commit_sha.assert_called_once_with(
            "Chaptarr", "chaptarr", "refs/tags/v0.9.1000"
        )
        self.assertEqual("0.9.1000", status["available_version"])
        self.assertFalse(status["installed"])
        self.downloader.fetch_github_release_info.return_value = (
            {"tag_name": "v0.9.1000", "prerelease": True},
            None,
        )
        with self.assertRaises(installer.ChaptarrInstallError):
            installer.chaptarr_target_status(self.config, downloader=self.downloader)

    def test_branch_status_compares_commit_not_only_package_version(self):
        self._installed("branch", "branch:develop", branch="develop")
        config = {**self.config, "branch_enabled": True, "branch": "develop"}
        self.assertTrue(
            installer.chaptarr_target_status(config, downloader=self.downloader)[
                "installed"
            ]
        )
        self.downloader.get_ref_commit_sha.return_value = ("b" * 40, None)
        status = installer.chaptarr_target_status(config, downloader=self.downloader)
        self.assertFalse(status["installed"])
        self.assertEqual("develop-" + "b" * 12, status["available_version"])
        self.assertEqual(
            status["current_package_version"], status["available_package_version"]
        )

    def test_private_sdk_checks_do_not_require_javascript_tools(self):
        sdk = self.root / ".dotnet-sdk"
        sdk.mkdir(mode=0o700)
        dotnet = str(sdk / "dotnet")
        runtimes = (
            "Microsoft.NETCore.App 10.0.1 [sdk]\nMicrosoft.AspNetCore.App 10.0.1 [sdk]"
        )
        prepare = Mock(return_value=(True, None, dotnet))
        setup = SimpleNamespace(_ensure_local_dotnet_sdk=prepare)
        with (
            patch.dict(sys.modules, {"utils.setup": setup}),
            patch.object(installer, "_run", side_effect=["10.0.100", runtimes]) as run,
        ):
            self.assertEqual(
                installer._prepare_dotnet_sdk(self.root, {}),
                (dotnet, "10.0.100"),
            )
            prepare.assert_called_once_with(str(self.root), {}, 10)
            self.assertEqual(
                [call.args[0] for call in run.call_args_list],
                [[dotnet, "--version"], [dotnet, "--list-runtimes"]],
            )
        with (
            patch.object(installer.shutil, "which", return_value=None),
            self.assertRaisesRegex(installer.ChaptarrInstallError, "Node.js 24"),
        ):
            installer._prepare_build_tools(self.root, {"PATH": "/bin"})

    def test_private_sdk_rejects_unsafe_entries_before_probing_tools(self):
        for entry in ("directory", "launcher"):
            for problem in ("redirected", "writable"):
                with self.subTest(entry=entry, problem=problem):
                    cache = self.root / f"{entry}-{problem}"
                    cache.mkdir()
                    target = cache / ".dotnet-sdk"
                    if entry == "launcher":
                        target.mkdir(mode=0o700)
                        target /= "dotnet"
                    if problem == "redirected":
                        target.symlink_to(self.root / "other")
                    else:
                        if entry == "launcher":
                            target.touch()
                        else:
                            target.mkdir()
                        target.chmod(0o775)
                    prepare = Mock()
                    setup = SimpleNamespace(_ensure_local_dotnet_sdk=prepare)
                    with (
                        patch.dict(sys.modules, {"utils.setup": setup}),
                        self.assertRaisesRegex(
                            installer.ChaptarrInstallError, "unsafe"
                        ),
                    ):
                        installer._prepare_dotnet_sdk(cache, {})
                    prepare.assert_not_called()

    def test_matching_startup_is_offline_without_build_cache_or_tools(self):
        self._installed("branch", "branch:develop", branch="develop")
        with (
            patch.object(
                installer, "_build_cache", side_effect=AssertionError("no build")
            ),
            patch.object(
                installer,
                "_prepare_build_tools",
                side_effect=AssertionError("no tools"),
            ),
        ):
            result = installer.install_chaptarr_runtime(
                {**self.config, "branch_enabled": True, "branch": "develop"},
                downloader=self.downloader,
            )
        self.assertEqual("a" * 40, result["commit_sha"])
        self.downloader.get_ref_commit_sha.assert_not_called()

    def test_source_kind_cannot_satisfy_another_selector(self):
        runtime = self._installed("commit", "commit:" + "a" * 40)
        self.assertFalse(
            installer.chaptarr_runtime_matches_selection(runtime, "latest")
        )
        self.assertFalse(
            installer.chaptarr_runtime_matches_selection(runtime, "branch:develop")
        )
        self.assertTrue(
            installer.chaptarr_runtime_matches_selection(runtime, "commit:" + "a" * 40)
        )

    def test_candidate_health_and_source_complete_before_stop_callback(self):
        cache = self.root / "build-cache"
        cache.mkdir()
        callback = Mock()
        with (
            patch.object(installer, "_build_cache", return_value=cache),
            patch.object(installer, "_build_candidate", side_effect=self._build),
        ):
            result = installer.install_chaptarr_runtime(
                self.config, downloader=self.downloader, before_activate=callback
            )
        self.assertEqual("0.9.1000", result["version"])
        callback.assert_called_once_with()
        self.assertTrue(installer.chaptarr_runtime_ready(self.config["runtime_dir"]))
        self.assertFalse(list(cache.glob("build-*")))

    def test_build_failure_preserves_runtime_state_and_never_stops_service(self):
        runtime = self._installed()
        marker = (runtime / installer._MARKER).read_bytes()
        state = Path(self.config["config_dir"])
        state.mkdir()
        (state / "chaptarr.db").write_text("operator database")
        callback = Mock()
        cache = self.root / "build-cache"
        cache.mkdir()
        with (
            patch.object(installer, "_build_cache", return_value=cache),
            patch.object(
                installer,
                "_build_candidate",
                side_effect=installer.ChaptarrInstallError("failed native health"),
            ),
            self.assertRaisesRegex(installer.ChaptarrInstallError, "native health"),
        ):
            installer.install_chaptarr_runtime(
                self.config,
                force=True,
                downloader=self.downloader,
                before_activate=callback,
            )
        self.assertEqual(marker, (runtime / installer._MARKER).read_bytes())
        self.assertEqual("operator database", (state / "chaptarr.db").read_text())
        callback.assert_not_called()
        self.assertFalse(list(self.root.glob(".runtime.dumb-candidate-*")))

    def test_refuse_foreign_runtime_before_downloading_or_callback(self):
        runtime = Path(self.config["runtime_dir"])
        runtime.mkdir()
        (runtime / "unrelated.txt").write_text("keep")
        with self.assertRaisesRegex(installer.ChaptarrInstallError, "unrelated"):
            installer.install_chaptarr_runtime(self.config, downloader=self.downloader)
        self.downloader.get_ref_commit_sha.assert_not_called()
        self.assertEqual("keep", (runtime / "unrelated.txt").read_text())

    def test_failed_activation_restores_previous_runtime_and_wraps_transaction_error(
        self,
    ):
        runtime = self._installed()
        original = (runtime / installer._MARKER).read_bytes()
        cache = self.root / "build-cache"
        cache.mkdir()
        replace = os.replace

        def fail_candidate(source, target):
            if ".dumb-candidate-" in str(source) and Path(target) == runtime:
                raise OSError("activation rename failed")
            return replace(source, target)

        with (
            patch.object(installer, "_build_cache", return_value=cache),
            patch.object(installer, "_build_candidate", side_effect=self._build),
            patch("utils.transactional_install.os.replace", side_effect=fail_candidate),
            self.assertRaises(installer.ChaptarrInstallError),
        ):
            installer.install_chaptarr_runtime(
                self.config, force=True, downloader=self.downloader
            )
        self.assertEqual(original, (runtime / installer._MARKER).read_bytes())
        self.assertFalse(list(self.root.glob(".runtime.dumb-candidate-*")))

    def test_committed_cleanup_failure_retains_new_runtime_and_reports_active_state(
        self,
    ):
        self._installed("commit", "commit:" + "b" * 40, commit="b" * 40)
        cache = self.root / "build-cache"
        cache.mkdir()

        def fail_cleanup(transaction):
            transaction._write_journal("committing")
            raise OSError("retained backup cleanup denied")

        with (
            patch.object(installer, "_build_cache", return_value=cache),
            patch.object(installer, "_build_candidate", side_effect=self._build),
            patch.object(installer.DirectoryReleaseTransaction, "commit", fail_cleanup),
            self.assertRaises(installer.ChaptarrCleanupError) as failure,
        ):
            installer.install_chaptarr_runtime(
                self.config, force=True, downloader=self.downloader
            )
        self.assertTrue(failure.exception.runtime_activated)
        self.assertEqual(
            "a" * 40,
            installer._metadata(Path(self.config["runtime_dir"]))["commit_sha"],
        )
        self.assertTrue(list(self.root.glob(".runtime.dumb-previous-*")))

    def test_unsafe_runtime_ancestor_fails_before_creating_children(self):
        shared = self.root / "shared"
        shared.mkdir(mode=0o777)
        shared.chmod(0o777)
        target = shared / "missing/runtime"
        with self.assertRaisesRegex(installer.ChaptarrInstallError, "parent"):
            installer.install_chaptarr_runtime(
                {**self.config, "runtime_dir": str(target)}, downloader=self.downloader
            )
        self.assertFalse(target.parent.exists())

    def test_runtime_owner_and_legal_evidence_gate(self):
        runtime = self._installed()
        self.assertTrue(installer.chaptarr_runtime_owned(runtime))
        (runtime / "corresponding-source.tar.gz").unlink()
        self.assertFalse(installer.chaptarr_runtime_ready(runtime))
        self.assertTrue(installer.chaptarr_runtime_owned(runtime))
        runtime.chmod(0o777)
        self.assertFalse(installer.chaptarr_runtime_owned(runtime))

    def test_symlinked_or_shared_write_native_payload_is_not_ready(self):
        runtime = self._installed()
        payload = runtime / "Chaptarr.dll"
        payload.chmod(0o666)
        self.assertFalse(installer.chaptarr_runtime_ready(runtime))
        payload.chmod(0o644)
        (runtime / "UI/index.html").unlink()
        (runtime / "UI").rmdir()
        client = self.root / "client"
        client.mkdir()
        (client / "index.html").write_text("foreign")
        (runtime / "UI").symlink_to(client, target_is_directory=True)
        self.assertFalse(installer.chaptarr_runtime_ready(runtime))

    def test_native_probe_terminates_failed_child_and_removes_temporary_state(self):
        process = Mock()
        process.poll.return_value = 1
        with (
            patch.object(installer.subprocess, "Popen", return_value=process) as popen,
            patch.object(installer, "_stop_group") as stop,
            self.assertRaisesRegex(installer.ChaptarrInstallError, "native startup"),
        ):
            self.native_probe(self.root)
        stop.assert_called_once_with(process)
        env = popen.call_args.kwargs["env"]
        self.assertEqual("127.0.0.1", env["Chaptarr__Server__BindAddress"])
        self.assertFalse(Path(env["HOME"]).exists())

    def test_publish_uses_source_sibling_then_transfers_runtime_and_preserves_pristine_source(
        self,
    ):
        candidate = self.root / "candidate"
        source = candidate / "source"
        for relative in (
            "LICENSE",
            "COPYRIGHT.md",
            "yarn.lock",
            "Dockerfile.cross",
            "src/Chaptarr.NoTests.sln",
            "src/NzbDrone.Console/Chaptarr.Console.csproj",
            "src/Directory.Packages.props",
        ):
            file = source / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("pristine " + relative)
        (source / "package.json").write_text(
            json.dumps({"name": "chaptarr", "version": "0.9.1000"})
        )
        env = {
            "NUGET_PACKAGES": str(self.root / "cache/nuget"),
            "DUMB_CHAPTARR_SDK_VERSION": "10.0.405",
        }

        def run(command, cwd, environment, **kwargs):
            self.assertEqual(source, cwd)
            if command[-1] == "build":
                (source / "_output/UI").mkdir(parents=True)
                (source / "_output/UI/index.html").write_text("compiled UI")
            if "publish" in command:
                published = Path(command[command.index("-o") + 1])
                # SDK DefaultItemExcludes would otherwise remove all source files
                # and publish fails CS5001, even though the upstream code is valid.
                self.assertFalse(source.is_relative_to(published))
                self.assertEqual(source.parent, published.parent)
                published.mkdir()
                (published / "Chaptarr.dll").write_text("compiled native app")
                (published / "nested").mkdir()
                (published / "nested/resource").write_text("compiled resource")
            return ""

        with (
            patch.object(
                installer,
                "_prepare_build_tools",
                return_value=("/private/dotnet", ["node", "/private/yarn.js"]),
            ),
            patch.object(installer, "_run", side_effect=run),
            patch.object(installer, "_copy_private_runtime"),
            patch.object(installer, "validate_chaptarr_dotnet_runtime"),
            patch.object(installer, "_probe_candidate") as probe,
        ):
            installer._build_candidate(candidate, env, "0.9.1000")
        self.assertEqual(
            "compiled native app", (candidate / "Chaptarr.dll").read_text()
        )
        self.assertEqual(
            "compiled resource", (candidate / "nested/resource").read_text()
        )
        self.assertEqual("compiled UI", (candidate / "UI/index.html").read_text())
        self.assertEqual("pristine LICENSE", (candidate / "LICENSE").read_text())
        self.assertFalse((candidate / "source").exists())
        self.assertFalse((candidate / "publish").exists())
        probe.assert_called_once_with(candidate)
        with tarfile.open(candidate / "corresponding-source.tar.gz") as archive:
            self.assertIn(
                "chaptarr-source/src/Directory.Packages.props", archive.getnames()
            )
            self.assertFalse(
                any(
                    "_output" in name or "node_modules" in name
                    for name in archive.getnames()
                )
            )

    def test_build_environment_excludes_loader_and_service_credentials(self):
        with patch.dict(
            os.environ,
            {
                "DOTNET_STARTUP_HOOKS": "foreign",
                "NODE_OPTIONS": "foreign",
                "Chaptarr__Auth__ApiKey": "private",
            },
        ):
            env = installer._build_environment(
                self.root / "cache", self.root / "scratch"
            )
        for name in ("DOTNET_STARTUP_HOOKS", "NODE_OPTIONS", "Chaptarr__Auth__ApiKey"):
            self.assertNotIn(name, env)


if __name__ == "__main__":
    unittest.main()
