"""Fresh automation instances never share default runtime, state or logs."""

import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from utils.arrangement_plan import project_configuration
from utils.cleanuparr_runtime import (
    CleanuparrConfigurationError,
    scope_fresh_cleanuparr_instance,
)

DEFAULTS = json.loads(
    (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
)


class CleanuparrInstanceScopeTests(unittest.TestCase):
    def test_fresh_scope_preserves_exact_hooks_and_source_without_mutating_template(
        self,
    ):
        template = copy.deepcopy(DEFAULTS["cleanuparr"]["instances"]["Default"])
        template.update(
            core_service=["decypharr", "infinidysk"],
            arr_instance_name="Audio Books",
            commit_sha="a" * 40,
            env={"HOME": "/cleanuparr/default", "OPERATOR_CHOICE": "keep"},
        )
        before = copy.deepcopy(template)
        scoped = scope_fresh_cleanuparr_instance(template, "Audio Books")
        self.assertEqual(template, before)
        self.assertEqual(scoped["core_service"], before["core_service"])
        self.assertEqual(scoped["arr_instance_name"], "Audio Books")
        self.assertEqual(scoped["commit_sha"], "a" * 40)
        self.assertEqual(scoped["process_name"], "Cleanuparr Audio Books")
        self.assertEqual(scoped["runtime_dir"], "/opt/cleanuparr/audio_books")
        self.assertEqual(scoped["config_dir"], "/cleanuparr/audio_books")
        self.assertEqual(
            scoped["config_file"], "/cleanuparr/audio_books/cleanuparr.json"
        )
        self.assertEqual(scoped["log_file"], "/log/cleanuparr-audio_books.log")
        self.assertEqual(scoped["command"], ["/opt/cleanuparr/audio_books/Cleanuparr"])
        self.assertEqual(scoped["env"]["HOME"], "/cleanuparr/audio_books")
        self.assertEqual(
            scoped["env"]["CLEANUPARR_CONFIG_PATH"], "/cleanuparr/audio_books"
        )
        self.assertEqual(scoped["env"]["OPERATOR_CHOICE"], "keep")
        scoped["core_service"].append("example")
        self.assertEqual(template["core_service"], before["core_service"])

    def test_invalid_target_names_are_not_silently_sanitized_into_another_identity(
        self,
    ):
        for name in ("", " ", "../outside", "Audio.Books", " Audio Books", "x" * 81):
            with (
                self.subTest(name=name),
                self.assertRaises(CleanuparrConfigurationError),
            ):
                scope_fresh_cleanuparr_instance({}, name)

    def test_named_setup_instances_have_distinct_runtime_state_commands_and_logs(self):
        current = copy.deepcopy(DEFAULTS)
        before = copy.deepcopy(current)
        payload = {
            "core_services": [
                {"name": "cleanuparr", "instance_name": name}
                for name in ("Debrid", "Usenet")
            ]
        }
        proposed, _ = project_configuration(payload, current, DEFAULTS)
        self.assertEqual(current, before)
        instances = proposed["cleanuparr"]["instances"]
        for field in (
            "runtime_dir",
            "config_dir",
            "config_file",
            "log_file",
            "command",
        ):
            self.assertNotEqual(instances["Debrid"][field], instances["Usenet"][field])
            self.assertNotEqual(instances["Debrid"][field], instances["Default"][field])
        for name in ("Debrid", "Usenet"):
            self.assertEqual(
                instances[name]["env"]["CLEANUPARR_CONFIG_PATH"],
                f"/cleanuparr/{name.lower()}",
            )

    def test_retained_operator_instance_custom_paths_and_environment_are_preserved(
        self,
    ):
        current = copy.deepcopy(DEFAULTS)
        custom = copy.deepcopy(DEFAULTS["cleanuparr"]["instances"]["Default"])
        custom.update(
            process_name="Audio automation",
            runtime_dir="/srv/example/program",
            config_dir="/srv/example/state",
            config_file="/srv/example/state/cleanuparr.json",
            log_file="/srv/example/logs/native.log",
            command=["/srv/example/program/Cleanuparr"],
            env={"HOME": "/srv/example/state", "OPERATOR_CHOICE": "keep"},
            core_service=["infinidysk"],
        )
        current["cleanuparr"]["instances"]["Audio Books"] = custom
        before = copy.deepcopy(custom)
        proposed, _ = project_configuration(
            {"core_services": [{"name": "cleanuparr", "instance_name": "Audio Books"}]},
            current,
            DEFAULTS,
        )
        self.assertEqual(
            proposed["cleanuparr"]["instances"]["Audio Books"],
            {**before, "enabled": True},
        )
        self.assertEqual(current["cleanuparr"]["instances"]["Audio Books"], before)

    def test_case_and_space_aliases_cannot_share_another_instance_namespace(self):
        for first, second in (
            ("Audio Books", "Audio_Books"),
            ("Usenet", "USENET"),
            ("Default", "default"),
        ):
            payload = {
                "core_services": [
                    {"name": "cleanuparr", "instance_name": first},
                    {"name": "cleanuparr", "instance_name": second},
                ]
            }
            with (
                self.subTest(first=first, second=second),
                self.assertRaisesRegex(ValueError, "another instance"),
            ):
                project_configuration(payload, DEFAULTS, DEFAULTS)

    def test_new_layout_refuses_persistence_alias_ancestor_and_cross_field_overlap(
        self,
    ):
        for state in (
            "/data/cleanuparr/audio_books",
            "/cleanuparr/audio_books/retained",
            "/opt/cleanuparr/audio_books",
        ):
            current = copy.deepcopy(DEFAULTS)
            retained = copy.deepcopy(DEFAULTS["cleanuparr"]["instances"]["Default"])
            retained.update(
                config_dir=state,
                runtime_dir="/opt/cleanuparr/retained",
                log_file="/log/retained.log",
            )
            current["cleanuparr"]["instances"]["Retained"] = retained
            payload = {
                "core_services": [
                    {"name": "cleanuparr", "instance_name": "Audio Books"}
                ]
            }

            def canonical(path):
                return "/data" + path if path.startswith("/cleanuparr/") else path

            with (
                self.subTest(state=state),
                patch("utils.arrangement_plan.os.path.realpath", side_effect=canonical),
                self.assertRaisesRegex(ValueError, "another instance"),
            ):
                project_configuration(payload, current, DEFAULTS)


if __name__ == "__main__":
    unittest.main()
