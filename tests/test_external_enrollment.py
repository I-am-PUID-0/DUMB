import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from utils import arrangement_http as http
from utils.external_credentials import (
    AccessDenied,
    CredentialStore,
    ExternalAccess,
    CredentialError,
    CredentialCommitUncertain,
)
from utils.external_enrollment import Candidate, Enrollment, EnrollmentError
from utils.external_registry import (
    ExternalRegistry,
    InvalidRegistration,
    RegistryConflict,
    RegistryCommitUncertain,
    RegistryUnavailable,
)
from utils.arrangement_connections import schema_fields
from tests.test_arrangement_http import Response


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.keys, self.metadata = base / "keys", base / "metadata"
        self.keys.mkdir(mode=0o700)
        self.metadata.mkdir(mode=0o700)
        self.registry = ExternalRegistry(self.metadata)
        self.store = CredentialStore(self.keys)
        self.now = 10
        self.service = Enrollment(self.registry, self.store, clock=lambda: self.now)
        self.access = ExternalAccess(auth_enabled=True, session_valid=True, manage=True)
        self.candidate = Candidate(
            "radarr", "Movies", "https://media.example.org/arr", "private-marker"
        )
        self.status = {"appName": "Radarr", "version": "6.2.0.123"}
        self.roots = [{"path": "/private-marker"}]
        self.dns = self.enterContext(
            patch.object(http, "_resolve", return_value=["10.0.0.1"])
        )
        self.transport = self.enterContext(patch.object(http, "_PinnedHTTPS"))
        self.candidate = replace(self.candidate, allow_private=True)
        self.requests = []
        self.transport.return_value.request.side_effect = self.record
        self.transport.return_value.getresponse.side_effect = self.response

    def record(self, method, target, body, headers):
        self.assertEqual(method, "GET")
        self.assertIsNone(body)
        self.assertEqual(headers["X-Api-Key"], self.candidate.api_key)
        self.requests.append(target)

    def response(self):
        data = {
            "/arr/api/v3/system/status": self.status,
            "/arr/api/v3/rootfolder": self.roots,
        }
        return Response(body=json.dumps(data[self.requests[-1]]).encode())

    def preview(self):
        return self.service.preview(self.access, "operator", self.candidate)

    def confirm(self, preview):
        return self.service.confirm(
            self.access, "operator", self.candidate, preview.confirmation
        )

    def test_read_only_preview_then_explicit_admission_survives_restart(self):
        preview = self.preview()
        self.assertEqual(
            (preview.service_key, preview.version, preview.root_count),
            ("radarr", "6.2.0.123", 1),
        )
        for value in (repr(preview), repr(self.candidate)):
            self.assertNotIn("private-marker", value)
            self.assertNotIn("example.org", value)
            self.assertNotIn(preview.confirmation, value)
        self.assertEqual(list(self.metadata.iterdir()), [])
        self.assertEqual(list(self.keys.iterdir()), [])
        instance = self.confirm(preview)
        self.assertEqual(
            self.requests, ["/arr/api/v3/system/status", "/arr/api/v3/rootfolder"] * 2
        )
        (row,) = ExternalRegistry(self.metadata).list()
        self.assertEqual(row.id, instance.id)
        self.assertEqual(row.revision, instance.revision)
        self.assertNotIn("example.org", repr(instance))
        self.assertTrue(
            CredentialStore(self.keys).is_current(self.access, row.id, row.revision)
        )
        self.assertNotIn("private-marker", next(self.metadata.iterdir()).read_text())
        config = {"radarr": {"instances": {"Movies": {"enabled": True}}}}
        fields = schema_fields({"id": "seerr"}, config, {})
        options = next(
            field["options"]
            for field in fields
            if field["key"] == "seerr::arr_instances"
        )
        self.assertEqual(
            options, [{"value": "radarr.Movies", "label": "Radarr — Movies"}]
        )
        self.assertNotEqual(instance.id, "Movies")
        with self.assertRaises(RegistryConflict):
            self.confirm(self.preview())
        self.assertEqual(len(list(self.keys.iterdir())), 1)

    def test_refuse_before_reads_and_network(self):
        for access in (
            ExternalAccess(),
            replace(self.access, auth_enabled=False),
            replace(self.access, session_valid=False),
            replace(self.access, manage=False, inspect=True),
        ):
            with self.assertRaises(AccessDenied):
                self.service.preview(access, "operator", self.candidate)
            with self.assertRaises(AccessDenied):
                self.service.confirm(access, "operator", self.candidate, "missing")
        for change in (
            {"api_key": "invalid\nkey"},
            {"url": "https://user@media.example.org"},
            {"url": "file:///config"},
            {"service_key": "other"},
        ):
            with self.assertRaises((InvalidRegistration, EnrollmentError)):
                self.service.preview(
                    self.access, "operator", replace(self.candidate, **change)
                )
        self.dns.assert_not_called()
        self.assertEqual(list(self.metadata.iterdir()), [])
        self.assertEqual(list(self.keys.iterdir()), [])

    def test_network_boundaries_and_redacted_failures(self):
        self.candidate = replace(self.candidate, allow_private=False)
        with self.assertRaises(EnrollmentError):
            self.preview()
        self.transport.assert_not_called()
        self.candidate = replace(self.candidate, allow_private=True)
        for response in (
            Response(302, headers=[("Location", "https://other.example.org")]),
            Response(401),
            Response(403),
            Response(500),
            Response(body=b"private-marker"),
            Response(body=b"x" * 270000),
            TimeoutError("private-marker"),
        ):
            self.transport.return_value.getresponse.side_effect = [response]
            with self.assertRaises(EnrollmentError) as ctx:
                self.preview()
            self.assertIsNone(ctx.exception.__context__)
            self.assertNotIn("private-marker", str(ctx.exception))
        self.assertEqual(len(self.requests), 7)
        self.assertEqual(self.registry.list(), ())

    def test_review_requires_same_actor_candidate_and_current_grant(self):
        preview = self.preview()
        for change in (
            {"label": "Other"},
            {"api_key": "changed"},
            {"allow_private": False},
            {"verify_tls": False},
            {"url": "https://other.example.org"},
            {"service_key": "sonarr"},
        ):
            with self.assertRaises(EnrollmentError):
                self.service.confirm(
                    self.access,
                    "operator",
                    replace(self.candidate, **change),
                    preview.confirmation,
                )
        with self.assertRaises(EnrollmentError):
            self.service.confirm(
                self.access, "another", self.candidate, preview.confirmation
            )
        with self.assertRaises(AccessDenied):
            self.service.confirm(
                ExternalAccess(), "operator", self.candidate, preview.confirmation
            )
        with self.assertRaises(EnrollmentError):
            Enrollment(self.registry, self.store).confirm(
                self.access, "operator", self.candidate, preview.confirmation
            )
        self.now += 300
        with self.assertRaises(EnrollmentError):
            self.confirm(preview)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.registry.list(), ())

    def test_sonarr_and_identity_changes_on_confirmation(self):
        self.candidate = replace(self.candidate, service_key="sonarr")
        with self.assertRaises(EnrollmentError):
            self.preview()
        self.status = {"appName": "Sonarr", "version": "4.0.1"}
        preview = self.preview()
        self.status["version"] = "4.0.2"
        with self.assertRaises(EnrollmentError):
            self.confirm(preview)
        with self.assertRaises(EnrollmentError):
            self.confirm(preview)
        self.roots = [{}]
        with self.assertRaises(EnrollmentError):
            self.preview()
        self.roots = []
        instance = self.confirm(self.preview())
        self.assertEqual(instance.service_key, "sonarr")

    def test_two_confirmations_only_consume_one_ticket(self):
        preview = self.preview()

        def confirm(_):
            try:
                return self.confirm(preview)
            except EnrollmentError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(confirm, range(2)))
        self.assertEqual(results.count(None), 1)
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(len(self.registry.list()), 1)

    def test_storage_failure_cannot_publish_an_incomplete_enrollment(self):
        preview = self.preview()
        with (
            patch.object(self.store, "create", side_effect=CredentialError),
            self.assertRaises(CredentialError),
        ):
            self.confirm(preview)
        self.assertEqual(self.registry.list(), ())
        original = os.replace

        def fail_metadata(src, dst, **kwargs):
            if dst == "external-instances.json":
                raise OSError()
            return original(src, dst, **kwargs)

        with (
            patch("os.replace", side_effect=fail_metadata),
            self.assertRaises(RegistryUnavailable),
        ):
            self.confirm(self.preview())
        self.assertEqual(ExternalRegistry(self.metadata).list(), ())
        (record,) = self.keys.rglob("credential.json")
        self.assertNotIn("private-marker", record.read_text())

    def test_expiry_while_waiting_for_the_registry_lock(self):
        original = self.registry.register

        def delayed(*args, **kwargs):
            self.now += 300
            return original(*args, **kwargs)

        with (
            patch.object(self.registry, "register", side_effect=delayed),
            self.assertRaises(EnrollmentError),
        ):
            self.confirm(self.preview())
        self.assertFalse(list(self.keys.iterdir()))
        self.assertFalse(list(self.metadata.iterdir()))

    def test_commit_rechecks_observed_identity_and_session(self):
        for response in (
            Response(206, body=json.dumps(self.status).encode()),
            Response(401),
        ):
            preview = self.preview()
            with (
                patch.object(
                    self.transport.return_value, "getresponse", side_effect=[response]
                ),
                self.assertRaises(EnrollmentError),
            ):
                self.confirm(preview)
            with self.assertRaises(EnrollmentError):
                self.confirm(preview)
        preview = self.preview()
        self.roots[0]["path"] = "/other"
        with self.assertRaises(EnrollmentError):
            self.confirm(preview)
        preview = self.preview()
        self.status["instanceName"] = "Changed"
        with self.assertRaises(EnrollmentError):
            self.confirm(preview)
        self.assertFalse(list(self.keys.iterdir()))
        self.assertEqual(self.registry.list(), ())

    def test_uncertain_credential_commit_is_compensated_or_reported(self):
        original = os.fsync
        for persistent in (False, True):
            failed = False

            def fail_key_directory(fd):
                nonlocal failed
                path = Path(os.readlink(f"/proc/self/fd/{fd}"))
                if path.parent == self.keys and (persistent or not failed):
                    failed = True
                    raise OSError()
                return original(fd)

            with (
                patch("os.fsync", side_effect=fail_key_directory),
                self.assertRaises(CredentialError) as ctx,
            ):
                self.confirm(self.preview())
            self.assertTrue(failed)
            self.assertEqual(ExternalRegistry(self.metadata).list(), ())
            if persistent:
                self.assertIsInstance(ctx.exception, CredentialCommitUncertain)
                self.assertNotIn("private-marker", str(ctx.exception))
                self.assertTrue(
                    any(path.name in str(ctx.exception) for path in self.keys.iterdir())
                )
            else:
                (record,) = self.keys.rglob("credential.json")
                self.assertNotIn("private-marker", record.read_text())

    def test_metadata_commit_uncertainty_preserves_published_key_on_reopen(self):
        original = os.fsync

        def fail_metadata_directory(fd):
            if (self.metadata / "external-instances.json").exists() and Path(
                os.readlink(f"/proc/self/fd/{fd}")
            ) == self.metadata:
                raise OSError()
            return original(fd)

        with (
            patch("os.fsync", side_effect=fail_metadata_directory),
            self.assertRaises(RegistryCommitUncertain),
        ):
            self.confirm(self.preview())
        (row,) = ExternalRegistry(self.metadata).list()
        self.assertTrue(
            CredentialStore(self.keys).is_current(self.access, row.id, row.revision)
        )

    def test_review_window_is_bounded_and_recovers_after_expiry(self):
        with patch(
            "utils.external_enrollment._inspect", return_value=("6.0", 0, b"fixture")
        ):
            reviews = [self.preview() for _ in range(64)]
            with self.assertRaises(EnrollmentError):
                self.preview()
            self.now += 300
            replacement = self.preview()
            with self.assertRaises(EnrollmentError):
                self.confirm(reviews[0])
            self.confirm(replacement)
        self.assertEqual(len(self.registry.list()), 1)

    def test_rejected_identity_and_secret_markers_never_appear_in_errors(self):
        for candidate in (
            replace(self.candidate, service_key="private-marker"),
            replace(self.candidate, url="https://private-marker@media.example.org"),
            replace(self.candidate, api_key="private-marker\n"),
        ):
            with self.assertRaises((EnrollmentError, InvalidRegistration)) as ctx:
                self.service.preview(self.access, "operator", candidate)
            self.assertNotIn("private-marker", repr(candidate))
            self.assertNotIn("private-marker", str(ctx.exception))
            self.assertIsNone(ctx.exception.__context__)
        self.assertFalse(self.requests)

    def test_failed_credential_rollback_identifies_the_unpublished_record(self):
        original = os.replace

        def fail_metadata(src, dst, **kwargs):
            if dst == "external-instances.json":
                raise OSError()
            return original(src, dst, **kwargs)

        with (
            patch("os.replace", side_effect=fail_metadata),
            patch.object(
                self.store, "revoke", side_effect=CredentialError("private-marker")
            ),
            self.assertRaises(RegistryCommitUncertain) as ctx,
        ):
            self.confirm(self.preview())
        (orphan,) = self.keys.iterdir()
        self.assertIn(orphan.name, str(ctx.exception))
        self.assertNotIn("private-marker", str(ctx.exception))
        self.assertIsNone(ctx.exception.__context__.__context__)
        self.assertEqual(ExternalRegistry(self.metadata).list(), ())
