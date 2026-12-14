"""Native Arr updates qualify candidates before stopping active processes."""

import threading
import unittest
from unittest.mock import Mock, patch

from utils.auto_update import Update


class ArrRuntimeUpdateTests(unittest.TestCase):
    def setUp(self):
        self.updater = object.__new__(Update)
        self.updater.logger = Mock()
        self.updater.process_handler = Mock(
            process_names={"Sonarr"},
            setup_tracker={"Sonarr"},
            setup_tracker_lock=threading.Lock(),
        )
        self.updater.stop_process = Mock(return_value=True)
        self.updater.start_process = Mock(return_value=(Mock(), None))
        self.config = {"install_dir": "/opt/sonarr", "config_dir": "/data/sonarr"}
        self.installer = Mock(release_selector=None)
        self.installer.get_latest_version.return_value = ("4.2.0.0", None)
        self.enterContext(
            patch("utils.auto_update.ArrInstaller", return_value=self.installer)
        )
        versions = Mock()
        versions.read_arr_version_from_dir.return_value = ("4.1.0.0", None)
        self.enterContext(patch("utils.auto_update.Versions", return_value=versions))
        self.configure = self.enterContext(
            patch("utils.auto_update.setup_project", return_value=(True, None))
        )

    def test_candidate_failure_keeps_running_process_and_setup_tracker(self):
        self.installer.install.return_value = (False, "candidate failed")
        success, error = self.updater.update_check_arr_latest(
            "Sonarr", self.config, "sonarr", "main"
        )
        self.assertFalse(success)
        self.assertIn("candidate failed", error)
        self.updater.stop_process.assert_not_called()
        self.updater.start_process.assert_not_called()
        self.assertEqual({"Sonarr"}, self.updater.process_handler.setup_tracker)

    def test_validated_candidate_stops_only_at_activation(self):
        def install(**options):
            self.updater.stop_process.assert_not_called()
            self.assertEqual({"Sonarr"}, self.updater.process_handler.setup_tracker)
            options["before_activate"]()
            return True, None

        self.installer.install.side_effect = install
        success, error = self.updater.update_check_arr_latest(
            "Sonarr", self.config, "sonarr", "main"
        )
        self.assertTrue(success, error)
        self.updater.stop_process.assert_called_once_with("Sonarr")
        self.updater.start_process.assert_called_once()
        self.assertEqual(set(), self.updater.process_handler.setup_tracker)

    def test_failed_activation_restarts_previous_runtime_after_program_rollback(self):
        def install(**options):
            options["before_activate"]()
            return False, "activation rolled back"

        self.installer.install.side_effect = install
        success, error = self.updater.update_check_arr_latest(
            "Sonarr", self.config, "sonarr", "main"
        )
        self.assertFalse(success)
        self.assertIn("activation rolled back", error)
        self.updater.start_process.assert_called_once_with(
            "Sonarr", self.config, "sonarr", "main"
        )
        self.configure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
