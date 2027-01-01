"""Native checks never select endpoints or take ownership from a request."""

from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import infinidysk_v2_setup_checks as checks, infinidysk_v2_runtime as runtime
from utils.infinidysk_v2_arr_clients import ArrClientReconciliationError
from utils.infinidysk_v2_arr_sync import _ensure_sab_category
from utils.infinidysk_v2_support import versioned_capabilities


class SetupChecksTests(unittest.TestCase):
    def setUp(self):
        self.service = dict(
            enabled=True,
            runtime_generation="2",
            process_name="native",
            mount_backend="rclone",
            mount_path="/example/media",
            frontend_port=3333,
        )
        self.instance = dict(
            enabled=True,
            process_name="delivery",
            key_type="infinidysk",
            mount_dir="/example",
            mount_name="media",
            command=[
                "rclone",
                "mount",
                "media:",
                "/example/media",
                "--rc",
                "--rc-addr",
                "127.0.0.1:5572",
                "--rc-no-auth",
            ],
        )
        self.config = {
            "infinidysk": self.service,
            "rclone": {"instances": {"media": self.instance}},
            "sonarr": {
                "instances": {
                    "example": {
                        "enabled": True,
                        "core_service": "infinidysk",
                        "instance_name": "example",
                        "process_name": "Sonarr example",
                    }
                }
            },
        }
        self.manager = SimpleNamespace(
            config=self.config, file_path="/config/dumb_config.json"
        )
        self.native = Mock(pid=42)
        self.native.poll.return_value = None
        self.owner = Mock(pid=43, args=deepcopy(self.instance["command"]))
        self.owner.poll.return_value = None
        self.handler = SimpleNamespace(
            shutting_down=False,
            _prefixed_name=lambda name: name,
            process_names={"native": self.native, "delivery": self.owner},
        )
        self.listeners = {42: ("0.0.0.0", 3333), 43: ("127.0.0.1", 5572)}

        def child(pid):
            address, port = self.listeners[pid]
            child = Mock()
            child.create_time.return_value = 1.25
            child.net_connections.return_value = [
                SimpleNamespace(
                    status="LISTEN", laddr=SimpleNamespace(ip=address, port=port)
                )
            ]
            return child

        self.enterContext(patch.object(checks.psutil, "Process", side_effect=child))
        self.mounted = self.enterContext(
            patch.object(checks, "delivery_mount_ready", return_value=True)
        )
        self.journal = self.enterContext(
            patch("utils.infinidysk_v2_update.native_update_state", return_value=None)
        )
        self.rc = {"enabled": False, "url": "", "fs": "", "user": "", "password": ""}
        self.sab = {"manual_category": "other", "categories": ["custom"]}
        self.body = {
            "settings": {"rclone_rc": self.rc, "sab": self.sab},
            "locked": [],
            "revision": "33333333-2222-4444-aaaa-000000000001",
            "restart_required": False,
        }
        self.api = self.enterContext(
            patch.object(runtime, "native_api_request", side_effect=self.respond)
        )
        self.scope = {"process_name": "Sonarr example", "category": "sonarr-example"}
        self.writes = []

    def respond(self, service, method, path, payload=None, **kwargs):
        if path == "/api/v1/performance":
            return {
                "status": 200,
                "body": {
                    "effective": {
                        "fuse_max_readahead_kb": 8192,
                        "fuse_max_background": 64,
                    }
                },
            }
        self.assertEqual(path, "/api/v1/settings")
        if method == "PATCH":
            self.assertEqual(payload["revision"], self.body["revision"])
            self.writes.append(payload["changes"])
            for section, value in payload["changes"].items():
                self.body["settings"][section].update(value)
            self.body["revision"] = "33333333-2222-4444-aaaa-000000000002"
            self.body["restart_required"] = True
        else:
            self.assertEqual(method, "GET")
        return {"status": 200, "body": deepcopy(self.body)}

    def check(self, review=None):
        return checks._check(self.handler, self.manager, review)

    def category(self):
        _ensure_sab_category(self.config, self.scope, self.service, lambda: None)

    def test_only_reviewed_loopback_owner_can_enable_and_no_replay(self):
        self.assertFalse(versioned_capabilities("2.23.9")["infinidysk_v2_setup_checks"])
        self.assertTrue(versioned_capabilities("2.24.0")["infinidysk_v2_setup_checks"])
        before = deepcopy(self.config)
        preview = self.check()
        self.assertEqual(preview["rclone_refresh"], "available")
        self.assertRegex(preview["review"], r"^[0-9a-f]{64}$")
        self.assertEqual(preview["category_status"], "missing")
        self.assertEqual(preview["missing_categories"], 1)
        self.assertNotIn("127.0.0.1", str(preview))
        self.assertFalse(self.writes)
        result = self.check(preview["review"])
        self.assertEqual(result["rclone_refresh"], "configured")
        self.assertTrue(result["restart_required"])
        self.assertIsNone(result["review"])
        with self.assertRaises(checks.SetupCheckError):
            self.check(preview["review"])
        self.assertEqual(
            self.writes,
            [{"rclone_rc": {"enabled": True, "url": "http://127.0.0.1:5572"}}],
        )
        self.assertEqual(before, self.config)

    def test_changed_or_unproven_owner_and_stale_revision_prevent_writes(self):
        review = self.check()["review"]
        for target, changed in (
            (self.body, {"revision": "new"}),
            (self.config["rclone"]["instances"], {"second": self.instance}),
            (
                self.instance,
                {"command": self.instance["command"] + ["--rc-user=custom"]},
            ),
            (self.instance, {"mount_name": "different"}),
            (self.listeners, {43: ("0.0.0.0", 5572)}),
            (self.listeners, {43: ("127.0.0.1", 5573)}),
            (self.service, {"runtime_generation": "1"}),
            (self.service, {"mount_backend": "fuse"}),
        ):
            with (
                self.subTest(fields=list(changed)),
                patch.dict(target, changed),
                self.assertRaises(checks.SetupCheckError),
            ):
                self.check(review)
        for attr in ("args", "pid"):
            with (
                patch.object(self.owner, attr, [] if attr == "args" else 44),
                patch.dict(self.listeners, {44: self.listeners[43]}),
                self.assertRaises(checks.SetupCheckError),
            ):
                self.check(review)
        self.mounted.return_value = False
        with self.assertRaises(checks.SetupCheckError):
            self.check(review)
        self.assertFalse(self.writes)

    def test_no_adoption_of_custom_disabled_authenticated_or_locked_rc(self):
        for key, value in [
            ("url", "custom"),
            ("enabled", True),
            ("fs", "other"),
            ("password", "********"),
            ("user", "custom"),
        ]:
            with self.subTest(key=key), patch.dict(self.rc, {key: value}):
                result = self.check()
                self.assertEqual(result["rclone_refresh"], "custom")
                self.assertIsNone(result["review"])
                self.assertNotIn("********", str(result))
        for key in ("rclone_rc", "rclone_rc.url"):
            with patch.dict(self.body, locked=[key]):
                self.assertEqual(self.check()["rclone_refresh"], "locked")
        with patch.dict(self.body, restart_required=True):
            self.assertIsNone(self.check()["review"])
        self.assertFalse(self.writes)

    def test_native_conflict_or_unchanged_readback_is_not_success(self):
        review = self.check()["review"]
        for code in (409, 200):
            with self.subTest(code=code):

                def conflict(service, method, *args, **kwargs):
                    if method == "PATCH":
                        return {"status": code, "body": {"detail": "private response"}}
                    return self.respond(service, method, *args, **kwargs)

                self.api.side_effect = conflict
                with self.assertRaises(checks.SetupCheckError) as caught:
                    self.check(review)
                self.assertNotIn("private response", str(caught.exception))
        self.assertFalse(self.writes)

    def test_recovery_and_unregistered_listener_prevent_native_io(self):
        self.journal.return_value = {"recovery_required": True}
        with self.assertRaises(checks.SetupCheckError):
            self.check()
        self.journal.return_value = None
        self.native.poll.return_value = 1
        with self.assertRaises(checks.SetupCheckError):
            self.check()
        self.api.assert_not_called()

    def test_manual_and_trimmed_effective_categories_precede_lock_checks(self):
        self.body["locked"] = ["sab.categories"]
        for manual, categories in (
            (" sonarr-example ", []),
            ("*", [" sonarr-example "]),
        ):
            self.sab.update(manual_category=manual, categories=categories)
            self.category()
            self.assertEqual(self.check()["category_status"], "ready")
        self.sab.update(manual_category="*", categories=[])
        self.assertEqual(self.check()["category_status"], "locked")
        with self.assertRaises(ArrClientReconciliationError) as caught:
            self.category()
        self.assertEqual(caught.exception.reason_code, "category_locked")
        self.assertFalse(self.writes)

    def test_legacy_runtime_does_not_receive_revision_writes_or_tuning(self):
        self.body.pop("revision")
        self.body["settings"].pop("rclone_rc")
        self.assertEqual(self.check()["rclone_refresh"], "upgrade_required")
        self.assertEqual(self.check()["category_status"], "upgrade_required")
        with self.assertRaises(ArrClientReconciliationError) as caught:
            self.category()
        self.assertEqual(caught.exception.reason_code, "category_upgrade_required")
        self.service["mount_backend"] = "fuse"
        self.assertEqual(self.check()["fuse_tuning"], "upgrade_required")
        self.sab["manual_category"] = "sonarr-example"
        self.category()
        self.assertFalse(self.writes)

    def test_effective_fuse_settings_are_not_a_mount_health_claim(self):
        self.service["mount_backend"] = "fuse"
        result = self.check()
        self.assertEqual(result["fuse_tuning"], "supported")
        self.assertEqual(result["rclone_refresh"], "not_applicable")
        self.body["restart_required"] = True
        self.assertEqual(self.check()["fuse_tuning"], "restart_required")
        self.assertFalse(self.writes)

    def test_setup_admission_and_lock_are_released_on_error_and_contention(self):
        from contextlib import nullcontext
        from utils import infinidysk_migration_admission as admission
        import threading

        lock = threading.Lock()
        with (
            patch.object(
                admission, "admit_v2_job", side_effect=lambda kind: nullcontext()
            ) as admit,
            patch.object(admission, "INFINIDYSK_NATIVE_SETTINGS_LOCK", lock),
        ):
            with lock, self.assertRaises(checks.SetupCheckError):
                checks.setup_checks(self.handler, self.manager)
            self.api.assert_not_called()
            self.api.side_effect = OSError("private fixture")
            with self.assertRaises(checks.SetupCheckError) as error:
                checks.setup_checks(self.handler, self.manager)
            self.assertNotIn("private fixture", str(error.exception))
            self.assertFalse(lock.locked())
            self.api.side_effect = self.respond
            self.assertEqual(
                checks.setup_checks(self.handler, self.manager)["rclone_refresh"],
                "available",
            )
            self.assertFalse(lock.locked())
            self.assertEqual(admit.call_count, 3)
            admit.assert_called_with("major")

    def test_file_logger_only_removes_exact_log_flags_for_normal_and_prepared_argv(
        self,
    ):
        saved = self.instance["command"]
        self.instance["log_file"] = "fixture.log"
        for option in (["--log-file", "mount.log"], ["--log-file=mount.log"]):
            with self.subTest(option=option):
                self.instance["command"] = [*saved, *option]
                self.owner.args = saved
                self.assertEqual(self.check()["rclone_refresh"], "available")
                with patch(
                    "utils.infinidysk_v2_rclone.prepared_rclone_command",
                    return_value=[*saved, *option, "--links"],
                ):
                    self.owner.args = [*saved, "--links"]
                    self.assertEqual(self.check()["rclone_refresh"], "available")
                    self.owner.args = [*saved, "--links", "--unexpected"]
                    self.assertEqual(self.check()["rclone_refresh"], "unverified")
                with patch.dict(self.instance, log_file=""):
                    self.owner.args = saved
                    self.assertEqual(self.check()["rclone_refresh"], "unverified")
        self.assertFalse(self.writes)

    def test_readback_rejects_owner_replacement_without_repeating_write(self):
        preview = self.check()

        def replace_owner(service, method, *args, **kwargs):
            response = self.respond(service, method, *args, **kwargs)
            if method == "PATCH":
                self.owner.pid = 44
                self.listeners[44] = self.listeners[43]
            return response

        self.api.side_effect = replace_owner
        with self.assertRaises(checks.SetupCheckError):
            self.check(preview["review"])
        self.assertEqual(len(self.writes), 1)

    def test_prepared_mount_requires_exact_validated_adaptation(self):
        canonical = [*self.instance["command"], "--links", "--dir-cache-time=20s"]
        self.owner.args = canonical
        with patch(
            "utils.infinidysk_v2_rclone.prepared_rclone_command", return_value=canonical
        ):
            self.assertEqual(self.check()["rclone_refresh"], "available")
            self.owner.args = [*canonical, "--rc-user=custom"]
            self.assertEqual(self.check()["rclone_refresh"], "unverified")
        self.api.assert_called()
        self.assertFalse(self.writes)

    def test_changed_revision_during_performance_check_is_unverified(self):
        self.service["mount_backend"] = "fuse"

        def update(service, method, path, *args, **kwargs):
            if path == "/api/v1/performance":
                self.body["revision"] = "changed"
            return self.respond(service, method, path, *args, **kwargs)

        self.api.side_effect = update
        self.assertEqual(self.check()["fuse_tuning"], "unverified")


