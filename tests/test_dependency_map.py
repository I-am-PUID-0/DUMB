import unittest

from utils.core_services import (
    get_core_services,
    has_core_service,
    normalize_core_services,
)
from utils.dependency_map import (
    build_conditional_dependency_map,
    filter_conditional_deps_for_instance,
)


class CoreServiceNormalizationTests(unittest.TestCase):
    def test_normalize_core_services_accepts_strings_and_sequences(self):
        self.assertEqual(
            normalize_core_services([" Decypharr ", "nzbdav, zurg", None, 42]),
            ["decypharr", "infinidysk", "zurg"],
        )
        self.assertEqual(
            normalize_core_services("decypharr, nzbdav"), ["decypharr", "infinidysk"]
        )

    def test_get_core_services_merges_and_deduplicates_legacy_and_plural_fields(self):
        config = {
            "core_service": "Decypharr",
            "core_services": ["decypharr", "InfiniDysk, zurg"],
        }

        self.assertEqual(get_core_services(config), ["decypharr", "infinidysk", "zurg"])
        self.assertTrue(has_core_service(config, "NZBDAV"))
        self.assertFalse(has_core_service(config, "riven"))


class ConditionalDependencyMapTests(unittest.TestCase):
    def _build(self, config):
        return build_conditional_dependency_map(lambda key: config.get(key, {}))

    def test_media_and_arr_dependencies_are_added_only_for_enabled_instances(self):
        deps = self._build(
            {
                "plex": {"enabled": True},
                "jellyfin": {"enabled": False},
                "sonarr": {"instances": {"main": {"enabled": True}}},
                "radarr": {"instances": {"movies": {"enabled": False}}},
                "whisparr": {"instances": {"adult": {"enabled": True}}},
            }
        )

        self.assertEqual(deps["tautulli"], {"plex"})
        self.assertEqual(deps["seerr"], {"plex"})
        self.assertEqual(deps["prowlarr"], {"sonarr", "whisparr"})
        self.assertEqual(deps["profilarr"], {"sonarr", "whisparr"})
        self.assertEqual(deps["bazarr"], {"sonarr"})

    def test_neutarr_depends_only_on_arr_instances_with_use_neutarr(self):
        deps = self._build(
            {
                "sonarr": {
                    "instances": {"main": {"enabled": True, "use_neutarr": True}}
                },
                "radarr": {
                    "instances": {"movies": {"enabled": True, "use_neutarr": False}}
                },
                "whisparr": {
                    "instances": {"adult": {"enabled": False, "use_neutarr": True}}
                },
            }
        )

        self.assertEqual(deps["neutarr"], {"sonarr"})

    def test_arr_postgres_adds_postgres_dependency_only_when_explicitly_enabled(self):
        deps = self._build(
            {
                "sonarr": {
                    "instances": {"main": {"enabled": True, "postgres_enabled": True}}
                },
                "radarr": {
                    "instances": {
                        "movies": {"enabled": True, "postgres_enabled": False},
                        "legacy": {"enabled": True},
                    }
                },
                "lidarr": {
                    "instances": {"music": {"enabled": True, "postgres_enabled": True}}
                },
                "prowlarr": {
                    "instances": {
                        "indexers": {"enabled": True, "postgres_enabled": True}
                    }
                },
                "whisparr": {
                    "instances": {"adult": {"enabled": True, "postgres_enabled": True}}
                },
            }
        )

        self.assertIn("postgres", deps["sonarr"])
        self.assertIn("postgres", deps["lidarr"])
        self.assertIn("postgres", deps["prowlarr"])
        self.assertIn("postgres", deps["whisparr"])
        self.assertNotIn("postgres", deps.get("radarr", set()))

    def test_aiostreams_waits_for_its_managed_postgres_endpoint(self):
        deps = self._build(
            {
                "postgres": {"enabled": True, "host": "127.0.0.1", "port": 5433},
                "aiostreams": {
                    "enabled": True,
                    "database_uri": "postgresql://reserved:reserved@localhost:5433/streams",
                },
            }
        )
        self.assertEqual({"postgres"}, deps.get("aiostreams", set()))

    def test_mediastorm_has_managed_postgres_dependency(self):
        deps = self._build({"mediastorm": {"enabled": True}})

        self.assertEqual(deps["mediastorm"], {"postgres"})

    def test_cli_debrid_waits_for_enabled_standalone_battery(self):
        enabled = self._build({"cli_battery": {"enabled": True}})
        disabled = self._build({"cli_battery": {"enabled": False}})

        self.assertIn("cli_battery", enabled["cli_debrid"])
        self.assertNotIn("cli_battery", disabled.get("cli_debrid", set()))

    def test_dual_backend_services_depend_on_postgres_only_after_opt_in(self):
        deps = self._build(
            {
                "bazarr": {"enabled": True, "postgres_enabled": True},
                "infinidysk": {"enabled": True, "postgres_enabled": True},
                "pulsarr": {"enabled": True, "postgres_enabled": False},
                "altmount": {"enabled": False, "postgres_enabled": True},
                "seerr": {
                    "instances": {
                        "main": {"enabled": True, "postgres_enabled": True},
                        "sqlite": {"enabled": True, "postgres_enabled": False},
                    }
                },
            }
        )

        self.assertEqual(deps["bazarr"], {"postgres"})
        self.assertEqual(deps["infinidysk"], {"postgres"})
        self.assertEqual(deps["seerr"], {"postgres"})
        self.assertNotIn("postgres", deps.get("pulsarr", set()))
        self.assertNotIn("postgres", deps.get("altmount", set()))

    def test_rclone_dependencies_include_provider_flags_and_core_service_links(self):
        deps = self._build(
            {
                "rclone": {
                    "instances": {
                        "zurg": {"enabled": True, "zurg_enabled": True},
                        "decypharr": {"enabled": True, "decypharr_enabled": True},
                        "usenet": {"enabled": True, "core_service": "infinidysk"},
                        "disabled": {"enabled": False, "key_type": "infinidysk"},
                    }
                }
            }
        )

        self.assertEqual(deps["rclone"], {"zurg", "decypharr", "infinidysk"})

    def test_filter_conditional_deps_for_rclone_instance_replaces_aggregate_union(self):
        aggregate = {
            "rclone": {"zurg", "decypharr", "infinidysk"},
            "prowlarr": {"sonarr"},
        }

        filtered = filter_conditional_deps_for_instance(
            aggregate,
            "rclone",
            {"enabled": True, "key_type": "infinidysk"},
        )

        self.assertEqual(filtered["rclone"], {"infinidysk"})
        self.assertEqual(filtered["prowlarr"], {"sonarr"})

        no_provider = filter_conditional_deps_for_instance(
            aggregate, "rclone", {"enabled": True}
        )
        self.assertNotIn("rclone", no_provider)


if __name__ == "__main__":
    unittest.main()
