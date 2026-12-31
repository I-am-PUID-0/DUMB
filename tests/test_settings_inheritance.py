"""Exercise directory inheritance on disposable application data only."""

import errno
import os
from pathlib import Path
import stat
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import settings_inheritance as policy
from utils.security_access import access_posture
from utils.security_targets import Mapping

DEFAULT = "system.posix_acl_default"


def simple(other=7):
    return struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, mask, 0xFFFFFFFF)
        for tag, mask in ((1, 7), (4, 7), (32, other))
    )


class DirectoryInheritance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.logical = self.base / "seerr"
        self.dest = self.base / "data" / "seerr"
        self.logical.symlink_to(self.dest)
        self.folder = self.dest / "example" / "config"
        self.folder.mkdir(parents=True)
        self.folder.chmod(0o777)
        self.path = self.folder / "settings.json"
        self.path.write_bytes(b"fixture")
        self.path.chmod(0o660)
        self.location = self.logical / "example" / "config" / "settings.json"
        self.mapping = Mapping(self.logical, self.dest, frozenset({os.geteuid()}))
        self.owner = os.geteuid(), os.getegid()
        self.profile = {
            "config_dir": str(self.logical / "example"),
            "config_file": str(self.location),
            "enabled": True,
        }
        self.config = {
            "puid": self.owner[0],
            "pgid": self.owner[1],
            "data_root": str(self.dest.parent),
        }
        self.enterContext(
            patch.object(policy, "mapping_for", return_value=self.mapping)
        )

    def acl(self, folder, value):
        try:
            os.setxattr(folder, DEFAULT, value)
        except OSError as e:
            if e.errno in {errno.EOPNOTSUPP, errno.ENOSYS}:
                self.skipTest("POSIX ACLs unsupported on test filesystem")
            raise

    def replace_file(self):
        tmp = self.folder / "next"
        with tmp.open("wb") as f:
            f.write(b"fixture")
        tmp.replace(self.path)
        return stat.S_IMODE(self.path.stat().st_mode)

    def scan(self):
        with patch(
            "utils.security_access._probe", return_value={0: [False, False, False]}
        ):
            rows = access_posture(
                self.config,
                {str(self.location): ("Example", "application settings")},
                {"Example": self.mapping},
                set(),
                set(),
            )
        return {row["key"]: row for row in rows}

    def apply(self):
        return policy._protect(self.location, self.mapping, self.owner)

    def test_replacements_lose_other_access_without_mutating_file_or_ancestor(self):
        self.acl(self.folder.parent, simple())
        self.acl(self.folder, simple())
        self.assertEqual(self.replace_file(), 0o666)
        before = self.path.stat()
        unchanged = self.folder.stat().st_ctime_ns
        rows = self.scan()
        evidence = rows["Example:application-settings-inheritance"]
        self.assertEqual(evidence["rule"], "permissive-settings-inheritance")
        self.assertEqual(evidence["inheritance"], "permissive")
        self.assertEqual(
            rows["Example:access-sample-application-settings-parent"]["result"], "pass"
        )
        self.assertNotIn(str(self.base), repr(rows))
        self.assertEqual(unchanged, self.folder.stat().st_ctime_ns)
        self.assertTrue(self.apply())
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o770)
        self.assertEqual(os.getxattr(self.folder, DEFAULT), simple(0))
        self.assertEqual(os.getxattr(self.folder.parent, DEFAULT), simple())
        self.assertEqual(before, self.path.stat())
        self.assertEqual(self.replace_file(), 0o660)
        self.assertEqual(
            self.scan()["Example:application-settings-inheritance"]["inheritance"],
            "restricted",
        )
        with (
            patch.object(os, "setxattr", side_effect=AssertionError),
            patch.object(os, "fchmod", side_effect=AssertionError),
        ):
            self.assertTrue(self.apply())

    def test_missing_and_ambiguous_directories_are_not_claimed(self):
        self.assertEqual(
            self.scan()["Example:application-settings-inheritance"]["inheritance"],
            "none",
        )
        self.path.unlink()
        (self.folder / "other").touch()
        self.assertFalse(self.apply())
        (self.folder / "other").unlink()
        self.assertTrue(self.apply())
        self.assertFalse(self.path.exists())
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o770)

    def test_host_acl_refusal_keeps_the_safer_mode_and_reports_remaining_risk(self):
        self.acl(self.folder.parent, simple())
        self.acl(self.folder, simple())
        with patch.object(os, "setxattr", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.apply()
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o770)
        self.assertEqual(os.getxattr(self.folder, DEFAULT), simple())
        self.assertEqual(
            self.scan()["Example:application-settings-inheritance"]["result"], "finding"
        )
        self.assertTrue(self.apply())
        self.assertEqual(self.replace_file(), 0o660)

    def test_existing_restrictions_are_never_relaxed(self):
        self.folder.chmod(0o700)
        self.acl(self.folder, simple(0))
        with (
            patch.object(os, "setxattr", side_effect=AssertionError),
            patch.object(os, "fchmod", side_effect=AssertionError),
        ):
            self.assertTrue(self.apply())
        self.folder.chmod(0o1777)
        self.assertFalse(self.apply())

    def test_unrelated_and_extended_policy_is_preserved(self):
        self.acl(self.folder, simple())
        self.assertFalse(self.apply())
        self.assertEqual(os.getxattr(self.folder, DEFAULT), simple())
        for raw in (
            b"bad",
            simple() + b"invalid",
            simple()[:-8] + struct.pack("<HHI", 16, 7, 0xFFFFFFFF),
        ):
            with patch.object(os, "getxattr", return_value=raw):
                rows = self.scan()
                self.assertEqual(
                    rows["Example:application-settings-inheritance"]["result"],
                    "unknown",
                )
                with self.assertRaises(ValueError):
                    self.apply()
        with patch.object(os, "listxattr", return_value=["system.posix_acl_access"]):
            self.assertEqual(
                self.scan()["Example:application-settings-inheritance"]["inheritance"],
                "unknown",
            )
            with self.assertRaises(ValueError):
                self.apply()
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o777)

    def test_owner_link_and_binding_guards(self):
        with patch.object(os, "fchmod", side_effect=AssertionError):
            self.assertFalse(
                policy._protect(
                    self.location, self.mapping, (self.owner[0] + 1, self.owner[1])
                )
            )
            os.link(self.path, self.base / "other")
            self.assertFalse(self.apply())
            self.path.unlink()
            self.path.symlink_to(self.base / "other")
            self.assertFalse(self.apply())
            self.path.unlink()
            self.path.touch()
            with patch.object(policy, "_mount", side_effect=[1, 2]):
                self.assertFalse(self.apply())
            with patch.object(policy, "_excluded_mounts", return_value={self.dest}):
                with self.assertRaises(OSError):
                    self.apply()
            self.logical.unlink()
            self.logical.symlink_to(self.folder.parent)
            with self.assertRaises(OSError):
                self.apply()

    def test_canonical_selection_and_no_arbitrary_takeover(self):
        self.assertEqual(
            policy._selected("seerr", self.profile, self.config),
            (self.location, self.mapping),
        )
        for attr, value in (
            ("config_dir", str(self.folder)),
            ("config_file", str(self.base / "other.json")),
            ("config_file", str(self.logical / "example/../config/settings.json")),
        ):
            self.assertIsNone(
                policy._selected("seerr", {**self.profile, attr: value}, self.config)
            )
        with patch.object(policy, "_protect", side_effect=AssertionError):
            policy.protect_settings_directory(
                "other", self.profile, self.config, Mock()
            )
            policy.protect_settings_directory(
                "seerr", {**self.profile, "enabled": False}, self.config, Mock()
            )

    def test_concurrent_replacement_prevents_permission_change(self):
        real = policy._acl

        def changed(fd):
            self.path.rename(self.folder / "previous")
            self.path.touch()
            return real(fd)

        with (
            patch.object(policy, "_acl", side_effect=changed),
            patch.object(os, "fchmod", side_effect=AssertionError),
        ):
            self.assertFalse(self.apply())
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o777)

    def test_host_refusal_warns_without_disclosing_the_path(self):
        if os.geteuid() == 0 or os.getegid() == 0:
            self.skipTest("Run with service identity")
        with patch.object(os, "fchmod", side_effect=PermissionError) as denied:
            log = Mock()
            policy.protect_settings_directory("seerr", self.profile, self.config, log)
            denied.assert_called_once()
            self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o777)
            log.warning.assert_called_once()
            self.assertNotIn(str(self.base), repr(log.mock_calls))

    def test_unprivileged_launch_path_protects_canonical_settings(self):
        if os.geteuid() == 0 or os.getegid() == 0:
            self.skipTest("Run with service identity")
        log = Mock()
        policy.protect_settings_directory("seerr", self.profile, self.config, log)
        log.warning.assert_not_called()
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o770)


