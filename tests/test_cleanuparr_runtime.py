"""Native path isolation and exact-payload rollback contracts."""

from contextlib import nullcontext
import copy
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import platform
import shutil
import socket
import struct
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import cleanuparr_installer as installer
from utils.cleanuparr_runtime import (
    CleanuparrConfigurationError,
    cleanuparr_launch_config,
    cleanuparr_paths,
    validate_cleanuparr_native_listener,
)
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState


class CleanuparrNativeIsolationTests(unittest.TestCase):
    def test_container_environment_cannot_redirect_native_state_to_shared_config(self):
        launch = cleanuparr_launch_config(
            {
                "port": 11012,
                "config_dir": "/cleanuparr/usenet",
                "runtime_dir": "/opt/cleanuparr/usenet",
                "env": {"DOTNET_RUNNING_IN_CONTAINER": "true", "PORT": "9705"},
            }
        )
        self.assertEqual(launch["env"]["DOTNET_RUNNING_IN_CONTAINER"], "false")
        self.assertEqual(launch["env"]["CLEANUPARR_CONFIG_PATH"], "/cleanuparr/usenet")
        self.assertEqual(launch["env"]["PORT"], "11012")
        self.assertEqual(launch["command"], ["/opt/cleanuparr/usenet/Cleanuparr"])
        self.assertEqual(launch["env"]["BIND_ADDRESS"], "0.0.0.0")

    def test_managed_listener_selection_replaces_old_derived_environment(self):
        for selected in ("0.0.0.0", "127.0.0.1"):
            with self.subTest(selected=selected):
                launch = cleanuparr_launch_config(
                    {"bind_address": selected, "env": {"BIND_ADDRESS": "127.0.0.1"}}
                )
                self.assertEqual(launch["env"]["BIND_ADDRESS"], selected)
        self.assertEqual(
            cleanuparr_launch_config({"env": {"BIND_ADDRESS": "127.0.0.1"}})["env"][
                "BIND_ADDRESS"
            ],
            "0.0.0.0",
        )

    def test_unknown_managed_listener_cannot_escape_the_local_integration_contract(
        self,
    ):
        for value in (None, "localhost", "::", "0.0.0.0\n", True, [], {}):
            with (
                self.subTest(value=value),
                self.assertRaises(CleanuparrConfigurationError),
            ):
                cleanuparr_launch_config({"bind_address": value})

    def test_native_listener_validation_preserves_private_override_and_inputs(self):
        for bind_address, allowed in (("0.0.0.0", False), ("127.0.0.1", True)):
            with (
                self.subTest(bind_address=bind_address),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary)
                state = root / "state"
                state.mkdir(mode=0o700)
                native = state / "cleanuparr.json"
                native.write_text(
                    json.dumps(
                        {
                            "bind_address": "127.0.0.1",
                            "port": 11012,
                            "base_path": "/cleanuparr/",
                            "unrelated": "preserved",
                        }
                    )
                )
                native.chmod(0o600)
                config = {
                    "config_dir": str(state),
                    "runtime_dir": str(root / "runtime"),
                    "port": 11012,
                    "bind_address": bind_address,
                }
                launch = cleanuparr_launch_config(config)
                original_config, original_launch = copy.deepcopy(config), copy.deepcopy(
                    launch
                )
                original_bytes, original_stat = native.read_bytes(), native.stat()
                if allowed:
                    self.assertIsNone(
                        validate_cleanuparr_native_listener(config, launch)
                    )
                else:
                    with self.assertRaisesRegex(
                        CleanuparrConfigurationError,
                        "native PORT, BIND_ADDRESS or BASE_PATH",
                    ):
                        validate_cleanuparr_native_listener(config, launch)
                final_stat = native.stat()
                self.assertEqual(native.read_bytes(), original_bytes)
                for attribute in (
                    "st_dev",
                    "st_ino",
                    "st_mode",
                    "st_uid",
                    "st_gid",
                    "st_mtime_ns",
                    "st_ctime_ns",
                ):
                    self.assertEqual(
                        getattr(final_stat, attribute),
                        getattr(original_stat, attribute),
                    )
                self.assertEqual(config, original_config)
                self.assertEqual(launch, original_launch)
                self.assertEqual(list(state.iterdir()), [native])
                self.assertFalse((root / "runtime").exists())

    def test_native_listener_validation_retains_port_and_base_path_checks(self):
        launch = cleanuparr_launch_config({"port": 11012})
        for overrides in ({"PORT": "11013"}, {"BASE_PATH": "/different/"}):
            with (
                self.subTest(overrides=overrides),
                patch(
                    "utils.cleanuparr_postgres.read_cleanuparr_native_config",
                    return_value=overrides,
                ),
                self.assertRaises(CleanuparrConfigurationError),
            ):
                validate_cleanuparr_native_listener({}, launch)

    def test_rendered_native_listener_is_reachable_on_a_non_loopback_interface(self):
        address = None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            for _index, name in socket.if_nameindex():
                try:
                    result = fcntl.ioctl(
                        connection.fileno(),
                        0x8915,  # Linux SIOCGIFADDR; inspect local interfaces only.
                        struct.pack("256s", name.encode()[:15]),
                    )
                except OSError:
                    continue
                candidate = socket.inet_ntoa(result[20:24])
                if not candidate.startswith("127.") and candidate != "0.0.0.0":
                    address = candidate
                    break
        if address is None:
            self.skipTest("No non-loopback local IPv4 interface is available")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(
                    200 if self.path == "/cleanuparr/health/ready" else 404
                )
                self.end_headers()
                self.wfile.write(b"fixture ready")

            def log_message(self, *_args):
                pass

        for selected in ("0.0.0.0", "127.0.0.1"):
            launch = cleanuparr_launch_config({"bind_address": selected})
            with HTTPServer((launch["env"]["BIND_ADDRESS"], 0), Handler) as server:
                worker = threading.Thread(
                    target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
                )
                worker.start()
                try:
                    connection = http.client.HTTPConnection(
                        address, server.server_port, timeout=3
                    )
                    try:
                        if selected == "127.0.0.1":
                            with self.assertRaises(OSError):
                                connection.request("GET", "/cleanuparr/health/ready")
                                connection.getresponse()
                        else:
                            connection.request("GET", "/cleanuparr/health/ready")
                            response = connection.getresponse()
                            self.assertEqual(response.status, 200)
                            self.assertEqual(response.read(), b"fixture ready")
                    finally:
                        connection.close()
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())

    def test_private_candidate_probe_never_uses_the_public_runtime_binding(self):
        with tempfile.TemporaryDirectory() as temporary:
            candidate = Path(temporary)
            process = Mock()
            process.poll.return_value = None
            session = Mock()
            session.get.side_effect = [
                SimpleNamespace(status_code=200),
                SimpleNamespace(status_code=200, text="<html>fixture</html>"),
            ]
            with (
                patch.object(
                    installer.subprocess, "Popen", return_value=process
                ) as popen,
                patch.object(installer.requests, "Session", return_value=session),
                patch.object(installer, "_stop_group") as stop,
            ):
                installer._probe_candidate(candidate)
            self.assertEqual(popen.call_args.kwargs["env"]["BIND_ADDRESS"], "127.0.0.1")
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            stop.assert_called_once_with(process)

    def test_program_state_overlap_and_shared_system_roots_are_refused(self):
        for runtime, state in (
            ("/config", "/cleanuparr/default"),
            ("/opt/app", "/opt/app/data"),
            ("/cleanuparr/data/runtime", "/cleanuparr/data"),
        ):
            with (
                self.subTest(runtime=runtime, state=state),
                self.assertRaises(CleanuparrConfigurationError),
            ):
                cleanuparr_paths({"runtime_dir": runtime, "config_dir": state})

    def test_source_selection_is_literal_official_and_commit_takes_precedence(self):
        commit = "a" * 40
        self.assertEqual(
            installer.cleanuparr_install_selector(
                {"commit_sha": commit, "branch_enabled": True, "branch": "main"}
            ),
            "commit:" + commit,
        )
        for value in (
            {"repo_owner": "unrelated"},
            {"branch_enabled": True, "branch": "main~1"},
            {"commit_sha": "abc123"},
        ):
            with (
                self.subTest(value=value),
                self.assertRaises(installer.CleanuparrInstallError),
            ):
                installer.cleanuparr_install_selector(value)


class CleanuparrInstallerTransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "runtime_dir": str(self.root / "runtime"),
            "config_dir": str(self.root / "state"),
        }
        self.cache = InstallCache(root=self.root / "cache")
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.enterContext(
            patch.object(installer, "install_cache_enabled", return_value=False)
        )
        transaction = __import__("utils.transactional_install", fromlist=["*"])
        self.enterContext(
            patch.object(
                transaction, "install_cache_root", return_value=self.root / "cache"
            )
        )
        self.enterContext(patch.object(installer, "_probe_candidate"))
        self.downloader = Mock()
        self.downloader.get_latest_release.return_value = ("v2.11.3", None)
        architecture = (
            "amd64" if platform.machine().lower() in {"x86_64", "amd64"} else "arm64"
        )
        filename = f"Cleanuparr-2.11.3-linux-{architecture}.zip"
        self.release = {
            "tag_name": "v2.11.3",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": filename,
                    "digest": "sha256:" + "b" * 64,
                    "browser_download_url": f"https://github.com/Cleanuparr/Cleanuparr/releases/download/v2.11.3/{filename}",
                }
            ],
        }
        self.downloader.fetch_github_release_info.return_value = (self.release, None)
        self.downloader.get_ref_commit_sha.return_value = ("a" * 40, None)
        self.downloader.download_and_extract.side_effect = self._download

    def _download(self, url, destination, **kwargs):
        destination = Path(destination)
        if url.endswith(".zip"):
            (destination / "Cleanuparr").write_bytes(b"\x7fELFfixture")
            (destination / "wwwroot").mkdir()
            (destination / "wwwroot/index.html").write_text("<html>fixture</html>")
        else:
            (destination / "LICENSE").write_text(
                "GNU GENERAL PUBLIC LICENSE\nVersion 3"
            )
            kwargs["verified_content_sha256"]("c" * 64)
        return True, None

    def _install(self, **kwargs):
        return installer.install_cleanuparr_runtime(
            self.config,
            downloader=self.downloader,
            install_state=self.state,
            cache=self.cache,
            **kwargs,
        )

    def test_release_requires_publisher_digest_before_download_or_activation(self):
        self.release["assets"][0].pop("digest")
        with self.assertRaises(installer.CleanuparrInstallError):
            self._install()
        self.downloader.download_and_extract.assert_not_called()
        self.assertFalse(Path(self.config["runtime_dir"]).exists())

    def test_failed_candidate_probe_preserves_previous_runtime_and_receipt(self):
        self._install()
        executable = Path(self.config["runtime_dir"]) / "Cleanuparr"
        before = executable.read_bytes()
        receipt = self.state.read("cleanuparr", self.config["runtime_dir"])
        with patch.object(
            installer,
            "_probe_candidate",
            side_effect=installer.CleanuparrInstallError("probe failed"),
        ):
            with self.assertRaises(installer.CleanuparrInstallError):
                self._install(force=True)
        self.assertEqual(executable.read_bytes(), before)
        self.assertEqual(
            self.state.read("cleanuparr", self.config["runtime_dir"]), receipt
        )
        self.assertFalse(list(self.root.glob(".runtime.dumb-candidate-*")))

    def test_switching_to_latest_reuses_accepted_release_before_major_discovery(self):
        self.config.update(release_version_enabled=True, release_version="v2.11.3")
        self._install()
        self.config.update(release_version_enabled=False, release_version="latest")
        self.downloader.get_latest_release.side_effect = AssertionError(
            "unreviewed release"
        )
        result = self._install()
        self.assertEqual(result["version"], "2.11.3")
        self.assertEqual(
            self.state.read("cleanuparr", self.config["runtime_dir"])["selector"],
            "latest",
        )

    def test_matching_runtime_reuses_offline_and_detects_modified_program_bytes(self):
        self._install()
        self.downloader.reset_mock()
        self.assertEqual(self._install()["runtime_cache_status"], "reused")
        self.downloader.get_latest_release.assert_not_called()
        executable = Path(self.config["runtime_dir"]) / "Cleanuparr"
        executable.write_bytes(b"\x7fELFtampered")
        with self.assertRaisesRegex(
            installer.CleanuparrInstallError, "program bytes changed"
        ):
            self._install()

    def test_runtime_directory_symlink_never_authorizes_replacement(self):
        outside = self.root / "unrelated"
        outside.mkdir()
        marker = outside / "keep"
        marker.write_text("preserve")
        Path(self.config["runtime_dir"]).symlink_to(outside, target_is_directory=True)
        with self.assertRaises(installer.CleanuparrInstallError):
            self._install()
        self.assertEqual(marker.read_text(), "preserve")

    def test_deleted_moving_runtime_recovers_the_accepted_release_not_new_latest(self):
        self._install()
        shutil.rmtree(self.config["runtime_dir"])
        self.downloader.reset_mock()
        self.downloader.get_latest_release.side_effect = AssertionError(
            "Startup must not advance a moving source"
        )
        result = self._install()
        self.assertEqual(result["release_tag"], "v2.11.3")
        self.downloader.get_latest_release.assert_not_called()

    def test_deleted_runtime_restores_exact_receipt_qualified_cache_offline(self):
        with patch.object(installer, "install_cache_enabled", return_value=True):
            self._install()
            shutil.rmtree(self.config["runtime_dir"])
            self.downloader.reset_mock()
            with patch.object(installer, "_probe_candidate") as probe:
                result = self._install()
        self.assertEqual(result["runtime_cache_status"], "restored")
        self.downloader.get_latest_release.assert_not_called()
        self.downloader.download_and_extract.assert_not_called()
        probe.assert_called_once()

    def test_upstream_retag_cannot_replace_deleted_accepted_runtime_during_startup(
        self,
    ):
        self._install()
        shutil.rmtree(self.config["runtime_dir"])
        self.downloader.reset_mock()
        self.downloader.get_ref_commit_sha.return_value = ("d" * 40, None)
        with self.assertRaisesRegex(
            installer.CleanuparrInstallError, "identity changed"
        ):
            self._install()
        self.downloader.download_and_extract.assert_not_called()

    def test_changed_state_selection_before_activation_preserves_installed_runtime(
        self,
    ):
        self._install()
        binary = Path(self.config["runtime_dir"]) / "Cleanuparr"
        before = binary.read_bytes()

        def change_selection():
            self.config["config_dir"] = str(self.root / "changed-state")

        with self.assertRaisesRegex(
            installer.CleanuparrInstallError, "changed before activation"
        ):
            self._install(force=True, before_activate=change_selection)
        self.assertEqual(binary.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
