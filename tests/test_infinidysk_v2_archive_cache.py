"""The existing accepted native release digest, not mutable cache, authorizes bytes."""

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from utils.install_cache import InstallCache
from utils import infinidysk_v2_releases as releases


class NativeArchiveCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.body = b"dummy native release archive bytes"
        self.plan = {
            "archive_sha256": hashlib.sha256(self.body).hexdigest(),
            "archive_size": len(self.body),
        }
        self.cache = InstallCache(self.root / "cache")
        self.enterContext(
            patch("utils.install_cache.install_cache_enabled", return_value=True)
        )

    def test_accepted_archive_survives_offline_recreation(self):
        with patch.object(
            releases,
            "_download",
            side_effect=lambda _plan, path: Path(path).write_bytes(self.body),
        ) as download:
            releases._cached_download(
                self.plan, self.root / "first.tar.gz", cache=self.cache
            )
        download.assert_called_once()
        with patch.object(releases, "_download", side_effect=AssertionError("network")):
            releases._cached_download(
                self.plan, self.root / "offline.tar.gz", cache=self.cache
            )
        self.assertEqual(self.body, (self.root / "offline.tar.gz").read_bytes())

    def test_cache_lookup_race_cannot_authorize_different_bytes(self):
        wrong = self.root / "wrong"
        wrong.write_bytes(b"x" * len(self.body))
        with (
            patch.object(self.cache, "lookup_content", return_value=wrong),
            patch.object(releases, "_download") as download,
            self.assertRaises(releases.NativeReleaseError),
        ):
            releases._cached_download(
                self.plan, self.root / "copied.tar.gz", cache=self.cache
            )
        download.assert_not_called()

    def test_cleared_cache_reacquires_only_the_same_accepted_plan(self):
        with patch.object(
            releases,
            "_download",
            side_effect=lambda plan, path: Path(path).write_bytes(self.body),
        ) as download:
            releases._cached_download(self.plan, self.root / "first", cache=self.cache)
            self.cache._object_path(self.plan["archive_sha256"]).unlink()
            releases._cached_download(self.plan, self.root / "second", cache=self.cache)
        self.assertEqual(
            [self.plan, self.plan], [call.args[0] for call in download.call_args_list]
        )

    def test_optional_cache_failure_does_not_replace_release_authority(self):
        with (
            patch.object(
                releases,
                "_download",
                side_effect=lambda plan, path: Path(path).write_bytes(self.body),
            ),
            patch.object(
                self.cache, "store_content_file", side_effect=OSError("unavailable")
            ),
        ):
            releases._cached_download(
                self.plan, self.root / "archive", cache=self.cache
            )
        self.assertEqual(self.body, (self.root / "archive").read_bytes())
