import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import media_protection, silo_media
from utils.silo_media import (
    SiloAdapter,
    SiloRateLimitError,
    SiloScanGuardError,
    _retry_after,
)


class NativeSiloFixture:
    def __init__(self):
        self.values = {
            "scanner.empty_trash_after_scan": "false",
            "scanner.realtime_monitoring": "true",
            "unrelated": "keep",
        }
        self.revision = 1
        self.tasks = {
            "scan_libraries": {
                "key": "scan_libraries",
                "state": "idle",
                "triggers": [{"type": "daily", "time_of_day": "02:00"}],
            },
            "autoscan_poll": {"key": "autoscan_poll", "state": "idle", "triggers": []},
        }
        self.task_revisions = {key: 1 for key in self.tasks}
        self.libraries = [
            {
                "id": "1",
                "name": "Movies",
                "type": "movies",
                "paths": ["/mnt/old/movies"],
            }
        ]
        self.scans = []
        self.sessions = []
        self.autoscan_enabled = False
        self.calls = []
        self.fail_task_write = False
        self.monitor_ack = True
        self.restart_required = False

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, copy.deepcopy(kwargs)))
        path = path.removeprefix("/api/v2")
        if path == "/system/identity":
            return {"server_id": "fixture-identity"}, ""
        if path == "/system/info":
            return {"server_version": "fixture-version"}, ""
        if path == "/admin/server/status":
            return {"restart_required": self.restart_required}, ""
        if path == "/libraries":
            return {"items": copy.deepcopy(self.libraries)}, ""
        if path == "/admin/sessions":
            return {
                "items": copy.deepcopy(self.sessions),
                "page": {"has_more": False},
            }, ""
        if path == "/admin/autoscan/settings":
            return {"enabled": self.autoscan_enabled}, '"autoscan"'
        if path == "/admin/autoscan/status":
            accepted = sum(row["status"] == "accepted" for row in self.scans)
            running = sum(row["status"] == "running" for row in self.scans)
            return {
                "enabled": self.autoscan_enabled,
                "running_polls": [],
                "active_scans": accepted + running,
                "accepted_scans": accepted,
                "running_scans": running,
            }, ""
        if path == "/admin/autoscan/scans":
            status = kwargs["params"]["status"]
            return {
                "items": [
                    copy.deepcopy(row) for row in self.scans if row["status"] == status
                ],
                "page": {"has_more": False},
            }, ""
        if path == "/admin/settings/effective":
            return copy.deepcopy(self.values), f'"s{self.revision}"'
        if path == "/admin/settings" and method == "PUT":
            if kwargs["headers"]["If-Match"] != f'"s{self.revision}"':
                raise RuntimeError("stale settings revision")
            self.values.update(kwargs["json"]["values"])
            self.revision += 1
            return {"values": copy.deepcopy(self.values)}, f'"s{self.revision}"'
        if path == "/admin/tasks":
            return {"items": copy.deepcopy(list(self.tasks.values()))}, ""
        if path.startswith("/admin/tasks/"):
            key = path.split("/")[3]
            task = self.tasks[key]
            if path.endswith("/triggers"):
                if method == "PUT":
                    if self.fail_task_write:
                        raise RuntimeError("task write failed")
                    if (
                        kwargs["headers"]["If-Match"]
                        != f'"{key}-{self.task_revisions[key]}"'
                    ):
                        raise RuntimeError("stale task revision")
                    task["triggers"] = copy.deepcopy(kwargs["json"]["triggers"])
                    self.task_revisions[key] += 1
                return {
                    "task_key": key,
                    "triggers": copy.deepcopy(task["triggers"]),
                }, f'"{key}-{self.task_revisions[key]}"'
            if path.endswith("/cancel"):
                task["state"] = "idle"
            return copy.deepcopy(task), ""
        if path == "/scan/cancel":
            identifier = kwargs["json"]["library_id"]
            self.scans = [row for row in self.scans if row["library_id"] != identifier]
            return {"cancelled": 1, "library_id": identifier}, ""
        if path == "/libraries/realtime-monitoring":
            return {
                "server_enabled": self.values["scanner.realtime_monitoring"] == "true"
                or not self.monitor_ack,
                "libraries": [],
            }, ""
        if path.startswith("/libraries/") and method == "PATCH":
            identifier = path.split("/")[2]
            library = next(row for row in self.libraries if row["id"] == identifier)
            library["paths"] = copy.deepcopy(kwargs["json"]["paths"])
            self.scans.append(
                {
                    "id": "queued-by-root-update",
                    "library_id": identifier,
                    "status": "accepted",
                }
            )
            return copy.deepcopy(library), ""
        raise AssertionError((method, path, kwargs))


