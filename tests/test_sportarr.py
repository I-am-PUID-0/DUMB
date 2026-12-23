import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import defusedxml.ElementTree as ET

from utils import sportarr_settings as sports
from utils.arrangement_plan import project_configuration
from utils.infinidysk_v2_arr_sync import _all_scopes


class SportarrTests(unittest.TestCase):
    def setUp(self):
        self.defaults = json.loads(
            (Path(__file__).resolve().parents[1] / "utils/dumb_config.json").read_text()
        )
        self.origin = "http://127.0.0.1:1867"
        self.records = {"downloadclient": [], "rootfolder": []}
        self.calls = []

    def request(self, origin, key, version, path, method, payload):
        self.assertEqual((origin, key, version), (self.origin, "fixture", ""))
        self.calls.append((method, path))
        if path == "downloadclient/test":
            return {"success": True}
        if method == "GET":
            return self.records[path]
        self.assertEqual(method, "POST")
        row = dict(payload, id=len(self.records[path]) + 1)
        self.records[path].append(row)
        return row

    def test_named_instances_keep_data_and_categories_separate(self):
        self.assertFalse(self.defaults["sportarr"]["instances"]["Default"]["enabled"])
        payload = {
            "core_services": [
                {
                    "name": "sportarr",
                    "instance_name": name,
                    "service_options": {
                        "sportarr": {"core_service": "decypharr, infinidysk"}
                    },
                }
                for name in ("Racing", "Football")
            ]
        }
        proposed, resources = project_configuration(
            payload, self.defaults, self.defaults
        )
        self.assertEqual(len(resources), 2)
        self.assertEqual(
            proposed["sportarr"]["instances"]["Racing"]["config_file"],
            "/sportarr/racing/config.xml",
        )
        self.assertEqual(
            {s["category"] for s in _all_scopes(proposed)},
            {"sportarr-racing", "sportarr-football"},
        )

    def test_flat_release_architecture_and_web_assets(self):
        from utils.arr import ArrInstaller, PrebuiltRuntimeError

        tag = "v4.1.17.1127"
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "Sportarr"
            directory.mkdir()
            binary = directory / "Sportarr"
            binary.touch()
            installer = ArrInstaller("sportarr", install_dir=tmp, release_selector=tag)
            with (
                patch.object(installer, "_program_version", return_value=tag[1:]),
                patch("utils.arr.Downloader") as downloader,
                patch("utils.arr.platform.libc_ver", return_value=("glibc", "")),
            ):
                client = downloader.return_value
                client.fetch_github_release_info.return_value = (
                    {"tag_name": tag},
                    None,
                )
                client.find_asset_download_url.return_value = (
                    "https://example.org/release",
                    1,
                )
                for machine, arch in (
                    ("aarch64", "linux-arm64"),
                    ("x86_64", "linux-x64"),
                ):
                    with patch("utils.arr.platform.machine", return_value=machine):
                        identity = installer._resolve_runtime_release()
                        self.assertEqual(identity["version"], tag[1:])
                        client.find_asset_download_url.assert_called_with(
                            {"tag_name": tag}, arch
                        )
                with self.assertRaisesRegex(PrebuiltRuntimeError, "web application"):
                    installer._probe_runtime_release(directory, identity)
                (directory / "wwwroot").mkdir()
                (directory / "wwwroot" / "index.html").touch()
                with patch.object(installer, "_native_help_probe") as probe:
                    installer._probe_runtime_release(directory, identity)
                    probe.assert_called_once_with(directory, binary)

    def test_persistent_api_key_and_native_auth_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.xml"
            path.write_text(
                "<Config><AuthenticationMethod>Forms</AuthenticationMethod></Config>"
            )
            sports.prepare_config(path)
            first = path.read_bytes()
            sports.prepare_config(path)
            self.assertEqual(path.read_bytes(), first)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(ET.parse(path).findtext("AuthenticationMethod"), "Forms")
            self.assertEqual(len(ET.parse(path).findtext("ApiKey")), 32)

    def test_repeated_combined_reconciliation_and_conflicts(self):
        with patch.object(sports, "_request", side_effect=self.request):
            for first in (True, False):
                for provider, options in [
                    ("decypharr", dict(root="/example/sports")),
                    (
                        "decypharr",
                        dict(
                            port=8282,
                            category="sportarr:Sports",
                            usenet=True,
                            api_key="example",
                        ),
                    ),
                    (
                        "infinidysk",
                        dict(port=8080, api_key="example", category="sportarr-sports"),
                    ),
                    (
                        "altmount",
                        dict(port=8088, api_key="example", category="sportarr:Sports"),
                    ),
                ]:
                    result = sports.provision(
                        self.defaults, self.origin, "fixture", provider, **options
                    )
                    self.assertEqual(result.verification, "passed")
                    self.assertEqual(result.changed, first)
                    self.assertNotIn("fixture", repr(result))
            clients = self.records["downloadclient"]
            self.assertEqual([row["type"] for row in clients], [7, 8, 9, 5])
            self.assertTrue(
                all(
                    row["postImportMode"] == 3 and not row["removeCompletedDownloads"]
                    for row in clients
                )
            )
            self.assertEqual(clients[0]["username"], self.origin)
            self.assertEqual(clients[1]["urlBase"], "/sabnzbd")
            self.assertEqual(clients[1]["apiKey"], "example")
            self.assertEqual(clients[2]["apiKey"], "example")
            clients[0]["enabled"] = False
            self.calls.clear()
            result = sports.provision(
                self.defaults,
                self.origin,
                "fixture",
                "decypharr",
                port=8282,
                category="sportarr:Sports",
            )
            self.assertEqual(result.execution, "waiting_input")
            self.assertEqual(self.calls, [("GET", "downloadclient")])

    def test_failed_connection_does_not_create_or_leak(self):
        with patch.object(
            sports, "_request", side_effect=[[], ValueError("private response")]
        ) as request:
            result = sports.provision(
                self.defaults,
                self.origin,
                "fixture",
                "infinidysk",
                port=8080,
                category="sportarr-sports",
                api_key="example",
            )
            self.assertEqual(result.execution, "failed")
            self.assertNotIn("private response", repr(result))
            self.assertEqual(request.call_count, 2)
