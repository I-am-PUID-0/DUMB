"""Synthetic namespace fixtures. Never enumerate the test runner's processes."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from utils import security_collectors as collectors
from utils.security_inventory import Inventory
from utils.security_descriptor_probe import read_links

PROFILE = {
    "puid": 1234,
    "pgid": 1234,
    "dumb": {"api_service": {"host": "127.0.0.1", "port": 8000}},
    "plex": {"enabled": True, "process_name": "Plex", "port": 32400},
    "postgres": {
        "enabled": True,
        "process_name": "DB",
        "host": "0.0.0.0",
        "port": 5432,
    },
    "sonarr": {
        "instances": {
            "Example": {
                "enabled": True,
                "process_name": "TV",
                "port": 8989,
                "config_file": "/example/ignored/private/settings.ini",
                "pinned_version": "3.1.0",
            }
        }
    },
}


class Processes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.proc = Path(temp.name)
        self.managed = {}
        (self.proc / "stat").write_text("btime 1000\n")
        self.net = self.proc / "self/net"
        self.net.mkdir(parents=True)
        for protocol in ("tcp", "udp", "tcp6", "udp6"):
            (self.net / protocol).write_text("header\n")
        self.process(1, 0, "tini")
        self.process(2, 1, "python")

    def process(self, pid, parent, executable, *, uid=1234, group="/", service=None):
        path = self.proc / str(pid)
        (path / "fd").mkdir(parents=True)
        (path / "ns").mkdir()
        (path / "ns/mnt").symlink_to(self.proc / "stat")
        task = path / "task" / str(pid)
        task.mkdir(parents=True)
        (task / "children").write_text("")
        if parent:
            parent_file = self.proc / str(parent) / "task" / str(parent) / "children"
            with parent_file.open("a") as f:
                f.write(f"{pid} ")
        (path / "stat").write_text(
            f"{pid} (sensitive ) label) S {parent} " + "0 " * 17 + f"{pid} 0 0"
        )
        (path / "cgroup").write_text(f"0::{group}")
        (path / "status").write_text(f"Uid: 0 {uid}\nGid: 0 1234\nCapEff: 00000000\n")
        (path / "cmdline").write_text("do-not-read-this")
        (path / "exe").symlink_to("/example/ignored/" + executable)
        if service:
            self.managed[pid] = dict(
                name=service,
                start_time=1001,
                process_obj=SimpleNamespace(pid=pid, returncode=None),
            )
        return path

    def inventory(self, docker=True):
        return Inventory(PROFILE, self.managed, self.proc, 2, docker)

    def endpoint(
        self,
        pid,
        inode,
        *,
        proto="tcp",
        status="01",
        local="0100007F:C001",
        peer="0100007F:1F90",
    ):
        if pid:
            (self.proc / str(pid) / "fd" / str(inode)).symlink_to(f"socket:[{inode}]")
        with (self.net / proto).open("a") as table:
            table.write(f"1: {local} {peer} {status} 0 0 0 0 0 {inode} 1\n")

    def test_host_mode_discards_foreign_processes_and_sockets(self):
        self.process(3, 2, "Sonarr", service="TV")
        self.process(4, 1, "idle")
        self.process(5, 1, "foreign", group="/other")
        self.endpoint(5, 500, peer="010200C0:01BB")
        self.endpoint(None, 900, peer="020200C0:01BB")
        self.endpoint(4, 42)
        for i in range(100, 170):
            self.endpoint(3, i)
        source = self.inventory()
        rows = source.scan(True, {})
        network = source.network()
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(network), 71)
        self.assertEqual(source.rows[4]["ownership"], "unrecognized")
        self.assertEqual(source.rows[3]["version"], "3.1.0")
        for forbidden in (
            "192.0.2",
            "foreign",
            "sensitive",
            "do-not-read-this",
            "/example/ignored",
        ):
            self.assertNotIn(forbidden, json.dumps([rows, network]))

    def test_ambiguous_pid_boundary_uses_descendants_only(self):
        self.process(3, 1, "unrelated", service="TV")
        self.process(4, 2, "work")
        self.endpoint(3, 55)
        source = self.inventory(docker=False)
        source.scan(True, {})
        self.assertEqual(set(source.rows), {2, 4})
        self.assertIsNone(source.rows[2]["parent"])
        self.assertEqual(source.network(), [])
        self.assertIn("descendants", str(source.partial))
        self.assertTrue(source.complete)
        source.partial.add("an inspection gap")
        self.assertFalse(source.complete)
        # The Docker marker alone proves nothing with a shared PID namespace.
        (self.proc / "1/exe").unlink()
        (self.proc / "1/exe").symlink_to("/sbin/init")
        self.assertFalse(self.inventory().container)

    def health_probe(self):
        script = self.proc / "healthcheck.py"
        script.write_text("packaged fixture")
        script.chmod(0o644)
        image = Path(sys.executable).resolve()
        path = self.process(3, 0, "python3.11", uid=0)
        (path / "status").write_text("Uid: 0 0\nGid: 0 0\nCapEff: 0000\n")
        (self.proc / "uptime").write_text("1.0 0.0")
        for d in (path, self.proc / "2"):
            (d / "exe").unlink()
            (d / "exe").symlink_to(image)
            (d / "root").symlink_to(self.proc)
            for ns in ("pid", "user", "net"):
                (d / "ns" / ns).symlink_to(self.proc / "stat")
        (path / "fdinfo").mkdir()
        (path / "fd/3").symlink_to(script)
        (path / "fdinfo/3").write_text(
            "flags: 02400000\nlock: 1: FLOCK ADVISORY READ 3 00:00:42 0 EOF\n"
        )
        self.enterContext(patch("utils.security_healthcheck.SCRIPT", script))
        self.enterContext(
            patch(
                "utils.security_healthcheck._trusted",
                side_effect=lambda info: info.st_uid == os.geteuid()
                and not info.st_mode & 0o022,
            )
        )
        return path, script

    def test_packaged_health_check_only_explains_expected_readonly_handle(self):
        path, script = self.health_probe()
        sensitive = {}
        for fd, role in ((4, "controller settings"), (5, "authentication database")):
            leaf = self.proc / f"example-{fd}"
            leaf.touch()
            (path / f"fd/{fd}").symlink_to(leaf)
            (path / f"fdinfo/{fd}").write_text("flags: 02100000\n")
            sensitive[str(leaf)] = ("DUMB", role)
        self.listen(3, 44, 7001)
        self.endpoint(3, 45, peer="08080808:01BB")
        source = self.inventory()
        source.scan(True, sensitive)
        self.assertEqual(source.rows[3]["ownership"], "healthcheck")
        self.assertNotIn("rule", source.rows[3])
        rows = {r["path"]: r for r in source.files(sensitive)}
        self.assertNotIn("rule", rows["controller settings"])
        self.assertIn("read-only", rows["controller settings"]["context"])
        self.assertEqual(
            rows["authentication database"]["rule"], "cross-service-descriptor"
        )
        self.assertEqual(
            {r["rule"] for r in source.network()},
            {"unexpected-listener", "unknown-public-peer"},
        )
        self.assertNotIn(str(script), json.dumps(source.rows))

        def both_flagged():
            self.assertEqual(
                {r["path"]: r.get("rule") for r in source.files(sensitive)},
                {
                    "controller settings": "cross-service-descriptor",
                    "authentication database": "cross-service-descriptor",
                },
            )

        (path / "fdinfo/4").write_text("flags: 02100002\n")
        both_flagged()
        (path / "fdinfo/4").write_text("flags: 02100000\n")
        (path / "fd/3").unlink()
        both_flagged()

    def test_controller_health_check_requires_direct_parent_and_marker(self):
        path, _ = self.health_probe()
        (path / "stat").write_text("3 (probe) S 2 " + "0 " * 17 + "3")
        inv = self.inventory()
        inv.scan(False, {})
        self.assertEqual(inv.rows[3]["ownership"], "healthcheck")
        self.assertIn("Controller-launched", inv.rows[3]["context"])
        (path / "fd/3").unlink()
        inv = self.inventory()
        inv.scan(False, {})
        self.assertEqual(inv.rows[3]["rule"], "unknown-process")
        self.assertIn("no verified service", inv.rows[3]["context"])

    def test_partial_controller_child_does_not_claim_a_missing_receipt(self):
        path = self.process(3, 2, "python")
        for name in ("exe", "status"):
            with self.subTest(missing=name):
                original = path / name
                saved = path / "saved"
                original.rename(saved)
                try:
                    inv = self.inventory()
                    inv.scan(False, {})
                    self.assertEqual(inv.rows[3]["rule"], "unknown-process")
                    self.assertIn("unavailable", inv.rows[3]["context"])
                    self.assertNotIn("no verified service", inv.rows[3]["context"])
                finally:
                    saved.rename(original)

    def test_diagnostic_evidence_does_not_exempt_sockets_or_files(self):
        from utils import security_diagnostics as diagnostics

        path = self.process(3, 2, "python")
        (path / "exe").unlink()
        (path / "exe").symlink_to(Path(sys.executable).resolve())
        leaf = self.proc / "settings"
        leaf.touch()
        (path / "fd/4").symlink_to(leaf)
        sensitive = {str(leaf): ("DUMB", "controller settings")}
        child = SimpleNamespace(pid=3, returncode=None)
        self.listen(3, 44, 7001)
        self.endpoint(3, 45, peer="08080808:01BB")

        def sample():
            inv = self.inventory()
            inv.scan(True, sensitive)
            return inv

        with (
            patch.object(diagnostics.os, "getpid", return_value=2),
            patch.object(diagnostics.time, "monotonic", return_value=10),
            patch.object(diagnostics, "_active", (child, 3, 1234, 1234, 11)),
        ):
            inv = sample()
            self.assertEqual(inv.rows[3]["ownership"], "diagnostic")
            self.assertEqual(
                inv.files(sensitive)[0]["rule"], "cross-service-descriptor"
            )
            self.assertEqual(
                {r["rule"] for r in inv.network()},
                {"unexpected-listener", "unknown-public-peer"},
            )
            child.returncode = 0
            self.assertEqual(sample().rows[3]["rule"], "unknown-process")
            child.returncode = None
            for receipt in (
                (child, 3, 1234, 1234, 10),
                (child, 4, 1234, 1234, 11),
                (child, 3, 0, 1234, 11),
            ):
                with patch.object(diagnostics, "_active", receipt):
                    self.assertEqual(sample().rows[3]["rule"], "unknown-process")
        self.assertEqual(sample().rows[3]["rule"], "unknown-process")

    def test_diagnostic_receipt_ends_on_error_and_requires_real_controller_parent(self):
        import io
        from utils import security_diagnostics as diagnostics

        child = SimpleNamespace(pid=3, returncode=None)
        for parent in (2, 5):
            record = f"3 (test ) worker) S {parent} " + "0 " * 17 + "9"
            with (
                patch("builtins.open", return_value=io.BytesIO(record.encode())),
                patch.object(diagnostics.os, "getpid", return_value=2),
                self.assertRaises(TimeoutError),
            ):
                with diagnostics.storage_probe(child, 1234, 1234, 6):
                    self.assertEqual(diagnostics._active is not None, parent == 2)
                    if parent == 2:
                        self.assertEqual(diagnostics._active[1], 9)
                    raise TimeoutError
            self.assertIsNone(diagnostics._active)
        with patch("builtins.open", side_effect=FileNotFoundError):
            with diagnostics.storage_probe(child, 1234, 1234, 6):
                self.assertIsNone(diagnostics._active)

    def test_unregistered_launch_is_not_trusted_by_name_or_parent_absence(self):
        self.process(3, 0, "node", uid=0)
        inv = self.inventory()
        inv.scan(False, {})
        self.assertEqual(inv.rows[3]["rule"], "unknown-process")
        self.assertIn("Parent not visible", inv.rows[3]["context"])
        self.assertEqual(inv.rows[3]["launch_origin"], "external_candidate")
        self.assertNotIn("do-not-read-this", json.dumps(inv.rows))

    def test_launch_origin_requires_visible_generation_and_preserves_warnings(self):
        self.process(3, 2, "node")
        self.process(4, 3, "psql")
        self.process(5, 0, "node")
        self.process(6, 5, "psql")
        self.process(7, 1, "node")
        self.endpoint(6, 100, peer="01010101:01BB")
        inv = self.inventory()
        inv.scan(True, {})
        for pid, expected in (
            (3, "controller_child"),
            (4, "controller_descendant"),
            (5, "external_candidate"),
            (6, "external_candidate"),
            (7, "unknown"),
        ):
            row = inv.rows[pid]
            self.assertEqual(row["launch_origin"], expected)
            self.assertEqual(row["rule"], "unknown-process")
            self.assertEqual(row["ownership"], "unrecognized")
        [peer] = inv.network()
        self.assertEqual(peer["launch_origin"], "external_candidate")
        self.assertEqual(peer["rule"], "unknown-public-peer")
        self.assertNotIn("do-not-read-this", json.dumps(inv.rows))
        (self.proc / "5/stat").write_text("5 (changed) S 0 " + "0 " * 17 + "999")
        self.assertEqual(inv._process(6)["launch_origin"], "unknown")
        inv.container = False
        self.assertEqual(inv._process(5)["launch_origin"], "unknown")

    def test_healthcheck_read_does_not_mask_a_second_writable_descriptor(self):
        path, _ = self.health_probe()
        leaf = self.proc / "settings"
        leaf.touch()
        for fd, flags in ((4, "02100002"), (5, "02100000")):
            (path / f"fd/{fd}").symlink_to(leaf)
            (path / f"fdinfo/{fd}").write_text(f"flags: {flags}\n")
        sensitive = {str(leaf): ("DUMB", "controller settings")}
        source = self.inventory()
        source.scan(False, sensitive)
        for _ in range(2):
            [row] = source.files(sensitive)
            self.assertEqual(row.get("rule"), "cross-service-descriptor")
            source.holders.reverse()

    def test_literal_descriptor_evidence_survives_inaccessible_mounts(self):
        path = self.process(3, 2, "Sonarr", service="TV")
        config = {"_controller_config_path": "/config/dumb_config.json"}
        (path / "fd/4").symlink_to(config["_controller_config_path"])
        for mount_table in (
            {"return_value": {Path("/config")}},
            {"side_effect": PermissionError},
        ):
            source = self.inventory()
            issues = set()
            with patch.object(collectors, "_excluded_mounts", **mount_table):
                sensitive, checks = collectors._descriptor_targets(config, issues)
            self.assertTrue(issues)
            source.scan(False, sensitive)
            [observed] = collectors._verified_files(source, sensitive, checks, issues)
            self.assertEqual(observed["rule"], "cross-service-descriptor")
            self.assertEqual(observed["path"], "controller settings")

    def test_shared_service_config_does_not_make_a_co_owner_an_intruder(self):
        path = self.process(3, 2, "rclone", service="Second")
        other = self.process(4, 2, "Sonarr", service="TV")
        common = self.proc / "rclone.config"
        common.touch()
        for target in (path, other):
            (target / "fd/7").symlink_to(common)
        config = {
            **PROFILE,
            "rclone": {
                "instances": {
                    name: dict(enabled=True, process_name=name, config_file=str(common))
                    for name in ("First", "Second")
                }
            },
        }
        source = Inventory(config, self.managed, self.proc, 2, True)
        issues = set()
        sensitive, checks = collectors._descriptor_targets(config, issues)
        source.scan(False, sensitive)
        rows = {
            r["pid"]: r
            for r in collectors._verified_files(source, sensitive, checks, issues)
        }
        self.assertNotIn("rule", rows[3])
        self.assertEqual(rows[3]["owner"], "Second")
        self.assertEqual(rows[4]["rule"], "cross-service-descriptor")
        self.assertNotIn(str(common), json.dumps(rows))

    def test_untrusted_marker_and_lookalikes_are_not_health_checks(self):
        path, script = self.health_probe()

        def rejected():
            source = self.inventory()
            source.scan(False, {})
            self.assertEqual(source.rows[3]["ownership"], "unrecognized")
            self.assertIn(source.rows[3]["rule"], {"unknown-process", "unusual-image"})

        for file, bad in (
            (path / "fdinfo/3", "flags: 02400000\n"),
            (
                path / "fdinfo/3",
                "flags: 02400000\nlock: 1: FLOCK ADVISORY READ 4 00:00:42 0 EOF\n",
            ),
            (self.proc / "uptime", "900 0"),
            (path / "status", "Uid: 0 1234\nGid: 0 0\nCapEff: 0000\n"),
        ):
            old = file.read_text()
            file.write_text(bad)
            rejected()
            file.write_text(old)
        script.chmod(0o666)
        rejected()
        script.chmod(0o644)
        (path / "ns/net").unlink()
        rejected()
        (path / "ns/net").symlink_to(self.proc / "stat")
        (path / "exe").unlink()
        (path / "exe").symlink_to("/usr/bin/env")
        rejected()

    def test_scoped_socket_must_still_belong_to_same_process(self):
        path = self.process(3, 2, "Sonarr", service="TV")
        self.endpoint(3, 31)
        self.endpoint(3, 32)
        source = self.inventory()
        source.scan(True, {})
        (path / "fd/31").unlink()
        self.assertEqual(len(source.network()), 1)
        self.assertTrue(any("socket ownership" in issue for issue in source.partial))
        (path / "stat").write_text("3 (changed) S 2 " + "0 " * 17 + "999999")
        self.assertEqual(source.network(), [])
        new = self.inventory()
        new.scan(False, {})
        self.assertNotEqual(source.rows[3]["key"], new.rows[3]["key"])
        self.assertEqual(new.rows[3]["ownership"], "unrecognized")

    def test_local_pair_requires_unique_managed_peer_and_listener(self):
        self.process(3, 2, "Sonarr", service="TV")
        self.process(4, 2, "postgres", service="DB")
        for pid in (3, 4):
            self.managed[pid]["managed_service"] = True
        fixed, client = "0100007F:231D", "0100007F:C001"
        self.endpoint(3, 10, local="00000000:231D", peer="00000000:0000", status="0A")
        self.endpoint(4, 11, local=client, peer=fixed)

        def scan():
            inventory = self.inventory()
            inventory.scan(True, {})
            return inventory

        def marked(source):
            return [r for r in source.network() if "local_peer" in r]

        self.assertFalse(marked(scan()))
        self.endpoint(3, 12, local=fixed, peer=client)
        source = scan()
        [row] = marked(source)
        self.assertEqual(
            row["local_peer"], dict(service="TV", pid=3, start_ticks=3, user=1234)
        )
        self.assertEqual((row["direction"], row["confidence"]), ("unknown", "unknown"))
        self.assertEqual((row["port"], row["local_port"]), (8989, 49153))
        self.assertFalse(
            any("local_peer" in r for r in source.network(listeners_only=True))
        )
        source.partial.add("incomplete")
        self.assertFalse(marked(source))
        source.partial.clear()
        for pid in (3, 4):
            self.managed[pid]["managed_service"] = False
            self.assertFalse(marked(source))
            self.managed[pid]["managed_service"] = True
        self.assertTrue(marked(source))
        source.lxc_guest = True
        self.assertFalse(marked(source))
        source = scan()
        source.fds["11"].append((3, None))
        self.assertFalse(marked(source))
        source.fds["11"].pop()
        with patch.dict(source.profiles["TV"][1], port=9000):
            self.assertFalse(marked(source))
        self.assertTrue(marked(source))
        self.endpoint(3, 14, local=fixed, peer="00000000:0000", status="0A")
        self.assertFalse(marked(scan()))

    def test_only_verified_docker_resolver_peers_are_marked(self):
        self.process(3, 2, "Sonarr", service="TV")
        self.managed[3]["managed_service"] = True
        self.process(4, 3, "helper")
        self.process(5, 1, "other")
        resolver = "0B00007F:0035"
        for inode, pid in enumerate((3, 3, 4, 5), 10):
            self.endpoint(
                pid, inode, proto="udp", local=f"0100007F:C0{inode}", peer=resolver
            )
        self.endpoint(3, 14, proto="udp", peer="0C00007F:0035")
        self.endpoint(3, 15, proto="udp", peer="0B00007F:0036")
        self.endpoint(3, 16, proto="udp", peer="010200C0:0035")
        self.endpoint(3, 17, proto="udp", peer=resolver, status="07")
        self.endpoint(3, 18, proto="udp", peer=resolver, local="0100007F:0035")
        self.endpoint(3, 19, proto="udp", peer=resolver, local="0100007F:C019")
        self.endpoint(4, 20, proto="udp", local=resolver, peer="0100007F:C019")
        self.endpoint(3, 21, proto="udp", peer=resolver, local="0100007F:C021")
        (self.proc / "4/fd/22").symlink_to("socket:[21]")
        source = self.inventory()
        source.scan(True, {})

        def marked():
            return [row for row in source.network() if row.get("dns_resolver_socket")]

        with patch("utils.security_dns.configured", return_value=True) as configured:
            rows = marked()
            configured.assert_called_once_with()
            self.assertEqual([r["key"].split(":")[-1] for r in rows], ["10", "11"])
            self.assertTrue(
                all(r["direction"] == r["confidence"] == "unknown" for r in rows)
            )
            self.assertTrue(all(r["managed_socket"] for r in rows))
            self.assertEqual(source.network(listeners_only=True), [])
            source.lxc_guest = True
            self.assertFalse(marked())
            source.lxc_guest = False
            source.partial.clear()
            source.container = False
            self.assertFalse(marked())
            source.container = True
            self.managed[3]["managed_service"] = False
            self.assertFalse(marked())
            self.managed[3]["managed_service"] = True
            self.assertTrue(marked())
            source.partial.add("incomplete")
            self.assertFalse(marked())
            source.partial.clear()
        with patch("utils.security_dns.configured", return_value=False):
            self.assertFalse(marked())

    def test_numeric_docker_resolver_requires_a_trusted_bounded_file(self):
        from utils import security_dns

        path = self.proc / "resolv.conf"
        with (
            patch.object(security_dns, "RESOLV_CONF", path),
            patch.object(security_dns, "_ROOT_UID", os.geteuid()),
        ):
            self.assertFalse(security_dns.configured())
            path.write_bytes(
                b"# note\n nameserver\t127.0.0.11 # local\noptions ndots:0\n"
            )
            path.chmod(0o644)
            self.assertTrue(security_dns.configured())
            with patch.object(security_dns, "_ROOT_UID", os.geteuid() + 1):
                self.assertFalse(security_dns.configured())
            path.chmod(0o666)
            self.assertFalse(security_dns.configured())
            path.chmod(0o644)
            for content in (
                b"# nameserver 127.0.0.11",
                b"nameserver 127.0.0.110",
                b"nameserver resolver.example",
                b"search 127.0.0.11",
                b"nameserver 127.0.0.11 extra",
                b"nameserver 127.0.0.11\n" + b"x" * 65536,
            ):
                path.write_bytes(content)
                self.assertFalse(security_dns.configured())
            path.write_bytes(b"nameserver 127.0.0.11")
            path.rename(self.proc / "mock")
            path.symlink_to("mock")
            self.assertFalse(security_dns.configured())
            path.unlink()
            os.mkfifo(path)
            self.assertFalse(security_dns.configured())

    def test_inbound_peer_pairing_and_udp_are_not_invented_sessions(self):
        self.process(3, 2, "postgres", service="DB")
        self.endpoint(3, 50, status="0A", local="00000000:1538", peer="00000000:0000")
        self.endpoint(3, 51, local="0100007F:1538", peer="0100007F:9C41")
        self.endpoint(2, 52, local="0100007F:9C41", peer="0100007F:1538")
        self.endpoint(
            3,
            53,
            proto="udp6",
            status="07",
            local="0" * 24 + "01000000:1538",
            peer="0" * 32 + ":0000",
        )
        self.endpoint(2, 54, local="0100007F:FFFF", peer="0100007F:1F90")
        source = self.inventory()
        source.scan(True, {})
        rows = {r["key"].split(":")[-1]: r for r in source.network()}
        self.assertEqual(rows["50"]["rule"], "administrative-bind")
        self.assertEqual(rows["51"]["direction"], "inbound")
        self.assertEqual(rows["51"]["confidence"], "inferred")
        self.assertEqual(rows["52"]["scope"], "installation")
        self.assertEqual(rows["53"]["endpoint"], "::1")
        self.assertEqual(rows["53"]["direction"], "bound")
        self.assertEqual(rows["53"]["state"], "BOUND")
        self.assertEqual(rows["54"]["scope"], "host-local")
        self.assertEqual(len(source.network(listeners_only=True)), 2)

    def test_profiles_match_instance_and_unexpected_privilege(self):
        self.process(3, 2, "Sonarr", service="TV", uid=0)
        self.process(4, 2, "Plex Server", service="Plex")
        self.process(5, 4, "Plex Transcoder")
        self.process(6, 3, "bash")
        self.endpoint(3, 31, status="0A", local="0100007F:231D", peer="00000000:0000")
        self.endpoint(3, 32, status="0A", local="0100007F:231E", peer="00000000:0000")
        source = self.inventory()
        source.scan(True, {})
        self.assertEqual(source.rows[3]["rule"], "unexpected-identity")
        self.assertEqual(source.rows[5]["ownership"], "helper")
        self.assertNotIn("rule", source.rows[5])
        self.assertEqual(source.rows[6]["rule"], "service-shell")
        self.assertEqual(source.rows[6]["service"], "TV")
        rows = {row["port"]: row for row in source.network()}
        self.assertNotIn("rule", rows[8989])
        self.assertEqual(rows[8990]["rule"], "unexpected-listener")

    def launch(self, pid, image, service=None, parent=2):
        path = self.process(pid, parent, "fixture", service=service)
        (path / "exe").unlink()
        (path / "exe").symlink_to(image)
        if service:
            self.managed[pid]["managed_service"] = True
        return path

    def sockets(self, kind, profile):
        source = Inventory(
            {**PROFILE, kind: {"enabled": True, "process_name": "Example", **profile}},
            self.managed,
            self.proc,
            2,
            True,
        )
        source.scan(True, {})
        return source

    def listen(self, pid, inode, port, host="0100007F"):
        self.endpoint(
            pid, inode, status="0A", local=f"{host}:{port:04X}", peer="00000000:0000"
        )

    def test_sabnzbd_native_marker_requires_direct_managed_venv_generation(self):
        image = "/opt/sabnzbd/.venv/bin/python"
        path = self.launch(3, image, "Example")
        self.launch(4, image, parent=3)
        self.listen(3, 100, 8085)
        self.endpoint(3, 101, peer="010200C0:0233")
        self.endpoint(4, 102, peer="010200C0:0233")

        def markers(**changes):
            inventory = self.sockets("sabnzbd", {"port": 8085, **changes})
            return sorted(
                int(r["key"].split(":")[-1])
                for r in inventory.network()
                if r.get("sabnzbd_native")
            )

        self.assertEqual(markers(), [100, 101])
        self.assertEqual(markers(runtime_dir="/opt/other"), [])
        self.assertEqual(markers(enabled=False), [])
        self.managed[3]["managed_service"] = False
        self.assertEqual(markers(), [])
        self.managed[3]["managed_service"] = True
        source = self.sockets("sabnzbd", {"port": 8085})
        (path / "exe").unlink()
        (path / "exe").symlink_to("/usr/bin/python")
        self.assertFalse(any(r.get("sabnzbd_native") for r in source.network()))
        self.assertEqual(markers(), [])

    def test_silo_compatibility_ports_are_bound_to_the_service_and_effective_settings(
        self,
    ):
        self.launch(3, "/opt/silo/silo", "Example")
        self.launch(4, "/opt/silo/silo", parent=3)
        self.launch(5, "/opt/silo/silo", parent=1)
        for i, port in enumerate([8000, 8101, 8102, 8071, 9000]):
            self.listen(3, 100 + i, port)
        self.listen(4, 200, 8101)
        self.listen(5, 201, 8102)
        profile = dict(
            port=8000,
            jellyfin_port=8101,
            audiobookshelf_port=8102,
            env={"JF_PORT": "9000"},
        )
        rows = {
            (r["pid"], r["port"]): r for r in self.sockets("silo", profile).network()
        }
        self.assertEqual(len(rows), 7)
        self.assertIn("Jellyfin", rows[3, 8101]["context"])
        self.assertIn("Audiobookshelf", rows[3, 8102]["context"])
        for port in (8000, 8101, 8102):
            self.assertNotIn("rule", rows[3, port])
        for key in ((3, 8071), (3, 9000), (4, 8101), (5, 8102)):
            self.assertEqual(rows[key]["rule"], "unexpected-listener")
        for invalid in (
            {"jellyfin_port": 8102},
            {"port": False},
            {"audiobookshelf_port": "8102"},
            {"enabled": False},
        ):
            with self.subTest(invalid=invalid):
                rows = self.sockets("silo", {**profile, **invalid}).network()
                self.assertFalse(any("context" in row for row in rows))

    def test_traefik_api_uses_synchronized_web_entrypoint_and_warns_on_exposure(self):
        self.launch(3, "/traefik/traefik", "Example")
        self.launch(4, "/traefik/traefik", parent=3)
        self.listen(3, 101, 22346)
        self.listen(3, 102, 22346, "00000000")
        self.listen(3, 103, 18081)
        self.listen(4, 104, 22346)

        def rows(address):
            profile = {"port": 22345, "entrypoints": {"web": {"address": address}}}
            return {
                int(row["key"].split(":")[-1]): row
                for row in self.sockets("traefik", profile).network()
            }

        for address in (":22345", "127.0.0.1:22345", "[::1]:22345"):
            listeners = rows(address)
            self.assertNotIn("rule", listeners[101])
            self.assertIn("Traefik", listeners[101]["context"])
            self.assertEqual(listeners[102]["rule"], "administrative-bind")
            self.assertEqual(listeners[102]["severity"], "high")
            for inode in (103, 104):
                self.assertEqual(listeners[inode]["rule"], "unexpected-listener")
        for invalid in (None, ":18080", "malformed:22345", ":22345/udp", {}):
            self.assertEqual(rows(invalid)[101]["rule"], "unexpected-listener")

    def mount_probe(self):
        self.launch(3, "/opt/infinidysk-v2/infinidysk", "Example")
        child = self.launch(4, "/usr/bin/ffprobe", parent=3)
        self.listen(3, 100, 41000)
        self.endpoint(4, 101, local="0100007F:C001", peer="0100007F:A028")
        return child

    def native(self, **overrides):
        return self.sockets(
            "infinidysk",
            {"runtime_generation": "2", "frontend_port": 3000, **overrides},
        )

    def test_verified_probe_explains_only_the_exact_listener_preserving_all_sockets(
        self,
    ):
        self.mount_probe()
        self.listen(3, 102, 41001)
        self.endpoint(3, 103, peer="010200C0:01BB")

        def by_inode(rows):
            return {int(row["key"].split(":")[-1]): row for row in rows}

        source = self.native()
        rows = by_inode(source.network())
        self.assertEqual(len(rows), 4)
        self.assertNotIn("rule", rows[100])
        self.assertIn("FFprobe", rows[100]["context"])
        self.assertEqual(rows[100]["ffprobe_match"], "same_sample")
        self.assertNotIn("listener_unpaired", rows[100])
        self.assertTrue(rows[102]["listener_unpaired"])
        self.assertIn("not sampled", rows[100]["context"])
        self.assertNotIn("infinidysk_native", rows[101])
        self.assertEqual(rows[102]["rule"], "unexpected-listener")
        self.assertTrue(all(rows[i]["infinidysk_native"] for i in (100, 102, 103)))
        self.assertNotIn("/usr/bin", json.dumps(rows))
        self.assertNotIn("do-not-read-this", json.dumps(rows))
        self.endpoint(3, 104, local="0100007F:A028", peer="0100007F:C001")
        source = self.native()
        rows = by_inode(source.network(listeners_only=True))
        self.assertEqual(set(rows), {100, 102})
        self.assertIn("paired sockets", rows[100]["context"])
        self.assertEqual(len(source.network()), 5)

    def test_probe_requires_revalidated_service_identity_with_docker_uid_fallback(self):
        self.mount_probe()
        links = {
            "3": ["/opt/infinidysk-v2/infinidysk", {"100": "socket:[100]"}],
            "4": ["/usr/bin/ffprobe", {"101": "socket:[101]"}],
        }
        profile = dict(
            process_name="Example",
            enabled=True,
            runtime_generation="2",
            frontend_port=3000,
        )
        source = Inventory(
            {**PROFILE, "infinidysk": profile}, self.managed, self.proc, 2, True
        )
        # Exercise the same descriptor representation as the unprivileged helper.
        source.request = {"targets": {"3": [2, 3], "4": [3, 4]}}
        source.as_service = links
        source.scan(True, {})
        with patch.object(source, "_service_links", return_value=links):
            self.assertIn("FFprobe", source.network(listeners_only=True)[0]["context"])
        with patch.object(source, "_service_links", return_value={"3": links["3"]}):
            self.assertEqual(
                source.network(listeners_only=True)[0]["rule"], "unexpected-listener"
            )
            self.assertFalse(source.complete)

    def test_probe_rejects_wrong_generation_image_parent_or_runtime(self):
        child = self.mount_probe()

        def rejected(source):
            rows = source.network(listeners_only=True)
            self.assertEqual(rows[0]["rule"], "unexpected-listener")
            self.assertNotIn("context", rows[0])

        for override in (
            {"runtime_generation": "1"},
            {"enabled": False},
            {"v2_runtime_dir": "/elsewhere"},
        ):
            source = self.native(**override)
            rejected(source)
            self.assertFalse(
                any("infinidysk_native" in row for row in source.network())
            )
        self.managed[3]["managed_service"] = False
        rejected(self.native())
        self.managed[3]["managed_service"] = True
        self.managed[3]["process_obj"].returncode = 0
        rejected(self.native())
        self.managed[3]["process_obj"].returncode = None
        source = self.native()
        (child / "exe").unlink()
        (child / "exe").symlink_to("/unrelated/ffprobe")
        rejected(source)
        rejected(self.native())
        (child / "exe").unlink()
        (child / "exe").symlink_to("/usr/bin/ffprobe")
        source = self.native()
        (child / "stat").write_text("4 (changed) S 3 " + "0 " * 17 + "99999")
        rejected(source)
        self.launch(6, "/bin/sh", parent=3)
        (child / "stat").write_text("4 (changed) S 6 " + "0 " * 17 + "99999")
        rejected(self.native())

    def test_probe_rejects_wildcards_and_ambiguous_connections(self):
        self.mount_probe()
        self.launch(5, "/usr/bin/ffprobe", parent=1)
        self.endpoint(5, 102, local="0100007F:A028", peer="0100007F:C001")

        def unexpected():
            for row in self.native().network(listeners_only=True):
                self.assertEqual(row["rule"], "unexpected-listener")
                self.assertNotIn("listener_unpaired", row)
                self.assertNotIn("ffprobe_match", row)

        unexpected()
        (self.proc / "5/fd/102").unlink()
        self.endpoint(5, 105, local="0100007F:C005", peer="0100007F:A028")
        unexpected()
        (self.proc / "5/fd/105").unlink()
        self.listen(5, 103, 41000)
        unexpected()
        (self.proc / "5/fd/103").unlink()
        self.listen(3, 104, 41000, "00000000")
        unexpected()
        (self.proc / "3/fd/100").unlink()
        unexpected()

    def test_unpaired_probe_activity_is_not_a_match(self):
        self.mount_probe()
        (self.proc / "4/fd/101").unlink()
        [row] = self.native().network()
        self.assertEqual(row["listener_context"], "probe_active")
        self.assertEqual(row["rule"], "unexpected-listener")
        self.assertNotIn("ffprobe_match", row)
        self.assertNotIn("context", row)
        (self.proc / "4/exe").unlink()
        (self.proc / "4/exe").symlink_to("/tmp/ffprobe")
        [other] = self.native().network()
        self.assertNotEqual(other.get("listener_context"), "probe_active")

    def test_socketless_child_exit_drops_only_the_optional_listener_note(self):
        child = self.mount_probe()
        (child / "fd/101").unlink()
        source = self.native()
        (child / "exe").unlink()
        [listener] = source.network()
        self.assertTrue(source.complete)
        self.assertEqual(listener["listener_context"], "unpaired")
        self.assertEqual(listener["rule"], "unexpected-listener")
        self.assertNotIn("ffprobe_match", listener)
        (child / "exe").symlink_to("/usr/bin/ffprobe")
        source = self.native()
        (child / "stat").write_text("4 (changed) S 3 " + "0 " * 17 + "99999")
        [listener] = source.network()
        self.assertTrue(source.complete)
        self.assertEqual(listener["listener_context"], "unpaired")

    def test_socket_proof_does_not_expire_just_because_process_ages(self):
        self.process(3, 2, "Sonarr", service="TV")
        self.endpoint(3, 10)
        inventory = self.inventory()
        inventory.scan(True, {})
        [original] = inventory.network()
        self.assertTrue(original["verified_socket"])
        inventory.rows[3]["started"] = 0
        self.assertEqual(inventory.network(), [original])

    def test_verified_wait_socket_needs_unique_descriptor(self):
        self.process(3, 2, "Sonarr", service="TV")
        self.endpoint(3, 10, status="08")
        inventory = self.inventory()
        inventory.scan(True, {})
        inventory.partial.add("unrelated process exited")
        [wait] = inventory.network()
        self.assertTrue(wait["verified_socket"])
        (self.proc / "3/fd/11").symlink_to("socket:[10]")
        inventory = self.inventory()
        inventory.scan(True, {})
        [shared] = inventory.network()
        self.assertNotIn("verified_socket", shared)

    def test_probe_does_not_hide_a_listener_after_losing_socket_evidence(self):
        self.mount_probe()
        other = self.launch(5, "/usr/bin/ffprobe", parent=1)
        self.endpoint(5, 102, local="0100007F:C002", peer="0100007F:A028")
        source = self.native()
        (other / "fd/102").unlink()
        [listener] = source.network(listeners_only=True)
        self.assertFalse(source.complete)
        self.assertEqual(listener["rule"], "unexpected-listener")
        self.assertNotIn("context", listener)
        self.assertEqual(listener["listener_context"], "partial")

    def test_probe_needs_established_loopback_child_connection(self):
        self.mount_probe()
        (self.proc / "4/fd/101").unlink()
        self.endpoint(4, 102, local="0100007F:C002", peer="0100007F:A028", status="02")
        self.endpoint(4, 103, local="0100007F:C003", peer="010200C0:A028")
        self.endpoint(4, 104, local="0100007F:C004", peer="0100007F:A029")
        self.endpoint(4, 105, local="010200C0:C005", peer="0100007F:A028")
        self.endpoint(4, 106, local="0100007F:C006", peer="0100007F:A028", proto="udp")
        self.assertEqual(
            self.native().network(listeners_only=True)[0]["rule"], "unexpected-listener"
        )

    def test_version_cache_does_not_confuse_configured_target_with_installed(self):
        self.process(3, 2, "Sonarr", service="TV")
        inventory = self.inventory()
        inventory.config = {**PROFILE, "_versions": {"TV": "2.9.0"}}
        inventory.scan(False, {})
        self.assertEqual(inventory.rows[3]["source"], "last update check")
        self.assertEqual(inventory.rows[3]["version"], "2.9.0")
        self.assertEqual(inventory.rows[3]["configured_channel"], "pinned")

    def test_service_fallback_only_keeps_revalidated_inodes(self):
        self.process(3, 2, "Sonarr", service="TV")
        self.endpoint(None, 31)
        source = self.inventory()
        source.request = {"targets": {"3": [2, 3]}}
        source.as_service = {"3": ["/app/Sonarr", {"4": "socket:[31]"}]}
        source.scan(True, {})
        with patch.object(source, "_service_links", return_value=source.as_service):
            self.assertEqual(len(source.network()), 1)
        with patch.object(source, "_service_links", return_value={}):
            self.assertEqual(source.network(), [])

    def test_probe_reads_only_scoped_descriptor_types_and_current_generations(self):
        import socket

        pid = str(os.getpid())
        fields = Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()
        current = (int(fields[1]), int(fields[19]))
        request = dict(
            targets={pid: current, "../self": current}, sensitive=[], fds=True
        )
        with (self.proc / "example").open("w") as file, socket.socket() as local:
            data, _ = read_links(request)
            self.assertEqual(set(data), {pid})
            links = data[pid][1]
            self.assertIn(str(local.fileno()), links)
            self.assertNotIn(str(file.fileno()), links)
            request["targets"][pid] = [current[0], current[1] + 1]
            self.assertEqual(read_links(request)[0], {})

    def test_fallback_never_runs_with_elevated_controller_identity(self):
        source = self.inventory()
        with patch("utils.security_inventory.subprocess.run") as run:
            run.return_value.stdout = b"[{}, 8]"
            source._service_links({"targets": {}})
        self.assertEqual(run.call_args.kwargs["user"], 1234)
        self.assertEqual(run.call_args.kwargs["group"], 1234)
        self.assertEqual(run.call_args.kwargs["env"], {})
        self.assertEqual(run.call_args.kwargs["extra_groups"], [])
        self.assertFalse(run.call_args.kwargs.get("shell"))

    def test_private_service_names_keep_profile_and_distinct_evidence(self):
        config = {
            **PROFILE,
            "postgres": {
                **PROFILE["postgres"],
                "process_name": "DB:private",
                "config_file": "/example/postgres.conf",
            },
            "plex": {**PROFILE["plex"], "process_name": "Plex:private"},
            "_versions": {"DB:private": "16.1"},
        }
        db = self.process(3, 2, "postgres", service="DB:private")
        self.process(4, 2, "plex", service="Plex:private")
        (db / "fd/8").symlink_to("/example/postgres.conf")
        self.endpoint(3, 91, status="0A", local="00000000:1538", peer="00000000:0000")
        source = Inventory(config, self.managed, self.proc, 2, True)
        sensitive = collectors._sensitive(config, True)
        processes = source.scan(True, sensitive)
        self.assertEqual(source.rows[3]["version"], "16.1")
        self.assertEqual(set(source.executables), {"DB:private", "Plex:private"})
        display = source.rows[3]["service"]
        self.assertNotEqual(display, source.rows[4]["service"])
        self.assertNotEqual(display, collectors.service_label(display))
        self.assertNotEqual(collectors.service_label("DUMB"), "DUMB")
        (listener,) = source.network()
        self.assertEqual(listener["rule"], "administrative-bind")
        self.assertEqual(listener["service"], display)
        (descriptor,) = source.files(sensitive)
        self.assertEqual(descriptor["owner"], display)
        self.assertNotIn("rule", descriptor)
        self.assertNotIn(":private", json.dumps([processes, listener, descriptor]))

    def test_relative_auth_path_matches_absolute_descriptor(self):
        with patch.dict(
            os.environ, {"DUMB_AUTH_CONFIG_PATH": "./alternate/users.json"}
        ):
            sensitive = collectors._sensitive(
                dict(PROFILE, _controller_config_path="./alternate/controller.json"),
                False,
            )
            self.assertEqual(
                sensitive[os.path.abspath("./alternate/controller.json")],
                ("DUMB", "controller settings"),
            )
            self.assertNotIn("/config/dumb_config.json", sensitive)
        path = self.process(3, 2, "Sonarr", service="TV")
        (path / "fd/60").symlink_to(Path.cwd() / "alternate/users.json")
        source = self.inventory()
        source.scan(False, sensitive)
        (row,) = source.files(sensitive)
        self.assertEqual(row["path"], "authentication database")
        self.assertEqual(row["rule"], "cross-service-descriptor")

    def test_unrelated_open_descriptor_is_not_proof_of_a_read(self):
        path = self.process(3, 2, "Plex", service="Plex")
        sensitive = collectors._sensitive(PROFILE, True)
        (path / "fd/60").symlink_to("/example/ignored/private/settings.ini")
        (path / "fd/61").symlink_to("/other/inline-secret")
        source = self.inventory()
        source.scan(False, sensitive)
        (row,) = source.files(sensitive)
        self.assertEqual(row["rule"], "cross-service-descriptor")
        self.assertIn("not evidence", row["summary"])
        self.assertNotIn("ignored", json.dumps(row))
        self.assertEqual(row["owner"], "TV")

    def test_descriptor_closure_and_denied_recheck_are_distinct(self):
        path = self.process(3, 2, "Plex", service="Plex")
        fd = path / "fd/60"
        fd.symlink_to("/example/ignored/private/settings.ini")
        sensitive = collectors._sensitive(PROFILE, True)
        source = self.inventory()
        source.scan(False, sensitive)
        self.assertTrue(source.files(sensitive))
        with patch("utils.security_inventory.os.readlink", side_effect=PermissionError):
            self.assertEqual(source.files(sensitive), [])
        self.assertFalse(source.complete)
        source = self.inventory()
        source.scan(False, sensitive)
        fd.unlink()
        self.assertFalse(source.files(sensitive))
        self.assertTrue(source.complete)

    def test_restricted_visibility_and_limits_are_explicit(self):
        path = self.process(3, 2, "work")
        (path / "exe").unlink()
        (path / "fd").rmdir()
        source = self.inventory()
        source.scan(True, {})
        self.assertEqual(source.rows[3]["executable"], "unknown")
        self.assertIn("file descriptors inaccessible", source.partial)
        with patch("utils.security_inventory.MAX_ROWS", 2):
            source = self.inventory()
            self.assertEqual(len(source.scan(True, {})), 2)
            self.assertIn("process limit reached", source.partial)

    def test_guest_consent_covers_other_units_but_not_nested_pid_namespaces(self):
        self.process(3, 2, "Sonarr", service="TV", group="/system.slice/dumb.service")
        self.process(4, 1, "idle", group="/system.slice/fixture.service")
        self.process(5, 1, "nested", group="/nested")
        for pid in range(1, 6):
            with (self.proc / str(pid) / "status").open("a") as status:
                status.write(f"NSpid: {pid}" + (" 1" if pid == 5 else "") + "\n")
        self.endpoint(4, 44, status="0A", local="0100007F:1234", peer="00000000:0000")
        self.endpoint(5, 55, status="0A", local="0100007F:1235", peer="00000000:0000")
        with patch("utils.security_inventory.lxc_guest_available", return_value=True):
            narrow = self.inventory(docker=False)
            narrow.scan(True, {})
            self.assertEqual(set(narrow.rows), {2, 3})
            wide = Inventory(
                {**PROFILE, "_lxc_guest": True}, self.managed, self.proc, 2, False
            )
        wide.scan(True, {})
        self.assertEqual(set(wide.rows), {1, 2, 3, 4})
        self.assertEqual(wide.rows[3]["service"], "TV")
        self.assertEqual(wide.rows[4]["ownership"], "guest")
        self.assertEqual(wide.rows[4]["rule"], "unknown-process")
        self.assertNotIn("guest_process", wide.rows[3])
        self.assertEqual(wide.rows[4]["guest_process"], wide.rows[4]["key"])
        wide.holders = [("/fixture", 4, None)]
        [descriptor] = wide.files({"/fixture": ("TV", "configuration")})
        self.assertEqual(descriptor["guest_process"], wide.rows[4]["key"])
        [listener] = wide.network()
        self.assertEqual(listener["guest_process"], wide.rows[4]["key"])
        self.assertEqual((listener["pid"], listener["port"]), (4, 0x1234))
        self.assertEqual(listener["rule"], "unexpected-listener")
        (self.proc / "4/status").write_text("NSpid: 4 3\n")
        self.assertFalse(wide.network())

    def test_scope_loss_does_not_return_guest_accounts(self):
        source = self.inventory(docker=False)
        source.lxc_guest = source.container = True
        with (
            patch.object(collectors, "Inventory", return_value=source),
            patch.object(
                collectors,
                "_accounts",
                return_value=([{"user": "fixture"}], "Available"),
            ),
            patch.object(collectors, "lxc_guest_available", return_value=False),
        ):
            with self.assertRaises(BlockingIOError):
                collectors.Collector().collect(
                    {"accounts"}, {"_lxc_guest": True}, {}, {}
                )

    def test_guest_scope_lost_before_inventory_rejects_narrow_sample(self):
        source = self.inventory(docker=False)
        collector = collectors.Collector()
        self.addCleanup(collector.close)
        with patch.object(collectors, "Inventory", return_value=source):
            with self.assertRaises(BlockingIOError):
                collector.collect({"accounts"}, {"_lxc_guest": True}, {}, {})
        self.assertTrue(collector.files_changed())

    def test_posture_and_private_account_boundary(self):
        source = self.inventory(docker=False)
        with (
            patch.object(collectors, "Inventory", return_value=source),
            patch.object(collectors, "_accounts") as accounts,
            patch.dict(os.environ, {"FORWARDED_ALLOW_IPS": "*"}),
        ):
            data = collectors.Collector().collect(
                {"accounts", "posture"},
                {**PROFILE, "_auth_enabled": False},
                self.managed,
                {},
            )
        accounts.assert_not_called()
        self.assertIn("Unavailable", data["coverage"]["accounts"])
        findings = {row["rule"] for row in data["posture"] if row.get("rule")}
        self.assertTrue({"authentication", "bind-postgres", "proxy-trust"} <= findings)


class Integrity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.app = self.path / "main.py"
        self.app.write_bytes(b"initial")
        self.secret = self.path / "secret"
        self.secret.write_text("do not read")
        self.source = SimpleNamespace(container=False, executables={}, partial=set())
        self.monitor = collectors.Collector()
        self.addCleanup(self.monitor.close)
        self.previous = {}
        for mock in (
            patch.object(collectors, "_excluded_mounts", return_value=set()),
            patch.object(
                collectors, "project_path", side_effect=lambda x: self.path / x
            ),
            patch.object(
                collectors,
                "_sensitive",
                return_value={str(self.secret): ("DUMB", "auth")},
            ),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def inspect(self, key="DUMB:main.py"):
        data, self.coverage = self.monitor._integrity({}, self.source, self.previous)
        self.previous = {row["key"]: row for row in data}
        self.monitor.committed()
        return self.previous[key]

    def test_atomic_replacement_and_pinned_baseline(self):
        original = self.inspect()
        self.assertIn("fingerprint", original)
        self.assertNotIn("fingerprint", self.previous["DUMB:auth"])
        if self.monitor._watcher.fd >= 0:
            (self.path / "unrelated").touch()
            self.assertFalse(self.monitor.files_changed())
        replacement = self.path / "replacement"
        replacement.write_text("updated")
        replacement.replace(self.app)
        if self.monitor._watcher.fd >= 0:
            self.assertTrue(self.monitor.files_changed())
        changed = self.inspect()
        self.assertEqual(changed["rule"], "executable-integrity")
        self.assertEqual(changed["change"], "replaced")
        self.assertEqual(original["fingerprint"], changed["baseline"])
        with patch.object(collectors, "_digest", side_effect=AssertionError):
            self.assertEqual(self.inspect()["rule"], "executable-integrity")
        self.app.unlink()
        self.assertEqual(self.inspect()["rule"], "target-missing")
        self.app.write_text("something else")
        self.assertEqual(self.inspect()["rule"], "executable-integrity")

    def test_failed_admission_preserves_coarse_signature_invalidation(self):
        original = self.inspect()
        self.monitor._watcher.close()
        self.app.write_bytes(b"changed")
        self.monitor._watcher.changed_names.add(b"main.py")
        with (
            patch.object(collectors, "_signature", return_value=original["signature"]),
            patch.object(collectors, "_digest", wraps=collectors._digest) as digest,
        ):
            # The first pass was never committed. No further event arrives.
            self.monitor._integrity({}, self.source, self.previous)
            self.assertTrue(self.monitor.files_changed())
            self.assertEqual(self.inspect()["rule"], "executable-integrity")
            self.assertEqual(digest.call_count, 2)
            self.assertFalse(self.monitor.files_changed())

    def test_partial_commit_cannot_reuse_uninspected_fingerprint(self):
        runtime = self.path / "runtime"
        runtime.write_bytes(b"before")
        self.source.executables["TV"] = str(runtime)
        original = self.inspect("TV:executable")
        self.monitor._watcher.close()
        runtime.write_bytes(b"change")
        self.monitor._watcher.changed_names.add(b"runtime")
        real_signature = collectors._signature

        def coarse_signature(info):
            if info.st_ino == runtime.stat().st_ino:
                return original["signature"]
            return real_signature(info)

        with patch.object(collectors, "_signature", side_effect=coarse_signature):
            with patch.object(collectors, "_excluded_mounts", return_value={runtime}):
                rows, _ = self.monitor._integrity({}, self.source, self.previous)
            # Mirror the monitor: an unavailable row cannot replace the last
            # successful reference, but other rows are successfully committed.
            self.previous.update(
                {r["key"]: r for r in rows if r["state"] != "unavailable"}
            )
            self.assertEqual(self.previous["TV:executable"], original)
            self.monitor.committed()
            self.assertFalse(self.monitor.files_changed())
            # The next scheduled pass sees the file but lacks budget to hash
            # it. Neither partial pass may authorize reuse of the old digest.
            with patch.object(collectors, "_HASH_BUDGET_BYTES", 0):
                rows, coverage = self.monitor._integrity({}, self.source, self.previous)
                self.assertIn("hash budget reached", coverage)
                self.assertNotIn(
                    "fingerprint", next(r for r in rows if r["key"] == "TV:executable")
                )
            self.monitor.committed()
            self.assertFalse(self.monitor.files_changed())
            with patch.object(
                collectors, "_digest", wraps=collectors._digest
            ) as digest:
                recovered = self.inspect("TV:executable")
                digest.assert_called_once()
                self.assertEqual(recovered["baseline"], original["fingerprint"])
                self.assertEqual(recovered["rule"], "executable-integrity")
                self.inspect()
                digest.assert_called_once()

    def test_lost_watch_forces_rehash_until_commit(self):
        original = self.inspect()
        self.monitor._watcher.close()
        self.app.write_bytes(b"changed")
        self.monitor._watcher.lost = True
        with patch.object(collectors, "_signature", return_value=original["signature"]):
            self.monitor._integrity({}, self.source, self.previous)
            self.assertTrue(self.monitor.files_changed())
            self.assertEqual(self.inspect()["rule"], "executable-integrity")
            self.assertFalse(self.monitor.files_changed())

    def test_permissions_no_symlink_or_fifo_and_mount_exclusion(self):
        self.inspect()
        self.app.chmod(0o666)
        self.assertEqual(self.inspect()["rule"], "unsafe-mode")
        self.app.unlink()
        self.app.symlink_to(self.secret)
        self.assertEqual(self.inspect()["state"], "not a regular file")
        self.app.unlink()
        os.mkfifo(self.app)
        self.assertEqual(self.inspect()["state"], "not a regular file")
        with patch.object(collectors, "_excluded_mounts", return_value={self.path}):
            self.assertEqual(self.inspect()["state"], "unavailable")
            self.assertIn("excluded", self.coverage)

    def test_shared_runtime_hash_once_but_preserve_per_service_baselines(self):
        runtime = self.path / "node"
        runtime.write_text("initial runtime")
        self.source.executables.update({"First": str(runtime), "Second": str(runtime)})
        self.inspect()
        first = self.previous["First:executable"]
        second = self.previous["Second:executable"]
        self.assertEqual(first["baseline"], second["baseline"])
        runtime.write_text("changed runtime")
        if self.monitor._watcher.fd < 0:
            # Without file events the fallback relies on changed metadata.
            os.utime(runtime, (1234, 1234))
        with patch.object(collectors, "_digest", wraps=collectors._digest) as digest:
            data, _ = self.monitor._integrity(
                {"_updating": {"First"}}, self.source, self.previous
            )
        digest.assert_called_once()
        images = {r["service"]: r for r in data if r["path"] == "executable"}
        self.assertEqual(set(images), {"First", "Second"})
        for row in images.values():
            self.assertEqual(row["baseline"], first["baseline"])
            self.assertEqual(row["rule"], "executable-integrity")
        self.assertIn("context", images["First"])
        self.assertNotIn("context", images["Second"])

    def test_late_service_start_and_restart_do_not_reset_binary_baseline(self):
        self.inspect()
        executable = self.path / "Sonarr"
        executable.write_text("old")
        self.source.executables["TV"] = str(executable)
        self.source.scan = lambda *_: []
        with patch.object(collectors, "Inventory", return_value=self.source):
            self.monitor.collect({"processes"}, PROFILE, {}, {})
        self.assertTrue(self.monitor.files_changed())
        baseline = self.inspect("TV:executable")["fingerprint"]
        self.source.executables.clear()
        data, _ = self.monitor._integrity(PROFILE, self.source, self.previous)
        self.previous = {r["key"]: r for r in data}
        self.assertEqual(self.previous["TV:executable"]["baseline"], baseline)
        executable.write_text("new release")
        self.source.executables["TV"] = str(executable)
        self.assertEqual(self.inspect("TV:executable")["rule"], "executable-integrity")

    def test_transient_guest_scope_loss_reestablishes_integrity_watches(self):
        self.source.lxc_guest = True
        self.source.scan = lambda *_: []
        self.inspect()
        watcher = self.monitor._watcher
        had_watches = watcher.fd >= 0
        self.assertFalse(self.monitor.files_changed())
        with (
            patch.object(collectors, "Inventory", return_value=self.source),
            patch.object(collectors, "lxc_guest_available", side_effect=[False, True]),
        ):
            with self.assertRaises(BlockingIOError):
                self.monitor.collect({"processes"}, {"_lxc_guest": True}, {}, {})
            self.assertEqual(watcher.fd, -1)
            # Scope has recovered at the next poll; no scheduler scope change
            # or new file event will signal that the watches were dropped.
            self.monitor.collect({"processes"}, {"_lxc_guest": True}, {}, {})
        self.assertTrue(self.monitor.files_changed())
        self.monitor._integrity({}, self.source, self.previous)
        self.assertTrue(self.monitor.files_changed())
        self.monitor.committed()
        self.assertFalse(self.monitor.files_changed())
        if had_watches:
            self.assertGreaterEqual(watcher.fd, 0)
            self.app.write_bytes(b"new")
            self.assertTrue(self.monitor.files_changed())

    def test_watcher_loss_causes_resynchronization_and_close(self):
        self.inspect()
        watcher = self.monitor._watcher
        if watcher.fd < 0:
            self.skipTest("Inotify unavailable; periodic check remains enabled")
        with patch.object(
            os, "read", return_value=collectors._EVENT.pack(-1, 0x4000, 0, 0)
        ):
            self.assertTrue(self.monitor.files_changed())
        self.inspect()
        self.assertIn("interrupted", self.coverage)
        self.monitor.close()
        self.assertEqual(watcher.fd, -1)
        self.assertFalse(self.monitor.files_changed())

    def test_privileged_membership_after_display_cutoff(self):
        (self.path / "passwd").write_text("zznew:x:20:20::/:\n")
        group = self.path / "group"
        members = [f"user{i:03d}" for i in range(80)]

        def sample(members, old=None):
            group.write_text("sudo:x:27:" + ",".join(members) + "\n")
            rows, _ = collectors._accounts(old or {}, self.path)
            return {r["key"]: r for r in rows}

        original = sample(members)
        reordered = sample(list(reversed(members)), original)
        self.assertEqual(reordered, original)
        changed = sample(members + ["zznew"], original)
        self.assertEqual(
            actual := changed["group:sudo"]["members"],
            original["group:sudo"]["members"],
        )
        self.assertEqual(len(actual), 512)
        self.assertEqual(changed["group:sudo"]["rule"], "privileged-group-change")
        self.assertEqual(changed["group:sudo"]["severity"], "high")

    def test_account_change_and_removal_without_private_fields(self):
        passwd = self.path / "passwd"
        group = self.path / "group"
        passwd.write_text(
            "root:x:0:0:secret:/home/private:/bin/sh\nexample:x:10:11::/:\n"
        )
        group.write_text("sudo:x:40:\n")
        rows, coverage = collectors._accounts({}, self.path)
        self.assertEqual(coverage, "Available")
        self.assertNotIn("secret", json.dumps(rows))
        passwd.write_text("root:x:0:0::/:\nsecond:x:0:0::/:\n")
        group.write_text("sudo:x:40:second\n")
        changes, _ = collectors._accounts({row["key"]: row for row in rows}, self.path)
        self.assertEqual(
            {r["rule"] for r in changes if r.get("rule")},
            {"account-removal", "privileged-group-change", "additional-uid-zero"},
        )
