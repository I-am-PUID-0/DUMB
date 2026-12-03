"""Folder navigation is authenticated, bounded and never reads file contents."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest.mock import patch

from utils import library_paths


class LibraryPathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = {"silo": {"process_name": "Silo Server"}}
        self.browser = library_paths.LibraryPathBrowser(timeout=1)

    def browse(self, path=None, **kwargs):
        return self.browser.browse(
            self.config, "silo", str(path or self.root), **kwargs
        )

    def test_only_one_level_of_visible_directories_is_returned(self):
        (self.root / "Movies" / "Nested").mkdir(parents=True)
        (self.root / "Shows").mkdir()
        (self.root / ".private").mkdir()
        (self.root / "credentials.txt").write_text("private-fixture-content")
        (self.root / "system-link").symlink_to("/etc", target_is_directory=True)
        (self.root / "movie-link").symlink_to(
            self.root / "Movies", target_is_directory=True
        )
        os.mkfifo(self.root / "fifo")
        result = self.browse()
        self.assertEqual(
            [row["name"] for row in result["entries"]],
            ["movie-link", "Movies", "Shows"],
        )
        self.assertEqual(result["path"], str(self.root))
        self.assertEqual(result["parent_path"], str(self.root.parent))
        self.assertFalse(result["truncated"])
        self.assertNotIn("credentials", json.dumps(result))
        self.assertNotIn("private-fixture-content", json.dumps(result))
        self.assertNotIn("Nested", json.dumps(result))

    def test_navigation_returns_bounded_rows_and_supports_parent(self):
        for index in range(8):
            (self.root / str(index)).mkdir()
        result = self.browse(limit=2)
        self.assertEqual(len(result["entries"]), 2)
        self.assertTrue(result["truncated"])
        parent = self.browse(result["entries"][0]["path"])
        self.assertEqual(parent["parent_path"], str(self.root))
        self.assertIn({"label": "Mounted media", "path": "/mnt"}, result["roots"])

    def test_invalid_control_hidden_external_and_file_paths_are_refused(self):
        (self.root / "file").write_text("private-fixture-content")
        for value, status in (
            ("relative", 400),
            ("/mnt/../etc", 400),
            ("/etc", 403),
            ("/config", 403),
            ("/mnt/.private", 403),
            (str(self.root / "missing"), 404),
            (str(self.root / "file"), 400),
        ):
            with (
                self.subTest(path=value),
                self.assertRaises(library_paths.LibraryPathError) as raised,
            ):
                self.browse(value)
            self.assertEqual(raised.exception.status_code, status)
        for resource, status in (
            ("external_arr.Library", 409),
            ("unknown", 400),
            ("silo.missing", 400),
        ):
            with self.assertRaises(library_paths.LibraryPathError) as raised:
                self.browser.browse(self.config, resource, str(self.root))
            self.assertEqual(raised.exception.status_code, status)
        with self.assertRaises(library_paths.LibraryPathError):
            self.browse(limit=201)

    def test_permission_errors_are_public_errors_without_filesystem_details(self):
        with patch.object(
            library_paths, "_scan", side_effect=PermissionError(13, "sensitive-detail")
        ):
            with self.assertRaises(library_paths.LibraryPathError) as raised:
                self.browse()
        self.assertEqual(raised.exception.status_code, 403)
        self.assertNotIn("sensitive-detail", str(raised.exception))

    def test_directory_descriptor_is_pinned_during_namespace_replacement(self):
        selected = self.root / "selected"
        selected.mkdir()
        (selected / "original").mkdir()
        outside = self.root / "other"
        outside.mkdir()
        (outside / "replacement").mkdir()
        scandir = os.scandir

        def replace(descriptor):
            selected.rename(self.root / "retained")
            selected.symlink_to(outside, target_is_directory=True)
            return scandir(descriptor)

        with patch.object(library_paths.os, "scandir", side_effect=replace):
            result = self.browse(selected)
        self.assertEqual(
            result["entries"],
            [{"name": "original", "path": str(selected / "original")}],
        )

    def test_timeout_keeps_worker_slot_until_io_finishes_and_refuses_more_work(self):
        browser = library_paths.LibraryPathBrowser(workers=1, timeout=0.02)
        release, finished = threading.Event(), threading.Event()

        def blocked(path, limit):
            release.wait(2)
            finished.set()
            return {
                "path": path,
                "parent_path": None,
                "entries": [],
                "truncated": False,
            }

        with patch.object(library_paths, "_scan", side_effect=blocked) as scan:
            try:
                with self.assertRaises(library_paths.LibraryPathError) as timed_out:
                    browser.browse(self.config, "silo", str(self.root))
                self.assertEqual(timed_out.exception.status_code, 504)
                with self.assertRaises(library_paths.LibraryPathError) as busy:
                    browser.browse(self.config, "silo", str(self.root))
                self.assertEqual(busy.exception.status_code, 429)
                self.assertEqual(scan.call_count, 1)
            finally:
                release.set()
                self.assertTrue(finished.wait(1))
            self.assertTrue(browser.slots.acquire(timeout=1))
            browser.slots.release()
            self.assertEqual(
                browser.browse(self.config, "silo", str(self.root))["entries"], []
            )
        self.assertEqual(scan.call_count, 2)

    def test_api_authentication_errors_and_namespace_are_exercised_in_isolation(self):
        code = textwrap.dedent("""
            from pathlib import Path
            import tempfile
            from types import SimpleNamespace
            from unittest.mock import Mock, patch
            from contextlib import nullcontext
            import asyncio
            import json
            from urllib.parse import urlencode
            from fastapi import FastAPI
            from api.routers import setup
            from utils import config_loader

            auth = Mock()
            auth.is_auth_enabled.return_value = True
            auth.validate_token_principal.side_effect = lambda payload: payload.sub == 'fixture'
            def decode(value):
                if value == 'valid': return SimpleNamespace(type='access', sub='fixture')
                if value == 'refresh': return SimpleNamespace(type='refresh', sub='fixture')
                if value == 'revoked': return SimpleNamespace(type='access', sub='revoked')
                return None
            app = FastAPI()
            app.include_router(setup.setup_router, prefix='/process/setup')
            class Client:
                def get(self, path, params, headers=None):
                    async def request():
                        messages, delivered = [], False
                        complete = asyncio.Event()
                        async def receive():
                            nonlocal delivered
                            if not delivered:
                                delivered = True
                                return {'type':'http.request', 'body':b'', 'more_body':False}
                            await complete.wait()
                            return {'type':'http.disconnect'}
                        async def send(message):
                            messages.append(message)
                            if message['type'] == 'http.response.body' and not message.get('more_body'):
                                complete.set()
                        scope = {'type':'http', 'asgi':{'version':'3.0', 'spec_version':'2.4'}, 'http_version':'1.1', 'method':'GET', 'scheme':'http', 'path':path, 'raw_path':path.encode(), 'query_string':urlencode(params).encode(), 'root_path':'', 'server':('localhost',8000), 'client':('127.0.0.1',1), 'headers':[(key.lower().encode(), value.encode()) for key,value in (headers or {}).items()]}
                        await app(scope, receive, send)
                        start = next(row for row in messages if row['type'] == 'http.response.start')
                        raw = b''.join(row.get('body', b'') for row in messages if row['type'] == 'http.response.body')
                        return SimpleNamespace(status_code=start['status'], text=raw.decode(), json=lambda:json.loads(raw))
                    return asyncio.run(request())
            with tempfile.TemporaryDirectory() as temporary, \
                 patch('utils.auth_config.AuthConfigManager', return_value=auth), \
                 patch('utils.auth.decode_token', side_effect=decode), \
                 patch.object(config_loader, 'CONFIG_MANAGER', SimpleNamespace(config={'silo': {'process_name': 'Silo Server'}})), \
                 patch.object(setup, 'get_setup_coordinator', side_effect=AssertionError('read-only browser requested setup mutation state')):
                root = Path(temporary)
                (root/'Movies').mkdir()
                (root/'secret.txt').write_text('private-fixture-content')
                with nullcontext(Client()) as client:
                    query = {'resource_id':'silo', 'path':str(root)}
                    for token in (None, 'invalid', 'refresh', 'revoked'):
                        headers = {'Authorization':'Bearer '+token} if token else {}
                        assert client.get('/process/setup/library-paths', params=query, headers=headers).status_code == 401
                    headers = {'Authorization':'Bearer valid'}
                    response = client.get('/process/setup/library-paths', params=query, headers=headers)
                    assert response.status_code == 200, response.text
                    assert response.json()['resource_id'] == 'silo'
                    assert response.json()['entries'] == [{'name':'Movies', 'path':str(root/'Movies')}]
                    assert 'private-fixture-content' not in response.text
                    assert 'secret.txt' not in response.text
                    for updates, expected in (({'resource_id':'external_arr.Library'},409), ({'path':'/proc'},403), ({'path':str(root/'absent')},404)):
                        assert client.get('/process/setup/library-paths', params={**query, **updates}, headers=headers).status_code == expected
        """)
        result = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
