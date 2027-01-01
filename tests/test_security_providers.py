"""Local provider-enrichment contract. No provider DNS or real application API."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from utils import security_bursts as bursts
from utils import security_pool
from utils import security_provider_probe as probe


def native(**changes):
    return dict(
        {
            "service": "Example",
            "scope": "public",
            "direction": "outbound",
            "state": "ESTABLISHED",
            "protocol": "TCP",
            "pid": 123,
            "start_ticks": 55,
            "infinidysk_native": True,
            "port": 563,
            "endpoint": "192.0.2.1",
        },
        **changes,
    )


def sample(count):
    return [
        native(
            scope="unknown",
            direction="listener",
            state="LISTEN",
            port=3000,
            endpoint="0.0.0.0",
        ),
        *(native(local_port=40000 + i) for i in range(count)),
    ]


CONFIG = {
    "puid": 1000,
    "pgid": 1000,
    "infinidysk": {"enabled": True, "runtime_generation": "2", "frontend_port": 3000},
}


class Bursts(unittest.TestCase):
    def setUp(self):
        self.fetch = self.enterContext(
            patch.object(bursts, "_pool", return_value=[["192.0.2.1", 563, 60, 50]])
        )

    def event(self, rows, complete=True):
        [event] = bursts.burst_events(CONFIG, sample(10), rows, complete)
        return event

    def test_only_exact_pool_totals_and_numeric_peers_are_explained(self):
        event = self.event(sample(50))
        self.assertEqual((event["rule"], event["severity"]), ("provider-pool", "info"))
        self.assertNotIn("192.0.2", json.dumps(event))
        self.assertIn("60", event["context"])
        self.assertEqual(self.event(sample(50), False)["rule"], "connection-burst")
        for bad in (
            {"endpoint": "192.0.2.2"},
            {"port": 443},
            {"direction": "inbound"},
            {"infinidysk_native": False},
            {"pid": 321},
            {"start_ticks": 56},
            {"state": "SYN_SENT"},
            {"protocol": "UDP"},
        ):
            with self.subTest(change=bad):
                rows = sample(50)
                rows[-1].update(bad)
                self.assertEqual(self.event(rows)["rule"], "connection-burst")
        self.assertEqual(self.event(sample(61))["severity"], "medium")
        self.assertEqual(self.event(sample(51))["severity"], "medium")
        self.fetch.return_value = [[None, 563, 60, 50]]
        self.assertIn("hostnames", self.event(sample(50))["context"])
        self.assertEqual(self.event(sample(50))["severity"], "medium")

    def test_resolved_pool_is_context_only_and_needs_coherent_counts(self):
        self.fetch.return_value = [[["192.0.2.1", "192.0.2.2"], 563, 60, 50]]
        rows = sample(50)
        rows[-1]["endpoint"] = "192.0.2.2"
        event = self.event(rows)
        self.assertEqual(
            (event["rule"], event["severity"]), ("connection-burst", "medium")
        )
        self.assertIn("live counts", event["context"])
        self.assertNotIn("192.0.2", json.dumps(event))
        self.assertIn("differ", self.event(sample(51))["context"])
        self.fetch.return_value.append(["192.0.2.1", 563, 10, 0])
        self.assertIn("overlap", self.event(rows)["context"])
        self.fetch.reset_mock()
        self.event(rows, complete=False)
        self.fetch.assert_not_called()

    def test_zero_to_large_requires_a_previous_observation_of_the_same_subject(self):
        rows = sample(50)
        self.assertEqual(bursts.burst_events(CONFIG, [], rows, True), [])
        [event] = bursts.burst_events(CONFIG, sample(0), rows, True)
        self.assertEqual(event["rule"], "provider-pool")

    def test_same_label_or_port_cannot_initiate_a_probe(self):
        self.assertEqual(bursts.burst_events(CONFIG, sample(10), sample(49), True), [])
        for change in (
            {"infinidysk_native": False},
            {"start_ticks": 99},
            {"endpoint": "192.0.2.19"},
            {"port": 8080},
        ):
            rows = sample(50)
            rows[0].update(change)
            self.assertEqual(self.event(rows)["rule"], "connection-burst")
        self.assertEqual(self.event(sample(50)[1:])["rule"], "connection-burst")
        self.assertEqual(
            self.event([dict(r, infinidysk_native=False) for r in sample(50)])["rule"],
            "connection-burst",
        )
        self.fetch.assert_not_called()

    def test_unavailable_pool_preserves_the_original_detection(self):
        for failure in (
            ValueError("private details"),
            PermissionError(),
            subprocess.TimeoutExpired([], 1),
        ):
            self.fetch.side_effect = failure
            event = self.event(sample(50))
            self.assertEqual(event["rule"], "connection-burst")
            self.assertNotIn("private details", json.dumps(event))

    def test_reader_diagnostics_are_bounded_and_preserve_the_burst(self):
        for error, reason in (
            (subprocess.TimeoutExpired(["private"], 1), "timed out"),
            (PermissionError("private"), "identity"),
            (ValueError("private"), "settings"),
            (OSError("private"), "unavailable"),
            (subprocess.CalledProcessError(99, ["private"]), "unavailable"),
        ):
            with self.subTest(reason=reason):
                self.fetch.side_effect = error
                event = self.event(sample(50))
                self.assertEqual(
                    (event["rule"], event["severity"]), ("connection-burst", "medium")
                )
                self.assertIn(reason, event["context"])
                self.assertNotIn("private", json.dumps(event))
                self.assertIn("remediation", event)

    def test_guest_generation_is_still_the_burst_subject(self):
        def guest(generation, count):
            return [
                dict(
                    r,
                    service="LXC guest",
                    guest_process=generation,
                    infinidysk_native=False,
                )
                for r in sample(count)[1:]
            ]

        self.assertFalse(
            bursts.burst_events(CONFIG, guest("one", 5), guest("two", 50), True)
        )
        [event] = bursts.burst_events(CONFIG, guest("one", 5), guest("one", 50), True)
        self.assertEqual(event["guest_process"], "one")
        self.fetch.assert_not_called()


class PoolProjection(unittest.TestCase):
    def setUp(self):
        self.provider = dict(
            enabled=True,
            hostname="192.0.2.1",
            password="private",
            id="one",
            port=563,
            max_connections=80,
        )
        self.pool = dict(key="one", live=65, max_connections=80, connecting=0)
        self.settings = dict(
            restart_required=False,
            revision="one",
            settings={
                "providers": [self.provider],
                "network": {"provider_proxy": {"enabled": False}},
            },
        )
        self.live = dict(at=10000, providers=[self.pool])

    def test_only_addresses_and_limits_leave_the_reader(self):
        self.assertEqual(
            probe._project(self.settings, self.live, 11000),
            [["192.0.2.1", 563, 80, 65]],
        )
        self.provider["hostname"] = "provider.example"
        with patch("socket.getaddrinfo", side_effect=AssertionError):
            self.assertEqual(
                probe._project(self.settings, self.live, 11000), [[None, 563, 80, 65]]
            )

    def test_only_opted_in_projection_resolves_validated_absolute_names(self):
        self.provider["hostname"] = "News.example"
        with patch(
            "socket.getaddrinfo", return_value=[(0, 0, 0, "", ("192.0.2.1", 0))]
        ) as lookup:
            result = probe._project(self.settings, self.live, 11000, resolve=True)
            self.assertEqual(result, [[["192.0.2.1"], 563, 80, 65]])
            self.assertEqual(lookup.call_args.args, ("news.example.", None))
            self.assertNotIn("example", json.dumps(result))
            lookup.reset_mock()
            for invalid in (
                ["localhost"],
                ["other.local"],
                ["http://news.example"],
                ["a.example", "bad name"],
                ["n.example"] * 9,
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    probe._resolve(invalid)
            lookup.assert_not_called()

    def test_reader_does_not_include_names_in_arguments(self):
        with (
            patch.object(security_pool.os, "geteuid", return_value=0),
            patch.object(
                security_pool.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, b"[]"),
            ) as invoke,
        ):
            with self.assertRaises(PermissionError):
                security_pool.run_reader(CONFIG, {"names": ["news.example"]})
            invoke.assert_not_called()
            security_pool.run_reader(
                {**CONFIG, "_dns_permitted": lambda: True}, {"names": ["news.example"]}
            )
        self.assertNotIn("news.example", str(invoke.call_args.args))
        self.assertEqual(invoke.call_args.kwargs["env"], {})
        self.assertEqual(invoke.call_args.kwargs["user"], 1000)
        self.assertLessEqual(invoke.call_args.kwargs["timeout"], 2)

    def test_ambiguous_stale_proxy_or_mismatched_pools_are_not_evidence(self):
        for obj, values in (
            (
                self.pool,
                {"connecting": 1, "key": "other", "live": 81, "max_connections": 79},
            ),
            (
                self.provider,
                {"enabled": False, "hostname": "", "port": True, "max_connections": -1},
            ),
            (self.settings, {"restart_required": True}),
            (
                self.settings["settings"]["network"],
                {"provider_proxy": {"enabled": True}},
            ),
            (self.live, {"at": 1, "providers": [self.pool, self.pool]}),
        ):
            for k, v in values.items():
                with (
                    self.subTest(key=k),
                    patch.dict(obj, {k: v}),
                    self.assertRaises((KeyError, ValueError)),
                ):
                    probe._project(self.settings, self.live, 11000)

    def test_failed_projection_exits_do_not_emit_native_data(self):
        for target, change, expected in (
            (self.live, {"at": 1}, "stale"),
            (self.pool, {"connecting": 1}, "connecting"),
            (self.provider, {"hostname": "news.example"}, "DNS lookup failed"),
            (self.settings, {"restart_required": True}, "settings"),
        ):
            with (
                self.subTest(expected=expected),
                patch.dict(target, change),
                patch.object(probe.os, "geteuid", return_value=1000),
                patch.object(probe.os, "getegid", return_value=1000),
                patch.object(probe.os, "getgroups", return_value=[]),
                patch.object(probe.time, "time", return_value=11),
                patch.object(
                    probe, "_get", side_effect=[self.settings, self.live, self.settings]
                ),
                patch.object(
                    probe.socket, "getaddrinfo", side_effect=OSError("private host")
                ),
                patch.object(probe.json, "load", return_value={"resolve": True}),
                patch.object(probe.json, "dump") as publish,
            ):
                code = probe.main()
                self.assertNotEqual(code, 0)
                publish.assert_not_called()
                with patch.object(
                    security_pool.subprocess,
                    "run",
                    side_effect=subprocess.CalledProcessError(int(code), ["private"]),
                ):
                    [event] = bursts.burst_events(CONFIG, sample(10), sample(50), True)
                self.assertIn(expected, event["context"])
                self.assertEqual(event["rule"], "connection-burst")
                self.assertNotIn("private", json.dumps(event))
                self.assertNotIn("news.example", json.dumps(event))

    def test_reader_runs_without_controller_environment_or_secrets_in_arguments(self):
        with (
            patch.object(security_pool.os, "geteuid", return_value=0),
            patch.object(
                security_pool.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, b"[]"),
            ) as invoke,
        ):
            cfg = {
                **CONFIG,
                "infinidysk": {
                    **CONFIG["infinidysk"],
                    "env": {"private": "do-not-share"},
                },
            }
            bursts._pool(cfg, sample(1)[0])
        call = invoke.call_args
        self.assertNotIn("do-not-share", str(call))
        self.assertEqual(call.kwargs["env"], {})
        self.assertEqual(call.kwargs["extra_groups"], [])
        self.assertLessEqual(call.kwargs["timeout"], 2)
        self.assertEqual(call.kwargs["user"], 1000)
        self.assertEqual(call.kwargs["group"], 1000)
        self.assertIn("-I", call.args[0])

    def test_unprivileged_reader_requires_exact_service_identity(self):
        with (
            patch.object(security_pool.os, "geteuid", return_value=1000),
            patch.object(security_pool.os, "getegid", return_value=1000),
            patch.object(security_pool.os, "getgroups", return_value=[]),
            patch.object(
                security_pool.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, b"[]"),
            ) as invoke,
        ):
            bursts._pool(CONFIG, sample(1)[0])
            self.assertNotIn("extra_groups", invoke.call_args.kwargs)
            with self.assertRaises(PermissionError):
                bursts._pool({**CONFIG, "puid": 1001}, sample(1)[0])
            invoke.assert_called_once()

    def test_unverified_peer_receives_no_key_or_request(self):
        with (
            patch.object(probe.http.client, "HTTPConnection") as client,
            patch.object(probe, "_owns_peer", return_value=False),
            patch.object(probe, "_key") as key,
        ):
            with self.assertRaises(PermissionError):
                probe._get({"port": 3000}, "/api/v1/settings")
        key.assert_not_called()
        client.return_value.request.assert_not_called()
        client.return_value.close.assert_called_once()

    def test_read_only_local_fixture_confirms_accepted_peer_and_rejects_stale_generation(
        self,
    ):
        requests = []
        settings = self.settings

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("X-Api-Key") == "a" * 40))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(settings).encode())

            def log_message(self, *args):
                pass

        with (
            tempfile.TemporaryDirectory() as temp,
            HTTPServer(("127.0.0.1", 0), Handler) as server,
        ):
            path = Path(temp) / ".dumb-native-auth.json"
            path.write_text(json.dumps({"api_key": "a" * 40}))
            path.chmod(0o600)
            request = dict(
                pid=os.getpid(),
                ticks=int(
                    Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()[19]
                ),
                image=os.readlink("/proc/self/exe"),
                port=server.server_port,
                data=temp,
            )
            thread = Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            thread.start()
            try:
                self.assertEqual(probe._get(request, "/api/v1/settings"), self.settings)
                with self.assertRaises(PermissionError):
                    probe._get(dict(request, ticks=1), "/api/v1/settings")
                self.assertEqual(requests, [("/api/v1/settings", True)])
            finally:
                server.shutdown()
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
