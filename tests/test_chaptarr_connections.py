"""Exercise the actual plan and setup transport boundary with private synthetic state."""

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils.arrangement_http import ApiClient, ApiResponse
from utils.arrangement_plan import build_plan
from utils.arrangement_runtime import ArrangementRuntime
from utils import chaptarr_connections as books

DEFAULTS = json.loads(
    (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
)


def response(body, status=200):
    return ApiResponse(status, json.dumps(body).encode())


def schema(impl):
    return {
        "implementation": impl,
        "configContract": impl + "Settings",
        "fields": [
            {"name": name}
            for name in (
                "host",
                "port",
                "useSsl",
                "urlBase",
                "username",
                "password",
                "apiKey",
                "audiobookCategory",
                "ebookCategory",
                "musicCategory",
            )
        ],
    }


class BookSetupTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(DEFAULTS)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.xml = self.root / "config.xml"
        self.xml.write_text("<Config><ApiKey>book-fixture</ApiKey></Config>")
        self.book = self.cfg["chaptarr"]
        self.book.update(enabled=True, config_dir=str(self.root))
        for name in books.CORES:
            self.cfg[name]["enabled"] = True
        self.cfg["infinidysk"]["env"].update(FRONTEND_BACKEND_API_KEY="infini-fixture")
        self.cfg["altmount"]["env"].update(ALTMOUNT_API_KEY="alt-fixture")
        self.cfg["decypharr"].update(
            config_dir=str(self.root), config_file=str(self.root / "config.json")
        )
        (self.root / "config.json").write_text('{"url_base":"/download"}')
        (self.root / "auth.json").write_text('{"api_token":"decy-fixture"}')
        self.runtime = ArrangementRuntime(
            SimpleNamespace(config=self.cfg), Mock(), Mock(), Mock()
        )
        self.calls = []
        self.schemas = [schema("QBittorrent"), schema("Sabnzbd")]
        self.saved = []
        self.legacy = ["tv"]
        self.decy = {
            "arrs": [{"name": "movies", "host": "other", "token": "other-fixture"}],
            "categories": ["movies"],
            "usenet": {"providers": [{"name": "fixture"}]},
        }
        self.qbit = {"movies": {}}
        self.alt = {
            "providers": [],
            "sabnzbd": {
                "enabled": True,
                "categories": [{"name": "tv", "dir": "keep", "order": 0}],
            },
        }
        self.fail_test = False
        self.native = ["movies"]
        # Do not inspect a controller's recovery journal in isolated API tests.
        self.enterContext(
            patch(
                "utils.infinidysk_v2_arr_sync._admission_recovery_pending",
                return_value=False,
            )
        )
        self.enterContext(
            patch("utils.infinidysk_v2_update.native_update_state", return_value=None)
        )
        self.status = {
            "appData": str(self.root),
            "startupPath": self.book["runtime_dir"],
        }
        self.enterContext(
            patch.object(ApiClient, "request", autospec=True, side_effect=self.request)
        )

    def request(self, client, method, path, **kw):
        self.calls.append((method, path))
        payload = kw.get("json")
        self.assertTrue(client.managed)
        self.assertTrue(client.base_url.startswith("http://127.0.0.1:"))
        if path.startswith(("/downloadclient", "/system")):
            self.assertTrue(client.base_url.endswith("/chaptarr/api/v1"))
            self.assertEqual(client.headers["X-Api-Key"], "book-fixture")
        if path == "/system/status":
            return response(self.status)
        if path == "/downloadclient/schema":
            return response(self.schemas)
        if path == "/downloadclient/test":
            return response(
                [{"errorMessage": "private-fixture"}]
                if self.fail_test
                else {"successMessages": [], "resource": payload}
            )
        if path == "/downloadclient":
            if method == "GET":
                return response(self.saved)
            self.assertEqual(method, "POST")
            self.saved.append({**copy.deepcopy(payload), "id": len(self.saved) + 1})
            return response(self.saved[-1], 201)
        if path == "/api/get-config":
            return response(
                {
                    "configItems": [
                        {
                            "configName": "api.categories",
                            "configValue": ",".join(self.legacy),
                        }
                    ]
                }
            )
        if path == "/api/update-config":
            self.assertEqual(set(kw["data"]), {"api.categories"})
            self.legacy = kw["data"]["api.categories"].split(",")
            return response({})
        if path == "/api/config":
            if method == "POST":
                self.assertLessEqual(set(payload), {"categories", "arrs"})
                self.decy.update(copy.deepcopy(payload))
                return response({"success": True})
            return response(
                self.alt if self.book["core_service"] == "altmount" else self.decy
            )
        if path == "/api/config/sabnzbd":
            self.assertEqual(set(payload["sabnzbd"]), {"categories"})
            self.alt["sabnzbd"].update(payload["sabnzbd"])
            return response({})
        if path == "/api/v2/auth/login":
            self.assertEqual(kw["data"]["username"], "http://127.0.0.1:8789/chaptarr")
            return ApiResponse(200, b"Ok.")
        if path == "/api/v2/torrents/categories":
            return response(self.qbit)
        if path == "/api/v2/torrents/createCategory":
            self.qbit[kw["data"]["category"]] = {}
            return response({})
        if path.endswith("/api"):
            if kw["params"]["mode"] == "version":
                return response({"version": "4.0"})
            return response(
                {
                    "config": {
                        "categories": [
                            {"name": name} for name in self.decy["categories"]
                        ]
                    }
                }
            )
        self.fail(f"Unexpected route {method} {path}")

    def plan(self, **options):
        payload = {
            "optional_services": ["chaptarr"],
            "optional_service_options": {"chaptarr": options},
        }
        plan = build_plan(payload, self.cfg, DEFAULTS, plan_id="b" * 32)
        return {
            a["action"]: a for a in plan["actions"] if a["source"] == "chaptarr"
        }, payload

    def connect(self, core, *, inspect=False):
        self.book.update(core_service=core)
        actions, payload = self.plan(core_service=core)
        item = actions["provider." + core]
        self.assertEqual(item["declared_automation"], "automatic")
        result = (self.runtime.inspect if inspect else self.runtime.apply)(
            item, payload
        )
        self.assertNotIn("fixture", json.dumps(result))
        return result

    def test_absent_blank_and_cleared_core_are_manual_even_with_saved_preferences(self):
        self.book.update(
            use_prowlarr=True, use_audiobookshelf=True, ebook_root="/books"
        )
        self.book.pop("core_service")
        for opts in (
            {},
            {"core_service": None},
            {"core_service": ""},
            {"core_service": "  "},
        ):
            actions, payload = self.plan(**opts)
            self.assertEqual(
                set(actions),
                {
                    "runtime",
                    "account",
                    "library",
                    "indexers",
                    "audiobookshelf",
                    "consumer_paths",
                },
            )
            for task in ("library", "indexers", "audiobookshelf"):
                self.assertEqual(
                    self.runtime.apply(actions[task], payload)["automation"], "manual"
                )
        self.assertFalse(self.calls)
        self.book.update(core_service="decypharr")
        actions, _ = self.plan(core_service="")
        self.assertIn("library", actions)
        self.assertNotIn("book_roots", actions)

    def test_old_plan_cannot_reactivate_a_cleared_core(self):
        actions, payload = self.plan(core_service="altmount")
        for name in ("provider.altmount", "book_roots"):
            self.assertEqual(
                self.runtime.apply(actions[name], payload)["execution"], "waiting_input"
            )
        self.assertFalse(self.calls)

    def test_manual_startup_schedules_nothing_and_stale_timer_stops(self):
        handler = SimpleNamespace(shutting_down=False)
        with patch(
            "utils.integration_result.BoundedIntegrationRetry.schedule"
        ) as schedule:
            books.schedule_book_setup(self.cfg, handler, Mock())
            schedule.assert_not_called()
            self.book.update(core_service="decypharr")
            books.schedule_book_setup(self.cfg, handler, Mock())
            callback = schedule.call_args.args[0]
            self.book.update(core_service="")
            callback()
            self.assertFalse(self.calls)

    def test_cold_start_missing_key_waits_but_unsafe_file_stops(self):
        self.xml.unlink()
        self.assertTrue(self.connect("decypharr")["retryable"])
        self.xml.write_text("<Config/>")
        self.assertEqual(self.connect("decypharr")["execution"], "waiting_dependency")
        self.xml.unlink()
        self.xml.symlink_to(self.root / "other")
        self.assertFalse(self.connect("decypharr")["retryable"])
        self.assertFalse(self.calls)

    def test_startup_defers_during_database_or_backup_work(self):
        from utils.arrangement_state import SetupConflict

        self.book.update(core_service="decypharr")
        with (
            patch(
                "utils.integration_result.BoundedIntegrationRetry.schedule"
            ) as schedule,
            # Other legacy tests install an intentionally incomplete api.routers
            # package. Isolate the lazy import instead of resolving its attributes.
            patch.dict(
                sys.modules,
                {
                    "api.routers.setup": SimpleNamespace(
                        _mutation_guard=Mock(side_effect=SetupConflict("blocked")),
                        SetupConflict=SetupConflict,
                    ),
                },
            ),
        ):
            books.schedule_book_setup(
                self.cfg, SimpleNamespace(shutting_down=False), Mock()
            )
            schedule.call_args.args[0]()
            self.assertEqual(schedule.call_count, 2)
            self.assertFalse(self.calls)

    def test_playback_endpoint_drift_revokes_notification_permission(self):
        self.book.update(core_service="altmount", use_audiobookshelf=True)
        self.cfg["audiobookshelf"].update(enabled=True)
        actions, payload = self.plan(core_service="altmount", use_audiobookshelf=True)

        def changed(*args, check, **kwargs):
            self.cfg["audiobookshelf"]["port"] += 1
            check()
            self.fail("The stale endpoint was accepted")

        with patch(
            "utils.chaptarr_library.reconcile_audiobookshelf", side_effect=changed
        ):
            self.assertEqual(
                self.runtime.apply(actions["book_notifications"], payload)["execution"],
                "waiting_input",
            )

    def test_plan_fields_stay_scoped_and_keep_key_private(self):
        actions, payload = self.plan(core_service="decypharr", use_audiobookshelf=True)
        self.assertEqual(len(actions["book_roots"]["input_fields"]), 4)
        self.assertEqual(
            actions["book_notifications"]["input_fields"],
            ["chaptarr::audiobookshelf_api_key"],
        )
        self.assertIn(
            "chaptarr::book_roots", actions["book_notifications"]["prerequisites"]
        )
        self.assertIn(
            "/mnt/debrid/decypharr_symlinks/chaptarr", actions["book_roots"]["reason"]
        )
        payload["arrangement"] = {
            "values": {"chaptarr::audiobookshelf_api_key": "override-fixture"}
        }
        self.assertNotIn(
            "override-fixture",
            json.dumps(build_plan(payload, self.cfg, DEFAULTS, plan_id="a" * 32)),
        )

    def test_never_accept_failed_or_foreign_native_test_envelopes(self):
        body = {
            "name": "Books",
            "implementation": "Sabnzbd",
            "configContract": "SabnzbdSettings",
        }
        ok = {"successMessages": [], "resource": body}
        self.assertTrue(books.native_test_passed(ok, body))
        for invalid in (
            {"resource": body},
            {**ok, "errors": [{}]},
            {**ok, "success": False},
            {**ok, "resource": {**body, "name": "Other"}},
        ):
            self.assertFalse(books.native_test_passed(invalid, body))

    def test_invalid_settings_rejected_before_any_setup(self):
        for opts in (
            {"ebook_category": "Chaptarr"},
            {"audiobook_category": "../other"},
            {"core_service": "infinidysk,decypharr"},
            {"core_service": []},
            {"ebook_root": "relative"},
            {"use_prowlarr": 1},
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.plan(**{"core_service": "decypharr", **opts})
        self.assertFalse(self.calls)

    def test_custom_xml_and_effective_auth_override(self):
        self.assertEqual(books.chaptarr_endpoint(self.book)[1], "book-fixture")
        self.xml.rename(self.root / "other.xml")
        self.xml.symlink_to(self.root / "other.xml")
        with self.assertRaises(ValueError):
            books.chaptarr_endpoint(self.book)
        self.book["env"]["Chaptarr__Auth__ApiKey"] = "override"
        self.assertEqual(books.chaptarr_endpoint(self.book)[1], "override")
        with (
            patch.dict(os.environ, {"CHAPTARR__AUTH__APIKEY": "conflict"}),
            self.assertRaises(ValueError),
        ):
            books.chaptarr_endpoint(self.book)

    def test_decypharr_both_protocols_reconcile_independent_categories_once(self):
        self.book.update(audiobook_category="listen", ebook_category="read")
        self.assertEqual(
            self.connect("decypharr", inspect=True)["execution"], "planned"
        )
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.assertEqual(self.connect("decypharr")["verification"], "passed")
        self.assertEqual(self.connect("decypharr")["execution"], "already_present")
        self.assertEqual(len(self.saved), 2)
        self.assertEqual(
            [c["implementation"] for c in self.saved], ["QBittorrent", "Sabnzbd"]
        )
        self.assertEqual(self.decy["categories"], ["movies", "listen", "read"])
        self.assertEqual(set(self.qbit), {"movies", "listen", "read"})
        self.assertEqual(self.decy["arrs"][0]["token"], "other-fixture")
        for body in self.saved:
            fields = {f["name"]: f.get("value") for f in body["fields"]}
            self.assertEqual(fields["audiobookCategory"], "listen")
            self.assertEqual(fields["ebookCategory"], "read")
            self.assertFalse(fields["musicCategory"])
            self.assertFalse(body["removeCompletedDownloads"])
        self.assertEqual(self.calls.count(("POST", "/api/config")), 1)

    def test_dual_callbacks_are_stable_across_reordering_and_block_conflicting_ebook(
        self,
    ):
        from utils.chaptarr_downloads import _read_config

        self.decy["arrs"].append(
            {"name": "books-other", "host": "other", "token": "other-fixture"}
        )

        reads = 0

        def reordered(*args):
            nonlocal reads
            reads += 1
            data, accounts = _read_config(*args)
            if reads % 2 == 0:
                data["arrs"].reverse()
            return data, accounts

        with patch("utils.chaptarr_downloads._read_config", side_effect=reordered):
            self.assertEqual(self.connect("decypharr")["verification"], "passed")
        rows = self.decy["arrs"]
        self.assertCountEqual(
            [row["name"] for row in rows],
            ["books-other", "movies", "chaptarr", "chaptarr-ebooks"],
        )
        self.assertEqual(self.connect("decypharr")["execution"], "already_present")
        self.assertEqual(self.calls.count(("POST", "/api/config")), 1)
        ebook = next(row for row in rows if row["name"] == "chaptarr-ebooks")
        ebook["token"] = "stale-fixture"
        self.calls.clear()
        self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        ebook["token"] = "book-fixture"
        rows.append(dict(ebook))
        self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.assertTrue(all(method == "GET" for method, _ in self.calls))

    def test_unrelated_case_variant_callbacks_survive_but_book_aliases_block(self):
        self.decy["arrs"].append(
            {"name": "Movies", "host": "another", "token": "separate-fixture"}
        )
        originals = copy.deepcopy(self.decy["arrs"])
        self.assertEqual(self.connect("decypharr")["verification"], "passed")
        self.assertEqual(self.decy["arrs"][:2], originals)
        self.decy["arrs"].reverse()
        self.assertEqual(self.connect("decypharr")["execution"], "already_present")
        self.decy["arrs"].append(
            {"name": "CHAPTARR-ebooks", "host": "elsewhere", "token": "alias-fixture"}
        )
        self.calls.clear()
        self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.assertTrue(all(method == "GET" for method, _ in self.calls))

    def test_decypharr_callback_drift_before_save_does_not_replay_the_list(self):
        from utils.chaptarr_downloads import _read_config

        def concurrent(*args):
            data, accounts = _read_config(*args)
            self.decy["arrs"][0]["host"] = "changed"
            return data, accounts

        with patch("utils.chaptarr_downloads._read_config", side_effect=concurrent):
            self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.assertNotIn(("POST", "/api/config"), self.calls)

    def test_disabled_or_changed_callback_after_write_does_not_create_clients(self):
        self.decy["arrs"].append(
            {
                "name": "chaptarr",
                "host": "http://127.0.0.1:8789/chaptarr",
                "token": "book-fixture",
            }
        )
        original = self.request
        for endpoint, change in (
            ("/api/config", {"enabled": False}),
            ("/api/v2/auth/login", {"token": "other-fixture"}),
        ):

            def altered(client, method, path, **kwargs):
                result = original(client, method, path, **kwargs)
                if method == "POST" and path == endpoint:
                    self.decy["arrs"][-1].update(change)
                return result

            self.decy["arrs"] = self.decy["arrs"][:2]
            with self.subTest(endpoint=endpoint):
                # Bind the test transport as a real instance method, including changes during login.
                with patch.object(ApiClient, "request", new=altered):
                    self.assertEqual(
                        self.connect("decypharr")["execution"], "waiting_input"
                    )
                self.assertFalse(self.saved)

    def test_decypharr_without_usenet_adds_only_torrent(self):
        self.decy["usenet"]["providers"] = []
        self.assertEqual(self.connect("decypharr")["verification"], "passed")
        self.assertEqual(len(self.saved), 1)

    def test_legacy_categories_preserved_and_saved_client_retested(self):
        self.assertEqual(self.connect("infinidysk")["verification"], "passed")
        self.assertEqual(self.legacy, ["tv", "chaptarr", "chaptarr-ebooks"])
        self.assertEqual(self.connect("infinidysk")["execution"], "already_present")
        self.assertEqual(self.calls.count(("POST", "/api/update-config")), 1)
        self.assertEqual(self.calls.count(("POST", "/downloadclient/test")), 3)
        self.cfg["infinidysk"]["config_dir"] = "/nzbdav"
        self.assertEqual(
            books.managed_book_root(self.cfg, self.book),
            "/mnt/debrid/nzbdav-symlinks/chaptarr",
        )

    def test_altmount_never_replaces_an_existing_custom_client_or_category(self):
        self.assertEqual(self.connect("altmount")["verification"], "passed")
        self.assertEqual(len(self.alt["sabnzbd"]["categories"]), 3)
        self.assertEqual(self.alt["sabnzbd"]["categories"][0]["dir"], "keep")
        self.saved[0]["name"] = "Workstation"
        next(f for f in self.saved[0]["fields"] if f["name"] == "ebookCategory")[
            "value"
        ] = "manual"
        snapshot = copy.deepcopy(self.saved)
        self.calls.clear()
        self.assertEqual(self.connect("altmount")["execution"], "waiting_input")
        self.assertTrue(all(m == "GET" for m, p in self.calls))
        self.assertEqual(self.saved, snapshot)

    def test_no_changes_for_unknown_schema_ambiguous_callback_or_wrong_app(self):
        self.schemas[0]["fields"].pop(-2)
        self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.schemas[0] = schema("QBittorrent")
        self.decy["arrs"][0]["name"] = "chaptarr"
        self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.status["appData"] = "/elsewhere"
        self.assertEqual(self.connect("infinidysk")["execution"], "waiting_input")
        self.assertTrue(all(m == "GET" for m, p in self.calls))

    def test_failed_connection_test_is_redacted_and_retry_does_not_duplicate(self):
        self.fail_test = True
        self.assertEqual(self.connect("altmount")["execution"], "waiting_input")
        self.assertEqual(self.saved, [])
        self.fail_test = False
        self.assertEqual(self.connect("altmount")["verification"], "passed")
        self.assertEqual(self.calls.count(("PATCH", "/api/config/sabnzbd")), 1)

    def test_native_settings_contention_and_key_readiness_defer_without_writes(self):
        from utils.infinidysk_migration_admission import INFINIDYSK_NATIVE_SETTINGS_LOCK
        from utils.infinidysk_v2_arr_clients import ArrClientReconciliationError

        self.cfg["infinidysk"]["runtime_generation"] = "2"
        with INFINIDYSK_NATIVE_SETTINGS_LOCK:
            for kind in ("book_roots", "provider.infinidysk"):
                self.book.update(core_service="infinidysk")
                actions, payload = self.plan(core_service="infinidysk")
                outcome = self.runtime.apply(actions[kind], payload)
                self.assertEqual(outcome["execution"], "waiting_dependency")
                self.assertTrue(outcome["retryable"])
        self.assertFalse(self.calls)
        for code, retry in (
            ("native_key_unavailable", True),
            ("category_unverified", True),
            ("category_locked", False),
        ):
            with (
                self.subTest(code=code),
                patch(
                    "utils.infinidysk_v2_arr_clients._effective_native_key",
                    side_effect=ArrClientReconciliationError(code),
                ),
            ):
                outcome = self.connect("infinidysk")
                self.assertEqual(outcome["retryable"], retry)
                self.assertEqual(
                    outcome["execution"],
                    "waiting_dependency" if retry else "waiting_input",
                )
        self.assertFalse(self.saved)

    def test_final_saved_test_cannot_verify_a_revoked_route_or_rotated_app_key(self):
        from utils.chaptarr_downloads import _test

        for change in ("opt_out", "rotate"):
            self.xml.write_text("<Config><ApiKey>book-fixture</ApiKey></Config>")

            def revoke(client, row):
                _test(client, row)
                if row.get("id"):
                    if change == "opt_out":
                        self.book["core_service"] = ""
                    else:
                        self.xml.write_text(
                            "<Config><ApiKey>different-fixture</ApiKey></Config>"
                        )

            with (
                self.subTest(change=change),
                patch("utils.chaptarr_downloads._test", side_effect=revoke),
            ):
                result = self.connect("altmount")
                self.assertEqual(result["execution"], "waiting_input")
                self.assertNotEqual(result["verification"], "passed")
        self.assertEqual(len(self.saved), 1)

    def test_last_test_revalidates_both_saved_download_client_identities(self):
        from utils.chaptarr_downloads import _test

        def replace_first(client, row):
            _test(client, row)
            if row.get("id") and row["implementation"] == "Sabnzbd":
                self.saved[0]["id"] += 10

        with patch("utils.chaptarr_downloads._test", side_effect=replace_first):
            self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.assertEqual(len(self.saved), 2)

    def test_legacy_database_key_rotation_invalidates_native_test(self):
        self.cfg["infinidysk"]["env"].pop("FRONTEND_BACKEND_API_KEY", None)
        with patch(
            "utils.nzbdav_settings._infinidysk_database_api_key",
            side_effect=["before-fixture", "after-fixture"],
        ):
            result = self.connect("infinidysk")
        self.assertEqual(result["execution"], "waiting_input")
        self.assertNotEqual(result["verification"], "passed")
        self.assertEqual(len(self.saved), 1)

    def test_ebook_callback_drift_during_last_native_test_is_not_verified(self):
        from utils.chaptarr_downloads import _test

        def drift(client, row):
            _test(client, row)
            if row.get("id") and row["implementation"] == "Sabnzbd":
                next(r for r in self.decy["arrs"] if r["name"] == "chaptarr-ebooks")[
                    "token"
                ] = "changed-fixture"

        with patch("utils.chaptarr_downloads._test", side_effect=drift):
            self.assertEqual(self.connect("decypharr")["execution"], "waiting_input")
        self.assertEqual(len(self.saved), 2)

    def test_native_key_transport_not_ready_does_not_expose_private_details(self):
        self.cfg["infinidysk"]["runtime_generation"] = "2"
        with patch(
            "utils.infinidysk_v2_runtime.native_api_request",
            side_effect=ValueError("transport-fixture"),
        ):
            outcome = self.connect("infinidysk")
        self.assertEqual(outcome["execution"], "waiting_dependency")
        self.assertTrue(outcome["retryable"])
        self.assertFalse(self.saved)

    def test_file_backed_sab_uses_running_key_without_adopting_or_opening_a_file(self):
        cfg = self.cfg["infinidysk"]
        cfg.update(
            runtime_generation="2",
            env={"INFINIDYSK__SAB__API_KEY_FILE": "/run/secrets/download"},
        )
        before = copy.deepcopy(cfg)
        with (
            patch(
                "utils.infinidysk_v2_arr_clients._effective_native_key",
                return_value="effective-fixture",
            ),
            patch("utils.infinidysk_v2_arr_sync._ensure_sab_category"),
        ):
            self.assertEqual(self.connect("infinidysk")["verification"], "passed")
            self.assertEqual(before, cfg)
            fields = {
                field["name"]: field.get("value") for field in self.saved[0]["fields"]
            }
            self.assertEqual(fields["apiKey"], "effective-fixture")
            cfg["env"]["INFINIDYSK__SAB__API_KEY"] = "effective-fixture"
            self.assertEqual(self.connect("infinidysk")["execution"], "waiting_input")

    def test_native_infinidysk_uses_effective_key_and_revision_not_legacy(self):
        def native(_cfg, method, path, payload=None, **kwargs):
            if path.endswith("/keys/sab.api_key"):
                return {"status": 200, "body": {"value": "native-fixture"}}
            if method == "PATCH":
                self.assertEqual(payload["revision"], str(len(self.native)))
                self.native[:] = payload["changes"]["sab"]["categories"]
            return {
                "status": 200,
                "body": {
                    "settings": {"sab": {"categories": list(self.native)}},
                    "revision": str(len(self.native)),
                    "locked": [],
                },
            }

        cfg = self.cfg["infinidysk"]
        cfg.update(runtime_generation="2")
        cfg["env"]["INFINIDYSK__SAB__API_KEY"] = "native-fixture"
        with (
            patch("utils.infinidysk_v2_runtime.native_api_request", side_effect=native),
        ):
            self.assertEqual(self.connect("infinidysk")["verification"], "passed")
            self.assertEqual(self.native, ["movies", "chaptarr", "chaptarr-ebooks"])
            cfg["env"]["INFINIDYSK__SAB__API_KEY"] = "different-fixture"
            self.assertEqual(self.connect("infinidysk")["execution"], "waiting_input")
            self.assertNotIn(("POST", "/api/get-config"), self.calls)