class ListenerPermissionTests(unittest.TestCase):
    def test_direct_listener_requires_one_matching_socket_and_exact_bind_scope(self):
        from utils import infinidysk_v2_listener as listener

        def connection(address, port=5572, state=listener.psutil.CONN_LISTEN):
            return SimpleNamespace(
                status=state, laddr=SimpleNamespace(ip=address, port=port)
            )

        child = Mock()
        local = connection("127.0.0.1")
        wildcard = connection("0.0.0.0")
        for rows, local_only, expected in (
            ([], False, False),
            ([connection("127.0.0.1", 5573)], True, False),
            (
                [connection("127.0.0.1", state=listener.psutil.CONN_ESTABLISHED)],
                True,
                False,
            ),
            ([connection("192.0.2.1")], False, False),
            ([local, wildcard], False, False),
            ([local, local], True, False),
            ([wildcard], True, False),
            ([wildcard], False, True),
            ([local, connection("0.0.0.0", 5573)], True, True),
        ):
            with self.subTest(rows=rows, local_only=local_only):
                child.net_connections.return_value = rows
                self.assertEqual(
                    listener.owns_listener(child, 5572, local_only), expected
                )
                child.net_connections.assert_called_with(kind="tcp")
        child.uids.assert_not_called()

    def test_denied_proc_access_runs_only_as_child_and_proves_success(self):
        import subprocess
        from utils import infinidysk_v2_listener as listener

        child = Mock(pid=18)
        child.create_time.return_value = 3.25
        child.uids.return_value.effective = 99
        child.gids.return_value.effective = 100
        child.net_connections.side_effect = listener.psutil.AccessDenied()
        with (
            patch.object(listener.os, "geteuid", return_value=0),
            patch.object(listener.subprocess, "run") as run,
        ):
            for result, expected in [
                (subprocess.CompletedProcess([], 0, b"owned\n"), True),
                (subprocess.CompletedProcess([], 0, b""), False),
                (subprocess.CompletedProcess([], 1, b"owned\n"), False),
            ]:
                run.return_value = result
                self.assertEqual(listener.owns_listener(child, 3333, False), expected)
                self.assertEqual(
                    run.call_args.args[0][-4:], ["18", "3.25", "3333", "0"]
                )
                for key, value in {
                    "env": {},
                    "user": 99,
                    "group": 100,
                    "extra_groups": [],
                    "timeout": 2,
                }.items():
                    self.assertEqual(run.call_args.kwargs[key], value)
            run.side_effect = subprocess.TimeoutExpired(["helper"], 2)
            self.assertFalse(listener.owns_listener(child, 3333, False))
            run.reset_mock()
            child.uids.return_value.effective = 0
            self.assertFalse(listener.owns_listener(child, 3333, False))
            run.assert_not_called()
