"""Startup repair must not silently accept a new major from a moving release."""

from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import setup
from utils.major_updates import check_major_update, major_update_scope


class MajorUpdateRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "enabled": True,
            "process_name": "Tautulli",
            "config_dir": str(self.root),
            "config_file": str(self.root / "data/config.ini"),
            "log_file": str(self.root / "data/logs/tautulli.log"),
            "release_version_enabled": True,
            "release_version": "latest",
            "repo_owner": "example",
            "repo_name": "service",
            "clear_on_update": True,
        }
        self.handler = SimpleNamespace(
            setup_tracker=set(), setup_tracker_lock=threading.Lock()
        )
        self.manager = self.enterContext(patch.object(setup, "CONFIG_MANAGER"))
        self.manager.find_key_for_process.return_value = ("tautulli", None)
        self.manager.get_instance.return_value = self.config
        self.manager.get.side_effect = lambda key, default=None: (
            self.config if key == "tautulli" else default
        )
        self.enterContext(patch.object(setup, "_chown_recursive_if_needed"))
        self.api = self.enterContext(
            patch("utils.dependencies.get_api_state")
        ).return_value
        self.versions = self.enterContext(patch.object(setup, "versions"))
        self.versions.compare_versions.return_value = (
            True,
            {"current_version": "v1.8.4", "latest_version": "v2.0.0"},
        )
        self.downloader = self.enterContext(patch.object(setup, "downloader"))
        self.downloader.get_latest_release.return_value = ("v2.0.1", None)
        self.downloader.download_release_version.return_value = (True, None)
        self.marker = self.root / "version.txt"
        self.clear = self.enterContext(patch.object(setup, "clear_directory"))
        self.clear.side_effect = self.clear_runtime

    def clear_runtime(self, *args):
        self.marker.unlink(missing_ok=True)
        return True, None

    def test_hold_survives_missing_program_and_directory_clear(self):
        self.marker.write_text("v1.8.4\n")
        ok, error = setup._setup_project_inner(self.handler, "Tautulli", True, False)
        self.assertTrue(ok, error)
        self.assertEqual(
            "v2.0.0",
            self.api.set_update_status.call_args.args[1]["major_update_version"],
        )
        self.clear.assert_called_once()
        self.downloader.get_latest_release.assert_not_called()
        self.assertEqual(
            "v1.8.4",
            self.downloader.download_release_version.call_args.kwargs[
                "release_version"
            ],
        )
        self.assertEqual(
            "v1.8.4", self.versions.version_write.call_args.kwargs["version"]
        )
        self.assertEqual("latest", self.config["release_version"])

    def test_working_program_remains_untouched(self):
        self.marker.write_text("v1.8.4")
        (self.root / "Tautulli.py").write_text("working program")
        ok, error = setup._setup_project_inner(self.handler, "Tautulli", True, False)
        self.assertTrue(ok, error)
        self.clear.assert_not_called()
        self.downloader.download_release_version.assert_not_called()

    def test_unsafe_marker_fails_before_clear_or_download(self):
        original = self.root / "data.txt"
        original.write_text("v1.8.4")
        self.marker.symlink_to(original)
        ok, error = setup.setup_tautulli(self.handler, install_only=True)
        self.assertFalse(ok)
        self.assertIn("Cannot verify", error)
        self.clear.assert_not_called()
        self.downloader.download_release_version.assert_not_called()

    def test_fresh_install_uses_resolved_tag_and_exact_selection_wins(self):
        for marker, requested, expected in (
            (None, "latest", "v2.0.1"),
            ("v1.8.4", "v2.0.0", "v2.0.0"),
            ("v1.8.4", "prerelease", "v1.8.4"),
        ):
            with self.subTest(requested=requested):
                if marker:
                    self.marker.write_text(marker)
                self.config["release_version"] = requested
                ok, error = setup.setup_tautulli(self.handler, install_only=True)
                self.assertTrue(ok, error)
                self.assertEqual(
                    expected,
                    self.downloader.download_release_version.call_args.kwargs[
                        "release_version"
                    ],
                )
                self.assertEqual(
                    expected, self.versions.version_write.call_args.kwargs["version"]
                )
                self.assertEqual(requested, self.config["release_version"])
        self.downloader.get_latest_release.assert_called_once()

    def test_repair_respects_saved_sources_and_ignores_disabled_release_values(self):
        self.marker.write_text("v1.8.4")
        config = {"release_version": "v2.0.0"}
        with major_update_scope("v3.0.0"):
            check_major_update("v1.8.4", "v3.0.0")
            for flags, expected in (
                ({}, "v2.0.0"),
                ({"release_version_enabled": True}, "v2.0.0"),
                ({"release_version_enabled": False}, "v1.8.4"),
                ({"branch_enabled": True}, "v2.0.0"),
            ):
                with self.subTest(flags=flags):
                    release, error = setup._program_repair_release(
                        {**config, **flags}, self.root, "tautulli"
                    )
                    self.assertEqual(expected, release, error)
        self.config["commit_sha"] = "a" * 40
        ok, error = setup.setup_tautulli(self.handler, install_only=True)
        self.assertFalse(ok)
        self.assertIn("commit", error)
        self.clear.assert_not_called()
        self.downloader.download_release_version.assert_not_called()

    def test_regular_unversioned_markers_are_not_release_tags(self):
        for value in ("", "branch:main", "commit-123456789abc", "2026.12.1"):
            with self.subTest(value=value):
                self.marker.write_text(value)
                release, error = setup._program_repair_release(
                    self.config, self.root, "tautulli"
                )
                self.assertEqual("latest", release, error)

    def test_reviewed_release_is_scoped_to_one_repair(self):
        self.marker.write_text("v1.8.4")
        with major_update_scope("v2.0.0", process_name="Tautulli"):
            check_major_update("v1.8.4", "v2.0.0")
            selected, error = setup._program_repair_release(
                {**self.config, "process_name": "Another service"}, self.root, "pulsarr"
            )
            self.assertEqual("v1.8.4", selected, error)
            ok, error = setup.setup_tautulli(self.handler, install_only=True)
        self.assertTrue(ok, error)
        self.downloader.get_latest_release.assert_not_called()
        self.assertEqual(
            "v2.0.0",
            self.downloader.download_release_version.call_args.kwargs[
                "release_version"
            ],
        )

    def test_bootstrap_uses_old_marker_without_rewriting_disabled_selector(self):
        self.marker.write_text("1.8.4")
        self.config.update(release_version_enabled=False, release_version="v0.9.0")
        self.manager.find_key_for_process.return_value = ("maintainerr", None)
        with (
            patch.object(
                setup, "setup_release_version", return_value=(False, "offline")
            ) as install,
        ):
            ok, error = setup._setup_project_inner(
                self.handler, "Maintainerr", True, False
            )
        self.assertFalse(ok)
        self.assertEqual("offline", error)
        self.assertEqual("1.8.4", install.call_args.kwargs["resolved_release"])
        self.assertEqual("v0.9.0", self.config["release_version"])
