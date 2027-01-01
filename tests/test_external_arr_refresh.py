import fcntl
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock
from unittest.mock import patch
from uuid import uuid4

from tests.test_arrangement_http import Response
from utils import arrangement_http as http
from utils import external_arr_refresh as refresh
from utils import external_connection_policy as policy
from utils.external_credentials import (
    AccessDenied,
    CredentialError,
    CredentialStore,
    ExternalAccess,
)
from utils.external_registry import ExternalRegistry, RegistryUnavailable


def reply(data, code=200):
    return http.ApiResponse(code, json.dumps(data).encode())


class ArrRefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for directory in ("registry", "credentials"):
            (self.root / directory).mkdir(mode=0o700)
        self.permissions = self.root / "access.json"
        self.grant()
        self.enterContext(patch.object(policy, "ROOT", self.root))
        self.mount = self.enterContext(patch.object(policy, "check_storage"))
        self.access = ExternalAccess(True, True, inspect=True)
        self.manager = replace(self.access, manage=True)
        self.registry = ExternalRegistry(self.root / "registry")
        self.keys = CredentialStore(self.root / "credentials")
        self.now = 100
        self.source = refresh._Source(clock=lambda: self.now)
        self.enterContext(patch.object(refresh, "_controller", self.source))
        self.identity = {"appName": "Radarr", "version": "6.2.3"}
        self.calls = []
        self.client = self.enterContext(patch.object(refresh, "ApiClient"))
        self.client.return_value.get.side_effect = self.respond
        self.addCleanup(self.drain)

    def grant(self, *, inspect=True):
        self.permissions.write_text(
            json.dumps(
                {
                    "version": 1,
                    "inspect": ["local:reader"] if inspect else [],
                    "manage": ["local:manager"],
                }
            )
        )
        self.permissions.chmod(0o600)

    def enroll(self, path="movies", family="radarr"):
        return self.registry.register(
            family,
            "Shared label",
            "https://media.example.org/" + path,
            allow_private=True,
            on_register=lambda row: self.keys.create(
                self.manager, row.id, row.revision, "private-marker-" + path
            ),
        )

    @staticmethod
    def read():
        return refresh.observations(
            ExternalAccess(True, True, inspect=True), "local:reader"
        )

    def drain(self):
        with self.source._lock:
            workers = list(self.source._workers)
        for worker in workers:
            worker.join(10)
            self.assertFalse(worker.is_alive())
        self.assertFalse(self.source._running)
        self.assertFalse(self.source._waiting)

    def respond(self, path, **limits):
        self.calls.append(path)
        return reply(self.identity if path.endswith("/status") else [])

    def test_legacy_labels_are_projected_without_changing_identity_or_freshness(self):
        row = self.registry.register(
            "radarr",
            "api_key=unrelated-marker",
            "https://media.example.org",
            on_register=lambda r: self.keys.create(
                self.manager, r.id, r.revision, "fixture-key"
            ),
        )
        for expected in ("unknown", "connected", "unavailable"):
            (obs,) = self.read()
            self.assertEqual((obs.id, obs.revision), (row.id, row.revision))
            self.assertEqual(obs.label, f"External service {row.id[:8]}")
            self.assertEqual(obs.result.status, expected)
            self.drain()
            if expected == "connected":
                self.keys.revoke(self.manager, row.id, row.revision)
        self.assertEqual(self.registry.list(), (row,))

    def test_authorization_precedes_storage_and_no_implicit_enrollment(self):
        with patch.object(refresh, "_controller", None):
            for access in (ExternalAccess(), replace(self.access, inspect=False)):
                with self.assertRaises(AccessDenied):
                    refresh.observations(access, "local:reader")
            self.assertIsNone(refresh._controller)
        self.mount.assert_not_called()
        with patch.object(self.registry.__class__, "list", side_effect=AssertionError):
            with self.assertRaises(AccessDenied):
                refresh.observations(self.access, "local:unapproved")
        self.assertEqual(self.read(), ())
        self.enroll("indexers", "prowlarr")
        self.assertEqual(self.read(), ())
        self.client.assert_not_called()
        self.enroll()
        (self.root / "registry" / "external-instances.json").write_text("{}")
        with self.assertRaises(RegistryUnavailable):
            self.read()
        self.client.assert_not_called()

    def test_pinned_requests_recheck_dns_and_never_forward_cookie_or_details(self):
        row = self.enroll()
        with (
            patch.object(refresh, "ApiClient", http.ApiClient),
            patch.object(http, "_resolve", return_value=["10.0.0.1"]) as dns,
            patch.object(http, "_PinnedHTTPS") as pinned,
        ):
            pinned.return_value.getresponse.side_effect = [
                Response(
                    200,
                    json.dumps(self.identity).encode(),
                    [("Set-Cookie", "a=marker")],
                ),
                Response(200, b'[{"type":"warning","message":"secret-marker"}]'),
            ]
            (cold,) = self.read()
            self.assertIsNone(cold.result.checked_at)
            self.assertEqual(cold.result.status, "unknown")
            self.drain()
            (active,) = self.read()
            self.assertEqual(dns.call_count, 2)
            requests = pinned.return_value.request.call_args_list
            self.assertEqual(
                [call.args[:2] for call in requests],
                [
                    ("GET", "/movies/api/v3/system/status"),
                    ("GET", "/movies/api/v3/health"),
                ],
            )
            for call in requests:
                self.assertNotIn("Cookie", call.kwargs["headers"])
                self.assertEqual(
                    call.kwargs["headers"]["X-Api-Key"], "private-marker-movies"
                )
        self.assertEqual((active.id, active.revision), (row.id, row.revision))
        self.assertEqual(active.result.status, "connected")
        self.assertEqual(active.result.version, "6.2.3")
        self.assertEqual(active.result.health.warnings, 1)
        self.assertRegex(active.result.checked_at, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        for marker in ("marker", "example.org"):
            self.assertNotIn(marker, repr((active, self.source._cache)))

    def test_diagnostic_budget_applies_after_ordering(self):
        records = [{"type": "warning"}] * 40 + [{"type": "Error"}] * 60
        exact = refresh._health(records)
        self.assertFalse(exact.truncated)
        limited = refresh._health([{"type": "notice"}, *records, {"type": "custom"}])
        self.assertTrue(limited.truncated)
        self.assertEqual(
            (limited.errors, limited.warnings, limited.notices, limited.other),
            (60, 40, 0, 0),
        )
        fresh = refresh._health([{"type": "Notice"}, {"type": "other"}])
        self.assertEqual((fresh.notices, fresh.other), (1, 1))
        self.assertFalse(fresh.truncated)
        for malformed in (None, {}, [{}], [False], [{"type": 123}]):
            self.assertIsNone(refresh._health(malformed))

    def test_outages_identity_mismatches_and_health_are_independent(self):
        self.enroll("shows", "sonarr")
        for results, expected in (
            ([reply({}, 403)], "unauthorized"),
            ([http.ApiError(status_code=401)], "unauthorized"),
            ([http.ApiError("private-marker")], "unreachable"),
            ([ValueError("private-marker")], "unreachable"),
            ([reply({}, 302)], "unreachable"),
            ([reply(self.identity)], "identity_mismatch"),
            (
                [reply(dict(appName="Sonarr", version="6.2.3 private-marker"))],
                "identity_mismatch",
            ),
            (
                [reply(dict(appName="Sonarr", version="4.0")), reply({}, 503)],
                "connected",
            ),
            ([reply(dict(appName="Sonarr", version="4.0")), reply([{}])], "connected"),
        ):
            with self.subTest(expected=expected):
                self.now += 60
                self.client.return_value.get.side_effect = results
                before = self.client.call_count
                self.read()
                self.drain()
                (actual,) = self.read()
                self.assertEqual(actual.freshness, "fresh")
                self.assertEqual(actual.result.status, expected)
                self.assertIsNone(actual.result.health)
                self.assertNotIn("private-marker", repr(actual))
                self.assertEqual(self.client.call_count - before, len(results))

    def test_stale_at_sixty_seconds_and_missing_credentials_invalidate_success(self):
        row = self.enroll()
        self.read()
        self.drain()
        self.now += 59
        self.assertEqual(self.read()[0].freshness, "fresh")
        self.assertEqual(len(self.calls), 2)
        self.now += 1
        (stale,) = self.read()
        self.assertEqual(stale.freshness, "stale")
        self.assertEqual(stale.result.status, "connected")
        self.drain()
        self.assertEqual(len(self.calls), 4)
        self.keys.revoke(self.manager, row.id, row.revision)
        (missing,) = self.read()
        self.assertEqual(missing.result.status, "unavailable")
        self.assertIsNone(missing.result.checked_at)
        self.assertFalse(self.source._cache)
        self.assertEqual(len(self.calls), 4)

    def test_busy_policy_keeps_stale_result_until_authorized_retry(self):
        row = self.enroll()
        self.read()
        self.drain()
        (original,) = self.read()
        self.now += 60
        entered, proceed = Event(), Event()
        refresh_job = self.source._refresh

        def delayed(job):
            entered.set()
            proceed.wait(5)
            refresh_job(job)

        with patch.object(self.source, "_refresh", side_effect=delayed):
            try:
                self.assertEqual(self.read()[0].freshness, "stale")
                self.assertTrue(entered.wait(5))
                with policy.policy_directory() as directory:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    proceed.set()
                    self.drain()
            finally:
                proceed.set()
        self.assertEqual(len(self.calls), 2)
        (retry,) = self.read()
        self.assertEqual(retry.freshness, "stale")
        self.assertEqual(retry.result, original.result)
        self.drain()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.read()[0].freshness, "fresh")
        self.keys.revoke(self.manager, row.id, row.revision)
        self.assertEqual(self.read()[0].result.status, "unavailable")
        self.assertFalse(self.source._cache)

    def test_bounded_coalesced_work_and_discard_queued_fifth_probe(self):
        rows = [self.enroll(str(n)) for n in range(5)]
        full, release = Event(), Event()
        lock = Lock()
        started = []

        def slow(path, **limits):
            if path.endswith("/status"):
                with lock:
                    started.append(path)
                    if len(started) == 4:
                        full.set()
                release.wait(10)
            return self.respond(path, **limits)

        self.client.return_value.get.side_effect = slow
        try:
            self.assertEqual(len(self.read()), 5)
            self.assertTrue(full.wait(5))
            self.assertEqual(len(self.read()), 5)
            self.assertEqual(len(started), 4)
            self.assertEqual(len(self.source._waiting), 1)
            self.assertEqual(len(self.source._running), 4)
            queued = repr((self.source._waiting, self.source._running))
            for marker in ("example.org", "private-marker", "Shared label"):
                self.assertNotIn(marker, queued)
            last = rows[-1]
            self.assertTrue(refresh.cancel_refresh(last.id, last.revision))
            self.keys.revoke(self.manager, last.id, last.revision)
        finally:
            release.set()
        self.drain()
        self.assertEqual(len(started), 4)
        self.assertEqual(len(self.source._cache), 4)
        self.assertEqual(self.read()[-1].result.status, "unavailable")

    def test_timed_out_queue_never_launches_or_publishes(self):
        for n in range(5):
            self.enroll(str(n))

        def expire(path, **kwargs):
            self.now = 131
            return self.respond(path, **kwargs)

        self.client.return_value.get.side_effect = expire
        self.read()
        self.drain()
        self.assertGreaterEqual(len(self.calls), 1)
        self.assertLessEqual(len(self.calls), 4)
        self.assertFalse(self.source._cache)
        self.assertNotIn("/api/v3/health", self.calls)

    def test_draining_probe_vetoes_mutation_and_never_uses_key_again(self):
        row = self.enroll()
        started, release = Event(), Event()

        def slow(path, **kwargs):
            started.set()
            release.wait(10)
            return self.respond(path, **kwargs)

        self.client.return_value.get.side_effect = slow
        self.read()
        try:
            self.assertTrue(started.wait(5))
            self.assertFalse(refresh.cancel_refresh(row.id, row.revision))
            # A separate controller cannot invalidate a key still in use.
            with self.assertRaises(CredentialError):
                self.keys.ensure_revoked(self.manager, row.id, row.revision)
            self.assertFalse(refresh.cancel_refresh(row.id, row.revision))
        finally:
            release.set()
        self.drain()
        self.assertTrue(refresh.cancel_refresh(row.id, row.revision))
        self.keys.ensure_revoked(self.manager, row.id, row.revision)
        self.assertEqual(self.calls, ["/api/v3/system/status"])
        self.assertFalse(self.source._cache)
        self.assertEqual(self.read()[0].result.status, "unavailable")

    def test_authority_loss_between_requests_aborts_without_cache(self):
        self.enroll()

        def revoke(path, **kwargs):
            self.grant(inspect=False)
            return self.respond(path, **kwargs)

        self.client.return_value.get.side_effect = revoke
        self.read()
        self.drain()
        self.assertEqual(self.calls, ["/api/v3/system/status"])
        self.assertFalse(self.source._cache)
        with self.assertRaises(AccessDenied):
            self.read()

    def test_rotation_after_last_request_blocks_cache_publication(self):
        row = self.enroll()
        request = self.source._request

        def rotate(job, resource):
            result = request(job, resource)
            if resource == "health":
                self.keys.rotate(
                    self.manager,
                    row.id,
                    row.revision,
                    uuid4().hex,
                    "replacement-marker",
                )
            return result

        with patch.object(self.source, "_request", side_effect=rotate):
            self.read()
            self.drain()
        self.assertEqual(self.calls, ["/api/v3/system/status", "/api/v3/health"])
        self.assertFalse(self.source._cache)
        self.assertEqual(self.read()[0].result.status, "unavailable")

    def test_slow_diagnostics_do_not_extend_the_status_freshness_window(self):
        self.enroll()

        def slow(path, **kwargs):
            if path.endswith("/health"):
                self.now += 7
            return self.respond(path, **kwargs)

        self.client.return_value.get.side_effect = slow
        self.read()
        self.drain()
        self.now = 159
        self.assertEqual(self.read()[0].freshness, "fresh")
        self.now = 160
        self.assertEqual(self.read()[0].freshness, "stale")
        self.drain()
        self.assertEqual(len(self.calls), 4)

    def test_thread_start_failure_does_not_strand_the_queue(self):
        self.enroll()
        with patch.object(refresh.threading.Thread, "start", side_effect=RuntimeError):
            self.assertEqual(self.read()[0].freshness, "unknown")
        self.assertFalse(self.source._workers)
        self.assertFalse(self.source._waiting)
        self.now += 60
        self.read()
        self.drain()
        self.assertEqual(len(self.calls), 2)

    def test_expired_batch_prioritizes_the_untouched_tail_on_next_read(self):
        rows = [self.enroll(str(n)) for n in range(8)]
        full, release = Event(), Event()
        first_wave = []
        lock = Lock()

        def stall(job):
            with lock:
                first_wave.append(job.reference[0])
                if len(first_wave) == 4:
                    full.set()
            release.wait(10)

        with patch.object(self.source, "_refresh", side_effect=stall):
            for offset in (0, 4):
                try:
                    self.read()
                    self.assertTrue(full.wait(5))
                    self.assertCountEqual(
                        first_wave, [r.id for r in rows[offset : offset + 4]]
                    )
                    self.now += 60
                finally:
                    release.set()
                self.drain()
                release.clear()
                full.clear()
                first_wave.clear()
        self.assertFalse(self.source._cache)

    def test_late_identity_survives_insufficient_diagnostics_budget(self):
        self.enroll()

        def late(path, **kwargs):
            self.now += 27
            return self.respond(path, **kwargs)

        self.client.return_value.get.side_effect = late
        self.read()
        self.drain()
        (row,) = self.read()
        self.assertEqual(row.result.status, "connected")
        self.assertEqual(row.result.version, "6.2.3")
        self.assertIsNone(row.result.health)
        self.assertEqual(self.calls, ["/api/v3/system/status"])
