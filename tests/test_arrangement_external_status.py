import copy
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

from tests.test_arrangement_plan_state import DEFAULTS, request
from utils.arrangement_external import ExternalInputError
from utils.arrangement_external import rows as external_arr_rows
from utils.arrangement_http import ApiError
from utils.arrangement_plan import build_plan
from utils.arrangement_state import SetupCoordinator

FIXTURE_VALUE = "arr-test-fixture-value"
URL = "https://radarr.example.invalid/radarr"


def external_entry(stable_id="films", service_key="radarr", url=URL, **extra):
    return {
        "id": stable_id,
        "label": "Existing movies",
        "service_key": service_key,
        "url": url,
        "api_key": FIXTURE_VALUE,
        **extra,
    }


def setup_payload(entries):
    payload = request()
    payload["arrangement"] = {
        "values": {"setup::external_arrs": copy.deepcopy(entries)}
    }
    return payload


class FakeResponse:
    def __init__(self, value, status=200):
        self.value, self.status = value, status

    def raise_for_status(self):
        if self.status >= 400:
            raise ApiError(status_code=self.status)

    def json(self):
        return self.value


class ExternalStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.managers = []

    def manager(self, **kwargs):
        directory = kwargs.pop("directory", self.temp.name)
        manager = SetupCoordinator(
            directory,
            configuration=lambda: copy.deepcopy(DEFAULTS),
            defaults=lambda: DEFAULTS,
            start_services=lambda payload: None,
            inspect_action=lambda action, payload, operation: {
                "execution": (
                    "already_present"
                    if action["action"] == "runtime"
                    else "waiting_input"
                ),
                "verification": (
                    "passed" if action["action"] == "runtime" else "unavailable"
                ),
            },
            apply_action=lambda action, payload, operation: {
                "execution": "waiting_input",
                "verification": "unavailable",
            },
            autostart=False,
            **kwargs,
        )
        self.managers.append(manager)
        self.addCleanup(manager.shutdown)
        return manager

    def accept(self, manager, entries, request_id="external-arr-request-1"):
        plan = manager.plan(setup_payload(entries))
        run = manager.start(plan["plan_id"], request_id)
        manager.run_pending(run["run_id"])
        return plan, run

    def test_external_id_cannot_publish_the_configured_api_key(self):
        entry = external_entry(stable_id=FIXTURE_VALUE)
        with self.assertRaisesRegex(ExternalInputError, "does not contain its API key"):
            external_arr_rows(setup_payload([entry]))

    def wait_for_status(self, monitor, expected, stable_id="films", timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            services = monitor.snapshot()["services"]
            match = next(
                service
                for service in services
                if service["id"] == f"external_arr.{stable_id}"
            )
            if match["status"] == expected and match["freshness"] == "fresh":
                return match
            time.sleep(0.01)
        self.fail(f"External service did not reach {expected} status.")

    def test_registry_references_private_inputs_and_survives_30_day_100_run_pruning_and_restart(
        self,
    ):
        tick = [1_000.0]
        manager = self.manager(
            retention_runs=100,
            retention_days=30,
            clock=lambda: tick[0],
        )
        plan, run = self.accept(manager, [external_entry()])
        registry = manager.store.read("registry", "external-arrs")
        self.assertEqual(
            registry,
            {"version": 1, "services": {"films": {"plan_id": plan["plan_id"]}}},
        )
        self.assertNotIn(FIXTURE_VALUE, json.dumps(registry))
        self.assertNotIn(URL, json.dumps(registry))

        old = manager.get_run(run["run_id"])
        old["status"] = "complete"
        old["updated_at"] = manager._now()
        manager.store.write("run", run["run_id"], old)
        tick[0] += 31 * 86400
        for _ in range(205):
            # Distinct timestamps keep retention order deterministic across filesystems.
            tick[0] += 1
            plan_id = uuid.uuid4().hex
            empty_payload = request()
            empty_plan = build_plan(empty_payload, DEFAULTS, DEFAULTS, plan_id=plan_id)
            empty_plan.update(created_at=manager._now(), revision=1)
            manager.store.write("inputs", plan_id, {"payload": empty_payload})
            manager.store.write("plan", plan_id, empty_plan)
            run_id = uuid.uuid4().hex
            manager.store.write(
                "run",
                run_id,
                {
                    "run_id": run_id,
                    "plan_id": plan_id,
                    "actions": [],
                    "status": "complete",
                    "created_at": manager._now(),
                    "updated_at": manager._now(),
                },
            )
        manager._prune()

        self.assertTrue(manager.store.read("inputs", plan["plan_id"]))
        self.assertTrue(manager.store.read("plan", plan["plan_id"]))
        with self.assertRaises(FileNotFoundError):
            manager.get_run(run["run_id"])
        self.assertEqual(len(manager.store.records("run")), 100)
        self.assertLess(len(manager.store.records("plan")), 206)

        directory = self.temp.name
        manager.shutdown()
        restarted = self.manager(directory=directory)
        # A restarted controller gets an unknown in-memory probe state while
        # reading the same private credentials through the persisted reference.
        records = restarted._external_arr_probe_records()
        self.assertEqual(records[0]["id"], "films")
        self.assertEqual(records[0]["entry"]["api_key"], FIXTURE_VALUE)
        monitor = restarted.external_arr_status
        self.assertEqual(monitor.snapshot()["services"][0]["status"], "unknown")
        self.wait_for_status(monitor, "unreachable", timeout=5)

    def test_accepted_nonempty_entries_upsert_but_empty_setup_does_not_disconnect(self):
        manager = self.manager()
        first_plan, _ = self.accept(manager, [external_entry()])
        self.accept(manager, [], "empty-setup-request-2")
        registry = manager.store.read("registry", "external-arrs")
        self.assertEqual(
            registry["services"]["films"]["plan_id"], first_plan["plan_id"]
        )

    def test_external_registry_keeps_the_existing_limit_of_32(self):
        manager = self.manager()
        entries = [
            external_entry(
                stable_id=f"films-{index}",
                url=f"https://radarr.example.invalid/{index}",
            )
            for index in range(32)
        ]
        self.accept(manager, entries)
        plan = manager.plan(
            setup_payload(
                [
                    external_entry(
                        stable_id="films-32",
                        url="https://radarr.example.invalid/32",
                    )
                ]
            )
        )
        with self.assertRaisesRegex(ValueError, "more than 32"):
            manager.start(plan["plan_id"], "external-arr-request-33")

    def test_failed_registration_writes_roll_back_the_accepted_input_or_run(self):
        manager = self.manager()
        plan = manager.plan(setup_payload([external_entry()]))
        original_write = manager.store.write

        def fail_registry_write(kind, identifier, value):
            if kind == "registry":
                raise OSError("private storage unavailable")
            return original_write(kind, identifier, value)

        manager.store.write = fail_registry_write
        with self.assertRaises(OSError):
            manager.start(plan["plan_id"], "external-arr-request-start")
        manager.store.write = original_write
        self.assertEqual(manager.store.records("run"), [])
        with self.assertRaises(FileNotFoundError):
            manager.store.read("registry", "external-arrs")

        empty_plan, run = self.accept(manager, [])
        self.assertTrue(empty_plan["plan_id"])
        manager.store.write = fail_registry_write
        with self.assertRaises(OSError):
            manager.operate(
                run["run_id"],
                "recheck",
                values={"setup::external_arrs": [external_entry()]},
            )
        manager.store.write = original_write
        private = manager.store.read("inputs", empty_plan["plan_id"])
        values = private["payload"]["arrangement"]["values"]
        self.assertEqual(values.get("setup::external_arrs", []), [])
        with self.assertRaises(FileNotFoundError):
            manager.store.read("registry", "external-arrs")

    def test_edits_upsert_explicit_rows_and_empty_edits_preserve_existing_references(
        self,
    ):
        manager = self.manager()
        added = external_entry(stable_id="series", service_key="sonarr")
        plan, run = self.accept(manager, [added])
        calls = []
        first_started = threading.Event()
        release_first = threading.Event()
        first_finished = threading.Event()
        self.addCleanup(release_first.set)

        class Client:
            def __init__(self, url, *, headers, **kwargs):
                self.api_key = headers["X-Api-Key"]
                calls.append(self.api_key)

            def request(self, method, path):
                if self.api_key == FIXTURE_VALUE:
                    first_started.set()
                    release_first.wait(2)
                    first_finished.set()
                    version = "4.0.0"
                else:
                    version = "4.1.0"
                return FakeResponse({"appName": "Sonarr", "version": version})

        monitor = manager.external_arr_status
        monitor.client_factory = Client
        self.assertEqual(monitor.snapshot()["services"][0]["status"], "unknown")
        self.assertTrue(first_started.wait(1))
        self.assertEqual(calls, [FIXTURE_VALUE])

        updated = {
            **added,
            "label": "Series library",
            "api_key": FIXTURE_VALUE + "-updated",
        }
        manager.operate(
            run["run_id"],
            "recheck",
            values={"setup::external_arrs": [updated]},
        )
        manager.run_pending(run["run_id"])
        registry = manager.store.read("registry", "external-arrs")
        self.assertEqual(registry["services"]["series"]["plan_id"], plan["plan_id"])
        record = manager._external_arr_probe_records()[0]
        self.assertEqual(record["entry"]["label"], "Series library")
        self.assertEqual(record["entry"]["api_key"], FIXTURE_VALUE + "-updated")
        self.assertEqual(monitor.snapshot()["services"][0]["status"], "unknown")
        connected = self.wait_for_status(monitor, "connected", stable_id="series")
        self.assertEqual(connected["version"], "4.1.0")
        self.assertEqual(calls[-1], FIXTURE_VALUE + "-updated")
        release_first.set()
        self.assertTrue(first_finished.wait(1))
        old_key = ("series", plan["plan_id"], 0)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with monitor.lock:
                if old_key not in monitor.inflight:
                    break
            time.sleep(0.01)
        with monitor.lock:
            self.assertEqual(monitor.cache["series"]["version"], "4.1.0")

        manager.operate(run["run_id"], "recheck", values={"setup::external_arrs": []})
        manager.run_pending(run["run_id"])
        registry = manager.store.read("registry", "external-arrs")
        self.assertIn("series", registry["services"])
        record = manager._external_arr_probe_records()[0]
        self.assertEqual(record["entry"]["api_key"], FIXTURE_VALUE + "-updated")
        self.assertTrue(manager.remove_external_arr_service("series"))
        manager.operate(run["run_id"], "recheck", values={"setup::external_arrs": []})
        manager.run_pending(run["run_id"])
        self.assertEqual(manager._external_arr_probe_records(), [])

    def test_partial_external_arr_edit_keeps_other_registered_rows(self):
        manager = self.manager()
        films = external_entry(stable_id="films", service_key="radarr")
        series = external_entry(stable_id="series", service_key="sonarr")
        _, run = self.accept(manager, [films, series])
        manager.operate(
            run["run_id"],
            "recheck",
            values={"setup::external_arrs": [{**films, "label": "Movies"}]},
        )
        manager.run_pending(run["run_id"])
        records = manager._external_arr_probe_records()
        self.assertEqual({record["id"] for record in records}, {"films", "series"})
        self.assertEqual(
            next(record for record in records if record["id"] == "series")["entry"][
                "service_key"
            ],
            "sonarr",
        )

    def test_background_status_is_redacted_cached_and_uses_validated_version(self):
        manager = self.manager()
        self.accept(manager, [external_entry()])
        calls = []
        requests = []
        complete = threading.Event()

        class Client:
            def __init__(self, url, *, headers, **kwargs):
                calls.append((url, dict(headers), kwargs))

            def request(self, method, path):
                requests.append((method, path))
                if path.endswith("/health"):
                    complete.set()
                    return FakeResponse(
                        [
                            {
                                "type": "warning",
                                "source": FIXTURE_VALUE,
                                "message": f"private detail {FIXTURE_VALUE} {URL}",
                            },
                            {
                                "type": "error",
                                "source": "Private label",
                                "message": f"private detail {FIXTURE_VALUE} {URL}",
                            },
                        ]
                    )
                return FakeResponse({"appName": "Radarr", "version": "5.3.1.9000"})

        monitor = manager.external_arr_status
        tick = [1_000.0]
        monitor.clock = lambda: tick[0]
        monitor.client_factory = Client
        initial = monitor.snapshot()
        self.assertEqual(initial["services"][0]["status"], "unknown")
        self.assertEqual(initial["services"][0]["freshness"], "unknown")
        self.assertNotIn(FIXTURE_VALUE, json.dumps(initial))
        self.assertNotIn(URL, json.dumps(initial))
        self.assertTrue(complete.wait(1))
        connected = self.wait_for_status(monitor, "connected")
        self.assertEqual(connected["version"], "5.3.1.9000")
        self.assertIsNotNone(connected["checked_at"])
        self.assertEqual(
            requests[:2], [("GET", "/api/v3/system/status"), ("GET", "/api/v3/health")]
        )
        self.assertEqual(connected["health"]["status"], "issues")
        self.assertIsNotNone(connected["health"]["checked_at"])
        self.assertEqual(connected["health"]["total"], 2)
        self.assertEqual(connected["health"]["errors"], 1)
        self.assertEqual(connected["health"]["warnings"], 1)
        self.assertNotIn(FIXTURE_VALUE, json.dumps(connected["health"]))
        self.assertNotIn(URL, json.dumps(connected["health"]))
        self.assertNotIn("Private label", json.dumps(connected["health"]))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], {"X-Api-Key": FIXTURE_VALUE})
        cached = monitor.snapshot()["services"][0]
        self.assertEqual(cached["freshness"], "fresh")
        self.assertEqual(len(calls), 1)
        tick[0] += 61
        stale = monitor.snapshot()["services"][0]
        self.assertEqual(stale["status"], "connected")
        self.assertEqual(stale["freshness"], "stale")
        self.wait_for_status(monitor, "connected")
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            monitor._safe_label(
                external_entry(label=FIXTURE_VALUE + "-suffix"), "films"
            ),
            "films",
        )
        self.assertEqual(
            monitor._safe_label(
                external_entry(label="https://radarr.example.invalid/secret"),
                "films",
            ),
            "films",
        )

    def test_empty_health_is_healthy_and_malformed_health_is_unknown(self):
        manager = self.manager()
        monitor = manager.external_arr_status
        empty = monitor._summarize_health([], "2026-12-24T00:00:00+00:00")
        malformed = monitor._summarize_health(
            {"message": f"private {FIXTURE_VALUE}"}, "2026-12-24T00:00:00+00:00"
        )
        invalid_entry = monitor._summarize_health(
            ["private " + FIXTURE_VALUE], "2026-12-24T00:00:00+00:00"
        )
        self.assertEqual(empty["status"], "healthy")
        self.assertEqual(empty["total"], 0)
        self.assertEqual(malformed["status"], "unknown")
        self.assertEqual(invalid_entry["status"], "unknown")
        self.assertNotIn(FIXTURE_VALUE, json.dumps(malformed))
        self.assertNotIn(FIXTURE_VALUE, json.dumps(invalid_entry))

        bounded = monitor._summarize_health(
            [
                {"type": "warning", "source": f"Source {index}", "message": "hidden"}
                for index in range(120)
            ],
            "2026-12-24T00:00:00+00:00",
        )
        self.assertEqual(bounded["total"], 100)
        self.assertTrue(bounded["truncated"])
        self.assertEqual(bounded["warnings"], 100)
        self.assertNotIn("sources", bounded)

    def test_health_failure_keeps_validated_connection_status(self):
        manager = self.manager()
        self.accept(manager, [external_entry()])
        record = manager._external_arr_probe_records()[0]
        requests = []

        class HealthUnavailableClient:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path):
                requests.append(path)
                if path.endswith("/health"):
                    raise ApiError(f"private {FIXTURE_VALUE}", status_code=503)
                return FakeResponse({"appName": "Radarr", "version": "5.3.1.9000"})

        manager.external_arr_status.client_factory = HealthUnavailableClient
        result = manager.external_arr_status._probe(
            record["id"], record["plan_id"], record["entry"]
        )
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["health"]["status"], "unknown")
        self.assertEqual(requests, ["/api/v3/system/status", "/api/v3/health"])
        self.assertNotIn(FIXTURE_VALUE, json.dumps(result))

    def test_lidarr_health_uses_v1_api_prefix(self):
        manager = self.manager()
        self.accept(
            manager,
            [
                external_entry(
                    service_key="lidarr", url="https://lidarr.example.invalid"
                )
            ],
        )
        record = manager._external_arr_probe_records()[0]
        requests = []

        class LidarrClient:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path):
                requests.append(path)
                if path.endswith("/health"):
                    return FakeResponse([])
                return FakeResponse({"appName": "Lidarr", "version": "2.10.1.2000"})

        manager.external_arr_status.client_factory = LidarrClient
        result = manager.external_arr_status._probe(
            record["id"], record["plan_id"], record["entry"]
        )
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["health"]["status"], "healthy")
        self.assertEqual(requests, ["/api/v1/system/status", "/api/v1/health"])

    def test_probe_errors_are_classified_without_exposing_remote_error_text(self):
        manager = self.manager()
        self.accept(manager, [external_entry()])
        plan_id = manager.store.read("registry", "external-arrs")["services"]["films"][
            "plan_id"
        ]
        record = manager._external_arr_probe_records()[0]

        class UnauthorizedClient:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path):
                raise ApiError(f"upstream echoed {FIXTURE_VALUE}", status_code=401)

        manager.external_arr_status.client_factory = UnauthorizedClient
        denied = manager.external_arr_status._probe("films", plan_id, record["entry"])
        self.assertEqual(denied["status"], "unauthorized")
        self.assertNotIn(FIXTURE_VALUE, json.dumps(denied))

        class WrongIdentityClient:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path):
                return FakeResponse({"appName": "Sonarr", "version": "5.3.1.9000"})

        manager.external_arr_status.client_factory = WrongIdentityClient
        mismatch = manager.external_arr_status._probe("films", plan_id, record["entry"])
        self.assertEqual(mismatch["status"], "identity_mismatch")

        class BadVersionClient:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path):
                return FakeResponse(
                    {"appName": "Radarr", "version": f"5.3.1.{FIXTURE_VALUE}"}
                )

        manager.external_arr_status.client_factory = BadVersionClient
        bad_version = manager.external_arr_status._probe(
            "films", plan_id, record["entry"]
        )
        self.assertEqual(bad_version["status"], "connected")
        self.assertIsNone(bad_version["version"])
        self.assertNotIn(FIXTURE_VALUE, json.dumps(bad_version))

    def test_one_failed_probe_does_not_prevent_other_services_from_connecting(self):
        manager = self.manager()
        entries = [
            external_entry(stable_id="films"),
            external_entry(
                stable_id="series",
                service_key="sonarr",
                url="https://sonarr.example.invalid",
            ),
        ]
        self.accept(manager, entries)

        class MixedClient:
            def __init__(self, url, **kwargs):
                self.url = url

            def request(self, method, path):
                if "radarr" in self.url:
                    raise ApiError("private upstream text", status_code=401)
                return FakeResponse({"appName": "Sonarr", "version": "4.0.0.999"})

        monitor = manager.external_arr_status
        monitor.client_factory = MixedClient
        deadline = time.monotonic() + 2
        statuses = {}
        while time.monotonic() < deadline:
            statuses = {
                item["id"]: item["status"] for item in monitor.snapshot()["services"]
            }
            if statuses == {
                "external_arr.films": "unauthorized",
                "external_arr.series": "connected",
            }:
                break
            time.sleep(0.01)
        self.assertEqual(
            statuses,
            {
                "external_arr.films": "unauthorized",
                "external_arr.series": "connected",
            },
        )

    def test_slow_remote_probe_does_not_block_snapshot_and_workers_are_bounded(self):
        manager = self.manager()
        entries = [
            external_entry(
                stable_id=f"films-{index}",
                url=f"https://radarr.example.invalid/{index}",
            )
            for index in range(6)
        ]
        self.accept(manager, entries)
        monitor = manager.external_arr_status
        lock = threading.Lock()
        active = [0]
        maximum = [0]
        completed = [0]
        four_started = threading.Event()
        all_finished = threading.Event()
        release = threading.Event()

        class SlowClient:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path):
                with lock:
                    active[0] += 1
                    maximum[0] = max(maximum[0], active[0])
                    if active[0] == 4:
                        four_started.set()
                release.wait(1)
                with lock:
                    active[0] -= 1
                    completed[0] += 1
                    if completed[0] == 12:
                        all_finished.set()
                return FakeResponse({"appName": "Radarr", "version": "5.3.1.9000"})

        monitor.client_factory = SlowClient
        started = time.monotonic()
        snapshot = monitor.snapshot()
        duration = time.monotonic() - started
        self.assertEqual(len(snapshot["services"]), 6)
        self.assertLess(duration, 0.25)
        self.assertTrue(four_started.wait(1))
        self.assertEqual(maximum[0], 4)
        release.set()
        self.assertTrue(all_finished.wait(1))
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if all(
                item["freshness"] == "fresh" for item in monitor.snapshot()["services"]
            ):
                break
            time.sleep(0.01)
        self.assertTrue(
            all(item["freshness"] == "fresh" for item in monitor.snapshot()["services"])
        )

    def test_http_endpoint_is_private_redacted_and_disconnect_is_local_only(self):
        script = r"""
from starlette.responses import Response
from api.routers import process

class Monitor:
    def snapshot(self):
        return {"services": []}

class Coordinator:
    external_arr_status = Monitor()
    def remove_external_arr_service(self, stable_id):
        return stable_id == "films"

coordinator = Coordinator()
response = Response()
snapshot = process.get_external_arr_services(
    response=response, coordinator=coordinator, current_user="operator"
)
assert response.status_code == 200
assert response.headers["cache-control"] == "private, no-store"
assert response.headers["vary"] == "Authorization, Cookie"
assert snapshot == {"services": []}

deleted_response = Response()
removed = process.disconnect_external_arr_service(
    stable_id="films", response=deleted_response,
    coordinator=coordinator, current_user="operator"
)
assert removed is deleted_response
assert deleted_response.status_code == 204
assert deleted_response.headers["cache-control"] == "private, no-store"

try:
    process.disconnect_external_arr_service(
        stable_id="missing", response=Response(),
        coordinator=coordinator, current_user="operator"
    )
except process.HTTPException as error:
    assert error.status_code == 404
else:
    raise AssertionError("missing external Arr service should return 404")
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
