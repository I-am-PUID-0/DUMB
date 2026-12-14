"""Source-cache reuse requires an independently trusted archive-byte digest."""

import hashlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from utils import download


class SiloSourceDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.target = Path(self.temporary.name) / "source"
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as archive:
            archive.writestr("fixture-source/README.md", "qualified source fixture")
        self.content = body.getvalue()
        self.digest = hashlib.sha256(self.content).hexdigest()
        self.cache = Mock()
        self.cache.lookup_download.return_value = (
            self.content,
            {"etag": "untrusted-etag", "filename": "source.zip"},
        )
        self.downloader = object.__new__(download.Downloader)
        self.downloader.logger = Mock()
        self.downloader.get_headers = Mock(return_value={})
        self.downloader._archive_limits = Mock(
            return_value={
                "download_bytes": 1024 * 1024,
                "entries": 100,
                "unpacked_bytes": 1024 * 1024,
            }
        )
        self.response = SimpleNamespace(
            status_code=200,
            url="https://downloads.example.test/source.zip",
            content=self.content,
            headers={"Content-Type": "application/zip"},
        )
        self.downloader.fetch_with_retries = Mock(return_value=self.response)
        self.enterContext(patch.object(download, "INSTALL_CACHE", self.cache))
        self.observed = []

    def fetch(self, **kwargs):
        return self.downloader.download_and_extract(
            "https://downloads.example.test/source.zip",
            self.target,
            zip_folder_name="fixture-source",
            verified_content_sha256=self.observed.append,
            **kwargs,
        )

    def test_unbound_source_bypasses_mutable_cache_and_hashes_actual_https200_bytes(
        self,
    ):
        success, error = self.fetch(cache_read=False)
        self.assertTrue(success, error)
        self.cache.lookup_download.assert_not_called()
        self.assertEqual([self.digest], self.observed)
        self.assertEqual(
            "qualified source fixture", (self.target / "README.md").read_text()
        )
        self.assertEqual(
            (200,),
            self.downloader.fetch_with_retries.call_args.kwargs["accepted_statuses"],
        )
        self.assertNotIn(
            "If-None-Match",
            self.downloader.fetch_with_retries.call_args.args[1],
        )

    def test_unbound_source_cannot_fall_back_to_cached_bytes_when_offline(self):
        self.downloader.fetch_with_retries.return_value = None
        self.assertFalse(self.fetch(cache_read=False)[0])
        self.cache.lookup_download.assert_not_called()
        self.assertFalse(self.observed)
        self.assertFalse(self.target.exists())

    def test_unbound_source_refuses_304_or_insecure_redirect(self):
        for status, url in (
            (304, "https://downloads.example.test/source.zip"),
            (200, "http://downloads.example.test/source.zip"),
        ):
            with self.subTest(status=status, url=url):
                self.response.status_code, self.response.url = status, url
                self.assertFalse(self.fetch(cache_read=False)[0])
                self.assertFalse(self.observed)
                self.assertFalse(self.target.exists())

    def test_bound_offline_source_is_accepted_only_with_root_pinned_digest(self):
        self.downloader.fetch_with_retries.return_value = None
        success, error = self.fetch(expected_sha256=self.digest)
        self.assertTrue(success, error)
        self.assertEqual([self.digest], self.observed)
        self.assertTrue((self.target / "README.md").is_file())

    def test_self_consistent_source_cache_poison_is_rejected_before_extraction(self):
        self.downloader.fetch_with_retries.return_value = None
        poison = b"different self-consistent cached archive"
        self.cache.lookup_download.return_value = (
            poison,
            {"sha256": hashlib.sha256(poison).hexdigest(), "filename": "source.zip"},
        )
        success, _error = self.fetch(expected_sha256=self.digest)
        self.assertFalse(success)
        self.assertFalse(self.observed)
        self.assertFalse(self.target.exists())
        self.cache.invalidate_download.assert_called_once()
