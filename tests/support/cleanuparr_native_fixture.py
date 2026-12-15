"""Opt-in native API qualification against an already installed pinned runtime.

Run in DUMB's development container with --runtime and an empty --state-root
inside the caller's cleanup trap. No production configuration is imported.
The target is real Cleanuparr; Arr/SAB APIs and the source process are synthetic.
"""

from __future__ import annotations

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import types


class FixtureApi(BaseHTTPRequestHandler):
    def do_GET(self):
        if "/sabnzbd/" in self.path:
            value = {
                "queue": {
                    "status": "Idle",
                    "slots": [],
                    "speed": "0",
                    "kbpersec": "0",
                    "mbleft": "0",
                    "mb": "0",
                    "noofslots": 0,
                    "paused": False,
                    "timeleft": "0:00:00",
                }
            }
        elif self.path.endswith("/system/status"):
            value = {"appName": "Sonarr", "version": "4.0.0.0", "isProduction": True}
        elif "/queue" in self.path or "/wanted/" in self.path:
            value = {"records": [], "totalRecords": 0, "page": 1, "pageSize": 100}
        else:
            value = []
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


def unused_port():
    with socket.socket() as connection:
        connection.bind(("127.0.0.1", 0))
        return connection.getsockname()[1]


class SyntheticSource:
    def __init__(self):
        self.process_names = {}
        self.all_children = []
        self.start_process("NeutArr Fixture")

    def start_process(self, name):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            start_new_session=True,
        )
        self.process_names[name] = child
        self.all_children.append(child)
        return True, None

    def stop_process(self, name):
        child = self.process_names[name]
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=5)
        return True, None


