import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import generate_env_example

ROOT = Path(__file__).resolve().parents[1]


def _load_config_manager_class():
    source = (ROOT / "utils" / "config_loader.py").read_text(encoding="utf-8")
    source = source.rsplit("CONFIG_MANAGER = ConfigManager()", 1)[0]
    saved_modules = {name: sys.modules.get(name) for name in ("jsonschema", "dotenv")}

    jsonschema = types.ModuleType("jsonschema")
    jsonschema.validate = lambda *args, **kwargs: None
    jsonschema.ValidationError = type("ValidationError", (Exception,), {})
    sys.modules["jsonschema"] = jsonschema

    dotenv = types.ModuleType("dotenv")
    dotenv.load_dotenv = lambda *args, **kwargs: None
    dotenv.find_dotenv = lambda *args, **kwargs: ""
    sys.modules["dotenv"] = dotenv

    try:
        module = types.ModuleType("config_loader_under_test")
        exec(compile(source, "utils/config_loader.py", "exec"), module.__dict__)
        return module.ConfigManager
    finally:
        for name, module in saved_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


class EnvExampleGeneratorTests(unittest.TestCase):
    def test_runtime_only_prometheus_token_is_generated_outside_config_tree(self):
        config = {"puid": 1000}

        generated = generate_env_example.generate_env_example(config)

        self.assertIn("# Runtime-only Variables", generated)
        self.assertIn("DUMB_PROMETHEUS_TOKEN=", generated)
        self.assertNotIn("prometheus_token", json.dumps(config))

    def test_generate_env_example_flattens_scalars_and_collections(self):
        generated = generate_env_example.generate_env_example(
            {
                "puid": 1000,
                "dumb": {
                    "frontend": {
                        "process_name": "DUMB Frontend",
                        "origins": ["http://0.0.0.0:3005"],
                    },
                    "ui": {"sidebar": {"service_shortcuts": {}}},
                },
            }
        )

        self.assertIn("PUID=1000", generated)
        self.assertIn('DUMB_FRONTEND_PROCESS_NAME="DUMB Frontend"', generated)
        self.assertIn('DUMB_FRONTEND_ORIGINS=["http://0.0.0.0:3005"]', generated)
        self.assertIn("DUMB_UI_SIDEBAR_SERVICE_SHORTCUTS={}", generated)

    def test_managed_whisparr_profiles_are_not_environment_options(self):
        generated = generate_env_example.generate_env_example(
            {
                "whisparr": {
                    "instances": {
                        "Default": {
                            "whisparr_version": "v3",
                            "whisparr_profiles": {
                                "v2": {
                                    "initialized": True,
                                    "config_dir": "/example/v2",
                                },
                                "v3": {
                                    "initialized": True,
                                    "config_dir": "/example/v3",
                                },
                            },
                        }
                    }
                }
            }
        )
        self.assertIn("WHISPARR_INSTANCES_DEFAULT_WHISPARR_VERSION=v3", generated)
        self.assertNotIn("WHISPARR_PROFILES", generated)

    def test_env_example_is_in_sync_with_dumb_config(self):
        config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
        expected = generate_env_example.generate_env_example(config)
        current = (ROOT / ".env.example").read_text()

        self.assertEqual(current, expected)


