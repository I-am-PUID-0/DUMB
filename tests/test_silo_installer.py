import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import silo_installer as installer
from utils.runtime_install_state import RuntimeInstallState
from contextlib import nullcontext


class SiloInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-silo-installer-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "data"),
            "commit_sha": "a" * 40,
        }
        Path(self.config["config_dir"]).mkdir()
        self.downloader = Mock()
        self.downloader.get_ref_commit_sha.return_value = ("a" * 40, None)
        self.downloader.download_and_extract.side_effect = self._download
        self.smoke_candidate = installer._smoke_candidate
        self.smoke = self.enterContext(patch.object(installer, "_smoke_candidate"))
        self.install_state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.enterContext(
            patch.object(
                installer, "runtime_install_state", return_value=self.install_state
            )
        )
        self.enterContext(
            patch.object(
                installer,
                "silo_compatibility",
                return_value={
                    "system": "Linux",
                    "machine": platform.machine().lower(),
                    "abi": "fixture",
                    "builder": "silo-artifact-v1",
                },
            )
        )
        for target in (
            "utils.silo_installer.install_cache_root",
            "utils.transactional_install.install_cache_root",
        ):
            self.enterContext(patch(target, return_value=self.root / "cache"))

    def _binary(self, root):
        path = Path(root) / "silo"
        path.write_bytes(b"\x7fELFtest fixture")
        path.chmod(0o755)

    def _source(self, root):
        root = Path(root)
        for relative in (
            "go.sum",
            "cmd/silo/main.go",
            "web/embed.go",
            "web/pnpm-lock.yaml",
            "web/vendor/foliate-js/package.json",
            "contracts/settings/v1/embed.go",
            "migrations/embed.go",
            "migrations/sql/001_schema.sql",
        ):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        (root / "migrations/sql/001_schema.sql").write_text(
            "-- +goose Up\n-- +goose StatementBegin\nSET transaction_timeout = 0;\n-- +goose StatementEnd\n"
        )
        (root / "go.mod").write_text(
            "module github.com/Silo-Server/silo-server\n\ngo 1.27.4\n"
        )
        (root / "web/package.json").write_text(
            json.dumps({"name": "silo-web", "packageManager": "pnpm@10.32.1"})
        )

    def _download(self, url, root, **kwargs):
        callback = kwargs.get("verified_content_sha256")
        if callback:
            callback("f" * 64)
        self.assertEqual(
            "https://github.com/Silo-Server/silo-server/archive/"
            + "a" * 40
            + ".tar.gz",
            url,
        )
        self.assertEqual("silo-server-" + "a" * 40, kwargs["zip_folder_name"])
        self._source(root)
        return True, None

    def _build(self, root, env, commit):
        self.assertEqual("a" * 40, commit)
        self.assertEqual("1", env["CGO_ENABLED"])
        self.assertEqual("local", env["GOTOOLCHAIN"])
        self.assertEqual("linux", env["GOOS"])
        self.assertEqual(
            {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[
                platform.machine().lower()
            ],
            env["GOARCH"],
        )
        self._binary(root)
        return {"go_version": "1.27.4", "pnpm_version": "10.32.1"}

    def _installed(self, commit="a" * 40):
        root = Path(self.config["runtime_dir"])
        root.mkdir()
        self._binary(root)
        metadata = {
            "format": 1,
            "source_kind": "commit",
            "branch": "",
            "commit_sha": commit,
            "install_selector": "commit:" + commit,
            "node_major": 24,
            "machine": platform.machine().lower(),
            "compatibility_patch": installer.SILO_COMPATIBILITY_PATCH,
            "smoke_verified": True,
        }
        (root / ".dumb-silo.json").write_text(json.dumps(metadata))
        return root

    def test_only_official_source_selectors_are_accepted(self):
        self.assertEqual(
            "commit:" + installer.SILO_DEFAULT_COMMIT,
            installer.silo_install_selector({}),
        )
        self.assertEqual(
            "branch:main",
            installer.silo_install_selector({"branch_enabled": True, "branch": "main"}),
        )
        for config in (
            {"repo_owner": "untrusted"},
            {"repo_name": "other"},
            {"release_version_enabled": True},
            {"commit_sha": "abc"},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(installer.SiloInstallError),
            ):
                installer.silo_install_selector(config)
        for branch in (
            "main~1",
            "refs/../main",
            "-main",
            "main\n",
            "main@{1}",
            "a/.private",
            "a.lock",
        ):
            with (
                self.subTest(branch=branch),
                self.assertRaises(installer.SiloInstallError),
            ):
                installer.silo_install_selector(
                    {"branch_enabled": True, "branch": branch}
                )

    def test_full_commit_precedes_branch_and_is_resolved_exactly(self):
        selected = installer.silo_install_selector(
            {**self.config, "branch_enabled": True, "branch": "main"}
        )
        self.assertEqual("commit:" + "a" * 40, selected)
        self.downloader.get_ref_commit_sha.return_value = ("b" * 40, None)
        with self.assertRaises(installer.SiloInstallError):
            installer._resolve_target(self.downloader, selected)

    def test_branch_resolution_cannot_be_satisfied_by_a_tag(self):
        status = installer.silo_target_status(
            {**self.config, "commit_sha": "", "branch_enabled": True, "branch": "main"},
            downloader=self.downloader,
        )
        self.downloader.get_ref_commit_sha.assert_called_once_with(
            "Silo-Server", "silo-server", "refs/heads/main"
        )
        self.assertEqual("main-" + "a" * 12, status["available_version"])
        self.assertFalse(status["installed"])

    def test_unrecognized_runtime_and_persistent_overlap_are_preserved(self):
        root = Path(self.config["runtime_dir"])
        root.mkdir()
        (root / "unrelated").write_text("preserve")
        with self.assertRaises(installer.SiloInstallError):
            installer.install_silo_runtime(self.config, downloader=self.downloader)
        self.assertEqual("preserve", (root / "unrelated").read_text())
        for data in (root, root / "data", root.parent):
            with self.subTest(data=data), self.assertRaises(installer.SiloInstallError):
                installer._safe_runtime_path({**self.config, "config_dir": str(data)})

    def test_runtime_symlinks_and_writable_markers_are_not_owned(self):
        root = self._installed()
        self.assertTrue(installer.silo_runtime_ready(root))
        (root / ".dumb-silo.json").chmod(0o666)
        self.assertFalse(installer.silo_runtime_owned(root))
        (root / ".dumb-silo.json").chmod(0o644)
        (root / "silo").unlink()
        (root / "silo").symlink_to(sys.executable)
        self.assertFalse(installer.silo_runtime_ready(root))

    def test_matching_install_skips_download_and_build(self):
        root = self._installed()
        with patch.object(installer, "_build_candidate") as build:
            result = installer.install_silo_runtime(
                self.config, downloader=self.downloader
            )
        self.assertEqual(str(root), result["runtime_dir"])
        build.assert_not_called()
        self.downloader.download_and_extract.assert_not_called()

    def test_build_failure_preserves_previous_runtime_and_state(self):
        root = self._installed("b" * 40)
        state = Path(self.config["config_dir"]) / "secret.env"
        state.write_text("preserve")
        with patch.object(
            installer,
            "_build_candidate",
            side_effect=installer.SiloInstallError("failed build"),
        ):
            with self.assertRaises(installer.SiloInstallError):
                installer.install_silo_runtime(self.config, downloader=self.downloader)
        self.assertEqual("b" * 40, installer._metadata(root)["commit_sha"])
        self.assertEqual("preserve", state.read_text())
        self.assertFalse(list(root.parent.glob(".runtime.dumb-*")))

    def test_activation_happens_after_build_and_pre_activation_callback(self):
        root = self._installed("b" * 40)

        def before_activate():
            self.assertEqual("b" * 40, installer._metadata(root)["commit_sha"])

        with patch.object(installer, "_build_candidate", side_effect=self._build):
            result = installer.install_silo_runtime(
                self.config, downloader=self.downloader, before_activate=before_activate
            )
        self.assertEqual("a" * 40, result["commit_sha"])
        self.assertTrue(installer.silo_runtime_ready(root))
        self.assertEqual(
            "commit:" + "a" * 40, (root / "install-selector.txt").read_text().strip()
        )
        self.assertFalse(list(root.parent.glob(".runtime.dumb-*")))

    def test_pre_activation_failure_preserves_previous_runtime(self):
        root = self._installed("b" * 40)
        with patch.object(installer, "_build_candidate", side_effect=self._build):
            with self.assertRaisesRegex(RuntimeError, "database backup failed"):
                installer.install_silo_runtime(
                    self.config,
                    downloader=self.downloader,
                    before_activate=Mock(
                        side_effect=RuntimeError("database backup failed")
                    ),
                )
        self.assertEqual("b" * 40, installer._metadata(root)["commit_sha"])

    def test_build_uses_pinned_frontend_and_embeds_commit_identity(self):
        root = self.root / "source"
        self._source(root)
        commands = []

        def run(command, cwd, env, **kwargs):
            commands.append((command, Path(cwd), env.copy()))
            if command == ["go", "version"]:
                return "go version go1.27.4 linux/amd64"
            if command == ["node", "--version"]:
                return "v24.23.0"
            if command[-2:] == ["run", "build"]:
                (root / "web/dist").mkdir()
                (root / "web/dist/index.html").write_text("web")
                (root / "web/node_modules").mkdir()
            if command[:2] == ["go", "build"]:
                self._binary(root)
            return ""

        with (
            patch.object(installer, "_run", side_effect=run),
            patch.object(installer, "available_memory_bytes", return_value=8 * 1024**3),
        ):
            result = installer._build_candidate(
                root, {"SILO_PNPM_STORE": str(self.root / "pnpm")}, "a" * 40
            )
        self.assertEqual("10.32.1", result["pnpm_version"])
        self.assertEqual(
            [
                "pnpm",
                "--config.manage-package-manager-versions=true",
                "install",
                "--frozen-lockfile",
                "--prod=false",
                "--store-dir",
                str(self.root / "pnpm"),
            ],
            commands[2][0],
        )
        for command, _, env in commands:
            if command[-2:] == ["run", "build"]:
                self.assertEqual("--max-old-space-size=4096", env["NODE_OPTIONS"])
            else:
                self.assertNotIn("NODE_OPTIONS", env)
        build = commands[-1][0]
        self.assertIn("-buildvcs=false", build)
        self.assertIn(
            "revisionOverride=" + "a" * 40, build[build.index("-ldflags") + 1]
        )
        self.assertFalse((root / "web/node_modules").exists())

    def test_frontend_heap_budget_uses_available_memory_with_a_ceiling(self):
        for memory, expected in (
            (8 * 1024**3, "--max-old-space-size=4096"),
            (64 * 1024**3, "--max-old-space-size=4096"),
            (3 * 1024**3, "--max-old-space-size=1536"),
            (1024**3, "--max-old-space-size=512"),
            (512 * 1024**2, None),
            (0, None),
            (None, None),
        ):
            with (
                self.subTest(memory=memory),
                patch.object(installer, "available_memory_bytes", return_value=memory),
            ):
                original = {"PATH": "/example/bin"}
                result = installer._frontend_build_env(original)
                self.assertEqual(expected, result.get("NODE_OPTIONS"))
                self.assertEqual("/example/bin", result["PATH"])
                self.assertEqual({"PATH": "/example/bin"}, original)

    def test_frontend_heap_preserves_explicit_heap_options(self):
        for options in (
            "--max-old-space-size=3072 --trace-warnings",
            "--trace-warnings --max_old_space_size 3072",
            '"--max-old-space-size=3072"',
            "--max-old-space-size-percentage=60",
            "--max_old_space_size_percentage 60",
            "--require 'unterminated",
        ):
            with (
                self.subTest(options=options),
                patch.object(installer, "available_memory_bytes") as memory,
            ):
                original = {"NODE_OPTIONS": options}
                self.assertEqual(original, installer._frontend_build_env(original))
                memory.assert_not_called()

    def test_frontend_heap_appends_without_replacing_other_node_options(self):
        original = {"NODE_OPTIONS": '--require "./loader with spaces.cjs"'}
        with patch.object(
            installer, "available_memory_bytes", return_value=8 * 1024**3
        ):
            result = installer._frontend_build_env(original)
        self.assertEqual(
            '--require "./loader with spaces.cjs" --max-old-space-size=4096',
            result["NODE_OPTIONS"],
        )
        self.assertEqual(
            '--require "./loader with spaces.cjs"', original["NODE_OPTIONS"]
        )

    def test_older_go_fails_before_package_install(self):
        root = self.root / "source"
        self._source(root)
        with patch.object(
            installer, "_run", return_value="go version go1.27.2 linux/amd64"
        ) as run:
            with self.assertRaisesRegex(installer.SiloInstallError, "Go 1.27.4"):
                installer._build_candidate(root, {}, "a" * 40)
        self.assertEqual(1, run.call_count)

    def test_pg16_baseline_patch_preserves_newer_server_timeout_semantics(self):
        root = self.root / "source"
        self._source(root)
        migration = root / "migrations/sql/001_schema.sql"
        self.assertTrue(installer._prepare_silo_source(root))
        patched = migration.read_text()
        self.assertIn(
            "current_setting('transaction_timeout', true) IS NOT NULL", patched
        )
        self.assertIn("set_config('transaction_timeout', '0', false)", patched)
        self.assertIn("-- +goose StatementBegin", patched)
        self.assertNotIn("SET transaction_timeout = 0;", patched)
        self.assertTrue(installer._prepare_silo_source(root))
        self.assertEqual(patched, migration.read_text())

    def test_changed_or_multiple_timeout_statements_are_not_rewritten(self):
        root = self.root / "source"
        self._source(root)
        migration = root / "migrations/sql/001_schema.sql"
        for statement in (
            "SET transaction_timeout = '5s';",
            "SET transaction_timeout = 0;\nSET transaction_timeout = 0;",
            "SET TRANSACTION_TIMEOUT = 0;",
            "SET transaction_timeout=0;",
        ):
            with self.subTest(statement=statement):
                migration.write_text(statement)
                with self.assertRaisesRegex(
                    installer.SiloInstallError, "must be requalified"
                ):
                    installer._prepare_silo_source(root)
                self.assertEqual(statement, migration.read_text())

    def test_source_without_timeout_statement_needs_no_sql_rewrite(self):
        root = self.root / "source"
        self._source(root)
        migration = root / "migrations/sql/001_schema.sql"
        migration.write_text("SET statement_timeout = 0;\n")
        self.assertFalse(installer._prepare_silo_source(root))
        self.assertEqual("SET statement_timeout = 0;\n", migration.read_text())

    def test_old_unpatched_runtime_remains_owned_but_requires_rebuild(self):
        root = self._installed()
        metadata = installer._metadata(root)
        metadata.pop("compatibility_patch")
        (root / ".dumb-silo.json").write_text(json.dumps(metadata))
        self.assertTrue(installer.silo_runtime_owned(root))
        self.assertFalse(installer.silo_runtime_ready(root))

    def test_failed_native_smoke_preserves_previous_runtime_and_skips_activation(self):
        root = self._installed("b" * 40)
        self.smoke.side_effect = installer.SiloInstallError("native linker unavailable")
        before = Mock()
        with patch.object(installer, "_build_candidate", side_effect=self._build):
            with self.assertRaisesRegex(installer.SiloInstallError, "native linker"):
                installer.install_silo_runtime(
                    self.config, downloader=self.downloader, before_activate=before
                )
        before.assert_not_called()
        self.assertEqual("b" * 40, installer._metadata(root)["commit_sha"])

    def test_native_smoke_removes_bootstrap_secrets_and_uses_help_only(self):
        env = {
            "PATH": "/fixture/bin",
            "DATABASE_URL": "private",
            "DATABASE_URL_FILE": "private",
            "SECRET_KEY": "private",
            "SECRET_KEY_FILE": "private",
            "REDIS_URL": "private",
            "REDIS_URL_FILE": "private",
        }
        with patch.object(installer, "_run", return_value="usage") as run:
            self.smoke_candidate(self.root, env)
        run.assert_called_once_with(
            [str(self.root / "silo"), "-h"],
            self.root,
            {"PATH": "/fixture/bin"},
            timeout=30,
        )
        self.assertEqual("private", env["SECRET_KEY"])

    def test_install_forces_native_target_despite_cross_compile_environment(self):
        with (
            patch.dict(installer.os.environ, {"GOOS": "darwin", "GOARCH": "s390x"}),
            patch.object(installer, "_build_candidate", side_effect=self._build),
        ):
            result = installer.install_silo_runtime(
                self.config, downloader=self.downloader
            )
        self.assertTrue(result["smoke_verified"])

    def test_runtime_without_execution_smoke_is_owned_but_needs_rebuild(self):
        root = self._installed()
        metadata = installer._metadata(root)
        metadata.pop("smoke_verified")
        (root / ".dumb-silo.json").write_text(json.dumps(metadata))
        self.assertTrue(installer.silo_runtime_owned(root))
        self.assertFalse(installer.silo_runtime_ready(root))

    def test_timed_out_build_reaps_its_process_group(self):
        with self.assertRaisesRegex(installer.SiloInstallError, "timed out"):
            installer._run(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                self.root,
                os.environ.copy(),
                timeout=0.1,
            )

    def test_stop_group_waits_for_a_terminated_process(self):
        process = Mock(pid=123456789)
        process.wait.side_effect = [subprocess.TimeoutExpired("build", 3), 0]
        with patch.object(installer.os, "killpg") as kill:
            installer._stop_group(process)
        self.assertEqual(2, kill.call_count)
        self.assertEqual(2, process.wait.call_count)


if __name__ == "__main__":
    unittest.main()
