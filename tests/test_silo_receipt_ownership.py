"""A container restart preserves controller provenance of Silo recovery state."""

import ast
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import silo_lifecycle as lifecycle
from utils import user_management


class SiloReceiptOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dumb-silo-receipt-owner-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        self.receipts = self.config_root / "silo-updates"
        root_patch = patch.object(lifecycle, "RECEIPT_ROOT", self.receipts)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.config = {
            "process_name": "Silo Server",
            "config_dir": str(self.root / "silo"),
            "runtime_dir": str(self.root / "runtime"),
            "env": {"SILO_BACKUP_ENABLED": "true"},
        }

    def first_start(self, status="healthy"):
        lifecycle.begin_silo_start(self.config)
        if status == "healthy":
            lifecycle.mark_silo_healthy(self.config)
        elif status != "starting":
            lifecycle.record_silo_phase(self.config, status)
        return lifecycle.receipt_path(self.config)

    def boot_repair(self, service_uid, service_gid):
        # Invoke the actual early-boot producer without importing main's runtime
        # orchestration or starting any service. It consumes the shared registry.
        source = Path(__file__).resolve().parents[1] / "main.py"
        function = next(
            node
            for node in ast.parse(source.read_text()).body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_repair_boot_controller_state"
        )
        namespace = {"os": os, "user_management": user_management, "logger": Mock()}
        exec(  # noqa: S102 - only the named, checked-in startup helper is compiled.
            compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"),
            namespace,
        )
        manager = SimpleNamespace(
            file_path=str(self.config_root / "dumb_config.json"),
            get=lambda key: {"puid": service_uid, "pgid": service_gid}[key],
        )
        return namespace["_repair_boot_controller_state"](manager)

    def startup_chown(self, service_uid, service_gid, controller_uid=None):
        return user_management.chown_startup_directory(
            str(self.config_root),
            service_uid,
            service_gid,
            controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
            controller_uid=os.geteuid() if controller_uid is None else controller_uid,
            controller_gid=os.getegid(),
        )

    def test_first_start_then_canonical_restart_never_service_chowns_receipts(self):
        path = self.first_start()
        before = (path.read_bytes(), path.stat().st_uid, path.stat().st_ino)
        service_uid = os.geteuid() + 10000
        with (
            patch.object(user_management, "chown_single"),
            patch.object(
                user_management,
                "chown_recursive",
                side_effect=AssertionError(
                    "Silo receipts reached service ownership traversal"
                ),
            ) as generic,
        ):
            for _ in range(2):
                self.assertIsNone(self.boot_repair(service_uid, os.getegid()))
                ok, error = self.startup_chown(service_uid, os.getegid())
                self.assertTrue(ok, error)
                lifecycle.assert_silo_launch_allowed(self.config)
        generic.assert_not_called()
        self.assertEqual(
            before, (path.read_bytes(), path.stat().st_uid, path.stat().st_ino)
        )
        self.assertEqual(self.receipts.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o7777, 0o600)

    def test_valid_service_owned_receipt_cannot_be_adopted_on_any_restart(self):
        path = self.first_start()
        before = path.read_bytes()
        controller_uid, service_uid = os.geteuid() + 1, os.geteuid()
        with (
            patch.object(user_management.os, "fchown") as adopt,
            patch.object(user_management.os, "fchmod") as harden,
            patch.object(user_management, "chown_single"),
        ):
            for _ in range(2):
                ok, _ = self.startup_chown(service_uid, os.getegid(), controller_uid)
                self.assertFalse(ok)
        adopt.assert_not_called()
        harden.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_uid, service_uid)
        with patch.object(lifecycle.os, "geteuid", return_value=controller_uid):
            with self.assertRaises(lifecycle.SiloRecoveryRequired):
                lifecycle.read_silo_receipt(self.config)

    def test_recovery_status_remains_blocking_after_controller_metadata_repair(self):
        path = self.first_start("recovery_required")
        before = path.read_bytes()
        self.receipts.chmod(0o755)
        with patch.object(user_management, "chown_single"):
            ok, error = self.startup_chown(os.geteuid() + 10000, os.getegid())
        self.assertTrue(ok, error)
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(lifecycle.SiloRecoveryRequired):
            lifecycle.assert_silo_launch_allowed(self.config)

    @unittest.skipUnless(
        os.geteuid() == 0, "requires real distinct controller/service ownership"
    )
    def test_root_controller_restart_preserves_new_receipts_under_service_sgid_parent(
        self,
    ):
        service_uid = service_gid = 1001
        os.chown(self.config_root, 0, service_gid)
        self.config_root.chmod(0o2700)
        path = self.first_start()
        before = path.read_bytes()
        self.assertEqual(self.receipts.stat().st_uid, 0)
        self.assertEqual(path.stat().st_gid, service_gid)
        self.assertIsNone(self.boot_repair(service_uid, service_gid))
        for _ in range(2):
            ok, error = self.startup_chown(service_uid, service_gid)
            self.assertTrue(ok, error)
            lifecycle.assert_silo_launch_allowed(self.config)
        self.assertEqual((path.stat().st_uid, path.stat().st_gid), (0, 0))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(json.loads(before)["status"], "healthy")

    @unittest.skipUnless(os.geteuid() == 0, "requires real foreign payload ownership")
    def test_service_owned_payload_is_refused_before_any_directory_hardening(self):
        path = self.first_start()
        before = path.read_bytes()
        self.receipts.chmod(0o755)
        os.chown(path, 1001, 1001)
        with (
            patch.object(user_management.os, "fchown") as adopt,
            patch.object(user_management.os, "fchmod") as harden,
        ):
            for _ in range(2):
                ok, _ = self.startup_chown(1001, 1001)
                self.assertFalse(ok)
        adopt.assert_not_called()
        harden.assert_not_called()
        self.assertEqual(self.receipts.stat().st_mode & 0o7777, 0o755)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((path.stat().st_uid, path.stat().st_gid), (1001, 1001))
