"""Native Silo authorization and explicit Jellyfin-compatible companion links."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

from tests import test_arrangement_app_media as app_fixtures
from tests.test_arrangement_riven import Native
from utils import arrangement_app_media as app
from utils import arrangement_riven as riven
from utils.arrangement_http import ApiResponse
from utils.arrangement_requirements import refresh_requirements


class SiloCompanionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dumb-silo-companions-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = []
        self.enabled = True
        self.authorized = True
        self.identity = "media-id-fixture"
        self.silo = {"enabled": True, "port": 18070, "jellyfin_port": 18071, "env": {}}

    def response(self, value, status=200):
        return ApiResponse(status, json.dumps(value).encode())

    def factory(self, fallback):
        outer = self

        def factory(url, **options):
            if url not in {"http://127.0.0.1:18070", "http://127.0.0.1:18071"}:
                return fallback(url, **options)

            class Client:
                def request(self, method, path, **kwargs):
                    outer.calls.append(
                        (url, options, method, path, copy.deepcopy(kwargs))
                    )
                    if url.endswith(":18070"):
                        outer.assertEqual(
                            options["headers"],
                            {"Authorization": "Bearer sa_private_fixture"},
                        )
                        outer.assertEqual(path, "/api/v2/admin/settings/effective")
                        return outer.response(
                            {"jellyfin_compat.enabled": str(outer.enabled).lower()}
                        )
                    outer.assertEqual(
                        options["headers"]["X-Emby-Token"], "sa_private_fixture"
                    )
                    if path == "/Library/VirtualFolders":
                        return outer.response([], 200 if outer.authorized else 401)
                    if path == "/System/Info":
                        # This is a public Silo endpoint: authorization cannot
                        # be inferred from its identity response alone.
                        return outer.response(
                            {"Id": outer.identity, "ServerName": "Silo fixture"}
                        )
                    raise AssertionError((method, path))

            return Client()

        return factory

    def fixture(self, service="seerr"):
        helper = app_fixtures.AppMediaTests()
        helper.root = self.root
        config, action, payload, fake = helper.fixture(service, "jellyfin")
        config.pop("jellyfin")
        config["silo"] = self.silo
        payload["arrangement"]["values"] = {
            action["source"] + "::media_server": "silo",
            "silo::api_key": "sa_private_fixture",
        }
        return config, action, payload, fake

    def invoke(self, fixture):
        config, action, payload, fake = fixture
        return app.apply_app_media(
            action,
            config,
            payload,
            client_factory=self.factory(fake.factory),
            ownership_directory=self.root / "ownership",
        )

    def test_seerr_uses_silo_jellyfin_listener_and_preserves_library_choices(self):
        fixture = self.fixture()
        result = self.invoke(fixture)
        self.assertEqual(result["execution"], "applied")
        self.assertEqual(fixture[3].main["mediaServerType"], 2)
        self.assertEqual(fixture[3].seerr["port"], 18071)
        self.assertEqual(
            fixture[3].seerr["libraries"], [{"id": "preserved", "enabled": False}]
        )
        compat_paths = [call[3] for call in self.calls if call[0].endswith(":18071")]
        self.assertEqual(compat_paths, ["/Library/VirtualFolders", "/System/Info"])
        self.assertFalse(any(call[2].endswith("/sync") for call in fixture[3].calls))
        self.assertEqual(self.invoke(fixture)["execution"], "already_present")
        self.assertNotIn("sa_private_fixture", json.dumps(result))

    def test_public_identity_does_not_authorize_a_rejected_application_key(self):
        fixture = self.fixture()
        self.authorized = False
        result = self.invoke(fixture)
        self.assertEqual(result["execution"], "waiting_input")
        self.assertFalse(any(call[1] == "POST" for call in fixture[3].calls))
        self.assertNotIn("/System/Info", [call[3] for call in self.calls])

    def test_disabled_effective_compatibility_never_writes_companion_settings(self):
        fixture = self.fixture()
        self.enabled = False
        result = self.invoke(fixture)
        self.assertEqual(result["execution"], "waiting_input")
        self.assertIn("compatibility listener", result["reason"])
        self.assertFalse(fixture[3].calls)
        self.assertEqual(len(self.calls), 1)

    def test_explicitly_disabled_listener_is_rejected_before_network(self):
        fixture = self.fixture()
        self.silo["env"]["SILO_JELLYFIN_ENABLED"] = "false"
        result = self.invoke(fixture)
        self.assertEqual(result["execution"], "waiting_input")
        self.assertFalse(fixture[3].calls)
        self.assertFalse(self.calls)

    def test_maintainerr_uses_its_existing_jellyfin_connector_without_activating_policies(
        self,
    ):
        fixture = self.fixture("maintainerr")
        result = self.invoke(fixture)
        self.assertEqual(result["execution"], "applied")
        self.assertEqual(fixture[3].specific["jellyfin_url"], "http://127.0.0.1:18071")
        self.assertTrue(fixture[3].settings["existing_retention_policy"])
        self.assertFalse(result["evidence"]["policies_activated"])

    def test_riven_updates_only_jellyfin_connection_and_preserves_updater_policy(self):
        path = self.root / "riven.json"
        native = Native(path)
        config = {
            "silo": self.silo,
            "riven_backend": {"enabled": True, "port": 8080, "config_file": str(path)},
        }
        action = {
            "source": "riven_backend",
            "service_key": "riven_backend",
            "action": "media_connection",
        }
        payload = {
            "arrangement": {
                "values": {
                    "riven_backend::media_server": "silo",
                    "silo::api_key": "sa_private_fixture",
                }
            }
        }
        before = copy.deepcopy(native.document)
        result = riven.apply_riven(
            action, config, payload, client_factory=self.factory(native.factory)
        )
        self.assertEqual(result["execution"], "applied")
        self.assertEqual(result["evidence"]["media_server"], "silo")
        self.assertEqual(result["evidence"]["compatibility"], "jellyfin")
        self.assertEqual(
            native.document["updaters"]["jellyfin"]["url"], "http://127.0.0.1:18071"
        )
        self.assertFalse(native.document["updaters"]["jellyfin"]["enabled"])
        self.assertEqual(
            native.document["updaters"]["plex"], before["updaters"]["plex"]
        )
        self.assertEqual(native.document["content"], before["content"])
        self.assertEqual(native.document["scrapers"], before["scrapers"])
        fields = riven.schema_fields(
            {"service_key": "riven_backend", "id": "riven_backend"}, config
        )
        choice = next(
            field for field in fields if field["key"] == "riven_backend::media_server"
        )
        self.assertIn("silo", [option["value"] for option in choice["options"]])

    def test_riven_selection_waits_for_exact_silo_runtime_and_account(self):
        actions = [
            {
                "id": "riven_backend::media_connection",
                "service_key": "riven_backend",
                "source": "riven_backend",
                "action": "media_connection",
                "prerequisites": ["plex::account"],
            }
        ]
        for dependency in (
            "silo::runtime",
            "silo::account",
            "riven_backend::backend_connection",
            "plex::account",
        ):
            actions.append({"id": dependency})
        record = refresh_requirements(
            {"actions": actions},
            {"arrangement": {"values": {"riven_backend::media_server": "silo"}}},
        )
        self.assertEqual(
            set(record["actions"][0]["prerequisites"]),
            {"silo::runtime", "silo::account", "riven_backend::backend_connection"},
        )


if __name__ == "__main__":
    unittest.main()
