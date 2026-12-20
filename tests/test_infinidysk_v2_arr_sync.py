"""Recurring native credentials retain exact managed-client ownership."""

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests import test_infinidysk_v2_arr_clients as fixtures
from utils import infinidysk_v2_arr_sync as sync
from utils.infinidysk_v2_arr_clients import ArrClientReconciliationError, _fingerprint
from utils.integration_result import integration_targets


def coordinator_manager(test):
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    return SimpleNamespace(
        config={"infinidysk": {"v2_runtime_dir": str(root / "runtime")}},
        file_path=str(root / "dumb_config.json"),
    )


class RecurringArrTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ManagedClientTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.native()
        self.fixture.config["infinidysk"].update(enabled=True)
        self.key = fixtures._NATIVE_KEY
        self.fixture.config["infinidysk"]["env"] = {
            "INFINIDYSK__SAB__API_KEY": self.key
        }
        self.fixture.accepted = {self.key}
        self.fixture.stored_key = self.key
        # A genuinely unrelated downloader uses another endpoint.
        next(
            field for field in self.fixture.other["fields"] if field["name"] == "port"
        )["value"] = 9191
        self.adopt = Mock(
            side_effect=lambda manager, service, effective: service["env"].get(
                "INFINIDYSK__SAB__API_KEY", effective
            )
        )
        self.create = Mock(side_effect=AssertionError("Creation was not expected"))

    def run_sync(self, **kwargs):
        return sync.sync_arr_clients(
            self.fixture.config,
            request=self.fixture.request,
            native_key=lambda *_: self.key,
            create_client=self.create,
            adopt_key=self.adopt,
            **kwargs,
        )

    def ledger(self):
        return self.fixture.root / ".dumb-integrations.json"

    def production_generic_receipt(self, key, *, masked):
        """Create the ledger through the actual shared SAB-client producer."""
        from utils import nzbdav_settings
        from utils.decypharr_settings import _ARR_MASKED_SECRET

        schema = {
            "implementation": "Sabnzbd",
            "implementationName": "SABnzbd",
            "configContract": "SabnzbdSettings",
            "fields": copy.deepcopy(self.fixture.client["fields"]),
        }
        created = False
        manager = SimpleNamespace(
            config=self.fixture.config,
            get=lambda name, default=None: self.fixture.config.get(name, default),
        )

        def response(item):
            item = copy.deepcopy(item)
            if masked:
                next(
                    field
                    for field in item["fields"]
                    if field["name"].lower() == "apikey"
                )["value"] = _ARR_MASKED_SECRET
            return item

        def producer_request(url, token, method="GET", payload=None):
            nonlocal created
            self.assertEqual(token, "arr-fixture-only-token")
            if method == "GET":
                return (
                    (
                        [
                            response(self.fixture.client),
                            copy.deepcopy(self.fixture.other),
                        ]
                        if created
                        else [copy.deepcopy(self.fixture.other)]
                    )
                    if url.endswith("/downloadclient")
                    else response(self.fixture.client)
                )
            if method == "POST" and url.endswith("/downloadclient"):
                self.fixture.client = {**copy.deepcopy(payload), "id": 4}
                self.fixture.stored_key = key
                created = True
                return response(self.fixture.client)
            raise AssertionError("Unexpected producer operation")

        with patch.object(nzbdav_settings, "_get_sab_schema", return_value=schema):
            self.assertEqual(
                nzbdav_settings.ensure_nzbdav_download_client(
                    "http://127.0.0.1:8990",
                    "arr-fixture-only-token",
                    8181,
                    key,
                    "sonarr",
                    category="sonarr-infinidysk",
                    config_manager=manager,
                    request_fn=producer_request,
                ),
                (True, 4),
            )
        self.fixture.field("apiKey")["value"] = _ARR_MASKED_SECRET if masked else key
        original_request = self.fixture.request

        def native_request(origin, token, api, path, method="GET", payload=None):
            result = original_request(origin, token, api, path, method, payload)
            if method == "PUT" and path == "downloadclient/4":
                self.fixture.field("apiKey")["value"] = (
                    _ARR_MASKED_SECRET if masked else self.fixture.stored_key
                )
            if method == "GET" and isinstance(result, dict):
                return response(self.fixture.client)
            return result

        self.enterContext(
            patch.object(self.fixture, "request", side_effect=native_request)
        )
        return json.loads(self.ledger().read_text())["infinidysk.usenet"]

    def test_actual_generic_masked_receipt_is_recognized_without_test_fallback(self):
        self.production_generic_receipt(self.key, masked=True)
        with patch.object(
            sync,
            "_passes",
            side_effect=AssertionError(
                "Generic ownership must be recognized, not rescued by Test"
            ),
        ):
            self.assertFalse(self.run_sync()[0]["changed"])
        self.assertEqual(self.fixture.puts, [])
        self.assertIn(sync._OWNER, json.loads(self.ledger().read_text()))
        self.assertNotIn(self.key, self.ledger().read_text())

    def test_actual_generic_masked_receipt_repairs_rotated_native_key_same_id(self):
        previous = "previous-native-fixture-key"
        self.production_generic_receipt(previous, masked=True)
        before = copy.deepcopy(self.fixture.client)
        other = copy.deepcopy(self.fixture.other)
        self.fixture.accepted = {self.key}
        with patch.object(
            sync,
            "_passes",
            side_effect=AssertionError(
                "Old saved key cannot authorize itself after rotation"
            ),
        ):
            self.assertTrue(self.run_sync()[0]["changed"])
        expected = copy.deepcopy(before)
        next(
            field for field in expected["fields"] if field["name"].lower() == "apikey"
        )["value"] = self.key
        self.assertEqual(self.fixture.puts, [expected])
        self.assertEqual(self.fixture.other, other)
        self.assertFalse(self.run_sync()[0]["changed"])
        self.assertEqual(len(self.fixture.puts), 1)

    def test_actual_generic_receipt_rejects_visible_external_key_edit(self):
        self.production_generic_receipt("previous-native-fixture-key", masked=False)
        self.fixture.field("apiKey")["value"] = "externally-edited-fixture-key"
        self.fixture.stored_key = "externally-edited-fixture-key"
        self.fixture.accepted = {self.key}
        before, ledger = copy.deepcopy(self.fixture.client), self.ledger().read_text()
        with self.assertRaisesRegex(ArrClientReconciliationError, "no verified"):
            self.run_sync()
        self.assertEqual(self.fixture.puts, [])
        self.assertEqual(self.fixture.client, before)
        self.assertEqual(self.ledger().read_text(), ledger)

    def test_established_binding_keeps_visible_external_key_for_review(self):
        self.run_sync()
        self.fixture.field("apiKey")["value"] = "external-visible-fixture-key"
        self.fixture.stored_key = "external-visible-fixture-key"
        before, ledger = copy.deepcopy(self.fixture.client), self.ledger().read_text()
        with self.assertRaisesRegex(ArrClientReconciliationError, "scope changed"):
            self.run_sync()
        self.assertEqual(self.fixture.puts, [])
        self.assertEqual(self.fixture.client, before)
        self.assertEqual(self.ledger().read_text(), ledger)

    def test_established_binding_allows_visible_last_owned_key_during_rotation(self):
        previous = self.key
        self.production_generic_receipt(previous, masked=False)
        self.run_sync()
        self.key = "next-native-fixture-key"
        self.fixture.config["infinidysk"]["env"]["INFINIDYSK__SAB__API_KEY"] = self.key
        self.fixture.accepted = {self.key}
        self.assertTrue(self.run_sync()[0]["changed"])
        self.assertEqual(self.fixture.field("apiKey")["value"], self.key)
        self.assertEqual([item["id"] for item in self.fixture.puts], [4])

    def test_masked_client_does_not_authorize_malformed_native_credential_proof(self):
        self.run_sync()
        original = json.loads(self.ledger().read_text())
        for value in (None, "", "not-a-digest", 0, "A" * 64):
            with self.subTest(value=value):
                malformed = copy.deepcopy(original)
                if value is None:
                    malformed[sync._OWNER].pop("credential_fingerprint")
                else:
                    malformed[sync._OWNER]["credential_fingerprint"] = value
                self.ledger().write_text(json.dumps(malformed))
                before = self.ledger().read_text()
                with self.assertRaisesRegex(
                    ArrClientReconciliationError, "scope changed"
                ):
                    self.run_sync()
                self.assertEqual(self.fixture.puts, [])
                self.assertEqual(before, self.ledger().read_text())

    def test_visible_edit_during_candidate_test_is_preserved_before_native_put(self):
        self.production_generic_receipt(self.key, masked=False)
        self.run_sync()
        self.key = "next-native-fixture-key"
        self.fixture.config["infinidysk"]["env"]["INFINIDYSK__SAB__API_KEY"] = self.key
        self.fixture.accepted = {self.key}
        ledger = self.ledger().read_text()
        original_request = self.fixture.request

        def edited(origin, token, api, path, method="GET", payload=None):
            result = original_request(origin, token, api, path, method, payload)
            if (
                method == "POST"
                and path == "downloadclient/test"
                and sync._fields(payload).get("apikey") == self.key
            ):
                self.fixture.field("apiKey")[
                    "value"
                ] = "concurrent-external-fixture-key"
                self.fixture.stored_key = "concurrent-external-fixture-key"
            return result

        with (
            patch.object(self.fixture, "request", side_effect=edited),
            self.assertRaisesRegex(ArrClientReconciliationError, "scope changed"),
        ):
            self.run_sync()
        self.assertEqual(self.fixture.puts, [])
        self.assertEqual(
            "concurrent-external-fixture-key", self.fixture.field("apiKey")["value"]
        )
        self.assertEqual(ledger, self.ledger().read_text())

    def test_passing_legacy_client_binds_then_configured_key_change_repairs_same_id(
        self,
    ):
        original = copy.deepcopy(self.fixture.client)
        other = copy.deepcopy(self.fixture.other)
        self.assertFalse(self.run_sync()[0]["changed"])
        self.key = "second-native-fixture-sab-key"
        self.fixture.config["infinidysk"]["env"]["INFINIDYSK__SAB__API_KEY"] = self.key
        self.fixture.accepted = {self.key}
        self.assertTrue(self.run_sync()[0]["changed"])
        self.assertEqual(len(self.fixture.puts), 1)
        expected = copy.deepcopy(original)
        next(field for field in expected["fields"] if field["name"] == "apiKey")[
            "value"
        ] = self.key
        self.assertEqual(self.fixture.puts[0], expected)
        self.assertEqual(self.fixture.other, other)
        self.assertFalse(self.run_sync()[0]["changed"])
        self.assertEqual(len(self.fixture.puts), 1)
        raw = self.ledger().read_text()
        self.assertNotIn(self.key, raw)
        self.assertNotIn("arr-fixture-only-token", raw)
        self.assertEqual(json.loads(raw)[sync._OWNER]["client_id"], 4)

    def test_encoded_empty_success_binds_exact_client_and_still_rejects_drift(self):
        self.fixture.success = "{}"
        original = copy.deepcopy(self.fixture.client)
        other = copy.deepcopy(self.fixture.other)
        self.ledger().write_text(json.dumps({"unrelated.integration": {"keep": True}}))
        self.ledger().chmod(0o600)
        result = self.run_sync()[0]
        self.assertTrue(result["connection_verified"])
        self.assertFalse(result["changed"])
        self.assertEqual(result["client_id"], 4)
        self.assertEqual(self.fixture.client, original)
        self.assertEqual(self.fixture.other, other)
        self.assertEqual(self.fixture.puts, [])
        self.create.assert_not_called()
        ledger = self.ledger().read_text()
        self.assertEqual(json.loads(ledger)["unrelated.integration"], {"keep": True})
        self.assertEqual(json.loads(ledger)[sync._OWNER]["client_id"], 4)
        self.assertNotIn(self.key, ledger)
        self.assertNotIn("arr-fixture-only-token", ledger)
        self.fixture.client["tags"] = [22]
        with self.assertRaisesRegex(ArrClientReconciliationError, "scope changed"):
            self.run_sync()
        self.assertEqual(self.fixture.client["tags"], [22])
        self.assertEqual(self.fixture.puts, [])
        self.assertEqual(self.ledger().read_text(), ledger)

    def test_nonempty_encoded_test_preserves_unowned_client_and_truthful_review(self):
        self.fixture.success = '{"error":"connection rejected"}'
        original = copy.deepcopy(self.fixture.client)
        result = self.run_sync(continue_on_review=True)[0]
        self.assertEqual(result["reason_code"], "proof_missing")
        self.assertFalse(result["retryable"])
        self.assertIn("could not verify", result["message"])
        self.assertIn("Only if", result["message"])
        self.assertNotIn("save, then Test", result["message"])
        self.assertEqual(self.fixture.client, original)
        self.assertEqual(self.fixture.puts, [])
        self.assertFalse(self.ledger().exists())
        self.create.assert_not_called()

    def test_broken_unowned_client_is_never_adopted_or_changed(self):
        self.fixture.stored_key = fixtures._SOURCE_ALIAS
        with self.assertRaisesRegex(ArrClientReconciliationError, "no verified"):
            self.run_sync()
        self.assertFalse(self.ledger().exists())
        self.assertEqual(self.fixture.puts, [])
        self.create.assert_not_called()

    def test_one_legacy_review_hold_does_not_block_an_independent_owned_arr(self):
        other = fixtures.ManagedClientTests(methodName="runTest")
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.native()
        other.entry.update(
            port=8991, process_name="Second Sonarr", instance_name="Second"
        )
        other.config["sonarr"]["instances"] = {"Second": other.entry}
        next(
            field for field in other.client["fields"] if field["name"] == "tvCategory"
        )["value"] = "sonarr-second"
        next(field for field in other.other["fields"] if field["name"] == "port")[
            "value"
        ] = 9191
        other.stored_key = self.key
        other.config["infinidysk"].update(
            enabled=True, env={"INFINIDYSK__SAB__API_KEY": self.key}
        )
        sync.sync_arr_clients(
            other.config,
            request=other.request,
            native_key=lambda *_: self.key,
            adopt_key=self.adopt,
        )
        self.fixture.config["sonarr"]["instances"]["Second"] = other.entry
        self.fixture.stored_key = fixtures._SOURCE_ALIAS
        other.stored_key = fixtures._SOURCE_ALIAS

        def request(origin, *args):
            return (
                other.request if origin.endswith(":8991") else self.fixture.request
            )(origin, *args)

        outcomes = []
        results = sync.sync_arr_clients(
            self.fixture.config,
            request=request,
            native_key=lambda *_: self.key,
            adopt_key=self.adopt,
            continue_on_review=True,
            result_collector=outcomes,
        )
        self.assertEqual(results[0]["reason_code"], "proof_missing")
        self.assertIn("download-client settings", results[0]["message"])
        self.assertNotIn("pre-migration", results[0]["message"])
        self.assertEqual(self.fixture.puts, [])
        self.assertTrue(results[1]["connection_verified"])
        self.assertTrue(results[1]["changed"])
        self.assertEqual(len(other.puts), 1)
        self.assertEqual(
            [result.instance_key for result in outcomes],
            ["sonarr.InfiniDysk", "sonarr.Second"],
        )

    def test_existing_generic_ownership_authorizes_key_repair_without_name_adoption(
        self,
    ):
        # A successful legacy producer stored the exact returned visible key.
        # Its failed masked readback instead retained a real desired-key hash,
        # never a mask-only fingerprint without credential proof.
        self.fixture.field("apiKey")["value"] = fixtures._SOURCE_ALIAS
        values = sync._fields(self.fixture.client)
        self.ledger().write_text(
            json.dumps(
                {
                    "unrelated.integration": {"keep": True},
                    "infinidysk.usenet": {
                        "id": 4,
                        "fingerprint": _fingerprint(
                            {
                                "name": self.fixture.client["name"],
                                "implementation": self.fixture.client["implementation"],
                                "fields": {
                                    name: values.get(name)
                                    for name in sync._MANAGED_FIELDS
                                },
                            }
                        ),
                    },
                }
            )
        )
        self.ledger().chmod(0o600)
        self.fixture.stored_key = fixtures._SOURCE_ALIAS
        original_request = self.fixture.request

        def visible_request(origin, token, api, path, method="GET", payload=None):
            result = original_request(origin, token, api, path, method, payload)
            if method == "PUT":
                self.fixture.field("apiKey")["value"] = self.fixture.stored_key
            return result

        with patch.object(self.fixture, "request", side_effect=visible_request):
            self.assertTrue(self.run_sync()[0]["changed"])
        self.assertEqual(
            json.loads(self.ledger().read_text())["unrelated.integration"],
            {"keep": True},
        )

    def test_mask_only_generic_record_without_credential_proof_is_not_adopted(self):
        values = sync._fields(self.fixture.client)
        self.ledger().write_text(
            json.dumps(
                {
                    "infinidysk.usenet": {
                        "id": 4,
                        "fingerprint": _fingerprint(
                            {
                                "name": self.fixture.client["name"],
                                "implementation": self.fixture.client["implementation"],
                                "fields": {
                                    name: values.get(name)
                                    for name in sync._MANAGED_FIELDS
                                },
                            }
                        ),
                    }
                }
            )
        )
        self.ledger().chmod(0o600)
        before = self.ledger().read_text()
        self.fixture.stored_key = fixtures._SOURCE_ALIAS
        with self.assertRaisesRegex(ArrClientReconciliationError, "no verified"):
            self.run_sync()
        self.assertEqual(self.fixture.puts, [])
        self.assertEqual(before, self.ledger().read_text())

    def test_resource_edit_after_binding_is_preserved_for_review(self):
        self.run_sync()
        self.fixture.client["tags"] = [22]
        with self.assertRaisesRegex(ArrClientReconciliationError, "scope changed"):
            self.run_sync()
        self.assertEqual(self.fixture.puts, [])
        self.assertEqual(self.fixture.client["tags"], [22])

    def test_unknown_client_on_same_endpoint_blocks_creation_and_adoption(self):
        next(
            field for field in self.fixture.other["fields"] if field["name"] == "port"
        )["value"] = 8181
        with self.assertRaises(ArrClientReconciliationError):
            self.run_sync()
        self.create.assert_not_called()
        self.assertFalse(self.ledger().exists())

    def test_new_core_link_can_create_when_no_client_or_endpoint_conflict_exists(self):
        request = self.fixture.request
        present = False

        def api(*args):
            if args[3:5] == ("downloadclient", "GET") and not present:
                return [copy.deepcopy(self.fixture.other)]
            return request(*args)

        def create(*_args):
            nonlocal present
            present = True
            return True, 4

        self.create.side_effect = create
        with patch.object(self.fixture, "request", side_effect=api):
            self.assertFalse(self.run_sync()[0]["changed"])
        self.create.assert_called_once()
        self.assertTrue(self.ledger().exists())

    def test_native_config_mismatch_precedes_all_arr_calls(self):
        self.adopt.return_value = "not-active-yet"
        self.adopt.side_effect = None
        with self.assertRaises(ArrClientReconciliationError):
            self.run_sync()
        self.assertEqual(self.fixture.requests, [])

    def test_configuration_review_guidance_is_not_lost_as_readiness_failure(self):
        from utils.infinidysk_v2_sab import NativeSabKeyError

        message = "Restart InfiniDysk before reconnecting managed Arr clients."
        self.adopt.side_effect = NativeSabKeyError(message)
        with self.assertRaisesRegex(NativeSabKeyError, "Restart InfiniDysk"):
            self.run_sync()
        self.assertEqual(self.fixture.requests, [])
        self.create.assert_not_called()

    def test_native_key_is_adopted_even_without_linked_arrs(self):
        self.fixture.config["sonarr"]["instances"]["InfiniDysk"]["enabled"] = False
        self.assertEqual(self.run_sync(), [])
        self.adopt.assert_called_once()
        self.assertEqual(self.fixture.requests, [])

    def test_explicit_integration_target_scope_protects_other_arrs(self):
        with integration_targets(["radarr.unrelated"]):
            self.assertEqual(self.run_sync(), [])
        self.assertEqual(self.fixture.requests, [])

    def test_unsafe_ledger_is_a_static_review_error_without_client_mutation(self):
        self.ledger().symlink_to(self.fixture.root / "config.xml")
        with self.assertRaises(ArrClientReconciliationError) as caught:
            self.run_sync()
        self.assertEqual(caught.exception.reason_code, "ownership_unverified")
        self.assertNotIn(str(self.fixture.root), str(caught.exception))
        self.assertEqual(self.fixture.requests, [])

    def test_shutdown_or_lost_reservation_after_native_response_prevents_adoption(self):
        self.fixture.config["sonarr"]["instances"]["InfiniDysk"]["enabled"] = False
        cancel = Mock(side_effect=[None, RuntimeError("reservation lost")])
        with self.assertRaisesRegex(RuntimeError, "reservation lost"):
            self.run_sync(check_cancel=cancel)
        self.adopt.assert_not_called()
        self.assertEqual(self.fixture.requests, [])

    def test_incomplete_arr_xml_retries_without_creating_a_client(self):
        for raw in ("<Config>", "<Config><ApiKey /></Config>"):
            (self.fixture.root / "config.xml").write_text(raw)
            result = self.run_sync(continue_on_review=True, root_results=[])[0]
            self.assertEqual(result["reason_code"], "arr_unready")
            self.assertTrue(result["retryable"])
        self.assertFalse(self.fixture.requests)
        self.create.assert_not_called()

    def test_manual_client_does_not_block_root_or_get_adopted(self):
        from utils import nzbdav_settings as settings

        self.fixture.field("tvCategory")["value"] = "tv"
        self.fixture.field("host")["value"] = "localhost"
        path = self.fixture.root / "media" / "sonarr-infinidysk"
        saved = [{"path": "/existing"}]

        def request(url, token, method, payload=None):
            self.assertTrue(url.endswith("/api/v3/rootfolder"))
            if method == "POST":
                self.assertTrue(path.is_dir())
                saved.append(payload)
            return saved

        with (
            patch.object(
                settings, "_infinidysk_symlink_root", return_value=str(path.parent)
            ),
            patch.object(settings, "_arr_req", side_effect=request),
        ):
            roots = []
            for _ in range(2):
                result = self.run_sync(continue_on_review=True, root_results=roots)[0]
                self.assertEqual(result["reason_code"], "client_ambiguous")
        self.assertEqual(
            [root.execution for _, root in roots], ["applied", "already_present"]
        )
        self.assertEqual(saved, [{"path": "/existing"}, {"path": str(path)}])
        self.assertFalse(self.ledger().exists())
        self.assertEqual(self.fixture.puts, [])
        self.create.assert_not_called()

    def test_root_scope_paths_profiles_and_readback(self):
        from utils import nzbdav_settings as settings

        config = self.fixture.config
        for family, version in (
            ("radarr", "v3"),
            ("sonarr", "v3"),
            ("whisparr", "v3"),
            ("lidarr", "v1"),
        ):
            config.pop("sonarr", None)
            config[family] = {
                "instances": {
                    "Usenet": dict(
                        self.fixture.entry, instance_name="Usenet", process_name=family
                    )
                }
            }
            scope = sync._all_scopes(config)[0]
            connection = sync._connection(scope)
            path = f"/mnt/debrid/infinidysk-symlinks/{family}-usenet"
            responses = [[]]
            if family == "lidarr":
                responses.extend([[{"id": 3}], [{"id": 5}]])
            responses.extend([{}, [{"path": path}]])
            with (
                patch(
                    "utils.integration_ownership.ensure_media_directory",
                    return_value={"ownership_mismatch": False},
                ) as mkdir,
                patch.object(settings, "_arr_req", side_effect=responses) as api,
            ):
                result = sync._provision_root(config, scope, connection, lambda: None)
                self.assertEqual(result.execution, "applied")
                mkdir.assert_called_once_with(path, None, None)
                post = api.call_args_list[-2].args
                self.assertTrue(post[0].endswith(f"/api/{version}/rootfolder"))
                self.assertEqual(post[2], "POST")
                self.assertEqual(post[3]["path"], path)
                if family == "lidarr":
                    self.assertEqual(post[3]["defaultQualityProfileId"], 3)
                    self.assertEqual(post[3]["defaultMetadataProfileId"], 5)
            config.pop(family)

    def test_root_failure_and_retry_do_not_duplicate_a_client(self):
        from utils import nzbdav_settings as settings

        self.fixture.entry["core_services"] = ["decypharr", "infinidysk"]
        roots = []
        with (
            patch(
                "utils.integration_ownership.ensure_media_directory",
                return_value={"ownership_mismatch": False},
            ) as mkdir,
            patch.object(settings, "_arr_req", side_effect=[[], {}, []]),
        ):
            self.assertTrue(self.run_sync(root_results=roots)[0]["connection_verified"])
        mkdir.assert_called_once_with(
            "/mnt/debrid/combined_symlinks/sonarr-infinidysk", None, None
        )
        self.assertTrue(roots[0][1].retryable)
        self.assertEqual(roots[0][1].verification, "failed")
        self.create.assert_not_called()

    def test_unselected_and_symlinked_roots_are_not_written(self):
        from utils import nzbdav_settings as settings

        blocked = self.fixture.root / "blocked"
        blocked.symlink_to(self.fixture.root, target_is_directory=True)
        roots = []
        with (
            patch.object(
                settings, "_infinidysk_symlink_root", return_value=str(blocked)
            ),
            patch.object(settings, "_arr_req") as api,
        ):
            with integration_targets([]):
                self.assertEqual(self.run_sync(root_results=roots), [])
            self.assertEqual(roots, [])
            self.run_sync(root_results=roots)
            api.assert_not_called()
        self.assertEqual(roots[0][1].execution, "waiting_input")
        self.assertFalse((self.fixture.root / "sonarr-infinidysk").exists())

    def test_fresh_schema_client_creation_and_readback_without_duplicate(self):
        from utils import nzbdav_settings as settings

        created = []
        schema = {
            "implementation": "Sabnzbd",
            "configContract": "SabnzbdSettings",
            "fields": [
                {"name": key}
                for key in ("host", "port", "useSsl", "apiKey", "urlBase", "tvCategory")
            ],
        }

        def api(origin, token, version, path, method="GET", payload=None):
            if path == "downloadclient/schema":
                return [schema]
            if path == "downloadclient":
                if method == "POST":
                    created.append(copy.deepcopy(payload))
                    self.fixture.client = {**payload, "id": 4}
                    return self.fixture.client
                return [self.fixture.client] if created else []
            return self.fixture.request(origin, token, version, path, method, payload)

        def shared(url, token, method="GET", payload=None):
            return api(
                "http://127.0.0.1:8990",
                token,
                "v3",
                url.split("/api/v3/")[1],
                method,
                payload,
            )

        native = {
            "settings": {"sab": {"categories": ["tv", "custom"]}},
            "locked": [],
            "revision": "revision-one",
        }

        def settings_request(service, method, path, payload, **kwargs):
            self.assertEqual(path, "/api/v1/settings")
            if method == "PATCH":
                self.assertEqual(
                    payload,
                    {
                        "revision": "revision-one",
                        "changes": {
                            "sab": {"categories": ["tv", "custom", "sonarr-infinidysk"]}
                        },
                    },
                )
                native["settings"].update(payload["changes"])
            return {"status": 200, "body": copy.deepcopy(native)}

        with (
            patch.object(settings, "_arr_req", side_effect=shared),
            patch(
                "utils.infinidysk_v2_runtime.native_api_request",
                side_effect=settings_request,
            ) as native_api,
        ):
            for _ in range(2):
                result = sync.sync_arr_clients(
                    self.fixture.config,
                    request=api,
                    native_key=lambda *_: self.key,
                    adopt_key=self.adopt,
                )
                self.assertTrue(result[0]["connection_verified"])
        self.assertEqual(
            [call.args[1] for call in native_api.call_args_list],
            ["GET", "PATCH", "GET"],
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(self.fixture.field("tvCategory")["value"], "sonarr-infinidysk")
        self.assertEqual(self.fixture.field("port")["value"], 8181)
        self.assertEqual(self.fixture.puts, [])

    def test_category_failures_do_not_save_client_or_disclose_responses(self):
        native = {
            "settings": {"sab": {"categories": ["tv"]}},
            "locked": [],
            "revision": "rev",
        }
        ok = {"status": 200, "body": native}
        for responses, reason in (
            (
                [{"status": 200, "body": dict(native, locked=["sab.categories"])}],
                "category_locked",
            ),
            (
                [{"status": 200, "body": dict(native, revision=None)}],
                "category_unverified",
            ),
            (
                [ok, {"status": 409, "body": {"error": "private-value"}}],
                "category_unverified",
            ),
            ([ok, ok, ok], "category_unverified"),
        ):
            with (
                patch(
                    "utils.infinidysk_v2_runtime.native_api_request",
                    side_effect=responses,
                ) as api,
                patch("utils.nzbdav_settings.ensure_nzbdav_download_client") as save,
            ):
                result = sync.sync_arr_clients(
                    self.fixture.config,
                    request=lambda *_: [],
                    native_key=lambda *_: self.key,
                    adopt_key=self.adopt,
                    continue_on_review=True,
                )[0]
                self.assertEqual(result["reason_code"], reason)
                self.assertEqual(result["retryable"], reason != "category_locked")
                self.assertNotIn("private-value", result["message"])
                self.assertEqual(api.call_count, len(responses))
                save.assert_not_called()

    def test_existing_or_locked_category_needs_no_write(self):
        scope = sync._all_scopes(self.fixture.config)[0]
        current = {
            "settings": {"sab": {"categories": [scope["category"]]}},
            "locked": ["sab.categories"],
        }
        with patch(
            "utils.infinidysk_v2_runtime.native_api_request",
            return_value={"status": 200, "body": current},
        ) as api:
            sync._ensure_sab_category(
                self.fixture.config, scope, self.fixture.config["infinidysk"], self.fail
            )
            self.assertEqual(api.call_count, 1)

    def test_manual_native_listener_also_blocks_duplicate_creation(self):
        self.fixture.client["name"] = "Custom"
        self.fixture.field("port")["value"] = self.fixture.config["infinidysk"][
            "frontend_port"
        ]
        result = self.run_sync(continue_on_review=True)[0]
        self.assertEqual(result["reason_code"], "client_ambiguous")
        self.create.assert_not_called()

    def test_missing_arr_xml_is_a_bounded_readiness_dependency(self):
        (self.fixture.root / "config.xml").unlink()
        with self.assertRaises(ArrClientReconciliationError) as caught:
            self.run_sync()
        self.assertEqual(caught.exception.reason_code, "arr_unready")
        self.assertEqual(self.fixture.requests, [])

    def test_successful_migration_promotes_its_proof_for_later_startup(self):
        self.fixture.config["infinidysk"] = self.fixture.source
        self.fixture.accepted = {fixtures._SOURCE_ALIAS, fixtures._NATIVE_KEY}
        proof = self.fixture.capture()
        self.fixture.native()
        self.fixture.accepted = {fixtures._NATIVE_KEY}
        self.fixture.reconcile(proof)
        record = json.loads(self.ledger().read_text())[sync._OWNER]
        self.assertEqual(record["client_id"], 4)
        self.assertNotIn(fixtures._NATIVE_KEY, self.ledger().read_text())


class SchedulingTests(unittest.TestCase):
    def test_guarded_migration_defers_before_native_or_arr_calls(self):
        from utils.infinidysk_migration_admission import (
            InfiniDyskMigrationAdmissionError,
        )

        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()),
            coordinator_manager(self),
        )
        coordinator.retry = Mock()
        with (
            patch.object(sync, "_admission_recovery_pending", return_value=False),
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                side_effect=InfiniDyskMigrationAdmissionError("guarded"),
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(sync, "sync_arr_clients") as reconcile,
        ):
            changed, detail = coordinator.run()
        self.assertFalse(changed)
        self.assertIn("deferred", detail)
        reconcile.assert_not_called()
        coordinator.retry.schedule.assert_called_once_with(
            coordinator.run, coordinator.shutdown
        )

    def test_persistent_recovery_guard_waits_for_review_without_retry_loop(self):
        from utils.infinidysk_migration_admission import (
            InfiniDyskMigrationAdmissionError,
        )

        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()),
            coordinator_manager(self),
        )
        coordinator.retry = Mock()
        with (
            patch.object(sync, "_admission_recovery_pending", return_value=True),
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                side_effect=InfiniDyskMigrationAdmissionError("guarded"),
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(sync, "sync_arr_clients") as reconcile,
        ):
            changed, detail = coordinator.run()
        self.assertFalse(changed)
        self.assertIn("recovery needs review", detail)
        reconcile.assert_not_called()
        coordinator.retry.schedule.assert_not_called()

    def test_coordinator_retains_instance_review_and_independent_success(self):
        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()),
            coordinator_manager(self),
        )
        coordinator.retry = Mock()
        records = [
            {
                "process_name": "Review Sonarr",
                "changed": False,
                "connection_verified": False,
                "reason_code": "proof_missing",
                "message": "Review this exact connection.",
                "retryable": False,
            },
            {
                "process_name": "Working Radarr",
                "changed": True,
                "connection_verified": True,
            },
        ]
        with (
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                return_value="fixture-token",
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(sync, "sync_arr_clients", return_value=records),
        ):
            changed, detail = coordinator.run()
        self.assertTrue(changed)
        self.assertIn("Review Sonarr", detail)
        self.assertEqual(coordinator.last_results, records)
        coordinator.retry.schedule.assert_not_called()

    def test_native_readiness_failure_schedules_bounded_retry_without_secret_logs(self):
        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()),
            coordinator_manager(self),
        )
        coordinator.retry = Mock()
        with (
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                return_value="fixture-token",
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(
                sync,
                "sync_arr_clients",
                side_effect=ArrClientReconciliationError("native_key_unavailable"),
            ),
        ):
            changed, detail = coordinator.run()
        self.assertFalse(changed)
        self.assertIn("native download-client key", detail)
        coordinator.retry.schedule.assert_called_once_with(
            coordinator.run, coordinator.shutdown
        )

    def test_startup_and_restart_share_one_controller_and_skip_unlinked_services(self):
        manager = {"infinidysk": {"enabled": True, "runtime_generation": "2"}}
        handler = SimpleNamespace(shutting_down=False, logger=Mock())
        with (
            patch("utils.config_loader.CONFIG_MANAGER", manager),
            patch.object(
                sync.BoundedIntegrationRetry, "schedule", return_value=True
            ) as schedule,
        ):
            self.assertFalse(
                sync.schedule_arr_sync(
                    handler, "sonarr", {"enabled": True, "core_service": "other"}
                )
            )
            self.assertTrue(
                sync.schedule_arr_sync(handler, "infinidysk", manager["infinidysk"])
            )
            controller = handler._native_arr_sync
            self.assertTrue(
                sync.schedule_arr_sync(
                    handler, "sonarr", {"enabled": True, "core_service": "infinidysk"}
                )
            )
            self.assertIs(controller, handler._native_arr_sync)
        self.assertEqual(schedule.call_count, 2)

    def test_genuine_restart_renews_an_exhausted_retry_chain(self):
        manager = {"infinidysk": {"enabled": True, "runtime_generation": "2"}}
        handler = SimpleNamespace(shutting_down=False, logger=Mock())
        coordinator = sync._coordinator(handler, manager)
        coordinator.retry._attempts = coordinator.retry.max_attempts
        with (
            patch("utils.config_loader.CONFIG_MANAGER", manager),
            patch.object(coordinator.retry, "schedule", return_value=True),
        ):
            self.assertTrue(
                sync.schedule_arr_sync(handler, "infinidysk", manager["infinidysk"])
            )
        self.assertEqual(coordinator.retry._attempts, 0)


