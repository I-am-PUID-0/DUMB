"""Shared runtime scanners preserve Silo's hash format and private boundary."""

import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import mock_open, patch

from utils import runtime_artifacts as artifacts
from utils import silo_runtime_cache as silo
from utils.install_cache import InstallCache


class RuntimeArtifactTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "candidate"
        self.root.mkdir(mode=0o700)
        self.cache = InstallCache(root=Path(temporary.name) / "cache")

    def test_silo_profile_hash_and_payload_schema_remain_exact(self):
        identity, compatibility = {
            "source_kind": "branch",
            "branch": "main",
            "commit_sha": "a" * 40,
        }, {"builder": "fixture"}
        expected = artifacts.canonical_digest(
            {
                "format": 1,
                "service": "silo",
                "selector": "branch:main",
                "identity": identity,
                "compatibility": compatibility,
            }
        )
        self.assertEqual(
            expected, silo.artifact_key("branch:main", identity, compatibility)
        )
        (self.root / "program").write_text("executable fixture")
        manifest = self.cache._manifest_for_tree(self.root)
        expected = artifacts.canonical_digest(
            {"format": 1, "service": "silo", "entries": manifest}
        )
        self.assertEqual(expected, silo.payload_digest(self.cache, self.root))

    def test_nested_same_device_mount_rejected_before_tree_scan(self):
        escaped = str(self.root / "user data").replace(" ", r"\040")
        mount = f"1 2 0:1 / {escaped} rw - ext4 /dev/example rw\n"
        for operation in (artifacts.payload_digest, artifacts.observation_digest):
            with (
                self.subTest(operation=operation.__name__),
                patch("builtins.open", mock_open(read_data=mount)),
                patch.object(
                    artifacts.os,
                    "walk",
                    side_effect=AssertionError("must not traverse mount"),
                ),
                self.assertRaisesRegex(ValueError, "nested mount"),
            ):
                operation(self.cache, self.root, service_key="chaptarr")

    def test_normalization_keeps_candidate_private_and_preserves_execute_bit(self):
        (self.root / "nested").mkdir(mode=0o775)
        source, executable = self.root / "nested/source", self.root / "program"
        source.write_text("GitHub archive source")
        source.chmod(0o664)
        executable.write_text("compiled app")
        executable.chmod(0o775)
        with self.assertRaisesRegex(ValueError, "write permissions"):
            artifacts.payload_digest(self.cache, self.root, service_key="chaptarr")
        artifacts.normalize_candidate(self.root, service_key="chaptarr")
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
        self.assertEqual(0o755, stat.S_IMODE(source.parent.stat().st_mode))
        self.assertEqual(0o644, stat.S_IMODE(source.stat().st_mode))
        self.assertEqual(0o755, stat.S_IMODE(executable.stat().st_mode))
        self.assertEqual(
            64,
            len(
                artifacts.payload_digest(self.cache, self.root, service_key="chaptarr")
            ),
        )

    def test_observation_records_writable_legacy_modes_without_qualifying_them(self):
        source = self.root / "source"
        source.write_text("historical source")
        source.chmod(0o664)
        before = artifacts.observation_digest(self.cache, self.root, service_key="silo")
        with self.assertRaises(ValueError):
            artifacts.payload_digest(self.cache, self.root, service_key="silo")
        source.chmod(0o644)
        self.assertNotEqual(
            before,
            artifacts.observation_digest(self.cache, self.root, service_key="silo"),
        )

    def test_hardlinked_program_is_not_silently_normalized_or_cached(self):
        binary = self.root / "program"
        binary.write_text("shared inode")
        os.link(binary, self.root / "alias")
        with self.assertRaisesRegex(ValueError, "type/link"):
            artifacts.normalize_candidate(self.root, service_key="chaptarr")
        with self.assertRaisesRegex(ValueError, "hard.link"):
            artifacts.payload_digest(self.cache, self.root, service_key="chaptarr")

    def test_directory_symlink_is_refused_not_materialized(self):
        directory = self.root / "real"
        directory.mkdir()
        (self.root / "alias").symlink_to("real", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "directory symlink"):
            artifacts.normalize_candidate(self.root, service_key="audiobookshelf")
        with self.assertRaisesRegex(ValueError, "directory symlink"):
            artifacts.payload_digest(
                self.cache, self.root, service_key="audiobookshelf"
            )

    def test_content_key_is_distinct_without_changing_profile(self):
        profile = artifacts.artifact_key("chaptarr", "latest", {}, {})
        first = artifacts.qualified_artifact_key(profile, "a" * 64)
        second = artifacts.qualified_artifact_key(profile, "b" * 64)
        self.assertNotEqual(first, second)
        self.assertEqual(
            first,
            artifacts.canonical_digest(
                {"profile_key": profile, "artifact_manifest_sha256": "a" * 64}
            ),
        )
        self.assertEqual(64, len(first))


if __name__ == "__main__":
    unittest.main()
