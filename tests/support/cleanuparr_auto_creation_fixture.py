"""Opt-in native qualification of missing-target creation and queued preparation.

Run only in DUMB's development container, as root:
  docker exec --privileged -u 0 -w /workspace dumb_dev /venv/bin/python \
    tests/support/cleanuparr_auto_creation_fixture.py --isolate

The launcher uses private mount/PID namespaces and removes its exact temporary
roots and mountpoint placeholders. No production configuration is imported.
The real router, updater, installer and ProcessHandler run; only operator auth,
NeutArr's process/content, and Arr/SAB APIs are synthetic. This is not acceptance
of a deployed controller or a real download/import workflow. Full main.py
supervisors are not started; only these scoped lifecycle dependencies are wired.

For an offline production-layout qualification, additionally pass
``--production-layout --accepted-payload-root /absolute/qualification-inputs``.
That private input directory must provide ``payload/`` and its matching
controller-owned ``accepted-runtime.json`` receipt. The actual installer restores
the verified accepted cache after reservation; no installation success is mocked.
Optionally add ``--ui-proof-pause`` to check anonymous assets over a non-loopback
interface and allow at most 180 seconds for a lab browser. The printed root-owned
completion signal resumes the lifecycle; no native credentials are printed.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urljoin, urlsplit

SOURCE_INSTANCE = "Library Books"
SOURCE_PROCESS = "Synthetic acquisition automation"
RELEASE_SOURCE_COMMIT = "3b6cade96cabf2b585ed5eed7a87edfad9468506"
MOUNTPOINTS = (
    "/config",
    "/data",
    "/log",
    "/healthcheck",
    "/opt/cleanuparr",
    "/cleanuparr",
)


class FixtureApi(BaseHTTPRequestHandler):
    def do_GET(self):
        if "/sabnzbd/" in self.path:
            value = {
                "version": "4.5.3",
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
                },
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


def _non_loopback_ipv4():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        for _index, name in socket.if_nameindex():
            try:
                info = fcntl.ioctl(
                    connection.fileno(), 0x8915, struct.pack("256s", name.encode()[:15])
                )
            except OSError:
                continue
            address = socket.inet_ntoa(info[20:24])
            if not address.startswith("127.") and address != "0.0.0.0":
                return address
    raise RuntimeError("Native UI qualification requires a non-loopback IPv4 interface")


def _native_ui_proof(target, address, input_root, processes):
    """Check real anonymous assets and pause briefly for an external lab browser."""
    import requests

    class Assets(HTMLParser):
        def __init__(self):
            super().__init__()
            self.entries = []

        def handle_starttag(self, tag, attributes):
            values = dict(attributes)
            if tag == "script" and values.get("src"):
                self.entries.append((values["src"], "javascript"))
            elif (
                tag == "link"
                and values.get("rel") == "stylesheet"
                and values.get("href")
            ):
                self.entries.append((values["href"], "css"))

    origin = f"http://{address}:{target['port']}"
    base = origin + "/cleanuparr/"
    with requests.Session() as session:
        session.trust_env = False
        assert session.get(base + "health/ready", timeout=5).status_code == 200
        page = session.get(base, timeout=5)
        assert page.status_code == 200 and "_server_base_path" in page.text
        parser = Assets()
        parser.feed(page.text)
        checked = []
        for path, kind in parser.entries:
            url = urljoin(base, path)
            if urlsplit(url).netloc != urlsplit(origin).netloc:
                continue
            response = session.get(url, timeout=5)
            content_type = response.headers.get("Content-Type", "").lower()
            assert response.status_code == 200
            assert (
                ("javascript" in content_type or "ecmascript" in content_type)
                if kind == "javascript"
                else "text/css" in content_type
            )
            assert response.content and b"<html" not in response.content[:80].lower()
            checked.append(kind)
        assert "javascript" in checked and "css" in checked
        status = session.get(base + "api/auth/status", timeout=5)
        assert status.status_code == 200 and status.json().get("setupCompleted") is True
    complete = input_root / "ui-proof-complete"
    if os.path.lexists(complete):
        raise RuntimeError(
            "Use a fresh UI proof signal; an earlier signal was preserved"
        )
    ready = {
        "native_url": base,
        "release": "v2.11.3",
        "source_commit": RELEASE_SOURCE_COMMIT,
        "fresh_fixture_account": True,
        "automation_paused": True,
        "local_assets_checked": len(checked),
        "complete_signal": str(complete),
        "pause_limit_seconds": 180,
    }
    descriptor = os.open(
        input_root / "ui-proof-ready.json",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    with os.fdopen(descriptor, "w") as output:
        json.dump(ready, output)
    print("NATIVE_UI_PROOF_READY " + json.dumps(ready, sort_keys=True), flush=True)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        assert all(process.poll() is None for process in processes)
        if os.path.lexists(complete):
            info = complete.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_mode & 0o022
            ):
                raise RuntimeError(
                    "The UI proof signal must be a root-owned regular file"
                )
            return
        time.sleep(0.1)
    raise RuntimeError("The bounded native UI browser qualification pause expired")


def _stamp(path):
    info = Path(path).lstat()
    return info.st_dev, info.st_ino


def _mounts():
    return {
        line.split()[4]
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
    }


def _assert_private_namespace(original):
    if (
        not re.fullmatch(r"mnt:\[\d+\]", original or "")
        or os.readlink("/proc/self/ns/mnt") == original
    ):
        raise RuntimeError(
            "Qualification requires a different private mount namespace."
        )
    if os.geteuid() != 0:
        raise RuntimeError("Qualification requires controller UID 0.")


def _source_server(port):
    server = ThreadingHTTPServer(("127.0.0.1", port), FixtureApi)
    server.serve_forever()


def _write_configuration(root, api_port, source_port, *, accepted_payload_root=None):
    repository = Path(__file__).resolve().parents[2]
    defaults = json.loads((repository / "utils/dumb_config.json").read_text())
    configuration = copy.deepcopy(defaults)

    def disable(value):
        if not isinstance(value, dict):
            return
        if value.get("process_name"):
            value["enabled"] = False
        for child in value.values():
            if isinstance(child, dict):
                disable(child)

    disable(configuration)
    configuration.update(puid=1000, pgid=1000, data_root="/data")
    configuration["dumb"]["onboarding_completed"] = False
    configuration["dumb"]["log_level"] = "WARNING"
    configuration["dumb"]["install_cache"].update(
        enabled=accepted_payload_root is not None, path="/config/.cache/dumb"
    )
    configuration["cleanuparr"] = {"instances": {}}
    source = root / "source"
    source.mkdir(mode=0o700)
    os.chown(source, 1000, 1000)
    document = {
        "instances": [
            {
                "name": "Fixture library",
                "api_url": f"http://127.0.0.1:{api_port}/fixture-sonarr",
                "api_key": "fixture-arr-key",
                "enabled": True,
            }
        ],
        "hunt_missing_items": 1,
        "hunt_upgrade_items": 1,
        "sleep_duration": 900,
        "hourly_cap": 20,
    }
    (source / "sonarr.json").write_text(json.dumps(document))
    (source / "general.json").write_text(
        json.dumps({"state_reset_interval_hours": 168})
    )
    (source / "swaparr.json").write_text(
        json.dumps({"enabled": True, "max_strikes": 3})
    )
    (source / "sonarr.json.orig").write_bytes(b"retained-original-source\n")
    (source / "history-retained.json").write_bytes(b'{"retained": true}\n')
    for path in source.iterdir():
        os.chown(path, 1000, 1000)
        path.chmod(0o600)
    source_cfg = copy.deepcopy(defaults["neutarr"]["instances"]["Default"])
    source_cfg.update(
        enabled=True,
        process_name=SOURCE_PROCESS,
        core_service=["decypharr", "sabnzbd"],
        port=source_port,
        config_dir=str(source),
        config_file=str(source / "general.json"),
        log_file="/log/synthetic-neutarr.log",
        platforms=[],
        command=[
            sys.executable,
            str(Path(__file__).resolve()),
            "--source-server",
            str(source_port),
        ],
        env={"NEUTARR_CONFIG_DIR": str(source), "PYTHONPATH": str(repository)},
        commit_sha="f" * 40,
    )
    configuration["neutarr"]["instances"] = {SOURCE_INSTANCE: source_cfg}
    xml = root / "sonarr.xml"
    xml.write_text(
        "<Config><ApiKey>fixture-arr-key</ApiKey><UrlBase>/fixture-sonarr</UrlBase></Config>"
    )
    arr = copy.deepcopy(defaults["sonarr"]["instances"]["Default"])
    arr.update(
        enabled=True,
        process_name="Mock Arr library",
        config_file=str(xml),
        port=api_port,
        use_neutarr=True,
        use_cleanuparr=False,
    )
    configuration["sonarr"]["instances"] = {"Library": arr}
    sab = root / "sab.ini"
    sab.write_text("[misc]\napi_key = fixture-sab-key\nurl_base = /sabnzbd\n")
    configuration["sabnzbd"].update(
        enabled=True,
        process_name="Mock SAB client",
        port=api_port,
        config_file=str(sab),
    )
    # A stopped sibling still owns its auxiliary listener assignment.
    configuration["silo"]["jellyfin_port"] = 11011
    Path("/config/dumb_config.json").write_text(json.dumps(configuration))
    Path("/config/dumb_config.json").chmod(0o600)
    Path("/config/.env").write_text("")
    Path("/config/.env").chmod(0o600)
    qualified = copy.deepcopy(defaults)
    qualified["cleanuparr"]["instances"]["Default"].update(
        release_version_enabled=True, release_version="v2.11.3"
    )
    if accepted_payload_root is not None:
        receipt = json.loads(
            (accepted_payload_root / "accepted-runtime.json").read_text()
        )
        if receipt.get("selector") != "latest":
            raise RuntimeError(
                "Offline qualification requires the unchanged latest receipt"
            )
        qualified["cleanuparr"]["instances"]["Default"].update(
            release_version_enabled=False,
            release_version="latest",
            branch_enabled=False,
            commit_sha="",
        )
    qualified_path = root / "qualified-defaults.json"
    qualified_path.write_text(json.dumps(qualified))
    return source, qualified_path


def _prime_accepted_payload(manager, target, accepted_payload_root):
    """Restore accepted public bytes through the real installer, not a fake start."""
    from utils.cleanuparr_installer import _compatibility, _identity
    from utils.cleanuparr_transition_target import _receipt_path, read_ownership
    from utils.install_cache import InstallCache, install_cache_root
    from utils.runtime_artifacts import payload_digest
    from utils.runtime_install_state import RuntimeInstallState, _validate_record

    root = Path(accepted_payload_root)
    receipt_path = root / "accepted-runtime.json"
    info = receipt_path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise RuntimeError("Offline input receipt must be private and root-owned")
    receipt = json.loads(receipt_path.read_text())
    _validate_record(receipt)
    payload = root / "payload"
    marker = json.loads((payload / ".dumb-cleanuparr.json").read_text())
    if (
        receipt["service_key"] != "cleanuparr"
        or receipt["selector"] != "latest"
        or receipt["compatibility"] != _compatibility()
        or receipt["identity"] != _identity(marker)
        or marker["install_selector"] != receipt["selector"]
        or marker["commit_sha"] != RELEASE_SOURCE_COMMIT
        or marker["release_tag"] != "v2.11.3"
        or marker["asset_sha256"] != receipt["package_sha256"]
    ):
        raise RuntimeError("Offline payload does not match its exact accepted source")
    cache = InstallCache(root=install_cache_root())
    digest = payload_digest(cache, payload, service_key="cleanuparr")
    if digest != receipt["artifact_manifest_sha256"]:
        raise RuntimeError("Offline public payload differs from its accepted digest")
    reservation = read_ownership(
        _receipt_path(SOURCE_INSTANCE, "/config/.dumb-setup/transitions/cleanuparr")
    )
    if (
        not reservation.get("configuration_written")
        or reservation.get("source_instance") != SOURCE_INSTANCE
        or reservation.get("target_instance") != SOURCE_INSTANCE
    ):
        raise RuntimeError("Offline cache cannot be seeded before owned reservation")
    if Path(target["runtime_dir"]).exists() or Path(target["config_dir"]).exists():
        raise RuntimeError("Offline qualification requires absent runtime and state")
    cache.store_artifact("cleanuparr", receipt["cache_key"], payload)
    state = RuntimeInstallState(manager.file_path)
    state.write(
        "cleanuparr",
        target["runtime_dir"],
        selector=receipt["selector"],
        identity=receipt["identity"],
        compatibility=receipt["compatibility"],
        cache_key=receipt["cache_key"],
        artifact_manifest_sha256=digest,
        package_sha256=receipt["package_sha256"],
    )
    assert not Path(target["runtime_dir"]).exists()
    assert not Path(target["config_dir"]).exists()


def _response(response):
    if response.status_code != 200:
        raise RuntimeError(
            f"Fixture API request failed with HTTP {response.status_code}: {response.text[:1000]}"
        )
    return response.json()


def _policy_choices(value):
    if isinstance(value, dict):
        return {
            key: _policy_choices(item)
            for key, item in value.items()
            if key != "lastProcessedAt"
        }
    if isinstance(value, list):
        return [_policy_choices(item) for item in value]
    return value


class LocalApi:
    """Exercise real ASGI requests without optional third-party test clients.

    Each response ends its request context/event loop. Background work must not
    depend on TestClient's optional client packages or a retained HTTP request.
    """

    def __init__(self, app):
        self.app = app

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def request(self, method, path, **kwargs):
        import asyncio

        async def run():
            sent, consumed = [], False

            async def receive():
                nonlocal consumed
                if consumed:
                    return {"type": "http.disconnect"}
                consumed = True
                return {
                    "type": "http.request",
                    "body": (
                        json.dumps(kwargs["json"]).encode() if "json" in kwargs else b""
                    ),
                    "more_body": False,
                }

            async def send(message):
                sent.append(message)

            await self.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": urlencode(kwargs.get("params") or {}).encode(),
                    "root_path": "",
                    "headers": [(b"content-type", b"application/json")],
                    "server": ("fixture.invalid", 80),
                    "client": ("127.0.0.1", 1234),
                },
                receive,
                send,
            )
            status = next(
                message["status"]
                for message in sent
                if message["type"] == "http.response.start"
            )
            body = b"".join(
                message.get("body", b"")
                for message in sent
                if message["type"] == "http.response.body"
            )
            return SimpleNamespace(
                status_code=status, text=body.decode(), json=lambda: json.loads(body)
            )

        return asyncio.run(run())

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)


def qualify(
    root,
    original,
    *,
    production_layout=False,
    accepted_payload_root=None,
    ui_proof_pause=False,
):
    _assert_private_namespace(original)
    required_mounts = set(MOUNTPOINTS)
    if production_layout:
        required_mounts.remove("/cleanuparr")
    if not required_mounts <= _mounts():
        raise RuntimeError(
            "All application/config/runtime roots must be private mounts."
        )
    if production_layout:
        journal = json.loads((root.parent / "created-alias.json").read_text())
        data_mount = root.parent / f"mount-{MOUNTPOINTS.index('/data')}"
        if (
            not Path("/cleanuparr").is_symlink()
            or os.readlink("/cleanuparr") != "/data/cleanuparr"
            or _stamp("/cleanuparr") != tuple(journal["identity"])
            or _stamp("/data") != _stamp(data_mount)
            or Path("/cleanuparr").resolve() != Path("/data/cleanuparr")
        ):
            raise RuntimeError(
                "Production alias must enter the exact private data mount"
            )
    config_info = Path("/config").stat()
    if config_info.st_uid != 0 or config_info.st_mode & 0o077:
        raise RuntimeError(
            "The controller configuration root must be private and root-owned."
        )
    if any(root.iterdir()):
        raise RuntimeError("Use an empty qualification state directory.")
    root.chmod(0o711)
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureApi)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    source_dir, qualified_defaults = _write_configuration(
        root,
        server.server_port,
        unused_port(),
        accepted_payload_root=accepted_payload_root,
    )
    source_bytes = {path.name: path.read_bytes() for path in source_dir.iterdir()}

    # Import only after the full isolated controller configuration exists.
    from fastapi import FastAPI
    from api.api_state import APIState
    from api.routers import cleanuparr as router
    from utils import dependencies
    from utils import cleanuparr_settings as settings
    from utils import cleanuparr_transition as transition
    from utils import cleanuparr_transition_jobs as jobs
    from utils.auto_update import Update
    from utils.config_loader import CONFIG_MANAGER as manager
    from utils.global_logger import logger
    from utils.processes import ProcessHandler
    from utils.runtime_install_state import RuntimeInstallState
    from utils.cleanuparr_installer import remember_cleanuparr_runtime

    manager.default_config_path = str(qualified_defaults)
    manager.config["cleanuparr"]["instances"] = {}
    manager.save_config()
    source_cfg = manager.config["neutarr"]["instances"][SOURCE_INSTANCE]
    original_source = copy.deepcopy(source_cfg)
    handler = ProcessHandler(logger)
    updater = Update(handler)
    normal_update = updater.auto_update
    offline_seeded = False

    def offline_update(process_name, *args, **kwargs):
        nonlocal offline_seeded
        target = manager.config["cleanuparr"]["instances"].get(SOURCE_INSTANCE)
        if (
            accepted_payload_root is not None
            and target
            and process_name == target["process_name"]
            and not offline_seeded
        ):
            _prime_accepted_payload(manager, target, accepted_payload_root)
            offline_seeded = True
        return normal_update(process_name, *args, **kwargs)

    updater.auto_update = offline_update
    import requests

    normal_request = requests.Session.request
    public_address = _non_loopback_ipv4() if ui_proof_pause else None

    def local_request(session, method, url, *args, **kwargs):
        if accepted_payload_root is not None and urlsplit(url).hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
            public_address,
        }:
            raise RuntimeError("Offline qualification refused a non-loopback request")
        return normal_request(session, method, url, *args, **kwargs)

    requests.Session.request = local_request
    api_state = APIState(handler, logger, read_only=True)
    dependencies._shared_instances.update(
        process_handler=handler,
        updater=updater,
        api_state=api_state,
        logger=logger,
        notification_manager=None,
    )
    app = FastAPI()
    app.include_router(router.cleanuparr_router, prefix="/process")
    app.dependency_overrides[dependencies.get_optional_current_user] = (
        lambda: "fixture-operator"
    )
    normal_call = router._call

    def observed_call(operation, *args, **kwargs):
        try:
            return normal_call(operation, *args, **kwargs)
        except Exception as error:
            import traceback

            chain = []
            current = error
            while current is not None:
                chain.append(
                    {
                        "type": type(current).__name__,
                        "message": str(current),
                        "frames": [
                            {
                                "file": frame.filename,
                                "line": frame.lineno,
                                "function": frame.name,
                            }
                            for frame in traceback.extract_tb(current.__traceback__)
                        ],
                    }
                )
                current = current.__context__
            descriptor = os.open(
                root / "private-controller-failure.json",
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            with os.fdopen(descriptor, "w") as output:
                json.dump(chain, output)
            raise

    router._call = observed_call
    known_children = []
    summary = {
        "controller_uid": os.geteuid(),
        "lifecycle": "real Update and ProcessHandler",
        "native_release": "v2.11.3",
    }
    shared_boundaries = {}
    if production_layout:
        assert os.readlink("/cleanuparr") == "/data/cleanuparr"
        for point, mode in (("/data", 0o770), ("/data/cleanuparr", 0o755)):
            info = Path(point).stat()
            assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (
                1000,
                1000,
                mode,
            )
            shared_boundaries[point] = (
                info.st_dev,
                info.st_ino,
                info.st_uid,
                info.st_gid,
                stat.S_IMODE(info.st_mode),
            )
    try:
        started, error = handler.start_prepared_process(SOURCE_PROCESS)
        assert started, error
        handler.setup_tracker.add(SOURCE_PROCESS)
        known_children.append(
            handler.process_names[handler._prefixed_name(SOURCE_PROCESS)]
        )
        assert not Path("/opt/cleanuparr/library_books").exists()
        assert not Path("/cleanuparr/library_books").exists()
        before = copy.deepcopy(manager.config)
        with LocalApi(app) as first:
            options = _response(
                first.get(
                    "/process/cleanuparr-transition/options",
                    params={"source_process_name": SOURCE_PROCESS},
                )
            )
            assert (
                options["protocol_version"] == 2
                and options["source_instance"] == SOURCE_INSTANCE
            )
            assert options["suggested_target"]["instance"] == SOURCE_INSTANCE
            plan = _response(
                first.post(
                    "/process/cleanuparr-transition/preview",
                    json={"source_instance": SOURCE_INSTANCE, "target_mode": "create"},
                )
            )
            assert (
                plan["target_creation"]["would_create"]
                and plan["target_creation"]["port"] != 11011
            )
            assert (
                manager.config == before
                and not manager.config["cleanuparr"]["instances"]
            )
            assert not Path("/opt/cleanuparr/library_books").exists()
            assert not Path("/cleanuparr/library_books").exists()
            payload = {
                "source_instance": SOURCE_INSTANCE,
                "target_mode": "create",
                "source_fingerprint": plan["source_fingerprint"],
                "target_fingerprint": plan["target_fingerprint"],
            }
            started_at = time.monotonic()
            queued = _response(
                first.post("/process/cleanuparr-transition/prepare", json=payload)
            )
            assert (
                time.monotonic() - started_at < 5
            ), "Preparation blocked its HTTP response"
            assert queued["background_job"] and queued["status"] in {
                "queued",
                "preparing",
            }
            identifier = queued["prepared_id"]
            joined = _response(
                first.post("/process/cleanuparr-transition/prepare", json=payload)
            )
            assert joined["prepared_id"] == identifier
            assert known_children[0].poll() is None
        print(
            "Read-only exact-source options/preview and queued HTTP return: passed",
            flush=True,
        )

        with LocalApi(app) as second:
            deadline = time.monotonic() + 1200
            while time.monotonic() < deadline:
                prepared = _response(
                    second.get(
                        "/process/cleanuparr-transition/status",
                        params={"prepared_id": identifier},
                    )
                )
                assert prepared["prepared_id"] == identifier
                by_source = _response(
                    second.get(
                        "/process/cleanuparr-transition/status",
                        params={"source_instance": SOURCE_INSTANCE},
                    )
                )
                assert by_source["prepared_id"] == identifier
                assert known_children[0].poll() is None
                if prepared["status"] == "prepared":
                    break
                if prepared["status"] in {
                    "prepare_failed",
                    "interrupted",
                    "cutover_failed",
                }:
                    raise RuntimeError(
                        "Native queued preparation failed; inspect isolated logs: "
                        + json.dumps(prepared)
                    )
                time.sleep(0.25)
            else:
                raise RuntimeError("Native queued preparation timed out")
            target = manager.config["cleanuparr"]["instances"][SOURCE_INSTANCE]
            assert target["core_service"] == original_source["core_service"]
            assert target["auto_setup"] is False
            assert not manager.config["dumb"]["onboarding_completed"]
            child = handler.process_names[
                handler._prefixed_name(target["process_name"])
            ]
            known_children.append(child)
            uid = next(
                line.split()[1]
                for line in Path(f"/proc/{child.pid}/status").read_text().splitlines()
                if line.startswith("Uid:")
            )
            assert (
                uid == "1000"
                and os.readlink(f"/proc/{child.pid}/cwd") == target["runtime_dir"]
            )
            assert Path(target["runtime_dir"]).stat().st_uid == 0
            assert Path(target["config_dir"]).stat().st_uid == 1000
            if production_layout:
                assert stat.S_IMODE(Path(target["config_dir"]).stat().st_mode) == 0o700
                for point, expected in shared_boundaries.items():
                    info = Path(point).stat()
                    assert (
                        info.st_dev,
                        info.st_ino,
                        info.st_uid,
                        info.st_gid,
                        stat.S_IMODE(info.st_mode),
                    ) == expected
                summary.update(
                    production_boot_alias=True,
                    shared_data_root_mode="0770",
                    absent_named_state_created_private=True,
                    accepted_cache_restore=offline_seeded,
                    network_downloads=False,
                )
            accepted = remember_cleanuparr_runtime(
                target, install_state=RuntimeInstallState(manager.file_path)
            )
            assert accepted and accepted["commit_sha"] == RELEASE_SOURCE_COMMIT
            summary.update(
                native_source_commit=accepted["commit_sha"],
                architecture=platform.machine(),
                runtime_receipt_verified=True,
            )
            native, _, _ = settings.authenticated_client(SOURCE_INSTANCE, target)
            policies = transition._assert_paused(native)
            assert policies["general"]["dryRun"] is True
            assert (
                target["process_name"]
                in Path("/healthcheck/running_processes.json").read_text()
            )
            assert {
                path.name: path.read_bytes() for path in source_dir.iterdir()
            } == source_bytes
            print(
                "Normal dynamic install/start, accepted release receipt, service UID1000, paused native readback: passed",
                flush=True,
            )
            if ui_proof_pause:
                _native_ui_proof(
                    target, public_address, accepted_payload_root, known_children
                )
                summary["native_non_loopback_ui_assets"] = True

            switched = _response(
                second.post(
                    "/process/cleanuparr-transition/cutover",
                    json={
                        "prepared_id": identifier,
                        "source_fingerprint": prepared["source_fingerprint"],
                        "confirm_policy_review": True,
                    },
                )
            )
            assert (
                switched["status"] == "cutover_complete"
                and known_children[0].poll() is not None
            )
            assert not source_cfg["enabled"] and target["auto_setup"] is True
            arr = manager.config["sonarr"]["instances"]["Library"]
            assert arr["use_cleanuparr"] and not arr["use_neutarr"]
            expected_policies = _policy_choices(transition._native_policies(native))
            expected_rows = [
                (row["id"], settings._connection_public(row))
                for row in native.request("GET", "/api/configuration/sonarr").json()[
                    "instances"
                ]
            ]
            for _ in range(2):
                success, error = settings.patch_cleanuparr_config(
                    configuration=manager.config
                )
                assert success, error
            assert (
                _policy_choices(transition._native_policies(native))
                == expected_policies
            )
            assert [
                (row["id"], settings._connection_public(row))
                for row in native.request("GET", "/api/configuration/sonarr").json()[
                    "instances"
                ]
            ] == expected_rows
            assert target["core_service"] == original_source["core_service"]
            assert {
                path.name: path.read_bytes() for path in source_dir.iterdir()
            } == source_bytes
            print(
                "Native cutover and normal managed-patch idempotency: passed",
                flush=True,
            )

            restored = _response(
                second.post(
                    "/process/cleanuparr-transition/rollback",
                    json={"prepared_id": identifier},
                )
            )
            assert restored["status"] == "rolled_back"
            resumed = handler.process_names[handler._prefixed_name(SOURCE_PROCESS)]
            known_children.append(resumed)
            assert resumed.poll() is None and child.poll() is None
            transition._assert_paused(native)
            assert not any(
                row.get("enabled")
                for row in native.request("GET", "/api/configuration/sonarr").json()[
                    "instances"
                ]
            )
            assert source_cfg == original_source
            assert arr["use_neutarr"] and not arr["use_cleanuparr"]
            assert {
                path.name: path.read_bytes() for path in source_dir.iterdir()
            } == source_bytes
            summary.update(
                prepared_id=identifier,
                source_instance=SOURCE_INSTANCE,
                same_job_after_http_return=True,
                service_uid=int(uid),
                native_paused=True,
                cutover=True,
                managed_patch_idempotent=True,
                rollback=True,
                rollback_target_paused=True,
                source_bytes_preserved=True,
                core_hooks_preserved=True,
            )
            print(
                "Native rollback, original source files/.orig/history and core hooks: passed",
                flush=True,
            )
    finally:
        router._call = normal_call
        requests.Session.request = normal_request
        updater.auto_update = normal_update
        handler.shutting_down = True
        for worker in list(jobs._WORKERS.values()):
            worker.join(timeout=10)
        for name in list(handler.process_names):
            process = handler.process_names.get(name)
            if process is not None:
                known_children.append(process)
            handler.stop_process(name)
        for child in known_children:
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=10)
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise RuntimeError("A task child process group remained alive")
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
        assert not server_thread.is_alive()
        assert not any(worker.is_alive() for worker in jobs._WORKERS.values())
        print(
            "All task child process groups and fixture API worker terminated",
            flush=True,
        )
    print(json.dumps(summary, sort_keys=True), flush=True)


def _remove_boot_alias(scratch):
    journal = scratch / "created-alias.json"
    if not journal.exists() or not os.path.lexists("/cleanuparr"):
        return
    expected = json.loads(journal.read_text())
    alias = Path("/cleanuparr")
    if (
        not alias.is_symlink()
        or _stamp(alias) != tuple(expected["identity"])
        or os.readlink(alias) != "/data/cleanuparr"
    ):
        raise RuntimeError("Qualification alias changed; preserving it for review")
    alias.unlink()


def _inside(
    original,
    scratch,
    *,
    production_layout=False,
    accepted_payload_root=None,
    ui_proof_pause=False,
):
    _assert_private_namespace(original)
    created, mounted = [], []
    try:
        for index, point in enumerate(MOUNTPOINTS):
            if production_layout and point == "/cleanuparr":
                continue
            target = Path(point)
            if not os.path.lexists(target):
                target.mkdir(mode=0o755)
                created.append((str(target), _stamp(target)))
                (scratch / "created-points.json").write_text(json.dumps(created))
            if target.is_symlink() or not target.is_dir():
                raise RuntimeError(
                    "Private qualification requires direct directory mountpoints"
                )
            source = scratch / f"mount-{index}"
            source.mkdir(mode=0o700 if point == "/config" else 0o755)
            subprocess.run(["mount", "--bind", str(source), point], check=True)
            mounted.append((point, _stamp(point)))
        if production_layout:
            if os.path.lexists("/cleanuparr"):
                raise RuntimeError("Production-layout alias must be originally absent")
            os.chown("/data", 1000, 1000)
            os.chmod("/data", 0o770)
            Path("/data/cleanuparr").mkdir(mode=0o755)
            os.chown("/data/cleanuparr", 1000, 1000)
            os.symlink("/data/cleanuparr", "/cleanuparr")
            (scratch / "created-alias.json").write_text(
                json.dumps({"identity": _stamp("/cleanuparr")})
            )
        root = scratch / "run"
        root.mkdir(mode=0o711)
        qualify(
            root,
            original,
            production_layout=production_layout,
            accepted_payload_root=accepted_payload_root,
            ui_proof_pause=ui_proof_pause,
        )
    finally:
        import logging

        logging.shutdown()
        _remove_boot_alias(scratch)
        for point, expected in reversed(mounted):
            if _stamp(point) != expected:
                raise RuntimeError(
                    "Qualification mount identity changed; retaining recovery evidence"
                )
            subprocess.run(["umount", point], check=True)
        for point, expected in reversed(created):
            if _stamp(point) != tuple(expected):
                raise RuntimeError("Qualification placeholder changed; retaining it")
            Path(point).rmdir()


def isolate(
    *, production_layout=False, accepted_payload_root=None, ui_proof_pause=False
):
    if os.geteuid() != 0 or not Path("/.dockerenv").exists():
        raise RuntimeError(
            "Run this opt-in fixture as root in the DUMB development container"
        )
    if production_layout != (accepted_payload_root is not None):
        raise RuntimeError(
            "Production layout requires the qualified offline input root"
        )
    if production_layout and os.path.lexists("/cleanuparr"):
        raise RuntimeError("Production-layout alias must be originally absent")
    if ui_proof_pause and not production_layout:
        raise RuntimeError(
            "UI browser proof requires the isolated qualified offline layout"
        )
    original = os.readlink("/proc/self/ns/mnt")
    scratch = Path(
        tempfile.mkdtemp(
            prefix="dumb-cleanuparr-auto-",
            dir=accepted_payload_root or "/var/tmp",
        )
    )
    scratch.chmod(0o711)
    previous_signals = {
        kind: signal.getsignal(kind) for kind in (signal.SIGINT, signal.SIGTERM)
    }

    def interrupted(_kind, _frame):
        raise KeyboardInterrupt("Native qualification cancelled")

    for kind in previous_signals:
        signal.signal(kind, interrupted)
    environment = {
        "PATH": "/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "DUMB_AUTH_CONFIG_PATH": "/config/fixture-users.json",
    }
    child = subprocess.Popen(
        [
            "setpriv",
            "--pdeathsig",
            "KILL",
            "unshare",
            "--mount",
            "--pid",
            "--fork",
            "--mount-proc",
            "--kill-child=KILL",
            "--propagation",
            "private",
            sys.executable,
            str(Path(__file__).resolve()),
            "--inside",
            original,
            "--scratch",
            str(scratch),
            *(["--production-layout"] if production_layout else []),
            *(["--ui-proof-pause"] if ui_proof_pause else []),
            *(
                ["--accepted-payload-root", str(accepted_payload_root)]
                if accepted_payload_root is not None
                else []
            ),
        ],
        env=environment,
        start_new_session=True,
    )
    try:
        result = child.wait(timeout=1800)
        if result:
            raise RuntimeError(
                f"Native auto-creation qualification failed ({result}); private evidence: {scratch}"
            )
    finally:
        if child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=10)
        _remove_boot_alias(scratch)
        journal = scratch / "created-points.json"
        if journal.exists():
            for point, expected in reversed(json.loads(journal.read_text())):
                if point not in MOUNTPOINTS or not os.path.lexists(point):
                    continue
                if Path(point).is_symlink() or _stamp(point) != tuple(expected):
                    raise RuntimeError(
                        "Qualification placeholder changed; preserving it for review"
                    )
                Path(point).rmdir()
        if child.returncode == 0:
            shutil.rmtree(scratch)
            print(
                "Private runtime/config/log/cache roots removed; original mountpoints preserved",
                flush=True,
            )
        for kind, previous in previous_signals.items():
            signal.signal(kind, previous)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--isolate", action="store_true")
    parser.add_argument("--inside")
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--source-server", type=int)
    parser.add_argument("--production-layout", action="store_true")
    parser.add_argument("--accepted-payload-root", type=Path)
    parser.add_argument("--ui-proof-pause", action="store_true")
    arguments = parser.parse_args()
    if arguments.source_server:
        _source_server(arguments.source_server)
    elif arguments.isolate:
        isolate(
            production_layout=arguments.production_layout,
            accepted_payload_root=arguments.accepted_payload_root,
            ui_proof_pause=arguments.ui_proof_pause,
        )
    elif arguments.inside and arguments.scratch:
        _inside(
            arguments.inside,
            arguments.scratch,
            production_layout=arguments.production_layout,
            accepted_payload_root=arguments.accepted_payload_root,
            ui_proof_pause=arguments.ui_proof_pause,
        )
    else:
        parser.error("Use --isolate; direct live-controller qualification is refused")
