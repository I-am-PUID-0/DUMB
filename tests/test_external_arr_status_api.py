"""Exercise the injected external Arr snapshot through real ASGI routes."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_notice_preferences_api import AsgiClient

BASE = "/process/external-arr-services"
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
URL_CANARY = "https://arr.private.example.invalid/root"
KEY_CANARY = "private-arr-key-canary-1234567890"
DIAGNOSTIC_CANARY = "raw-arr-diagnostic-canary"


class ExternalArrStatusApiTests(unittest.TestCase):
    def test_isolated_api(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_external_arr_status_api"],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    from fastapi import FastAPI, HTTPException
    from api.routers.external_arr_status import external_arr_status_router
    from api.routers.process import process_router
    from utils.auth import create_access_token
    from utils.auth_config import AuthConfigManager, User
    from utils import external_connection_policy as policy

    class SnapshotSource:
        def __init__(self, *snapshots, error=None):
            self.snapshots = list(snapshots)
            self.error = error
            self.calls = 0

        def snapshot(self):
            self.calls += 1
            if self.error is not None:
                if isinstance(self.error, BaseException):
                    raise self.error
                raise RuntimeError(self.error)
            if not self.snapshots:
                return {"services": []}
            index = min(self.calls - 1, len(self.snapshots) - 1)
            return self.snapshots[index]

    class Cases(unittest.TestCase):
        def setUp(self):
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            self.base = temp.name
            self.root = os.path.join(self.base, "private")
            self.enterContext(
                patch.dict(
                    os.environ,
                    {"DUMB_AUTH_CONFIG_PATH": os.path.join(self.base, "users.json")},
                )
            )
            self.enterContext(patch.object(policy, "ROOT", Path(self.root)))
            self.enterContext(
                patch.object(
                    policy,
                    "require_local_path",
                    return_value={"path": self.root, "filesystem": "ext4"},
                )
            )
            self.enterContext(patch.object(policy, "mount_records", return_value=[]))

            self.auth = AuthConfigManager()
            self.auth.config.enabled = True
            self.auth.config.mode = "hybrid"
            self.auth.config.oidc = {"enabled": True, "allowed_groups": []}
            self.auth.config.users = [
                User(username=name, password="unused-fixture-hash")
                for name in ("reader", "other")
            ]
            self.auth.save_config()

            self.app = FastAPI()
            self.app.include_router(process_router, prefix="/process")
            self.app.include_router(external_arr_status_router, prefix="/process")
            self.client = AsgiClient(self.app)

        def provision_policy(self, inspect=("local:reader",)):
            os.mkdir(self.root, 0o700)
            path = os.path.join(self.root, "access.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": 1, "inspect": list(inspect), "manage": []}, handle
                )
            os.chmod(path, 0o600)

        @staticmethod
        def headers(name="reader", token="valid"):
            value = (
                create_access_token(name, provider="local")
                if token == "valid"
                else "invalid-token"
            )
            return {"Authorization": "Bearer " + value}

        def get(self, *, headers=None, status=200):
            response = self.client.request(
                "GET", BASE, headers=self.headers() if headers is None else headers
            )
            self.assertEqual(status, response.status_code, response.text)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertIn("authorization", response.headers["vary"].lower())
            self.assertIn("cookie", response.headers["vary"].lower())
            return response

        def test_denials_precede_policy_and_snapshot_access(self):
            source = SnapshotSource({"services": []})
            self.app.state.external_arr_snapshot_source = source

            with patch.object(policy, "check_storage", side_effect=AssertionError):
                self.get(headers={}, status=401)
                self.get(headers=self.headers(token="invalid"), status=401)

                self.auth.config.enabled = False
                self.auth.save_config()
                self.get(status=403)
            self.assertEqual(source.calls, 0)

        def test_missing_inspect_grant_checks_valid_policy_without_snapshot_access(
            self,
        ):
            self.provision_policy(inspect=("local:reader",))
            source = SnapshotSource({"services": []})
            self.app.state.external_arr_snapshot_source = source

            with patch.object(
                policy, "check_storage", wraps=policy.check_storage
            ) as check:
                self.get(headers=self.headers("other"), status=403)

            self.assertEqual(check.call_count, 1)
            self.assertEqual(source.calls, 0)

        def test_invalid_storage_boundary_fails_before_snapshot_access(self):
            self.provision_policy()
            source = SnapshotSource({"services": []})
            self.app.state.external_arr_snapshot_source = source
            with patch.object(
                policy,
                "require_local_path",
                return_value={"path": self.root, "filesystem": "overlay"},
            ):
                response = self.get(status=503)
            self.assertEqual(
                response.json(),
                {"detail": "Check connection storage and refresh before retrying."},
            )
            self.assertEqual(source.calls, 0)

        def test_missing_source_is_unadvertised_and_errors_are_private(self):
            self.provision_policy()
            self.app.state.external_arr_snapshot_source = None
            self.get(status=503)
            capabilities = self.client.request(
                "GET", "/process/capabilities", headers=self.headers()
            )
            self.assertEqual(capabilities.status_code, 200)
            self.assertFalse(capabilities.json()["external_arr_status_snapshot"])

            source = SnapshotSource(
                error=URL_CANARY + " " + KEY_CANARY + " " + DIAGNOSTIC_CANARY
            )
            self.app.state.external_arr_snapshot_source = source
            response = self.get(status=503)
            for value in (URL_CANARY, KEY_CANARY, DIAGNOSTIC_CANARY):
                self.assertNotIn(value, response.text)
            self.assertEqual(source.calls, 1)

            source = SnapshotSource(
                error=HTTPException(
                    502,
                    URL_CANARY + " " + KEY_CANARY + " " + DIAGNOSTIC_CANARY,
                )
            )
            self.app.state.external_arr_snapshot_source = source
            response = self.get(status=503)
            self.assertEqual(
                response.json(), {"detail": "External Arr status is unavailable."}
            )
            for value in (URL_CANARY, KEY_CANARY, DIAGNOSTIC_CANARY):
                self.assertNotIn(value, response.text)
            self.assertEqual(source.calls, 1)

        def test_empty_inventory_is_distinct_without_registry(self):
            self.provision_policy()
            source = SnapshotSource({"services": []})
            self.app.state.external_arr_snapshot_source = source
            response = self.get()
            self.assertEqual(response.json(), {"services": []})
            capabilities = self.client.request(
                "GET", "/process/capabilities", headers=self.headers()
            )
            self.assertTrue(capabilities.json()["external_arr_status_snapshot"])
            self.assertFalse(os.path.exists(os.path.join(self.root, "registry")))
            self.assertFalse(os.path.exists(os.path.join(self.root, "credentials")))

        def test_snapshot_bounds_total_rows_and_stops_iterating_at_33(self):
            self.provision_policy()

            def service(index):
                return {
                    "id": f"srv_{index:02d}",
                    "revision": f"rev_{index:02d}",
                    "external": True,
                    "service_key": "radarr" if index % 2 == 0 else "sonarr",
                    "status": "connected",
                }

            exact_source = SnapshotSource(
                {"services": (service(index) for index in range(32))}
            )
            self.app.state.external_arr_snapshot_source = exact_source
            exact_response = self.get()
            exact_rows = exact_response.json()["services"]
            self.assertEqual(exact_response.status_code, 200)
            self.assertEqual(len(exact_rows), 32)
            self.assertEqual(exact_rows[0]["service_key"], "radarr")
            self.assertEqual(exact_rows[1]["service_key"], "sonarr")
            self.assertEqual(exact_source.calls, 1)

            consumed = 0

            def overflow_rows():
                nonlocal consumed
                for index in range(1000):
                    consumed += 1
                    yield service(index)

            overflow_source = SnapshotSource({"services": overflow_rows()})
            self.app.state.external_arr_snapshot_source = overflow_source
            overflow_response = self.get(status=503)
            self.assertEqual(
                overflow_response.json(),
                {"detail": "External Arr status is unavailable."},
            )
            self.assertEqual(consumed, 33)
            self.assertEqual(overflow_source.calls, 1)

            unreadable_source = SnapshotSource(error="private source failure")
            self.app.state.external_arr_snapshot_source = unreadable_source
            unreadable_response = self.get(status=503)
            self.assertEqual(overflow_response.json(), unreadable_response.json())

        def test_projection_filters_local_rows_and_keeps_stable_ids(self):
            self.provision_policy()
            first = {
                "id": "srv_movies_a",
                "revision": "rev_a_1",
                "label": "Movies",
                "service_key": "radarr",
                "external": True,
                "status": "connected",
                "version": "v5.0.0.12",
                "checked_at": NOW.isoformat(),
                "health": {
                    "status": "healthy",
                    "checked_at": NOW.isoformat(),
                    "counts": None,
                },
                "url": URL_CANARY,
                "api_key": KEY_CANARY,
                "diagnostics": DIAGNOSTIC_CANARY,
            }
            second = {
                **first,
                "id": "srv_movies_b",
                "revision": "rev_b_1",
                "service_key": "sonarr",
                "status": "unauthorized",
                "version": "invalid-version-canary",
                "checked_at": (NOW - timedelta(seconds=3)).isoformat(),
            }
            unreachable = {
                **first,
                "id": "srv_unreachable",
                "revision": "rev_unreachable",
                "status": "unreachable",
                "label": "Archive",
                "health": None,
            }
            mismatch = {
                **first,
                "id": "srv_mismatch",
                "revision": "rev_mismatch",
                "status": "identity_mismatch",
                "label": "TV",
                "health": None,
            }
            unknown = {
                **first,
                "id": "srv_unknown",
                "revision": "rev_unknown",
                "status": "connected",
                "checked_at": None,
                "label": "No observation",
                "health": None,
            }
            unsafe_label = {
                **first,
                "id": "srv_unsafe_label",
                "revision": "rev_unsafe_label",
                "label": URL_CANARY,
            }
            localhost_label = {
                **first,
                "id": "srv_localhost_label",
                "revision": "rev_localhost_label",
                "label": "localhost:7878",
            }
            bracketed_ipv6_label = {
                **first,
                "id": "srv_bracketed_ipv6_label",
                "revision": "rev_bracketed_ipv6_label",
                "label": "[2001:db8::1]:8989",
            }
            bare_ipv6_label = {
                **first,
                "id": "srv_bare_ipv6_label",
                "revision": "rev_bare_ipv6_label",
                "label": "2001:db8::1",
            }
            local = {**first, "id": "local_movies", "external": False}
            other_family = {**first, "id": "external_plex", "service_key": "plex"}
            refreshed_first = {**first, "status": "unavailable", "checked_at": None}
            source = SnapshotSource(
                {
                    "services": [
                        first,
                        second,
                        unreachable,
                        mismatch,
                        unknown,
                        unsafe_label,
                        localhost_label,
                        bracketed_ipv6_label,
                        bare_ipv6_label,
                        local,
                        other_family,
                    ]
                },
                {
                    "services": [
                        second,
                        refreshed_first,
                        mismatch,
                        unknown,
                        unreachable,
                        unsafe_label,
                        localhost_label,
                        bracketed_ipv6_label,
                        bare_ipv6_label,
                        local,
                        other_family,
                    ]
                },
            )
            self.app.state.external_arr_snapshot_source = source

            with patch("api.routers.external_arr_status._now_utc", return_value=NOW):
                before = self.get().json()["services"]
                after = self.get().json()["services"]

            self.assertEqual(source.calls, 2)
            self.assertEqual(
                {row["id"] for row in before},
                {
                    "srv_movies_a",
                    "srv_movies_b",
                    "srv_unreachable",
                    "srv_mismatch",
                    "srv_unknown",
                    "srv_unsafe_label",
                    "srv_localhost_label",
                    "srv_bracketed_ipv6_label",
                    "srv_bare_ipv6_label",
                },
            )
            self.assertEqual(
                {row["id"] for row in after},
                {
                    "srv_movies_a",
                    "srv_movies_b",
                    "srv_unreachable",
                    "srv_mismatch",
                    "srv_unknown",
                    "srv_unsafe_label",
                    "srv_localhost_label",
                    "srv_bracketed_ipv6_label",
                    "srv_bare_ipv6_label",
                },
            )
            by_id = {row["id"]: row for row in after}
            self.assertEqual(by_id["srv_movies_a"]["label"], "Movies")
            self.assertEqual(by_id["srv_movies_a"]["status"], "unavailable")
            self.assertEqual(by_id["srv_movies_a"]["freshness"], "unknown")
            self.assertEqual(by_id["srv_movies_b"]["status"], "unauthorized")
            self.assertEqual(by_id["srv_unreachable"]["status"], "unreachable")
            self.assertEqual(by_id["srv_mismatch"]["status"], "identity_mismatch")
            self.assertEqual(by_id["srv_unknown"]["status"], "unknown")
            self.assertEqual(by_id["srv_unsafe_label"]["label"], "External Radarr")
            for service_id in (
                "srv_localhost_label",
                "srv_bracketed_ipv6_label",
                "srv_bare_ipv6_label",
            ):
                self.assertEqual(by_id[service_id]["label"], "External Radarr")
            before_by_id = {row["id"]: row for row in before}
            self.assertEqual(before_by_id["srv_movies_a"]["version"], "5.0.0.12")
            self.assertIsNone(by_id["srv_movies_a"]["version"])
            self.assertIsNone(by_id["srv_movies_b"]["version"])
            self.assertEqual(by_id["srv_movies_a"]["health"]["status"], "unknown")
            self.assertIsNone(by_id["srv_movies_a"]["health"]["counts"])
            for row in before + after:
                self.assertTrue(row["external"])
                self.assertFalse(row["capabilities"]["disconnect"])
            serialized = json.dumps(before + after)
            for value in (
                URL_CANARY,
                KEY_CANARY,
                DIAGNOSTIC_CANARY,
                "localhost:7878",
                "[2001:db8::1]:8989",
                "2001:db8::1",
            ):
                self.assertNotIn(value, serialized)

        def test_freshness_boundary_and_health_counts_are_bounded(self):
            self.provision_policy()
            fresh = {
                "id": "srv_fresh",
                "revision": "rev_fresh",
                "label": "Fresh",
                "service_key": "radarr",
                "external": True,
                "status": "connected",
                "checked_at": (NOW - timedelta(seconds=59)).isoformat(),
                "health": {
                    "status": "issues",
                    "checked_at": NOW.isoformat(),
                    "counts": {
                        "errors": 123,
                        "warnings": 2,
                        "notices": 4,
                        "other": 1,
                    },
                },
            }
            stale = {
                **fresh,
                "id": "srv_stale",
                "revision": "rev_stale",
                "checked_at": (NOW - timedelta(seconds=60)).isoformat(),
            }
            unseen = {
                **fresh,
                "id": "srv_unseen",
                "revision": "rev_unseen",
                "status": "unavailable",
                "checked_at": None,
                "health": None,
            }
            no_diagnostic_time = {
                **fresh,
                "id": "srv_no_diagnostic_time",
                "revision": "rev_no_diagnostic_time",
                "health": {
                    "status": "healthy",
                    "checked_at": None,
                    "counts": {},
                    "truncated": True,
                },
            }
            missing_diagnostics_truncated = {
                **fresh,
                "id": "srv_missing_diagnostics_truncated",
                "revision": "rev_missing_diagnostics_truncated",
                "health": {
                    "status": "healthy",
                    "checked_at": None,
                    "counts": None,
                    "truncated": True,
                },
            }
            empty_diagnostics = {
                **fresh,
                "id": "srv_empty_diagnostics",
                "revision": "rev_empty_diagnostics",
                "health": {
                    "status": "healthy",
                    "checked_at": NOW.isoformat(),
                    "counts": {},
                },
            }
            self.app.state.external_arr_snapshot_source = SnapshotSource(
                {
                    "services": [
                        fresh,
                        stale,
                        unseen,
                        no_diagnostic_time,
                        missing_diagnostics_truncated,
                        empty_diagnostics,
                    ]
                }
            )
            with patch("api.routers.external_arr_status._now_utc", return_value=NOW):
                rows = {row["id"]: row for row in self.get().json()["services"]}

            self.assertEqual(rows["srv_fresh"]["freshness"], "fresh")
            self.assertEqual(rows["srv_stale"]["freshness"], "stale")
            self.assertEqual(rows["srv_unseen"]["freshness"], "unknown")
            self.assertEqual(
                rows["srv_fresh"]["health"]["counts"],
                {"errors": 100, "warnings": 0, "notices": 0, "other": 0},
            )
            self.assertTrue(rows["srv_fresh"]["health"]["truncated"])
            self.assertEqual(rows["srv_unseen"]["status"], "unavailable")
            self.assertEqual(rows["srv_unseen"]["health"]["status"], "unknown")
            self.assertIsNone(rows["srv_unseen"]["health"]["checked_at"])
            self.assertEqual(
                rows["srv_no_diagnostic_time"]["health"]["status"], "unknown"
            )
            self.assertIsNone(rows["srv_no_diagnostic_time"]["health"]["counts"])
            self.assertFalse(rows["srv_no_diagnostic_time"]["health"]["truncated"])
            self.assertEqual(
                rows["srv_missing_diagnostics_truncated"]["health"]["status"],
                "unknown",
            )
            self.assertIsNone(
                rows["srv_missing_diagnostics_truncated"]["health"]["counts"]
            )
            self.assertFalse(
                rows["srv_missing_diagnostics_truncated"]["health"]["truncated"]
            )
            self.assertEqual(
                rows["srv_empty_diagnostics"]["health"]["status"], "healthy"
            )
            self.assertEqual(
                rows["srv_empty_diagnostics"]["health"]["counts"],
                {"errors": 0, "warnings": 0, "notices": 0, "other": 0},
            )

        def test_mixed_snapshot_clears_observations_after_connection_loss(self):
            self.provision_policy()
            first = {
                "id": "srv_movies",
                "revision": "rev_movies",
                "label": "Movies",
                "service_key": "radarr",
                "external": True,
                "status": "connected",
                "version": "v5.0.0.12",
                "checked_at": NOW.isoformat(),
                "health": {
                    "status": "healthy",
                    "checked_at": NOW.isoformat(),
                    "counts": {},
                },
            }
            peer = {
                **first,
                "id": "srv_series",
                "revision": "rev_series",
                "service_key": "sonarr",
            }
            unknown_health = {
                "status": "unknown",
                "checked_at": None,
                "counts": None,
                "truncated": False,
            }
            for status, checked_at, normalized in (
                ("unavailable", NOW.isoformat(), "unavailable"),
                ("unreachable", NOW.isoformat(), "unreachable"),
                ("unauthorized", NOW.isoformat(), "unauthorized"),
                ("identity_mismatch", NOW.isoformat(), "identity_mismatch"),
                ("unknown", NOW.isoformat(), "unknown"),
                ("connected", None, "unknown"),
            ):
                with self.subTest(status=status, checked_at=checked_at):
                    source = SnapshotSource(
                        {"services": [first, peer]},
                        {
                            "services": [
                                {**first, "status": status, "checked_at": checked_at},
                                peer,
                            ]
                        },
                    )
                    self.app.state.external_arr_snapshot_source = source
                    before = self.get().json()["services"]
                    after = self.get().json()["services"]
                    self.assertEqual(len(after), 2)
                    self.assertEqual(after[1], before[1])
                    self.assertEqual(after[0]["id"], before[0]["id"])
                    self.assertEqual(after[0]["revision"], before[0]["revision"])
                    self.assertEqual(after[0]["status"], normalized)
                    self.assertIsNone(after[0]["version"])
                    self.assertEqual(after[0]["health"], unknown_health)
                    self.assertEqual(source.calls, 2)

        def test_health_consistency_and_shared_numeric_versions(self):
            self.provision_policy()
            common = {
                "revision": "rev_1",
                "label": "Service",
                "service_key": "radarr",
                "external": True,
                "status": "connected",
                "checked_at": NOW.isoformat(),
            }
            unknown = {
                "status": "unknown",
                "checked_at": None,
                "counts": None,
                "truncated": False,
            }
            cases = (
                ("unknown", {"warnings": 2}, False, "0.1.2", unknown, None),
                (
                    "healthy",
                    {"warnings": 2},
                    False,
                    "1.2.3.4.5",
                    {
                        "status": "issues",
                        "checked_at": NOW.isoformat().replace("+00:00", "Z"),
                        "counts": {
                            "errors": 0,
                            "warnings": 2,
                            "notices": 0,
                            "other": 0,
                        },
                        "truncated": False,
                    },
                    None,
                ),
                ("healthy", {}, True, "5.2-beta", unknown, None),
                (
                    "healthy",
                    {},
                    False,
                    "v5.0.0.12",
                    {
                        "status": "healthy",
                        "checked_at": NOW.isoformat().replace("+00:00", "Z"),
                        "counts": {
                            "errors": 0,
                            "warnings": 0,
                            "notices": 0,
                            "other": 0,
                        },
                        "truncated": False,
                    },
                    "5.0.0.12",
                ),
            )
            for index, case in enumerate(cases):
                status, counts, truncated, version, expected, normalized = case
                with self.subTest(status=status, version=version):
                    row = {
                        **common,
                        "id": f"srv_{index}",
                        "version": version,
                        "health": {
                            "status": status,
                            "checked_at": NOW.isoformat(),
                            "counts": counts,
                            "truncated": truncated,
                        },
                    }
                    self.app.state.external_arr_snapshot_source = SnapshotSource(
                        {"services": [row]}
                    )
                    snapshot = self.get().json()["services"][0]
                    self.assertEqual(snapshot["health"], expected)
                    self.assertEqual(snapshot["version"], normalized)

        def test_health_count_budget_is_severity_ordered_and_per_service(self):
            self.provision_policy()

            def service(service_id, counts, *, truncated=False):
                return {
                    "id": service_id,
                    "revision": "rev_" + service_id,
                    "label": service_id,
                    "service_key": "radarr",
                    "external": True,
                    "status": "connected",
                    "checked_at": NOW.isoformat(),
                    "health": {
                        "status": "issues",
                        "checked_at": NOW.isoformat(),
                        "counts": {
                            "errors": counts[0],
                            "warnings": counts[1],
                            "notices": counts[2],
                            "other": counts[3],
                        },
                        "truncated": truncated,
                    },
                }

            services = [
                service("srv_under_budget", (60, 39, 1, 0)),
                service("srv_second_budget", (60, 39, 1, 0)),
                service("srv_over_budget", (60, 40, 1, 0)),
                service("srv_errors_over", (101, 2, 0, 0)),
                service("srv_source_truncated", (1, 2, 3, 4), truncated=True),
            ]
            self.app.state.external_arr_snapshot_source = SnapshotSource(
                {"services": services}
            )

            with patch("api.routers.external_arr_status._now_utc", return_value=NOW):
                rows = {row["id"]: row for row in self.get().json()["services"]}

            self.assertEqual(
                rows["srv_under_budget"]["health"]["counts"],
                {"errors": 60, "warnings": 39, "notices": 1, "other": 0},
            )
            self.assertFalse(rows["srv_under_budget"]["health"]["truncated"])
            self.assertEqual(
                rows["srv_second_budget"]["health"]["counts"],
                {"errors": 60, "warnings": 39, "notices": 1, "other": 0},
            )
            self.assertFalse(rows["srv_second_budget"]["health"]["truncated"])
            self.assertEqual(
                rows["srv_over_budget"]["health"]["counts"],
                {"errors": 60, "warnings": 40, "notices": 0, "other": 0},
            )
            self.assertTrue(rows["srv_over_budget"]["health"]["truncated"])
            self.assertEqual(
                rows["srv_errors_over"]["health"]["counts"],
                {"errors": 100, "warnings": 0, "notices": 0, "other": 0},
            )
            self.assertTrue(rows["srv_errors_over"]["health"]["truncated"])
            self.assertEqual(
                rows["srv_source_truncated"]["health"]["counts"],
                {"errors": 1, "warnings": 2, "notices": 3, "other": 4},
            )
            self.assertTrue(rows["srv_source_truncated"]["health"]["truncated"])

    result = unittest.TextTestRunner().run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
    )
    sys.exit(not result.wasSuccessful())
