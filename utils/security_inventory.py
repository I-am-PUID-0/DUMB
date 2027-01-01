"""Linux process-first security inventory. No command lines, environ or DNS."""

import hashlib
import ipaddress
import json
import os
import re
import struct
import subprocess
import sys
from collections import defaultdict
from itertools import islice
from pathlib import Path

from utils import security_dns, security_healthcheck, security_local
from utils.security_listeners import (
    probe_listeners,
    silo_compatibility,
    traefik_api_port,
)
from utils.security_diagnostics import storage_worker
from utils.security_lxc import lxc_guest_available
from utils.security_targets import managed_image_matches

MAX_ROWS = 2000
MAX_FDS = 32768
_DESCENDANTS_ONLY = "controller descendants only; other processes not attributed"


def label(value, fallback="unknown"):
    """Only display short identifier-like values; never paths or URL arguments."""
    if isinstance(value, str) and re.fullmatch(r"[\w .()+-]{1,96}", value):
        return value
    return fallback


def service_label(name):
    """Stable public identity; never coalesce distinct private names as 'unknown'."""
    safe = label(name)
    if safe not in {
        "unknown",
        "DUMB",
        "Linux",
        "Unrecognized",
        "LXC guest",
        "DUMB health check",
        "DUMB storage diagnostic",
    }:
        return safe
    # '~' cannot appear in a literal label, so a configured name cannot
    # impersonate one of these pseudonyms or a reserved controller identity.
    digest = hashlib.sha256(str(name).encode(errors="surrogatepass")).hexdigest()
    return "service~" + digest[:24]


def services(config):
    """Yield instance profiles indexed by the names used in ProcessHandler."""
    for kind, group in config.items():
        if not isinstance(group, dict):
            continue
        instances = group if kind == "dumb" else group.get("instances", {"": group})
        if not isinstance(instances, dict):
            continue
        for instance, settings in instances.items():
            if isinstance(settings, dict) and settings.get("process_name"):
                yield settings["process_name"], (
                    f"dumb_{instance}" if kind == "dumb" else kind,
                    settings,
                )


def _ports(settings):
    return {
        int(value)
        for field in ("port", "backend_port", "frontend_port", "webdav_port")
        if (value := str(settings.get(field, ""))).isdecimal() and len(value) <= 5
    }


def _read(path):
    with path.open(errors="replace") as f:
        return f.read(16384)


def _stat(directory):
    # comm can contain spaces, ')' and even newlines. Never retain it.
    fields = _read(directory / "stat").rsplit(")", 1)[1].split()
    return int(fields[1]), int(fields[19])  # ppid, ticks since boot


def _identity(directory):
    fields = dict(
        line.split(":", 1)
        for line in _read(directory / "status").splitlines()
        if ":" in line
    )
    return (
        int(fields["Uid"].split()[1]),
        int(fields["Gid"].split()[1]),
        fields["CapEff"].strip(),
    )


def _endpoint(address):
    raw, port = address.split(":")
    # proc uses native-endian 32-bit words, including each of IPv6's four words.
    data = b"".join(
        struct.pack("=I", int(raw[i : i + 8], 16)) for i in range(0, len(raw), 8)
    )
    return str(ipaddress.ip_address(data)), int(port, 16)


