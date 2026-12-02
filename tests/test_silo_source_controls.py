"""The implicit reviewed Silo source remains a manual commit selection."""

import copy
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils.auto_update import Update
from utils.silo_installer import SILO_DEFAULT_COMMIT, silo_install_selector


class SiloSourceControlTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.config = copy.deepcopy(
            json.loads((root / "utils/dumb_config.json").read_text())["silo"]
        )
        self.config.update(commit_sha="", branch_enabled=False, auto_update=True)
        self.updater = object.__new__(Update)
        self.updater.logger = Mock()
        self.updater.updating = threading.Lock()
        self.updater._safe_record_update_status = Mock()

    def test_implicit_reviewed_source_is_a_manual_commit_in_status_and_labels(self):
        self.assertEqual(
            "commit:" + SILO_DEFAULT_COMMIT, silo_install_selector(self.config)
        )
        reason = self.updater._get_update_block_reason(self.config, "silo")
        self.assertEqual("commit", reason)
        self.assertEqual(
            "commit " + SILO_DEFAULT_COMMIT[:12],
            self.updater._configured_target_label(self.config, reason, "silo"),
        )
        target = {
            "installed": False,
            "current_version": "commit-" + "a" * 12,
            "available_version": "commit-" + SILO_DEFAULT_COMMIT[:12],
            "current_commit_sha": "a" * 40,
            "commit_sha": SILO_DEFAULT_COMMIT,
        }
        with patch("utils.auto_update.silo_target_status", return_value=target):
            result = self.updater._manual_check_silo(
                "Silo Server", self.config, reason, 100, True, 24, "04:00", 200
            )
        self.assertEqual("blocked", result["status"])
        self.assertEqual("commit", result["configured_target_kind"])
        self.assertEqual(SILO_DEFAULT_COMMIT, result["available_commit_sha"])
        self.assertFalse(result["auto_update_enabled"])
        self.assertIsNone(result["next_check_at"])

    def test_implicit_commit_accepts_configured_manual_install(self):
        manager = SimpleNamespace(
            find_key_for_process=lambda name: ("silo", None),
            get_instance=lambda instance, key: self.config,
        )
        self.updater._install_configured_target = Mock(
            return_value=(True, "Installed reviewed Silo source")
        )
        with patch("utils.auto_update.CONFIG_MANAGER", manager):
            result = self.updater._manual_update_install_unprotected(
                "Silo Server", target="configured"
            )
        self.assertEqual("updated", result["status"])
        self.updater._install_configured_target.assert_called_once_with(
            "Silo Server", self.config, "silo", None, "commit"
        )

    def test_explicit_branch_and_commit_keep_their_selected_identity(self):
        self.config.update(branch_enabled=True, branch="main")
        self.assertEqual(
            "branch", self.updater._get_update_block_reason(self.config, "silo")
        )
        self.assertEqual(
            "branch main",
            self.updater._configured_target_label(self.config, "branch", "silo"),
        )
        self.config["commit_sha"] = "b" * 40
        self.assertEqual(
            "commit", self.updater._get_update_block_reason(self.config, "silo")
        )
        self.assertEqual(
            "commit " + "b" * 12,
            self.updater._configured_target_label(self.config, "commit", "silo"),
        )