class ServiceRootInheritance(unittest.TestCase):
    """Root-level settings share space with state and possibly user downloads."""

    def fixture(self, kind, mode):
        logical, document = {
            "sabnzbd": ("sabnzbd", "sabnzbd.ini"),
            "pgadmin": ("pgadmin/data", "config_local.py"),
            "postgres": ("postgres_data", "postgresql.conf"),
        }[kind]
        self.kind = kind
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.logical = self.base / logical
        self.logical.parent.mkdir(exist_ok=True)
        self.root = self.base / "data"
        self.folder = self.root / kind
        self.folder.mkdir(parents=True)
        self.logical.symlink_to(self.folder)
        self.path = self.folder / document
        self.path.write_bytes(b"existing")
        self.path.chmod(0o600)
        self.owner = os.geteuid() or 1001, os.getegid() or 1001
        if not os.geteuid():
            for path in (self.folder, self.path):
                os.chown(path, *self.owner)
        self.folder.chmod(mode)
        self.profile = dict(
            enabled=True,
            config_dir=str(self.logical),
            config_file=str(self.logical / document),
        )
        self.config = dict(
            puid=self.owner[0], pgid=self.owner[1], data_root=str(self.root)
        )
        self.config[kind] = self.profile
        self.enterContext(
            patch(
                "utils.managed_data_aliases.MANAGED_DATA_ALIASES",
                ((kind, str(self.logical), kind),),
            )
        )

    def launch(self, *, refused=False):
        log = Mock()
        policy.protect_settings_directory(self.kind, self.profile, self.config, log)
        if refused:
            log.warning.assert_called_once()
            self.assertNotIn(str(self.base), repr(log.mock_calls))
        else:
            log.warning.assert_not_called()

    def test_sab_preserves_existing_download_access_but_not_root_replacement(self):
        self.fixture("sabnzbd", 0o777)
        downloads = self.folder / "Downloads"
        downloads.mkdir()
        downloads.chmod(0o755)
        item = downloads / "untouched"
        item.write_bytes(b"download")
        before = [p.stat() for p in (self.root, self.path, downloads, item)]
        with patch.object(os, "scandir", side_effect=AssertionError):
            self.launch()
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o775)
        self.assertEqual(
            before, [p.stat() for p in (self.root, self.path, downloads, item)]
        )
        with patch.object(os, "fchmod", side_effect=AssertionError):
            self.launch()

    @unittest.skipUnless(os.geteuid() == 0, "requires disposable UID/GID drop")
    def test_sab_launch_stops_replacement_by_an_unrelated_identity(self):
        self.fixture("sabnzbd", 0o777)
        self.base.chmod(0o711)
        self.root.chmod(0o711)
        self.path.chmod(0o660)

        def observe():
            problems = set()
            rows = access_posture(
                self.config,
                {self.profile["config_file"]: ("Example", "application settings")},
                {"Example": policy.mapping_for(self.config, self.kind, self.profile)},
                set(),
                problems,
            )
            self.assertFalse(problems)
            return {row["key"]: row["result"] for row in rows}

        parent = "Example:access-sample-application-settings-parent"
        self.assertEqual(observe()[parent], "finding")
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o777)
        os.chown(self.path, 0, 0)
        self.launch(refused=True)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o777)
        os.chown(self.path, *self.owner)
        self.launch()
        after = observe()
        self.assertEqual(after[parent], "pass")
        self.assertEqual(
            after["Example:access-sample-application-settings-file"], "pass"
        )

    def test_matching_default_narrows_new_entries_without_rewriting_settings(self):
        for kind, mode, expected in (
            ("sabnzbd", 0o757, 0o755),
            ("pgadmin", 0o700, 0o700),
            ("postgres", 0o750, 0o750),
        ):
            with self.subTest(kind=kind):
                self.fixture(kind, mode)
                try:
                    for directory in (self.root, self.folder):
                        os.setxattr(directory, DEFAULT, simple())
                except OSError as error:
                    if error.errno in {errno.EOPNOTSUPP, errno.ENOSYS}:
                        self.skipTest("POSIX default ACLs unavailable")
                    raise
                before = self.path.stat()
                self.launch()
                self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), expected)
                self.assertEqual(os.getxattr(self.folder, DEFAULT), simple(0))
                self.assertEqual(os.getxattr(self.root, DEFAULT), simple())
                self.assertEqual(before, self.path.stat())
                if os.geteuid():
                    replacement = self.folder / "replacement"
                    replacement.write_bytes(b"updated")
                    replacement.replace(self.path)
                    self.assertEqual(self.path.read_bytes(), b"updated")
                    self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o660)
                with (
                    patch.object(os, "fchmod", side_effect=AssertionError),
                    patch.object(os, "setxattr", side_effect=AssertionError),
                ):
                    self.launch()

    def test_unverified_service_roots_remain_untouched(self):
        self.fixture("sabnzbd", 0o777)
        with (
            patch.object(os, "fchmod", side_effect=AssertionError),
            patch.object(os, "setxattr", side_effect=AssertionError),
        ):
            for key in ("config_dir", "config_file"):
                with patch.dict(self.profile, {key: str(self.folder)}):
                    self.launch(refused=True)
            for override in (
                {"pgid": self.owner[1] + 1},
                {"puid": 0},
                {self.kind: self.profile.copy()},
            ):
                with patch.dict(self.config, override):
                    self.launch(refused=True)
            with patch.object(policy, "_mount", side_effect=[1, 2]):
                self.launch(refused=True)
            with patch.object(
                os, "listxattr", return_value=["system.posix_acl_access"]
            ):
                self.launch(refused=True)
            with patch.object(os, "getxattr", side_effect=[simple(), simple(0)]):
                self.launch(refused=True)
            os.link(self.path, self.folder / "other")
            self.launch(refused=True)
            self.path.unlink()
            self.path.symlink_to(self.folder / "other")
            self.launch(refused=True)
            self.path.unlink()
            (self.folder / "other").unlink()
            self.launch(refused=True)  # Even an empty service root needs its document.
            self.logical.unlink()
            self.logical.symlink_to(self.base)
            self.launch(refused=True)
            self.logical.unlink()
            self.path.write_bytes(b"existing")
            if not os.geteuid():
                os.chown(self.path, *self.owner)
            self.folder.rename(self.logical)
            self.launch(refused=True)  # A direct directory is not a managed alias.
            for kind in ("pgadmin", "postgres"):
                self.fixture(kind, 0o777)
                self.launch(refused=True)
