"""Exercise actual no-follow handles and inotify on synthetic application trees."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from utils import security_collectors as collectors
from utils import security_targets as targets
from utils.managed_data_aliases import managed_data_aliases, service_data_alias
from utils.security_inventory import Inventory


class AliasTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.alias = self.root / "pgadmin/data"
        self.alias.parent.mkdir()
        self.data_root = self.root / "data"
        self.destination = self.data_root / "pgadmin"
        self.destination.mkdir(parents=True)
        self.alias.symlink_to(self.destination)
        self.relative = Path("profile/settings.ini")
        self.settings = self.destination / self.relative
        self.settings.parent.mkdir()
        self.settings.write_text("not for disclosure")
        self.profile = {
            "enabled": True,
            "process_name": "Example",
            "config_file": str(self.alias / self.relative),
        }
        self.config = {
            "pgadmin": self.profile,
            "data_root": str(self.data_root),
            "puid": os.geteuid(),
            "_integrity_expanded": True,
        }
        self.source = SimpleNamespace(container=False, partial=set(), executables={})
        self.monitor = collectors.Collector()
        self.addCleanup(self.monitor.close)
        # Rebase only the startup declaration, not the observed mapping.
        self.enterContext(
            patch(
                "utils.managed_data_aliases.MANAGED_DATA_ALIASES",
                (("pgadmin", str(self.alias), "pgadmin"),),
            )
        )
        self.enterContext(
            patch.object(
                collectors,
                "project_path",
                side_effect=lambda name: self.root / "controller" / name,
            )
        )
        self.enterContext(
            patch.object(collectors, "_excluded_mounts", return_value=set())
        )
        self.enterContext(
            patch.dict(
                os.environ, {"DUMB_AUTH_CONFIG_PATH": str(self.root / "users.json")}
            )
        )

    def inspect(self, previous=None):
        rows, _ = self.monitor._integrity(self.config, self.source, previous or {})
        self.monitor.committed()
        self.assertNotIn(str(self.root), json.dumps(rows))
        self.assertNotIn("not for disclosure", json.dumps(rows))
        return next(row for row in rows if row["key"] == "Example:application settings")

    def test_settings_are_never_hashed_through_logical_or_physical_names(self):
        self.source.executables["Example"] = str(self.settings)
        with patch.object(collectors, "_digest", side_effect=AssertionError):
            result = self.inspect()
            self.assertEqual(result["coverage"], "metadata")
            self.assertIn(result["watch"], {"active", "periodic"})
            self.assertNotIn("fingerprint", result)
            self.profile["config_file"] = str(self.settings)
            self.assertEqual(self.inspect()["coverage"], "metadata")
            self.profile["config_file"] = str(self.alias / self.relative)
            self.config["_integrity_expanded"] = False
            self.monitor._integrity(self.config, self.source, {})

    def linked_scan(self, program, prior=None):
        self.source.executables["Example"] = str(program)
        # Include the translated settings binding even with Expanded disabled.
        self.config["_integrity_expanded"] = False

        def sensitive(config, expanded):
            return (
                {self.profile["config_file"]: ("Example", "application settings")}
                if expanded
                else {}
            )

        with patch.object(collectors, "_sensitive", side_effect=sensitive):
            rows, _ = self.monitor._integrity(self.config, self.source, prior or {})
        self.monitor.committed()
        return next(r for r in rows if r["key"] == "Example:executable")

    def test_modification_via_second_link_still_checks_saved_fingerprint(self):
        program = self.root / "program"
        program.write_text("original")
        baseline = self.linked_scan(program)
        other = self.root / "other"
        os.link(program, other)
        other.write_text("new release")
        changed = self.linked_scan(program, {baseline["key"]: baseline})
        self.assertEqual(changed["coverage"], "fingerprinted")
        self.assertEqual(changed["rule"], "executable-integrity")
        self.assertNotEqual(changed["fingerprint"], baseline["fingerprint"])
        self.assertEqual(changed["baseline"], baseline["baseline"])

    def test_protected_hardlink_is_never_read_or_restored_from_cache(self):
        program = self.root / "program"
        program.write_text("old")
        original = self.linked_scan(program)
        program.unlink()
        os.link(self.settings, program)
        with patch.object(collectors, "_digest", side_effect=AssertionError):
            row = self.linked_scan(program, {original["key"]: original})
            self.assertEqual(row["rule"], "executable-unverified")
            self.assertEqual(row["coverage"], "metadata")
            self.assertEqual(row["baseline"], original["baseline"])
            self.assertNotIn("fingerprint", row)
            # A prior cache entry for exactly this signature must not be used.
            cached = {**original, "signature": row["signature"]}
            self.monitor._verified[cached["key"]] = cached["fingerprint"]
            self.assertNotIn(
                "fingerprint", self.linked_scan(program, {cached["key"]: cached})
            )
            self.assertNotIn("rule", self.linked_scan(program))

    def test_unresolved_protected_identity_blocks_read_and_unchanged_budget_is_not_a_finding(
        self,
    ):
        program = self.root / "program"
        program.write_text("original")
        original = self.linked_scan(program)
        os.link(program, self.root / "other")
        program.write_text("changed")
        self.alias.unlink()
        self.alias.symlink_to(self.root / "foreign")
        with patch.object(collectors, "_digest", side_effect=AssertionError):
            failed = self.linked_scan(program, {original["key"]: original})
            self.assertEqual(failed["rule"], "executable-unverified")
            self.assertNotIn("fingerprint", failed)
            self.assertNotIn("rule", self.linked_scan(program))
        self.alias.unlink()
        self.alias.symlink_to(self.destination)
        current = self.linked_scan(program)
        self.monitor.close()
        with patch.object(collectors, "_HASH_BUDGET_BYTES", 0):
            unchanged = self.linked_scan(program, {current["key"]: current})
        self.assertEqual(unchanged["coverage"], "metadata")
        self.assertNotIn("rule", unchanged)

    def test_changed_settings_binding_after_open_is_rechecked_before_digest(self):
        program = self.root / "program"
        program.write_text("fixture")
        os.link(program, self.root / "other")
        read = collectors.binding

        def swapped(*args):
            target = read(*args)
            if target.info and target.info.st_ino == self.settings.stat().st_ino:
                self.alias.unlink()
                self.alias.symlink_to(self.root / "foreign")
            return target

        with (
            patch.object(collectors, "binding", side_effect=swapped),
            patch.object(collectors.hashlib, "sha256", side_effect=AssertionError),
        ):
            row = self.linked_scan(program)
        self.assertNotIn("fingerprint", row)
        self.assertEqual(row["coverage"], "metadata")

    def test_absent_leaf_is_distinct_from_unavailable_parent(self):
        prior = self.inspect()
        old = {prior["key"]: prior}
        self.settings.unlink()
        missing = self.inspect(old)
        self.assertEqual(missing["coverage"], "absent")
        self.assertEqual(missing["rule"], "target-missing")
        self.settings.parent.rmdir()
        failed = self.inspect(old)
        self.assertEqual(failed["coverage"], "unavailable")
        self.assertEqual(failed["watch"], "unavailable")
        self.assertNotIn("rule", failed)
        self.assertIn("Parent", failed["reason"])

    def test_changed_alias_is_not_authority_to_inspect_another_service(self):
        self.alias.unlink()
        other = self.data_root / "other"
        other.mkdir()
        for location in (
            other,
            self.root / "wrong" / "pgadmin",
            "../../data/pgadmin",
            str(self.destination) + "/../pgadmin",
        ):
            with self.subTest(location=location):
                self.alias.symlink_to(location)
                row = self.inspect()
                self.assertEqual(row["coverage"], "unavailable")
                self.assertIn("alias", row["reason"])
                self.alias.unlink()
        self.alias.symlink_to(self.destination)
        self.config["data_root"] = str(self.root / "another")
        self.assertEqual(self.inspect()["coverage"], "unavailable")

    def test_puid_or_controller_owned_link_but_not_unrelated_owner(self):
        info = self.alias.lstat()

        def as_owner(uid):
            actual = os.fstat

            def fake(fd):
                value = actual(fd)
                if (value.st_dev, value.st_ino) == (info.st_dev, info.st_ino):
                    return SimpleNamespace(
                        st_dev=value.st_dev,
                        st_ino=value.st_ino,
                        st_uid=uid,
                        st_ctime_ns=value.st_ctime_ns,
                        st_nlink=value.st_nlink,
                        st_mode=value.st_mode,
                    )
                return value

            with patch.object(os, "fstat", side_effect=fake):
                return self.inspect()

        self.config["puid"] = os.geteuid() + 10
        for uid in (0, os.geteuid(), self.config["puid"]):
            self.assertEqual(as_owner(uid)["coverage"], "metadata")
        self.assertEqual(as_owner(os.geteuid() + 20)["coverage"], "unavailable")

    def test_declared_alias_only_applies_to_its_service(self):
        self.config["radarr"] = self.config.pop("pgadmin")
        self.assertEqual(self.inspect()["coverage"], "unavailable")

    def test_real_directory_and_nested_link_or_mount(self):
        self.alias.unlink()
        self.destination.rename(self.alias)
        self.assertEqual(self.inspect()["coverage"], "metadata")
        (self.alias / "profile").rename(self.alias / "moved")
        (self.alias / "profile").symlink_to(self.alias / "moved")
        self.assertEqual(self.inspect()["coverage"], "unavailable")
        (self.alias / "profile").unlink()
        (self.alias / "moved").rename(self.alias / "profile")
        with patch.object(targets, "_mount", side_effect=[12, 25]):
            result = self.inspect()
            self.assertEqual(result["coverage"], "unavailable")
            self.assertIn("mount", result["reason"])

    def test_alias_destination_and_leaf_mount_ids_must_match_data_root(self):
        for stamps in ([11, 22], [11, 11, 22], [11, 11, 11, 22]):
            with (
                self.subTest(stamps=stamps),
                patch.object(targets, "_mount", side_effect=stamps),
            ):
                row = self.inspect()
                self.assertEqual(row["coverage"], "unavailable")
                self.assertIn("mount", row["reason"])
        with patch.object(
            collectors, "_excluded_mounts", return_value={self.data_root}
        ):
            self.assertEqual(self.inspect()["coverage"], "unavailable")

    def test_refuse_a_second_link_at_declared_destination(self):
        relocated = self.root / "relocated"
        self.destination.rename(relocated)
        self.destination.symlink_to(relocated)
        self.assertEqual(self.inspect()["coverage"], "unavailable")

    def test_alias_race_discards_evidence_without_erasing_original_baseline(self):
        first = self.inspect()
        original = collectors._file_row

        def swapped(*args):
            original(*args)
            self.alias.unlink()
            self.alias.symlink_to(self.root / "foreign")

        with patch.object(collectors, "_file_row", side_effect=swapped):
            row = self.inspect({first["key"]: first})
        self.assertEqual(row["coverage"], "unavailable")
        self.assertNotIn("signature", row)
        self.assertNotIn("rule", row)

    def test_unchanged_link_to_a_replaced_directory_invalidates_evidence(self):
        original = collectors._file_row

        def swapped(*args):
            original(*args)
            self.settings.parent.rename(self.destination / "old")
            self.settings.parent.mkdir()
            self.settings.write_text("replacement")

        with patch.object(collectors, "_file_row", side_effect=swapped):
            row = self.inspect()
        self.assertEqual(row["coverage"], "unavailable")
        self.assertNotIn("signature", row)
        self.assertNotIn("rule", row)

    def test_no_os_exception_details_in_unavailable_reason(self):
        with patch.object(
            targets, "_mount", side_effect=PermissionError(str(self.settings))
        ):
            self.assertEqual(self.inspect()["reason"], "Permission denied.")

    def test_periodic_fallback_has_explicit_reason(self):
        with patch.object(self.monitor._watcher, "watch", return_value=False):
            row = self.inspect()
        self.assertEqual(row["watch"], "periodic")
        self.assertIn("periodic", row["reason"])

    def test_revalidate_descriptor_target_and_preserve_foreign_owner_evidence(self):
        # Exercise the same path filter used for the ordinary and service UID scans.
        issues = set()
        sensitive, checks = collectors._descriptor_targets(self.config, issues)
        self.assertIn(str(self.settings), sensitive)
        self.assertNotIn(str(self.alias / self.relative), sensitive)
        proc = self.root / "proc"
        folder = proc / "41/fd"
        folder.mkdir(parents=True)
        (folder / "2").symlink_to(self.settings)
        (proc / "41/stat").write_text("41 (example) S 1 " + "0 " * 17 + "421")
        inventory = Inventory({}, {}, proc, 2, False)
        inventory.stats[41] = (1, 421)
        inventory.rows[41] = {"key": "1:41:421", "start_ticks": 421, "service": "Other"}
        inventory._inspect_fds(41, sensitive)
        (observed,) = collectors._verified_files(inventory, sensitive, checks, issues)
        self.assertEqual(observed["rule"], "cross-service-descriptor")
        self.assertEqual(observed["owner"], "Example")
        self.assertNotIn(str(self.root), json.dumps(observed))
        self.settings.write_text("in place edit")
        [written] = collectors._verified_files(inventory, sensitive, checks, issues)
        self.assertEqual(written["rule"], "cross-service-descriptor")
        new_file = self.settings.with_suffix(".new")
        new_file.write_text("atomic replacement")
        new_file.replace(self.settings)
        [replaced] = collectors._verified_files(inventory, sensitive, checks, issues)
        self.assertEqual(replaced["rule"], "cross-service-descriptor")
        inventory.rows[41]["service"] = "Example"
        (related,) = collectors._verified_files(inventory, sensitive, checks, issues)
        self.assertNotIn("rule", related)
        self.alias.unlink()
        self.alias.symlink_to(self.data_root / "other")
        self.assertFalse(
            collectors._verified_files(inventory, sensitive, checks, issues)
        )
        self.assertIn("protected target changed during inspection", issues)

    def test_unknown_mounts_cannot_promote_an_alias_to_descriptor_evidence(self):
        for kwargs in ({"return_value": {self.data_root}}, {"side_effect": OSError}):
            issues = set()
            with patch.object(collectors, "_excluded_mounts", **kwargs):
                sensitive, _ = collectors._descriptor_targets(self.config, issues)
            self.assertTrue(issues)
            self.assertNotIn(str(self.settings), sensitive)
            self.assertNotIn(str(self.alias / self.relative), sensitive)

    def test_listener_requires_real_alias_not_just_matching_physical_name(self):
        logical = self.alias / self.relative

        def matched():
            return targets.managed_image_matches(
                self.config, "pgadmin", self.profile, logical, str(self.settings)
            )

        self.assertTrue(matched())
        self.alias.unlink()
        self.assertFalse(matched())


class Declarations(unittest.TestCase):
    def test_known_and_conditional_aliases(self):
        pairs = dict(managed_data_aliases("/data"))
        self.assertEqual(pairs["/pgadmin/data"], "/data/pgadmin")
        self.assertEqual(pairs["/traefik-proxy-admin"], "/data/traefik_proxy_admin")
        self.assertNotIn("/infinidysk", pairs)
        self.assertNotIn("/cli_debrid/data", pairs)
        self.assertEqual(
            service_data_alias("cli_battery", {}, "/data"),
            (Path("/cli_debrid/data"), Path("/data/cli_debrid")),
        )
        self.assertIsNone(
            service_data_alias("infinidysk", {"runtime_generation": "2"}, "/data")
        )
        self.assertEqual(
            service_data_alias("infinidysk", {"config_dir": "/nzbdav"}, "/data"),
            (Path("/nzbdav"), Path("/data/nzbdav")),
        )
        self.assertIsNone(service_data_alias("unknown", {}, "/data"))