class ConfigurationReviewTests(unittest.TestCase):
    def test_configuration_review_is_shown_without_readiness_retries(self):
        from utils.infinidysk_v2_sab import NativeSabKeyError

        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()),
            coordinator_manager(self),
        )
        coordinator.retry = Mock()
        message = "Use individual native SAB environment settings."
        outcomes = []
        with (
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                return_value="fixture-token",
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(
                sync, "sync_arr_clients", side_effect=NativeSabKeyError(message)
            ),
            patch.object(sync, "emit_action", side_effect=outcomes.append),
        ):
            self.assertEqual(coordinator.run(), (False, message))
        self.assertEqual(outcomes[0].execution, "waiting_input")
        self.assertEqual(outcomes[0].detail, message)
        self.assertFalse(outcomes[0].retryable)
        coordinator.retry.schedule.assert_not_called()


class NativeUpdateJournalTests(unittest.TestCase):
    def test_interrupted_native_update_blocks_sync_and_preserves_real_journal(self):
        from tests import test_infinidysk_v2_update as native_fixtures
        from utils.infinidysk_v2_update import NativeUpdateRecoveryRequired

        fixture = native_fixtures.NativeRuntimeUpdateTests(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.journals = fixture.root / "updates" / "infinidysk-v2"
        with self.assertRaises(NativeUpdateRecoveryRequired):
            fixture.update(
                start_candidate=Mock(side_effect=RuntimeError("fixture launch failure"))
            )
        journal, _ = fixture.journal()
        before = journal.read_bytes()
        manager = SimpleNamespace(
            config={"infinidysk": fixture.service},
            file_path=str(fixture.root / "dumb_config.json"),
        )
        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()), manager
        )
        coordinator.retry = Mock()
        with (
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                return_value="fixture-token",
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(sync, "sync_arr_clients") as reconcile,
        ):
            changed, detail = coordinator.run()
        self.assertFalse(changed)
        self.assertIn("runtime update needs recovery", detail)
        reconcile.assert_not_called()
        coordinator.retry.schedule.assert_not_called()
        self.assertEqual(journal.read_bytes(), before)

    def test_completed_native_update_allows_sync_through_real_journal_check(self):
        from tests import test_infinidysk_v2_update as native_fixtures

        fixture = native_fixtures.NativeRuntimeUpdateTests(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.journals = fixture.root / "updates" / "infinidysk-v2"
        fixture.update()
        manager = SimpleNamespace(
            config={"infinidysk": fixture.service},
            file_path=str(fixture.root / "dumb_config.json"),
        )
        coordinator = sync.ArrSync(
            SimpleNamespace(shutting_down=False, logger=Mock()), manager
        )
        with (
            patch(
                "utils.infinidysk_migration_admission.reserve_infinidysk_external_mutation",
                return_value="fixture-token",
            ),
            patch(
                "utils.infinidysk_migration_admission.release_infinidysk_external_mutation"
            ),
            patch.object(sync, "sync_arr_clients", return_value=[]) as reconcile,
        ):
            self.assertEqual(coordinator.run(), (False, None))
        reconcile.assert_called_once()


if __name__ == "__main__":
    unittest.main()
