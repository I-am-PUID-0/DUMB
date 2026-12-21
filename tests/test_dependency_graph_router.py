import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

try:
    import fcntl  # noqa: F401
except ModuleNotFoundError:
    _fcntl_stub = types.ModuleType("fcntl")
    _fcntl_stub.LOCK_EX = 2
    _fcntl_stub.LOCK_SH = 1
    _fcntl_stub.LOCK_NB = 4
    _migration_stub = types.ModuleType("utils.infinidysk_migration")
    _migration_stub.CLEANUP_CONFIRMATION = "fixture-confirmation"
    _migration_stub.INFINIDYSK_MIGRATION_MANAGER = MagicMock()
    _migration_stub.InfiniDyskMigrationError = type(
        "InfiniDyskMigrationError", (Exception,), {}
    )
    with (
        patch.dict(
            sys.modules,
            {
                "fcntl": _fcntl_stub,
                "utils.infinidysk_migration": _migration_stub,
            },
        ),
        patch.multiple(
            os,
            O_DIRECTORY=0,
            O_NOFOLLOW=0,
            O_CLOEXEC=0,
            O_NONBLOCK=0,
            O_PATH=0,
            create=True,
        ),
    ):
        from tests.test_process_response_safety import process_router
else:
    from tests.test_process_response_safety import process_router


class _ConfigManager:
    def __init__(self, config):
        self.config = config
        self._keys = {
            str(entry.get("process_name")): key
            for key, entry in config.items()
            if isinstance(entry, dict) and entry.get("process_name")
        }

    def find_key_for_process(self, process_name):
        return self._keys.get(process_name), None

    def get(self, key, default=None):
        return self.config.get(key, default)


class _ApiState:
    def __init__(self, statuses=None):
        self.statuses = statuses or {}

    def get_status(self, process_name):
        return self.statuses.get(process_name, "stopped")


class DependencyGraphRouterTests(unittest.TestCase):
    def test_empty_inventory_returns_an_empty_global_graph(self):
        manager = _ConfigManager({})
        state = _ApiState()
        with (
            patch.object(process_router, "CONFIG_MANAGER", manager),
            patch.object(
                process_router.versions,
                "version_check",
                side_effect=AssertionError("global graph must not probe versions"),
                create=True,
            ),
        ):
            result = process_router.all_dependency_graph(
                scope="all", api_state=state, logger=MagicMock(), current_user=None
            )

        self.assertEqual(result["scope"], "all")
        self.assertEqual(result["nodes"], [])
        self.assertEqual(result["edges"], [])
        self.assertEqual(result["statuses"], {})
        self.assertEqual(result["process_count"], 0)
        self.assertEqual(result["edge_count"], 0)

    def test_global_graph_deduplicates_directed_edges_and_filters_soft_links(self):
        secret = "graph-secret-fixture"
        manager = _ConfigManager(
            {
                "postgres": {
                    "process_name": "PostgreSQL",
                    "enabled": False,
                    "port": 5432,
                },
                "seerr": {
                    "process_name": "Seerr",
                    "enabled": True,
                    "core_service": "postgres",
                    "wait_for_url": [{"url": "http://127.0.0.1:5432/health"}],
                    "api_key": secret,
                },
                "radarr": {
                    "process_name": "Radarr",
                    "enabled": False,
                },
            }
        )
        state = _ApiState({"Seerr": "running"})

        with (
            patch.object(process_router, "CONFIG_MANAGER", manager),
            patch.object(
                process_router,
                "_effective_core_dependencies",
                side_effect=lambda key, _config: process_router.CORE_SERVICE_DEPENDENCIES.get(
                    key, []
                ),
            ),
            patch.object(
                process_router.versions,
                "version_check",
                side_effect=AssertionError("global graph must not probe versions"),
                create=True,
            ),
        ):
            runtime = process_router.all_dependency_graph(
                scope="runtime",
                api_state=state,
                logger=MagicMock(),
                current_user=None,
            )
            complete = process_router.all_dependency_graph(
                scope="all",
                api_state=state,
                logger=MagicMock(),
                current_user=None,
            )

        runtime_pairs = [(edge["source"], edge["target"]) for edge in runtime["edges"]]
        self.assertEqual(runtime_pairs, [("PostgreSQL", "Seerr")])
        runtime_edge = runtime["edges"][0]
        self.assertEqual(
            runtime_edge["signals"], ["core_service_fields", "wait_for_url"]
        )
        self.assertEqual(runtime_edge["strength"], "hard_runtime")

        complete_pairs = [
            (edge["source"], edge["target"]) for edge in complete["edges"]
        ]
        self.assertEqual(
            complete_pairs,
            [("PostgreSQL", "Seerr"), ("Radarr", "Seerr")],
        )
        self.assertEqual(complete["edge_count"], len(complete_pairs))
        self.assertEqual(complete["process_count"], 3)
        nodes = {node["process_name"]: node for node in complete["nodes"]}
        self.assertTrue(nodes["Seerr"]["enabled"])
        self.assertEqual(nodes["Seerr"]["state"], "running")
        self.assertFalse(nodes["PostgreSQL"]["enabled"])
        self.assertEqual(nodes["PostgreSQL"]["state"], "disabled")
        self.assertFalse(nodes["Radarr"]["enabled"])
        self.assertEqual(nodes["Radarr"]["state"], "disabled")
        self.assertEqual(complete["statuses"]["Seerr"], "running")
        self.assertNotIn(secret, repr(complete))
        self.assertNotIn("api_key", repr(complete))
        self.assertNotIn("processes", complete)
        self.assertNotIn("config", nodes["Seerr"])

    def test_invalid_scope_returns_400_before_collecting_processes(self):
        with patch.object(
            process_router,
            "_collect_process_entries",
            side_effect=AssertionError("invalid scope must fail before collection"),
        ):
            with self.assertRaises(process_router.HTTPException) as raised:
                process_router.all_dependency_graph(
                    scope="unknown",
                    api_state=_ApiState(),
                    logger=MagicMock(),
                    current_user=None,
                )

        self.assertEqual(raised.exception.status_code, 400)

    def test_inventory_bound_is_enforced_before_pairwise_graph_work(self):
        entries = [
            {
                "process_name": f"service-{index}",
                "config_key": "fixture",
                "enabled": False,
                "name": f"Fixture {index}",
                "config": {},
            }
            for index in range(process_router.MAX_DEPENDENCY_GRAPH_PROCESS_COUNT + 1)
        ]
        with patch.object(
            process_router,
            "_collect_process_entries",
            return_value=entries,
        ):
            with self.assertRaises(process_router.HTTPException) as raised:
                process_router.all_dependency_graph(
                    scope="runtime",
                    api_state=_ApiState(),
                    logger=MagicMock(),
                    current_user=None,
                )

        self.assertEqual(raised.exception.status_code, 413)


if __name__ == "__main__":
    unittest.main()
