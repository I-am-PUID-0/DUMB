"""Adapt a retained WebDAV mount for native activation without editing rollback state."""

from configparser import ConfigParser, Error as ConfigError
import os
from pathlib import Path
import shutil
import stat
import subprocess

from utils.infinidysk_v2_topology import (
    associated_rclone,
    is_v2,
    rclone_mount_path,
    validate_native_mount_target,
    validate_rclone_topology,
)

REFUSED = "Cannot verify the retained InfiniDysk rclone configuration; review the managed mount before starting it."


def _urls(service):
    ports = service.get("frontend_port", 3000), service.get("backend_port", 8080)
    if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        raise ValueError(REFUSED)
    return tuple(f"http://127.0.0.1:{port}/" for port in ports)


def _check_remote(path, name, urls):
    # Retain rclone's existing obscured credentials in its private file. Never
    # pass them in argv or propagate parser diagnostics containing source rows.
    try:
        if (
            not path.is_absolute()
            or ".." in path.parts
            or any(parent.is_symlink() for parent in path.parents)
        ):
            raise ValueError(REFUSED)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(REFUSED)
            raw = source.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError(REFUSED)
        remote = ConfigParser(interpolation=None)
        remote.read_string(raw.decode("utf-8"))
        section = remote[name]
        if (
            remote.defaults()
            or section.get("type") != "webdav"
            or section.get("url") not in urls
            or not section.get("user")
            or not section.get("pass")
        ):
            raise ValueError(REFUSED)
    except (OSError, UnicodeError, ConfigError, KeyError, ValueError):
        raise ValueError(REFUSED) from None


def prepared_rclone_command(service, instance):
    """Return the exact nonpersistent command used by launch and RC verification."""
    command = instance.get("command")
    name = instance.get("mount_name")
    path = instance.get("config_file")
    if (
        not is_v2(service)
        or service.get("mount_backend", "rclone") != "rclone"
        or instance.get("enabled") is not True
        or str(instance.get("key_type")).lower() != "infinidysk"
        or instance.get("zurg_enabled")
        or instance.get("decypharr_enabled")
        or not isinstance(name, str)
        or not name
        or any(char in name for char in "/:\\")
        or name in {".", ".."}
        or not isinstance(path, str)
        or not isinstance(instance.get("mount_dir"), str)
        or not isinstance(command, list)
        or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in command)
        or command[:4] != ["rclone", "mount", name + ":", rclone_mount_path(instance)]
        or command[3] != (service.get("mount_path") or "/mnt/debrid/infinidysk")
    ):
        raise ValueError(REFUSED)

    urls = _urls(service)
    result = command[:4]
    config_seen = False
    index = 4
    while index < len(command):
        start = index
        flag, separator, value = command[index].partition("=")
        index += 1
        if not flag.startswith("--") or flag == "--":
            raise ValueError(REFUSED)
        if (
            not separator
            and index < len(command)
            and not command[index].startswith("-")
        ):
            value = command[index]
            index += 1
        # A bare value-taking flag could otherwise consume the generated
        # device name during file-logger filtering or rclone parsing.
        if flag == "--log-file" and not value.strip():
            raise ValueError(REFUSED)
        if flag == "--config":
            if config_seen or value != path:
                raise ValueError(REFUSED)
            config_seen = True
        elif flag == "--webdav-url":
            if value not in urls:
                raise ValueError(REFUSED)
            continue
        elif flag == "--devname":
            if value not in {name, name + ":"}:
                raise ValueError(REFUSED)
            continue
        elif flag in {"--links", "--dir-cache-time"}:
            continue
        elif flag.startswith("--webdav-") or flag in {
            "--daemon",
            "--copy-links",
            "--skip-links",
        }:
            raise ValueError(REFUSED)
        result.extend(command[start:index])
    if not config_seen:
        raise ValueError(REFUSED)
    _check_remote(Path(path), name, urls)
    # A backend flag makes rclone suffix the remote with an options hash.
    # Preserve the exact source checked by mountinfo and downstream delivery.
    return [
        *result,
        "--devname=" + name + ":",
        "--webdav-url=" + urls[0],
        "--links",
        "--dir-cache-time=20s",
    ]


def prepared_rclone_launch(manager, instance_name, instance, command):
    service = manager.get("infinidysk") or {}
    if not is_v2(service) or not associated_rclone(instance):
        return command, instance
    from utils.infinidysk_migration_admission import owns_major_migration

    instances = (manager.get("rclone") or {}).get("instances", {})
    # A guarded conversion preserves the v1 enabled flag but still starts
    # the reviewed provider and mount to verify delivery before consumers.
    if (
        not (
            service.get("enabled") is True
            or (service.get("enabled") is False and owns_major_migration())
        )
        or instances.get(instance_name) != instance
        or command != instance.get("command")
        or not validate_rclone_topology(service, instances)[0]
    ):
        raise ValueError(REFUSED)
    adapted = prepared_rclone_command(service, instance)
    if not validate_native_mount_target(adapted[3])[0]:
        raise ValueError(REFUSED)
    native, legacy = _urls(service)
    waits = instance.get("wait_for_url")
    if waits and not (
        isinstance(waits, list)
        and len(waits) == 1
        and isinstance(waits[0], dict)
        and set(waits[0]) <= {"url", "auth"}
        and waits[0].get("url") in (legacy, native + "healthz")
    ):
        raise ValueError(REFUSED)
    return adapted, {**instance, "wait_for_url": [{"url": native + "healthz"}]}


def verify_prepared_rclone(manager, name, retained, command, waits, env):
    """A provider wait may outlive the reviewed owner or mount settings."""
    current, current_waits = prepared_rclone_launch(
        manager, name, retained, retained["command"]
    )
    remote = retained["mount_name"].upper()
    prefixes = (
        f"RCLONE_CONFIG_{remote}_",
        f"RCLONE_CONFIG_{remote.replace('-', '_')}_",
        "RCLONE_WEBDAV_",
    )
    if (
        current_waits is retained
        or current != command
        or current_waits != waits
        or any(
            key.startswith(prefixes)
            or key
            in {
                "RCLONE_DAEMON",
                "RCLONE_COPY_LINKS",
                "RCLONE_SKIP_LINKS",
                "RCLONE_DEVNAME",
            }
            for key in env
        )
    ):
        raise ValueError(REFUSED)


def prepared_webdav_environment(manager):
    """Use the native login for this child only; never rewrite the rollback remote."""
    from utils.infinidysk_v2_runtime import read_native_credentials

    try:
        auth = read_native_credentials(
            manager.get("infinidysk"), manager.get("data_root") or "/data"
        )
        password = auth["webdav_password"]
        if password is None:
            # Imported v1 accounts keep the remote's existing obscured password.
            return {}
        username = auth["webdav_username"]
        if not all(
            isinstance(value, str) and value and not any(c in value for c in "\x00\r\n")
            for value in (username, password)
        ):
            raise ValueError(REFUSED)
        executable = shutil.which("rclone")
        if not executable or not os.path.isabs(executable):
            raise ValueError(REFUSED)
        # Do not put the plaintext in argv, forward service settings to the
        # helper, or include captured output in a process failure.
        result = subprocess.run(
            [executable, "obscure", "-"],
            input=password.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            check=True,
            timeout=5,
        )
        obscured = result.stdout.decode("ascii").strip()
        if (
            not obscured
            or obscured == password
            or any(c in obscured for c in "\x00\r\n")
        ):
            raise ValueError(REFUSED)
        return {"RCLONE_WEBDAV_USER": username, "RCLONE_WEBDAV_PASS": obscured}
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ):
        raise ValueError(REFUSED) from None
