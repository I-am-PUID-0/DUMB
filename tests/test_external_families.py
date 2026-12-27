import json
from unittest import TestCase
from unittest.mock import patch

from tests.test_arrangement_http import Response
from utils import arrangement_http as http
from utils.external_enrollment import Candidate, EnrollmentError, _inspect
from utils.external_families import form_secret, FAMILIES


class FamilyTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(http, "_resolve", return_value=["127.0.0.1"]))
        self.transport = self.enterContext(
            patch.object(http, "_PinnedHTTP")
        ).return_value
        self.calls = []
        self.transport.request.side_effect = (
            lambda method, target, body, headers: self.calls.append(
                (method, target, body, headers)
            )
        )

    def inspect(self, family, *answers):
        self.transport.getresponse.side_effect = [
            (
                value
                if isinstance(value, Response)
                else Response(body=json.dumps(value).encode())
            )
            for value in answers
        ]
        key = "fixture-key"
        if family == "qbittorrent":
            key = form_secret(
                family,
                json.dumps({"username": "sample", "password": "fixture key"}),
                "Example",
            )
        candidate = Candidate(
            family, "Example", "http://media.example.org/service", key, True
        )
        candidate.validate()
        return _inspect(candidate, b"fixture")

    def test_native_auth_and_bounded_identity_checks(self):
        samples = {
            "plex": (
                [
                    {
                        "MediaContainer": {
                            "version": "1.41.0.8-abcdef",
                            "machineIdentifier": "marker",
                        }
                    },
                    {"MediaContainer": {"size": 3}},
                ],
                "1.41.0.8",
                3,
                "X-Plex-Token",
            ),
            "prowlarr": (
                [{"appName": "Prowlarr", "version": "2.1.0"}, []],
                "2.1.0",
                None,
                "X-Api-Key",
            ),
            "whisparr": (
                [
                    {"appName": "Whisparr", "version": "3.2.1"},
                    [{"path": "/private-marker"}],
                ],
                "3.2.1",
                1,
                "X-Api-Key",
            ),
            "lidarr": (
                [{"appName": "Lidarr", "version": "2.1.0"}, []],
                "2.1.0",
                0,
                "X-Api-Key",
            ),
            "jellyfin": (
                [
                    {
                        "ProductName": "Jellyfin Server",
                        "Version": "10.10.0",
                        "Id": "marker",
                    }
                ],
                "10.10.0",
                None,
                "Authorization",
            ),
            "emby": (
                [
                    {"Version": "4.9.0", "Id": "marker"},
                    {"ProductName": "Emby Server", "Id": "marker"},
                ],
                "4.9.0",
                None,
                "X-Emby-Token",
            ),
            "seerr": (
                [{"id": 8}, {"commitTag": "private-marker", "version": "v3.1.0"}],
                "3.1.0",
                None,
                "X-Api-Key",
            ),
            "sabnzbd": (
                [{"queue": {"slots": [], "noofslots": 0, "version": "4.5.2"}}],
                "4.5.2",
                None,
                None,
            ),
        }
        self.assertEqual(
            set(samples), set(FAMILIES) - {"radarr", "sonarr", "qbittorrent"}
        )
        for family, (responses, version, count, header) in samples.items():
            with self.subTest(family=family):
                self.calls.clear()
                result = self.inspect(family, *responses)
                self.assertEqual(result[:2], (version, count))
                self.assertNotIn("marker", repr(result))
                for method, path, body, headers in self.calls:
                    self.assertTrue(path.startswith("/service/"))
                    self.assertNotIn("fixture-key", path)
                    if header:
                        self.assertEqual(method, "GET")
                        if family == "jellyfin":
                            self.assertTrue(headers[header].startswith("MediaBrowser "))
                            self.assertIn('Token="fixture-key"', headers[header])
                            self.assertNotIn("X-Emby-Token", headers)
                        else:
                            self.assertEqual(headers[header], "fixture-key")
                    else:
                        self.assertEqual(method, "POST")
                        self.assertIn(b"mode=queue", body)
                        self.assertIn(b"apikey=fixture-key", body)

    def test_current_media_server_contracts(self):
        jelly = {"productName": "Jellyfin Server", "version": "12.4.0", "id": "fixture"}
        self.assertEqual(self.inspect("jellyfin", jelly)[:2], ("12.4.0", None))
        with self.assertRaises(EnrollmentError):
            self.inspect("jellyfin", dict(jelly, Id="other"))
        emby = {"Id": "fixture", "Version": "4.10.3.0"}
        self.assertEqual(
            self.inspect("emby", emby, emby, Response(body=b"Emby Server"))[:2],
            ("4.10.3.0", None),
        )
        self.assertTrue(self.calls[-1][1].endswith("/System/Ping"))
        with self.assertRaises(EnrollmentError):
            self.inspect("emby", emby, emby, Response(body=b"Jellyfin Server"))
        with self.assertRaises(EnrollmentError):
            self.inspect("emby", emby, dict(emby, Id="other"))
        self.calls.clear()
        with self.assertRaises(EnrollmentError):
            self.inspect("emby", Response(401))
        self.assertEqual(len(self.calls), 1)
        for marker in ('"', ",", "\\"):
            with self.assertRaises(EnrollmentError):
                _inspect(
                    Candidate(
                        "jellyfin",
                        "Media",
                        "http://media.example.org",
                        "x" + marker + "y",
                        True,
                    ),
                    b"fixture",
                )
        self.assertEqual(len(self.calls), 1)

    def test_saved_login_cannot_expose_password_on_a_label_only_edit(self):
        key = form_secret(
            "qbittorrent",
            json.dumps({"username": "reader", "password": "saved secret"}),
            "Movies",
        )
        candidate = Candidate(
            "qbittorrent", "Movies saved secret", "http://media.example.org", key, True
        )
        with self.assertRaises(EnrollmentError):
            _inspect(candidate, b"fixture")
        self.assertEqual(self.calls, [])

    def test_qbittorrent_scoped_session_and_logout(self):
        def login():
            return Response(body=b"Ok.", headers=[("Set-Cookie", "SID=temporary")])

        result = self.inspect(
            "qbittorrent",
            login(),
            Response(body=b"v5.2.0"),
            Response(body=b"2.11.0"),
            Response(),
        )
        self.assertEqual(result[:2], ("5.2.0", None))
        self.assertNotIn("Cookie", self.calls[0][3])
        self.assertIn(b"password=fixture+key", self.calls[0][2])
        self.assertEqual(self.calls[1][3]["Cookie"], "SID=temporary")
        self.assertTrue(self.calls[-1][1].endswith("/auth/logout"))
        with self.assertRaises(EnrollmentError):
            self.inspect("qbittorrent", login(), Response(401), Response())
        self.assertTrue(self.calls[-1][1].endswith("/auth/logout"))
        with self.assertRaises(EnrollmentError):
            self.inspect("qbittorrent", Response(body=b"Ok."))

    def test_wrong_service_or_rejection_never_exposes_upstream_text(self):
        for family in FAMILIES:
            with (
                self.subTest(family=family),
                self.assertRaises(EnrollmentError) as error,
            ):
                self.inspect(family, Response(401, b"private-marker"))
            self.assertNotIn("private-marker", str(error.exception))
        with self.assertRaises(EnrollmentError):
            self.inspect(
                "emby",
                {"ProductName": "Jellyfin Server", "Id": "marker", "Version": "10.9.1"},
            )
        with self.assertRaises(EnrollmentError):
            self.inspect("seerr", {"user": "unknown"}, {"version": "3.0.0"})
        with self.assertRaises(EnrollmentError):
            self.inspect("plex", {"MediaContainer": {"version": "1.0"}})

    def test_scoped_login_supports_new_and_custom_cookie_contracts(self):
        for code, body, name in (
            (204, b"", "QBT_SID_8080"),
            (200, b"Ok.", "CustomSession"),
        ):
            with self.subTest(cookie=name):
                self.calls.clear()
                login = Response(
                    code, body, headers=[("Set-Cookie", name + "=temporary; HttpOnly")]
                )
                result = self.inspect(
                    "qbittorrent",
                    login,
                    Response(body=b"v5.3.2"),
                    Response(body=b"2.11.0"),
                    Response(204),
                )
                self.assertEqual(result[:2], ("5.3.2", None))
                self.assertEqual(self.calls[-1][3]["Cookie"], name + "=temporary")
                self.assertTrue(self.calls[-1][1].endswith("/auth/logout"))
        for code, body in ((200, b"Fails."), (204, b"unexpected")):
            with self.assertRaises(EnrollmentError):
                self.inspect(
                    "qbittorrent",
                    Response(code, body, headers=[("Set-Cookie", "custom=temp")]),
                    Response(204),
                )
            self.assertTrue(self.calls[-1][1].endswith("/auth/logout"))
        with self.assertRaises(EnrollmentError):
            self.inspect("qbittorrent", Response(204))
