"""Routing selections must survive real defaults, pruning and disk reload."""

import ast
import copy
import json
from pathlib import Path
import tempfile
import unittest

from jsonschema import Draft7Validator

ROOT = Path(__file__).resolve().parents[1]


def manager_class():
    source = ROOT / "utils/config_loader.py"
    tree = ast.parse(source.read_text())
    tree.body = [
        n
        for n in tree.body
        if not (
            isinstance(n, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == "CONFIG_MANAGER" for t in n.targets
            )
        )
    ]
    namespace = {"__name__": "_helper_assignment_fixture"}
    exec(  # noqa: S102 - execute the sanitized fixture module
        compile(tree, str(source), "exec"), namespace
    )
    return namespace["ConfigManager"]


class HelperAssignmentConfigTests(unittest.TestCase):
    def test_dashboard_pin_is_a_default_not_a_source_override(self):
        cls = manager_class()
        defaults_path = ROOT / "utils/dumb_config.json"
        default_sha = json.loads(defaults_path.read_text())["dumb"]["frontend"][
            "commit_sha"
        ]
        for selection, expected in (
            ({}, default_sha),
            ({"repo_owner": "NicoCapalbo", "repo_name": "dmbdb"}, default_sha),
            ({"branch_enabled": True, "branch": "test-branch"}, ""),
            ({"release_version_enabled": True, "release_version": "v1.2.3"}, ""),
            ({"repo_owner": "custom"}, ""),
            ({"repo_name": "custom"}, ""),
            ({"config_dir": "/custom/dashboard"}, ""),
            ({"command": ["node", "other.mjs"]}, ""),
            ({"config_dir": "/dumb/frontend"}, default_sha),
            ({"commit_sha": ""}, ""),
            ({"commit_sha": "b" * 40}, "b" * 40),
            ({"repo_owner": "custom", "commit_sha": "c" * 40}, "c" * 40),
        ):
            with (
                self.subTest(selection=selection),
                tempfile.TemporaryDirectory() as folder,
            ):
                path = Path(folder) / "config.json"
                path.write_text(json.dumps({"dumb": {"frontend": selection}}))
                original = path.read_bytes()
                manager = object.__new__(cls)
                manager.file_path = str(path)
                manager.default_config_path = str(defaults_path)
                for _ in range(2):
                    manager.update_config_with_defaults()
                    saved = json.loads(path.read_text())["dumb"]["frontend"]
                    self.assertEqual(saved["commit_sha"], expected)
                    for key, value in selection.items():
                        if key != "repo_owner" or value != "NicoCapalbo":
                            self.assertEqual(saved[key], value)
                self.assertEqual(Path(str(path) + ".bak").read_bytes(), original)

    def test_dashboard_transfer_preserves_forks_pins_and_original_backup(self):
        cls = manager_class()
        for owner, name, expected in (
            ("NicoCapalbo", "dmbdb", "I-am-PUID-0"),
            ("custom", "dmbdb", "custom"),
            ("nicocapalbo", "other", "nicocapalbo"),
        ):
            with (
                self.subTest(owner=owner, name=name),
                tempfile.TemporaryDirectory() as folder,
            ):
                manager = object.__new__(cls)
                manager.file_path = str(Path(folder) / "config.json")
                manager.default_config_path = str(ROOT / "utils/dumb_config.json")
                manager.schema = json.loads(
                    (ROOT / "utils/dumb_config_schema.json").read_text()
                )
                manager._legacy_infinidysk_identity = False
                config = json.loads(Path(manager.default_config_path).read_text())
                frontend = config["dumb"]["frontend"]
                frontend.update(repo_owner=owner, repo_name=name, commit_sha="a" * 40)
                manager._atomic_write(config)
                original = Path(manager.file_path).read_bytes()
                manager.update_config_with_defaults()
                saved = json.loads(Path(manager.file_path).read_text())["dumb"][
                    "frontend"
                ]
                self.assertEqual(saved, {**frontend, "repo_owner": expected})
                if expected != owner:
                    self.assertEqual(
                        Path(manager.file_path + ".bak").read_bytes(), original
                    )

    def test_instance_choices_survive_save_reload_and_legacy_migration(self):
        cls = manager_class()
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        schema = json.loads((ROOT / "utils/dumb_config_schema.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            manager = object.__new__(cls)
            manager.file_path = str(Path(folder) / "config.json")
            manager.default_config_path = str(ROOT / "utils/dumb_config.json")
            manager.schema = schema
            manager._legacy_infinidysk_identity = False
            config = copy.deepcopy(defaults)
            for family in ("neutarr", "profilarr"):
                config[family]["instances"] = {
                    "Custom": copy.deepcopy(config[family]["instances"]["Default"])
                }
                config[family]["arr_instances"] = ["radarr.Movies"]
                del config[family]["instances"]["Custom"]["arr_instances"]
            manager._atomic_write(config)
            manager.update_config_with_defaults()
            for family in ("neutarr", "profilarr"):
                self.assertEqual(
                    ["radarr.Movies"],
                    manager.config[family]["instances"]["Custom"]["arr_instances"],
                )
                manager.config[family]["instances"]["Custom"]["arr_instances"] = []
            manager.save_config()
            manager.update_config_with_defaults()
            for family in ("neutarr", "profilarr"):
                self.assertEqual(
                    [], manager.config[family]["instances"]["Custom"]["arr_instances"]
                )
                manager.config[family]["instances"]["Custom"]["arr_instances"] = [
                    "sonarr.Series"
                ]
            manager.save_config()
            manager.update_config_with_defaults()
            for family in ("neutarr", "profilarr"):
                self.assertEqual(
                    ["sonarr.Series"],
                    manager.config[family]["instances"]["Custom"]["arr_instances"],
                )
            self.assertEqual(
                [], list(Draft7Validator(schema).iter_errors(manager.config))
            )

    def test_ambiguous_legacy_assignment_does_not_assign_multiple_instances(self):
        cls = manager_class()
        defaults = json.loads((ROOT / "utils/dumb_config.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            manager = object.__new__(cls)
            manager.file_path = str(Path(folder) / "config.json")
            manager.default_config_path = str(ROOT / "utils/dumb_config.json")
            manager._legacy_infinidysk_identity = False
            config = copy.deepcopy(defaults)
            for family in ("neutarr", "profilarr"):
                template = config[family]["instances"]["Default"]
                config[family]["instances"] = {
                    "A": copy.deepcopy(template),
                    "B": copy.deepcopy(template),
                }
                config[family]["arr_instances"] = ["radarr.Movies"]
            manager._atomic_write(config)
            manager.update_config_with_defaults()
            for family in ("neutarr", "profilarr"):
                for instance in manager.config[family]["instances"].values():
                    self.assertIsNone(instance["arr_instances"])
