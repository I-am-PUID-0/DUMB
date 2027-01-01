"""Permission checks use disposable metadata only; never touch deployed settings."""

import errno
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from utils import security_access as access
from utils import security_access_probe as probe
from utils import security_collectors as collectors
from utils.security_evidence import annotate_findings
from utils.security_targets import Mapping


class SettingsAccess(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "settings"
        self.folder.mkdir()
        self.path = self.folder / "private-name.ini"
        self.path.write_text("not for output")
        self.path.chmod(0o600)
        self.config = {"puid": 12345, "pgid": 12345}
        self.targets = {str(self.path): ("DUMB", "authentication database")}
        self.problems = set()

    def collect(self, *, mappings=None, excluded=frozenset()):
        rows = access.access_posture(
            self.config, self.targets, mappings or {}, excluded, self.problems
        )
        encoded = json.dumps([rows, sorted(self.problems)])
        for secret in (str(self.root), self.path.name, "not for output"):
            self.assertNotIn(secret, encoded)
        result = {r["key"]: r for r in rows}
        self.assertEqual(len(rows), len(result))
        return result

    def test_probe_never_opens_settings_for_io(self):
        snapshot = access._snapshot(self.path, set(), None)
        real_open = os.open
        flags = []

        def checked(name, mode, **kwargs):
            flags.append(mode)
            return real_open(name, mode, **kwargs)

        with patch.object(probe.os, "open", side_effect=checked):
            self.assertEqual(probe._check(snapshot.request), [True, True, True])
        self.assertTrue(flags)
        self.assertTrue(all(f & os.O_PATH and f & os.O_NOFOLLOW for f in flags))

    def test_probe_rejects_changed_or_non_regular_leaf(self):
        snapshot = access._snapshot(self.path, set(), None)
        self.path.unlink()
        self.path.symlink_to(self.folder)
        self.assertIsNone(probe._check(snapshot.request))
        self.assertIsNone(access._snapshot(self.path, set(), None))
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertIsNone(access._snapshot(self.path, set(), None))

    def test_unsupported_access_check_is_not_denial(self):
        def unsupported(*args):
            probe.ctypes.set_errno(errno.EINVAL)
            return -1

        with patch.object(probe, "_ACCESS", side_effect=unsupported):
            with self.assertRaises(OSError):
                probe._allowed(-1, os.W_OK)

    def test_malformed_probe_or_missing_privilege_is_unknown(self):
        for response in (b"null", b"bad", b"[[]]", b"[[1, 0, 0]]", b"[null]", b"[]"):
            with (
                self.subTest(response=response),
                patch.object(access.os, "geteuid", return_value=0),
                patch.object(
                    access.subprocess,
                    "run",
                    return_value=SimpleNamespace(stdout=response),
                ),
            ):
                self.assertEqual(access._probe((100, 101), {1: []}), {})
        with (
            patch.object(access.os, "geteuid", return_value=0),
            patch.object(
                access.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("probe", 1.5),
            ),
        ):
            rows = self.collect()
        self.assertTrue(self.problems)
        self.assertEqual(
            rows["DUMB:access-service-authentication-database-file"]["result"],
            "unknown",
        )
        with patch.object(access.subprocess, "run") as run:
            for actor in (
                (0, 1),
                (1, 0),
                (-1, 1),
                (1, 2**32 - 1),
                (True, True),
                (None, 12),
            ):
                self.assertEqual(access._probe(actor, {0: []}), {})
            with patch.object(access.os, "geteuid", return_value=1000):
                self.assertEqual(access._probe((100, 101), {0: []}), {})
        run.assert_not_called()

    def test_dropped_identity_must_not_retain_groups_or_capabilities(self):
        with (
            patch.object(probe.os, "getuid", return_value=1),
            patch.object(probe.os, "geteuid", return_value=1),
            patch.object(probe.os, "getgid", return_value=2),
            patch.object(probe.os, "getegid", return_value=2),
            patch.object(probe.os, "getgroups", return_value=[3]) as groups,
        ):
            with self.assertRaises(PermissionError):
                probe.inspect([1, 2, []])
            groups.return_value = []
            with patch("builtins.open", return_value=io.StringIO("CapEff:\t1\n")):
                with self.assertRaises(PermissionError):
                    probe.inspect([1, 2, []])

    def test_bounded_isolated_batches_sample_non_service_identity(self):
        self.config.update(puid=65534, pgid=65533)
        extra = self.folder / "another.ini"
        extra.touch()
        self.targets[str(extra)] = ("Example", "application settings")
        with (
            patch.object(access.os, "geteuid", return_value=0),
            patch.object(
                access.subprocess, "run", return_value=SimpleNamespace(stdout=b"[]")
            ) as run,
        ):
            self.collect()
        self.assertEqual(run.call_count, 2)
        self.assertEqual([c.kwargs["user"] for c in run.call_args_list], [65534, 65532])
        self.assertEqual(
            [len(json.loads(c.kwargs["input"])[2]) for c in run.call_args_list], [1, 2]
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"], {})
            self.assertEqual(call.kwargs["extra_groups"], [])
            self.assertLessEqual(call.kwargs["timeout"], 2)
            self.assertNotIn(str(self.root), repr(call.args))
            self.assertNotIn(b"not for output", call.kwargs["input"])
        with patch.object(access, "_LIMIT", 1):
            rows = self.collect()
        self.assertFalse(any(row["service"] == "Example" for row in rows.values()))
        self.assertIn("settings access target limit reached", self.problems)

    def test_controller_mode_risk_still_surfaces_with_failed_probe(self):
        self.path.chmod(0o666)
        with patch.object(access, "_probe", return_value={}):
            rows = self.collect()
        self.assertEqual(
            rows["permission-authentication-database"]["result"], "finding"
        )
        self.assertEqual(
            rows["DUMB:access-service-authentication-database-file"]["result"],
            "unknown",
        )

    def test_ancestor_search_change_cannot_leave_a_stale_pass(self):
        snapshot = access._snapshot(self.path, set(), None)
        self.root.chmod(0o711)
        self.assertIsNone(probe._check(snapshot.request))

        def change_ancestor(*args):
            self.root.chmod(0o700)
            return {0: [False, False, False]}

        with patch.object(access, "_probe", side_effect=change_ancestor):
            rows = self.collect()
        self.assertTrue(all(r["result"] == "unknown" for r in rows.values()))

    def test_parent_changed_after_measurement_invalidates_evidence(self):
        def stale(*args):
            self.folder.chmod(
                0o711 if stat.S_IMODE(self.folder.stat().st_mode) == 0o755 else 0o700
            )
            return {0: [True, True, True]}

        with patch.object(access, "_probe", side_effect=stale):
            rows = self.collect()
        self.assertTrue(all(row["result"] == "unknown" for row in rows.values()))

    def test_mount_identity_drift_is_unknown_even_for_the_same_inode(self):
        with (
            patch.object(access, "_mount", side_effect=[10, 10, 11, 11]),
            patch.object(access, "_probe", return_value={0: [False, False, False]}),
        ):
            rows = self.collect()
        self.assertTrue(all(row["result"] == "unknown" for row in rows.values()))

    def test_service_settings_read_only_is_not_a_high_risk(self):
        self.targets = {str(self.path): ("DUMB", "controller settings")}
        with patch.object(access, "_probe", return_value={0: [True, False, False]}):
            rows = self.collect()
        self.assertEqual(
            rows["DUMB:access-service-controller-settings-file"]["severity"], "low"
        )
        self.assertEqual(
            rows["DUMB:access-sample-controller-settings-file"]["severity"], "high"
        )

    def test_individual_mount_does_not_imply_replacement(self):
        with (
            patch.object(access, "_mount", side_effect=[10, 11, 10, 11]),
            patch.object(access, "_probe", return_value={0: [True, False, True]}),
        ):
            rows = self.collect()
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-parent"]["result"],
            "unknown",
        )
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-file"]["result"], "finding"
        )

    def test_excluded_or_unverified_mapping_never_reaches_child(self):
        link = self.root / "logical"
        link.symlink_to(self.folder)
        self.targets = {str(link / self.path.name): ("Example", "application settings")}
        mapping = Mapping(link, self.folder, frozenset({os.geteuid()}))
        with patch.object(
            access, "_probe", return_value={0: [True, False, True]}
        ) as child:
            rows = self.collect(mappings={"Example": mapping})
            self.assertEqual(child.call_args.args[1][0][0], str(self.path))
            self.assertEqual(
                rows["Example:access-sample-application-settings-file"]["severity"],
                "medium",
            )
            self.assertEqual(
                rows["Example:access-sample-application-settings-parent"]["severity"],
                "high",
            )
        with patch.object(access.subprocess, "run") as run:
            rows = self.collect(mappings={"Example": mapping}, excluded={self.folder})
            self.assertTrue(all(row["result"] == "unknown" for row in rows.values()))
            link.unlink()
            link.symlink_to(self.root)
            rows = self.collect(mappings={"Example": mapping})
            self.assertTrue(all(row["result"] == "unknown" for row in rows.values()))
            run.assert_not_called()

    def test_only_expanded_posture_checks_applications_and_history_joins_by_key(self):
        self.config["example"] = {
            "enabled": True,
            "process_name": "Example",
            "config_file": str(self.path),
        }
        self.config["_controller_config_path"] = str(self.folder / "missing.ini")
        inventory = SimpleNamespace(rows={}, pid=0)
        with (
            patch.dict(
                os.environ,
                {"DUMB_AUTH_CONFIG_PATH": str(self.folder / "not-created.ini")},
            ),
            patch.object(access, "_probe", return_value={}) as worker,
        ):
            minimal = collectors._posture(self.config, inventory, set())
            self.assertFalse(any(row["service"] == "Example" for row in minimal))
            self.config["_integrity_expanded"] = True
            worker.side_effect = lambda identity, reqs: {
                i: [True, False, False] for i in reqs
            }
            expanded = collectors._posture(self.config, inventory, set())
            row = next(
                r for r in expanded if r["service"] == "Example" and r.get("rule")
            )
        finding = {
            **row,
            "section": "findings",
            "last_seen": 8,
            "evidence_section": "posture",
            "evidence_key": row["key"],
        }
        for state, expected in (
            ("finding", "current"),
            ("unknown", "unknown"),
            ("pass", "historical"),
        ):
            item = {**row, "result": state}
            if state != "finding":
                item.pop("rule")
            annotate_findings(
                [finding],
                {"posture": (10, 20, False)},
                {"posture": [item]},
                guest=False,
                listeners_only=False,
                now=11,
            )
            self.assertEqual(finding["observation_state"], expected)

    @unittest.skipUnless(os.geteuid() == 0, "requires disposable UID/GID drop")
    def test_real_service_owner_and_sample_scope(self):
        self.root.chmod(0o711)
        self.folder.chmod(0o777)
        os.chown(self.path, self.config["puid"], self.config["pgid"])
        before = self.path.stat()
        rows = self.collect()
        self.assertFalse(self.problems)
        self.assertEqual(rows["permission-authentication-database"]["result"], "pass")
        self.assertEqual(
            rows["DUMB:access-service-authentication-database-file"]["severity"], "high"
        )
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-file"]["result"], "pass"
        )
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-parent"]["severity"],
            "high",
        )
        self.assertEqual(before.st_ctime_ns, self.path.stat().st_ctime_ns)
        self.folder.chmod(0o1777)
        self.path.chmod(0o644)
        rows = self.collect()
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-file"]["result"], "finding"
        )
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-parent"]["result"], "pass"
        )
        self.assertEqual(
            rows["DUMB:access-service-authentication-database-parent"]["result"],
            "finding",
        )
        self.root.chmod(0o700)
        rows = self.collect()
        self.assertEqual(
            rows["DUMB:access-sample-authentication-database-file"]["result"], "pass"
        )
        self.assertEqual(
            rows["DUMB:access-service-authentication-database-file"]["result"], "pass"
        )
