"""Native Cleanuparr launch and isolated, persistent per-instance state."""

from __future__ import annotations

from copy import deepcopy
from contextlib import ExitStack
import os
from pathlib import Path
import re
import stat
import struct


class CleanuparrConfigurationError(ValueError):
    pass


def scope_fresh_cleanuparr_instance(template: dict, instance_name: str) -> dict:
    """Scope a fresh default template, never an existing operator instance.

    Display identity stays exact. Callers must reject another display name
    resolving to the same canonical paths, including case/space aliases.
    This pure helper neither checks nor changes any filesystem location.
    """
    if (
        not isinstance(template, dict)
        or not isinstance(instance_name, str)
        or instance_name != instance_name.strip()
        or not re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", instance_name)
    ):
        raise CleanuparrConfigurationError(
            "Choose a Cleanuparr instance name containing 1–80 letters, digits, spaces, underscores or hyphens without surrounding whitespace."
        )
    scoped = deepcopy(template)
    slug = instance_name.lower().replace(" ", "_")
    state = f"/cleanuparr/{slug}"
    runtime = f"/opt/cleanuparr/{slug}"
    env = scoped.get("env") or {}
    if not isinstance(env, dict):
        raise CleanuparrConfigurationError("Cleanuparr environment must be an object.")
    env.update(
        {
            "DOTNET_RUNNING_IN_CONTAINER": "false",
            "CLEANUPARR_CONFIG_PATH": state,
            "CLEANUPARR_LOGS_PATH": state + "/logs",
            "HOME": state,
            "TMPDIR": state + "/tmp",
            "DOTNET_BUNDLE_EXTRACT_BASE_DIR": state + "/.net",
        }
    )
    scoped.update(
        runtime_dir=runtime,
        config_dir=state,
        config_file=state + "/cleanuparr.json",
        log_file=f"/log/cleanuparr-{slug}.log",
        command=[runtime + "/Cleanuparr"],
        process_name=(
            "Cleanuparr"
            if instance_name == "Default"
            else f"Cleanuparr {instance_name}"
        ),
        env=env,
    )
    return scoped


def cleanuparr_paths(config):
    paths = {}
    protected = {
        "/",
        "/opt",
        "/usr",
        "/etc",
        "/var",
        "/data",
        "/mnt",
        "/config",
        "/log",
    }
    for key, fallback in (
        ("runtime_dir", "/opt/cleanuparr/default"),
        ("config_dir", "/cleanuparr/default"),
    ):
        value = config.get(key) or fallback
        if (
            not isinstance(value, str)
            or not os.path.isabs(value)
            or "\x00" in value
            or ".." in Path(value).parts
        ):
            raise CleanuparrConfigurationError(
                f"Cleanuparr {key} must be its own absolute directory."
            )
        path = os.path.normpath(value)
        if os.path.realpath(path) in protected:
            raise CleanuparrConfigurationError(
                f"Cleanuparr {key} cannot use a shared system directory."
            )
        paths[key] = path
    runtime, state = (
        os.path.realpath(paths[key]) for key in ("runtime_dir", "config_dir")
    )
    if os.path.commonpath((runtime, state)) in {runtime, state}:
        raise CleanuparrConfigurationError(
            "Cleanuparr program and state directories must remain separate."
        )
    return paths


