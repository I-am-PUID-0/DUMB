"""The optional preference tree stays controller-owned without creating boot holds."""

import ast
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import unittest
from unittest.mock import Mock

from tests import test_installation_recovery_boot as boot_fixtures
from utils import controller_storage
from utils.notice_preferences import NoticePreferencesStore, NoticePrincipal, ROOT_NAME


def ownership_namespace():
    source = Path(__file__).parents[1] / "utils" / "user_management.py"
    tree = ast.parse(source.read_text())
    names = {
        "PRIVATE_CONTROLLER_CONFIG_ENTRIES",
        "STRICT_CONTROLLER_CONFIG_ENTRIES",
        "CONTROLLER_OWNED_CONFIG_ENTRIES",
    }
    selected = ast.Module(
        body=[
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id in names
                for target in node.targets
            )
        ],
        type_ignores=[],
    )
    namespace = {
        "controller_storage": controller_storage,
        "os": os,
        "Path": Path,
        "stat": stat,
        "json": json,
        "re": re,
        "logger": Mock(),
    }
    exec(compile(selected, str(source), "exec"), namespace)  # noqa: S102
    boot_fixtures.definitions(
        "utils/user_management.py",
        {
            "_controller_state_mount_id",
            "_controller_state_stamp",
            "_repair_private_controller_tree",
            "_validate_silo_receipt_record",
        },
        namespace,
    )
    return namespace


class NoticePreferenceBootTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.store = NoticePreferencesStore(
            self.config, persistence_work=lambda: nullcontext()
        )
        self.principal = NoticePrincipal.shared()
        empty = self.store.get(self.principal)
        self.saved = self.store.patch(
            self.principal,
            [
                {
                    "kind": "infinidysk_invitation",
                    "subject": "infinidysk-v2",
                    "action": "dismiss",
                }
            ],
            expected_installation_id=empty["installation_id"],
            expected_principal_id=empty["principal_id"],
        )
        self.root = self.parent / ROOT_NAME

    def test_preference_tree_is_in_both_startup_ownership_registries(self):
        namespace = ownership_namespace()
        self.assertIn(ROOT_NAME, namespace["PRIVATE_CONTROLLER_CONFIG_ENTRIES"])
        self.assertIn(ROOT_NAME, namespace["CONTROLLER_OWNED_CONFIG_ENTRIES"])

    def test_private_startup_repair_preserves_preferences_and_hardens_directory(self):
        before = (self.root / "state.json").read_bytes()
        self.root.chmod(0o2750)
        namespace = ownership_namespace()
        success, error = namespace["_repair_private_controller_tree"](
            str(self.root), os.geteuid(), os.getegid(), 1001, 1001
        )
        self.assertTrue(success, error)
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
        self.assertEqual(before, (self.root / "state.json").read_bytes())
        self.assertEqual(
            self.saved["records"], self.store.get(self.principal)["records"]
        )

    @unittest.skipUnless(
        os.geteuid() == 0, "Requires root to create historical managed-owner metadata"
    )
    def test_managed_owner_repair_retains_all_record_bytes(self):
        before = (self.root / "state.json").read_bytes()
        for path in [self.root, *self.root.iterdir()]:
            os.chown(path, 1001, 1001)
        namespace = ownership_namespace()
        success, error = namespace["_repair_private_controller_tree"](
            str(self.root), os.geteuid(), os.getegid(), 1001, 1001
        )
        self.assertTrue(success, error)
        self.assertEqual(before, (self.root / "state.json").read_bytes())
        for path in [self.root, *self.root.iterdir()]:
            self.assertEqual(
                (os.geteuid(), os.getegid()), (path.stat().st_uid, path.stat().st_gid)
            )
        self.assertEqual(
            self.saved["records"], self.store.get(self.principal)["records"]
        )

    def test_optional_preference_failure_does_not_hold_normal_boot(self):
        fixture = boot_fixtures.RecoveryBootTests()
        try:
            namespace, controller, handler, manager, users, events, _hold = (
                fixture.namespace()
            )
            manager.file_path = str(self.config)
            users.PRIVATE_CONTROLLER_CONFIG_ENTRIES = ownership_namespace()[
                "PRIVATE_CONTROLLER_CONFIG_ENTRIES"
            ]

            def repair(path, *_unused):
                self.assertEqual(str(self.root), path)
                events.append("optional-preference-review")
                return False, "Retain optional preference state for review."

            users._repair_private_controller_tree.side_effect = repair
            _controller, hold = namespace["_initialize_installation_recovery"](
                manager, handler
            )
            self.assertIsNone(hold)
            self.assertIsNone(controller.boot_error)
            self.assertLess(
                events.index("optional-preference-review"),
                events.index("initialize_controller"),
            )
            self.assertEqual(
                self.saved["records"], self.store.get(self.principal)["records"]
            )
        finally:
            fixture.doCleanups()
