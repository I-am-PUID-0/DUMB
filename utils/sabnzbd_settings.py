"""Launch SABnzbd without taking ownership of its native download settings."""

from copy import deepcopy
import os
from pathlib import Path
import re
import stat
import tempfile


class SABnzbdConfigurationError(ValueError):
    """The managed SABnzbd listener or persistent paths are invalid."""


def sabnzbd_paths(config):
    paths = {
        "runtime_dir": config.get("runtime_dir", "/opt/sabnzbd"),
        "config_dir": config.get("config_dir", "/sabnzbd"),
    }
    paths["config_file"] = config.get("config_file") or os.path.join(
        str(paths["config_dir"]), "sabnzbd.ini"
    )
    for field, value in paths.items():
        if (
            not isinstance(value, str)
            or not os.path.isabs(value)
            or "\x00" in value
            or os.path.realpath(value) == "/"
        ):
            raise SABnzbdConfigurationError(
                f"SABnzbd {field} must be an absolute path below the filesystem root."
            )
        paths[field] = os.path.normpath(value)
    runtime = Path(paths["runtime_dir"]).resolve()
    data = Path(paths["config_dir"]).resolve()
    if runtime == data or runtime in data.parents or data in runtime.parents:
        raise SABnzbdConfigurationError(
            "SABnzbd runtime must be separate from its persistent configuration."
        )
    native = Path(paths["config_file"])
    if native.parent.resolve() != data or native.is_symlink():
        raise SABnzbdConfigurationError(
            "SABnzbd config_file must be a regular file directly inside config_dir."
        )
    _validate_native_data_separation(paths)
    return paths


def _validate_native_data_separation(paths):
    """Do not replace a runtime that the user selected as native storage."""
    native = Path(paths["config_file"])
    if not native.exists():
        if Path(str(native) + ".bak").exists():
            raise SABnzbdConfigurationError(
                "SABnzbd native INI is missing but a backup exists; restore it before managed startup."
            )
        return
    if not native.is_file() or native.stat().st_size > 4 * 1024 * 1024:
        raise SABnzbdConfigurationError(
            "SABnzbd config_file must be a bounded INI file."
        )
    protected = {
        "download_dir",
        "complete_dir",
        "admin_dir",
        "nzb_backup_dir",
        "backup_dir",
        "script_dir",
        "dirscan_dir",
        "log_dir",
        "password_file",
        "https_cert",
        "https_key",
        "https_chain",
    }
    runtime = Path(paths["runtime_dir"]).resolve()
    misc = {}
    categories = []
    section = ""
    with native.open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped.startswith("["):
                top = re.fullmatch(r"\[([^\[\]]+)\]\s*(?:#.*)?", stripped)
                if top:
                    section = top.group(1)
                continue
            key, separator, value = stripped.partition("=")
            key = key.strip()
            if not separator or not (
                section == "misc"
                and key in protected
                or section == "categories"
                and key == "dir"
            ):
                continue
            value = value.strip()
            if value.startswith(("'", '"')):
                quote = value[0]
                end = value.find(quote, 1)
                if end < 0 or value.startswith(quote * 3):
                    raise SABnzbdConfigurationError(
                        "Cannot safely identify a native SABnzbd storage path."
                    )
                value = value[1:end]
            else:
                value = value.split("#", 1)[0].strip()
            if value:
                if section == "misc":
                    misc[key] = value
                else:
                    categories.append(value)

    def absolute(value, base):
        if value == "~":
            return native.parent.resolve()
        if value.startswith("~/"):
            value = str(native.parent / value[2:])
        data = Path(value)
        return (data if data.is_absolute() else base / data).resolve()

    complete = absolute(misc.get("complete_dir", "Downloads/complete"), native.parent)
    data_paths = [absolute(value, native.parent) for value in misc.values()]
    data_paths.extend(absolute(value, complete) for value in categories)
    if any(
        runtime == data or runtime in data.parents or data in runtime.parents
        for data in data_paths
    ):
        raise SABnzbdConfigurationError(
            "SABnzbd native storage overlaps runtime_dir; keep downloads and state outside the managed runtime."
        )


