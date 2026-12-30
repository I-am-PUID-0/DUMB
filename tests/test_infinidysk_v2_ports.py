"""One native listener must stay one listener across startup and setup."""

import ast
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils.arrangement_ports import port_checks
from utils.infinidysk_v2_ports import listener_fields, reserve_listener_ports
from utils.infinidysk_v2_proxy import compatibility_auth_policy


def service(generation="2", frontend=3000, backend=3000):
    return {
        "enabled": True,
        "runtime_generation": generation,
        "frontend_port": frontend,
        "backend_port": backend,
        "process_name": "InfiniDysk",
    }


def reserve_startup(config, *, occupied=()):
    # Exercise the real startup allocator without initializing the controller.
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text()
    names = {
        "_seed_used_ports",
        "_reserve_port",
        "_reserve_config_port",
        "_apply_global_port_reservations",
        "_find_free_port",
    }
    functions = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {
        "logger": Mock(),
        "_is_port_available": Mock(side_effect=lambda port: port not in occupied),
        "listener_fields": listener_fields,
        "reserve_listener_ports": reserve_listener_ports,
    }
    exec(  # noqa: S102 - trusted local startup functions
        compile(ast.Module(body=functions, type_ignores=[]), "startup-ports", "exec"),
        namespace,
    )
    manager = SimpleNamespace(config=config, get=config.get, save_config=Mock())
    namespace["_apply_global_port_reservations"](manager)
    return manager.save_config, namespace["_is_port_available"], namespace["logger"]


class NativeListenerTests(unittest.TestCase):
    def test_startup_retains_shared_listener_without_duplicate_reservation(self):
        native = service()
        save, available, logger = reserve_startup({"infinidysk": native})
        self.assertEqual(native, service())
        self.assertFalse(compatibility_auth_policy(native)["enforced"])
        save.assert_not_called()
        available.assert_called_once_with(3000)
        logger.warning.assert_not_called()

    def test_startup_moves_the_whole_pair_past_busy_and_configured_ports(self):
        for generation in ("2", 2):
            with self.subTest(generation=generation):
                native = service(generation)
                config = {
                    "other": {"enabled": True, "port": 3001},
                    "infinidysk": native,
                }
                save, _, _ = reserve_startup(config, occupied={3000})
                self.assertEqual(native, service(generation, 3002, 3002))
                self.assertFalse(compatibility_auth_policy(native)["enforced"])
                save.assert_called_once_with()
                save, _, _ = reserve_startup(config)
                save.assert_not_called()

    def test_exhausted_listener_range_does_not_split_or_loop(self):
        for port in (65534, 65535):
            native = service("2", port, port)
            with self.assertRaisesRegex(RuntimeError, "No higher TCP port"):
                reserve_startup({"infinidysk": native}, occupied={65534, 65535})
            self.assertEqual(native, service("2", port, port))

    def test_startup_preserves_distinct_native_and_legacy_listener_semantics(self):
        for original, expected in (
            (service("1"), service("1", 3000, 3001)),
            (service("2", 3000, 8080), service("2", 3000, 8080)),
        ):
            with self.subTest(generation=original["runtime_generation"]):
                reserve_startup({"infinidysk": original})
                self.assertEqual(original, expected)
        self.assertTrue(compatibility_auth_policy(service("2", 3000, 8080))["enforced"])

    def test_preview_collapses_only_valid_native_aliases_and_keeps_foreign_conflicts(
        self,
    ):
        for item, expected in (
            (service(), [True, None]),
            (service("1"), [True, None, None]),
            (service("2", 3000, 8080), [True, True, None]),
            (service("2", 0, 0), [False, False, True]),
        ):
            with self.subTest(item=item):
                config = {"infinidysk": item, "other": {"port": 3000}}
                before = copy.deepcopy(config)
                plan = {
                    "services": [
                        {"service_key": key, "id": key, "name": key} for key in config
                    ]
                }
                with patch(
                    "utils.arrangement_ports.project_configuration",
                    return_value=(config, {}),
                ):
                    checks = port_checks(plan, {}, config, {}, available=lambda _: True)
                self.assertEqual([check["ok"] for check in checks], expected)
                self.assertEqual(config, before)
