"""Clyde build preparation stays controller-owned and source-scoped."""

import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import processes, setup

BUILD_HELPERS = (
    "clyde_supervisor_setup",
    "clyde_engine_build",
    "clyde_dependency_repair",
    "clyde_lxml_setup",
)


class ClydeBuildIdentityTests(unittest.TestCase):
    def spawn_arguments(self, process_name, *, configured=False):
        config = {"command": [sys.executable, "-c", "pass"], "config_dir": "/tmp"}
        manager = Mock()
        manager.get.side_effect = lambda key, default=None: {
            "puid": 1000,
            "pgid": 1000,
        }.get(key, default)
        manager.find_key_for_process.return_value = (
            ("fixture", None) if configured else (None, None)
        )
        manager.get_instance.return_value = config if configured else {}
        with patch.object(processes.ProcessHandler, "_write_startup_state"):
            handler = object.__new__(processes.ProcessHandler)
            handler.init_attributes(Mock())
        handler.setup_tracker.add(process_name)
        handler._check_immediate_exit_and_log = Mock(return_value=(True, None))
        handler._update_running_processes_file = Mock()
        child = Mock(pid=12345)
        with (
            patch.object(processes, "CONFIG_MANAGER", manager),
            patch.object(processes.subprocess, "Popen", return_value=child) as spawn,
            patch.object(processes, "SubprocessLogger"),
            patch.object(
                processes,
                "_process_identity",
                return_value={"user": 1000, "group": 1000},
            ) as identity,
            patch("utils.infinidysk_v2_arr_sync.schedule_arr_sync"),
        ):
            success, error = handler._start_process_admitted(
                process_name,
                config_dir="/tmp",
                command=config["command"],
                suppress_logging=True,
            )
        self.assertTrue(success, error)
        return spawn.call_args.kwargs, identity

    def test_clyde_build_helpers_retain_the_controller_identity(self):
        for helper in BUILD_HELPERS:
            with self.subTest(helper=helper):
                arguments, identity = self.spawn_arguments(helper)
                identity.assert_not_called()
                self.assertNotIn("user", arguments)
                self.assertNotIn("group", arguments)
                self.assertNotIn("extra_groups", arguments)

    def test_normal_configured_runtime_still_uses_the_service_identity(self):
        arguments, identity = self.spawn_arguments("Fixture runtime", configured=True)
        identity.assert_called_once_with(1000, 1000)
        self.assertEqual((1000, 1000), (arguments["user"], arguments["group"]))

    def test_unrecognized_helper_name_does_not_gain_controller_identity(self):
        arguments, identity = self.spawn_arguments("clyde_unrecognized_helper")
        identity.assert_called_once_with(1000, 1000)
        self.assertEqual(1000, arguments["user"])


class ClydeBuildScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        for leaf in ("utilities", "engine/cmd/clid-engine", "cli_battery/app"):
            (self.source / leaf).mkdir(parents=True, exist_ok=True)
        for relative, content in {
            "main.py": "pass\n",
            "utilities/builtin_engine.py": (
                "def startup(settings=None): pass\n"
                "def control(action): pass\n"
                "def state(): pass\n"
                "def config_path(): pass\n"
                "def cache_dir(settings): pass\n"
                "def mount_path(settings): pass\n"
            ),
            "engine/go.mod": "module example.invalid/fixture\n",
            "engine/cmd/clid-engine/main.go": "package main\n",
            "cli_battery/app/__init__.py": "from .direct_api import DirectAPI\n",
            "cli_battery/app/direct_api.py": "class DirectAPI: pass\n",
        }.items():
            (self.source / relative).write_text(content)
        self.config = {
            "repo_owner": "godver3",
            "repo_name": "clyde",
            "config_dir": str(self.source),
            "command": [str(self.source / "venv/bin/python"), "main.py"],
            "release_version_enabled": False,
            "branch_enabled": False,
            "commit_sha": "",
        }

    def prepare(self, **changes):
        config = {**self.config, **changes}
        before = copy.deepcopy(config)
        handler = Mock()
        handler.start_process.return_value = (True, None)
        handler.returncode = 0
        cache = self.root / "cache"
        with (
            patch.object(setup.CONFIG_MANAGER, "get", return_value=config),
            patch.object(setup, "shared_cache_path", return_value=str(cache)),
            patch.object(setup, "_prepare_shared_build_cache"),
        ):
            success, error = setup.setup_python_environment(
                handler, "cli_debrid", str(self.source)
            )
        self.assertTrue(success, error)
        self.assertEqual(config, before)
        return {call.args[0]: call for call in handler.start_process.call_args_list}

    def test_current_managed_official_source_prepares_supervisor_and_cgo_engine(self):
        calls = self.prepare()
        supervisor = calls["clyde_supervisor_setup"]
        self.assertEqual(
            supervisor.args[2],
            [
                str(self.source / "venv/bin/python"),
                "-m",
                "pip",
                "install",
                "--upgrade",
                "supervisor==4.3.0",
            ],
        )
        engine = calls["clyde_engine_build"]
        self.assertEqual(engine.kwargs["env"]["CGO_ENABLED"], "1")
        self.assertEqual(engine.args[2][0], "/bin/bash")
        self.assertEqual(
            Path(engine.args[2][1]),
            Path(setup.__file__).with_name("build_mount_helper.sh"),
        )
        self.assertEqual(engine.args[2][2:4], ["clyde", str(self.source / "engine")])
        self.assertEqual(engine.args[2][-1], "./cmd/clid-engine")
        self.assertEqual(
            engine.args[2][engine.args[2].index("-o") + 1],
            str(self.source / "bin/clid-engine"),
        )
        for helper in BUILD_HELPERS:
            self.assertIn(helper, calls)
        self.assertIn("python_dependency_check", calls)

    def test_custom_fork_unrelated_engine_module_is_not_forced_through_clyde_build(
        self,
    ):
        (self.source / "engine/cmd/clid-engine/main.go").unlink()
        calls = self.prepare(repo_owner="example-maintainer", repo_name="custom-app")
        self.assertTrue((self.source / "engine/go.mod").is_file())
        for helper in BUILD_HELPERS:
            self.assertNotIn(helper, calls)
        self.assertFalse((self.source / "bin").exists())
        self.assertIn("python_dependency_check", calls)

    def test_custom_launch_command_and_legacy_source_keep_their_dependency_environment(
        self,
    ):
        for changes in (
            {"command": [str(self.source / "venv/bin/python"), "custom.py"]},
            {"release_version_enabled": True, "release_version": "v0.6.07"},
        ):
            with self.subTest(changes=changes):
                if changes.get("release_version"):
                    (self.source / "utilities/builtin_engine.py").unlink()
                calls = self.prepare(**changes)
                for helper in BUILD_HELPERS:
                    self.assertNotIn(helper, calls)
                self.assertIn("python_dependency_check", calls)


if __name__ == "__main__":
    unittest.main()