def cleanuparr_launch_config(config):
    paths = cleanuparr_paths(config)
    port = config.get("port", 11011)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise CleanuparrConfigurationError(
            "Cleanuparr port must be an integer between 1 and 65535."
        )
    bind_address = config.get("bind_address", "0.0.0.0")
    if bind_address not in ("0.0.0.0", "127.0.0.1"):
        raise CleanuparrConfigurationError(
            "Cleanuparr bind_address must be 0.0.0.0 or 127.0.0.1."
        )
    env = deepcopy(config.get("env") or {})
    if not isinstance(env, dict):
        raise CleanuparrConfigurationError("Cleanuparr environment must be an object.")
    env.update(
        {
            # Upstream deliberately ignores custom paths when this variable is true.
            # This is a native managed process, even when DUMB itself uses Docker.
            "DOTNET_RUNNING_IN_CONTAINER": "false",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_USE_POLLING_FILE_WATCHER": "true",
            "ASPNETCORE_ENVIRONMENT": "Production",
            "DOTNET_ENVIRONMENT": "Production",
            "HOME": os.path.realpath(paths["config_dir"]),
            "TMPDIR": os.path.join(os.path.realpath(paths["config_dir"]), "tmp"),
            "DOTNET_BUNDLE_EXTRACT_BASE_DIR": os.path.join(
                os.path.realpath(paths["config_dir"]), ".net"
            ),
            "CLEANUPARR_CONFIG_PATH": os.path.realpath(paths["config_dir"]),
            "CLEANUPARR_LOGS_PATH": os.path.join(
                os.path.realpath(paths["config_dir"]), "logs"
            ),
            "PORT": str(port),
            # This selector owns the listener, including an older managed env
            # value saved when all native instances were forced to loopback.
            "BIND_ADDRESS": bind_address,
            "BASE_PATH": "/cleanuparr",
        }
    )
    return {
        **paths,
        "config_file": os.path.join(paths["config_dir"], "cleanuparr.json"),
        "command": [os.path.join(paths["runtime_dir"], "Cleanuparr")],
        "env": env,
    }


def _state_target(state, controller_config):
    alias = Path("/cleanuparr")
    if alias in state.parents and alias.is_symlink():
        data = Path(controller_config.get("data_root") or "/data")
        declared = Path(os.path.abspath(alias.parent / os.readlink(alias)))
        if (
            not data.is_absolute()
            or ".." in data.parts
            or declared != data / "cleanuparr"
        ):
            raise CleanuparrConfigurationError(
                "Cleanuparr persistence alias does not match the configured data root."
            )
        return declared / state.relative_to(alias)
    return state


def _open_state(path, owner, *, create=False, data_root=None):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    try:
        for index, part in enumerate(path.parts[1:], 1):
            parent = os.fstat(descriptor)
            system_tmp = parent.st_uid == 0 and bool(parent.st_mode & stat.S_ISVTX)
            boundary = data_root is not None and Path(*path.parts[:index]) == data_root
            trusted_service_group = (
                boundary
                and (parent.st_uid, parent.st_gid) == owner
                and not parent.st_mode & 0o002
            )
            if (
                parent.st_uid not in {0, os.geteuid(), owner[0]}
                or (boundary and parent.st_mode & 0o002)
                or (
                    parent.st_mode & 0o022 and not (system_tmp or trusted_service_group)
                )
            ):
                raise CleanuparrConfigurationError(
                    "Cleanuparr state requires owned parents without shared writes."
                )
            if create:
                try:
                    os.mkdir(
                        part,
                        0o700 if index == len(path.parts) - 1 else 0o755,
                        dir_fd=descriptor,
                    )
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _namespace_mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise CleanuparrConfigurationError("Cleanuparr state changed during preparation.")


def _namespace_default_acl(descriptor):
    attributes = os.listxattr(descriptor)
    if any(name != "system.posix_acl_default" for name in attributes):
        raise CleanuparrConfigurationError(
            "Cleanuparr state requires owned parents without shared writes."
        )
    if not attributes:
        return None
    value = os.getxattr(descriptor, "system.posix_acl_default")
    if len(value) != 28 or struct.unpack_from("<I", value)[0] != 2:
        raise CleanuparrConfigurationError(
            "Cleanuparr state requires owned parents without shared writes."
        )
    for offset, expected in zip((4, 12, 20), (1, 4, 32)):
        tag, permissions, identifier = struct.unpack_from("<HHI", value, offset)
        if tag != expected or permissions > 7 or identifier != 0xFFFFFFFF:
            raise CleanuparrConfigurationError(
                "Cleanuparr state requires owned parents without shared writes."
            )
    return value


