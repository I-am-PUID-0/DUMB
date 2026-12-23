"""Kavita path and managed application-settings helpers."""

from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import stat
import tempfile

KAVITA_REPO_OWNER = "Kareadita"
KAVITA_REPO_NAME = "Kavita"
KAVITA_BASE_URL = "/kavita/"


class KavitaConfigurationError(ValueError):
    """The configured Kavita service cannot be launched safely."""


def kavita_paths(config: dict) -> dict[str, str]:
    runtime = config.get("runtime_dir") or "/opt/kavita"
    data = config.get("data_dir") or "/data/kavita"
    paths = {}
    for field, value in (("runtime_dir", runtime), ("data_dir", data)):
        if (
            not isinstance(value, str)
            or not os.path.isabs(value)
            or "\x00" in value
            or os.path.realpath(value) == "/"
        ):
            raise KavitaConfigurationError(
                f"Kavita {field} must be an absolute directory below the filesystem root."
            )
        paths[field] = os.path.normpath(value)

    runtime_path = os.path.realpath(paths["runtime_dir"])
    data_path = os.path.realpath(paths["data_dir"])
    if os.path.commonpath((runtime_path, data_path)) in {runtime_path, data_path}:
        raise KavitaConfigurationError(
            "Kavita runtime and persistent data directories must be separate."
        )
    # Kavita resolves config/appsettings.json from its current working directory.
    paths["config_dir"] = paths["runtime_dir"]
    return paths


def kavita_launch_config(config: dict) -> dict:
    paths = kavita_paths(config)
    try:
        port = config.get("port", 5000)
        if isinstance(port, bool):
            raise ValueError
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise KavitaConfigurationError(
            "Kavita port must be between 1 and 65535."
        ) from error

    env = deepcopy(config.get("env") or {})
    # These ASP.NET overrides would supersede Kavita's managed Port/BaseUrl.
    env.pop("ASPNETCORE_URLS", None)
    env.pop("ASPNETCORE_ENVIRONMENT", None)
    return {
        **paths,
        "port": port,
        "command": [os.path.join(paths["runtime_dir"], "Kavita")],
        "env": env,
    }


def validate_kavita_storage_paths(config: dict) -> dict[str, str]:
    paths = kavita_paths(config)
    candidate = Path(paths["data_dir"])
    current = Path(candidate.anchor)
    for component in candidate.parts[1:]:
        current /= component
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise KavitaConfigurationError(
                "Cannot safely inspect Kavita's persistent data path."
            ) from error
        if stat.S_ISLNK(info.st_mode):
            raise KavitaConfigurationError(
                f"Kavita data_dir cannot contain symbolic links; found {current}."
            )
        if current != candidate and not stat.S_ISDIR(info.st_mode):
            raise KavitaConfigurationError(
                f"Kavita data path component {current} is not a directory."
            )
    if candidate.exists() and not candidate.is_dir():
        raise KavitaConfigurationError("Kavita data_dir must be a directory.")
    return paths


def ensure_private_kavita_data_dir(config: dict) -> Path:
    """Create Kavita's data directory and reject group/other access."""
    paths = validate_kavita_storage_paths(config)
    candidate = Path(paths["data_dir"])
    try:
        candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = candidate.lstat()
    except OSError as error:
        raise KavitaConfigurationError(
            "Cannot safely create or inspect Kavita's persistent data directory."
        ) from error
    if not stat.S_ISDIR(info.st_mode):
        raise KavitaConfigurationError("Kavita data_dir must be a regular directory.")
    if info.st_mode & 0o077:
        raise KavitaConfigurationError(
            "Kavita data_dir must not be accessible to group or other users; "
            "it stores Kavita credentials and databases."
        )
    return candidate.resolve()


def kavita_appsettings_path(data_dir: str | Path) -> Path:
    # runtime/config is a symlink to data_dir, so Kavita's
    # runtime/config/appsettings.json lives directly under persistent data.
    return Path(data_dir) / "appsettings.json"


def _read_appsettings(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise KavitaConfigurationError(
                "Kavita appsettings.json must be a regular file smaller than 1 MiB."
            )
        value = json.loads(path.read_text(encoding="utf-8"))
    except KavitaConfigurationError:
        raise
    except (OSError, UnicodeError, ValueError) as error:
        raise KavitaConfigurationError(
            "Kavita appsettings.json is not valid JSON; it was left unchanged."
        ) from error
    if not isinstance(value, dict):
        raise KavitaConfigurationError(
            "Kavita appsettings.json must contain a JSON object."
        )
    return value


def _atomic_write_appsettings(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise KavitaConfigurationError(
            "Kavita config directory cannot be a symbolic link."
        )
    if path.is_symlink():
        raise KavitaConfigurationError(
            "Kavita appsettings.json cannot be a symbolic link."
        )
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise KavitaConfigurationError(
            "Kavita appsettings.json must be a regular file."
        )

    descriptor = -1
    temporary = None
    handle = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".appsettings-", suffix=".tmp", dir=path.parent
        )
        if existing is not None and os.name != "nt":
            # Atomic replacement creates a new inode. Keep the service user's
            # ownership so root-run setup does not strand Kavita after restart.
            os.fchown(descriptor, existing.st_uid, existing.st_gid)
        os.fchmod(descriptor, 0o600)
        # fdopen takes ownership only after it succeeds. Keep the descriptor
        # tracked until then, and never close it directly after the file object
        # has become its owner.
        handle = os.fdopen(descriptor, "w", encoding="utf-8")
        descriptor = -1
        try:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            # fdopen owns the descriptor now. Close only through its file
            # object, exactly once, even when serialization or fsync fails.
            handle.close()
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def sync_kavita_appsettings(
    data_dir: str | Path, port: int, runtime: str | Path | None = None
) -> bool:
    """Keep the DUMB-managed listener and proxy prefix while preserving other settings."""
    path = kavita_appsettings_path(data_dir)
    if not path.exists() and not path.is_symlink():
        if runtime is None:
            return False
        # Kavita would move this file out of the controller-owned runtime.
        # Seed private data instead; never grant the service runtime write access.
        settings = _read_appsettings(Path(runtime) / "appsettings-init.json")
        if not isinstance(settings.get("TokenKey"), str):
            raise KavitaConfigurationError("Invalid Kavita first-run template.")
    else:
        settings = _read_appsettings(path)
    settings["Port"] = int(port)
    settings["BaseUrl"] = KAVITA_BASE_URL
    _atomic_write_appsettings(path, settings)
    return True


def configure_kavita_first_run_template(template_path: str | Path, port: int) -> None:
    """Set managed values in the upstream first-run template before startup."""
    path = Path(template_path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise KavitaConfigurationError(
            "Kavita release is missing a regular appsettings-init.json template."
        )
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise KavitaConfigurationError(
            "Kavita appsettings-init.json is not valid JSON."
        ) from error
    if not isinstance(settings, dict) or not isinstance(settings.get("TokenKey"), str):
        raise KavitaConfigurationError(
            "Kavita release contains an unexpected first-run settings template."
        )
    settings["Port"] = int(port)
    settings["BaseUrl"] = KAVITA_BASE_URL
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
