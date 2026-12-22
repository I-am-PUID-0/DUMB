"""Regression coverage for Kometa custom config paths and safe launches."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import kometa_settings, setup


class KometaConfigPathTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "managed Linux persistence alias")
    def test_managed_runtime_alias_preserves_config_and_rejects_redirects(self):
        data = self.root / "data"
        target = data / "kometa"
        (target / "config").mkdir(parents=True)
        saved = target / "config" / "config.yml"
        saved.write_text("libraries: {}\n", encoding="utf-8")
        self.runtime.symlink_to(target, target_is_directory=True)
        config = {
            "config_dir": str(self.runtime),
            "config_file": str(self.runtime / "config/config.yml"),
        }
        with (
            patch.object(kometa_settings, "_KOMETA_ALIAS", self.runtime),
            patch("utils.config_loader.CONFIG_MANAGER.get", return_value=str(data)),
        ):
            self.assertEqual(
                setup._kometa_config_file(config, str(self.runtime)), saved
            )
            self.assertEqual(
                kometa_settings.kometa_launch_command(["kometa"], config)[-1],
                str(saved),
            )
            self.assertTrue(kometa_settings.prepare_kometa_config(config)[0])
            self.assertEqual(saved.read_text(), "libraries: {}\n")
            self.runtime.unlink()
            self.runtime.symlink_to(self.root, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink"):
                setup._kometa_config_file(config, str(self.runtime))
            self.runtime.unlink()
            self.runtime.symlink_to(target, target_is_directory=True)
            target.rename(data / "saved")
            target.symlink_to(data / "saved", target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink"):
                kometa_settings.resolve_kometa_config_path(config)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-kometa-path-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "kometa runtime"
        self.config_file = self.runtime / "operator config" / "selected.yml"
        self.config = {
            "config_dir": str(self.runtime),
            "config_file": str(self.config_file),
        }

    def test_custom_path_is_resolved_and_update_exclusions_preserve_its_parent(self):
        self.config_file.parent.mkdir(parents=True)
        self.config_file.write_text("libraries: {}\n", encoding="utf-8")
        template = self.config_file.with_name("selected.yml.template")
        template.write_text("libraries: {}\n", encoding="utf-8")

        resolved = kometa_settings.resolve_kometa_config_path(self.config)
        self.assertEqual(resolved, self.config_file)
        self.assertEqual(
            setup._kometa_config_file(self.config, str(self.runtime)), resolved
        )

        excludes = setup._update_persistent_excludes(
            self.config, str(self.runtime), service_key="kometa"
        )
        self.assertIn(str(self.config_file.parent), excludes)
        download_excludes, error = setup._kometa_download_excludes(
            self.config, str(self.runtime), excludes
        )
        self.assertIsNone(error)
        self.assertIn(str(self.config_file), download_excludes)
        self.assertNotIn(str(template), download_excludes)

    @unittest.skipIf(
        os.name == "nt", "symlink creation may require Windows developer mode"
    )
    def test_symlinked_config_parent_cannot_escape_runtime_during_staging(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.runtime.mkdir()
        (self.runtime / "operator config").symlink_to(outside, target_is_directory=True)
        config = {
            "config_dir": str(self.runtime),
            "config_file": str(self.runtime / "operator config" / "selected.yml"),
            "release_version": "latest",
        }

        with self.assertRaisesRegex(ValueError, "inside its runtime directory"):
            kometa_settings.resolve_kometa_config_path(config)
        with self.assertRaisesRegex(ValueError, "inside its runtime directory"):
            setup._kometa_config_file(config, str(self.runtime))

        with patch.object(setup.os, "makedirs") as make_runtime:
            success, error = setup.setup_release_version(
                Mock(), config, "Kometa", "kometa"
            )
        self.assertFalse(success)
        self.assertIn("inside its runtime directory", error)
        make_runtime.assert_not_called()

    def test_relative_custom_config_is_resolved_under_runtime_root(self):
        config = {"config_dir": str(self.runtime), "config_file": "custom/settings.yml"}
        self.assertEqual(
            kometa_settings.resolve_kometa_config_path(config),
            self.runtime / "custom" / "settings.yml",
        )

    def test_runtime_root_custom_config_preserves_state_and_allows_canonical_template(
        self,
    ):
        self.runtime.mkdir(parents=True)
        config_dir = self.runtime / "config"
        config_dir.mkdir()
        self.config_file = self.runtime / "operator.yml"
        self.config_file.write_text("libraries: {owned: true}\n", encoding="utf-8")
        existing_default = config_dir / "config.yml"
        existing_default.write_text("libraries: {legacy: true}\n", encoding="utf-8")
        canonical_template = config_dir / "config.yml.template"
        canonical_template.write_text("libraries: {}\n", encoding="utf-8")
        config = {
            "config_dir": str(self.runtime),
            "config_file": str(self.config_file),
            "exclude_dirs": [str(self.runtime / "venv")],
        }

        excludes = setup._update_persistent_excludes(
            config, str(self.runtime), service_key="kometa"
        )
        download_excludes, error = setup._kometa_download_excludes(
            config, str(self.runtime), excludes
        )

        self.assertIsNone(error)
        self.assertIn(str(self.config_file), download_excludes)
        self.assertIn(str(existing_default), download_excludes)
        self.assertNotIn(str(canonical_template), download_excludes)
        self.assertNotIn(str(config_dir), download_excludes)

    def test_prepare_seeds_custom_filename_without_replacing_user_content(self):
        template = self.config_file.with_name("selected.yml.template")
        template.parent.mkdir(parents=True)
        template.write_text("libraries: {}\n", encoding="utf-8")
        success, error = kometa_settings.prepare_kometa_config(self.config)
        self.assertTrue(success, error)
        self.assertEqual(
            self.config_file.read_text(encoding="utf-8"), "libraries: {}\n"
        )

        self.config_file.write_text("libraries: {owned: true}\n", encoding="utf-8")
        success, error = kometa_settings.prepare_kometa_config(self.config)
        self.assertTrue(success, error)
        self.assertEqual(
            self.config_file.read_text(encoding="utf-8"), "libraries: {owned: true}\n"
        )

    @unittest.skipIf(
        os.name == "nt", "symlink creation may require Windows developer mode"
    )
    def test_runtime_readiness_rejects_symlinked_entrypoint_but_allows_venv_python_link(
        self,
    ):
        root = self.root / "runtime"
        root.mkdir()
        outside = self.root / "kometa.py"
        outside.write_text("pass\n", encoding="utf-8")
        (root / "kometa.py").symlink_to(outside)
        interpreter = root / "venv" / "bin" / "python"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.executable)

        self.assertFalse(setup._kometa_runtime_artifacts_ready(str(root)))
        (root / "kometa.py").unlink()
        (root / "kometa.py").write_text("pass\n", encoding="utf-8")
        self.assertTrue(setup._kometa_runtime_artifacts_ready(str(root)))


class KometaLaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-kometa-launch-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config_file = self.root / "operator config" / "watchlists.yml"
        self.config_file.parent.mkdir(parents=True)
        self.config_file.write_text("libraries: {}\n", encoding="utf-8")
        self.config = {
            "process_name": "Kometa",
            "config_dir": str(self.root),
            "config_file": str(self.config_file),
            "command": [
                "/kometa/venv/bin/python",
                "kometa.py",
                "--run",
                "--log-level",
                "INFO",
                "--config",
                "/old/config.yml",
            ],
            "env": {"PYTHONUNBUFFERED": "1"},
        }

    def test_launch_uses_selected_config_path_and_preserves_other_arguments(self):
        expected = [
            "/kometa/venv/bin/python",
            "kometa.py",
            "--run",
            "--log-level",
            "INFO",
            "--config",
            str(self.config_file),
        ]
        self.assertEqual(
            kometa_settings.kometa_launch_command(self.config["command"], self.config),
            expected,
        )

    def test_launch_replaces_equals_form_without_mutating_saved_command(self):
        original = ["python", "kometa.py", "--config=/old/config.yml", "--run"]
        command = kometa_settings.kometa_launch_command(original, self.config)
        self.assertEqual(
            command, ["python", "kometa.py", "--run", "--config", str(self.config_file)]
        )
        self.assertEqual(
            original, ["python", "kometa.py", "--config=/old/config.yml", "--run"]
        )

    def test_process_handler_passes_custom_config_to_spawned_kometa(self):
        from utils.processes import ProcessHandler

        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler.setup_tracker.add("Kometa")
        handler._check_immediate_exit_and_log = Mock(return_value=(True, None))
        process = Mock(pid=1234)
        process.poll.return_value = None

        def config_get(field, default=None):
            if field == "puid":
                return os.geteuid()
            if field == "pgid":
                return os.getegid()
            return default if default is not None else {}

        with (
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=("kometa", None),
            ),
            patch(
                "utils.processes.CONFIG_MANAGER.get_instance",
                return_value=self.config,
            ),
            patch("utils.processes.CONFIG_MANAGER.get", side_effect=config_get),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
            patch("utils.processes.SubprocessLogger"),
            patch("utils.processes.notify_event"),
            patch("utils.processes.subprocess.Popen", return_value=process) as spawn,
        ):
            success, error = handler.start_process("Kometa")

        self.assertTrue(success, error)
        self.assertEqual(
            spawn.call_args.args[0],
            [
                "/kometa/venv/bin/python",
                "kometa.py",
                "--run",
                "--log-level",
                "INFO",
                "--config",
                str(self.config_file),
            ],
        )


if __name__ == "__main__":
    unittest.main()
