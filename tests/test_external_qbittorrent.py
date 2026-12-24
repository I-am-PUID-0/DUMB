import json
import unittest
from unittest.mock import patch

from utils.arrangement_http import ApiError
from utils.external_qbittorrent import snapshot


def api_key():
    return "qbt_" + "A" * 28


def valid_config(**overrides):
    return {
        "enabled": True,
        "url": "https://qbt.example.invalid:8080",
        "api_key": api_key(),
        "allow_private": False,
        "verify_tls": True,
        **overrides,
    }


class FakeResponse:
    def __init__(self, *, text="", payload=None, status=200):
        self.text = text
        self.payload = payload
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise ApiError(status_code=self.status)

    def json(self):
        return self.payload


class FakeClient:
    def __init__(self, url, *, headers, managed, allow_private, verify_tls, timeout):
        self.url = url
        self.headers = headers
        self.managed = managed
        self.allow_private = allow_private
        self.verify_tls = verify_tls
        self.timeout = timeout
        self.calls = []
        self.responses = [
            FakeResponse(text="v5.2.1"),
            FakeResponse(
                payload={
                    "dl_info_speed": 1200,
                    "up_info_speed": 300,
                    "connection_status": "firewalled",
                    "torrents": [{"name": "private torrent name"}],
                }
            ),
        ]

    def get(self, path, *, response_limit):
        self.calls.append((path, response_limit))
        return self.responses.pop(0)


class ExternalQbittorrentTests(unittest.TestCase):
    def test_returns_only_version_and_bounded_global_transfer_info(self):
        clients = []

        def client_factory(*args, **kwargs):
            client = FakeClient(*args, **kwargs)
            clients.append(client)
            return client

        result = snapshot(
            valid_config(), client_factory=client_factory, clock=lambda: 0
        )

        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["service_key"], "qbittorrent")
        self.assertEqual(result["version"], "v5.2.1")
        self.assertEqual(
            result["transfer"],
            {
                "download_bps": 1200,
                "upload_bps": 300,
                "connection_status": "firewalled",
            },
        )
        self.assertEqual(
            [path for path, _ in clients[0].calls],
            ["/api/v2/app/version", "/api/v2/transfer/info"],
        )
        self.assertEqual(clients[0].headers["Authorization"], f"Bearer {api_key()}")
        public = json.dumps(result)
        self.assertNotIn(api_key(), public)
        self.assertNotIn("qbt.example.invalid", public)
        self.assertNotIn("private torrent name", public)
        self.assertNotIn("torrents", public)

    def test_disabled_config_never_constructs_a_client(self):
        result = snapshot(
            {"enabled": False},
            client_factory=lambda *args, **kwargs: self.fail("unexpected client"),
        )

        self.assertEqual(result["status"], "not_configured")
        self.assertFalse(result["configured"])
        self.assertIsNone(result["checked_at"])

    def test_invalid_key_is_rejected_before_network_access(self):
        result = snapshot(
            valid_config(api_key="bad-secret"),
            client_factory=lambda *args, **kwargs: self.fail("unexpected client"),
        )

        self.assertEqual(result["status"], "invalid_configuration")
        self.assertNotIn("bad-secret", json.dumps(result))

    def test_invalid_enabled_value_is_not_reported_as_unconfigured(self):
        result = snapshot({"enabled": "true"})

        self.assertEqual(result["status"], "invalid_configuration")
        self.assertTrue(result["configured"])

    def test_older_qbittorrent_version_is_unsupported_without_transfer_query(self):
        clients = []

        def client_factory(*args, **kwargs):
            client = FakeClient(*args, **kwargs)
            client.responses = [FakeResponse(text="v5.1.14")]
            clients.append(client)
            return client

        result = snapshot(valid_config(), client_factory=client_factory)

        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["version"], "v5.1.14")
        self.assertEqual(
            [path for path, _ in clients[0].calls], ["/api/v2/app/version"]
        )

    def test_prerelease_at_minimum_version_is_unsupported(self):
        clients = []

        def client_factory(*args, **kwargs):
            client = FakeClient(*args, **kwargs)
            client.responses = [FakeResponse(text="v5.2.0-rc1")]
            clients.append(client)
            return client

        result = snapshot(valid_config(), client_factory=client_factory)

        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["version"], "v5.2.0-rc1")
        self.assertEqual(
            [path for path, _ in clients[0].calls], ["/api/v2/app/version"]
        )

    def test_non_string_connection_status_is_unknown(self):
        class MalformedStatusClient(FakeClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.responses[1].payload["connection_status"] = ["connected"]

        result = snapshot(valid_config(), client_factory=MalformedStatusClient)

        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["transfer"]["connection_status"], "unknown")

    def test_authentication_and_transport_errors_are_redacted(self):
        class UnauthorizedClient(FakeClient):
            def get(self, path, *, response_limit):
                self.calls.append((path, response_limit))
                raise ApiError(
                    "remote error containing a private token", status_code=401
                )

        result = snapshot(
            valid_config(),
            client_factory=UnauthorizedClient,
            clock=lambda: 0,
        )

        self.assertEqual(result["status"], "unauthorized")
        self.assertNotIn("remote error", json.dumps(result))
        self.assertNotIn(api_key(), json.dumps(result))

    def test_remote_server_errors_are_redacted(self):
        class FailedClient(FakeClient):
            def get(self, path, *, response_limit):
                self.calls.append((path, response_limit))
                raise ApiError(
                    "remote server disclosed its private configuration",
                    status_code=500,
                )

        result = snapshot(valid_config(), client_factory=FailedClient)

        self.assertEqual(result["status"], "unreachable")
        self.assertNotIn("private configuration", json.dumps(result))

    def test_malformed_remote_transfer_json_is_unavailable(self):
        class MalformedJsonResponse(FakeResponse):
            def json(self):
                raise ValueError("remote JSON could not be decoded")

        class MalformedJsonClient(FakeClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.responses[1] = MalformedJsonResponse()

        result = snapshot(valid_config(), client_factory=MalformedJsonClient)

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["version"], "v5.2.1")
        self.assertNotIn("remote JSON", json.dumps(result))

    def test_ssrf_private_address_is_blocked_by_existing_api_client(self):
        with patch("utils.arrangement_http._resolve", return_value=["127.0.0.1"]):
            result = snapshot(valid_config())

        self.assertEqual(result["status"], "invalid_configuration")
        self.assertNotIn("qbt.example.invalid", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
