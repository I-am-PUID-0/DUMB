from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from tests import test_external_integrations as native
from utils.external_activity import activity, StaleView, ViewUnavailable
from utils.external_credentials import AccessDenied


class ExternalActivityTests(unittest.TestCase):
    def setUp(self):
        fixture = native.ExternalIntegrationTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        self.access = replace(fixture.access, activity=True)
        self.ref = fixture.both[0]
        self.calls = []
        self.documents = {
            "/arr/api/v3/system/status": {"appName": "Radarr", "version": "6.0.0"},
            "/arr/api/v3/rootfolder": [{"path": "/private-marker", "accessible": True}],
            "/arr/api/v3/queue?page=1&pageSize=50": {
                "totalRecords": 70,
                "records": [
                    {"status": "downloading", "title": "private-marker"},
                    {"status": "other-state"},
                ],
            },
        }
        fixture.transport.return_value.request.side_effect = self.record
        fixture.transport.return_value.getresponse.side_effect = self.respond

    def record(self, method, target, body, headers):
        self.calls.append((method, target, headers))

    def respond(self):
        return native.Response(
            200,
            json.dumps(self.documents[self.calls[-1][1]]).encode(),
            [("Set-Cookie", "session=private-marker")],
        )

    def load(self):
        return activity(
            self.access,
            self.fixture.registry,
            self.fixture.credentials,
            self.ref.id,
            self.ref.revision,
        )

    def test_bounded_read_only_projection(self):
        view = self.load()
        self.assertEqual(view["library"], {"roots": 1, "accessible": 1})
        self.assertEqual(
            view["queue"],
            dict(total=70, sampled=2, downloading=1, queued=0, paused=0, other=1),
        )
        self.assertNotIn("private-marker", str(view))
        self.assertEqual([path for _, path, _ in self.calls], list(self.documents))
        for method, _, headers in self.calls:
            self.assertEqual(method, "GET")
            self.assertNotIn("Cookie", headers)
            self.assertNotIn("Authorization", headers)
        self.documents["/arr/api/v3/rootfolder"] = [{"path": "/private-marker"}]
        self.assertIsNone(self.load()["library"]["accessible"])

    def test_denied_before_lookup(self):
        with patch.object(self.fixture.registry, "list", side_effect=AssertionError):
            self.access = replace(self.access, manage=False)
            with self.assertRaises(AccessDenied):
                self.load()
            self.access = self.fixture.access
            with self.assertRaises(ViewUnavailable):
                self.load()
        self.assertFalse(self.calls)

    def test_stale_or_retired_instance_cannot_be_viewed(self):
        old = self.ref
        self.ref = replace(old, revision="changed")
        with self.assertRaises(StaleView):
            self.load()
        self.ref = old
        self.fixture.credentials.revoke(self.access, old.id, old.revision)
        with self.assertRaises(ViewUnavailable):
            self.load()
        self.assertFalse(self.calls)

    def test_no_redirect_or_untrusted_payload_passes_through(self):
        for status in (302, 401, 403, 500):
            self.fixture.transport.return_value.getresponse.side_effect = [
                native.Response(status, b"private-marker")
            ]
            with self.assertRaises(ViewUnavailable) as caught:
                self.load()
            self.assertNotIn("private-marker", str(caught.exception))
        self.assertEqual(len(self.calls), 4)
        self.fixture.transport.return_value.getresponse.side_effect = self.respond
        for path in list(self.documents):
            with (
                patch.dict(self.documents, {path: {"other": "private-marker"}}),
                self.assertRaises(ViewUnavailable),
            ):
                self.load()

    def test_credentials_use_only_registry_owned_identifiers(self):
        class RequestValue(str):
            pass

        self.ref = replace(
            self.ref,
            id=RequestValue(self.ref.id),
            revision=RequestValue(self.ref.revision),
        )
        store = self.fixture.credentials
        with (
            patch.object(store, "use", wraps=store.use) as use,
            patch.object(store, "is_current", wraps=store.is_current) as check,
        ):
            self.load()
        for method in (use, check):
            _, identifier, revision, *_ = method.call_args.args
            self.assertEqual((identifier, revision), (self.ref.id, self.ref.revision))
            self.assertIsNot(identifier, self.ref.id)
            self.assertIsNot(revision, self.ref.revision)
        with patch.object(store, "use", side_effect=AssertionError):
            self.ref = replace(self.ref, id="not-an-enrollment")
            with self.assertRaises(StaleView):
                self.load()
