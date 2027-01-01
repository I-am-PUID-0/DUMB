"""Synthetic SABnzbd pool evidence; never contact a resolver or a provider."""

import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils.security_bursts import burst_events


def server(name="example", host="192.0.2.1", *, limit=60, port=563, tls=1, enabled=1):
    return (
        f"[[{name}]]\nhost = {host}\nport = {port}\n"
        f"ssl = {tls}\nenable = {enabled}\nconnections = {limit}\n"
        "username = ignored-field\npassword = ignored-field\n"
    )


def sample(count=50):
    common = dict(
        pid=31,
        start_ticks=77,
        user=os.geteuid() or 1234,
        service="Example",
        managed_socket=True,
        sabnzbd_native=True,
        protocol="TCP",
    )
    return [
        dict(
            common,
            direction="listener",
            state="LISTEN",
            scope="unknown",
            endpoint="0.0.0.0",
            port=8085,
        ),
        *(
            dict(
                common,
                scope="public",
                state="ESTABLISHED",
                direction="outbound",
                endpoint="192.0.2.1",
                port=563,
                local_port=40000 + i,
            )
            for i in range(count)
        ),
    ]


class SABnzbdBursts(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.alias = root / "sabnzbd"
        self.actual = root / "data/sabnzbd"
        self.actual.mkdir(parents=True, mode=0o700)
        self.alias.symlink_to(self.actual)
        self.ini = self.actual / "sabnzbd.ini"
        self.uid = os.geteuid() or 1234
        self.config = dict(
            puid=self.uid,
            pgid=os.getegid() or 1234,
            data_root=str(root / "data"),
            sabnzbd=dict(
                enabled=True,
                process_name="Example",
                port=8085,
                config_dir=str(self.alias),
                config_file=str(self.alias / self.ini.name),
            ),
        )
        self.enterContext(
            patch(
                "utils.managed_data_aliases.MANAGED_DATA_ALIASES",
                (("sabnzbd", str(self.alias), "sabnzbd"),),
            )
        )
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError))
        self.write(server())

    def write(self, sections):
        self.ini.write_text(
            "[misc]\nport = 8085\n[servers]\n"
            + sections
            + "[categories]\n[[other]]\nhost = ignored-field\n"
        )
        self.ini.chmod(0o600)
        if not os.geteuid():
            os.chown(self.ini, self.uid, 1234)

    def event(self, rows=None, complete=True):
        [event] = burst_events(self.config, sample(5), rows or sample(), complete)
        rendered = json.dumps(event)
        for protected in ("192.0.2.", "ignored-field", ".invalid", str(self.alias)):
            self.assertNotIn(protected, rendered)
        return event

    def warning(self, rows=None, complete=True):
        event = self.event(rows, complete)
        self.assertEqual(
            (event["rule"], event["severity"]), ("connection-burst", "medium")
        )
        self.assertIn("remediation", event)
        return event

    def test_numeric_pool_matches_only_enabled_tls_endpoints_and_limits(self):
        self.write(
            server()
            + server("secondary", "192.0.2.2", limit=2)
            + server("disabled", "news.invalid", enabled=0)
        )
        rows = sample(62)
        for row in rows[-2:]:
            row["endpoint"] = "192.0.2.2"
        event = self.event(rows)
        self.assertEqual((event["rule"], event["severity"]), ("provider-pool", "info"))
        self.assertIn("SABnzbd", event["summary"])
        self.assertIn("62", event["context"])
        self.assertNotIn("remediation", event)
        self.warning(sample(61))  # Under total capacity but exceeds one server.
        rows[-1]["endpoint"] = "192.0.2.3"
        self.warning(rows)

    def test_hostnames_are_context_not_proof(self):
        self.write(
            server(host="news.invalid", limit=50)
            + server("secondary", "other.invalid", limit=30)
        )
        context = self.warning()["context"]
        self.assertIn("80", context)
        self.assertIn("hostname", context.lower())
        self.assertIn("equals one server limit", context)
        self.assertNotIn("equals one server limit", self.warning(sample(51))["context"])
        self.actual.chmod(0o777)
        self.assertIn("permissions", self.warning()["context"])

    def test_dns_requires_consent_and_trusted_settings_and_keeps_warning(self):
        self.write(
            server(host="news.invalid", limit=50)
            + server("other", "192.0.2.9", limit=10)
        )
        with patch(
            "utils.security_sabnzbd.run_reader",
            return_value=[["192.0.2.1", "192.0.2.2"]],
        ) as check:
            self.warning()
            check.assert_not_called()
            self.config["_security_provider_dns"] = True
            rows = sample()
            rows[-1]["endpoint"] = "192.0.2.2"
            self.assertIn("fit current", self.warning(rows)["context"])
            self.assertEqual(check.call_args.args[1], {"names": ["news.invalid"]})
            self.assertIn("limits differ", self.warning(sample(51))["context"])
            rows[-1]["port"] = 443
            self.assertIn("differs", self.warning(rows)["context"])
            check.side_effect = OSError("private details")
            self.assertNotIn("private details", self.warning()["context"])
            check.reset_mock()
            self.warning(complete=False)
            self.actual.chmod(0o777)
            self.assertIn("permissions", self.warning()["context"])
            check.assert_not_called()

    def test_rejected_settings_or_lookup_explain_why_verification_stopped(self):
        self.write(server(host="news.invalid"))
        self.config["_security_provider_dns"] = True
        with (
            patch("utils.security_pool.os.getgroups", return_value=[]),
            patch("utils.security_pool.subprocess.run") as invoke,
        ):
            self.assertIn("consent", self.warning()["context"])
            invoke.assert_not_called()
            self.config["_dns_permitted"] = lambda: True
            invoke.side_effect = subprocess.TimeoutExpired(["ignored-field"], 1)
            self.assertIn("timed out", self.warning()["context"])
            invoke.assert_called_once()
            self.actual.chmod(0o777)
            self.assertIn("parent directory", self.warning()["context"])
            self.actual.chmod(0o700)
            self.ini.chmod(0o660)
            self.assertIn("settings file", self.warning()["context"])
            self.assertNotIn("parent directory", self.warning()["context"])
            invoke.assert_called_once()
        self.actual.chmod(0o700)
        self.write(server(tls=0))
        self.assertIn("settings", self.warning()["context"])
        self.assertIn("listener", self.warning(sample()[1:])["context"])

    def test_preserves_detection_without_complete_ownership_evidence(self):
        self.warning(complete=False)
        self.warning(sample()[1:])
        self.warning([sample()[0], *sample()])
        for where, changes in [
            (0, {"port": 1234}),
            (0, {"pid": 45}),
            (0, {"sabnzbd_native": False}),
            (-1, {"direction": "inbound"}),
            (-1, {"state": "SYN_SENT"}),
            (-1, {"protocol": "UDP"}),
            (-1, {"user": 0}),
            (-1, {"managed_socket": False}),
            (-1, {"pid": 45}),
            (-1, {"start_ticks": 100}),
            (-1, {"sabnzbd_native": False}),
            (-1, {"rule": "other"}),
            (-1, {"port": 443}),
        ]:
            with self.subTest(changes=changes):
                rows = sample()
                rows[where].update(changes)
                self.warning(rows)
        self.config["sabnzbd"]["enabled"] = False
        self.warning()

    def test_no_file_access_for_non_bursts_guests_or_unverified_services(self):
        with patch("utils.security_sabnzbd._limits", side_effect=AssertionError):
            self.assertEqual(burst_events(self.config, sample(), sample(49), True), [])
            self.assertEqual(burst_events(self.config, [], sample(), True), [])
            self.warning([dict(row, sabnzbd_native=False) for row in sample()])
            self.warning(complete=False)
            self.warning([dict(row, start_ticks=None) for row in sample()])
            self.config["sabnzbd"]["process_name"] = "Other"
            self.warning()
            guest = [dict(row, guest_process="example") for row in sample()]
            [event] = burst_events(self.config, guest[:2], guest, True)
            self.assertEqual(event["rule"], "connection-burst")

    def test_malformed_headers_do_not_silently_truncate_the_pool(self):
        for header in (
            "[broken",
            "[bad]]",
            "[[bad]",
            "[]",
            "[  ]",
            "[servers] text",
            "[Servers]",
            "[ servers ]",
        ):
            with self.subTest(header=header):
                self.write(server() + header + "\n" + server("second", "news.invalid"))
                self.warning()

    def test_quoted_settings_and_inline_comments(self):
        quoted = server(
            host='"192.0.2.1" # example',
            limit="'60' # limit",
            port='"563"',
            tls="'1'",
            enabled='"1"',
        )
        self.write(quoted)
        self.assertEqual(self.event()["rule"], "provider-pool")
        for value in (
            '"192.0.2.1#x"',
            '"192.0.2.1" trailing',
            "'192.0.2.1",
            "192.0.2.1,192.0.2.2",
        ):
            self.write(server(host=value))
            self.warning()

    def test_invalid_ambiguous_and_disabled_pools_retain_warning(self):
        for settings in (
            "",
            server(tls=0),
            server(enabled=0),
            server(limit=0),
            server(limit="5_0"),
            server(port=65536),
            server(limit=65536),
            server() + server(),
            server() + server(name="duplicate-peer"),
            server(name='"unclosed'),
            server() + '"host" = news.invalid\n',
            server() + "Host = news.invalid\n",
            server() + server(name="'example'", host="192.0.2.2"),
            server() + "host = 192.0.2.1\n",
            server() + "[servers]\n",
            server() + 'description = """\n',
            server().replace("enable = 1", ""),
            server().replace("ssl = 1", ""),
            server().replace("host =", "bad ="),
            server() + server("other", "news.invalid"),
        ):
            with self.subTest(length=len(settings)):
                self.write(settings)
                self.warning()

    def test_unsafe_missing_and_changing_settings_never_suppress_findings(self):
        self.ini.chmod(0o666)
        self.assertIn("permissions", self.warning()["context"])
        self.ini.chmod(0o600)
        self.actual.chmod(0o777)
        self.warning()
        self.actual.chmod(0o700)
        hardlink = self.actual / "copy"
        os.link(self.ini, hardlink)
        self.warning()
        self.ini.unlink()
        self.warning()
        self.ini.symlink_to(hardlink)
        self.warning()
        self.ini.unlink()
        os.mkfifo(self.ini)
        self.warning()
        self.ini.unlink()
        self.write(server())
        with patch(
            "utils.security_targets.binding",
            side_effect=PermissionError("ignored-field"),
        ):
            self.warning()
        with patch(
            "utils.security_sabnzbd._excluded_mounts", return_value={self.actual}
        ):
            self.warning()
        self.ini.write_bytes(b"\xff")
        self.warning()
        self.ini.write_bytes(b"#" * 524289)
        self.warning()
        self.write(server())
        self.config["data_root"] = str(self.alias.parent / "different")
        self.warning()

    def test_numeric_ipv6_matching_does_not_require_name_resolution(self):
        self.write(server(host="2001:db8::20"))
        rows = sample()
        for row in rows[1:]:
            row.update(protocol="TCP6", endpoint="2001:db8:0:0::20")
        self.assertEqual(self.event(rows)["rule"], "provider-pool")
