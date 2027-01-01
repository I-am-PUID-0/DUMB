from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import tempfile
import time
import threading
import unittest
from unittest.mock import ANY, Mock, patch

from utils.service_health import MAX_RESPONSE_BYTES, ServiceHealthMonitor


def reply(status_code=200, body="", content_type="text/plain"):
    return status_code, content_type, body.encode("utf-8")


class ServiceHealthMonitorTests(unittest.TestCase):
    def setUp(self):
        self.monitor = ServiceHealthMonitor(cache_ttl_seconds=0)

    @patch("utils.service_health._read_health")
    def test_nzbdav_plain_healthy_response(self, request):
        request.return_value = reply(body="Healthy")

        result = self.monitor.check(
            "infinidysk",
            "InfiniDysk",
            {"backend_port": 8080},
            process_identity=123,
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertIsNone(result["reason"])
        self.assertEqual(result["details"]["endpoint"], "/health")
        request.assert_called_once()

    @patch("utils.service_health._read_health")
    def test_emby_native_ping_identity_is_healthy(self, request):
        for body in ("Emby Server", "\r\nEmby Server\r\n", "emby SERVER"):
            with self.subTest(body=body):
                request.reset_mock()
                request.return_value = reply(body=body)
                result = self.monitor.check(
                    "emby", "Cinema Media Server", {"port": 8096}
                )
                self.assertEqual(result["status"], "healthy")
                self.assertTrue(result["healthy"])
                self.assertIsNone(result["reason"])
                self.assertNotIn("reported_status", result["details"])
                self.assertEqual(result["details"]["endpoint"], "/emby/System/Ping")
                request.assert_called_once_with(
                    "GET",
                    8096,
                    "/emby/System/Ping",
                    auth=None,
                    deadline=ANY,
                )

    @patch("utils.service_health._read_health")
    def test_emby_identity_requires_whole_raw_response(self, request):
        for body, content_type in (
            ("Emby Server failed", "text/plain"),
            ("Not Emby Server", "text/plain"),
            ("<html><body>Emby Server</body></html>", "text/html"),
            ('"Emby Server"', "application/json"),
            (json.dumps({"status": "Emby Server"}), "application/json"),
        ):
            with self.subTest(body=body):
                request.return_value = reply(body=body, content_type=content_type)
                result = self.monitor.check("emby", "Emby", {"port": 8096})
                self.assertEqual(result["status"], "degraded")
                self.assertTrue(result["healthy"])
                self.assertIsNotNone(result["reason"])
                self.assertIn("reported_status", result["details"])

    @patch("utils.service_health._read_health")
    def test_emby_identity_cannot_override_http_failure_or_redirect_status(
        self, request
    ):
        for code in (302, 401, 403, 404, 405, 429, 500, 503):
            with self.subTest(code=code):
                request.return_value = reply(status_code=code, body="Emby Server")
                result = self.monitor.check("emby", "Emby", {"port": 8096})
                self.assertEqual(
                    result["status"], "degraded" if code < 500 else "unhealthy"
                )
                self.assertEqual(result["healthy"], code < 500)
                self.assertIsNotNone(result["reason"])
                self.assertEqual(result["details"]["http_status"], code)
                self.assertEqual(result["details"]["supported"], code != 404)

    @patch("utils.service_health._read_health")
    def test_emby_reported_states_and_component_severity_remain_authoritative(
        self, request
    ):
        bodies = (
            ("Unhealthy", "text/plain", "unhealthy"),
            ("maintenance_window", "text/plain", "degraded"),
            (
                json.dumps({"status": "Starting", "message": "Emby Server"}),
                "application/json",
                "starting",
            ),
            (
                json.dumps({"status": "Degraded", "message": "Emby Server"}),
                "application/json",
                "degraded",
            ),
            (
                json.dumps({"status": "Unhealthy", "message": "Emby Server"}),
                "application/json",
                "unhealthy",
            ),
            (
                json.dumps(
                    {
                        "name": "Emby Server",
                        "components": {"database": {"status": "Unhealthy"}},
                    }
                ),
                "application/json",
                "unhealthy",
            ),
            (
                json.dumps(
                    {
                        "status": "Emby Server",
                        "components": {"database": {"status": "Unhealthy"}},
                    }
                ),
                "application/json",
                "unhealthy",
            ),
        )
        for body, content_type, expected in bodies:
            with self.subTest(body=body):
                request.return_value = reply(body=body, content_type=content_type)
                result = self.monitor.check("emby", "Emby", {"port": 8096})
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["healthy"], expected != "unhealthy")
                self.assertIsNotNone(result["reason"])
                if "components" in body:
                    self.assertEqual(
                        result["details"]["components"],
                        [{"name": "database", "status": "unhealthy"}],
                    )

    @patch("utils.service_health._read_health")
    def test_emby_identity_is_not_a_generic_healthy_state(self, request):
        for key, config in (
            ("jellyfin", {"port": 8096}),
            ("infinidysk", {"backend_port": 8080}),
        ):
            with self.subTest(key=key):
                request.return_value = reply(body="Emby Server")
                result = self.monitor.check(key, "Emby", config)
                self.assertEqual(result["status"], "degraded")
                self.assertEqual(result["details"]["reported_status"], "Emby Server")
        request.return_value = reply(body="Healthy")
        result = self.monitor.check("jellyfin", "Jellyfin", {"port": 8096})
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["details"]["endpoint"], "/health")

    @patch("utils.service_health._read_health")
    def test_emby_timeout_remains_unhealthy(self, request):
        request.side_effect = TimeoutError("fixture timeout")
        result = self.monitor.check("emby", "Emby", {"port": 8096})
        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])
        self.assertEqual(result["details"]["error_type"], "TimeoutError")
        self.assertIn("did not respond", result["reason"])

    @patch("utils.service_health._read_health")
    def test_emby_identity_does_not_bypass_response_size_limit(self, request):
        request.return_value = reply(body="Emby Server" + " " * MAX_RESPONSE_BYTES)
        result = self.monitor.check("emby", "Emby", {"port": 8096})
        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["details"]["response_truncated"])
        self.assertIn("safe size limit", result["reason"])

    @patch("utils.service_health._read_health")
    def test_mediastorm_uses_application_health_endpoint(self, request):
        request.return_value = reply(body="OK")

        result = self.monitor.check(
            "mediastorm",
            "mediastorm",
            {"port": 7777},
            process_identity=123,
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertEqual(result["details"]["endpoint"], "/health")
        request.assert_called_once()
        self.assertEqual(request.call_args.args[1:], (7777, "/health"))

    @patch("utils.service_health._read_health")
    def test_aiostreams_uses_database_aware_health_endpoint(self, request):
        request.return_value = reply(
            body=json.dumps({"success": True}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "aiostreams", "AIOStreams", {"port": 3006}, process_identity=123
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertEqual(result["details"]["endpoint"], "/api/v1/health")
        self.assertEqual(request.call_args.args[1:], (3006, "/api/v1/health"))

    @patch("utils.service_health._read_health")
    def test_aiostreams_unexpected_health_payload_is_degraded(self, request):
        request.return_value = reply(
            body=json.dumps({"status": "ok"}),
            content_type="application/json",
        )

        result = self.monitor.check("aiostreams", "AIOStreams", {"port": 3006})

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["details"]["validation"], "missing success")

    @patch("utils.service_health._read_health")
    def test_nzbdav_migration_response_is_starting_not_unhealthy(self, request):
        request.return_value = reply(
            status_code=503,
            body=json.dumps({"status": "migrating"}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "infinidysk",
            "InfiniDysk",
            {"backend_port": 8080},
            process_identity=123,
        )

        self.assertEqual(result["status"], "starting")
        self.assertTrue(result["healthy"])
        self.assertIn("migrating", result["reason"])
        self.assertEqual(result["details"]["http_status"], 503)

    @patch("utils.service_health._read_health")
    def test_structured_degraded_health_preserves_component_statuses(self, request):
        request.return_value = reply(
            body=json.dumps(
                {
                    "status": "Degraded",
                    "entries": {
                        "database": {"status": "Healthy"},
                        "providerPool": {"status": "Degraded"},
                    },
                }
            ),
            content_type="application/json",
        )

        result = self.monitor.check(
            "infinidysk",
            "InfiniDysk",
            {"backend_port": 8080},
        )

        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["healthy"])
        self.assertIn("providerPool", result["reason"])
        self.assertEqual(
            result["details"]["components"],
            [
                {"name": "database", "status": "healthy"},
                {"name": "providerPool", "status": "degraded"},
            ],
        )

    @patch("utils.service_health._read_health")
    def test_unhealthy_application_response_is_restart_worthy(self, request):
        request.return_value = reply(
            status_code=503,
            body=json.dumps({"status": "Unhealthy"}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "infinidysk",
            "InfiniDysk",
            {"backend_port": 8080},
        )

        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])
        self.assertIn("Unhealthy", result["reason"])

    @patch("utils.service_health._read_health")
    def test_unknown_reported_state_is_visible_as_degraded(self, request):
        request.return_value = reply(
            body=json.dumps({"status": "maintenance_window"}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "infinidysk",
            "InfiniDysk",
            {"backend_port": 8080},
        )

        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["healthy"])
        self.assertIn("maintenance_window", result["reason"])

    @patch("utils.service_health._read_health")
    def test_missing_optional_endpoint_degrades_without_triggering_restart(
        self, request
    ):
        request.return_value = reply(status_code=404, body="Not Found")

        result = self.monitor.check(
            "jellyfin",
            "Jellyfin Media Server",
            {"port": 8096},
        )

        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["healthy"])
        self.assertFalse(result["details"]["supported"])

    @patch("utils.service_health._read_health")
    def test_plex_identity_xml_marker_is_healthy(self, request):
        request.return_value = reply(
            body=(
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<MediaContainer size="0" apiVersion="1.2.7.0" />'
            ),
            content_type="application/xml",
        )

        result = self.monitor.check(
            "plex",
            "Plex Media Server",
            {"port": 32400},
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertIsNone(result["reason"])
        self.assertNotIn("reported_status", result["details"])

    @patch("utils.service_health._read_health")
    def test_plex_identity_without_marker_remains_degraded(self, request):
        request.return_value = reply(
            body="<html><body>Unexpected response</body></html>",
            content_type="text/html",
        )

        result = self.monitor.check(
            "plex",
            "Plex Media Server",
            {"port": 32400},
        )

        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["healthy"])
        self.assertEqual(result["details"]["validation"], "identity marker missing")

    @patch("utils.service_health._read_health")
    def test_pgadmin_ping_response_is_healthy(self, request):
        request.return_value = reply(body="PING")

        result = self.monitor.check(
            "pgadmin",
            "pgAdmin4",
            {"port": 5050},
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertIsNone(result["reason"])
        self.assertEqual(result["details"]["reported_status"], "PING")

    @patch("utils.service_health._read_health")
    def test_navidrome_ping_endpoint_is_healthy(self, request):
        request.return_value = reply(body=".")

        result = self.monitor.check("navidrome", "Navidrome", {"port": 4533})

        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["details"]["endpoint"], "/ping")
        self.assertEqual(request.call_args.args[1:], (4533, "/ping"))
        request.return_value = reply(body="pong")
        self.assertEqual(
            self.monitor.check(
                "navidrome", "Navidrome", {"port": 4533}, process_identity=2
            )["status"],
            "healthy",
        )

    @patch("utils.service_health._read_health")
    def test_rclone_uses_local_rc_endpoint_and_post(self, request):
        request.return_value = reply(
            body=json.dumps({"version": "v1.74.4"}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "rclone",
            "Rclone w/ InfiniDysk",
            {
                "command": [
                    "rclone",
                    "mount",
                    "nzbdav:",
                    "/mnt/debrid/nzbdav",
                    "--rc",
                    "--rc-addr",
                    "127.0.0.1:5572",
                    "--rc-no-auth",
                ]
            },
        )

        self.assertEqual(result["status"], "healthy")
        self.assertEqual(request.call_args.args[1:], (5572, "/core/version"))
        self.assertEqual(request.call_args.args[0], "POST")

    @patch("utils.service_health._read_health")
    def test_rclone_without_rc_server_has_no_application_probe(self, request):
        result = self.monitor.check(
            "rclone",
            "Rclone w/ RealDebrid",
            {
                "command": [
                    "rclone",
                    "mount",
                    "realdebrid:",
                    "/mnt/debrid/realdebrid",
                ]
            },
        )

        self.assertIsNone(result)
        request.assert_not_called()

    @patch("utils.service_health._read_health")
    def test_rclone_explicitly_disabled_rc_has_no_application_probe(self, request):
        disabled_commands = (
            ["rclone", "mount", "remote:", "/mnt/remote", "--rc=false"],
            ["rclone", "mount", "remote:", "/mnt/remote", "--rc", "false"],
        )
        for command in disabled_commands:
            with self.subTest(command=command):
                result = self.monitor.check(
                    "rclone",
                    "Rclone",
                    {"command": command},
                )
                self.assertIsNone(result)

        request.assert_not_called()

    @patch("utils.service_health._read_health")
    def test_rclone_explicitly_enabled_rc_uses_application_probe(self, request):
        request.return_value = reply(
            body=json.dumps({"version": "v1.74.4"}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "rclone",
            "Rclone",
            {
                "command": [
                    "rclone",
                    "mount",
                    "remote:",
                    "/mnt/remote",
                    "--rc=true",
                    "--rc-addr=127.0.0.1:5572",
                ]
            },
        )

        self.assertEqual(result["status"], "healthy")
        request.assert_called_once()

    @patch("utils.service_health._read_health")
    def test_probe_results_are_cached_per_process_identity(self, request):
        request.return_value = reply(body="Healthy")
        monitor = ServiceHealthMonitor(cache_ttl_seconds=60)
        config = {"backend_port": 8080}

        first = monitor.check("infinidysk", "InfiniDysk", config, process_identity=123)
        second = monitor.check("infinidysk", "InfiniDysk", config, process_identity=123)
        third = monitor.check("infinidysk", "InfiniDysk", config, process_identity=456)

        self.assertEqual(first, second)
        self.assertEqual(first["status"], third["status"])
        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health.subprocess.run")
    @patch("utils.service_health.shutil.which", return_value="/usr/bin/pg_isready")
    def test_postgres_rejecting_connections_is_starting(self, _which, run):
        run.return_value = Mock(returncode=1, stdout="", stderr="")

        result = self.monitor.check(
            "postgres",
            "PostgreSQL",
            {"port": 5432, "user": "DUMB"},
        )

        self.assertEqual(result["status"], "starting")
        self.assertTrue(result["healthy"])
        self.assertIn("rejecting connections", result["reason"])
        run.assert_called_once_with(
            [
                "/usr/bin/pg_isready",
                "-U",
                "DUMB",
                "-d",
                "postgres",
                "-h",
                "127.0.0.1",
                "-p",
                "5432",
                "-t",
                "2",
            ],
            capture_output=True,
            text=True,
            timeout=3.5,
            check=False,
        )

    def test_unknown_service_has_no_application_probe(self):
        self.assertIsNone(
            self.monitor.check(
                "unknown",
                "Unknown Service",
                {"port": 1234},
            )
        )


class ProbeDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.listener = self.enterContext(socket.socket())
        self.listener.settimeout(3)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.executor = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.monitor = ServiceHealthMonitor(timeout_seconds=0.25)

    def respond(self, prefix, *, trickle=False):
        peer, _ = self.listener.accept()
        with peer:
            peer.settimeout(2)
            request = b""
            while b"\r\n\r\n" not in request:
                data = peer.recv(4096)
                if not data:
                    raise AssertionError("Probe closed before completing its request")
                request += data
            peer.sendall(prefix)
            if trickle:
                # Each byte is well inside the idle timeout. Without an absolute
                # deadline this keeps the leader occupied for over two seconds.
                for _ in range(100):
                    time.sleep(0.025)
                    try:
                        peer.sendall(b"x")
                    except ConnectionError:
                        break
            return request

    def test_trickling_headers_and_body_release_flight_for_fresh_retry(self):
        for prefix in (
            b"HTTP/1.1 200 OK\r\nX-Slow: ",
            b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\n",
        ):
            with self.subTest(prefix=prefix):
                config = {"port": self.port}
                slow = self.executor.submit(self.respond, prefix, trickle=True)
                started = time.monotonic()
                failure = self.monitor.check("emby", "Example", config, fresh=True)
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertEqual(failure["status"], "unhealthy")
                self.assertEqual(failure["details"]["error_type"], "TimeoutError")
                self.assertFalse(self.monitor._running)
                slow.result(timeout=2)
                ready = self.executor.submit(
                    self.respond,
                    b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\nEmby Server",
                )
                self.assertEqual(
                    self.monitor.check("emby", "Example", config, fresh=True)["status"],
                    "healthy",
                )
                ready.result(timeout=2)

    def test_early_eof_cannot_confirm_health_and_fresh_retry_succeeds(self):
        for length, expected in ((100, "unhealthy"), (7, "healthy")):
            with self.subTest(length=length):
                reply = self.executor.submit(
                    self.respond,
                    f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\nConnection: close\r\n\r\nHealthy".encode(),
                )
                result = self.monitor.check(
                    "audiobookshelf", "Example", {"port": self.port}, fresh=True
                )
                reply.result(timeout=2)
                self.assertEqual(result["status"], expected)
                self.assertFalse(self.monitor._running)

    def test_unexpected_encoding_is_not_a_plain_health_reply(self):
        reply = self.executor.submit(
            self.respond,
            b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 2\r\n\r\nOK",
        )
        result = self.monitor.check("audiobookshelf", "Example", {"port": self.port})
        self.assertEqual(result["status"], "degraded")
        self.assertFalse(result["details"]["supported"])
        reply.result(timeout=2)

    def test_direct_post_preserves_basic_auth_and_does_not_follow_redirects(self):
        reply = self.executor.submit(
            self.respond,
            b"HTTP/1.1 302 Found\r\nLocation: /other\r\nContent-Length: 0\r\n\r\n",
        )
        config = {
            "command": [
                "rclone",
                "--rc",
                "--rc-addr",
                f"127.0.0.1:{self.port}",
                "--rc-user",
                "user",
                "--rc-pass",
                "sample",
            ]
        }
        result = self.monitor.check("rclone", "Example", config)
        self.assertEqual(result["details"]["http_status"], 302)
        request = reply.result(timeout=2)
        self.assertTrue(request.startswith(b"POST /core/version HTTP/1.1\r\n"))
        self.assertIn(b"Authorization: Basic dXNlcjpzYW1wbGU=\r\n", request)
        self.assertIn(b"Accept-Encoding: identity\r\n", request)


class ConcurrentHealthTests(unittest.TestCase):
    def setUp(self):
        self.monitor = ServiceHealthMonitor(cache_ttl_seconds=0)
        self.probe = self.enterContext(patch.object(self.monitor, "_probe_http"))

    def check(self, *, fresh=False):
        return self.monitor.check(
            "emby", "Example", {"port": 8096}, (123, 4.5), fresh=fresh
        )

    def start_probe(self, *, fail=False):
        entered = threading.Event()
        release = threading.Event()
        executor = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.addCleanup(release.set)

        def run(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test probe was never released")
            if fail:
                raise ValueError("probe failed")
            return {"status": "unhealthy"}

        self.probe.side_effect = run
        leader = executor.submit(self.check)
        self.assertTrue(entered.wait(3))
        done = next(iter(self.monitor._running.values())).done
        return leader, release, done

    def test_followers_share_inflight_result_even_without_settled_cache(self):
        leader, release, done = self.start_probe()
        self.monitor.invalidate(["Unrelated"])
        wait = done.wait

        def release_when_joined(timeout):
            release.set()
            return wait(timeout=timeout)

        with patch.object(done, "wait", side_effect=release_when_joined):
            follower = self.check()
        self.assertEqual(follower["status"], "unhealthy")
        self.assertEqual(leader.result(3), follower)
        self.probe.assert_called_once()

    def test_bounded_wait_and_fresh_caller_do_not_confirm_an_older_probe(self):
        leader, release, done = self.start_probe()
        with patch.object(done, "wait", return_value=False) as wait:
            self.assertTrue(self.check(fresh=True)["details"]["pending"])
            wait.assert_not_called()
            self.assertTrue(self.check()["details"]["pending"])
            wait.assert_called_once_with(timeout=self.monitor.timeout_seconds + 1)
        release.set()
        self.assertEqual(leader.result(3)["status"], "unhealthy")
        self.probe.assert_called_once()

    def test_invalidation_discards_leader_and_follower_evidence(self):
        leader, release, done = self.start_probe()
        self.monitor.cache_ttl_seconds = 60
        wait = done.wait

        def invalidate_when_joined(timeout):
            self.monitor.invalidate(["Example"])
            return wait(timeout=timeout)

        with patch.object(done, "wait", side_effect=invalidate_when_joined):
            self.assertTrue(self.check()["details"]["pending"])
        self.probe.side_effect = None
        self.probe.return_value = {"status": "healthy"}
        self.assertEqual(self.check()["status"], "healthy")
        release.set()
        self.assertTrue(leader.result(3)["details"]["pending"])
        self.assertEqual(self.check()["status"], "healthy")
        self.assertEqual(self.probe.call_count, 2)

    def test_failed_probe_wakes_waiters_and_allows_retry(self):
        leader, release, done = self.start_probe(fail=True)
        release.set()
        with self.assertRaises(ValueError):
            leader.result(3)
        self.assertTrue(done.is_set())
        self.probe.side_effect = None
        self.probe.return_value = {"status": "healthy"}
        self.assertEqual(self.check()["status"], "healthy")

    def test_slow_probe_does_not_extend_settled_cache_lifetime(self):
        self.monitor.cache_ttl_seconds = 10
        with patch("utils.service_health.time.monotonic", return_value=10) as clock:

            def slow_probe(*args):
                clock.return_value = 19
                return {"status": "unhealthy"}

            self.probe.side_effect = slow_probe
            self.assertEqual(self.check()["status"], "unhealthy")
            self.probe.side_effect = None
            self.probe.return_value = {"status": "healthy"}
            clock.return_value = 21
            self.assertEqual(self.check()["status"], "healthy")
        self.assertEqual(self.probe.call_count, 2)

    def test_fresh_check_bypasses_and_supersedes_settled_failure(self):
        self.monitor.cache_ttl_seconds = 60
        self.probe.side_effect = [{"status": "unhealthy"}, {"status": "healthy"}]
        self.assertEqual(self.check()["status"], "unhealthy")
        self.assertEqual(self.check(fresh=True)["status"], "healthy")
        self.assertEqual(self.check()["status"], "healthy")
        self.assertEqual(self.probe.call_count, 2)


class ClydeReadinessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for directory in ("utilities", "engine/cmd/clid-engine", "cli_battery/app"):
            (self.root / directory).mkdir(parents=True)
        for relative, content in {
            "main.py": "pass\n",
            "utilities/builtin_engine.py": (
                "def startup(settings=None): pass\n"
                "def control(action): pass\n"
                "def state(): pass\n"
                "def config_path(): pass\n"
                "def cache_dir(settings): pass\n"
                "def mount_path(settings): pass\n"
            ),
            "engine/go.mod": "module example.invalid/readiness\n",
            "engine/cmd/clid-engine/main.go": "package main\n",
            "cli_battery/app/__init__.py": "from .direct_api import DirectAPI\n",
            "cli_battery/app/direct_api.py": "class DirectAPI: pass\n",
        }.items():
            (self.root / relative).write_text(content)
        self.config = {
            "repo_owner": "godver3",
            "repo_name": "clyde",
            "config_dir": str(self.root),
            "command": [str(self.root / "venv/bin/python"), "main.py"],
            "port": 5017,
        }
        self.monitor = ServiceHealthMonitor(cache_ttl_seconds=0)

    @patch("utils.service_health._read_health")
    def test_current_clyde_login_page_confirms_local_app_readiness(self, request):
        request.return_value = reply(
            body="<!doctype html><html><title>Clyde login</title></html>",
            content_type="text/html",
        )
        result = self.monitor.check("cli_debrid", "CLI Debrid", self.config)
        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertEqual(result["details"]["endpoint"], "/auth/login")
        request.assert_called_once_with(
            "GET",
            5017,
            "/auth/login",
            auth=None,
            deadline=ANY,
        )

    @patch("utils.service_health._read_health")
    def test_current_clyde_parent_alive_without_http_app_is_unhealthy(self, request):
        request.side_effect = OSError("connection refused")
        result = self.monitor.check(
            "cli_debrid", "CLI Debrid", self.config, process_identity=123
        )
        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])
        self.assertIn("did not respond", result["reason"])
        self.assertEqual(result["details"]["endpoint"], "/auth/login")

    @patch("utils.service_health._read_health")
    def test_clyde_login_redirects_and_auth_policy_degrade_without_login_or_restart(
        self, request
    ):
        for code in (302, 401, 403):
            with self.subTest(code=code):
                request.return_value = reply(status_code=code, body="Login")
                result = self.monitor.check("cli_debrid", "CLI Debrid", self.config)
                self.assertEqual(result["status"], "degraded")
                self.assertTrue(result["healthy"])
                self.assertEqual(result["details"]["http_status"], code)
                self.assertIsNone(request.call_args.kwargs["auth"])

    @patch("utils.service_health._read_health")
    def test_custom_clyde_commands_and_forks_keep_pid_only_health(self, request):
        for changes in (
            {"repo_owner": "example-maintainer"},
            {"repo_name": "different-source"},
            {"command": [str(self.root / "venv/bin/python"), "custom.py"]},
            {"command": ["python", "main.py"]},
        ):
            with self.subTest(changes=changes):
                result = self.monitor.check(
                    "cli_debrid", "CLI Debrid", {**self.config, **changes}
                )
                self.assertIsNone(result)
        request.assert_not_called()

    @patch("utils.service_health._read_health")
    def test_legacy_cli_without_current_native_contract_keeps_pid_only_health(
        self, request
    ):
        (self.root / "utilities/builtin_engine.py").unlink()
        config = {
            **self.config,
            "release_version_enabled": True,
            "release_version": "v0.6.07",
        }
        self.assertIsNone(self.monitor.check("cli_debrid", "CLI Debrid", config))
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
