"""Failure-path coverage for Kavita's private atomic appsettings writer."""

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from utils.database_health import DatabaseHealthCollector
from utils import kavita_settings


class KavitaDescriptorOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-kavita-fd-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "appsettings.json"
        self.descriptor = None
        self.real_mkstemp = tempfile.mkstemp

    def _recording_mkstemp(self, *args, **kwargs):
        descriptor, name = self.real_mkstemp(*args, **kwargs)
        self.descriptor = descriptor
        return descriptor, name

    def _assert_descriptor_closed(self):
        self.assertIsNotNone(self.descriptor)
        with self.assertRaises(OSError) as raised:
            os.fstat(self.descriptor)
        self.assertEqual(raised.exception.errno, errno.EBADF)
        self.assertEqual(list(self.root.glob(".appsettings-*.tmp")), [])

    @unittest.skipUnless(hasattr(os, "fchmod"), "requires POSIX descriptor modes")
    def test_fchmod_failure_closes_unowned_descriptor_and_removes_temp(self):
        real_close = os.close
        with (
            mock.patch.object(
                kavita_settings.tempfile,
                "mkstemp",
                side_effect=self._recording_mkstemp,
            ),
            mock.patch.object(
                kavita_settings.os, "fchmod", side_effect=OSError("fchmod failed")
            ),
            mock.patch.object(kavita_settings.os, "close", wraps=real_close) as close,
        ):
            with self.assertRaisesRegex(OSError, "fchmod failed"):
                kavita_settings._atomic_write_appsettings(self.path, {"Port": 5000})

        close.assert_called_once_with(self.descriptor)
        self._assert_descriptor_closed()
        self.assertFalse(self.path.exists())

    def test_fdopen_failure_closes_descriptor_once_and_removes_temp(self):
        real_close = os.close
        with (
            mock.patch.object(
                kavita_settings.tempfile,
                "mkstemp",
                side_effect=self._recording_mkstemp,
            ),
            mock.patch.object(
                kavita_settings.os, "fdopen", side_effect=OSError("fdopen failed")
            ),
            mock.patch.object(kavita_settings.os, "close", wraps=real_close) as close,
        ):
            with self.assertRaisesRegex(OSError, "fdopen failed"):
                kavita_settings._atomic_write_appsettings(self.path, {"Port": 5000})

        close.assert_called_once_with(self.descriptor)
        self._assert_descriptor_closed()
        self.assertFalse(self.path.exists())

    def test_serialization_failure_closes_fdopen_owner_once_without_fd_close(self):
        real_fdopen = os.fdopen
        opened = []

        class TrackedFile:
            def __init__(self, wrapped):
                self.wrapped = wrapped
                self.context_exits = 0
                self.close_calls = 0

            @property
            def closed(self):
                return self.wrapped.closed

            def __enter__(self):
                self.wrapped.__enter__()
                return self

            def __exit__(self, *exc_info):
                self.context_exits += 1
                return self.wrapped.__exit__(*exc_info)

            def close(self):
                self.close_calls += 1
                return self.wrapped.close()

            def write(self, *args, **kwargs):
                return self.wrapped.write(*args, **kwargs)

            def flush(self):
                return self.wrapped.flush()

            def fileno(self):
                return self.wrapped.fileno()

        def tracked_fdopen(*args, **kwargs):
            handle = TrackedFile(real_fdopen(*args, **kwargs))
            opened.append(handle)
            return handle

        with (
            mock.patch.object(
                kavita_settings.tempfile,
                "mkstemp",
                side_effect=self._recording_mkstemp,
            ),
            mock.patch.object(kavita_settings.os, "fdopen", side_effect=tracked_fdopen),
            mock.patch.object(
                kavita_settings.json, "dump", side_effect=ValueError("bad JSON value")
            ),
            mock.patch.object(kavita_settings.os, "close", wraps=os.close) as close,
        ):
            with self.assertRaisesRegex(ValueError, "bad JSON value"):
                kavita_settings._atomic_write_appsettings(self.path, {"Port": 5000})

        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].context_exits, 0)
        self.assertEqual(opened[0].close_calls, 1)
        close.assert_not_called()
        self._assert_descriptor_closed()
        self.assertFalse(self.path.exists())


class KavitaDatabasePathTests(unittest.TestCase):
    def test_database_probe_uses_data_dir_as_runtime_config_mount(self):
        collector = DatabaseHealthCollector()
        candidate = {
            "config_key": "kavita",
            "service_config": {"data_dir": "/data/persistent-kavita"},
        }

        self.assertEqual(
            collector._sqlite_paths(candidate),
            [("main", "/data/persistent-kavita/kavita.db")],
        )


if __name__ == "__main__":
    unittest.main()