def _harden_empty_managed_namespace(state, owner, data_root, *, declared_state):
    """Recover only an empty canonical namespace made by the legacy mapper."""
    namespace = data_root / "cleanuparr"
    alias = Path("/cleanuparr")
    if (
        namespace not in state.parents
        or alias not in declared_state.parents
        or not alias.is_symlink()
    ):
        return
    declared = Path(os.path.abspath(alias.parent / os.readlink(alias)))
    if declared != namespace:
        return

    def stamp(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_nlink,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    alias_stamp = stamp(alias.lstat())
    with ExitStack() as stack:
        try:
            descriptor = _open_state(namespace, owner, data_root=data_root)
        except FileNotFoundError:
            return
        stack.callback(os.close, descriptor)
        original = os.fstat(descriptor)
        mode = stat.S_IMODE(original.st_mode)
        if (
            not mode & 0o022
            or (original.st_uid, original.st_gid) != owner
            or mode & 0o700 != 0o700
            or mode & 0o7000 not in {0, stat.S_ISGID}
        ):
            return
        with os.scandir(descriptor) as entries:
            if next(entries, None) is not None:
                return
        default_acl = _namespace_default_acl(descriptor)
        parent = _open_state(data_root, owner, data_root=data_root)
        stack.callback(os.close, parent)
        parent_before = os.fstat(parent)
        parent_acl = _namespace_default_acl(parent)
        mount = _namespace_mount_id(parent)
        if mount != _namespace_mount_id(descriptor):
            raise CleanuparrConfigurationError(
                "Cleanuparr state requires owned parents without shared writes."
            )

        def verify_binding():
            current_namespace = _open_state(namespace, owner, data_root=data_root)
            try:
                observed = os.fstat(current_namespace)
                if (observed.st_dev, observed.st_ino) != (
                    original.st_dev,
                    original.st_ino,
                ) or _namespace_mount_id(current_namespace) != mount:
                    raise CleanuparrConfigurationError(
                        "Cleanuparr state changed during preparation."
                    )
            finally:
                os.close(current_namespace)
            current_parent = _open_state(data_root, owner, data_root=data_root)
            try:
                observed = os.fstat(current_parent)
                if (
                    observed.st_dev,
                    observed.st_ino,
                    observed.st_uid,
                    observed.st_gid,
                    observed.st_mode,
                ) != (
                    parent_before.st_dev,
                    parent_before.st_ino,
                    parent_before.st_uid,
                    parent_before.st_gid,
                    parent_before.st_mode,
                ) or _namespace_mount_id(
                    current_parent
                ) != mount:
                    raise CleanuparrConfigurationError(
                        "Cleanuparr state changed during preparation."
                    )
            finally:
                os.close(current_parent)
            bound = os.stat(namespace.name, dir_fd=parent, follow_symlinks=False)
            if (
                (bound.st_dev, bound.st_ino) != (original.st_dev, original.st_ino)
                or stamp(alias.lstat()) != alias_stamp
                or Path(os.path.abspath(alias.parent / os.readlink(alias))) != declared
                or _namespace_mount_id(descriptor) != mount
                or _namespace_default_acl(parent) != parent_acl
            ):
                raise CleanuparrConfigurationError(
                    "Cleanuparr state changed during preparation."
                )

        verify_binding()
        if (
            stamp(os.fstat(descriptor)) != stamp(original)
            or _namespace_default_acl(descriptor) != default_acl
        ):
            raise CleanuparrConfigurationError(
                "Cleanuparr state changed during preparation."
            )
        os.fchmod(descriptor, 0o700)
        with os.scandir(descriptor) as entries:
            if next(entries, None) is not None:
                raise CleanuparrConfigurationError(
                    "Cleanuparr state changed during preparation."
                )
        current = os.fstat(descriptor)
        if (
            (current.st_dev, current.st_ino, current.st_uid, current.st_gid)
            != (original.st_dev, original.st_ino, original.st_uid, original.st_gid)
            or stat.S_IMODE(current.st_mode) != 0o700
            or _namespace_default_acl(descriptor) != default_acl
        ):
            raise CleanuparrConfigurationError(
                "Cleanuparr state changed during preparation."
            )
        verify_binding()
        os.fsync(descriptor)


def validate_cleanuparr_native_listener(config, launch):
    """Check native listener overrides without changing files or launch settings."""
    from utils.cleanuparr_postgres import read_cleanuparr_native_config

    native = {
        str(key).upper(): value
        for key, value in read_cleanuparr_native_config({**config, **launch}).items()
    }
    for key in ("PORT", "BIND_ADDRESS", "BASE_PATH"):
        if key not in native:
            continue
        value = str(native[key])
        expected = launch["env"][key]
        if key == "BASE_PATH":
            value = value.rstrip("/")
        if value != expected:
            raise CleanuparrConfigurationError(
                "Cleanuparr native PORT, BIND_ADDRESS or BASE_PATH overrides the selected managed listener; align the native file before starting. Existing native settings were retained."
            )


def prepare_cleanuparr_configuration(config, controller_config):
    """Prepare one private leaf, without recursively changing existing state."""
    launch = cleanuparr_launch_config(config)
    owner = (
        controller_config.get("puid", os.geteuid()),
        controller_config.get("pgid", os.getegid()),
    )
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in owner
    ):
        raise CleanuparrConfigurationError(
            "Cleanuparr PUID and PGID must be nonnegative integers."
        )
    data_root_value = controller_config.get("data_root") or "/data"
    if (
        not isinstance(data_root_value, str)
        or not os.path.isabs(data_root_value)
        or "\x00" in data_root_value
        or ".." in Path(data_root_value).parts
    ):
        raise CleanuparrConfigurationError(
            "Cleanuparr requires an absolute configured data root."
        )
    data_root = Path(data_root_value)
    declared_state = Path(launch["config_dir"])
    state = _state_target(declared_state, controller_config)
    cleanuparr_paths({**config, "config_dir": str(state)})
    from utils.user_management import _filesystem_type

    filesystem = str(_filesystem_type(str(state)) or "").lower()
    if (
        not filesystem
        or filesystem
        in {"nfs", "nfs4", "cifs", "smb3", "9p", "ceph", "fuse", "fuseblk"}
        or filesystem.startswith("fuse.")
    ):
        raise CleanuparrConfigurationError(
            "Cleanuparr state requires local storage, including when PostgreSQL is selected."
        )
    descriptor = None
    try:
        _harden_empty_managed_namespace(
            state, owner, data_root, declared_state=declared_state
        )
        descriptor = _open_state(state, owner, create=True, data_root=data_root)
        info = os.fstat(descriptor)
        if info.st_uid not in {os.geteuid(), owner[0]} or info.st_mode & 0o022:
            raise CleanuparrConfigurationError(
                "Cleanuparr state must be controller/service-owned without shared writes."
            )
        if (info.st_uid, info.st_gid) != owner:
            with os.scandir(descriptor) as entries:
                if next(entries, None) is not None:
                    raise CleanuparrConfigurationError(
                        "Existing Cleanuparr state has different ownership; preserve it for explicit review."
                    )
            os.fchown(descriptor, *owner)
            os.fchmod(descriptor, 0o700)
        created_tmp = False
        try:
            os.mkdir("tmp", 0o700, dir_fd=descriptor)
            created_tmp = True
        except FileExistsError:
            pass
        temporary = os.open(
            "tmp",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=descriptor,
        )
        try:
            if created_tmp:
                os.fchown(temporary, *owner)
            metadata = os.fstat(temporary)
            if metadata.st_uid != owner[0] or metadata.st_mode & 0o077:
                raise CleanuparrConfigurationError(
                    "Cleanuparr temporary state must be private and owned by its service identity."
                )
        finally:
            os.close(temporary)
        final = os.fstat(descriptor)
        check = _open_state(state, owner, data_root=data_root)
        try:
            bound = os.fstat(check)
            if (bound.st_dev, bound.st_ino) != (final.st_dev, final.st_ino):
                raise CleanuparrConfigurationError(
                    "Cleanuparr state changed during preparation."
                )
        finally:
            os.close(check)
    except OSError as error:
        raise CleanuparrConfigurationError(
            "Cannot safely prepare Cleanuparr state; existing files were retained."
        ) from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
    from utils.cleanuparr_postgres import (
        prepare_cleanuparr_database_config,
        cleanuparr_postgres_environment,
    )

    selected = {**config, **launch}
    validate_cleanuparr_native_listener(config, launch)
    prepare_cleanuparr_database_config(
        selected, controller_config.get("postgres") or {}
    )
    launch["env"] = cleanuparr_postgres_environment(
        selected, controller_config.get("postgres") or {}
    )
    return launch