def sabnzbd_launch_config(config):
    paths = sabnzbd_paths(config)
    port = config.get("port", 8085)
    if isinstance(port, bool) or not str(port).isdigit() or not 1 <= int(port) <= 65535:
        raise SABnzbdConfigurationError("SABnzbd port must be between 1 and 65535.")
    env = deepcopy(config.get("env") or {})
    env.update({"HOME": paths["config_dir"], "PYTHONUNBUFFERED": "1"})
    return {
        **paths,
        "port": int(port),
        "command": [
            os.path.join(paths["runtime_dir"], ".venv", "bin", "python"),
            "-OO",
            os.path.join(paths["runtime_dir"], "SABnzbd.py"),
            "--config-file",
            paths["config_file"],
            "--browser",
            "0",
        ],
        "env": env,
    }


def _listener_ini(content, port):
    """Change only managed misc listener lines, preserving native user settings."""
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines(keepends=True)
    sections = [
        index
        for index, line in enumerate(lines)
        if re.fullmatch(r"\s*\[misc\]\s*(?:#.*)?", line.rstrip("\r\n"))
    ]
    if len(sections) > 1:
        raise SABnzbdConfigurationError("SABnzbd INI contains duplicate misc sections.")
    managed = {"host": "0.0.0.0", "port": str(port), "url_base": "/sabnzbd"}
    if not sections:
        prefix = content + (newline if content and not content.endswith("\n") else "")
        return (
            prefix
            + "[misc]"
            + newline
            + "".join(f"{key} = {value}{newline}" for key, value in managed.items())
        )
    start = sections[0] + 1
    end = next(
        (
            index
            for index in range(start, len(lines))
            if re.match(r"\s*\[", lines[index])
        ),
        len(lines),
    )
    seen = set()
    for index in range(start, end):
        match = re.match(r"\s*(host|port|url_base)\s*=", lines[index])
        if match:
            key = match.group(1)
            if key in seen:
                raise SABnzbdConfigurationError(
                    f"SABnzbd INI contains duplicate managed {key} settings."
                )
            seen.add(key)
            lines[index] = f"{key} = {managed[key]}{newline}"
    if end and not lines[end - 1].endswith("\n"):
        lines[end - 1] += newline
    lines[end:end] = [
        f"{key} = {value}{newline}" for key, value in managed.items() if key not in seen
    ]
    return "".join(lines)


def configure_sabnzbd(config):
    """Atomically set the managed listener; never configure providers or folders."""
    launch = sabnzbd_launch_config(config)
    path = Path(launch["config_file"])
    path.parent.mkdir(parents=True, exist_ok=True)
    original = None
    if not path.exists() and Path(str(path) + ".bak").exists():
        raise SABnzbdConfigurationError(
            "SABnzbd native INI is missing but a backup exists; restore it before managed startup."
        )
    try:
        original = path.lstat()
    except FileNotFoundError:
        content = ""
    else:
        if not stat.S_ISREG(original.st_mode) or original.st_size > 4 * 1024 * 1024:
            raise SABnzbdConfigurationError(
                "SABnzbd config_file must be a bounded regular INI file."
            )
        with path.open(encoding="utf-8", newline="") as handle:
            content = handle.read()
    updated = _listener_ini(content, launch["port"])
    if updated == content:
        return launch
    descriptor, temporary = tempfile.mkstemp(prefix=".sabnzbd-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
            if original:
                info = os.fstat(handle.fileno())
                if (info.st_uid, info.st_gid) != (original.st_uid, original.st_gid):
                    os.fchown(handle.fileno(), original.st_uid, original.st_gid)
                os.fchmod(handle.fileno(), stat.S_IMODE(original.st_mode))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return launch
