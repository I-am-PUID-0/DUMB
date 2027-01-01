"""Offline image-stamp and integrity evidence checks, using disposable files."""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_runtime_origins
from utils import runtime_origins as origins, security_collectors as collectors
from utils import security_package as package
from utils.security_evidence import annotate_findings


class PackageEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_runtime_origins.RuntimeOriginTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.image = self.fixture.image
        for name in origins.CONTROLLER_TARGETS:
            path = self.image / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"packaged " + name.encode())
            path.chmod(0o644)
        self.app = self.image / "main.py"
        self.manifest = self.fixture.manifest.with_name(origins.CONTROLLER_MANIFEST)
        self.inventory = SimpleNamespace(
            container=True, lxc_guest=False, executables={}, partial=set()
        )
        self.collector = collectors.Collector()
        self.addCleanup(self.collector.close)
        self.old = {}
        self.enterContext(patch.object(package, "IMAGE_ROOT", self.image))
        self.enterContext(
            patch.object(
                collectors, "project_path", side_effect=lambda n: self.image / n
            )
        )
        self.enterContext(patch.object(collectors, "_sensitive", return_value={}))
        self.enterContext(
            patch.object(collectors, "_excluded_mounts", return_value={Path("/etc")})
        )
        self.enterContext(patch.object(origins, "_mounts", return_value=[]))

    def inspect(self, name="main.py"):
        rows, _ = self.collector._integrity({}, self.inventory, self.old)
        self.collector.committed()
        self.old = {r["key"]: r for r in rows}
        return self.old["DUMB:" + name]

    def stamp(self, build="image-A"):
        return self.fixture.stamp(build_id=build, stamp_controller=True)

    def test_cli_records_complete_projection_without_runtime_version_trust(self):
        with (
            patch.object(
                sys,
                "argv",
                [
                    "runtime_origins.py",
                    "--root",
                    str(self.image),
                    "--build-id",
                    "image-fixture",
                ],
            ),
            patch.object(origins, "_abi_profile", return_value={}),
            patch.dict(
                os.environ,
                {
                    "DUMB_VERSION": "",
                    "DUMB_FRONTEND_SOURCE_KIND": "release",
                    "DUMB_FRONTEND_REF": "test",
                    "DUMB_FRONTEND_SHA": "",
                    "DUMB_FRONTEND_PACKAGE_VERSION": "test",
                },
            ),
        ):
            origins.main()
        doc = json.loads(self.manifest.read_bytes())
        self.assertEqual(set(doc["files"]), set(origins.CONTROLLER_TARGETS))
        self.assertEqual(self.manifest.stat().st_mode & 0o777, 0o644)
        self.assertNotIn("image-fixture", self.manifest.read_text())
        for service in origins.RUNTIME_PATHS:
            identity = origins.read_runtime_origin(service)["identity"]
            self.assertEqual(identity["controller_sha256"], origins._digest(doc))
            self.assertEqual(identity["build_id_sha256"], doc["build_id_sha256"])
        self.inspect()
        for name in origins.CONTROLLER_TARGETS:
            row = self.old["DUMB:" + name]
            self.assertEqual(row["package_state"], "matched")
            self.assertNotIn("rule", row)
            self.assertNotIn("baseline_changed", row)
            self.assertNotIn(str(self.image), json.dumps(row))
            self.assertNotIn(doc["build_id_sha256"], json.dumps(row))

    def test_packaged_upgrade_retains_original_hash_and_high_warning(self):
        # First boot can predate image evidence entirely.
        original = self.inspect()
        self.assertEqual(original["package_state"], "unavailable")
        self.app.write_bytes(b"replacement image")
        self.stamp("image-B")
        with patch.dict(os.environ, {"DUMB_VERSION": "arbitrary display version"}):
            changed = self.inspect()
        self.assertTrue(changed["baseline_changed"])
        self.assertEqual(changed["baseline"], original["fingerprint"])
        self.assertEqual(changed["package_state"], "matched")
        self.assertIn("does not verify", changed["context"])
        self.assertEqual(
            (changed["severity"], changed["rule"]), ("high", "executable-integrity")
        )
        self.assertEqual(self.inspect()["baseline"], original["fingerprint"])

        # Returning to the old known bytes is no longer a package match.
        self.app.write_bytes(b"packaged main.py")
        mismatch = self.inspect()
        self.assertFalse(mismatch["baseline_changed"])
        self.assertEqual(mismatch["package_state"], "mismatch")
        self.assertEqual(mismatch["rule"], "controller-package-mismatch")
        self.assertEqual(mismatch["severity"], "high")

    def test_uncorroborated_version_change_and_first_sample_still_warn(self):
        self.stamp()
        self.app.write_bytes(b"different bytes before first observation")
        with patch.dict(os.environ, {"DUMB_VERSION": "newer"}):
            row = self.inspect()
        self.assertEqual(row["rule"], "controller-package-mismatch")
        self.assertEqual(row["severity"], "high")
        self.assertEqual(row["package_state"], "mismatch")
        self.assertNotIn("baseline_changed", row)

    def test_incomplete_build_is_rejected(self):
        self.app.unlink()
        with self.assertRaises(origins.RuntimeOriginError):
            self.stamp()
        self.assertFalse(self.manifest.exists())

    def test_misbound_or_unavailable_manifest_is_not_a_match(self):
        self.stamp()
        previous = self.manifest.read_bytes()
        self.stamp("image-B")
        correct = self.manifest.read_bytes()
        for value in (
            previous,
            b"{",
            b"[]",
            b"0" * 4097,
            correct.replace(
                b'"schema_version":1', b'"schema_version":1,"schema_version":1'
            ),
        ):
            self.manifest.write_bytes(value)
            self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.manifest.write_bytes(correct)
        self.assertEqual(self.inspect()["package_state"], "matched")
        self.manifest.chmod(0o666)
        self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.manifest.chmod(0o644)
        copy = self.manifest.with_suffix(".copy")
        self.manifest.rename(copy)
        self.manifest.symlink_to(copy)
        self.assertEqual(self.inspect()["package_state"], "unavailable")

    def test_no_claim_for_unsafe_target_native_guest_mount_or_unsupported_root(self):
        self.stamp()
        self.inventory.container = False
        self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.inventory.container = True
        self.inventory.lxc_guest = True
        self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.inventory.lxc_guest = False
        with patch.object(package, "IMAGE_ROOT", self.image.parent):
            self.assertEqual(self.inspect()["package_state"], "unavailable")
        for location in (
            self.manifest,
            self.manifest.parent.parent,
            self.fixture.manifest,
            self.app,
        ):
            with patch.object(origins, "_mounts", return_value=[location]):
                self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.app.chmod(0o666)
        self.assertEqual(self.inspect()["rule"], "unsafe-mode")
        self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.app.chmod(0o644)
        os.link(self.app, self.image / "other")
        self.assertEqual(self.inspect()["package_state"], "unavailable")

    def test_changed_evidence_and_missing_hash_have_no_success_signal(self):
        self.stamp()
        first = self.inspect()
        self.app.write_bytes(b"replacement image")
        self.stamp("image-B")
        with patch.object(collectors, "_HASH_BUDGET_BYTES", 0):
            no_digest = self.inspect()
        self.assertEqual(no_digest["rule"], "executable-unverified")
        self.assertEqual(no_digest["package_state"], "unavailable")
        self.assertNotIn("baseline_changed", no_digest)
        before = package.snapshot(self.inventory, self.image, set())
        self.stamp("image-C")
        after = package.snapshot(self.inventory, self.image, set())
        with patch.object(package, "snapshot", side_effect=(before, after)):
            output = self.inspect()
        self.assertEqual(output["baseline"], first["fingerprint"])
        self.assertEqual(output["package_state"], "unavailable")
        self.assertEqual(output["rule"], "executable-integrity")
        self.assertTrue(output["baseline_changed"])

    def test_source_replacement_during_scan_cannot_display_an_image_match(self):
        self.stamp()
        before = package.snapshot(self.inventory, self.image, set())
        copy = self.image / "new"
        copy.write_bytes(self.app.read_bytes())
        copy.replace(self.app)
        after = package.snapshot(self.inventory, self.image, set())
        with patch.object(package, "snapshot", side_effect=(before, after)):
            self.assertEqual(self.inspect()["package_state"], "unavailable")
        self.assertEqual(self.inspect()["package_state"], "matched")

    def test_protected_sources_and_manifest_are_not_used_for_package_matching(self):
        self.stamp()
        with patch.object(
            collectors,
            "_sensitive",
            return_value={str(self.app): ("DUMB", "authentication database")},
        ):
            self.inspect("utils/processes.py")
            self.assertNotIn("DUMB:main.py", self.old)
            row = self.old["DUMB:authentication database"]
            self.assertNotIn("package_state", row)
            self.assertNotIn("fingerprint", row)
        with patch.object(package, "_manifest", side_effect=AssertionError):
            for protected in (self.manifest, self.fixture.manifest):
                self.assertIsNone(
                    package.snapshot(self.inventory, self.image, {protected})
                )

    def test_package_and_saved_findings_have_independent_observation_state(self):
        def result(rule, item, *, complete=True):
            finding = dict(
                service="DUMB",
                section="findings",
                rule=rule,
                last_seen=1,
                evidence_section="integrity",
                evidence_key="DUMB:main.py",
            )
            annotate_findings(
                [finding],
                {"integrity": (2, 5, complete)},
                {"integrity": [item]},
                guest=False,
                listeners_only=False,
                now=3,
            )
            return finding["observation_state"]

        self.stamp()
        self.inspect()
        self.app.write_bytes(b"updated")
        self.stamp("image-B")
        changed = self.inspect()
        package_rule = "controller-package-mismatch"
        baseline_rule = "executable-integrity"
        self.assertEqual(result(package_rule, changed), "historical")
        self.assertEqual(result(baseline_rule, changed), "current")
        self.assertEqual(result(package_rule, changed, complete=False), "unknown")
        self.assertEqual(
            result(package_rule, {**changed, "package_state": "unavailable"}), "unknown"
        )
        self.assertEqual(
            result(package_rule, {**changed, "fingerprint": None}), "unknown"
        )
        self.app.write_bytes(b"outside either reference")
        changed = self.inspect()
        self.assertEqual(result(package_rule, changed), "current")
        self.assertEqual(result(baseline_rule, changed), "current")
        self.app.write_bytes(b"packaged main.py")
        restored = self.inspect()
        self.assertEqual(result(package_rule, restored), "current")
        self.assertEqual(result(baseline_rule, restored), "historical")
        self.assertEqual(result(baseline_rule, restored, complete=False), "unknown")
