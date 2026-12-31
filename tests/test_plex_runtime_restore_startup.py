"""Exercise the real updater branch without starting or changing Plex."""

import ast
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from utils.major_updates import check_major_update


class PlexRuntimeRestoreStartupTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "utils/auto_update.py"
        tree = ast.parse(source.read_text())
        method = next(
            item
            for item in ast.walk(tree)
            if isinstance(item, ast.FunctionDef) and item.name == "update_check_plex"
        )
        self.installer = Mock()
        self.installer.installed_version.return_value = None
        self.installer.normalize_version.side_effect = lambda value: value
        self.installer.install_plex_media_server.return_value = (True, None)
        self.setup = Mock(return_value=(True, None))
        namespace = {
            "PlexInstaller": lambda: self.installer,
            "setup_project": self.setup,
            "check_major_update": check_major_update,
        }
        exec(  # noqa: S102 - isolated trusted production method, no runtime imports
            compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"),
            namespace,
        )
        self.method = namespace["update_check_plex"]
        self.handler = SimpleNamespace(
            process_names=set(),
            setup_tracker={"Plex Media Server"},
            setup_tracker_lock=threading.RLock(),
        )
        self.updater = SimpleNamespace(
            logger=Mock(),
            process_handler=self.handler,
            start_process=Mock(return_value=(object(), None)),
            stop_process=Mock(),
            _stop_service_for_update=Mock(return_value=None),
        )

    def invoke(self, config=None):
        return self.method(
            self.updater, "Plex Media Server", config or {}, "plex", None
        )

    def test_cold_auto_update_startup_restores_accepted_target_not_latest(self):
        self.assertTrue(self.invoke()[0])
        self.installer.install_plex_media_server.assert_called_once_with(
            version=None, restore_accepted=True
        )
        self.installer.check_for_update.assert_not_called()
        self.setup.assert_called_once_with(self.handler, "Plex Media Server")

    def test_explicit_pin_is_preserved_during_missing_runtime_repair(self):
        self.assertTrue(self.invoke({"pinned_version": "1.2.3-build"})[0])
        self.installer.install_plex_media_server.assert_called_once_with(
            version="1.2.3-build", restore_accepted=True
        )

    def test_unverified_running_service_is_never_reinstalled_or_stopped(self):
        self.handler.process_names.add("Plex Media Server")
        success, error = self.invoke()
        self.assertFalse(success)
        self.assertIn("running Plex installation", error)
        self.installer.install_plex_media_server.assert_not_called()
        self.updater.start_process.assert_not_called()
        self.updater.stop_process.assert_not_called()

    def test_existing_runtime_update_keeps_explicit_update_selection(self):
        self.installer.installed_version.return_value = "1.2.3-old"
        self.installer.check_for_update.return_value = (
            True,
            {"current_version": "1.2.3-old", "latest_version": "1.2.4-new"},
        )
        self.assertTrue(self.invoke()[0])
        self.installer.install_plex_media_server.assert_called_once_with(
            version="1.2.4-new"
        )


if __name__ == "__main__":
    unittest.main()