class ConfigLoaderEnvParsingTests(unittest.TestCase):
    def setUp(self):
        config_manager = _load_config_manager_class()
        self.manager = config_manager.__new__(config_manager)

    def test_normalize_value_parses_json_lists_and_dicts(self):
        self.assertEqual(
            self.manager._normalize_value("origins", '["http://localhost:3005"]', []),
            ["http://localhost:3005"],
        )
        self.assertEqual(
            self.manager._normalize_value("env", '{"PORT":"3004"}', {}),
            {"PORT": "3004"},
        )

    def test_normalize_value_keeps_default_for_invalid_collections(self):
        self.assertEqual(
            self.manager._normalize_value(
                "origins", "http://localhost:3005", ["default"]
            ),
            ["default"],
        )
        self.assertEqual(
            self.manager._normalize_value("env", "[]", {"PORT": "3004"}),
            {"PORT": "3004"},
        )

    def test_nullable_array_env_values_follow_the_exact_dynamic_schema_path(self):
        self.manager.schema = {
            "type": "object",
            "properties": {
                "unrelated": {
                    "type": "object",
                    "properties": {"arr_instances": {"type": "array"}},
                },
                "neutarr": {
                    "type": "object",
                    "properties": {
                        "instances": {
                            "type": "object",
                            "patternProperties": {
                                "^.+$": {
                                    "type": "object",
                                    "properties": {
                                        "arr_instances": {"type": ["array", "null"]},
                                        "api_key": {"type": "string"},
                                    },
                                }
                            },
                        }
                    },
                },
            },
        }

        self.assertEqual(
            self.manager._normalize_value(
                "arr_instances",
                '["radarr.Movies"]',
                None,
                schema_path=["neutarr", "instances", "Automation", "arr_instances"],
            ),
            ["radarr.Movies"],
        )
        self.assertEqual(
            self.manager._normalize_value(
                "api_key",
                '["still a string"]',
                None,
                schema_path=["neutarr", "instances", "Automation", "api_key"],
            ),
            '["still a string"]',
        )
        path = ["neutarr", "instances", "Automation", "arr_instances"]
        self.assertEqual(
            self.manager._normalize_value("arr_instances", "[]", None, path), []
        )
        self.assertEqual(
            self.manager._normalize_value("arr_instances", "null", None, path), None
        )
        for invalid in ("not-json", "{}", '"radarr.Movies"', "1"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "must be a JSON array"):
                    self.manager._normalize_value(
                        "arr_instances", invalid, None, schema_path=path
                    )

    def test_invalid_nullable_array_env_override_stops_config_merge(self):
        self.manager.schema = {
            "type": "object",
            "properties": {
                "neutarr": {
                    "type": "object",
                    "properties": {
                        "instances": {
                            "type": "object",
                            "patternProperties": {
                                "^.+$": {
                                    "type": "object",
                                    "properties": {
                                        "arr_instances": {"type": ["array", "null"]}
                                    },
                                }
                            },
                        }
                    },
                }
            },
        }
        config = {"neutarr": {"instances": {"Automation": {"arr_instances": None}}}}
        with patch.object(self.manager, "_get_env_var", return_value="not-json"):
            with self.assertRaisesRegex(ValueError, "must be a JSON array"):
                self.manager._merge_with_env(config)

        self.assertEqual(
            config["neutarr"]["instances"]["Automation"]["arr_instances"], None
        )

    def test_explicit_property_does_not_inherit_additional_property_array_type(self):
        self.manager.schema = {
            "type": "object",
            "properties": {
                "settings": {
                    "type": "object",
                    "properties": {"scalar": {"type": "string"}},
                    "additionalProperties": {"type": "array"},
                }
            },
        }

        self.assertFalse(self.manager._schema_declares_array(["settings", "scalar"]))
        self.assertTrue(
            self.manager._schema_declares_array(["settings", "dynamic_list"])
        )

    def test_pruning_preserves_generated_and_custom_environment_values(self):
        config = {
            "env": {
                "NODE_ENV": "production",
                "ADMIN_AUTH_SECRET": "generated-admin-secret",
                "DUMB_INTEGRATION_TOKEN": "generated-integration-token",
                "CUSTOM_UPSTREAM_SETTING": "operator-value",
            }
        }
        reference = {"env": {"NODE_ENV": "production"}}

        pruned = self.manager._prune_extraneous_keys(config, reference)

        self.assertEqual(config["env"], pruned["env"])


