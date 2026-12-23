import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from api.routers.logs import (
    _bounded_log_start,
    _is_dumb_api_process,
    _read_complete_chunk,
    _read_log_snapshot,
    filter_dumb_log,
    find_log_file,
    get_log_file,
)
from utils.logger import CustomRotatingFileHandler, redact_sensitive_log_data


class LogChunkRedactionTests(unittest.TestCase):
    def test_dumb_frontend_is_not_treated_as_the_dumb_api_log(self):
        self.assertTrue(_is_dumb_api_process("DUMB API"))
        self.assertTrue(_is_dumb_api_process("dumb_api_service"))
        self.assertFalse(_is_dumb_api_process("DUMB Frontend"))

    def test_sportarr_daily_log_follows_rollover_not_unrelated_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            old = parent / "sportarr20261222.txt"
            current = parent / "sportarr20261223_001.txt"
            old.touch()
            os.utime(old, (1, 1))
            current.touch()
            (parent / "sportarr-settings.txt").touch()
            (parent / "sportarr20261224.txt").symlink_to(old)
            with patch("api.routers.logs.CONFIG_MANAGER") as manager:
                manager.find_key_for_process.return_value = ("sportarr", "Sports")
                manager.get_instance.return_value = {
                    "log_file": str(parent / "sportarr.txt")
                }
                self.assertEqual(find_log_file("Sportarr Sports", Mock()), current)

    def test_dumb_frontend_uses_its_configured_service_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_log = Path(temp_dir) / "dumb_frontend.log"
            frontend_log.write_text("frontend output\n")

            with (
                patch(
                    "api.routers.logs.CONFIG_MANAGER.find_key_for_process",
                    return_value=("dumb_frontend", None),
                ),
                patch(
                    "api.routers.logs.CONFIG_MANAGER.get_instance",
                    return_value={"log_file": str(frontend_log)},
                ),
            ):
                resolved = find_log_file("DUMB Frontend", Mock())

            self.assertEqual(resolved, frontend_log)

    def test_jellyfin_uses_latest_rotated_log_in_its_log_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_dir = Path(temp_dir)
            configured_log = log_dir / "jellyfin.log"
            older_log = log_dir / "log_2026-01-01.log"
            latest_log = log_dir / "log_2026-01-02.log"
            older_log.write_text("older Jellyfin log\n")
            latest_log.write_text("latest Jellyfin log\n")
            os.utime(older_log, (1_767_225_600, 1_767_225_600))
            os.utime(latest_log, (1_767_312_000, 1_767_312_000))

            with (
                patch(
                    "api.routers.logs.CONFIG_MANAGER.find_key_for_process",
                    return_value=("jellyfin", None),
                ),
                patch(
                    "api.routers.logs.CONFIG_MANAGER.get_instance",
                    return_value={"log_file": str(configured_log)},
                ),
                patch("api.routers.logs.resolve_path", side_effect=Path),
            ):
                resolved = find_log_file("Jellyfin", Mock())

            self.assertEqual(resolved, latest_log)

    def test_filters_dumb_log_from_the_latest_startup_with_streaming_scan(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = Path(temp_dir) / "DUMB.log"
            log_path.write_text(
                "2026-01-01 - INFO - old startup\n"
                "old preamble\n"
                "DDDDDDDDDDDDD old banner\n"
                "old output\n"
                "2026-01-02 - INFO - latest startup\n"
                "latest preamble\n"
                "DDDDDDDDDDDDD latest banner\n"
                "latest output\n"
            )

            result = filter_dumb_log(log_path, Mock())

            self.assertEqual(
                result,
                "2026-01-02 - INFO - latest startup\n"
                "latest preamble\n"
                "DDDDDDDDDDDDD latest banner\n"
                "latest output\n",
            )

    def test_jellyfin_key_and_case_aliases_resolve_latest_rotating_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_dir = Path(temp_dir)
            stale_configured_log = log_dir / "jellyfin.log"
            earlier_log = log_dir / "log_20261218.log"
            latest_log = log_dir / "log_20261219.log"
            earlier_log.write_text("earlier\n")
            latest_log.write_text("latest\n")
            os.utime(earlier_log, (1, 1))
            os.utime(latest_log, (2, 2))
            service_config = {
                "process_name": "Jellyfin Media Server",
                "log_file": str(stale_configured_log),
            }

            with (
                patch(
                    "api.routers.logs.CONFIG_MANAGER.get",
                    return_value={"process_name": "Jellyfin Media Server"},
                ),
                patch(
                    "api.routers.logs.CONFIG_MANAGER.find_key_for_process",
                    return_value=("jellyfin", None),
                ) as find_process,
                patch(
                    "api.routers.logs.CONFIG_MANAGER.get_instance",
                    return_value=service_config,
                ),
                patch("api.routers.logs.resolve_path", side_effect=Path),
            ):
                for process_name in (
                    "jellyfin",
                    "JELLYFIN",
                    "JELLYFIN_MEDIA_SERVER",
                    "jElLyFiN mEdIa sErVeR",
                ):
                    with self.subTest(process_name=process_name):
                        resolved = find_log_file(process_name, Mock())
                        self.assertEqual(resolved, latest_log)
                        self.assertEqual(
                            find_process.call_args.args[0],
                            "Jellyfin Media Server",
                        )

    def test_bounds_a_large_incremental_backlog(self):
        self.assertEqual(_bounded_log_start(10_000, 1_000, 2_000), (8_000, True))

    def test_keeps_a_small_incremental_backlog(self):
        self.assertEqual(_bounded_log_start(10_000, 9_000, 2_000), (9_000, False))

    def test_resets_after_rotation(self):
        self.assertEqual(_bounded_log_start(1_000, 10_000, 2_000), (0, True))

    def test_holds_partial_sensitive_line_until_it_is_complete(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            path.write_bytes(b"safe line\nCookie: session=partial")

            data, cursor = _read_complete_chunk(path, 0)

            self.assertEqual(data, b"safe line\n")
            self.assertEqual(cursor, len(b"safe line\n"))

            with path.open("ab") as handle:
                handle.write(b"-value\n")

            data, cursor = _read_complete_chunk(path, cursor)

            self.assertEqual(
                redact_sensitive_log_data(data.decode()),
                "Cookie: [REDACTED]\n",
            )
            self.assertEqual(cursor, path.stat().st_size)

    def test_retained_colored_native_credentials_are_redacted_on_read(self):
        native = (
            "2026-01-02T03:04:05.123456Z  WARN sqlx::query: "
            "\x1b[3mtoken\x1b[0m\x1b[2m=\x1b[0mexample-token "
            "\x1b[3mapi_key\x1b[0m\x1b[2m=\x1b[0mexample-api-key "
            "statement=\"SELECT 'INFO'\\nFROM example\"\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "native.log"
            path.write_text(native)

            with patch("api.routers.logs.find_log_file", return_value=path):
                result = asyncio.run(
                    get_log_file(
                        process_name="Custom download service",
                        cursor=None,
                        tail_bytes=1024,
                        file_id=None,
                        logger=Mock(),
                        current_user=None,
                    )
                )

            expected = (
                "2026-01-02T03:04:05.123456Z  WARN sqlx::query: "
                "token=[REDACTED] api_key=[REDACTED] "
                "statement=\"SELECT 'INFO'\\nFROM example\"\n"
            )
            self.assertEqual(result["chunk"], expected)
            self.assertEqual(result["log"], expected)
            self.assertEqual(result["cursor"], path.stat().st_size)
            self.assertEqual(path.read_text(), native)

    def test_skips_a_tail_cursor_that_starts_inside_a_log_line(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            path.write_bytes(b"first\nCookie: session=example\nlast\n")

            data, cursor = _read_complete_chunk(path, len(b"first\nCook"))

            self.assertEqual(data, b"last\n")
            self.assertEqual(cursor, path.stat().st_size)

    def test_snapshot_size_bounds_a_read_while_file_grows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            path.write_bytes(b"first\nsecond\n")
            snapshot_size = path.stat().st_size

            with path.open("ab") as handle:
                handle.write(b"third\n")

            data, cursor = _read_complete_chunk(path, 0, snapshot_size)

            self.assertEqual(data, b"first\nsecond\n")
            self.assertEqual(cursor, snapshot_size)

    def test_snapshot_size_bounds_partial_line_skipping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            path.write_bytes(b"first\npartial")
            snapshot_size = path.stat().st_size

            with path.open("ab") as handle:
                handle.write(b"-later\ncomplete\n")

            data, cursor = _read_complete_chunk(
                path,
                len(b"first\npar"),
                snapshot_size,
            )

            self.assertEqual(data, b"")
            self.assertEqual(cursor, snapshot_size)

    def test_file_identity_detects_rotation_even_when_new_file_is_larger(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            path.write_bytes(b"old one\nold two\n")
            _, old_cursor, _, old_file_id, _ = _read_log_snapshot(path, None, 1024)

            rotated = path.with_suffix(".log.1")
            path.replace(rotated)
            path.write_bytes(b"new one\nnew two\nnew three\n")

            data, cursor, size, new_file_id, reset = _read_log_snapshot(
                path,
                old_cursor,
                1024,
                expected_file_id=old_file_id,
            )

            self.assertTrue(reset)
            self.assertNotEqual(new_file_id, old_file_id)
            self.assertEqual(data, path.read_bytes())
            self.assertEqual(cursor, size)

    def test_incremental_rotation_reset_does_not_duplicate_compat_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            path.write_bytes(b"old one\nold two\n")
            _, old_cursor, _, old_file_id, _ = _read_log_snapshot(path, None, 1024)
            path.replace(path.with_suffix(".log.1"))
            path.write_bytes(b"new one\nnew two\n")

            with patch("api.routers.logs.find_log_file", return_value=path):
                result = asyncio.run(
                    get_log_file(
                        process_name="Example Service",
                        cursor=old_cursor,
                        tail_bytes=1024,
                        file_id=old_file_id,
                        logger=Mock(),
                        current_user=None,
                    )
                )

            self.assertTrue(result["reset"])
            self.assertEqual(result["chunk"], "new one\nnew two\n")
            self.assertNotIn("log", result)

    def test_real_handler_rollover_returns_only_bounded_replacement_tail(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service.log"
            handler = CustomRotatingFileHandler(
                path,
                maxBytes=1024,
                backupCount=2,
            )
            handler.logger.disabled = True
            try:
                handler.stream.write("old\n" * 2048)
                handler.stream.flush()
                _, old_cursor, _, old_file_id, _ = _read_log_snapshot(path, None, 1024)

                handler.doRollover()
                with path.open("a") as replacement:
                    replacement.write("new\n" * 4096)

                data, cursor, size, new_file_id, reset = _read_log_snapshot(
                    path,
                    old_cursor,
                    1024,
                    expected_file_id=old_file_id,
                )
            finally:
                handler.close()
                handler.logger.disabled = False

            self.assertTrue(reset)
            self.assertNotEqual(new_file_id, old_file_id)
            self.assertLessEqual(len(data), 1024)
            self.assertEqual(cursor, size)


if __name__ == "__main__":
    unittest.main()
