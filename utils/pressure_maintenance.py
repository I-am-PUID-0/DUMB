"""Opt-in, runtime-only load shedding for the locally managed SABnzbd."""

from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlencode

import psutil

from utils.config_loader import CONFIG_MANAGER
from utils.integration_ownership import read_ownership, write_ownership
from utils.sabnzbd_settings import sabnzbd_launch_config


def _native_key(path):
    # ConfigObj INI files can contain nested sections. Only accept an unambiguous
    # API key in the native misc section, never an NZB-only key or server secret.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError
    misc = False
    keys = []
    for line in raw.decode().splitlines():
        value = line.split("#", 1)[0].strip()
        if value.startswith("["):
            misc = value == "[misc]"
        elif misc and value.partition("=")[0].strip() == "api_key":
            keys.append(value.partition("=")[2].strip().strip("\"'"))
    if len(keys) != 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", keys[0]):
        raise ValueError
    return keys[0]


class _LocalSAB:
    def __init__(self, config, handler):
        name = config["process_name"]
        child = handler.process_names.get(name)
        if (
            child is None
            or child.poll() is not None
            or CONFIG_MANAGER.find_key_for_process(name)[0] != "sabnzbd"
        ):
            raise ValueError
        self.child = child
        self.process = psutil.Process(child.pid)
        self.identity = f"{child.pid}:{self.process.create_time()}"
        launch = sabnzbd_launch_config(config)
        self.port = launch["port"]
        self.key = _native_key(launch["config_file"])

    def _post(self, **params):
        # Connect before sending credentials. Check the *accepted* socket, not
        # just the port, which could have been reused by a replacement service.
        conn = HTTPConnection("127.0.0.1", self.port, timeout=2.5)
        try:
            conn.connect()
            local = conn.sock.getsockname()
            peer = conn.sock.getpeername()
            for _ in range(3):
                if any(
                    row.laddr == peer and row.raddr == local
                    for row in self.process.net_connections(kind="tcp4")
                ):
                    break
                time.sleep(0.025)
            else:
                raise ValueError
            if self.child.poll() is not None or not self.process.is_running():
                raise ValueError
            conn.request(
                "POST",
                "/sabnzbd/api",
                urlencode(dict(params, apikey=self.key, output="json")),
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
        finally:
            conn.close()

    def speed(self):
        queue = self._post(mode="queue", limit=1)["queue"]
        speed = str(queue["speedlimit_abs"])
        if not re.fullmatch(r"[0-9]{1,15}", speed):
            raise ValueError
        return int(speed)

    def set_speed(self, value):
        # Runtime API: absolute bytes/second, except 1..100 means percentage.
        # Never write config, pause or resume, even when the user is paused.
        if (
            self._post(mode="config", name="speedlimit", value=value).get("status")
            is not True
        ):
            raise ValueError


def _reconcile(path, record, client, cap):
    if record and record["daemon"] != client.identity:
        # A fresh SAB daemon loads native settings, not the old runtime cap.
        path.unlink()
        record = {}
    if record:
        if record.get("released") is True:
            if not cap:
                path.unlink()
            return
        previous, applied = record["previous"], record["applied"]
        if (
            type(previous) is not int
            or type(applied) is not int
            or not (1024 <= applied < 10**15)
            or not (previous == 0 or applied < previous < 10**15)
        ):
            raise ValueError
        current = client.speed()
        if current != applied:
            # Relinquish for this entire incident, not just one polling cycle.
            if cap:
                write_ownership(path, {"daemon": client.identity, "released": True})
            else:
                path.unlink()
            return
        # Pin the positive cap for the incident; zero always releases it.
        if not cap:
            client.set_speed(previous)
            path.unlink()
        return
    if not cap:
        return
    previous = client.speed()
    if previous and previous <= cap:
        # Already at or below the cap. Do not take ownership later if the
        # operator changes this rate while the same incident is ongoing.
        write_ownership(path, {"daemon": client.identity, "released": True})
        return
    # Persist intent before touching the runtime. If a write times out or the
    # controller dies, reconciliation still requires an exact live match.
    write_ownership(
        path, {"daemon": client.identity, "previous": previous, "applied": cap}
    )
    if client.speed() != previous:
        write_ownership(path, {"daemon": client.identity, "released": True})
        return
    client.set_speed(cap)


def maintain_download_limit(active: bool, limit_kib: int, process_handler):
    """Called serially off the health loop; failures never block service recovery."""
    path = (
        Path(CONFIG_MANAGER.file_path).parent / ".dumb-setup" / "pressure-sabnzbd.json"
    )
    cap = limit_kib * 1024 if active and limit_kib > 0 else 0
    try:
        if not cap and not path.exists():
            return
        record = read_ownership(path)
        config = CONFIG_MANAGER.get("sabnzbd") or {}
        if not config.get("enabled") or not (cap or record):
            return
        _reconcile(path, record, _LocalSAB(config, process_handler), cap)
    except (OSError, HTTPException, ValueError, TypeError, KeyError, psutil.Error):
        # Never log request URLs, responses, paths, keys or exception text.
        process_handler.logger.debug(
            "SABnzbd pressure limit unavailable; will recheck."
        )