class SiloMediaTests(unittest.TestCase):
    def setUp(self):
        self.native = NativeSiloFixture()
        self.adapter = SiloAdapter(
            "silo", "Silo", {"port": 8070}, {"api_key": "fixture-key"}, Mock()
        )
        self.request = self.enterContext(
            patch.object(self.adapter, "_request", side_effect=self.native.request)
        )
        self.enterContext(patch("utils.silo_media.time.sleep"))

    def test_activity_counts_native_playback_and_scan_queue(self):
        self.native.sessions = [{"session_id": "playing"}, {"session_id": "paused"}]
        self.native.scans = [{"id": "scan", "library_id": "1", "status": "accepted"}]
        self.assertEqual(
            {
                "state": "busy",
                "active_sessions": 2,
                "active_scans": 1,
                "active_polls": 0,
                "reason": "Active playback or native library scan",
            },
            self.adapter.activity(),
        )

    def test_activity_does_not_treat_missing_scan_observations_as_idle(self):
        with patch.object(
            self.adapter, "_autoscan_status", side_effect=RuntimeError("unavailable")
        ):
            result = self.adapter.activity()
        self.assertEqual("unknown", result["state"])
        self.assertIsNone(result["active_scans"])

    def test_collection_follows_native_cursor_and_rejects_cursor_loops(self):
        self.request.side_effect = [
            (
                {
                    "items": [{"id": "first"}],
                    "page": {"has_more": True, "next_cursor": "next"},
                },
                "",
            ),
            ({"items": [{"id": "last"}], "page": {"has_more": False}}, ""),
        ]
        self.assertEqual(
            [{"id": "first"}, {"id": "last"}],
            self.adapter._collection("/admin/sessions"),
        )
        self.assertEqual("next", self.request.call_args.kwargs["params"]["cursor"])
        self.request.side_effect = lambda *args, **kwargs: (
            {"items": [], "page": {"has_more": True, "next_cursor": "same"}},
            "",
        )
        with self.assertRaisesRegex(RuntimeError, "did not advance"):
            self.adapter._collection("/admin/sessions")

    def test_guard_prerequisites_fail_before_any_mutation(self):
        for field in ("empty_trash", "autoscan"):
            with self.subTest(field=field):
                self.native.values["scanner.empty_trash_after_scan"] = (
                    "true" if field == "empty_trash" else "false"
                )
                self.native.autoscan_enabled = field == "autoscan"
                self.native.calls = []
                with self.assertRaises(RuntimeError):
                    self.adapter.enter_scan_guard()
                self.assertTrue(
                    all(method == "GET" for method, _, _ in self.native.calls)
                )

    def test_guard_snapshots_cas_settings_and_schedules_and_cancels_scans(self):
        self.native.scans = [{"id": "scan", "library_id": "1", "status": "running"}]
        self.native.tasks["scan_libraries"]["state"] = "running"
        snapshot = self.adapter.enter_scan_guard()
        self.assertEqual("false", self.native.values["scanner.realtime_monitoring"])
        self.assertEqual([], self.native.tasks["scan_libraries"]["triggers"])
        self.assertEqual([], self.native.scans)
        self.assertEqual(2, len(snapshot["writes"]))
        self.assertTrue(all(record["guard_etag"] for record in snapshot["writes"]))
        self.adapter.restore_scan_guard(snapshot)
        self.assertEqual("true", self.native.values["scanner.realtime_monitoring"])
        self.assertEqual("keep", self.native.values["unrelated"])
        self.assertEqual(
            "daily", self.native.tasks["scan_libraries"]["triggers"][0]["type"]
        )
        self.assertFalse(
            any("confirm-empty-root" in path for _, path, _ in self.native.calls)
        )

    def test_partial_guard_failure_returns_recoverable_snapshot(self):
        self.native.fail_task_write = True
        with self.assertRaises(SiloScanGuardError) as caught:
            self.adapter.enter_scan_guard()
        self.assertEqual("false", self.native.values["scanner.realtime_monitoring"])
        snapshot = caught.exception.snapshot
        self.assertEqual(2, len(snapshot["writes"]))
        self.native.fail_task_write = False
        self.adapter.restore_scan_guard(snapshot)
        self.assertEqual("true", self.native.values["scanner.realtime_monitoring"])

    def test_partial_rate_limit_failure_keeps_retryable_recovery_snapshot(self):
        def limited(method, path, **kwargs):
            if method == "PUT" and path.endswith("/triggers"):
                raise SiloRateLimitError(90)
            return self.native.request(method, path, **kwargs)

        self.request.side_effect = limited
        with self.assertRaises(SiloScanGuardError) as caught:
            self.adapter.enter_scan_guard()
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(90, caught.exception.retry_after_seconds)
        self.assertTrue(caught.exception.snapshot["writes"])

    def test_runtime_monitoring_acknowledgement_is_required(self):
        self.native.monitor_ack = False
        with self.assertRaisesRegex(
            SiloScanGuardError, "acknowledge disabled monitoring"
        ) as caught:
            self.adapter.enter_scan_guard()
        self.assertTrue(caught.exception.snapshot["writes"])

    def test_pending_runtime_restart_blocks_guard_before_mutations(self):
        self.native.restart_required = True
        with self.assertRaisesRegex(RuntimeError, "controlled idle window"):
            self.adapter.enter_scan_guard()
        self.assertTrue(all(method == "GET" for method, _, _ in self.native.calls))

    def test_restore_preserves_concurrent_operator_changes(self):
        snapshot = self.adapter.enter_scan_guard()
        self.native.values["unrelated"] = "operator-new-value"
        self.native.revision += 1
        with self.assertRaisesRegex(RuntimeError, "changed concurrently"):
            self.adapter.restore_scan_guard(snapshot)
        self.assertEqual("operator-new-value", self.native.values["unrelated"])
        self.assertEqual("false", self.native.values["scanner.realtime_monitoring"])

    def test_restore_rejects_another_server_and_unexpected_settings(self):
        snapshot = self.adapter.enter_scan_guard()
        wrong_server = {**snapshot, "server_id": "other-server"}
        with self.assertRaisesRegex(RuntimeError, "another server"):
            self.adapter.restore_scan_guard(wrong_server)
        snapshot["writes"][0]["original"] = {"unrelated": "overwrite"}
        with self.assertRaisesRegex(RuntimeError, "unsupported values"):
            self.adapter.restore_scan_guard(snapshot)

    def test_library_updates_require_guard_and_exact_stable_identity(self):
        desired = [
            {
                "id": "1",
                "name": "Movies",
                "type": "movies",
                "paths": ["/mnt/new/movies"],
            }
        ]
        with self.assertRaisesRegex(RuntimeError, "scan protection"):
            self.adapter.replace_library_paths(desired)
        self.adapter.enter_scan_guard()
        for invalid in (
            [{**desired[0], "id": "2"}],
            [{**desired[0], "name": "Renamed"}],
            [{**desired[0], "paths": []}],
            [{**desired[0], "paths": ["relative"]}],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                self.adapter.replace_library_paths(invalid)
        result = self.adapter.replace_library_paths(desired)
        self.assertEqual(desired, result)
        self.assertEqual([], self.native.scans)

    def test_factory_selects_native_silo_adapter(self):
        with (
            patch.object(media_protection, "CONFIG_MANAGER") as config,
            patch.object(
                media_protection,
                "protection_policy",
                return_value={"api_key": "fixture-key"},
            ),
        ):
            config.get.return_value = {"port": 8070}
            adapter = media_protection.build_adapter("silo", "Silo", Mock())
        self.assertIsInstance(adapter, SiloAdapter)


class SiloMediaTransportTests(unittest.TestCase):
    def setUp(self):
        existing = getattr(silo_media.requests, "RequestException", None)
        if not isinstance(existing, type) or not issubclass(existing, Exception):
            existing = type("FixtureRequestException", (Exception,), {})
        self.request_error = existing
        # Full discovery also loads tests that deliberately provide a minimal
        # requests module. Restore its original interface after every test.
        self.enterContext(
            patch.object(
                silo_media.requests,
                "RequestException",
                self.request_error,
                create=True,
            )
        )

    def _requests(self, **kwargs):
        return patch.object(silo_media.requests, "request", create=True, **kwargs)

    def test_bearer_key_stays_in_header_and_redirects_are_refused(self):
        adapter = SiloAdapter(
            "silo", "Silo", {"port": 8070}, {"api_key": "fixture-key"}, Mock()
        )
        response = Mock(status_code=302)
        with self._requests(return_value=response) as request:
            with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
                adapter.server_identity()
        self.assertEqual(
            "Bearer fixture-key", request.call_args.kwargs["headers"]["Authorization"]
        )
        self.assertFalse(request.call_args.kwargs["allow_redirects"])
        self.assertNotIn("fixture-key", request.call_args.args[1])

    def _adapter(self):
        return SiloAdapter(
            "silo", "Silo", {"port": 8070}, {"api_key": "fixture-key"}, Mock()
        )

    def test_rejected_rate_limited_read_and_write_retry_after_server_delay(self):
        for method in ("GET", "PUT", "POST", "PATCH"):
            with self.subTest(method=method):
                rejected = Mock(status_code=429, headers={"Retry-After": "2"})
                accepted = Mock(status_code=200, headers={"ETag": '"new"'})
                accepted.json.return_value = {"applied": True}
                with (
                    self._requests(
                        side_effect=[rejected, accepted],
                    ) as request,
                    patch("utils.silo_media.time.sleep") as sleep,
                ):
                    result, etag = self._adapter()._request(
                        method, "/api/v2/scan/cancel", json={"library_id": "1"}
                    )
                self.assertEqual({"applied": True}, result)
                self.assertEqual('"new"', etag)
                self.assertEqual(2, request.call_count)
                self.assertEqual(request.call_args_list[0], request.call_args_list[1])
                sleep.assert_called_once_with(2)
                rejected.close.assert_called_once()

    def test_rate_limit_exhaustion_is_bounded_and_long_delays_are_not_retried_early(
        self,
    ):
        for delay, attempts in (("1", 4), ("120", 1)):
            with self.subTest(delay=delay):
                rejected = Mock(status_code=429, headers={"Retry-After": delay})
                with (
                    self._requests(return_value=rejected) as request,
                    patch("utils.silo_media.time.sleep") as sleep,
                ):
                    with self.assertRaises(SiloRateLimitError) as caught:
                        self._adapter()._request("GET", "/api/v2/admin/sessions")
                self.assertEqual(attempts, request.call_count)
                self.assertEqual(attempts - 1, sleep.call_count)
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(int(delay), caught.exception.retry_after_seconds)

    def test_transport_errors_and_other_http_errors_are_never_replayed(self):
        with (
            self._requests(return_value=Mock(status_code=500)) as request,
            patch("utils.silo_media.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                self._adapter()._request(
                    "PATCH", "/api/v2/libraries/1", json={"paths": ["/media"]}
                )
        request.assert_called_once()
        sleep.assert_not_called()
        with (
            self._requests(
                side_effect=self.request_error("private transport detail")
            ) as request,
            patch("utils.silo_media.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "could not be reached") as caught:
                self._adapter()._request(
                    "PUT", "/api/v2/admin/settings", json={"values": {}}
                )
        request.assert_called_once()
        sleep.assert_not_called()
        self.assertNotIn("private transport detail", str(caught.exception))

    def test_request_fixture_supports_minimal_discovery_stub_and_restores_it(self):
        stub = SimpleNamespace(RequestException=self.request_error)
        with patch.object(silo_media, "requests", stub):
            with self._requests(return_value=Mock(status_code=503)):
                with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                    self._adapter()._request("GET", "/api/v2/admin/sessions")
            self.assertFalse(hasattr(stub, "request"))

    def test_retry_after_http_date_and_malformed_values(self):
        with patch("utils.silo_media.time.time", return_value=0):
            self.assertEqual(5, _retry_after("Thu, 01 Jan 1970 00:00:05 GMT"))
        self.assertEqual(1, _retry_after("invalid"))


class SiloPartialProtectionPersistenceTests(unittest.TestCase):
    def test_planned_and_unplanned_guard_errors_keep_recovery_snapshot(self):
        snapshot = {
            "format": 1,
            "server_id": "fixture-identity",
            "writes": [{"guard_etag": '"guarded"'}],
        }
        preflight = {
            "protected": True,
            "blocked": False,
            "media_servers": [
                {
                    "key": "silo",
                    "process_name": "Silo",
                    "running": True,
                    "policy": {"stop_when_idle_on_outage": True},
                    "activity": {"state": "busy", "active_sessions": 1},
                }
            ],
        }
        adapter = Mock()
        adapter.enter_scan_guard.side_effect = SiloScanGuardError(
            "partial guard failed", snapshot
        )
        with tempfile.TemporaryDirectory(prefix="dumb-silo-protection-") as temporary:
            for kind in ("planned", "unplanned"):
                with self.subTest(kind=kind):
                    state_path = Path(temporary) / (kind + ".json")
                    handler = Mock()
                    manager = media_protection.MediaProtectionManager(
                        handler, Mock(), state_path=str(state_path)
                    )
                    manager.preflight = Mock(return_value=preflight)
                    with (
                        patch.object(
                            media_protection, "build_adapter", return_value=adapter
                        ),
                        patch.object(media_protection, "notify_event"),
                    ):
                        if kind == "planned":
                            token = manager._begin_planned_admitted(
                                "Rclone", "restart", "keep_running"
                            )["token"]
                        else:
                            token = manager._begin_unplanned_admitted(
                                "Rclone", "storage lost"
                            )
                    incident = manager.incidents[token]
                    self.assertEqual(
                        snapshot, incident["media_servers"][0]["guard_snapshot"]
                    )
                    self.assertEqual(
                        "partial guard failed",
                        incident["media_servers"][0]["guard_error"],
                    )
                    saved = json.loads(state_path.read_text())
                    self.assertIn("guarded", json.dumps(saved))
                    handler.stop_process.assert_not_called()

    def test_rate_limited_restore_retains_snapshot_and_honors_recovery_delay(self):
        snapshot = {
            "format": 1,
            "server_id": "fixture",
            "writes": [{"guard_etag": "saved"}],
        }
        with tempfile.TemporaryDirectory(
            prefix="dumb-silo-rate-recovery-"
        ) as temporary:
            state_path = Path(temporary) / "state.json"
            manager = media_protection.MediaProtectionManager(
                Mock(), Mock(), state_path=str(state_path)
            )
            manager.incidents["fixture"] = {
                "target_process": "Rclone",
                "media_servers": [
                    {"key": "silo", "process_name": "Silo", "guard_snapshot": snapshot}
                ],
            }
            adapter = Mock()
            adapter.restore_scan_guard.side_effect = SiloRateLimitError(120)
            with (
                patch.object(media_protection, "build_adapter", return_value=adapter),
                patch.object(media_protection, "notify_event"),
                patch.object(media_protection.time, "time", return_value=1000),
            ):
                manager._recover_admitted("fixture")
            incident = manager.incidents["fixture"]
            self.assertEqual("recovery_failed", incident["status"])
            self.assertEqual(1120, incident["next_recovery_attempt_at"])
            self.assertEqual(snapshot, incident["media_servers"][0]["guard_snapshot"])
            self.assertIn("saved", state_path.read_text())

    def test_initial_guard_retry_after_is_respected_before_recovery(self):
        with tempfile.TemporaryDirectory(
            prefix="dumb-silo-retry-deadline-"
        ) as temporary:
            manager = media_protection.MediaProtectionManager(
                Mock(), Mock(), state_path=str(Path(temporary) / "state.json")
            )
            manager._dependency_ready = Mock(return_value=True)
            incident = {"media_servers": [{"guard_retry_after_at": 1120}]}
            with patch.object(media_protection.time, "time", return_value=1000):
                self.assertFalse(manager._ready_for_recovery(incident))
            with patch.object(media_protection.time, "time", return_value=1120):
                self.assertTrue(manager._ready_for_recovery(incident))


if __name__ == "__main__":
    unittest.main()
