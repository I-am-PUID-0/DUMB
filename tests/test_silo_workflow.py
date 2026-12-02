"""Silo workflow uses native file provenance and reviewed scan scope."""

import copy
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_arrangement_native_workflow as native_fixtures
from tests import test_arrangement_workflow as journal_fixtures
from utils.arrangement_http import ApiResponse
from utils.arrangement_workflow import (
    NativeWorkflow,
    ProbeError,
    _options,
    schema_fields,
    workflow_action,
)
from utils.arrangement_workflow_silo import SiloWorkflowMedia


class SiloWorkflowTests(unittest.TestCase):
    path = "/media/movies/Reserved/Reserved.mp4"

    def setUp(self):
        self.calls = []
        self.config = {
            "silo": {"enabled": True, "port": 18070, "jellyfin_port": 18071, "env": {}}
        }
        self.payload = {
            "arrangement": {"values": {"silo::api_key": "sa_private_fixture"}}
        }
        self.options = {"media_server": "silo", "authorize_library_scan": False}
        self.enabled = self.authorized = self.file_paths = True
        self.libraries = [
            {"id": "1", "paths": ["/media/movies"]},
            {"id": "2", "paths": ["/media/shows"]},
        ]
        self.catalog = [
            {
                "title": "Native title differs from Arr",
                "versions": [{"file_id": "42", "file_path": self.path, "file_size": 4}],
            }
        ]
        self.items = [
            {
                "Id": "chosen-item",
                "Path": "/silo/41.mp4",
                "MediaSources": [
                    {"Id": "other-edition", "Path": "/silo/41.mp4"},
                    {"Id": "exact-edition", "Path": "/silo/42.mp4"},
                ],
            }
        ]
        self.page = {"has_more": False, "next_cursor": ""}

    def factory(self, url, **options):
        fixture = self

        class Client:
            base_url = url
            headers = options.get("headers", {})

            def request(self, method, path, **kwargs):
                fixture.calls.append((url, method, path, copy.deepcopy(kwargs)))
                status = 200
                if path == "/api/v2/admin/settings/effective":
                    value = {"jellyfin_compat.enabled": str(fixture.enabled).lower()}
                elif path == "/Library/VirtualFolders":
                    status = 200 if fixture.authorized else 401
                    value = []
                elif path == "/System/Info":
                    value = {"Id": "silo-server", "ServerName": "Silo"}
                elif path == "/api/v2/system/identity":
                    value = {"server_id": "native-silo-server"}
                elif path == "/api/v2/admin/catalog/capabilities":
                    value = {
                        "item_listing": True,
                        "item_file_paths": fixture.file_paths,
                    }
                elif path == "/api/v2/libraries":
                    value = {"items": copy.deepcopy(fixture.libraries)}
                elif path == "/api/v2/admin/catalog/items":
                    value = {
                        "items": copy.deepcopy(fixture.catalog),
                        "page": copy.deepcopy(fixture.page),
                    }
                elif path == "/Library/Media/Updated" and method == "POST":
                    return ApiResponse(204)
                elif path == "/Items":
                    value = {
                        "Items": copy.deepcopy(fixture.items),
                        "TotalRecordCount": len(fixture.items),
                    }
                elif path == "/Videos/chosen-item/stream":
                    if kwargs["params"].get("MediaSourceId") != "exact-edition":
                        raise AssertionError("Different edition must never stream")
                    return ApiResponse(
                        206, b"test", headers={"Content-Range": "bytes 0-3/4"}
                    )
                else:
                    raise AssertionError((method, path))
                return ApiResponse(status, json.dumps(value).encode())

        return Client()

    def helper(self):
        return SiloWorkflowMedia(
            "radarr.Test", self.config, self.payload, self.options, self.factory
        )

    def record(self, helper):
        return {
            "imported": {"path": self.path, "size": 4},
            "baseline": {"scan_scope": helper.scope(self.path), "title": "Arr title"},
        }

    def posts(self):
        return [call for call in self.calls if call[1] == "POST"]

    def test_protected_authorization_and_native_path_capability_are_required(self):
        helper = self.helper()
        self.assertEqual(helper.client.base_url, "http://127.0.0.1:18071")
        self.assertEqual(helper.native.base_url, "http://127.0.0.1:18070")
        paths = [call[2] for call in self.calls]
        self.assertLess(
            paths.index("/Library/VirtualFolders"), paths.index("/System/Info")
        )
        self.assertFalse(self.posts())
        self.assertNotIn(
            "radarr.Test::media_server", self.payload["arrangement"]["values"]
        )

    def test_wrong_key_cannot_pass_public_identity(self):
        self.authorized = False
        with self.assertRaisesRegex(ProbeError, "administrator application key"):
            self.helper()
        self.assertNotIn("/System/Info", [call[2] for call in self.calls])
        self.assertFalse(self.posts())

    def test_disabled_listener_and_missing_file_path_scope_refuse_before_mutation(self):
        self.enabled = False
        with self.assertRaisesRegex(ProbeError, "compatibility listener"):
            self.helper()
        self.enabled = True
        self.file_paths = False
        with self.assertRaisesRegex(ProbeError, "file-path access"):
            self.helper()
        self.assertFalse(self.posts())

    def test_exact_update_never_sends_library_or_global_scan_without_consent(self):
        helper = self.helper()
        helper.refresh(self.record(helper))
        self.assertEqual(
            self.posts(),
            [
                (
                    "http://127.0.0.1:18071",
                    "POST",
                    "/Library/Media/Updated",
                    {
                        "json": {
                            "Updates": [{"Path": self.path, "UpdateType": "Created"}]
                        }
                    },
                )
            ],
        )

    def test_containing_library_consent_stays_narrow_even_with_other_libraries(self):
        self.options["authorize_library_scan"] = True
        helper = self.helper()
        helper.refresh(self.record(helper))
        paths = [call[3]["json"]["Updates"][0]["Path"] for call in self.posts()]
        self.assertEqual(paths, [self.path, "/media/movies"])
        self.assertNotIn("/Library/Refresh", [call[2] for call in self.calls])
        self.assertNotIn("/media/shows", paths)

    def test_changed_containing_library_is_refused_before_any_refresh(self):
        helper = self.helper()
        record = self.record(helper)
        self.libraries[0]["paths"].append("/media/alternate")
        with self.assertRaisesRegex(ProbeError, "changed after preview"):
            helper.refresh(record)
        self.assertFalse(self.posts())

    def test_virtual_path_is_mapped_to_exact_native_file_and_selected_edition(self):
        helper = self.helper()
        record = self.record(helper)
        endpoint, params = helper.playback_endpoint(record, "radarr")
        self.assertEqual(endpoint, "/Videos/chosen-item/stream")
        self.assertEqual(params, {"static": "true", "MediaSourceId": "exact-edition"})
        catalog_call = next(
            call for call in self.calls if call[2] == "/api/v2/admin/catalog/items"
        )
        self.assertEqual(catalog_call[3]["params"]["library_id"], "1")
        item_call = next(call for call in self.calls if call[2] == "/Items")
        self.assertEqual(
            item_call[3]["params"]["SearchTerm"], "Native title differs from Arr"
        )
        native = NativeWorkflow(
            {"source": "radarr.Test", "service_key": "radarr"},
            self.config,
            self.payload,
            self.options,
            self.factory,
        )
        native.silo_media, native.media = helper, helper.client
        self.assertEqual(native.playback(record), b"test")

    def test_same_title_or_same_virtual_path_never_replaces_native_file_provenance(
        self,
    ):
        helper = self.helper()
        record = self.record(helper)
        self.catalog[0]["versions"][0]["file_path"] = "/media/movies/Other/Other.mp4"
        self.assertIsNone(helper.playback_endpoint(record, "radarr"))
        self.assertFalse(any(call[2] == "/Items" for call in self.calls))
        self.catalog[0]["versions"][0]["file_path"] = self.path
        self.catalog[0]["versions"][0]["file_size"] = 5
        self.assertIsNone(helper.playback_endpoint(record, "radarr"))
        self.assertFalse(any(call[2] == "/Items" for call in self.calls))

    def test_duplicate_native_path_and_stalled_catalog_pagination_refuse_playback(self):
        helper = self.helper()
        record = self.record(helper)
        self.catalog.append(copy.deepcopy(self.catalog[0]))
        with self.assertRaisesRegex(ProbeError, "ambiguous native ownership"):
            helper.playback_endpoint(record, "radarr")
        self.catalog = []
        self.page.update(has_more=True, next_cursor="repeated")
        with self.assertRaisesRegex(ProbeError, "did not advance"):
            helper.inventory(record["baseline"]["scan_scope"], "radarr")

    def test_workflow_binding_retains_silo_selection_and_native_identity(self):
        helper = self.helper()
        native = NativeWorkflow(
            {"source": "radarr.Test", "service_key": "radarr"},
            self.config,
            self.payload,
            {**self.options, "provider": "infinidysk", "item_id": 7},
            self.factory,
        )
        native.silo_media, native.media = helper, helper.client
        native.arr, native.provider = SimpleNamespace(
            base_url="http://arr", headers={}
        ), SimpleNamespace(base_url="http://provider")
        (
            native.client_record,
            native.category,
            native.client_endpoint,
            native.provider_key,
        ) = ({"id": 9}, "test", {}, "private-provider")
        binding = native.binding()
        self.assertEqual(binding["media_server"], "silo")
        self.assertEqual(binding["media_url"], "http://127.0.0.1:18071")
        self.assertEqual(binding["silo_native_url"], "http://127.0.0.1:18070")
        self.assertEqual(binding["silo_server_id"], "native-silo-server")
        self.assertEqual(binding["silo_compatibility_id"], "silo-server")
        self.assertNotIn("sa_private_fixture", json.dumps(binding))

    def test_schema_and_options_offer_only_verified_silo_movie_and_tv_workflows(self):
        for family in ("radarr", "sonarr", "whisparr", "lidarr"):
            fields = schema_fields(
                {"service_key": family, "id": family + ".Test"}, self.config
            )
            servers = next(
                field for field in fields[0]["fields"] if field["key"] == "media_server"
            )
            values = [option["value"] for option in servers["options"]]
            self.assertEqual("silo" in values, family != "lidarr")
        payload = {
            "arrangement": {
                "values": {
                    "lidarr.Test::workflow_probe": {
                        "provider": "infinidysk",
                        "media_server": "silo",
                        "item_id": 7,
                    }
                }
            }
        }
        with self.assertRaisesRegex(ProbeError, "movie and TV"):
            _options({"source": "lidarr.Test", "service_key": "lidarr"}, payload)

    def test_download_and_reserved_item_consents_still_precede_any_enqueue(self):
        native = journal_fixtures.NativeFixture()
        payload = copy.deepcopy(self.payload)
        payload["arrangement"]["values"]["radarr.Test::workflow_probe"] = {
            **journal_fixtures.OPTIONS,
            "media_server": "silo",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("utils.arrangement_workflow.NativeWorkflow", return_value=native),
            patch("utils.arrangement_workflow._nzb", return_value=(b"manifest", 400)),
        ):
            result = workflow_action(
                journal_fixtures.ACTION,
                self.config,
                payload,
                "apply",
                directory=directory,
            )
            self.assertEqual(result["verification"], "failed")
            preview = workflow_action(
                journal_fixtures.ACTION,
                self.config,
                payload,
                "preview",
                directory=directory,
            )
            values = payload["arrangement"]["values"]
            values["radarr.Test::workflow_preview_id"] = preview["evidence"][
                "preview_id"
            ]
            values["radarr.Test::workflow_probe"][
                "authorize_download_import_scan"
            ] = True
            result = workflow_action(
                journal_fixtures.ACTION,
                self.config,
                payload,
                "apply",
                directory=directory,
            )
            self.assertEqual(result["verification"], "failed")
        self.assertEqual(native.enqueues, 0)

    def test_native_workflow_connect_uses_verified_silo_seam(self):
        fixture = native_fixtures.NativeWorkflowContractTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.options["media_server"] = "silo"
        fixture.config["silo"] = self.config["silo"]
        fixture.payload["arrangement"]["values"]["silo::api_key"] = "sa_private_fixture"
        old_factory = fixture.factory

        def factory(url, **kwargs):
            return (
                self.factory(url, **kwargs)
                if url.endswith((":18070", ":18071"))
                else old_factory(url, **kwargs)
            )

        native = NativeWorkflow(
            fixture.action, fixture.config, fixture.payload, fixture.options, factory
        )
        native.connect()
        self.assertEqual(native.media.base_url, "http://127.0.0.1:18071")
        self.assertEqual(native.binding()["media_server"], "silo")
        self.assertFalse(self.posts())


if __name__ == "__main__":
    unittest.main()
