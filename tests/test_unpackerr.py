"""Safe bootstrap and startup behavior for the optional Unpackerr service."""

from __future__ import annotations

import json
import ast
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from utils.processes import ProcessHandler
from utils.unpackerr_config import (
    UnpackerrConfigurationError,
    validate_unpackerr_config_file,
)
from utils.unpackerr_installer import (
    UNPACKERR_RELEASE_ASSETS,
    UNPACKERR_RELEASE_VERSION,
    UnpackerrInstallError,
    install_unpackerr_runtime,
    unpackerr_asset_for_platform,
)


class UnpackerrConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "unpackerr"
        self.config = {
            "process_name": "Unpackerr",
            "runtime_dir": str(Path(self.temporary.name) / "runtime"),
            "config_dir": str(self.root),
            "config_file": str(self.root / "unpackerr.conf"),
            "release_version": UNPACKERR_RELEASE_VERSION,
        }

    def write_config(self, content):
        self.root.mkdir(parents=True, exist_ok=True)
        Path(self.config["config_file"]).write_text(content, encoding="utf-8")

    def ready_config(self, *, listen_addr="", ui_password=""):
        return f"""[webserver]
metrics = false
pprof = false
listen_addr = {json.dumps(listen_addr)}
ui_password = {json.dumps(ui_password)}

[sonarr.main]
url = "http://sonarr:8989"
api_key = "fixture-api-key"
"""

    def test_missing_or_malformed_config_blocks_without_returning_content(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(UnpackerrConfigurationError) as missing:
            validate_unpackerr_config_file(self.config)
        self.assertIn("unpackerr.conf", str(missing.exception))

        sentinel_value = "non-secret-sentinel"
        self.write_config('[webserver]\nlisten_addr = ""\napi_key = "' + sentinel_value)
        with self.assertRaises(UnpackerrConfigurationError) as malformed:
            validate_unpackerr_config_file(self.config)
        self.assertNotIn(sentinel_value, str(malformed.exception))

    def test_safe_bootstrap_has_no_source_and_cannot_start_extraction(self):
        runtime_dir = self.config["runtime_dir"]

        class NoDownload:
            def download_release_version(self, **_kwargs):
                binary = Path(runtime_dir) / "unpackerr"
                binary.parent.mkdir(parents=True, exist_ok=True)
                binary.write_bytes(b"fixture binary")
                return True, None

        install_unpackerr_runtime(self.config, NoDownload(), force=True)
        config_path = Path(self.config["config_file"])
        raw = config_path.read_text(encoding="utf-8")
        self.assertIn('listen_addr = ""', raw)
        self.assertNotRegex(raw, r"(?m)^\[(?:sonarr|radarr|lidarr|readarr|folder)\.")
        with self.assertRaisesRegex(
            UnpackerrConfigurationError, "no extraction source"
        ):
            validate_unpackerr_config_file(self.config)
        if os.name != "nt":
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)

    def test_existing_config_is_preserved_byte_for_byte(self):
        runtime_dir = Path(self.config["runtime_dir"])
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "unpackerr").write_bytes(b"fixture binary")
        (runtime_dir / "version.txt").write_text(
            UNPACKERR_RELEASE_VERSION + "\n", encoding="ascii"
        )
        content = self.ready_config() + "# preserve this comment and exact spacing\n"
        self.write_config(content)
        before = Path(self.config["config_file"]).read_bytes()
        downloader = Mock()
        install_unpackerr_runtime(self.config, downloader, force=False)
        downloader.download_release_version.assert_not_called()
        self.assertEqual(Path(self.config["config_file"]).read_bytes(), before)

    def test_explicit_arr_source_with_server_disabled_is_ready(self):
        self.write_config(self.ready_config())
        self.assertEqual(
            validate_unpackerr_config_file(self.config),
            Path(self.config["config_file"]),
        )

    def test_folder_source_requires_non_root_absolute_path(self):
        self.write_config(
            '[webserver]\nlisten_addr = ""\nui_password = ""\n'
            '[folder.downloads]\npath = "/data/downloads"\n'
        )
        validate_unpackerr_config_file(self.config)
        self.write_config(
            '[webserver]\nlisten_addr = ""\nui_password = ""\n'
            '[folder.all]\npath = "/"\n'
        )
        with self.assertRaisesRegex(
            UnpackerrConfigurationError, "no extraction source"
        ):
            validate_unpackerr_config_file(self.config)

    def test_whisparr_uses_radarr_table_and_loopback_ui_requires_strong_auth(self):
        ui_password = "admin:" + "long-fixture-password-12345"
        self.write_config("""[webserver]
metrics = false
pprof = false
listen_addr = "127.0.0.1:5656"
ui_password = {ui_password}

[radarr.whisparr]
url = "http://whisparr:6969"
api_key = "fixture-api-key"
""".format(ui_password=json.dumps(ui_password)))
        validate_unpackerr_config_file(self.config)

        self.write_config(
            self.ready_config(listen_addr="127.0.0.1:5656", ui_password="short")
        )
        with self.assertRaisesRegex(
            UnpackerrConfigurationError, "strong local ui_password"
        ):
            validate_unpackerr_config_file(self.config)

    def test_public_listener_and_noauth_are_blocked(self):
        for listen_addr, ui_password in (
            ("0.0.0.0:5656", "admin:long-fixture-password-12345"),
            ("127.0.0.1:5656", "noauth"),
            ("5656", "admin:long-fixture-password-12345"),
        ):
            with self.subTest(listen_addr=listen_addr, ui_password=ui_password):
                self.write_config(
                    self.ready_config(listen_addr=listen_addr, ui_password=ui_password)
                )
                with self.assertRaises(UnpackerrConfigurationError):
                    validate_unpackerr_config_file(self.config)

    def test_config_file_must_remain_inside_config_dir_and_not_be_a_symlink(self):
        outside = Path(self.temporary.name) / "other.conf"
        self.config["config_file"] = str(outside)
        with self.assertRaisesRegex(UnpackerrConfigurationError, "config_file"):
            validate_unpackerr_config_file(self.config)

        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / "source.conf"
        target.write_text(self.ready_config(), encoding="utf-8")
        symlink = self.root / "unpackerr.conf"
        try:
            symlink.symlink_to(target)
        except (NotImplementedError, OSError) as error:
            self.skipTest(f"This Windows account cannot create file symlinks: {error}")
        self.config["config_file"] = str(symlink)
        with self.assertRaisesRegex(UnpackerrConfigurationError, "config_file"):
            validate_unpackerr_config_file(self.config)

    def test_start_gate_stops_process_before_subprocess_creation(self):
        self.write_config(
            self.ready_config(
                listen_addr="0.0.0.0:5656",
                ui_password="admin:long-fixture-password-12345",
            )
        )
        service = {
            **self.config,
            "enabled": True,
            "command": [str(Path(self.config["runtime_dir"]) / "unpackerr")],
            "env": {},
        }
        manager = SimpleNamespace(
            get=lambda key, default=None: {
                "unpackerr": service,
                "puid": 1000,
                "pgid": 1000,
            }.get(key, default),
            find_key_for_process=lambda _name: ("unpackerr", None),
            get_instance=lambda _instance, _key: service,
        )
        handler = object.__new__(ProcessHandler)
        with patch.object(ProcessHandler, "_write_startup_state"):
            handler.init_attributes(Mock())
        handler.setup_tracker.add("Unpackerr")
        with (
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
            patch("utils.processes.CONFIG_MANAGER", manager),
            patch("utils.processes.subprocess.Popen") as popen,
        ):
            success, error = handler.start_process("Unpackerr")
        self.assertFalse(success)
        self.assertIn("Unpackerr startup blocked", error)
        self.assertNotIn("fixture-api-key", error)
        popen.assert_not_called()
        self.assertNotIn("Unpackerr", handler.process_names)
        self.assertNotIn("fixture-api-key", repr(handler.logger.warning.call_args_list))

    def test_pinned_release_assets_are_explicit_and_checksum_verified(self):
        expected = unpackerr_asset_for_platform("x86_64")
        self.assertEqual(expected, UNPACKERR_RELEASE_ASSETS["amd64"])
        self.assertEqual(
            unpackerr_asset_for_platform("arm64")["asset_arch"], "linux_arm64"
        )
        with self.assertRaises(UnpackerrInstallError):
            unpackerr_asset_for_platform("riscv64")

        class Download:
            def __init__(self):
                self.kwargs = None

            def download_release_version(self, **kwargs):
                self.kwargs = kwargs
                binary = Path(kwargs["target_dir"]) / "unpackerr"
                binary.parent.mkdir(parents=True, exist_ok=True)
                binary.write_bytes(b"fixture binary")
                return True, None

        downloader = Download()
        with patch("utils.unpackerr_installer.platform.machine", return_value="x86_64"):
            install_unpackerr_runtime(self.config, downloader, force=True)
        self.assertEqual(downloader.kwargs["key"], "unpackerr")
        self.assertEqual(downloader.kwargs["release_version"], "v1.1.1")
        self.assertEqual(downloader.kwargs["zip_folder_name"], None)
        self.assertFalse(downloader.kwargs["cache_read"])
        self.assertEqual(
            downloader.kwargs["expected_sha256_override"],
            UNPACKERR_RELEASE_ASSETS["amd64"]["sha256"],
        )

    def test_unreviewed_release_version_is_rejected(self):
        self.config["release_version"] = "latest"
        with self.assertRaisesRegex(UnpackerrInstallError, "pinned Unpackerr release"):
            install_unpackerr_runtime(self.config, Mock())

    def test_autostart_roster_requires_explicit_enablement_and_has_no_secret_fields(
        self,
    ):
        repository_root = Path(__file__).resolve().parents[1]
        defaults = json.loads(
            (repository_root / "utils" / "dumb_config.json").read_text(encoding="utf-8")
        )
        unpackerr = defaults["unpackerr"]
        self.assertFalse(unpackerr["enabled"])
        self.assertEqual(unpackerr["config_file"], "/config/unpackerr/unpackerr.conf")
        self.assertNotIn("api_key", unpackerr)
        self.assertNotIn("ui_password", unpackerr)

        source = (repository_root / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        roster_assignment = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "grouped_keys"
                for target in node.targets
            )
        )
        self.assertIn("unpackerr", ast.literal_eval(roster_assignment.value))
        process_source = (repository_root / "utils" / "processes.py").read_text(
            encoding="utf-8"
        )
        process_tree = ast.parse(process_source)
        shutdown_tiers = []
        for node in ast.walk(process_tree):
            if isinstance(node, ast.Tuple):
                try:
                    value = ast.literal_eval(node)
                except (TypeError, ValueError):
                    continue
                if isinstance(value, tuple):
                    shutdown_tiers.append(value)
        self.assertTrue(
            any("unpackerr" in tier and "sabnzbd" in tier for tier in shutdown_tiers)
        )
        enabled_helper = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_service_has_enabled_instance"
        )
        namespace = {}
        exec(  # noqa: S102 - the AST comes from this repository's checked-in source.
            compile(
                ast.Module(body=[enabled_helper], type_ignores=[]), "main.py", "exec"
            ),
            namespace,
        )
        self.assertFalse(namespace["_service_has_enabled_instance"](unpackerr))
        self.assertTrue(
            namespace["_service_has_enabled_instance"]({**unpackerr, "enabled": True})
        )


if __name__ == "__main__":
    unittest.main()
