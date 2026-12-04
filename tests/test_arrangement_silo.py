import json
import unittest

from utils.arrangement_http import ApiResponse
from utils.arrangement_media import apply_media, inspect_media


class NativeSiloClient:
    def __init__(self):
        self.fresh = True
        self.libraries = []
        self.calls = []
        self.factory_calls = []
        self.trash = "false"
        self.restart_required = False
        self.autoscan = False
        self.poll_interval, self.debounce = 300, 10
        self.started_at = "2026-01-01T00:00:00Z"
        self.server_id = "fixture-native-server"
        self.running_polls = []
        self.active_scans = 0
        self.task_state = "idle"
        self.settings_revision = 1
        self.etag_header = "ETag"

    def factory(self, url, **kwargs):
        self.factory_calls.append((url, kwargs))
        return self

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if path == "/api/v2/system/setup":
            value = {"needs_setup": self.fresh}
        elif path == "/api/v2/auth/setup":
            if not self.fresh:
                return ApiResponse(409, b"{}")
            self.fresh = False
            value = {"access_token": "fixture-admin-session"}
        elif path == "/api/v2/admin/api-keys":
            value = {"key": "fixture-dedicated-key"}
        elif path == "/api/v2/libraries":
            if method == "POST":
                self.libraries.append(
                    {**kwargs["json"], "id": str(len(self.libraries) + 1)}
                )
                value = self.libraries[-1]
            else:
                value = {"items": self.libraries, "page": {"has_more": False}}
        elif path == "/api/v2/admin/sessions":
            value = {"items": [], "page": {"has_more": False}}
        elif path == "/api/v2/admin/settings/effective":
            value = {"scanner.empty_trash_after_scan": self.trash}
        elif path == "/api/v2/admin/server/status":
            value = {
                "restart_required": self.restart_required,
                "started_at": self.started_at,
            }
        elif path == "/api/v2/admin/autoscan/settings":
            value = {
                "enabled": self.autoscan,
                "default_poll_interval_seconds": self.poll_interval,
                "debounce_seconds": self.debounce,
            }
        elif path == "/api/v2/admin/autoscan/status":
            value = {
                "enabled": self.autoscan,
                "running_polls": self.running_polls,
                "active_scans": self.active_scans,
                "accepted_scans": 0,
                "running_scans": 0,
            }
        elif path == "/api/v2/admin/tasks":
            value = {
                "items": [
                    {"key": key, "state": self.task_state}
                    for key in (
                        "scan_libraries",
                        "autoscan_poll",
                        "autoscan_webhook_retry",
                    )
                ]
            }
        elif path == "/api/v2/system/identity":
            value = {"server_id": self.server_id}
        else:
            raise AssertionError((method, path))
        headers = (
            {self.etag_header: f'"settings-{self.settings_revision}"'}
            if path == "/api/v2/admin/settings/effective"
            else {}
        )
        return ApiResponse(200, json.dumps(value).encode(), headers)


