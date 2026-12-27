import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from tests.test_arrangement_http import Response
from utils import arrangement_http as http
from utils.external_credentials import AccessDenied, CredentialStore, ExternalAccess
from utils.external_enrollment import EnrollmentReceipt
from utils.external_integrations import (
    ExternalIntegrations,
    MappingError,
    MappingRequest,
    MappingUncertain,
)
from utils.external_registry import ExternalRegistry


class ExternalIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for name in ("keys", "registry"):
            (base / name).mkdir(mode=0o700)
        self.registry = ExternalRegistry(base / "registry")
        self.credentials = CredentialStore(base / "keys")
        self.access = ExternalAccess(True, True, manage=True)
        self.now = 0
        self.links = ExternalIntegrations(
            self.registry, self.credentials, clock=lambda: self.now
        )
        self.both = []
        for family in ("radarr", "sonarr"):
            row = self.registry.register(
                family,
                "Movies",
                f"https://{family}.example.org/arr",
                allow_private=True,
            )
            self.credentials.create(
                self.access, row.id, row.revision, family + "-private"
            )
            self.both.append(EnrollmentReceipt(row.id, row.revision, family))
        self.request = MappingRequest(self.both[0], 7, "/provider/done", "/media/inbox")
        self.selected = self.links.select(self.access, self.both)
        self.client = {
            "id": 7,
            "enable": True,
            "implementation": "Sabnzbd",
            "fields": [
                {"name": "host", "value": "provider.example.org"},
                {"name": "password", "value": "private-marker"},
            ],
        }
        self.clients = [self.client]
        self.row = {
            "id": 23,
            "host": "provider.example.org",
            "remotePath": "/provider/done",
            "localPath": "/media/inbox",
        }
        self.mappings = []
        self.family = "radarr"
        self.calls = []
        self.on_post = None
        self.on_read = None
        self.dns = self.enterContext(
            patch.object(http, "_resolve", return_value=["10.0.0.1"])
        )
        self.transport = self.enterContext(patch.object(http, "_PinnedHTTPS"))
        self.transport.return_value.request.side_effect = self.record
        self.transport.return_value.getresponse.side_effect = self.response

    def record(self, method, target, body, headers):
        self.assertEqual(headers["X-Api-Key"], self.family + "-private")
        self.assertEqual(headers["Host"], self.family + ".example.org:443")
        self.calls.append((method, target, json.loads(body) if body else None))

    def response(self):
        method, target, data = self.calls[-1]
        if method == "POST":
            self.assertEqual(target, "/arr/api/v3/remotepathmapping")
            if self.on_post:
                return self.on_post()
            self.mappings.append(dict(data, id=23))
            return Response(201, json.dumps(self.mappings[-1]).encode())
        self.assertEqual(method, "GET")
        if self.on_read:
            self.on_read()
        return Response(
            body=json.dumps(
                {
                    "/arr/api/v3/system/status": {
                        "appName": self.family,
                        "version": "6.2.3",
                    },
                    "/arr/api/v3/downloadclient": self.clients,
                    "/arr/api/v3/remotepathmapping": self.mappings,
                }[target]
            ).encode()
        )

    def preview(self):
        return self.links.preview(self.access, "actor", self.selected, self.request)

    def apply(self, preview, **kwargs):
        return self.links.apply(
            **{
                "access": self.access,
                "principal": "actor",
                "selection": self.selected,
                "change": self.request,
                "confirmation": preview.confirmation,
                "consent": True,
                **kwargs,
            }
        )

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def test_extended_families_are_not_arr_integration_targets(self):
        from utils.external_families import ARR_ACTIVITY, FAMILIES

        with patch.object(self.credentials, "use", side_effect=AssertionError):
            for family in set(FAMILIES) - set(ARR_ACTIVITY):
                row = self.registry.register(
                    family, "Private", f"https://{family}.example.org"
                )
                ref = EnrollmentReceipt(row.id, row.revision, family)
                with self.assertRaises(MappingError):
                    self.links.select(self.access, [ref])
                with self.assertRaises(MappingError):
                    self.links.select(self.access, [*self.both, ref])
            self.assertEqual(
                self.links.select(self.access, self.both), tuple(self.both)
            )

    def test_selection_does_not_enroll_disconnect_or_infer_local_identity(self):
        saved = self.registry.list()
        self.assertEqual(self.selected, tuple(self.both))
        with patch.object(self.registry, "list", side_effect=AssertionError):
            self.assertEqual(self.links.select(self.access, []), ())
        self.assertEqual(
            self.links.select(self.access, self.both[1:]), tuple(self.both[1:])
        )
        for items in (
            [self.both[0]] * 2,
            [replace(self.both[0], service_key="sonarr")],
            ["radarr.Movies"],
            [{"id": self.both[0].id}],
            None,
        ):
            with self.assertRaises(MappingError):
                self.links.select(self.access, items)
        self.assertEqual(self.registry.list(), saved)
        self.dns.assert_not_called()

    def test_preview_is_read_only_apply_adds_only_the_reviewed_mapping(self):
        other = dict(self.row, id=9, remotePath="/provider/done2", localPath="/keep")
        self.mappings = [other.copy()]
        preview = self.preview()
        self.assertEqual(preview.action, "create")
        self.assertEqual(preview.change, self.request)
        self.assertEqual(self.writes(), [])
        self.assertNotIn(preview.confirmation, repr(preview))
        result = self.apply(preview)
        self.assertEqual((result.outcome, result.mapping_id), ("created", 23))
        self.assertFalse(result.storage_verified)
        self.assertFalse(result.import_verified)
        self.assertEqual(
            self.writes(),
            [
                (
                    "POST",
                    "/arr/api/v3/remotepathmapping",
                    {k: v for k, v in self.row.items() if k != "id"},
                )
            ],
        )
        self.assertEqual(self.mappings, [other, self.row])
        self.assertEqual(self.calls[-1][:2], ("GET", "/arr/api/v3/remotepathmapping"))
        self.assertNotIn("private-marker", repr((result, preview)))
        self.assertNotIn("example.org", repr((result, preview)))
        self.mappings[-1]["localPath"] += "/"
        present = self.preview()
        self.assertEqual(present.action, "already_present")
        self.assertEqual(self.apply(present).outcome, "already_present")
        self.assertEqual(len(self.writes()), 1)

    def test_per_consumer_routing(self):
        self.family = "sonarr"
        self.request = replace(
            self.request, reference=self.both[1], local_path="/series/inbox"
        )
        self.apply(self.preview())
        self.assertEqual(self.mappings[0]["localPath"], "/series/inbox")
        self.assertEqual(len(self.writes()), 1)

    def test_authorization_and_inputs_before_storage_or_network(self):
        with patch.object(self.registry, "list", side_effect=AssertionError):
            for access in (
                ExternalAccess(),
                ExternalAccess(True, True, inspect=True),
                ExternalAccess(False, True, manage=True),
                ExternalAccess(True, False, manage=True),
            ):
                with self.assertRaises(AccessDenied):
                    self.links.preview(access, "actor", self.selected, self.request)
                with self.assertRaises(AccessDenied):
                    self.links.apply(
                        access,
                        "actor",
                        self.selected,
                        self.request,
                        "test",
                        consent=True,
                    )
            for path in (
                "/",
                "local",
                "/a/../path",
                "/a/./b",
                "//other",
                "/a\nb",
                "/a//b",
            ):
                with self.assertRaises(MappingError):
                    self.links.preview(
                        self.access,
                        "actor",
                        self.selected,
                        replace(self.request, remote_path=path),
                    )
        self.dns.assert_not_called()

    def test_consent_bound_to_actor_selection_and_inputs_expires_and_is_single_use(
        self,
    ):
        preview = self.preview()
        self.calls.clear()
        for overrides in (
            {"consent": 1},
            {"consent": False},
            {"principal": "other"},
            {"selection": [self.both[0]]},
            {"selection": [self.both[1]]},
            {"change": replace(self.request, client_id=9)},
            {"change": replace(self.request, remote_path="/different")},
            {"change": replace(self.request, local_path="/different")},
            {"change": replace(self.request, reference=self.both[1])},
        ):
            with self.assertRaises(MappingError):
                self.apply(preview, **overrides)
        self.now = 300
        with self.assertRaises(MappingError):
            self.apply(preview)
        self.assertEqual(self.calls, [])
        preview = self.preview()
        self.apply(preview)
        with self.assertRaises(MappingError):
            self.apply(preview)
        self.assertEqual(len(self.writes()), 1)

    def test_drift_during_approval_is_not_a_license_to_write(self):
        preview = self.preview()
        self.client["fields"].append({"name": "port", "value": 8443})
        with self.assertRaises(MappingError):
            self.apply(preview)
        preview = self.preview()
        self.mappings.append(dict(self.row, host="other.example.org"))
        with self.assertRaises(MappingError):
            self.apply(preview)
        preview = self.preview()
        self.on_read = lambda: setattr(self, "now", 300)
        with self.assertRaises(MappingError):
            self.apply(preview)
        self.assertFalse(self.writes())

    def test_stale_or_unavailable_registration_prevents_use(self):
        preview = self.preview()
        self.calls.clear()
        ref = self.both[1]
        self.registry.rename(ref.id, ref.revision, "Changed")
        with self.assertRaises(MappingError):
            self.apply(preview)
        self.selected = self.both[:1]
        ref = self.both[0]
        self.credentials.revoke(self.access, ref.id, ref.revision)
        with self.assertRaises(MappingError):
            self.preview()
        self.assertEqual(self.calls, [])

    def test_refuse_duplicate_overlapping_or_shared_native_routes(self):
        for mappings in (
            [self.row, dict(self.row, id=2)],
            [dict(self.row, localPath="/other")],
            [dict(self.row, remotePath="/provider")],
            [dict(self.row, remotePath="/provider/done/sub")],
            [dict(self.row, remotePath="/PROVIDER/DONE/")],
            [dict(self.row, id=True)],
        ):
            self.mappings = mappings
            with self.assertRaises(MappingError):
                self.preview()
        self.mappings = []
        for clients in (
            [self.client, dict(self.client, id=8)],
            [dict(self.client, enable=False)],
            [],
            [dict(self.client, id=8)],
        ):
            self.clients = clients
            with self.assertRaises(MappingError):
                self.preview()
        self.assertFalse(self.writes())

    def test_no_write_when_server_identity_or_response_invalid(self):
        for response in (
            Response(body=b'{"appName":"Sonarr","version":"6.1"}'),
            Response(302, headers=[("Location", "https://other.example.org")]),
            Response(401),
            Response(206),
            Response(body=b"x" * 270000),
            TimeoutError("private-marker"),
        ):
            with (
                patch.object(
                    self.transport.return_value, "getresponse", side_effect=[response]
                ),
                self.assertRaises(MappingError) as caught,
            ):
                self.preview()
            self.assertIsNone(caught.exception.__context__)
            self.assertNotIn("private-marker", str(caught.exception))
        self.assertFalse(self.writes())

    def test_timeout_or_failed_readback_is_indeterminate_without_retry(self):
        def timeout():
            raise TimeoutError("private-marker")

        def wrong_id():
            self.mappings.append(self.row)
            return Response(201, b'{"id":48}')

        for on_post in (
            timeout,
            lambda: Response(500),
            lambda: Response(201, b'{"id":23}'),
            wrong_id,
        ):
            self.calls.clear()
            self.mappings = []
            self.on_post = on_post
            preview = self.preview()
            with self.assertRaises(MappingUncertain) as caught:
                self.apply(preview)
            self.assertIsNone(caught.exception.__context__)
            self.assertNotIn("private-marker", str(caught.exception))
            with self.assertRaises(MappingError):
                self.apply(preview)
            self.assertEqual(len(self.writes()), 1)

    def test_concurrent_review_cannot_duplicate_a_write(self):
        first, second = self.preview(), self.preview()
        entered, release = Event(), Event()

        def paused():
            entered.set()
            self.assertTrue(release.wait(5))
            self.mappings.append(self.row)
            return Response(201, b'{"id":23}')

        self.on_post = paused
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(self.apply, first)
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(MappingError):
                    self.apply(second)
            finally:
                release.set()
            self.assertEqual(task.result(timeout=5).outcome, "created")
        self.assertEqual(len(self.writes()), 1)

    def test_recheck_registration_and_credentials_after_remote_reads(self):
        preview = self.preview()
        ref = self.both[0]
        original = self.credentials.use
        leases = 0

        def use(*args):
            nonlocal leases
            leases += 1
            if leases == 2:
                self.credentials.revoke(self.access, ref.id, ref.revision)
            return original(*args)

        with patch.object(self.credentials, "use", side_effect=use):
            with self.assertRaises(MappingError):
                self.apply(preview)
        self.assertEqual(leases, 2)
        self.assertFalse(self.writes())
