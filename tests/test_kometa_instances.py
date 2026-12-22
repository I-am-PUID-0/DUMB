import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils.kometa_settings import new_kometa_instance, validate_kometa_instances
from utils.arrangement_plan import project_configuration


class KometaInstanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "config.json"
        self.defaults = json.loads(
            (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
        )
        self.template = self.defaults["kometa"]["instances"]["Default"]

    def test_upgrade_preserves_default_and_legacy_environment(self):
        from tests.test_cleanuparr_transition_persistence import (
            load_real_config_manager,
        )

        ConfigManager = load_real_config_manager()
        legacy = copy.deepcopy(self.defaults)
        legacy["kometa"] = dict(
            self.template,
            process_name="My Kometa",
            config_file="/kometa/local.yml",
            env={"CUSTOM": "kept"},
        )
        self.path.write_text(json.dumps(legacy))
        with patch.dict("os.environ", {"KOMETA_ENABLED": "true"}):
            manager = ConfigManager(file_path=str(self.path))
        default = manager.get_instance("Default", "kometa")
        self.assertTrue(default["enabled"])
        self.assertEqual(default["config_file"], "/kometa/local.yml")
        self.assertEqual(default["env"]["CUSTOM"], "kept")
        self.assertEqual(
            manager.find_key_for_process("My Kometa"), ("kometa", "Default")
        )
        self.assertEqual(json.loads(Path(str(self.path) + ".bak").read_text()), legacy)

    def test_separate_instances_and_default_only_onboarding(self):
        current = copy.deepcopy(self.defaults)
        instances = current["kometa"]["instances"]
        for name in ("Movies", "Shows"):
            instances[name] = new_kometa_instance(
                self.template, name, "06:15", self.root
            )
            instances[name]["enabled"] = True
        validate_kometa_instances(instances)
        self.assertEqual(instances["Movies"]["command"][-2:], ["--times", "06:15"])
        self.assertNotEqual(
            instances["Movies"]["config_file"], instances["Shows"]["config_file"]
        )
        proposed, _ = project_configuration(
            {"optional_services": ["kometa"]}, current, self.defaults
        )
        self.assertTrue(proposed["kometa"]["instances"]["Default"]["enabled"])
        self.assertEqual(proposed["kometa"]["instances"]["Movies"], instances["Movies"])
        instances["Shows"]["config_dir"] = instances["Movies"]["config_dir"]
        with self.assertRaises(ValueError):
            validate_kometa_instances(instances)

    def test_create_rejects_unsafe_names_and_invalid_times(self):
        for name, time in [
            ("../bad", "00:00"),
            ("default", "04:00"),
            ("Movies", "24:00"),
        ]:
            with self.assertRaises(ValueError):
                new_kometa_instance(self.template, name, time, self.root)

    def test_reset_retains_schedule_and_paths_without_renaming_upstream(self):
        from types import SimpleNamespace
        from utils.service_reset import _apply_config_reset

        current = copy.deepcopy(self.defaults)
        instances = current["kometa"]["instances"]
        original = new_kometa_instance(self.template, "Movies", "04:15", self.root)
        instances["Movies"] = dict(original, enabled=True, auto_update=True)
        manager = SimpleNamespace(
            config=current,
            find_key_for_process=lambda _: ("kometa", "Movies"),
            save_config=lambda: None,
        )
        _apply_config_reset(
            manager,
            {"process_name": "Kometa Movies", "config_action": "reset_to_defaults"},
            self.defaults,
        )
        self.assertEqual(instances["Movies"], original)

    def test_named_optional_selection_is_scoped_and_repeatable(self):
        self.defaults["data_root"] = str(self.root)
        rows = [
            {"instance_name": "Films", "schedule": "02:00"},
            {"instance_name": "TV", "schedule": "06:15"},
        ]
        payload = {
            "optional_services": ["kometa"],
            "optional_service_options": {
                "kometa": {"instances": rows, "auto_update": True}
            },
        }
        proposed, resources = project_configuration(
            payload, self.defaults, self.defaults
        )
        self.assertEqual([r["id"] for r in resources], ["kometa.Films", "kometa.TV"])
        self.assertTrue(proposed["kometa"]["instances"]["TV"]["auto_update"])
        self.assertFalse(proposed["kometa"]["instances"]["Default"]["auto_update"])
        self.assertFalse(proposed["kometa"]["instances"]["Default"]["enabled"])
        self.assertEqual(proposed["kometa"]["instances"]["TV"]["command"][-1], "06:15")
        self.assertEqual(
            project_configuration(payload, proposed, self.defaults)[0], proposed
        )
        for invalid in (
            [],
            rows + [dict(rows[0], instance_name="films")],
            [dict(rows[0], schedule="25:05")],
            [dict(rows[0], config_file="/tmp/unsafe")],
        ):
            payload["optional_service_options"]["kometa"]["instances"] = invalid
            with self.assertRaises(ValueError):
                project_configuration(payload, self.defaults, self.defaults)