def qualify(runtime, root):
    if not root.is_dir() or any(root.iterdir()):
        raise ValueError("Use an existing empty disposable state directory.")
    # Importing the real singleton would merge defaults into /config. This
    # explicit process-local boundary keeps the probe outside the controller.
    stub = types.ModuleType("utils.config_loader")
    stub.CONFIG_MANAGER = types.SimpleNamespace(config={})
    sys.modules["utils.config_loader"] = stub
    from utils import cleanuparr_settings as setup, cleanuparr_transition as transition
    from utils.arrangement_http import ApiClient

    setup._DIRECTORY = str(root / "private")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureApi)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    port = unused_port()
    state = root / "native"
    state.mkdir()
    xml = root / "arr.xml"
    xml.write_text(
        "<Config><ApiKey>fixture-arr-key</ApiKey><UrlBase>/fixture-sonarr</UrlBase></Config>"
    )
    sab = root / "sab.ini"
    sab.write_text("[misc]\napi_key = fixture-sab-key\nurl_base = /sabnzbd\n")
    source = root / "source"
    source.mkdir()
    sourcefile = source / "sonarr.json"
    sourcefile.write_text(
        json.dumps(
            {
                "instances": [
                    {
                        "name": "Fixture",
                        "api_url": f"http://127.0.0.1:{server.server_port}/fixture-sonarr",
                        "api_key": "fixture-arr-key",
                        "enabled": True,
                    }
                ],
                "hunt_missing_items": 1,
                "hunt_upgrade_items": 1,
                "sleep_duration": 900,
                "hourly_cap": 20,
            }
        )
    )
    original = sourcefile.read_bytes()
    target = {
        "enabled": True,
        "process_name": "Cleanuparr Fixture",
        "port": port,
        "config_dir": str(state),
        "arr_instances": None,
        "downloader_instances": ["sabnzbd"],
    }
    config = {
        "cleanuparr": {"instances": {"fixture": target}},
        "sonarr": {
            "instances": {
                "fixture": {
                    "enabled": True,
                    "use_neutarr": True,
                    "use_cleanuparr": False,
                    "config_file": str(xml),
                    "port": server.server_port,
                }
            }
        },
        "sabnzbd": {
            "enabled": True,
            "port": server.server_port,
            "config_file": str(sab),
        },
        "neutarr": {
            "instances": {
                "fixture": {
                    "enabled": True,
                    "process_name": "NeutArr Fixture",
                    "port": unused_port(),
                    "config_dir": str(root / "source-service"),
                    "env": {"NEUTARR_CONFIG_DIR": str(source)},
                }
            }
        },
    }
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(state),
        "TMPDIR": str(state),
        "DOTNET_RUNNING_IN_CONTAINER": "false",
        "ASPNETCORE_ENVIRONMENT": "Production",
        "CLEANUPARR_CONFIG_PATH": str(state),
        "CLEANUPARR_LOGS_PATH": str(state / "logs"),
        "PORT": str(port),
        "BIND_ADDRESS": "127.0.0.1",
        "DATABASE_PROVIDER": "sqlite",
        "BASE_PATH": "/cleanuparr",
        "DOTNET_BUNDLE_EXTRACT_BASE_DIR": str(state / ".net"),
    }
    log = (root / "native.log").open("wb")
    os.chmod(log.name, 0o600)
    process = subprocess.Popen(
        [str(runtime / "Cleanuparr")],
        cwd=runtime,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    handler = SyntheticSource()
    controller_file = root / "controller.json"
    controller_file.write_text(json.dumps(config))
    manager = types.SimpleNamespace(
        config=config,
        file_path=str(controller_file),
        save_config=lambda **_kwargs: controller_file.write_text(json.dumps(config)),
    )
    try:
        client = ApiClient(f"http://127.0.0.1:{port}/cleanuparr", managed=True)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Native process exited before readiness.")
            try:
                if client.request("GET", "/health/ready").status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("Native readiness timed out.")
        result = setup.patch_cleanuparr_config(configuration=config)
        if not result[0]:
            raise RuntimeError("Native managed SABnzbd setup failed.")
        owned, _, _ = setup.authenticated_client("fixture", target)
        clients = owned.request("GET", "/api/configuration/download_client").json()[
            "clients"
        ]
        assert len(clients) == 1 and clients[0]["urlBase"] == "/sabnzbd"
        print("Native SABnzbd connection and native test: passed")
        plan = transition.preview_transition(config, "fixture", "fixture")
        prepared = transition.prepare_transition(
            manager,
            handler,
            "fixture",
            "fixture",
            plan["source_fingerprint"],
            directory=str(root / "transitions"),
        )
        assert (
            prepared["status"] == "prepared"
            and handler.process_names["NeutArr Fixture"].poll() is None
        )
        print("Native prepare with source still running: passed")
        result = transition.cutover_transition(
            manager,
            handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=str(root / "transitions"),
        )
        assert (
            result["status"] == "cutover_complete"
            and handler.process_names["NeutArr Fixture"].poll() is not None
        )
        assert (
            config["sonarr"]["instances"]["fixture"]["use_cleanuparr"]
            and not config["sonarr"]["instances"]["fixture"]["use_neutarr"]
        )
        assert original == sourcefile.read_bytes()
        print("Native search-only cutover and source attachment handover: passed")
        result = transition.rollback_transition(
            manager,
            handler,
            prepared["prepared_id"],
            directory=str(root / "transitions"),
        )
        assert (
            result["status"] == "rolled_back"
            and handler.process_names["NeutArr Fixture"].poll() is None
        )
        assert (
            config["sonarr"]["instances"]["fixture"]["use_neutarr"]
            and not config["sonarr"]["instances"]["fixture"]["use_cleanuparr"]
        )
        assert original == sourcefile.read_bytes()
        print("Native rollback, source bytes and original attachment flags: passed")
    finally:
        handler.stop_process("NeutArr Fixture")
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
        log.close()
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
        for child in [process, *handler.all_children]:
            assert child.poll() is not None
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise RuntimeError("A task-created process group remained alive.")
        print("All native/synthetic child process groups terminated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    args = parser.parse_args()
    qualify(args.runtime.resolve(), args.state_root.resolve())