class ConfigLoaderMigrationTests(unittest.TestCase):
    def test_adopted_native_sab_key_survives_scoped_save_and_config_reload(self):
        from utils.infinidysk_v2_sab import adopt_running_sab_key

        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["infinidysk"].update(enabled=True, runtime_generation=2)
            path = Path(temp_dir) / "dumb_config.json"
            path.write_text(json.dumps(config))
            manager = config_manager(
                file_path=str(path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )
            adopt_running_sab_key(
                manager, manager.get("infinidysk"), "fixture-preserved-native-key"
            )
            reloaded = config_manager(
                file_path=str(path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )
            self.assertEqual(
                reloaded.get("infinidysk")["env"]["INFINIDYSK__SAB__API_KEY"],
                "fixture-preserved-native-key",
            )

    def test_existing_nzbdav_config_gets_dumb_service_provider_default(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = config.pop("infinidysk")
            config["nzbdav"]["env"].pop("SERVICE_PROVIDER")
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            expected = {
                "name": "DUMB",
                "url": "https://dumbarr.com",
                "disabledFeatures": [],
            }
            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                expected,
                json.loads(manager.get("infinidysk")["env"]["SERVICE_PROVIDER"]),
            )
            self.assertEqual(
                expected,
                json.loads(persisted["nzbdav"]["env"]["SERVICE_PROVIDER"]),
            )
            self.assertTrue(Path(f"{config_path}.bak").is_file())

    def test_legacy_nzbdav_default_repository_is_migrated(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = config.pop("infinidysk")
            config["nzbdav"]["repo_owner"] = "nzbdav-dev"
            config["nzbdav"]["repo_name"] = "nzbdav"
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual("infinidysk", manager.get("infinidysk")["repo_owner"])
            self.assertEqual("infinidysk", manager.get("infinidysk")["repo_name"])
            self.assertEqual("infinidysk", persisted["nzbdav"]["repo_owner"])
            self.assertEqual("infinidysk", persisted["nzbdav"]["repo_name"])
            self.assertTrue(Path(f"{config_path}.bak").is_file())

    def test_current_nzbdav_default_repository_is_migrated_to_infinidysk(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = config.pop("infinidysk")
            config["nzbdav"]["repo_owner"] = "nzbdav"
            config["nzbdav"]["repo_name"] = "nzbdav"
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual("infinidysk", manager.get("infinidysk")["repo_owner"])
            self.assertEqual("infinidysk", manager.get("infinidysk")["repo_name"])
            self.assertEqual("infinidysk", persisted["nzbdav"]["repo_owner"])
            self.assertEqual("infinidysk", persisted["nzbdav"]["repo_name"])
            self.assertTrue(Path(f"{config_path}.bak").is_file())

    def test_clyde_repository_upgrade_preserves_existing_identity_and_source_choices(
        self,
    ):
        manager_class = _load_config_manager_class()
        for selector in (
            {"release_version_enabled": True, "release_version": "v0.6.07"},
            {"branch_enabled": True, "branch": "dev"},
            {"commit_sha": "a" * 40},
        ):
            with self.subTest(selector=selector), tempfile.TemporaryDirectory() as tmp:
                config = json.loads((ROOT / "utils/dumb_config.json").read_text())
                cli = config["cli_debrid"]
                cli.update(
                    selector,
                    repo_name="cli_debrid",
                    enabled=True,
                    port=5917,
                    battery_mode="standalone",
                )
                cli.pop("mount_backend")
                cli["env"]["USER_DB_CONTENT"] = "/reserved/retained/data"
                config["cli_battery"]["enabled"] = True
                before = json.loads(json.dumps(config))
                path = Path(tmp) / "config.json"
                path.write_text(json.dumps(config))
                manager = manager_class(
                    file_path=str(path),
                    schema_path=str(ROOT / "utils/dumb_config_schema.json"),
                )
                retained = manager.get("cli_debrid")
                self.assertEqual("clyde", retained["repo_name"])
                self.assertEqual("auto", retained["mount_backend"])
                for key, value in before["cli_debrid"].items():
                    if key != "repo_name":
                        self.assertEqual(value, retained[key], key)
                self.assertEqual(before["cli_battery"], manager.get("cli_battery"))
                self.assertEqual(
                    before, json.loads(Path(str(path) + ".bak").read_text())
                )
                second = manager_class(
                    file_path=str(path),
                    schema_path=str(ROOT / "utils/dumb_config_schema.json"),
                )
                self.assertEqual(retained, second.get("cli_debrid"))

    def test_clyde_upgrade_keeps_custom_repository(self):
        manager_class = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as tmp:
            config = json.loads((ROOT / "utils/dumb_config.json").read_text())
            config["cli_debrid"].update(
                repo_owner="example-maintainer", repo_name="cli_debrid"
            )
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(config))
            manager = manager_class(
                file_path=str(path),
                schema_path=str(ROOT / "utils/dumb_config_schema.json"),
            )
            self.assertEqual(
                "example-maintainer", manager.get("cli_debrid")["repo_owner"]
            )
            self.assertEqual("cli_debrid", manager.get("cli_debrid")["repo_name"])

    def test_custom_nzbdav_repository_is_preserved(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = config.pop("infinidysk")
            config["nzbdav"]["repo_owner"] = "example-maintainer"
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                "example-maintainer", manager.get("infinidysk")["repo_owner"]
            )
            self.assertIn("nzbdav", persisted)
            self.assertNotIn("infinidysk", persisted)

    def test_obsolete_nzbdav_prebuilt_preference_is_pruned(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = config.pop("infinidysk")
            config["nzbdav"]["prefer_prebuilt_release"] = False
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertNotIn("prefer_prebuilt_release", manager.get("infinidysk"))
            self.assertNotIn("prefer_prebuilt_release", persisted["nzbdav"])

    def test_legacy_identity_and_dependency_tokens_stay_legacy_on_disk(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = config.pop("infinidysk")
            config["radarr"]["instances"]["Default"]["core_service"] = "nzbdav"
            config["rclone"]["instances"]["RealDebrid"]["key_type"] = "nzbdav"
            config["zurg"]["instances"]["RealDebrid"]["core_service"] = "nzbdav"
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )
            manager.save_config()

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(manager.uses_legacy_infinidysk_identity())
            self.assertIn("infinidysk", manager.config)
            self.assertNotIn("nzbdav", manager.config)
            self.assertEqual(
                "infinidysk",
                manager.config["radarr"]["instances"]["Default"]["core_service"],
            )
            self.assertIn("nzbdav", persisted)
            self.assertNotIn("infinidysk", persisted)
            self.assertEqual(
                "nzbdav",
                persisted["radarr"]["instances"]["Default"]["core_service"],
            )
            self.assertEqual(
                "nzbdav",
                persisted["rclone"]["instances"]["RealDebrid"]["key_type"],
            )
            self.assertEqual(
                "nzbdav",
                manager.config["zurg"]["instances"]["RealDebrid"]["core_service"],
            )
            self.assertEqual(
                "nzbdav",
                persisted["zurg"]["instances"]["RealDebrid"]["core_service"],
            )

    def test_legacy_plural_core_services_map_combined_tokens(self):
        config_manager = _load_config_manager_class()

        mapped = config_manager._map_infinidysk_tokens(
            {
                "profilarr": {
                    "instances": {
                        "Combined": {"core_services": ["decypharr, nzbdav", "altmount"]}
                    }
                }
            },
            "infinidysk",
        )

        self.assertEqual(
            ["decypharr,infinidysk", "altmount"],
            mapped["profilarr"]["instances"]["Combined"]["core_services"],
        )

    def test_both_service_keys_are_rejected_without_guessing(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["nzbdav"] = dict(config["infinidysk"])
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "both 'infinidysk' and 'nzbdav'"):
                config_manager(
                    file_path=str(config_path),
                    schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
                )

    def test_bazarr_legacy_config_path_is_persisted(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["bazarr"]["config_file"] = "/bazarr/data/config.yaml"
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                manager.get("bazarr")["config_file"],
                "/bazarr/data/config/config.yaml",
            )
            self.assertEqual(
                persisted["bazarr"]["config_file"],
                "/bazarr/data/config/config.yaml",
            )

    def test_mediastorm_process_name_is_canonicalized(self):
        config_manager = _load_config_manager_class()
        with tempfile.TemporaryDirectory() as temp_dir:
            config = json.loads((ROOT / "utils" / "dumb_config.json").read_text())
            config["mediastorm"]["process_name"] = "Media" + "Storm"
            config_path = Path(temp_dir) / "dumb_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            manager = config_manager(
                file_path=str(config_path),
                schema_path=str(ROOT / "utils" / "dumb_config_schema.json"),
            )

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(manager.get("mediastorm")["process_name"], "mediastorm")
            self.assertEqual(persisted["mediastorm"]["process_name"], "mediastorm")


if __name__ == "__main__":
    unittest.main()
