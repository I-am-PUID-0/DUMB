"""Chaptarr paths and the managed native launch contract."""

from copy import deepcopy
import os
from pathlib import Path
import shutil
import stat

MANAGED_STATE_ALIAS = Path("/chaptarr")
_NETWORK_FILESYSTEMS = {
    "nfs",
    "nfs4",
    "cifs",
    "smb3",
    "smbfs",
    "9p",
    "ceph",
    "afs",
    "coda",
    "glusterfs",
    "lustre",
    "fuse",
    "fuseblk",
}


class ChaptarrConfigurationError(ValueError):
    """The requested Chaptarr service cannot be launched safely."""


def chaptarr_paths(config):
    paths = {}
    for field, fallback in (
        ("runtime_dir", "/opt/chaptarr"),
        ("config_dir", "/chaptarr/config"),
    ):
        value = config.get(field, fallback)
        if (
            not isinstance(value, str)
            or not os.path.isabs(value)
            or "\x00" in value
            or ".." in Path(value).parts
        ):
            raise ChaptarrConfigurationError(
                f"Chaptarr {field} must name its own absolute directory."
            )
        resolved = Path(value).resolve()
        reserved = (
            "/etc",
            "/proc",
            "/sys",
            "/dev",
            "/run",
            "/root",
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/boot",
        )
        if str(resolved) in {
            "/",
            "/opt",
            "/usr",
            "/var",
            "/data",
            "/mnt",
            "/config",
            "/tmp",
        } or any(
            resolved == Path(root) or Path(root) in resolved.parents
            for root in (*reserved, "/var/lib/dumb/credentials")
        ):
            raise ChaptarrConfigurationError(
                f"Chaptarr {field} overlaps a protected system or credential directory."
            )
        paths[field] = os.path.normpath(value)
    runtime, state = (
        Path(paths[key]).resolve() for key in ("runtime_dir", "config_dir")
    )
    if runtime == state or runtime in state.parents or state in runtime.parents:
        raise ChaptarrConfigurationError(
            "Chaptarr runtime and persistent config must use separate directories."
        )
    return paths


def chaptarr_launch_config(config):
    paths = chaptarr_paths(config)
    try:
        port = config.get("port", 8789)
        if isinstance(port, bool):
            raise ValueError
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise ChaptarrConfigurationError(
            "Chaptarr port must be between 1 and 65535."
        ) from error
    for name in ("ffmpeg", "ffprobe"):
        if not shutil.which(name):
            raise ChaptarrConfigurationError(
                f"Chaptarr requires {name}; update or rebuild the DUMB image."
            )
    dotnet_root = os.path.join(paths["runtime_dir"], "dotnet")
    levels = {
        "TRACE": "trace",
        "DEBUG": "debug",
        "INFO": "info",
        "WARN": "warn",
        "WARNING": "warn",
        "ERROR": "error",
        "CRITICAL": "fatal",
        "FATAL": "fatal",
    }
    level = levels.get(str(config.get("log_level") or "INFO").upper())
    if level is None:
        raise ChaptarrConfigurationError("Chaptarr log_level is invalid.")
    env = deepcopy(config.get("env") or {})
    # Tool discovery does not enable conversion or alter native import policy.
    tool_bin = "/opt/chaptarr-tools/bin"
    search_path = str(env.get("PATH") or os.environ.get("PATH") or os.defpath)
    env["PATH"] = os.pathsep.join(
        [tool_bin]
        + [part for part in search_path.split(os.pathsep) if part and part != tool_bin]
    )
    env.update(
        {
            "DOTNET_ROOT": dotnet_root,
            "DOTNET_MULTILEVEL_LOOKUP": "0",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "Chaptarr__Server__BindAddress": "0.0.0.0",
            "Chaptarr__Server__Port": str(port),
            "Chaptarr__Server__UrlBase": "/chaptarr",
            "Chaptarr__App__LaunchBrowser": "false",
            "Chaptarr__Update__Automatically": "false",
            "Chaptarr__Update__Mechanism": "Script",
            "Chaptarr__Update__ScriptPath": "/usr/bin/false",
            "Chaptarr__Log__Level": level,
            "Chaptarr__Log__ConsoleLevel": level,
        }
    )
    return {
        **paths,
        "command": [
            os.path.join(dotnet_root, "dotnet"),
            os.path.join(paths["runtime_dir"], "Chaptarr.dll"),
            "-nobrowser",
            "-data=" + os.path.realpath(paths["config_dir"]),
        ],
        "env": env,
    }


