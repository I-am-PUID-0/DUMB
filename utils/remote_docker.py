"""Opt-in Docker provider: python -m utils.remote_docker DIRECTORY.

Use a dedicated, trusted agent host. Docker daemon access there is privileged.
Never mount the daemon socket in DUMB. Server-owned manifests describe only
one service; existing, externally managed Compose projects remain external.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import secrets
import selectors
import signal
import subprocess
import time

from utils.agent_protocol import (
    DIGEST,
    NAME,
    AgentError,
    check_version,
    decode,
    encode,
    load,
    matches,
    require,
)
from utils.remote_agent import main

_DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/-]{0,200}@sha256:[0-9a-f]{64}")
_USER = re.compile(r"[1-9][0-9]{0,8}:[1-9][0-9]{0,8}")
_CONTAINER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")
_FORMAT = """{
"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Config.Image}},
"state":{{json .State.Status}},"started":{{json .State.StartedAt}},
"health":{{with index .State "Health"}}{{json .Status}}{{else}}"unknown"{{end}},
"project":{{with index .Config "Labels"}}{{json (index . "com.docker.compose.project")}}{{else}}""{{end}},
"service":{{with index .Config "Labels"}}{{json (index . "com.docker.compose.service")}}{{else}}""{{end}},
"release":{{with index .Config "Labels"}}{{json (index . "io.dumb.agent.release")}}{{else}}""{{end}},
"operation":{{with index .Config "Labels"}}{{json (index . "io.dumb.agent.operation")}}{{else}}""{{end}}
}"""


def _run(*args, manifest=None, logs=False, timeout=4):
    """Bound stdout and wall time, never expose Docker errors or inherit contexts."""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        [*_DOCKER, *args],
        stdin=subprocess.PIPE if manifest else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if logs else subprocess.DEVNULL,
        cwd="/",
        env={
            "HOME": "/nonexistent",
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            "COMPOSE_DISABLE_ENV_FILE": "1",
        },
        start_new_session=True,
    ) as process:
        data = bytearray()
        try:
            if manifest:
                # Only the bounded, internally generated single-service document.
                require(len(manifest) <= 4096)
                process.stdin.write(manifest)
                process.stdin.close()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError
                    chunk = os.read(process.stdout.fileno(), 16384)
                    if not chunk:
                        break
                    data.extend(chunk)
                    require(len(data) <= 65536, "unavailable")
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            require(code == 0, "unavailable")
            return bytes(data)
        except BaseException:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            raise


def _digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def _release(value):
    require(
        isinstance(value, dict)
        and not (
            set(value)
            - {
                "image",
                "user",
                "restart",
                "network",
                "config_volume",
                "media_volume",
                "cache_name",
                "port",
                "target_port",
            }
        )
    )
    require(matches(_IMAGE, value.get("image")) and matches(_USER, value.get("user")))
    require(value.get("restart", "no") in ("no", "unless-stopped"))
    require(value.get("network", "none") in ("none", "bridge"))
    for name in ("config_volume", "media_volume", "cache_name"):
        require(name not in value or matches(NAME, value[name]))
    if "port" in value or "target_port" in value:
        require(
            value.get("network") == "bridge"
            and all(
                type(value.get(key)) is int and 1024 <= value[key] <= 65535
                for key in ("port", "target_port")
            )
        )


def _configuration(raw):
    config = decode(raw)
    check_version(config)
    require(
        set(config) in ({"version", "container"}, {"version", "container", "compose"})
    )
    require(matches(_CONTAINER, config["container"]))
    if "compose" in config:
        spec = config["compose"]
        require(
            isinstance(spec, dict)
            and set(spec)
            in (
                {"project", "service"},
                {"project", "service", "current"},
                {"project", "service", "current", "previous"},
            )
        )
        require(matches(NAME, spec["project"]) and matches(NAME, spec["service"]))
        for key in ("current", "previous"):
            if key in spec:
                _release(spec[key])
        require("previous" not in spec or spec["previous"] != spec["current"])
    return config


def _status(actual, adopted, compose):
    return {
        "state": actual["state"] if actual else "missing",
        "health": actual["health"] if actual else "unknown",
        "adopted": adopted,
        "compose": bool(compose),
    }


def _logs(container):
    # Do not forward log messages, paths or arbitrary container output.
    lines = _run("logs", "--tail", "101", container, logs=True).splitlines()
    sample = lines[-100:]
    return {
        "lines": len(sample),
        "errors": sum(
            bool(re.search(rb"\b(error|fatal|critical)\b", line, re.I))
            for line in sample
        ),
        "warnings": sum(
            bool(re.search(rb"\bwarn(?:ing)?\b", line, re.I)) for line in sample
        ),
        "truncated": len(lines) > 100,
    }


def _metrics(container):
    raw = _run("stats", "--no-stream", "--format", "{{json .}}", container, timeout=7)
    row = decode(raw)
    match = re.fullmatch(
        r"([0-9.]+)([KMGT]?i?B)", row["MemUsage"].partition("/")[0].strip()
    )
    require(match and row["CPUPerc"].endswith("%"), "unavailable")
    factor = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
    return {
        "memory_bytes": int(float(match[1]) * factor[match[2]]),
        "cpu_percent": float(row["CPUPerc"][:-1]),
    }


class DockerProvider:
    """Only agent-local configuration may name a container or compose project."""

    def __init__(self, directory, grant):
        self.directory = directory
        self.grant = grant
        require(matches(NAME, grant["id"]))
        self.policy = "docker-" + grant["id"] + ".json"
        self.state = "adopted-" + grant["id"] + ".json"
        raw, self.stamp = load(directory, self.policy, 4096)
        self.config = _configuration(raw)
        self.approved = self._authority()
        require(self.approved[0][1] == hashlib.sha256(raw).hexdigest(), "conflict")
        self.name = self.config["container"]
        self.compose = self.config.get("compose", {})
        self.owner = _digest(
            [
                grant["id"],
                self.name,
                self.compose.get("project"),
                self.compose.get("service"),
            ]
        )

    def _authority(self):
        # A controller pin, target or rollback grant may be revoked during a
        # slow engine inspection. Never use an old approval after a file change.
        return [
            (stamp, hashlib.sha256(raw).hexdigest())
            for raw, stamp in (
                load(self.directory, name, limit)
                for name, limit in (
                    (self.policy, 4096),
                    ("peer.json", 2048),
                    ("grants.json", 16384),
                )
            )
        ]

    def _current(self):
        ids = (
            _run(
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"name=^/{self.name}$",
            )
            .decode("ascii")
            .splitlines()
        )
        if not ids:
            return None
        require(len(ids) == 1 and matches(DIGEST, ids[0]), "conflict")
        item = decode(_run("container", "inspect", "--format", _FORMAT, ids[0]))
        require(item["id"] == ids[0] and item["name"] == "/" + self.name, "conflict")
        require(
            (item["project"] or "") == self.compose.get("project", "")
            and (item["service"] or "") == self.compose.get("service", ""),
            "conflict",
        )
        return item

    def _adoption(self):
        try:
            raw, _ = load(self.directory, self.state, 2048)
        except FileNotFoundError:
            return None
        record = decode(raw)
        check_version(record)
        require(
            set(record) == {"version", "owner", "id", "release"}
            and record["owner"] == self.owner
            and matches(DIGEST, record["id"])
            and (record["release"] is None or matches(DIGEST, record["release"])),
            "conflict",
        )
        return record

    def _save(self, actual, release):
        state = {
            "version": 1,
            "owner": self.owner,
            "id": actual["id"],
            "release": release,
        }
        name = ".adopt-" + secrets.token_hex(16)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=self.directory,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, 0o600)
                stream.write(encode(state))
                stream.flush()
                os.fsync(fd)
            os.replace(
                name, self.state, src_dir_fd=self.directory, dst_dir_fd=self.directory
            )
        except BaseException:
            try:
                os.unlink(name, dir_fd=self.directory)
            except OSError:
                pass
            raise
        os.fsync(self.directory)

    def _project(self, actual):
        ids = (
            _run(
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                "label=com.docker.compose.project=" + self.compose["project"],
            )
            .decode("ascii")
            .splitlines()
        )
        require(ids == ([actual["id"]] if actual else []), "conflict")

    def snapshot(self, action):
        require(action in self.grant["actions"], "unauthorized")
        require(load(self.directory, self.policy, 4096)[1] == self.stamp, "conflict")
        os.fsync(self.directory)
        actual, adoption = self._current(), self._adoption()
        if adoption:
            require(actual and actual["id"] == adoption["id"], "conflict")
        if action == "deploy":
            require(
                not actual and not adoption and "current" in self.compose, "conflict"
            )
            self._project(None)
        elif action == "adopt":
            # Adopting existing services never hands deploy/update authority to us.
            require(
                actual and not adoption and "current" not in self.compose, "conflict"
            )
        elif action != "status":
            require(actual and adoption, "conflict")
            if action in ("update", "rollback"):
                require(
                    "previous" in self.compose
                    and adoption["release"]
                    and actual["release"] == adoption["release"],
                    "conflict",
                )
                source = self.compose["previous" if action == "update" else "current"]
                require(
                    _digest(source) == adoption["release"]
                    and actual["image"] == source["image"],
                    "conflict",
                )
                self._project(actual)
            elif action in ("start", "stop", "restart"):
                require(
                    actual["state"]
                    in (("exited", "created") if action == "start" else ("running",)),
                    "conflict",
                )
        require(self.approved == self._authority(), "conflict")
        return [self.approved, actual, adoption]

    def _up(self, release, operation):
        service = {
            "container_name": self.name,
            "image": release["image"],
            "user": release["user"],
            "network_mode": release.get("network", "none"),
            "restart": release.get("restart", "no"),
            "pids_limit": 256,
            "cap_drop": ["ALL"],
            "read_only": True,
            "security_opt": ["no-new-privileges:true"],
            "tmpfs": [
                "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
                "/run:rw,nosuid,nodev,size=16m,mode=1777",
            ],
            "labels": {
                "io.dumb.agent.operation": operation,
                "io.dumb.agent.release": _digest(release),
            },
        }
        if "cache_name" in release:
            service["tmpfs"].append(
                "/var/cache/"
                + release["cache_name"]
                + ":rw,nosuid,nodev,size=16m,mode=1777"
            )
        document = {"services": {self.compose["service"]: service}}
        if "port" in release:
            service["ports"] = [
                {
                    "target": release["target_port"],
                    "published": str(release["port"]),
                    "host_ip": "127.0.0.1",
                }
            ]
        for name in ("config", "media"):
            if name + "_volume" in release:
                document.setdefault("volumes", {})[name] = {
                    "external": True,
                    "name": release[name + "_volume"],
                }
                service.setdefault("volumes", []).append(
                    {
                        "type": "volume",
                        "source": name,
                        "target": "/" + name,
                        "read_only": name == "media",
                        "volume": {"nocopy": True},
                    }
                )
        _run(
            "compose",
            "--project-name",
            self.compose["project"],
            "--env-file",
            "/dev/null",
            "-f",
            "-",
            "up",
            "--detach",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--wait",
            "--wait-timeout",
            "15",
            self.compose["service"],
            manifest=encode(document),
            timeout=25,
        )

    def _observe_release(self, release, operation):
        result = self._current()
        require(
            result
            and result["operation"] == operation
            and result["release"] == _digest(release)
            and result["image"] == release["image"]
            and result["state"] == "running"
            and result["health"] in ("healthy", "unknown"),
            "uncertain",
        )
        self._project(result)
        return result

    def _compose(self, action, old, authority):
        desired = self.compose["previous" if action == "rollback" else "current"]
        operation = secrets.token_hex(16)
        outcome = "applied"
        try:
            self._up(desired, operation)
            actual = self._observe_release(desired, operation)
        except AgentError:
            # Only restore over a positively identified replacement from this
            # exact operation. A timeout or competing owner requires inspection.
            if action != "update" or "rollback" not in self.grant["actions"]:
                raise AgentError("uncertain") from None
            replacement = self._current()
            require(
                replacement
                and replacement["operation"] == operation
                and replacement["id"] != old["id"]
                and replacement["release"] == _digest(desired),
                "uncertain",
            )
            self._project(replacement)
            require(self._authority() == authority, "uncertain")
            desired = self.compose["previous"]
            operation = secrets.token_hex(16)
            self._up(desired, operation)
            actual = self._observe_release(desired, operation)
            outcome = "rolled_back"
        self._save(actual, _digest(desired))
        return {**_status(actual, True, self.compose), "outcome": outcome}

    def execute(self, action, snapshot):
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = self.snapshot(action)
        _, actual, adoption = current
        if action == "status":
            return _status(actual, adoption is not None, self.compose)
        if action == "metrics":
            return _metrics(actual["id"])
        if action == "logs":
            return _logs(actual["id"])
        require(snapshot == current, "conflict")
        require(self._authority() == current[0], "conflict")
        try:
            return self._mutate(action, actual, adoption, current[0])
        except Exception:
            pass
        # Once a mutation was submitted, a mismatched or inaccessible readback
        # is not a precondition failure; do not tell the caller it is safe to retry.
        raise AgentError("uncertain")

    def _mutate(self, action, actual, adoption, authority):
        if action == "adopt":
            self._save(actual, None)
        elif action in ("start", "stop", "restart"):
            _run("container", action, actual["id"], timeout=25)
            actual = self._current()
            expected = "exited" if action == "stop" else "running"
            require(
                actual
                and actual["id"] == adoption["id"]
                and actual["state"] == expected,
                "uncertain",
            )
        elif action in ("deploy", "update", "rollback"):
            return self._compose(action, actual, authority)
        else:
            raise AgentError("unauthorized")
        return {**_status(actual, True, self.compose), "outcome": "applied"}


if __name__ == "__main__":
    main(docker=DockerProvider)
