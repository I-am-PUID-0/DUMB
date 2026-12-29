"""Process Map API contracts against real routes in a fresh interpreter."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

GRAPH = "/process/dependency-graph"
AGGREGATE = GRAPH + "/aggregate"


class AggregateGraphTests(unittest.TestCase):
    def test_isolated_api(self):
        # Discovery also loads modules that replace FastAPI with test doubles.
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_aggregate_dependency_graph"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


def service(name, enabled=True, **options):
    return {"process_name": name, "enabled": enabled, **options}


def linked_services():
    return {
        "rclone": {
            "instances": {
                "east": service("Rclone East", core_service="east", zurg_enabled=True),
                "west": service("Rclone West", core_service="west", zurg_enabled=True),
            }
        },
        "zurg": {
            "instances": {
                "east": service("Zurg East", core_service="east"),
                "west": service("Zurg West", core_service="west"),
            }
        },
        "sonarr": service("Sonarr"),
        "seerr": service("Seerr", enabled=False),
        "producer": service(
            "Provider", port=9865, mount_path="/synthetic/private-marker"
        ),
        "consumer": service(
            "Consumer",
            core_service="producer",
            wait_for_url=[{"url": "http://localhost:9865/private-marker"}],
            wait_for_mounts=["/synthetic/private-marker/archive"],
            api_key="private-marker",
        ),
    }


if __name__ == "__main__":
    from fastapi import FastAPI
    from tests.test_notice_preferences_api import AsgiClient
    from api.routers import process
    from utils.auth import create_access_token
    from utils.auth_config import AuthConfigManager, User

    class Cases(unittest.TestCase):
        def setUp(self):
            tmp = self.enterContext(tempfile.TemporaryDirectory())
            self.enterContext(
                patch.dict(
                    os.environ, {"DUMB_AUTH_CONFIG_PATH": str(Path(tmp) / "users.json")}
                )
            )
            self.config = {}
            self.enterContext(
                patch.object(
                    process,
                    "CONFIG_MANAGER",
                    SimpleNamespace(config=self.config, get=self.config.get),
                )
            )
            self.state = Mock()
            self.state.get_status.return_value = "running"
            self.app = FastAPI()
            self.app.include_router(process.process_router, prefix="/process")
            self.app.dependency_overrides[process.get_api_state] = lambda: self.state
            self.app.dependency_overrides[process.get_logger] = lambda: Mock()

        def get(self, path=AGGREGATE, *, expected=200, headers=None, **query):
            async def with_query(scope, receive, send):
                scope["query_string"] = urlencode(query).encode()
                await self.app(scope, receive, send)

            response = AsgiClient(with_query).get(path, headers=headers)
            self.assertEqual(expected, response.status_code, response.text[:300])
            if path == AGGREGATE:
                self.assertNotIn("private-marker", response.text)
            return response.json()

        def test_capability_and_empty_inventory(self):
            caps = self.get("/process/capabilities")
            self.assertIs(caps["dependency_graph_aggregate"], True)
            self.assertEqual(caps["dependency_graph_aggregate_protocol"], 1)
            graph = self.get()
            self.assertEqual(
                set(graph), {"scope", "updated_at", "nodes", "edges", "results"}
            )
            self.assertEqual(graph["scope"], "runtime")
            self.assertRegex(graph["updated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            for key in ("nodes", "edges", "results"):
                self.assertEqual(graph[key], [])

        def test_authentication_precedes_inventory(self):
            auth = AuthConfigManager()
            auth.config.enabled = True
            auth.config.users = [
                User(username="reader", password="unused-fixture-hash")
            ]
            auth.save_config()
            with patch.object(process, "_collect_process_entries") as inventory:
                self.get(expected=401)
                self.get(expected=401, headers={"Authorization": "Bearer invalid"})
                inventory.assert_not_called()
            headers = {"Authorization": "Bearer " + create_access_token("reader")}
            self.get(headers=headers)
            auth.config.users = []
            auth.save_config()
            self.get(headers=headers, expected=401)

        def test_invalid_parameters_rejected_before_inventory(self):
            with patch.object(process, "_collect_process_entries") as inventory:
                self.get(scope="unsupported", expected=400)
                self.get(scope="", expected=400)
                self.get(include_disabled="private-marker", expected=422)
                inventory.assert_not_called()

        def test_one_request_shares_discovery_and_status_across_43_targets(self):
            self.config.update(
                {f"fixture{i}": service(f"Example {i}") for i in range(43)}
            )
            with (
                patch.object(
                    process,
                    "_collect_process_entries",
                    wraps=process._collect_process_entries,
                ) as inventory,
                patch.object(
                    process,
                    "build_conditional_dependency_map",
                    wraps=process.build_conditional_dependency_map,
                ) as conditional,
            ):
                graph = self.get(scope="all")
                inventory.assert_called_once_with(include_versions=False)
                conditional.assert_called_once()
            names = [s["process_name"] for s in self.config.values()]
            self.assertCountEqual(
                [call.args[0] for call in self.state.get_status.call_args_list], names
            )
            self.assertCountEqual(
                graph["results"], [{"process_name": n, "status": "ok"} for n in names]
            )
            self.assertCountEqual([n["id"] for n in graph["nodes"]], names)
            self.assertEqual(graph["edges"], [])

        def legacy_union(self, names, scope):
            nodes, edges = set(), {}
            ranks = ["soft_linkage", "hard_configured", "hard_runtime"]
            for name in names:
                graph = self.get(GRAPH, process_name=name, scope=scope)
                self.assertIn("processes", graph)
                nodes.update(n["process_name"] for n in graph["nodes"])
                for edge in graph["edges"]:
                    key = (edge["source"], edge["target"])
                    current = edges.get(key, edge)
                    strongest = max(
                        (current, edge), key=lambda e: ranks.index(e["strength"])
                    )
                    edges[key] = {
                        **strongest,
                        "signals": sorted(
                            set(current["signals"]) | set(edge["signals"])
                        ),
                    }
            return nodes, edges

        def test_parity_with_single_process_graphs(self):
            self.config.update(linked_services())
            self.config["orphan"] = service("Unused", enabled=False)
            for scope in ("runtime", "all"):
                for disabled in (False, True):
                    with self.subTest(scope=scope, disabled=disabled):
                        targets = [
                            row["process_name"]
                            for row in process._collect_process_entries(
                                include_versions=False
                            )
                            if disabled or row["enabled"]
                        ]
                        nodes, expected = self.legacy_union(targets, scope)
                        graph = self.get(scope=scope, include_disabled=disabled)
                        self.assertEqual(graph["scope"], scope)
                        self.assertCountEqual(
                            graph["results"],
                            [{"process_name": n, "status": "ok"} for n in targets],
                        )
                        self.assertCountEqual([n["id"] for n in graph["nodes"]], nodes)
                        for node in graph["nodes"]:
                            self.assertEqual(
                                set(node),
                                {"id", "process_name", "key", "label", "state"},
                            )
                            self.assertEqual(node["id"], node["process_name"])
                        actual = {(e["source"], e["target"]): e for e in graph["edges"]}
                        self.assertEqual(len(actual), len(graph["edges"]))
                        self.assertEqual(actual, expected)
                        self.assertIn(("Zurg East", "Rclone East"), actual)
                        self.assertNotIn(("Zurg East", "Rclone West"), actual)
                        self.assertEqual(("Sonarr", "Seerr") in actual, scope == "all")
                        overlap = actual["Provider", "Consumer"]
                        self.assertEqual(overlap["strength"], "hard_runtime")
                        self.assertEqual(overlap["classification"], "hard")
                        self.assertCountEqual(
                            overlap["signals"],
                            ["core_service_fields", "wait_for_url", "wait_for_mounts"],
                        )

        def test_malformed_mounts_do_not_poison_other_targets(self):
            self.config.update(
                provider=service("Provider", mount_path="/synthetic/private-marker"),
                good=service("Good", wait_for_mounts="/synthetic/private-marker/sub"),
                broken=service("Broken"),
            )
            for invalid in (True, 42, {"/synthetic/private-marker": True}, [False, {}]):
                with self.subTest(invalid=invalid):
                    self.config["broken"]["wait_for_mounts"] = invalid
                    graph = self.get()
                    self.assertEqual(
                        {r["process_name"]: r["status"] for r in graph["results"]},
                        {"Provider": "ok", "Good": "ok", "Broken": "failed"},
                    )
                    self.assertEqual(
                        [(e["source"], e["target"]) for e in graph["edges"]],
                        [("Provider", "Good")],
                    )
                    single = self.get(GRAPH, process_name="Provider")
                    self.assertEqual(single["edges"], graph["edges"])

        def test_partial_failure_preserves_success_and_omits_diagnostics(self):
            self.config.update(good=service("Good"), broken=service("Broken"))
            self.state.get_status.return_value = "private-marker"
            original = process._DependencyGraph.resolve

            def resolve(graph, target, *args, **kwargs):
                if target["process_name"] == "Broken":
                    raise ValueError("private-marker")
                return original(graph, target, *args, **kwargs)

            with patch.object(process._DependencyGraph, "resolve", resolve):
                graph = self.get()
            self.assertCountEqual(
                graph["results"],
                [
                    {"process_name": "Good", "status": "ok"},
                    {"process_name": "Broken", "status": "failed"},
                ],
            )
            self.assertIn("Good", [node["id"] for node in graph["nodes"]])

        def test_invalid_and_ambiguous_identities_fail_before_expansion(self):
            self.config["first"] = service("Example")
            with patch.object(
                process, "build_conditional_dependency_map"
            ) as conditional:
                for name in (
                    "Example",
                    "",
                    "/synthetic/private-marker",
                    "https://example.org/private-marker",
                    "192.0.2.1",
                    "db.example.org",
                    "...",
                ):
                    with self.subTest(name=name):
                        self.config["second"] = service(name)
                        self.get(expected=409)
                conditional.assert_not_called()
            self.state.get_status.assert_not_called()

        def test_legacy_incoming_links_do_not_collapse_duplicate_entries(self):
            self.config.update(
                provider=service("Provider"),
                first=service("Shared", core_service="provider"),
                second=service("Shared"),
                blank=service("   "),
            )
            graph = self.get(GRAPH, process_name="Provider")
            self.assertEqual(
                [(e["source"], e["target"]) for e in graph["edges"]],
                [("Provider", "Shared")],
            )

        def test_display_label_never_copies_a_connection_address(self):
            self.config["private-marker.example.org"] = service("Display")
            graph = self.get()
            self.assertEqual(graph["nodes"][0]["label"], "Display")

        def test_builtin_names_are_valid_and_identity_is_case_sensitive(self):
            names = ["rclone w/ RealDebrid", "Example", "example"]
            self.config.update({f"item{i}": service(n) for i, n in enumerate(names)})
            graph = self.get()
            self.assertCountEqual([n["id"] for n in graph["nodes"]], names)
            self.assertCountEqual(
                graph["results"], [{"process_name": n, "status": "ok"} for n in names]
            )

        def test_shared_failure_returns_no_partial_graph_or_diagnostics(self):
            with patch.object(
                process,
                "build_conditional_dependency_map",
                side_effect=RuntimeError("private-marker"),
            ):
                result = self.get(expected=500)
            self.assertEqual(set(result), {"detail"})

        def test_inventory_limit_includes_disabled_and_precedes_expansion(self):
            self.config.update(
                {f"item{i}": service(f"Item {i}", enabled=False) for i in range(129)}
            )
            with patch.object(
                process, "build_conditional_dependency_map"
            ) as conditional:
                self.get(expected=413)
                conditional.assert_not_called()
            self.state.get_status.assert_not_called()

        def test_result_limits_reject_instead_of_truncating(self):
            self.config.update(linked_services())
            for constant in ("AGGREGATE_GRAPH_MAX_EDGES", "AGGREGATE_GRAPH_MAX_BYTES"):
                with (
                    self.subTest(constant=constant),
                    patch.object(process, constant, 1),
                ):
                    self.get(expected=413)

    result = unittest.TextTestRunner().run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
    )
    sys.exit(not result.wasSuccessful())