def _state_target(state: Path, controller_config: dict) -> Path:
    """Translate only the controller's declared top-level persistence alias."""
    if MANAGED_STATE_ALIAS in state.parents or state == MANAGED_STATE_ALIAS:
        if MANAGED_STATE_ALIAS.is_symlink():
            data_root = Path(controller_config.get("data_root") or "/data")
            if not data_root.is_absolute() or ".." in data_root.parts:
                raise ChaptarrConfigurationError("Chaptarr data_root must be absolute.")
            declared = Path(
                os.path.abspath(
                    MANAGED_STATE_ALIAS.parent / os.readlink(MANAGED_STATE_ALIAS)
                )
            )
            if declared != data_root / "chaptarr":
                raise ChaptarrConfigurationError(
                    "Chaptarr only permits its declared data-root alias; preserve unexpected links."
                )
            return declared / state.relative_to(MANAGED_STATE_ALIAS)
    return state


def _state_directory_chain(path: Path, owner: tuple[int, int], *, create=False) -> int:
    """Create/open a dedicated leaf through pinned no-follow parent descriptors."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    try:
        for index, part in enumerate(path.parts[1:], 1):
            parent = os.fstat(descriptor)
            sticky_system_tmp = parent.st_uid == 0 and bool(
                parent.st_mode & stat.S_ISVTX
            )
            if parent.st_uid not in {0, os.geteuid(), owner[0]} or (
                parent.st_mode & 0o022 and not sticky_system_tmp
            ):
                raise ChaptarrConfigurationError(
                    "Chaptarr config requires owned parent directories without group or other writes."
                )
            leaf = index == len(path.parts) - 1
            if create:
                try:
                    os.mkdir(part, 0o700 if leaf else 0o755, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _require_local_state(path: Path):
    from utils.user_management import _filesystem_type

    filesystem = str(_filesystem_type(str(path)) or "").lower()
    if (
        not filesystem
        or filesystem in _NETWORK_FILESYSTEMS
        or filesystem.startswith("fuse.")
    ):
        raise ChaptarrConfigurationError(
            "Chaptarr configuration and SQLite state require local storage; "
            "media libraries may use network storage."
        )


def prepare_chaptarr_configuration(config, controller_config):
    """Prepare only the dedicated config leaf, never recursively chown application state."""
    launch = chaptarr_launch_config(config)
    owner = (
        controller_config.get("puid", os.geteuid()),
        controller_config.get("pgid", os.getegid()),
    )
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in owner
    ):
        raise ChaptarrConfigurationError(
            "Chaptarr PUID and PGID must be nonnegative integers."
        )
    state = _state_target(Path(launch["config_dir"]), controller_config)
    # Revalidate translated paths too: an alias can never authorize native secrets.
    chaptarr_paths({**config, "config_dir": str(state)})
    _require_local_state(state)
    descriptor = None
    try:
        descriptor = _state_directory_chain(state, owner, create=True)
        info = os.fstat(descriptor)
        if info.st_uid not in {os.geteuid(), owner[0]} or info.st_mode & 0o022:
            raise ChaptarrConfigurationError(
                "Chaptarr config_dir must be controller/service-owned without shared writes."
            )
        _require_local_state(state)
        if (info.st_uid, info.st_gid) != owner:
            with os.scandir(descriptor) as entries:
                populated = next(entries, None) is not None
            if populated:
                raise ChaptarrConfigurationError(
                    "Existing Chaptarr config_dir has different ownership and contains state. "
                    "Preserve it and review ownership explicitly; no contents were changed."
                )
            os.fchown(descriptor, *owner)
        # Service processes may have written existing subdirectories. Do not traverse them.
        with os.scandir(descriptor) as entries:
            empty = next(entries, None) is None
        if empty:
            os.fchmod(descriptor, 0o700)
        final = os.fstat(descriptor)
        if (final.st_uid, final.st_gid) != owner or final.st_mode & 0o022:
            raise ChaptarrConfigurationError(
                "Chaptarr config leaf ownership could not be verified."
            )
        check = _state_directory_chain(state, owner)
        try:
            bound = os.fstat(check)
            if (bound.st_dev, bound.st_ino) != (final.st_dev, final.st_ino):
                raise ChaptarrConfigurationError(
                    "Chaptarr config directory changed during preparation."
                )
        finally:
            os.close(check)
        return launch
    except OSError as error:
        raise ChaptarrConfigurationError(
            "Cannot safely prepare Chaptarr config_dir; symbolic links or inaccessible parents "
            "must be reviewed without changing existing state."
        ) from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
