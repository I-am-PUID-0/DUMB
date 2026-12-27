"""Opt-in Docker provider: python -m utils.remote_docker DIRECTORY.

Use a dedicated, trusted agent host. Docker daemon access there is privileged.
Never mount the daemon socket in DUMB. Server-owned manifests describe only
one service; existing, externally managed Compose projects remain external.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import threading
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
    private_directory,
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


def _lease(directory):
    # A timed-out CLI may still own an operation. A separate inherited
    # lock fences Docker work without blocking host or storage requests.
    fd = os.open(
        "docker-worker.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        0o600,
        dir_fd=directory,
    )
    try:
        info = os.fstat(fd)
        require(
            info.st_mode == stat.S_IFREG | 0o600
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1,
            "unauthorized",
        )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _reap(process, lease):
    process.wait()
    if lease is not None:
        # Compose can have descendants even after the process leader exits.
        # This wait is off the request path, with one retained lease per host.
        while True:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.25)
        os.close(lease)


def _run(*args, directory=None, manifest=None, logs=False, timeout=4):
    """Bound stdout and wall time, never expose Docker errors or inherit contexts."""
    deadline = time.monotonic() + timeout
    lease = _lease(directory) if directory is not None else None
    process = None
    try:
        process = subprocess.Popen(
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
            pass_fds=(lease,) if lease is not None else (),
        )
        data = bytearray()
        if manifest:
            require(len(manifest) <= 4096)
            os.set_blocking(process.stdin.fileno(), False)
            require(
                os.write(process.stdin.fileno(), manifest) == len(manifest),
                "unavailable",
            )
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
    finally:
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            process.stdout.close()
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    threading.Thread(
                        target=_reap, args=(process, lease), daemon=True
                    ).start()
                    lease = None
        if lease is not None:
            os.close(lease)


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


def _logs(container, directory):
    # Do not forward log messages, paths or arbitrary container output.
    lines = _run(
        "logs", "--tail", "101", container, logs=True, directory=directory
    ).splitlines()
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


def _metrics(container, directory):
    raw = _run(
        "stats",
        "--no-stream",
        "--format",
        "{{json .}}",
        container,
        timeout=7,
        directory=directory,
    )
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

    def __init__(self, directory, grant, *, recovery=False):
        self.recovery = recovery
        self.directory = directory
        self.grant = grant
        require(matches(NAME, grant["id"]))
        self.policy = "docker-" + grant["id"] + ".json"
        self.state = "adopted-" + grant["id"] + ".json"
        self.pending = "pending-" + grant["id"] + ".json"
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
        files = [(self.policy, 4096)]
        if not self.recovery:
            files.extend([("peer.json", 2048), ("grants.json", 16384)])
        return [
            (stamp, hashlib.sha256(raw).hexdigest())
            for raw, stamp in (
                load(self.directory, name, limit) for name, limit in files
            )
        ]

    def _command(self, *args, **kwargs):
        return _run(*args, directory=self.directory, **kwargs)

    def _current(self):
        ids = (
            self._command(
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
        item = decode(
            self._command("container", "inspect", "--format", _FORMAT, ids[0])
        )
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

    def _record(self, actual, release):
        return {
            "version": 1,
            "owner": self.owner,
            "id": actual["id"],
            "release": release,
        }

    def _save(self, actual, release):
        self._write(self.state, self._record(actual, release))

    def _write(self, destination, state):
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
                name, destination, src_dir_fd=self.directory, dst_dir_fd=self.directory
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
            self._command(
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
        require(not self.recovery and action in self.grant["actions"], "unauthorized")
        try:
            os.stat(self.pending, dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise AgentError("conflict")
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
        self._command(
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

    @staticmethod
    def _failed_replacement(candidate, operation, old_id, release):
        return (
            candidate
            and candidate["operation"] == operation
            and candidate["id"] != old_id
            and candidate["release"] == _digest(release)
            and candidate["image"] == release["image"]
            and (
                candidate["state"] in ("exited", "dead")
                or candidate["health"] == "unhealthy"
            )
        )

    def _stage(self, action, release, prior, *, failed=None):
        # The authenticated host can recover a completed replacement even if
        # the agent dies before receiving or persisting the new Docker ID.
        intent = {
            "version": 1,
            "action": action,
            "owner": self.owner,
            "policy": _digest(self.config),
            "operation": secrets.token_hex(16),
            "release": _digest(release),
            "prior": prior,
            "observed_id": None,
            "failed_operation": failed["operation"] if failed else None,
            "failed_id": failed["id"] if failed else None,
        }
        self._write(self.pending, intent)
        require(self.approved == self._authority(), "uncertain")
        return intent

    def _compose(self, action, old, authority, adoption):
        desired = self.compose["previous" if action == "rollback" else "current"]
        intent = self._stage(action, desired, adoption)
        operation = intent["operation"]
        outcome = "applied"
        try:
            self._up(desired, operation)
        except AgentError:
            # Only restore over a positively identified replacement from this
            # exact operation. A timeout or competing owner requires inspection.
            if (
                action != "update"
                or self.grant.get("allow_rollback") is not True
                or "rollback" not in self.grant["actions"]
            ):
                raise AgentError("uncertain") from None
            replacement = self._current()
            require(
                self._failed_replacement(replacement, operation, old["id"], desired),
                "uncertain",
            )
            self._project(replacement)
            require(self._authority() == authority, "uncertain")
            desired = self.compose["previous"]
            intent = self._stage("rollback", desired, adoption, failed=replacement)
            operation = intent["operation"]
            self._up(desired, operation)
            outcome = "rolled_back"
        # An inconclusive read after a successful up is never rollback authority.
        actual = self._observe_release(desired, operation)
        require(not old or actual["id"] != old["id"], "uncertain")
        require(self._authority() == authority, "uncertain")
        intent["observed_id"] = actual["id"]
        self._write(self.pending, intent)
        self._save(actual, _digest(desired))
        os.unlink(self.pending, dir_fd=self.directory)
        os.fsync(self.directory)
        return {**_status(actual, True, self.compose), "outcome": outcome}

    def execute(self, action, snapshot):
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = self.snapshot(action)
        _, actual, adoption = current
        if action == "status":
            return _status(actual, adoption is not None, self.compose)
        if action in ("metrics", "logs"):
            observe = _metrics if action == "metrics" else _logs
            evidence = observe(actual["id"], self.directory)
            require(self.snapshot(action) == current, "conflict")
            return evidence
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
            self._command("container", action, actual["id"], timeout=25)
            actual = self._current()
            expected = "exited" if action == "stop" else "running"
            require(
                actual
                and actual["id"] == adoption["id"]
                and actual["state"] == expected,
                "uncertain",
            )
        elif action in ("deploy", "update", "rollback"):
            return self._compose(action, actual, authority, adoption)
        else:
            raise AgentError("unauthorized")
        return {**_status(actual, True, self.compose), "outcome": "applied"}

    def reconcile(self, expected_id, expected_operation, *, retain_failed_update=False):
        """Local operator action only. Never issue a Docker mutation."""
        require(
            self.recovery
            and type(retain_failed_update) is bool
            and (expected_id == "absent" or matches(DIGEST, expected_id))
            and matches(_NONCE, expected_operation),
            "invalid",
        )
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fsync(self.directory)
        original = load(self.directory, self.pending, 4096)
        intent = decode(original[0])
        check_version(intent)
        # Older receipts did not bind the failed replacement ID. They can
        # still prove a completed restore or absence, never the failed handoff.
        intent.setdefault("failed_id", None)
        failed_id = intent["failed_id"]
        require(
            set(intent)
            == {
                "version",
                "action",
                "owner",
                "policy",
                "operation",
                "release",
                "prior",
                "observed_id",
                "failed_operation",
                "failed_id",
            }
            and intent["action"] in ("deploy", "update", "rollback")
            and intent["owner"] == self.owner
            and intent["policy"] == _digest(self.config)
            and intent["operation"] == expected_operation
            and (
                intent["observed_id"] is None or matches(DIGEST, intent["observed_id"])
            )
            and (
                (intent["failed_operation"] is None and failed_id is None)
                or (
                    intent["action"] == "rollback"
                    and matches(_NONCE, intent["failed_operation"])
                    and intent["failed_operation"] != expected_operation
                    and (failed_id is None or matches(DIGEST, failed_id))
                )
            ),
            "conflict",
        )
        desired = self.compose.get(
            "previous" if intent["action"] == "rollback" else "current"
        )
        require(desired and _digest(desired) == intent["release"], "conflict")
        prior = intent["prior"]
        if intent["action"] == "deploy":
            require(prior is None, "conflict")
        else:
            check_version(prior)
            require(matches(DIGEST, prior.get("id")), "conflict")
            source = self.compose.get(
                "previous"
                if intent["action"] == "update" or intent["failed_operation"]
                else "current"
            )
            require(
                source
                and prior == self._record(prior, _digest(source))
                and prior["id"] != intent["observed_id"]
                and prior["id"] != failed_id,
                "conflict",
            )

        current = self._adoption()
        candidate = self._current()
        self._project(candidate)
        require((candidate["id"] if candidate else "absent") == expected_id, "conflict")
        adopted_release = intent["release"]
        if failed_id and (retain_failed_update or intent["observed_id"] == failed_id):
            adopted_release = _digest(self.compose["current"])
        if retain_failed_update:
            # A failed update is not a successful restore. A matching image
            # or a container name is insufficient: require both recorded IDs.
            require(
                failed_id == expected_id
                and intent["observed_id"] in (None, failed_id)
                and self._failed_replacement(
                    candidate,
                    intent["failed_operation"],
                    prior["id"],
                    self.compose["current"],
                )
                and current in (prior, self._record(candidate, adopted_release)),
                "conflict",
            )
            outcome = "failed_update_retained"
        elif candidate is None:
            # A previous interrupted absent reconciliation may already have
            # retired the old link. Never erase an unrelated adoption.
            require(
                current is None
                or current == prior
                or (
                    intent["observed_id"] is not None
                    and current
                    == self._record({"id": intent["observed_id"]}, adopted_release)
                ),
                "conflict",
            )
            outcome = "confirmed_absent"
        elif prior and candidate["id"] == prior["id"]:
            require(
                current == prior
                and candidate["release"] == prior["release"]
                and candidate["image"] == source["image"]
                and intent["observed_id"] is None,
                "conflict",
            )
            outcome = "original_retained"
        else:
            require(
                expected_id != failed_id
                and intent["observed_id"] in (None, expected_id)
                and current in (prior, self._record(candidate, intent["release"])),
                "conflict",
            )
            require(
                self._observe_release(desired, expected_operation) == candidate,
                "conflict",
            )
            outcome = "verified_release"

        archive = "reconciled-" + self.grant["id"] + "-" + expected_operation + ".json"
        try:
            os.stat(archive, dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise AgentError("conflict")
        require(self._current() == candidate, "conflict")
        self._project(candidate)
        lease = _lease(self.directory)
        try:
            require(
                self.approved == self._authority()
                and self._adoption() == current
                and original == load(self.directory, self.pending, 4096),
                "conflict",
            )
            if outcome in ("verified_release", "failed_update_retained"):
                if intent["observed_id"] is None:
                    # A second interruption after adoption must leave proof
                    # of the exact saved identity, including for later absence.
                    intent["observed_id"] = candidate["id"]
                    self._write(self.pending, intent)
                    require(
                        self.approved == self._authority()
                        and self._adoption() == current
                        and load(self.directory, self.pending, 4096)[0]
                        == encode(intent),
                        "conflict",
                    )
                self._save(candidate, adopted_release)
            elif outcome == "confirmed_absent" and current is not None:
                os.unlink(self.state, dir_fd=self.directory)
                os.fsync(self.directory)
            os.rename(
                self.pending,
                archive,
                src_dir_fd=self.directory,
                dst_dir_fd=self.directory,
            )
            os.fsync(self.directory)
        finally:
            os.close(lease)
        return outcome


_NONCE = re.compile(r"[0-9a-f]{32}")


def reconcile(
    root, target, expected_id, expected_operation, *, retain_failed_update=False
):
    """Metadata-only reconciliation with the listener stopped; no remote route."""
    with private_directory(root) as directory:
        provider = DockerProvider(
            directory, {"id": target, "actions": []}, recovery=True
        )
        return provider.reconcile(
            expected_id, expected_operation, retain_failed_update=retain_failed_update
        )


def _recover_cli():
    parser = argparse.ArgumentParser(
        description="Verify one pending Docker operation with the agent stopped.",
        allow_abbrev=False,
    )
    parser.add_argument("directory")
    parser.add_argument("--reconcile", required=True)
    parser.add_argument("--expect-id", required=True)
    parser.add_argument("--expect-operation", required=True)
    parser.add_argument(
        "--retain-failed-update",
        action="store_true",
        help="Record a verified failed update for a separate rollback review. Never submit a deployment.",
    )
    options = parser.parse_args()
    try:
        print(
            reconcile(
                options.directory,
                options.reconcile,
                options.expect_id,
                options.expect_operation,
                retain_failed_update=options.retain_failed_update,
            )
        )
    except (AgentError, OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit(
            "Reconciliation unconfirmed. Preserve the private records and inspect Docker locally."
        ) from None


if __name__ == "__main__":
    if "--reconcile" in sys.argv:
        _recover_cli()
    else:
        main(docker=DockerProvider)