def _scope(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_unspecified or ip.is_multicast:
        return "unknown"
    if ip.is_loopback:
        return "host-local"
    if ip.is_private or ip.is_link_local:
        return "private"
    return "public" if ip.is_global else "unknown"


def _flag(row, rule, severity, remediation):
    row.update(rule=rule, severity=severity, remediation=remediation)


_TCP = {
    "01": "ESTABLISHED",
    "02": "SYN_SENT",
    "03": "SYN_RECV",
    "04": "FIN_WAIT1",
    "05": "FIN_WAIT2",
    "06": "TIME_WAIT",
    "07": "CLOSE",
    "08": "CLOSE_WAIT",
    "09": "LAST_ACK",
    "0A": "LISTEN",
    "0B": "CLOSING",
    "0C": "NEW_SYN_RECV",
}
_ERRORS = (OSError, KeyError, IndexError, ValueError)
_SHELLS = {"sh", "bash", "dash", "zsh", "fish", "ksh", "ash"}
_HELPERS = {
    "plex": {
        "Plex Transcoder",
        "Plex Media Scanner",
        "Plex Tuner Service",
        "Plex Script Host",
    },
    "postgres": {"postgres"},
    "jellyfin": {"ffmpeg", "ffprobe"},
    "emby": {"ffmpeg", "ffprobe"},
    "radarr": {"ffprobe", "ffmpeg"},
    "sonarr": {"ffprobe", "ffmpeg"},
}


class Inventory:
    """A single snapshot. Discard all transient paths/socket IDs when done."""

    def __init__(self, config, managed, proc=Path("/proc"), pid=None, docker=None):
        self.proc = proc
        self.pid = pid or os.getpid()
        self.config = config
        self.profiles = dict(services(config))
        self.service_names = {}
        self.managed = managed
        self.partial = set()
        self.rows = {}
        self.executables = {}
        self.fds = defaultdict(list)
        self.holders = []
        self.stats = {}
        self.fd_budget = MAX_FDS
        self.as_service = {}
        self.request = None
        self.group = ""
        self.container = False
        self.lxc_guest = False
        self.init_pids = {1}
        self.boot = 0
        self.hz = os.sysconf("SC_CLK_TCK")
        try:
            with (proc / "stat").open() as system_stat:
                self.boot = int(
                    next(
                        line.split()[1]
                        for line in system_stat
                        if line.startswith("btime ")
                    )
                )
        except (StopIteration, *_ERRORS):
            self.partial.add("process start times unavailable")
        try:
            controller = self.proc / str(self.pid)
            self.group = _read(controller / "cgroup").strip()
            # In a private Docker PID namespace, tini/docker-init is PID 1 and
            # the controller or its direct parent is the container entry point.
            # A Docker marker alone would also match --pid=host.
            if docker is None:
                docker = Path("/.dockerenv").exists()
            init = self.proc / "1"
            if not docker:
                if config.get("_lxc_guest") is True and lxc_guest_available():
                    self.container = True
                    self.lxc_guest = True
                return
            if not self.group:
                return
            if self.pid != 1:
                parent = _stat(controller)[0]
                if parent != 1:
                    # Docker's optional --init may be above DUMB's own tini.
                    entry = self.proc / str(parent)
                    if (
                        _stat(entry)[0] != 1
                        or (entry / "exe").readlink().name != "tini"
                    ):
                        return
                    self.init_pids.add(parent)
                if (
                    _read(init / "cgroup").strip() != self.group
                    or (init / "exe").readlink().name not in {"tini", "docker-init"}
                    or not os.path.samefile(init / "ns/mnt", controller / "ns/mnt")
                ):
                    return
            self.container = True
        except _ERRORS:
            # Never widen to all visible PIDs on inspection failure.
            pass

    @property
    def complete(self):
        """A deliberately narrower scope is not a failed sample within it."""
        return not self.partial.difference({_DESCENDANTS_ONLY})

    def _belongs(self, directory):
        if self.lxc_guest:
            # procfs is rooted at the verified guest namespace. Descendant
            # containers have multiple NSpid fields and are not in scope.
            status = _read(directory / "status")
            for line in status.splitlines():
                if line.startswith("NSpid:"):
                    return line.split()[1:] == [directory.name]
            self.partial.add("guest process namespace unavailable")
            return False
        return _read(directory / "cgroup").strip() == self.group

    def _members(self):
        if self.proc == Path("/proc") and os.readlink(self.proc / "self") != str(
            self.pid
        ):
            self.partial.add("unrelated procfs view")
            return
        if self.container:
            for entry in self.proc.iterdir():
                if not entry.name.isdecimal():
                    continue
                try:
                    if len(self.stats) >= MAX_ROWS:
                        self.partial.add("process limit reached")
                        break
                    if self._belongs(entry):
                        self.stats[int(entry.name)] = _stat(entry)
                except FileNotFoundError:
                    continue
                except _ERRORS:
                    self.partial.add("process scope checks denied")
            return

        # Shared PID or ambiguous boundary (including native deployments):
        # follow *only* this controller's children. Do not scan host processes.
        self.partial.add(_DESCENDANTS_ONLY)
        stack = [(self.pid, None)]
        while stack:
            if len(self.stats) >= MAX_ROWS:
                self.partial.add("process limit reached")
                break
            pid, expected = stack.pop()
            if pid in self.stats:
                continue
            directory = self.proc / str(pid)
            try:
                ppid, ticks = _stat(directory)
                if expected is not None and (
                    ppid != expected or ticks < self.stats[expected][1]
                ):
                    continue
                self.stats[pid] = (ppid, ticks)
                for thread in (directory / "task").iterdir():
                    with (thread / "children").open() as children:
                        stack.extend(
                            (int(child), pid) for child in children.read().split()
                        )
            except _ERRORS:
                self.partial.add("incomplete process ancestry")

    def _service(self, pid):
        cursor = pid
        visited = set()
        while cursor in self.stats and cursor not in visited:
            visited.add(cursor)
            if cursor == self.pid:
                if pid == cursor:
                    return "DUMB", "controller"
                break
            if self.container and pid in self.init_pids:
                return ("Linux" if self.lxc_guest else "DUMB"), "init"
            parent, ticks = self.stats[cursor]
            info = self.managed.get(cursor)
            if info:
                started = info.get("start_time")
                obj = info.get("process_obj")
                # The manifest is advisory; old PIDs may have been recycled.
                if (
                    obj is not None
                    and getattr(obj, "returncode", None) is None
                    and getattr(obj, "pid", None) == cursor
                    and (
                        not started
                        or not self.boot
                        or self.boot + ticks / self.hz <= started + 1
                    )
                ):
                    return info.get("name") or "unknown", (
                        "managed" if cursor == pid else "child"
                    )
            if parent not in self.stats or self.stats[parent][1] > ticks:
                break
            cursor = parent
        if self.lxc_guest and cursor != self.pid:
            # Observed inside the LXC, not attributed to a DUMB service.
            return "LXC guest", "guest"
        return "Unrecognized", "unrecognized"

    def _launch_origin(self, pid):
        """Describe visible ancestry, not the actor, authorization or command."""
        cursor = pid
        for _ in range(8):
            parent, ticks = self.stats[cursor]
            if parent == 0:
                if self.container and not self.lxc_guest and self.boot and ticks > 0:
                    return "external_candidate"
                break
            if (
                parent not in self.stats
                or self.stats[parent][1] > ticks
                or not self._current(parent)
            ):
                break
            if parent == self.pid:
                return "controller_child" if cursor == pid else "controller_descendant"
            # Reparenting to init is not evidence of an external launch.
            if parent in self.init_pids or parent in self.managed:
                break
            cursor = parent
        return "unknown"

    def _process(self, pid):
        directory = self.proc / str(pid)
        parent, ticks = self.stats[pid]
        name, ownership = self._service(pid)
        kind, settings = "", {}
        display = name
        if ownership in {"managed", "child"}:
            self.service_names[pid] = name
            kind, settings = self.profiles.get(name, ("", {}))
            display = service_label(name)
        if ownership == "controller":
            kind, settings = "dumb_api_service", self.config.get("dumb", {}).get(
                "api_service", {}
            )
        try:
            uid, gid, capabilities = _identity(directory)
        except _ERRORS:
            uid = gid = capabilities = None
            self.partial.add("identity unavailable")
        try:
            path = (
                self.as_service[str(pid)][0]
                if str(pid) in self.as_service
                else os.readlink(directory / "exe")
            )
        except OSError:
            path = ""
            self.partial.add("some executables unavailable")
        deleted = path.endswith(" (deleted)")
        path = path.removesuffix(" (deleted)")
        exe = label(os.path.basename(path))
        if (
            ownership == "unrecognized"
            and not deleted
            and path
            and security_healthcheck.attributed(self, pid, uid, gid)
        ):
            display, ownership = "DUMB health check", "healthcheck"
        elif (
            ownership == "unrecognized"
            and not deleted
            and storage_worker(self, pid, uid, gid, path)
        ):
            display, ownership = "DUMB storage diagnostic", "diagnostic"
        if ownership == "child" and exe in _HELPERS.get(kind, ()):
            ownership = "helper"
        row = dict(
            key=f"{self.boot}:{pid}:{ticks}",
            pid=pid,
            start_ticks=ticks,
            parent=parent if parent in self.stats else None,
            user=uid,
            group=gid,
            capabilities=capabilities,
            service=display,
            ownership=ownership,
            executable=exe,
            summary=f"{exe} ({ownership}, PID {pid})",
            severity="info",
        )
        if ownership == "healthcheck":
            origin = "Controller-launched" if parent == self.pid else "Packaged Docker"
            row["context"] = (
                f"{origin} health check: interpreter, namespace and script lock matched."
            )
        elif ownership == "diagnostic":
            row["context"] = (
                "Controller storage diagnostic: active worker, identity and process generation matched."
            )
        elif ownership == "unrecognized":
            origin = row["launch_origin"] = self._launch_origin(pid)
            if origin == "controller_child":
                if uid is None or gid is None or not path or deleted:
                    reason = "Controller child: identity or executable unavailable; diagnostic attribution could not be verified."
                else:
                    reason = "Controller child: no verified service or active diagnostic match."
            elif origin == "controller_descendant":
                reason = "Controller descendant: no verified service or task match."
            elif origin == "external_candidate":
                reason = "Parent not visible at the Docker PID boundary. Possible external launch; no operator or task verified."
            elif not parent or parent not in self.stats:
                reason = "Parent not visible. An external launch or maintenance task cannot be verified."
            else:
                reason = (
                    "No verified service or controller task in the observed ancestry."
                )
            row["context"] = reason
        if ownership == "guest":
            # The shared display label isn't an application identity. Keep
            # the boot/PID/start generation on all evidence from this process.
            row["guest_process"] = row["key"]
        if self.boot:
            row["started"] = self.boot + ticks / self.hz
        if path:
            row["image_id"] = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
        if ownership == "managed":
            pinned = settings.get("pinned_version") or (
                settings.get("release_version")
                if settings.get("release_version_enabled")
                else None
            )
            checked = self.config.get("_versions", {}).get(name)
            row["version"] = label(checked or pinned)
            row["source"] = (
                "last update check"
                if checked
                else ("configured target" if pinned else "unknown")
            )
            row["configured_channel"] = (
                "branch"
                if settings.get("branch_enabled")
                else (
                    "release"
                    if settings.get("release_version_enabled")
                    else "pinned" if pinned else "default"
                )
            )
            if path.startswith("/") and not deleted and settings:
                self.executables[name] = path
        if ownership in {"unrecognized", "guest"}:
            _flag(
                row,
                "unknown-process",
                "low",
                "Check the executable and parent against expected jobs or operator shells.",
            )
        if deleted or path.startswith(("/tmp/", "/var/tmp/", "/dev/shm/", "/memfd:")):
            _flag(
                row,
                "unusual-image",
                "medium",
                "Check for an expected application upgrade or temporary build helper.",
            )
        if ownership == "child" and exe in _SHELLS and kind:
            _flag(
                row,
                "service-shell",
                "medium",
                "Check whether this application is configured to run a script.",
            )
        if (
            ownership in {"managed", "child", "helper"}
            and kind
            and kind != "rclone"
            and uid is not None
        ):
            expected = (self.config.get("puid"), self.config.get("pgid"))
            if None not in expected and (uid, gid) != expected:
                _flag(
                    row,
                    "unexpected-identity",
                    "high" if uid == 0 else "medium",
                    "Compare the effective UID/GID with this installation's PUID/PGID.",
                )
            if capabilities and int(capabilities, 16) & (1 << 21):
                _flag(
                    row,
                    "unexpected-capability",
                    "high",
                    "Check why this application has CAP_SYS_ADMIN.",
                )
        return row

    def _service_links(self, request):
        # Docker root normally lacks CAP_SYS_PTRACE. Use the *configured*
        # unprivileged identity in an isolated interpreter, never change the
        # API server's credentials, and don't pass controller environment.
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-S",
                    str(Path(__file__).with_name("security_descriptor_probe.py")),
                ],
                input=json.dumps(request).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={},
                timeout=2,
                check=True,
                user=self.config["puid"],
                group=self.config["pgid"],
                extra_groups=[],
            )
            output, budget = json.loads(proc.stdout)
            if not budget:
                self.partial.add("descriptor limit reached")
            if len(output) != len(request["targets"]):
                self.partial.add("incomplete service inspection")
            return output
        except (OSError, ValueError, subprocess.SubprocessError):
            self.partial.add("service inspection unavailable")
            return {}

    def _inspect_services(self, fds, sensitive):
        uid, gid = self.config.get("puid"), self.config.get("pgid")
        if (
            self.proc != Path("/proc")
            or os.geteuid() != 0
            or any(
                type(value) is not int or value <= 0 or value >= 2**32 - 1
                for value in (uid, gid)
            )
        ):
            return
        targets = {}
        for pid, stamp in self.stats.items():
            path = self.proc / str(pid)
            try:
                if _identity(path)[:2] != (uid, gid):
                    continue
                try:
                    os.readlink(path / "exe")
                except PermissionError:
                    targets[str(pid)] = stamp
            except _ERRORS:
                continue
        if targets:
            allowed = [p for p in sensitive if len(p) <= 4096][:256]
            if len(allowed) != len(sensitive):
                self.partial.add("sensitive target limit reached")
            self.request = dict(targets=targets, fds=fds, sensitive=allowed)
            self.as_service = self._service_links(self.request)

    def _inspect_fds(self, pid, sensitive):
        if str(pid) in self.as_service:
            for number, link in self.as_service[str(pid)][1].items():
                if link in sensitive:
                    self.holders.append((link, pid, None))
                elif link.startswith("socket:[") and link.endswith("]"):
                    self.fds[link[8:-1]].append((pid, number))
            return
        handles = []
        held = []
        try:
            for item in (self.proc / str(pid) / "fd").iterdir():
                if not self.fd_budget:
                    self.partial.add("descriptor limit reached")
                    break
                self.fd_budget -= 1
                try:
                    link = os.readlink(item)
                except FileNotFoundError:
                    continue
                if link.startswith("socket:[") and link.endswith("]"):
                    handles.append((link[8:-1], item))
                elif sensitive and link.removesuffix(" (deleted)") in sensitive:
                    held.append((link.removesuffix(" (deleted)"), item))
        except OSError:
            self.partial.add("file descriptors inaccessible")
        if self._current(pid):
            for inode, item in handles:
                self.fds[inode].append((pid, item))
            for path, item in held:
                self.holders.append((path, pid, item))

    def _current(self, pid):
        try:
            directory = self.proc / str(pid)
            if self.container and not self._belongs(directory):
                return False
            return _stat(directory) == self.stats[pid]
        except _ERRORS:
            return False

    def scan(self, inspect_sockets, sensitive):
        try:
            self._members()
        except _ERRORS:
            self.partial.add("process scope unavailable")
        self._inspect_services(bool(inspect_sockets or sensitive), sensitive)
        for pid in sorted(self.stats):
            row = self._process(pid)
            if inspect_sockets or sensitive:
                self._inspect_fds(pid, sensitive)
            if self._current(pid):
                self.rows[pid] = row
            else:
                if row["ownership"] == "managed":
                    self.executables.pop(self.service_names[pid], None)
                self.partial.add("process changed during sample")
        return list(self.rows.values())

    def files(self, sensitive, *, literal_only=()):
        rows = {}
        for path, pid, item in self.holders:
            if pid not in self.rows or not self._current(pid):
                self.partial.add("descriptor owner unavailable")
                continue
            try:
                if (
                    item is not None
                    and os.readlink(item).removesuffix(" (deleted)") != path
                ):
                    continue
            except FileNotFoundError:
                # The descriptor closed between enumeration and recheck.
                continue
            except OSError:
                self.partial.add("descriptor recheck unavailable")
                continue
            row = self.rows[pid]
            owner, target = sensitive[path]
            if isinstance(owner, tuple):
                owner = row["service"] if row["service"] in owner else owner[0]
            key = f"{row['key']}:{owner}:{target}"
            result = dict(
                key=key,
                service=row["service"],
                pid=pid,
                start_ticks=row["start_ticks"],
                path=target,
                owner=owner,
                summary=f"Open descriptor to {owner} {target}; not evidence of a read",
                severity="info",
            )
            if "guest_process" in row:
                result["guest_process"] = row["guest_process"]
            if (
                row.get("ownership") == "healthcheck"
                and (owner, target) == ("DUMB", "controller settings")
                and path not in literal_only
                and security_healthcheck.expected_settings_handle(self, pid, item, path)
            ):
                result["context"] = (
                    "Packaged health check with a read-only controller settings descriptor."
                )
            elif row["service"] not in {"DUMB", owner}:
                _flag(
                    result,
                    "cross-service-descriptor",
                    "medium",
                    "Review the integration; shared configuration can be intentional.",
                )
            if path in literal_only:
                result["context"] = (
                    "Literal descriptor path only; target mount could not be verified."
                )
            # Multiple descriptors can name the same target. A verified
            # read-only handle must never hide a concurrent writable one.
            if key not in rows or result.get("rule"):
                rows[key] = result
        return list(rows.values())

    def _owned_sockets(self):
        # One pass per protocol, not one namespace scan per process. Only
        # decode endpoints after matching an in-scope descriptor; recheck the
        # descriptor and process generation after the namespace table read.
        for proto in ("tcp", "tcp6", "udp", "udp6"):
            try:
                with (self.proc / "self/net" / proto).open() as table:
                    next(table, None)
                    for index, line in enumerate(table):
                        if index >= 250000:
                            self.partial.add("namespace socket scan truncated")
                            break
                        fields = line.split()
                        owners = self.fds.get(fields[9])
                        if not owners or fields[9] == "0":
                            continue
                        for pid, item in owners:
                            if pid not in self.rows:
                                self.partial.add("socket owner unavailable")
                                continue
                            try:
                                if (
                                    isinstance(item, Path)
                                    and os.readlink(item) != f"socket:[{fields[9]}]"
                                ) or not self._current(pid):
                                    self.partial.add(
                                        "socket ownership changed during sample"
                                    )
                                    continue
                            except OSError:
                                self.partial.add("socket ownership unavailable")
                                continue
                            yield pid, fields[9], proto.upper(), fields[3], _endpoint(
                                fields[1]
                            ), _endpoint(fields[2])
            except FileNotFoundError:
                if not proto.endswith("6"):
                    self.partial.add("socket table unavailable")
            except _ERRORS:
                self.partial.add("incomplete socket table")

    def _listener_owners(self, sockets, verified):
        """Verify the live launch and image, not a service label or port alone."""
        owners = {}
        children = {}
        socket_pids = {record[0] for record in sockets}
        listener_pids = {record[0] for record in sockets if record[3] == "0A"}
        # A child may be alive before its first connection. Verify its actual
        # executable and parent, but never infer that it used a particular port.
        # If this optional child exits, no observed socket loses its owner.
        candidates = socket_pids.union(
            pid
            for pid, item in self.rows.items()
            if item.get("ownership") == "child"
            and item.get("executable") == "ffprobe"
            and item.get("parent") in listener_pids
        )
        for pid in candidates:
            row = self.rows[pid]
            name = self.service_names.get(pid)
            kind, app = self.profiles.get(name, ("", {}))
            if (
                kind not in {"silo", "traefik", "infinidysk", "sabnzbd"}
                or app.get("enabled") is not True
            ):
                continue
            if (
                row["ownership"] == "child"
                and kind == "infinidysk"
                and row["executable"] == "ffprobe"
            ):
                expected = {"/usr/bin/ffprobe", "/usr/lib/jellyfin-ffmpeg/ffprobe"}
            elif row["ownership"] == "managed":
                manifest = self.managed.get(pid, {})
                if (
                    manifest.get("managed_service") is not True
                    or not manifest.get("start_time")
                    or not self.boot
                    or row["parent"] != self.pid
                    or self._service(pid) != (name, "managed")
                ):
                    continue
                if kind == "infinidysk":
                    if str(app.get("runtime_generation")) != "2":
                        continue
                    expected = {
                        os.path.join(
                            app.get("v2_runtime_dir") or "/opt/infinidysk-v2",
                            "infinidysk",
                        )
                    }
                elif kind == "sabnzbd":
                    # The managed installer copies this interpreter into its
                    # dedicated venv. A generic Python process is not evidence.
                    runtime = app.get("runtime_dir") or "/opt/sabnzbd"
                    if (
                        not isinstance(runtime, str)
                        or not runtime.startswith("/")
                        or ".." in Path(runtime).parts
                    ):
                        continue
                    expected = {os.path.join(runtime, ".venv/bin/python")}
                elif kind == "silo":
                    expected = {
                        os.path.join(app.get("runtime_dir") or "/opt/silo", "silo")
                    }
                else:
                    expected = {"/traefik/traefik"}
            else:
                continue
            if (
                row["user"] is None
                or row["group"] is None
                or row.get("rule")
                or (row["user"], row["group"])
                != (self.config.get("puid"), self.config.get("pgid"))
            ):
                continue
            try:
                image = (
                    verified[str(pid)][0]
                    if str(pid) in self.as_service
                    else os.readlink(self.proc / str(pid) / "exe")
                )
                if (
                    not self._current(pid)
                    or row.get("image_id")
                    != hashlib.sha256(os.fsencode(image)).hexdigest()[:16]
                ):
                    if pid in socket_pids:
                        self.partial.add("listener identity changed during sample")
                    continue
                if image not in expected and not (
                    kind == "traefik"
                    and managed_image_matches(
                        self.config, kind, app, Path("/traefik/traefik"), image
                    )
                ):
                    continue
            except _ERRORS:
                if pid in socket_pids:
                    self.partial.add("listener image unavailable")
                continue
            if row["ownership"] == "managed":
                owners[pid] = kind
            else:
                children[pid] = row["parent"]
        return owners, {
            pid: parent
            for pid, parent in children.items()
            if owners.get(parent) == "infinidysk"
        }

    def network(self, listeners_only=False):
        sockets = list(islice(self._owned_sockets(), MAX_FDS + 1)) if self.fds else []
        if len(sockets) > MAX_FDS:
            self.partial.add("socket limit reached")
            sockets.pop()
        verified = {}
        if self.request and self.as_service and sockets:
            # Re-sample only after the shared table has been read. A stale
            # descriptor or recycled inode must never publish a foreign peer.
            verified = self._service_links(self.request)
            links = {pid: set(values[1].values()) for pid, values in verified.items()}
            before = len(sockets)
            sockets = [
                record
                for record in sockets
                if str(record[0]) not in self.as_service
                or f"socket:[{record[1]}]" in links.get(str(record[0]), ())
            ]
            if len(sockets) != before:
                self.partial.add("socket ownership changed during sample")
        owners, children = self._listener_owners(sockets, verified)
        # A competing client or listener may be among the lost sockets.
        # Preserve the finding if attribution cannot exclude that ambiguity.
        probes, unpaired = (
            probe_listeners(sockets, children)
            if "infinidysk" in owners.values()
            and self.complete
            and len(sockets) <= MAX_ROWS
            else ({}, set())
        )
        listeners = {
            (pid, proto, local)
            for pid, _, proto, state, local, _ in sockets
            if state == "0A"
        }
        pairs = {
            (proto, local, remote)
            for _, _, proto, _, local, remote in sockets
            if remote[1]
        }
        results = {}
        probe_parents = set(children.values())
        resolver_configured = None
        for pid, inode, proto, status, local, remote in sockets:
            process = self.rows[pid]
            service = process["service"]
            kind, settings = self.profiles.get(self.service_names.get(pid), ("", {}))
            if process["ownership"] == "controller":
                kind, settings = "dumb_api_service", self.config.get("dumb", {}).get(
                    "api_service", {}
                )
            tcp = proto.startswith("TCP")
            bind = (tcp and status == "0A") or (not tcp and not remote[1])
            if listeners_only and not bind:
                continue
            scope, direction, confidence = "unknown", "unknown", "unknown"
            endpoint, port = local if bind else remote
            if bind:
                direction = "listener" if tcp else "bound"
                confidence = "observed"
            elif remote[1]:
                scope = (
                    ("guest" if self.lxc_guest else "installation")
                    if (proto, remote, local) in pairs
                    else _scope(endpoint)
                )
                if tcp:
                    wildcard = "::" if proto.endswith("6") else "0.0.0.0"
                    if (
                        status in {"03", "0C"}
                        or (pid, proto, local) in listeners
                        or (pid, proto, (wildcard, local[1])) in listeners
                    ):
                        direction, confidence = "inbound", "inferred"
                    elif status == "02" or remote[1] < 1024 <= local[1]:
                        direction, confidence = "outbound", "inferred"
            state = (
                _TCP.get(status, "UNKNOWN") if tcp else ("BOUND" if bind else "PEER")
            )
            key = f"{process['key']}:{proto}:{inode}"
            row = dict(
                key=key,
                service=service,
                pid=pid,
                user=process["user"],
                start_ticks=process["start_ticks"],
                protocol=proto,
                endpoint=endpoint,
                port=port,
                local_address=local[0],
                local_port=local[1],
                state=state,
                scope=scope,
                direction=direction,
                confidence=confidence,
                summary=f"{proto} {state} {endpoint} port {port}",
                severity="info",
            )
            # _owned_sockets rechecks descriptor and generation. A partial
            # inventory can still provide positive evidence for this handle.
            # Keep this independent of launch age: aging alone must not
            # produce a socket transition or prevent later compaction.
            if tcp and len(self.fds[inode]) == 1:
                row["verified_socket"] = True
            if "guest_process" in process:
                row["guest_process"] = process["guest_process"]
            if "launch_origin" in process:
                row["launch_origin"] = process["launch_origin"]
            # Retention may only group routine records with affirmative
            # managed process evidence. Older rows never gain this marker.
            if process["ownership"] == "managed" and not process.get("rule"):
                row["managed_socket"] = True
                if (
                    status == "01"
                    and security_dns.resolver_peer(row)
                    and self.container
                    and not self.lxc_guest
                    and self.complete
                    and len(sockets) <= MAX_ROWS
                    and len(self.fds[inode]) == 1
                    and self.boot
                    and process["parent"] == self.pid
                    and settings.get("enabled") is True
                    and self.managed.get(pid, {}).get("managed_service") is True
                    and self.managed[pid].get("start_time")
                    and self._service(pid) == (self.service_names.get(pid), "managed")
                ):
                    if resolver_configured is None:
                        resolver_configured = security_dns.configured()
                    if resolver_configured:
                        row["dns_resolver_socket"] = True
            owner = owners.get(pid)
            if owner == "infinidysk":
                row["infinidysk_native"] = True
            elif owner == "sabnzbd":
                row["sabnzbd_native"] = True
            if direction == "listener":
                ports = _ports(settings)
                api = owner == "traefik" and port == traefik_api_port(settings)
                if api:
                    row["context"] = "Configured Traefik administrative API listener"
                elif owner == "silo":
                    if context := silo_compatibility(settings).get(port):
                        row["context"] = context
                elif owner == "infinidysk" and port not in ports:
                    row.update(image_id=process["image_id"], group=process["group"])
                    if (pid, inode) in probes:
                        row["context"] = probes[pid, inode]
                        row["ffprobe_match"] = "same_sample"
                    elif (pid, inode) in unpaired:
                        row["listener_unpaired"] = True
                        row["listener_context"] = (
                            "probe_active" if pid in probe_parents else "unpaired"
                        )
                    elif (
                        not self.complete and ipaddress.ip_address(endpoint).is_loopback
                    ):
                        row["listener_context"] = "partial"
                if process["ownership"] in {
                    "unrecognized",
                    "guest",
                    "healthcheck",
                    "diagnostic",
                } or (
                    not row.get("context")
                    and port not in ports
                    and (
                        kind in {"silo", "traefik", "infinidysk"}
                        or (ports and kind != "plex")
                    )
                ):
                    _flag(
                        row,
                        "unexpected-listener",
                        "medium",
                        "Compare with the service's configured ports and optional listeners.",
                    )
                if (
                    api or kind in {"postgres", "dumb_api_service", "pgadmin"}
                ) and not ipaddress.ip_address(endpoint).is_loopback:
                    _flag(
                        row,
                        "administrative-bind",
                        "high",
                        "Review interface binding, network mode and firewall. Prefer loopback where possible. This does not prove Internet exposure.",
                    )
            elif scope == "public" and process["ownership"] in {
                "unrecognized",
                "guest",
                "healthcheck",
                "diagnostic",
            }:
                _flag(
                    row,
                    "unknown-public-peer",
                    "high" if process["user"] == 0 else "medium",
                    "Verify why an unrecognized process has this public peer.",
                )
            results[key] = row
        if (
            not listeners_only
            and self.complete
            and self.container
            and not self.lxc_guest
            and self.boot
            and len(sockets) <= MAX_ROWS
        ):
            security_local.mark_local_peers(self, results.values(), _ports)
        return list(results.values())
