"""Synthetic native guest boundaries. Never inventory the CI host."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from utils import security_lxc


class GuestBoundaryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.proc = self.root / "proc"
        self.enterContext(patch.object(os, "getpid", return_value=32))
        self.current = self.proc / str(os.getpid())
        init = self.proc / "1"
        for directory in (self.current, init):
            (directory / "ns").mkdir(parents=True)
            (directory / "root").symlink_to(self.root)
        (self.proc / "self").symlink_to(self.current.name)
        for name in ("pid", "user", "mnt", "net"):
            target = init / "ns" / name
            target.touch()
            (self.current / "ns" / name).symlink_to(target)
        (init / "exe").symlink_to("/usr/lib/systemd/systemd")
        (init / "cgroup").write_text("0::/init.scope\n")
        (self.current / "cgroup").write_text("0::/system.slice/dumb.service\n")
        for name in ("uid_map", "gid_map"):
            (self.current / name).write_text("0 100000 65536\n")
        (self.root / "etc/dumb").mkdir(parents=True)
        (self.root / "run/systemd").mkdir(parents=True)
        for name in ("passwd", "group"):
            (self.root / "etc" / name).touch(mode=0o644)
        (self.root / "etc/dumb/controller-source").write_text("branch:dev\n")
        (self.root / "run/systemd/container").write_text("lxc\n")
        self.enterContext(patch.dict(os.environ, DUMB_PROJECT_ROOT="/opt/dumb"))
        self.mount = self.enterContext(
            patch.object(security_lxc, "_mount_id", return_value=7)
        )

    def verified(self):
        return security_lxc._verified(self.proc, self.root)

    def test_native_helper_and_namespaces_must_agree(self):
        self.assertTrue(self.verified())
        (self.root / "etc/dumb/controller-source").write_text("release\n")
        self.assertTrue(self.verified())
        for name, value in (
            ("run/systemd/container", "docker"),
            ("etc/dumb/controller-source", "foreign"),
            ("proc/self/cgroup", "0::/system.slice/other.service"),
            ("proc/self/uid_map", "0 0 4294967295"),
            ("proc/self/gid_map", "0 0 65536"),
        ):
            path = self.root / name
            initial = path.read_bytes()
            with self.subTest(name=name):
                path.write_text(value)
                self.assertFalse(self.verified())
                path.write_bytes(initial)
        for ns in ("pid", "user", "net", "mnt"):
            path = self.current / "ns" / ns
            old = path.readlink()
            path.unlink()
            path.touch()
            self.assertFalse(self.verified())
            path.unlink()
            path.symlink_to(old)
        (self.root / ".dockerenv").touch()
        self.assertFalse(self.verified())

    def test_mounted_or_indirect_accounts_unavailable(self):
        self.mount.side_effect = [7, 7, 8]
        with self.assertRaises(PermissionError):
            self.verified()
        self.mount.side_effect = None
        account = self.root / "etc/passwd"
        account.unlink()
        account.symlink_to("group")
        with self.assertRaises(OSError):
            self.verified()
        with (
            patch.object(security_lxc, "_verified", side_effect=PermissionError),
            patch.object(os, "geteuid", return_value=0),
        ):
            self.assertFalse(security_lxc.lxc_guest_available())
        with patch.object(os, "geteuid", return_value=1000):
            self.assertFalse(security_lxc.lxc_guest_available())