class SiloArrangementTests(unittest.TestCase):
    def setUp(self):
        self.client = NativeSiloClient()
        self.config = {"silo": {"process_name": "Silo Server", "port": 8070}}
        self.values = {}
        self.payload = {"arrangement": {"values": self.values}}

    def run_action(self, kind, *, apply=True):
        action = {"service_key": "silo", "source": "silo", "action": kind}
        run = apply_media if apply else inspect_media
        return run(
            action, self.config, self.payload, client_factory=self.client.factory
        )

    def credentials(self):
        self.values.update(
            {
                "silo::admin_username": "fixture-admin",
                "silo::admin_email": "admin@example.test",
                "silo::admin_password": "fixture-initial-password",
            }
        )

    def test_inspect_never_creates_first_administrator(self):
        self.credentials()
        result = self.run_action("account", apply=False)
        self.assertEqual(result["execution"], "planned")
        self.assertTrue(all(method == "GET" for method, _, _ in self.client.calls))

    def test_first_setup_requires_email_and_exchanges_password_for_private_key(self):
        self.values.update(
            {
                "silo::admin_username": "fixture-admin",
                "silo::admin_password": "fixture-initial-password",
            }
        )
        result = self.run_action("account")
        self.assertIn("silo::admin_email", result["missing_inputs"])
        self.credentials()
        result = self.run_action("account")
        self.assertEqual(result["execution"], "applied")
        self.assertEqual(
            result["_private_values"], {"silo::api_key": "fixture-dedicated-key"}
        )
        self.assertIn("silo::admin_password", result["_clear_inputs"])
        public = {
            key: value for key, value in result.items() if not key.startswith("_")
        }
        self.assertNotIn("fixture-dedicated-key", json.dumps(public))
        self.assertNotIn("fixture-initial-password", json.dumps(public))
        self.assertTrue(
            all(path.startswith("/api/v2/") for _, path, _ in self.client.calls)
        )

    def test_existing_account_is_never_reset_even_when_credentials_supplied(self):
        self.client.fresh = False
        self.credentials()
        self.values["silo::api_key"] = "fixture-existing-key"
        result = self.run_action("account")
        self.assertEqual(result["execution"], "already_present")
        self.assertTrue(all(method == "GET" for method, _, _ in self.client.calls))

    def library(self, **updates):
        self.values["silo::api_key"] = "fixture-existing-key"
        self.values["silo::libraries"] = [
            {
                "name": "Movies",
                "media_type": "movie",
                "paths": ["/media/movies"],
                "create_if_missing": True,
                "scan_on_create": True,
                **updates,
            }
        ]

    def test_library_creation_requires_explicit_initial_scan_consent(self):
        self.library(scan_on_create=False)
        result = self.run_action("libraries")
        self.assertEqual(result["execution"], "waiting_input")
        self.assertFalse(any(method == "POST" for method, _, _ in self.client.calls))
        self.library()
        result = self.run_action("libraries")
        self.assertEqual(result["execution"], "applied")
        self.assertEqual(
            self.client.libraries,
            [
                {
                    "id": "1",
                    "name": "Movies",
                    "type": "movies",
                    "paths": ["/media/movies"],
                }
            ],
        )
        again = self.run_action("libraries")
        self.assertEqual(again["execution"], "already_present")
        self.assertEqual(sum(method == "POST" for method, _, _ in self.client.calls), 1)

    def test_existing_library_mismatch_is_preserved(self):
        self.library()
        self.client.libraries = [
            {"id": "9", "name": "Movies", "type": "movies", "paths": ["/other/movies"]}
        ]
        result = self.run_action("libraries")
        self.assertEqual(result["execution"], "waiting_input")
        self.assertFalse(any(method != "GET" for method, _, _ in self.client.calls))

    def test_scan_count_does_not_claim_a_library_created_by_another_actor(self):
        self.library()
        request = self.client.request
        reads = 0

        def raced(method, path, **kwargs):
            nonlocal reads
            if method == "GET" and path == "/api/v2/libraries":
                reads += 1
                if reads == 2:
                    self.client.libraries = [
                        {
                            "id": "9",
                            "name": "Movies",
                            "type": "movies",
                            "paths": ["/media/movies"],
                        }
                    ]
            return request(method, path, **kwargs)

        self.client.request = raced
        result = self.run_action("libraries")
        self.assertEqual(result["execution"], "already_present")
        self.assertEqual(result["evidence"]["initial_scans_requested"], 0)
        self.assertEqual(result["evidence"]["libraries_created"], 0)
        self.assertFalse(any(method == "POST" for method, _, _ in self.client.calls))

    def test_final_readback_does_not_mark_two_libraries_verified_if_one_disappeared(
        self,
    ):
        self.library()
        self.values["silo::libraries"].append(
            {
                "name": "Shows",
                "media_type": "show",
                "paths": ["/media/shows"],
                "create_if_missing": True,
                "scan_on_create": True,
            }
        )
        request = self.client.request

        def changed(method, path, **kwargs):
            response = request(method, path, **kwargs)
            if (
                method == "POST"
                and path == "/api/v2/libraries"
                and kwargs["json"]["name"] == "Shows"
            ):
                self.client.libraries = [
                    row for row in self.client.libraries if row["name"] == "Shows"
                ]
            return response

        self.client.request = changed
        result = self.run_action("libraries")
        self.assertEqual(result["execution"], "waiting_input")
        self.assertNotEqual(result["verification"], "passed")
        self.assertIn("Not all selected Silo libraries", result["reason"])
        self.assertEqual(sum(method == "POST" for method, _, _ in self.client.calls), 2)

    def test_unsupported_content_types_and_system_paths_are_refused(self):
        for updates in (
            {"media_type": "book"},
            {"paths": ["/config"]},
            {"paths": ["/media/../etc"]},
        ):
            with self.subTest(updates=updates):
                self.library(**updates)
                self.assertEqual(
                    self.run_action("libraries")["execution"], "waiting_input"
                )
        self.assertFalse(any(method != "GET" for method, _, _ in self.client.calls))

    def test_protection_requires_restart_and_disabled_autoscan_without_mutation(self):
        self.client.trash = "true"
        self.assertEqual(self.run_action("protection")["execution"], "waiting_input")
        self.client.trash = "false"
        self.client.restart_required = True
        self.assertEqual(self.run_action("protection")["execution"], "waiting_input")
        self.client.restart_required = False
        self.client.autoscan = True
        self.assertEqual(self.run_action("protection")["execution"], "waiting_input")
        self.client.autoscan = False
        self.assertEqual(self.run_action("protection")["verification"], "passed")
        self.assertTrue(all(method == "GET" for method, _, _ in self.client.calls))


if __name__ == "__main__":
    unittest.main()
