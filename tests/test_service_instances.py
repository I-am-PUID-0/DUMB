import copy
import unittest

from utils import arrangement_connections, arrangement_helpers
from utils.service_instances import Action, Provider, ServiceInstance, inventory


class ServiceInstancesTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "sonarr": {"instances": {"Movies": {"enabled": True}}},
            "radarr": {
                "instances": {
                    "Movies": {
                        "enabled": True,
                        "process_name": "Same",
                        "api_key": "private-marker",
                    },
                    "Off": {"enabled": False},
                    "Other.4K": {"enabled": True, "process_name": "Same"},
                }
            },
            "lidarr": {"instances": {"Music": {"enabled": True}}},
        }
        self.families = ("radarr", "sonarr")
        self.remote = ServiceInstance(Provider.EXTERNAL_API, "radarr", "Movies")

    def test_local_and_remote_keys_are_disjoint_and_stable(self):
        rows = inventory(self.config, self.families, enrolled=[self.remote])
        self.assertEqual(
            rows,
            (
                ServiceInstance(Provider.LOCAL, "radarr", "Movies"),
                ServiceInstance(Provider.LOCAL, "radarr", "Other.4K"),
                ServiceInstance(Provider.LOCAL, "sonarr", "Movies"),
                self.remote,
            ),
        )
        self.assertNotIn("private-marker", repr(rows))
        instances = self.config["radarr"]["instances"]
        instances["Movies"]["process_name"] = "Renamed"
        instances["Movies"]["port"] = 9000
        self.config["radarr"]["instances"] = dict(reversed(instances.items()))
        refreshed = inventory(
            self.config, reversed(self.families), enrolled=[self.remote]
        )
        self.assertCountEqual(rows, refreshed)
        self.assertEqual(len(set(rows)), 4)

    def test_rejects_ambiguous_enrollment_even_across_family_filters(self):
        for conflict in (
            self.remote,
            ServiceInstance(Provider.EXTERNAL_API, "sonarr", "Movies"),
            ServiceInstance(Provider.LOCAL, "radarr", "Other"),
        ):
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                inventory({}, ["radarr"], enrolled=[self.remote, conflict])
        for bad in (None, "", "  ", 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ServiceInstance(Provider.EXTERNAL_API, "sonarr", bad)
        with self.assertRaises(ValueError):
            ServiceInstance("local", "radarr", "Movies")

    def test_grants_and_support_cannot_override_provider_boundary(self):
        local = inventory(self.config, self.families)[0]
        self.assertEqual(local.actions(supported=Action, granted=Action), set(Action))
        self.assertEqual(
            self.remote.actions(supported=Action, granted=Action),
            {Action.INSPECT, Action.CONFIGURE},
        )
        for row in (local, self.remote):
            self.assertFalse(row.actions(supported=Action, granted=[]))
            self.assertFalse(row.actions(supported=[], granted=Action))
            self.assertEqual(
                row.actions(
                    supported=[Action.INSPECT, Action.CONFIGURE],
                    granted=[Action.INSPECT, Action.UPDATE],
                ),
                {Action.INSPECT},
            )

    def test_existing_consumers_keep_selections_order_and_labels(self):
        payload = {
            "arrangement": {
                "values": {
                    "setup::external_arrs": [
                        {
                            "id": "Movies",
                            "service_key": "radarr",
                            "label": "Same",
                            "api_key": "private-marker",
                        }
                    ]
                }
            }
        }
        before = copy.deepcopy((self.config, payload))
        for adapter, source, extra in (
            (arrangement_connections, "seerr", []),
            (arrangement_helpers, "profilarr", []),
            (
                arrangement_helpers,
                "prowlarr",
                [{"value": "lidarr.Music", "label": "Lidarr — Music"}],
            ),
        ):
            with self.subTest(source=source):
                fields = adapter.schema_fields({"id": source}, self.config, payload)
                options = next(
                    field["options"]
                    for field in fields
                    if field["key"] == source + "::arr_instances"
                )
                self.assertEqual(
                    options,
                    [
                        {"value": "radarr.Movies", "label": "Radarr — Movies"},
                        {"value": "radarr.Other.4K", "label": "Radarr — Other.4K"},
                        {"value": "sonarr.Movies", "label": "Sonarr — Movies"},
                        *extra,
                        {
                            "value": "external_arr.Movies",
                            "label": "Same (external radarr)",
                        },
                    ],
                )
        self.assertEqual((self.config, payload), before)
        self.assertEqual(len(inventory(self.config, self.families)), 3)

    def test_legacy_blank_instance_keys_do_not_block_other_targets(self):
        config = {
            "radarr": {
                "instances": {key: {"enabled": True} for key in ("", "  ", "Movies")}
            }
        }
        for adapter, source in (
            (arrangement_connections, "seerr"),
            (arrangement_helpers, "prowlarr"),
        ):
            with self.subTest(source=source):
                fields = adapter.schema_fields({"id": source}, config, {})
                options = next(
                    field["options"]
                    for field in fields
                    if field["key"] == source + "::arr_instances"
                )
                self.assertEqual(
                    options,
                    [
                        {"value": f"radarr.{key}", "label": f"Radarr — {key}"}
                        for key in ("", "  ", "Movies")
                    ],
                )
