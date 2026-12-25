import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from utils.service_health import MAX_RESPONSE_BYTES, ServiceHealthMonitor
from utils.service_health import requests as probe_requests


class FakeRaw:
    def __init__(self, body):
        self.body = body
        self.position = 0

    def read(self, amount, decode_content=True):
        chunk = self.body[self.position : self.position + amount]
        self.position += len(chunk)
        return chunk


class FakeResponse:
    def __init__(self, status_code=200, body="", content_type="text/plain"):
        self.status_code = status_code
        self.raw = FakeRaw(body.encode("utf-8"))
        self.headers = {"content-type": content_type}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        self.closed = True


class ServiceHealthMonitorTests(unittest.TestCase):
    def setUp(self):
        self.monitor = ServiceHealthMonitor(cache_ttl_seconds=0)

    @patch("utils.service_health._request_health_http")
    def test_nzbdav_plain_healthy_response(self, request):
        request.return_value = FakeResponse(body="Healthy")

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

    @patch("utils.service_health._request_health_http")
    def test_concurrent_checks_share_one_inflight_probe(self, request):
        started = threading.Event()
        release_probe = threading.Event()
        request.return_value = FakeResponse(body="Healthy")

        def blocked_request(*_args, **_kwargs):
            started.set()
            release_probe.wait(timeout=3)
            return FakeResponse(body="Healthy")

        request.side_effect = blocked_request

        with ThreadPoolExecutor(max_workers=8) as executor:
            try:
                first = executor.submit(
                    self.monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(started.wait(timeout=2))
                flight = next(iter(self.monitor._inflight.values()))
                waiters_ready = threading.Event()
                waiter_count = 0
                waiter_lock = threading.Lock()
                original_wait = flight.event.wait

                def tracked_wait(timeout=None):
                    nonlocal waiter_count
                    with waiter_lock:
                        waiter_count += 1
                        if waiter_count == 7:
                            waiters_ready.set()
                    return original_wait(timeout)

                flight.event.wait = tracked_wait
                remaining = [
                    executor.submit(
                        self.monitor.check,
                        "infinidysk",
                        "InfiniDysk",
                        {"backend_port": 8080},
                        123,
                    )
                    for _ in range(7)
                ]
                self.assertTrue(waiters_ready.wait(timeout=2))
                self.assertEqual(request.call_count, 1)
                release_probe.set()
                results = [first.result(timeout=2)] + [
                    future.result(timeout=2) for future in remaining
                ]
            finally:
                release_probe.set()

        self.assertEqual(request.call_count, 1)
        self.assertEqual([result["status"] for result in results], ["healthy"] * 8)

    @patch("utils.service_health._request_health_http")
    def test_forced_check_claims_fresh_flight_and_coalesces_later_callers(
        self, request
    ):
        old_started = threading.Event()
        fresh_started = threading.Event()
        release_old = threading.Event()
        release_fresh = threading.Event()
        calls = []

        def blocked_request(*_args, **_kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                old_started.set()
                release_old.wait(timeout=3)
                return FakeResponse(body="Healthy")
            fresh_started.set()
            release_fresh.wait(timeout=3)
            return FakeResponse(body="Warning")

        request.side_effect = blocked_request
        config = {"backend_port": 8080}
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10)
        with ThreadPoolExecutor(max_workers=3) as executor:
            try:
                old = executor.submit(
                    monitor.check, "infinidysk", "InfiniDysk", config, 123
                )
                self.assertTrue(old_started.wait(timeout=2))
                fresh = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    config,
                    123,
                    force=True,
                )
                self.assertTrue(fresh_started.wait(timeout=2))
                fresh_flight = next(iter(monitor._inflight.values()))
                joined_waiting = threading.Event()
                original_wait = fresh_flight.event.wait

                def track_joiner(timeout=None):
                    joined_waiting.set()
                    return original_wait(timeout)

                fresh_flight.event.wait = track_joiner
                joined = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    config,
                    123,
                )
                self.assertTrue(joined_waiting.wait(timeout=2))
                release_fresh.set()
                self.assertEqual(fresh.result(timeout=2)["status"], "degraded")
                self.assertEqual(joined.result(timeout=2)["status"], "degraded")
                release_old.set()
                self.assertEqual(old.result(timeout=2)["status"], "healthy")
                self.assertEqual(
                    monitor.check("infinidysk", "InfiniDysk", config, 123)["status"],
                    "degraded",
                )
            finally:
                release_old.set()
                release_fresh.set()

        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health._request_health_http")
    def test_failed_probe_is_shared_but_next_check_retries(self, request):
        class ProbeFailure(probe_requests.RequestException):
            pass

        started = threading.Event()
        release_probe = threading.Event()

        def failed_request(*_args, **_kwargs):
            started.set()
            release_probe.wait(timeout=3)
            raise ProbeFailure("fixture failure")

        request.side_effect = failed_request

        with ThreadPoolExecutor(max_workers=8) as executor:
            try:
                first = executor.submit(
                    self.monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(started.wait(timeout=2))
                flight = next(iter(self.monitor._inflight.values()))
                waiters_ready = threading.Event()
                waiter_count = 0
                waiter_lock = threading.Lock()
                original_wait = flight.event.wait

                def tracked_wait(timeout=None):
                    nonlocal waiter_count
                    with waiter_lock:
                        waiter_count += 1
                        if waiter_count == 7:
                            waiters_ready.set()
                    return original_wait(timeout)

                flight.event.wait = tracked_wait
                remaining = [
                    executor.submit(
                        self.monitor.check,
                        "infinidysk",
                        "InfiniDysk",
                        {"backend_port": 8080},
                        123,
                    )
                    for _ in range(7)
                ]
                self.assertTrue(waiters_ready.wait(timeout=2))
                self.assertEqual(request.call_count, 1)
                release_probe.set()
                results = [first.result(timeout=2)] + [
                    future.result(timeout=2) for future in remaining
                ]
            finally:
                release_probe.set()

        self.assertEqual(request.call_count, 1)
        self.assertEqual([result["status"] for result in results], ["unhealthy"] * 8)

        request.side_effect = None
        request.return_value = FakeResponse(body="Healthy")
        retry = self.monitor.check(
            "infinidysk", "InfiniDysk", {"backend_port": 8080}, 123
        )
        self.assertEqual(retry["status"], "healthy")
        self.assertEqual(request.call_count, 2)

    def test_raised_probe_exception_is_shared_and_next_check_retries(self):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10)
        started = threading.Event()
        release_probe = threading.Event()

        def raise_after_release(*_args, **_kwargs):
            started.set()
            release_probe.wait(timeout=3)
            raise RuntimeError("fixture probe failure")

        with patch.object(
            monitor, "_probe_http", side_effect=raise_after_release
        ) as probe:
            with ThreadPoolExecutor(max_workers=8) as executor:
                try:
                    first = executor.submit(
                        monitor.check,
                        "infinidysk",
                        "InfiniDysk",
                        {"backend_port": 8080},
                        123,
                    )
                    self.assertTrue(started.wait(timeout=2))
                    flight = next(iter(monitor._inflight.values()))
                    waiters_ready = threading.Event()
                    waiter_count = 0
                    waiter_lock = threading.Lock()
                    original_wait = flight.event.wait

                    def tracked_wait(timeout=None):
                        nonlocal waiter_count
                        with waiter_lock:
                            waiter_count += 1
                            if waiter_count == 7:
                                waiters_ready.set()
                        return original_wait(timeout)

                    flight.event.wait = tracked_wait
                    remaining = [
                        executor.submit(
                            monitor.check,
                            "infinidysk",
                            "InfiniDysk",
                            {"backend_port": 8080},
                            123,
                        )
                        for _ in range(7)
                    ]
                    self.assertTrue(waiters_ready.wait(timeout=2))
                    self.assertEqual(probe.call_count, 1)
                    release_probe.set()
                    for future in [first, *remaining]:
                        with self.assertRaises(RuntimeError):
                            future.result(timeout=2)
                finally:
                    release_probe.set()

            self.assertEqual(probe.call_count, 1)
            probe.side_effect = None
            probe.return_value = {
                "status": "healthy",
                "healthy": True,
                "reason": None,
                "details": {},
            }
            retry = monitor.check(
                "infinidysk", "InfiniDysk", {"backend_port": 8080}, 123
            )

        self.assertEqual(retry["status"], "healthy")
        self.assertEqual(probe.call_count, 2)

    def test_waiter_has_bounded_wait_when_owner_probe_stalls(self):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10, timeout_seconds=0.25)
        started = threading.Event()
        release_probe = threading.Event()

        def stalled_probe(*_args, **_kwargs):
            started.set()
            release_probe.wait(timeout=3)
            return {
                "status": "healthy",
                "healthy": True,
                "reason": None,
                "details": {},
            }

        with patch.object(monitor, "_probe_http", side_effect=stalled_probe):
            with ThreadPoolExecutor(max_workers=2) as executor:
                owner = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                try:
                    self.assertTrue(started.wait(timeout=2))
                    waiter = executor.submit(
                        monitor.check,
                        "infinidysk",
                        "InfiniDysk",
                        {"backend_port": 8080},
                        123,
                    )
                    result = waiter.result(timeout=2)
                    self.assertEqual(result["status"], "starting")
                    self.assertTrue(result["healthy"])
                    self.assertTrue(result["details"]["pending"])
                finally:
                    release_probe.set()
                self.assertEqual(owner.result(timeout=2)["status"], "healthy")

    @patch("utils.service_health._request_health_http")
    def test_forced_probe_does_not_join_another_forced_flight(self, request):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10, timeout_seconds=0.25)
        first_started = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()

        def blocked_request(*_args, **_kwargs):
            if request.call_count == 1:
                first_started.set()
                release_first.wait(timeout=3)
                return FakeResponse(body="Healthy")
            second_started.set()
            release_second.wait(timeout=3)
            return FakeResponse(body="Warning")

        request.side_effect = blocked_request
        with ThreadPoolExecutor(max_workers=2) as executor:
            try:
                first = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                    force=True,
                )
                self.assertTrue(first_started.wait(timeout=2))
                second = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                    force=True,
                )
                self.assertTrue(second_started.wait(timeout=2))
                self.assertEqual(request.call_count, 2)
                release_second.set()
                self.assertEqual(second.result(timeout=2)["status"], "degraded")
                release_first.set()
                self.assertEqual(first.result(timeout=2)["status"], "healthy")
                cached = monitor.check(
                    "infinidysk", "InfiniDysk", {"backend_port": 8080}, 123
                )
                self.assertEqual(cached["status"], "degraded")
            finally:
                release_first.set()
                release_second.set()

        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health._request_health_http")
    def test_failed_old_probe_cannot_remove_replacement_flight(self, request):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10)
        old_started = threading.Event()
        replacement_started = threading.Event()
        release_old_probe = threading.Event()
        release_replacement = threading.Event()
        calls = []

        def blocked_request(*_args, **_kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                old_started.set()
                release_old_probe.wait()
                raise RuntimeError("old probe failed")
            replacement_started.set()
            release_replacement.wait()
            return FakeResponse(body="Warning")

        request.side_effect = blocked_request
        with ThreadPoolExecutor(max_workers=3) as executor:
            try:
                old_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(old_started.wait(timeout=2))
                monitor.invalidate(["InfiniDysk"])
                replacement = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(replacement_started.wait(timeout=2))
                self.assertEqual(request.call_count, 2)

                release_old_probe.set()
                with self.assertRaises(RuntimeError):
                    old_probe.result(timeout=2)

                replacement_flight = next(iter(monitor._inflight.values()))
                third_ready = threading.Event()
                original_wait = replacement_flight.event.wait

                def track_third_wait(timeout=None):
                    third_ready.set()
                    return original_wait(timeout)

                replacement_flight.event.wait = track_third_wait
                third = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(third_ready.wait(timeout=2))
                self.assertEqual(request.call_count, 2)
                release_replacement.set()
                self.assertEqual(replacement.result(timeout=2)["status"], "degraded")
                self.assertEqual(third.result(timeout=2)["status"], "degraded")
            finally:
                release_old_probe.set()
                release_replacement.set()

        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health._request_health_http")
    def test_global_invalidation_replaces_probe_and_blocks_old_cache_write(
        self, request
    ):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10)
        old_started = threading.Event()
        replacement_started = threading.Event()
        release_old_probe = threading.Event()
        release_replacement = threading.Event()
        calls = []

        def blocked_request(*_args, **_kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                old_started.set()
                release_old_probe.wait()
                return FakeResponse(body="Healthy")
            replacement_started.set()
            release_replacement.wait()
            return FakeResponse(body="Warning")

        request.side_effect = blocked_request
        with ThreadPoolExecutor(max_workers=3) as executor:
            try:
                old_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(old_started.wait(timeout=2))
                monitor.invalidate()
                replacement = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(replacement_started.wait(timeout=2))
                self.assertEqual(request.call_count, 2)

                replacement_flight = next(iter(monitor._inflight.values()))
                third_ready = threading.Event()
                original_wait = replacement_flight.event.wait

                def track_third_wait(timeout=None):
                    third_ready.set()
                    return original_wait(timeout)

                replacement_flight.event.wait = track_third_wait
                joined = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(third_ready.wait(timeout=2))
                self.assertEqual(request.call_count, 2)
                release_replacement.set()
                self.assertEqual(replacement.result(timeout=2)["status"], "degraded")
                self.assertEqual(joined.result(timeout=2)["status"], "degraded")
                release_old_probe.set()
                self.assertEqual(old_probe.result(timeout=2)["status"], "healthy")
                cached = monitor.check(
                    "infinidysk", "InfiniDysk", {"backend_port": 8080}, 123
                )
                self.assertEqual(cached["status"], "degraded")
            finally:
                release_old_probe.set()
                release_replacement.set()

        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health._request_health_http")
    def test_unrelated_targeted_invalidation_preserves_inflight_probe(self, request):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=0)
        started = threading.Event()
        release_probe = threading.Event()

        def blocked_request(*_args, **_kwargs):
            started.set()
            release_probe.wait(timeout=3)
            return FakeResponse(body="Healthy")

        request.side_effect = blocked_request

        with ThreadPoolExecutor(max_workers=8) as executor:
            try:
                first = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(started.wait(timeout=2))
                monitor.invalidate(["Silo"])
                flight = next(iter(monitor._inflight.values()))
                waiters_ready = threading.Event()
                waiter_count = 0
                waiter_lock = threading.Lock()
                original_wait = flight.event.wait

                def tracked_wait(timeout=None):
                    nonlocal waiter_count
                    with waiter_lock:
                        waiter_count += 1
                        if waiter_count == 7:
                            waiters_ready.set()
                    return original_wait(timeout)

                flight.event.wait = tracked_wait
                remaining = [
                    executor.submit(
                        monitor.check,
                        "infinidysk",
                        "InfiniDysk",
                        {"backend_port": 8080},
                        123,
                    )
                    for _ in range(7)
                ]
                self.assertTrue(waiters_ready.wait(timeout=2))
                self.assertEqual(request.call_count, 1)
                release_probe.set()
                results = [first.result(timeout=2)] + [
                    future.result(timeout=2) for future in remaining
                ]
            finally:
                release_probe.set()

        self.assertEqual(request.call_count, 1)
        self.assertEqual([result["status"] for result in results], ["healthy"] * 8)

    @patch("utils.service_health._request_health_http")
    def test_invalidate_starts_a_new_probe_while_old_probe_finishes(self, request):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10)
        old_started = threading.Event()
        replacement_started = threading.Event()
        release_old_probe = threading.Event()
        release_replacement = threading.Event()
        calls = []

        def blocked_request(*_args, **_kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                old_started.set()
                release_old_probe.wait()
                return FakeResponse(body="Healthy")
            replacement_started.set()
            release_replacement.wait()
            return FakeResponse(body="Warning")

        request.side_effect = blocked_request
        with ThreadPoolExecutor(max_workers=3) as executor:
            try:
                old_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(old_started.wait(timeout=2))
                monitor.invalidate(["InfiniDysk"])
                new_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(replacement_started.wait(timeout=2))
                self.assertEqual(request.call_count, 2)

                release_old_probe.set()
                self.assertEqual(old_probe.result(timeout=2)["status"], "healthy")

                replacement_flight = next(iter(monitor._inflight.values()))
                third_ready = threading.Event()
                original_wait = replacement_flight.event.wait

                def track_third_wait(timeout=None):
                    third_ready.set()
                    return original_wait(timeout)

                replacement_flight.event.wait = track_third_wait
                third_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(third_ready.wait(timeout=2))
                self.assertEqual(request.call_count, 2)
                release_replacement.set()
                self.assertEqual(new_probe.result(timeout=2)["status"], "degraded")
                self.assertEqual(third_probe.result(timeout=2)["status"], "degraded")

                cached = monitor.check(
                    "infinidysk", "InfiniDysk", {"backend_port": 8080}, 123
                )
                self.assertEqual(cached["status"], "degraded")
            finally:
                release_old_probe.set()
                release_replacement.set()

        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health._request_health_http")
    def test_force_check_starts_a_new_probe_while_old_probe_finishes(self, request):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=10)
        old_started = threading.Event()
        replacement_started = threading.Event()
        release_old_probe = threading.Event()
        release_replacement = threading.Event()
        calls = []

        def blocked_request(*_args, **_kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                old_started.set()
                release_old_probe.wait()
                return FakeResponse(body="Healthy")
            replacement_started.set()
            release_replacement.wait()
            return FakeResponse(body="Warning")

        request.side_effect = blocked_request
        with ThreadPoolExecutor(max_workers=2) as executor:
            try:
                old_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                )
                self.assertTrue(old_started.wait(timeout=2))
                new_probe = executor.submit(
                    monitor.check,
                    "infinidysk",
                    "InfiniDysk",
                    {"backend_port": 8080},
                    123,
                    force=True,
                )
                self.assertTrue(replacement_started.wait(timeout=2))
                self.assertEqual(request.call_count, 2)
                release_replacement.set()
                self.assertEqual(new_probe.result(timeout=2)["status"], "degraded")
                release_old_probe.set()
                self.assertEqual(old_probe.result(timeout=2)["status"], "healthy")
                cached = monitor.check(
                    "infinidysk", "InfiniDysk", {"backend_port": 8080}, 123
                )
                self.assertEqual(cached["status"], "degraded")
            finally:
                release_old_probe.set()
                release_replacement.set()

        self.assertEqual(request.call_count, 2)

    @patch("utils.service_health._request_health_http")
    def test_emby_native_ping_identity_is_healthy(self, request):
        for body in ("Emby Server", "\r\nEmby Server\r\n", "emby SERVER"):
            with self.subTest(body=body):
                request.reset_mock()
                request.return_value = FakeResponse(body=body)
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
                    "http://127.0.0.1:8096/emby/System/Ping",
                    auth=None,
                    allow_redirects=False,
                    stream=True,
                    timeout=(1.25, 2.5),
                )

    @patch("utils.service_health._request_health_http")
    def test_emby_identity_requires_whole_raw_response(self, request):
        for body, content_type in (
            ("Emby Server failed", "text/plain"),
            ("Not Emby Server", "text/plain"),
            ("<html><body>Emby Server</body></html>", "text/html"),
            ('"Emby Server"', "application/json"),
            (json.dumps({"status": "Emby Server"}), "application/json"),
        ):
            with self.subTest(body=body):
                request.return_value = FakeResponse(
                    body=body, content_type=content_type
                )
                result = self.monitor.check("emby", "Emby", {"port": 8096})
                self.assertEqual(result["status"], "degraded")
                self.assertTrue(result["healthy"])
                self.assertIsNotNone(result["reason"])
                self.assertIn("reported_status", result["details"])

    @patch("utils.service_health._request_health_http")
    def test_emby_identity_cannot_override_http_failure_or_redirect_status(
        self, request
    ):
        for code in (302, 401, 403, 404, 405, 429, 500, 503):
            with self.subTest(code=code):
                request.return_value = FakeResponse(
                    status_code=code, body="Emby Server"
                )
                result = self.monitor.check("emby", "Emby", {"port": 8096})
                self.assertEqual(
                    result["status"], "degraded" if code < 500 else "unhealthy"
                )
                self.assertEqual(result["healthy"], code < 500)
                self.assertIsNotNone(result["reason"])
                self.assertEqual(result["details"]["http_status"], code)
                self.assertEqual(result["details"]["supported"], code != 404)

    @patch("utils.service_health._request_health_http")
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
                request.return_value = FakeResponse(
                    body=body, content_type=content_type
                )
                result = self.monitor.check("emby", "Emby", {"port": 8096})
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["healthy"], expected != "unhealthy")
                self.assertIsNotNone(result["reason"])
                if "components" in body:
                    self.assertEqual(
                        result["details"]["components"],
                        [{"name": "database", "status": "unhealthy"}],
                    )

    @patch("utils.service_health._request_health_http")
    def test_emby_identity_is_not_a_generic_healthy_state(self, request):
        for key, config in (
            ("jellyfin", {"port": 8096}),
            ("infinidysk", {"backend_port": 8080}),
        ):
            with self.subTest(key=key):
                request.return_value = FakeResponse(body="Emby Server")
                result = self.monitor.check(key, "Emby", config)
                self.assertEqual(result["status"], "degraded")
                self.assertEqual(result["details"]["reported_status"], "Emby Server")
        request.return_value = FakeResponse(body="Healthy")
        result = self.monitor.check("jellyfin", "Jellyfin", {"port": 8096})
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["details"]["endpoint"], "/health")

    @patch("utils.service_health._request_health_http")
    def test_emby_timeout_remains_unhealthy(self, request):
        # Full discovery uses a minimal requests stub. Model a timeout through
        # the same RequestException interface caught by the monitor.
        class Timeout(probe_requests.RequestException):
            pass

        request.side_effect = Timeout("fixture timeout")
        result = self.monitor.check("emby", "Emby", {"port": 8096})
        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])
        self.assertEqual(result["details"]["error_type"], "Timeout")
        self.assertIn("did not respond", result["reason"])

    @patch("utils.service_health._request_health_http")
    def test_emby_identity_does_not_bypass_response_size_limit(self, request):
        request.return_value = FakeResponse(
            body="Emby Server" + " " * MAX_RESPONSE_BYTES
        )
        result = self.monitor.check("emby", "Emby", {"port": 8096})
        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["details"]["response_truncated"])
        self.assertIn("safe size limit", result["reason"])

    @patch("utils.service_health._request_health_http")
    def test_trickling_response_cannot_exceed_total_probe_deadline(self, request):
        class TricklingRaw:
            def __init__(self):
                self.read_count = 0

            def read(self, _amount, decode_content=True):
                self.read_count += 1
                time.sleep(0.005)
                return b"x"

        class TricklingResponse(FakeResponse):
            def __init__(self):
                super().__init__(body="")
                self.raw = TricklingRaw()

        response = TricklingResponse()
        request.return_value = response
        monitor = ServiceHealthMonitor(timeout_seconds=0.025)

        result = monitor.check("emby", "Emby", {"port": 8096})

        self.assertEqual(result["status"], "unhealthy", result)
        self.assertEqual(result["details"]["error_type"], "_ProbeDeadlineExceeded")
        self.assertIn("time limit", result["reason"])
        self.assertGreater(response.raw.read_count, 0)

    @patch("utils.service_health._request_health_http")
    def test_blocked_body_read_uses_only_remaining_deadline(self, request):
        class TimeoutSocket:
            def __init__(self):
                self.timeout = 10
                self.read_timeout = None

            def gettimeout(self):
                return self.timeout

            def settimeout(self, timeout):
                self.timeout = timeout
                self.read_timeout = timeout

        class BlockingRaw:
            def __init__(self):
                self._connection = type("Connection", (), {"sock": TimeoutSocket()})()

            def read(self, _amount, decode_content=True):
                timeout = self._connection.sock.timeout
                time.sleep(timeout + 0.02)
                raise probe_requests.Timeout("read exceeded remaining budget")

        class BlockingResponse(FakeResponse):
            def __init__(self):
                super().__init__(body="")
                self.raw = BlockingRaw()

        response = BlockingResponse()
        request.return_value = response
        monitor = ServiceHealthMonitor(timeout_seconds=0.25)
        started = time.monotonic()

        result = monitor.check("emby", "Emby", {"port": 8096})

        elapsed = time.monotonic() - started
        self.assertEqual("unhealthy", result["status"])
        self.assertEqual("_ProbeDeadlineExceeded", result["details"]["error_type"])
        self.assertGreater(response.raw._connection.sock.read_timeout, 0)
        self.assertLess(elapsed, 0.4)
        self.assertEqual(10, response.raw._connection.sock.timeout)

    def test_chunk_framing_trickle_cannot_exceed_total_probe_deadline(self):
        class TricklingChunkHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.flush()
                chunk_header = b"0" * 130 + b"5\r\n"
                try:
                    for byte in chunk_header:
                        self.wfile.write(bytes((byte,)))
                        self.wfile.flush()
                        time.sleep(0.003)
                    self.wfile.write(b"hello\r\n0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    # The deadline watchdog closes a response whose framing
                    # bytes keep arriving beyond the caller's total budget.
                    pass

            def log_message(self, _format, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), TricklingChunkHandler)
        server.daemon_threads = True
        server.block_on_close = False
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        monitor = ServiceHealthMonitor(timeout_seconds=0.25)
        started = time.monotonic()
        try:
            result = monitor.check(
                "mediastorm",
                "MediaStorm",
                {"port": server.server_address[1]},
            )
            elapsed = time.monotonic() - started
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=1)

        self.assertEqual(result["status"], "unhealthy", result)
        self.assertEqual(result["details"]["error_type"], "_ProbeDeadlineExceeded")
        self.assertLess(elapsed, 0.35)

    @patch("utils.service_health._request_health_http")
    def test_mediastorm_uses_application_health_endpoint(self, request):
        request.return_value = FakeResponse(body="OK")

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
        _, url = request.call_args.args
        self.assertEqual(url, "http://127.0.0.1:7777/health")

    @patch("utils.service_health._request_health_http")
    def test_aiostreams_uses_database_aware_health_endpoint(self, request):
        request.return_value = FakeResponse(
            body=json.dumps({"success": True}),
            content_type="application/json",
        )

        result = self.monitor.check(
            "aiostreams", "AIOStreams", {"port": 3006}, process_identity=123
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertEqual(result["details"]["endpoint"], "/api/v1/health")
        _, url = request.call_args.args
        self.assertEqual(url, "http://127.0.0.1:3006/api/v1/health")

    @patch("utils.service_health._request_health_http")
    def test_aiostreams_unexpected_health_payload_is_degraded(self, request):
        request.return_value = FakeResponse(
            body=json.dumps({"status": "ok"}),
            content_type="application/json",
        )

        result = self.monitor.check("aiostreams", "AIOStreams", {"port": 3006})

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["details"]["validation"], "missing success")

    @patch("utils.service_health._request_health_http")
    def test_nzbdav_migration_response_is_starting_not_unhealthy(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_structured_degraded_health_preserves_component_statuses(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_unhealthy_application_response_is_restart_worthy(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_unknown_reported_state_is_visible_as_degraded(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_missing_optional_endpoint_degrades_without_triggering_restart(
        self, request
    ):
        request.return_value = FakeResponse(status_code=404, body="Not Found")

        result = self.monitor.check(
            "jellyfin",
            "Jellyfin Media Server",
            {"port": 8096},
        )

        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["healthy"])
        self.assertFalse(result["details"]["supported"])

    @patch("utils.service_health._request_health_http")
    def test_plex_identity_xml_marker_is_healthy(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_plex_identity_without_marker_remains_degraded(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_pgadmin_ping_response_is_healthy(self, request):
        request.return_value = FakeResponse(body="PING")

        result = self.monitor.check(
            "pgadmin",
            "pgAdmin4",
            {"port": 5050},
        )

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertIsNone(result["reason"])
        self.assertEqual(result["details"]["reported_status"], "PING")

    @patch("utils.service_health._request_health_http")
    def test_navidrome_ping_endpoint_is_healthy(self, request):
        request.return_value = FakeResponse(body=".")

        result = self.monitor.check("navidrome", "Navidrome", {"port": 4533})

        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["details"]["endpoint"], "/ping")
        self.assertEqual(request.call_args.args[1], "http://127.0.0.1:4533/ping")
        request.return_value = FakeResponse(body="pong")
        self.assertEqual(
            self.monitor.check(
                "navidrome", "Navidrome", {"port": 4533}, process_identity=2
            )["status"],
            "healthy",
        )

    @patch("utils.service_health._request_health_http")
    def test_rclone_uses_local_rc_endpoint_and_post(self, request):
        request.return_value = FakeResponse(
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
        _, url = request.call_args.args
        self.assertEqual(url, "http://127.0.0.1:5572/core/version")
        self.assertEqual(request.call_args.args[0], "POST")

    @patch("utils.service_health._request_health_http")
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

    @patch("utils.service_health._request_health_http")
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

    @patch("utils.service_health._request_health_http")
    def test_rclone_explicitly_enabled_rc_uses_application_probe(self, request):
        request.return_value = FakeResponse(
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

    @patch("utils.service_health._request_health_http")
    def test_probe_results_are_cached_per_process_identity(self, request):
        request.return_value = FakeResponse(body="Healthy")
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


class CliDebridReadinessTests(unittest.TestCase):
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

    @patch("utils.service_health._request_health_http")
    def test_cli_debrid_login_page_confirms_local_app_readiness(self, request):
        request.return_value = FakeResponse(
            body="<!doctype html><html><title>CLI Debrid login</title></html>",
            content_type="text/html",
        )
        result = self.monitor.check("cli_debrid", "CLI Debrid", self.config)
        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        self.assertEqual(result["details"]["endpoint"], "/auth/login")
        request.assert_called_once_with(
            "GET",
            "http://127.0.0.1:5017/auth/login",
            auth=None,
            allow_redirects=False,
            stream=True,
            timeout=(1.25, 2.5),
        )

    @patch("utils.service_health._request_health_http")
    def test_cli_debrid_accepts_headers_within_previous_timeout(self, request):
        clock = [0.0]

        def delayed_headers(*_args, **kwargs):
            self.assertEqual(kwargs["timeout"], (1.25, 2.5))
            clock[0] = 1.5
            return FakeResponse(
                body="<!doctype html><html><title>CLI Debrid login</title></html>",
                content_type="text/html",
            )

        request.side_effect = delayed_headers
        with patch("utils.service_health.time.monotonic", side_effect=lambda: clock[0]):
            result = self.monitor.check("cli_debrid", "CLI Debrid", self.config)

        self.assertEqual(result["status"], "healthy")
        self.assertTrue(result["healthy"])
        request.assert_called_once()

    @patch("utils.service_health._request_health_http")
    def test_cli_debrid_rejects_headers_arriving_after_total_deadline(self, request):
        clock = [0.0]

        def late_headers(*_args, **kwargs):
            self.assertEqual(kwargs["timeout"], (1.25, 2.5))
            clock[0] = 2.6
            return FakeResponse(
                body="<!doctype html><html><title>CLI Debrid login</title></html>",
                content_type="text/html",
            )

        request.side_effect = late_headers
        with patch("utils.service_health.time.monotonic", side_effect=lambda: clock[0]):
            result = self.monitor.check("cli_debrid", "CLI Debrid", self.config)

        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])
        self.assertIn("time limit", result["reason"])
        request.assert_called_once()

    @patch(
        "utils.service_health.threading.Timer.start",
        side_effect=RuntimeError("thread limit"),
    )
    def test_header_watchdog_start_failure_is_unhealthy(self, _timer_start):
        monitor = ServiceHealthMonitor(timeout_seconds=0.25)

        result = monitor._probe_http(
            "Example",
            {"name": "health", "method": "GET", "port": 1, "path": "/health"},
        )

        self.assertEqual("unhealthy", result["status"])
        self.assertFalse(result["healthy"])

    @patch(
        "utils.service_health.threading.Timer.start",
        side_effect=RuntimeError("thread limit"),
    )
    @patch("utils.service_health._request_health_http")
    def test_body_watchdog_start_failure_is_unhealthy(self, request, _timer_start):
        response = FakeResponse(status_code=503, body="not ready")
        request.return_value = response

        result = self.monitor.check("emby", "Emby", {"port": 8096})

        self.assertEqual("unhealthy", result["status"])
        self.assertFalse(result["healthy"])
        self.assertEqual("_ProbeDeadlineExceeded", result["details"]["error_type"])
        self.assertIn("time limit", result["reason"])
        self.assertTrue(response.closed)

    def test_http_header_trickle_is_interrupted_at_absolute_deadline(self):
        monitor = ServiceHealthMonitor(cache_ttl_seconds=0, timeout_seconds=0.35)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(2)
        port = listener.getsockname()[1]
        peer_finished = threading.Event()

        def trickle_headers():
            try:
                connection, _address = listener.accept()
                with connection:
                    connection.settimeout(1)
                    request = bytearray()
                    while b"\r\n\r\n" not in request:
                        chunk = connection.recv(4096)
                        if not chunk:
                            return
                        request.extend(chunk)
                    connection.sendall(b"HTTP/1.1 200 OK\r\n")
                    connection.sendall(b"Content-Type: text/plain\r\n")
                    connection.sendall(b"X-Health: ")
                    for _ in range(30):
                        connection.sendall(b"x")
                        time.sleep(0.03)
            except OSError:
                pass
            finally:
                peer_finished.set()
                listener.close()

        peer = threading.Thread(target=trickle_headers, daemon=True)
        peer.start()
        started = time.monotonic()
        result = monitor._probe_http(
            "Example",
            {
                "method": "GET",
                "port": port,
                "path": "/health",
                "name": "Example health",
            },
        )
        elapsed = time.monotonic() - started
        peer.join(timeout=1)

        self.assertEqual(result["status"], "unhealthy")
        self.assertIn("time limit", result["reason"])
        self.assertTrue(peer_finished.is_set())
        self.assertLess(elapsed, 0.8)

    @patch("utils.service_health._request_health_http")
    def test_cli_debrid_parent_alive_without_http_app_is_unhealthy(self, request):
        request.side_effect = probe_requests.RequestException("connection refused")
        result = self.monitor.check(
            "cli_debrid", "CLI Debrid", self.config, process_identity=123
        )
        self.assertEqual(result["status"], "unhealthy")
        self.assertFalse(result["healthy"])
        self.assertIn("did not respond", result["reason"])
        self.assertEqual(result["details"]["endpoint"], "/auth/login")

    @patch("utils.service_health._request_health_http")
    def test_cli_debrid_login_redirects_and_auth_policy_degrade_without_login_or_restart(
        self, request
    ):
        for code in (302, 401, 403):
            with self.subTest(code=code):
                request.return_value = FakeResponse(status_code=code, body="Login")
                result = self.monitor.check("cli_debrid", "CLI Debrid", self.config)
                self.assertEqual(result["status"], "degraded")
                self.assertTrue(result["healthy"])
                self.assertEqual(result["details"]["http_status"], code)
                self.assertIsNone(request.call_args.kwargs["auth"])
                self.assertFalse(request.call_args.kwargs["allow_redirects"])

    @patch("utils.service_health._request_health_http")
    def test_custom_cli_debrid_commands_and_forks_keep_pid_only_health(self, request):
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

    @patch("utils.service_health._request_health_http")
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
