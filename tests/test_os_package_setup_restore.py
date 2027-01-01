"""Production entrypoints without controller imports or service actions."""

import ast
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def method(file, name, namespace):
    source = Path(__file__).resolve().parents[1] / "utils" / file
    node = next(
        item
        for item in ast.walk(ast.parse(source.read_text()))
        if isinstance(item, ast.FunctionDef) and item.name == name
    )
    exec(  # noqa: S102 - isolated trusted local production method
        compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"),
        namespace,
    )
    return namespace[name]


class OsPackageSetupRestoreTests(unittest.TestCase):
    def test_configure_only_unverified_runtime_never_touches_appdata(self):
        for service in ("emby", "jellyfin"):
            with (
                self.subTest(service=service),
                tempfile.TemporaryDirectory() as temporary,
            ):
                data = Path(temporary) / "appdata"
                manager = Mock()
                manager.get.return_value = {"enabled": True, "config_dir": str(data)}
                installer = Mock()
                installer.ensure_installed.return_value = (False, "not verified")
                setup = method(
                    "setup.py",
                    "setup_" + service,
                    {"CONFIG_MANAGER": manager, "logger": Mock()},
                )
                with patch(
                    "utils." + service + "." + service.capitalize() + "Installer",
                    return_value=installer,
                ):
                    self.assertEqual(
                        setup(configure_only=True), (False, "not verified")
                    )
                installer.ensure_installed.assert_called_once_with(allow_install=False)
                self.assertFalse(data.exists())

    def test_install_only_never_creates_appdata_or_display_sidecar(self):
        for service in ("emby", "jellyfin"):
            with (
                self.subTest(service=service),
                tempfile.TemporaryDirectory() as temporary,
            ):
                data = Path(temporary) / "appdata"
                manager = Mock()
                manager.get.return_value = {"enabled": True, "config_dir": str(data)}
                installer = Mock()
                installer.ensure_installed.return_value = (True, None)
                installer.binary_path.return_value = "/opt/emby-server/bin/emby-server"
                setup = method(
                    "setup.py",
                    "setup_" + service,
                    {"CONFIG_MANAGER": manager, "logger": Mock()},
                )
                with patch(
                    "utils." + service + "." + service.capitalize() + "Installer",
                    return_value=installer,
                ):
                    self.assertEqual(setup(install_only=True), (True, None))
                installer.ensure_installed.assert_called_once_with(allow_install=True)
                self.assertFalse(data.exists())

    def updater(self, service, *, current=None, running=False):
        installer = Mock()
        installer.installed_version.return_value = current
        installer.ensure_installed.return_value = (True, None)
        getattr(installer, "install_" + service + "_server").return_value = (True, None)
        setup = Mock(return_value=(True, None))
        from utils.major_updates import check_major_update

        namespace = {
            "JellyfinInstaller": lambda: installer,
            "setup_project": setup,
            "check_major_update": check_major_update,
        }
        invoke = method(
            "auto_update.py", "update_check_" + service + "_latest", namespace
        )
        name = service.title()
        handler = SimpleNamespace(
            process_names={name} if running else set(),
            setup_tracker={name},
            setup_tracker_lock=threading.RLock(),
        )
        updater = SimpleNamespace(
            logger=Mock(),
            process_handler=handler,
            start_process=Mock(return_value=(object(), None)),
            stop_process=Mock(),
            _stop_service_for_update=Mock(return_value=None),
            get_emby_latest_version=Mock(return_value=("4.10.4.0", None)),
            get_jellyfin_latest_version=Mock(return_value=("12.4+ubu2604", None)),
        )
        return installer, setup, updater, invoke, name

    def test_cold_auto_update_startup_restores_accepted_not_latest(self):
        for service in ("emby", "jellyfin"):
            with self.subTest(service=service):
                installer, setup, updater, invoke, name = self.updater(service)
                with patch("utils.emby.EmbyInstaller", return_value=installer):
                    self.assertTrue(invoke(updater, name, {}, service, None)[0])
                installer.ensure_installed.assert_called_once_with()
                updater.get_emby_latest_version.assert_not_called()
                updater.get_jellyfin_latest_version.assert_not_called()
                setup.assert_called_once_with(updater.process_handler, name)

    def test_unverified_running_service_is_never_stopped_or_replaced(self):
        for service in ("emby", "jellyfin"):
            with self.subTest(service=service):
                installer, _, updater, invoke, name = self.updater(
                    service, running=True
                )
                with patch("utils.emby.EmbyInstaller", return_value=installer):
                    self.assertFalse(invoke(updater, name, {}, service, None)[0])
                installer.ensure_installed.assert_not_called()
                updater.stop_process.assert_not_called()

    def test_explicit_emby_update_never_rewrites_source_selector(self):
        installer, _, updater, invoke, name = self.updater("emby", current="4.10.3.0")
        config = {"release_version_enabled": False, "release_version": "4.8.11.0"}
        original = dict(config)
        installer.install_emby_server.side_effect = lambda **_: (
            self.assertEqual(config, original) or True,
            None,
        )
        with patch("utils.emby.EmbyInstaller", return_value=installer):
            self.assertTrue(invoke(updater, name, config, "emby", None)[0])
        self.assertEqual(config, original)
        installer.install_emby_server.assert_called_once_with(version="4.10.4.0")
