"""Pressure admission and SABnzbd conservation, without a running downloader."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from utils import auto_update, pressure_maintenance as maintenance
from utils.auto_update import Update


class PressureAdmissionTests(unittest.TestCase):
    def setUp(self):
        for name, value in {
            "_active_scheduled_work": {},
            "_pressure_deferred_updates": set(),
            "_next_resume_at": 0.0,
            "_jobs": {},
            "_next_check_at": {"first": 1, "second": 1},
        }.items():
            self.enterContext(patch.object(Update, name, value))
        self.pressure = self.enterContext(
            patch.object(auto_update, "pressure_snapshot")
        )
        self.pressure.return_value = {"active": True}
        self.config = {"defer_updates": True}
        self.enterContext(
            patch.object(
                auto_update,
                "CONFIG_MANAGER",
                {"dumb": {"auto_restart": {"pressure": self.config}}},
            )
        )
        self.updater = Update.__new__(Update)
        self.updater.process_handler = SimpleNamespace(shutting_down=False)
        self.updater.logger = Mock()
        self.updater._publish_scheduled_work_status = Mock()
        self.updater._run_scheduled_update_if_due = Mock()
        # Complete immediately to exercise pacing even for very quick workers.
        self.enterContext(
            patch.object(
                auto_update.threading,
                "Thread",
                side_effect=lambda target, **kwargs: SimpleNamespace(start=target),
            )
        )
        self.enterContext(
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            )
        )

    def due(self, name):
        return self.updater._dispatch_scheduled_update_if_due(name, {}, "test", None)

    def test_defer_keep_due_and_stagger_recovery_without_replaying_ticks(self):
        for _ in range(2):
            self.assertFalse(self.due("first"))
            self.assertFalse(self.due("second"))
        self.updater._run_scheduled_update_if_due.assert_not_called()
        self.assertFalse(Update._active_scheduled_work)
        self.assertEqual(Update._next_check_at, {"first": 1, "second": 1})
        payload = self.updater._publish_scheduled_work_status.call_args.args[2]
        self.assertEqual(payload["reason"], "resource_pressure")
        self.assertEqual(payload["scheduler_state"], "deferred")
        self.pressure.return_value = {"active": False}
        with patch.object(auto_update.time, "monotonic", return_value=101):
            self.assertTrue(self.due("first"))
            self.assertFalse(self.due("second"))
        with patch.object(auto_update.time, "monotonic", return_value=161):
            self.assertTrue(self.due("second"))
        self.assertEqual(self.updater._run_scheduled_update_if_due.call_count, 2)
        self.assertFalse(Update._pressure_deferred_updates)

    def test_cancel_disable_and_exclusions(self):
        self.assertFalse(self.due("first"))
        self.updater._cancel_auto_update_job("first")
        self.assertFalse(Update._pressure_deferred_updates)
        self.assertFalse(self.due("first"))
        for kind in ("symlink_backup", "api"):
            callback = Mock()
            self.assertTrue(
                self.updater._dispatch_scheduled_work(kind, "third", callback)
            )
            callback.assert_called_once_with()
        self.config["defer_updates"] = False
        self.assertTrue(self.due("second"))

    def test_does_not_displace_active_worker(self):
        active = ("update", "first")
        record = object()
        Update._active_scheduled_work[active] = record
        self.assertFalse(self.due("first"))
        self.assertIs(Update._active_scheduled_work[active], record)
        self.updater._publish_scheduled_work_status.assert_not_called()


class DownloadLimitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.receipt = self.root / ".dumb-setup" / "pressure-sabnzbd.json"
        self.manager = self.enterContext(patch.object(maintenance, "CONFIG_MANAGER"))
        self.manager.file_path = str(self.root / "controller.json")
        self.manager.get.return_value = {"enabled": True}
        self.handler = Mock()
        self.factory = self.enterContext(patch.object(maintenance, "_LocalSAB"))
        self.client = self.factory.return_value
        self.client.identity = "daemon-a"
        self.speed = 0
        self.client.speed.side_effect = lambda: self.speed
        self.client.set_speed.side_effect = self.set_rate

    def set_rate(self, rate):
        self.assertTrue(self.receipt.is_file())
        self.speed = rate

    def tick(self, active=True, limit=8):
        maintenance.maintain_download_limit(active, limit, self.handler)

    def test_disabled_without_receipt_does_not_probe(self):
        self.tick(False)
        self.tick(limit=0)
        self.factory.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_matching_runtime_restored_on_clear_or_disable_after_restart(self):
        for original, active in ((0, False), (16384, True)):
            self.speed = original
            self.tick()
            self.assertEqual(self.speed, 8192)
            self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                set(json.loads(self.receipt.read_text())),
                {"daemon", "previous", "applied"},
            )
            self.tick()
            maintenance.maintain_download_limit(active, 0 if active else 8, Mock())
            self.assertEqual(self.speed, original)
            self.assertFalse(self.receipt.exists())
            self.client.set_speed.assert_called_with(original)
            self.assertEqual(self.client.set_speed.call_count, 2)
            self.client.reset_mock()

    def test_lower_limit_and_operator_override_win(self):
        self.speed = 1024
        self.tick()
        self.client.set_speed.assert_not_called()
        self.speed = 0
        self.tick()
        self.tick(False)
        self.client.set_speed.assert_not_called()
        self.tick()
        self.tick(limit=2)
        self.assertEqual(self.speed, 8192)
        self.speed = 20480
        self.tick()
        self.tick()
        self.tick(False)
        self.client.set_speed.assert_called_once_with(8192)
        self.assertEqual(self.speed, 20480)
        self.assertFalse(self.receipt.exists())

    def test_changed_between_intent_and_write_is_not_overwritten(self):
        self.client.speed.side_effect = [0, 4096]
        self.tick()
        self.tick()
        self.tick(False)
        self.client.set_speed.assert_not_called()

    def test_stale_daemon_never_restores_to_replacement(self):
        self.tick()
        self.client.identity = "daemon-b"
        self.tick(False)
        self.client.set_speed.assert_called_once_with(8192)
        self.assertFalse(self.receipt.exists())

    def test_retain_intent_on_uncertain_write_without_exposing_details(self):
        def applied_then_timeout(value):
            self.set_rate(value)
            raise TimeoutError("not for logs")

        self.client.set_speed.side_effect = applied_then_timeout
        self.tick()
        self.assertTrue(self.receipt.exists())
        self.assertNotIn("not for logs", str(self.handler.logger.mock_calls))
        self.client.set_speed.side_effect = self.set_rate
        self.tick(False)
        self.assertEqual(self.speed, 0)
        self.assertFalse(self.receipt.exists())

    def test_inaccessible_api_does_not_erase_restoration_receipt(self):
        self.tick()
        self.client.speed.side_effect = TimeoutError
        self.tick(False)
        self.assertTrue(self.receipt.is_file())
        self.client.speed.side_effect = lambda: self.speed
        self.tick(False)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.speed, 0)

    def test_unsafe_receipt_cannot_claim_or_overwrite_speed(self):
        self.receipt.parent.mkdir(mode=0o700)
        self.receipt.symlink_to(self.root / "missing")
        self.tick()
        self.client.set_speed.assert_not_called()
        self.assertTrue(self.receipt.is_symlink())


class LocalSABTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ini = root / "sabnzbd.ini"
        ini.write_text("[misc]\napi_key = example\n[other]\napi_key = ignore\n")
        self.ini = ini
        config = {
            "config_dir": str(root),
            "config_file": str(ini),
            "port": 8085,
            "process_name": "SABnzbd",
        }
        manager = self.enterContext(patch.object(maintenance, "CONFIG_MANAGER"))
        manager.find_key_for_process.return_value = ("sabnzbd", None)
        child = Mock(pid=1)
        child.poll.return_value = None
        handler = SimpleNamespace(process_names={"SABnzbd": child})
        self.process = self.enterContext(
            patch.object(maintenance.psutil, "Process")
        ).return_value
        self.client = maintenance._LocalSAB(config, handler)
        self.http = self.enterContext(patch.object(maintenance, "HTTPConnection"))
        self.conn = self.http.return_value
        self.conn.sock.getsockname.return_value = ("127.0.0.1", 23456)
        self.conn.sock.getpeername.return_value = ("127.0.0.1", 8085)
        self.process.net_connections.return_value = [
            SimpleNamespace(laddr=("127.0.0.1", 8085), raddr=("127.0.0.1", 23456))
        ]
        self.response = self.conn.getresponse.return_value
        self.response.status = 200

    def test_runtime_speed_only_no_pause_or_persisted_setting(self):
        self.response.read.side_effect = [
            b'{"queue":{"speedlimit_abs":"4096","paused":true}}',
            b'{"status":true}',
        ]
        self.assertEqual(self.client.speed(), 4096)
        self.client.set_speed(1024)
        self.http.assert_called_with("127.0.0.1", 8085, timeout=2.5)
        for call in self.conn.request.call_args_list:
            self.assertEqual(call.args[:2], ("POST", "/sabnzbd/api"))
        self.assertEqual(
            parse_qs(self.conn.request.call_args.args[2]),
            {
                "apikey": ["example"],
                "mode": ["config"],
                "name": ["speedlimit"],
                "value": ["1024"],
                "output": ["json"],
            },
        )

    def test_missing_or_ambiguous_queue_speed_cannot_become_unlimited(self):
        for value in ("", None, "-1", True, "1024K"):
            self.response.read.return_value = json.dumps(
                {"queue": {"speedlimit_abs": value}}
            ).encode()
            with self.assertRaises(ValueError):
                self.client.speed()

    def test_never_send_key_to_unowned_socket_or_follow_redirects(self):
        self.process.net_connections.return_value = []
        with patch.object(maintenance.time, "sleep"), self.assertRaises(ValueError):
            self.client.speed()
        self.conn.request.assert_not_called()
        self.conn.close.assert_called_once()
        self.process.net_connections.return_value = [
            SimpleNamespace(laddr=("127.0.0.1", 8085), raddr=("127.0.0.1", 23456))
        ]
        self.response.status = 302
        with self.assertRaises(ValueError):
            self.client.speed()
        self.conn.request.assert_called_once()
