"""Keep Silo's native state, bootstrap secrets and database target together."""

from __future__ import annotations

from copy import deepcopy
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import stat
from urllib.parse import quote, urlsplit

import psycopg2

from utils.private_files import atomic_write_private_text, read_private_text

NATIVE_STATE_ROOT = Path("/var/lib/silo")
MANAGED_STATE_ALIAS = Path("/silo")
JELLYFIN_FFMPEG_DIR = "/usr/lib/jellyfin-ffmpeg"
NETWORK_FILESYSTEMS = {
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


class SiloConfigurationError(ValueError):
    """An existing Silo state or selected runtime cannot be used safely."""


def silo_paths(config):
    result = {}
    for field, fallback in (("runtime_dir", "/opt/silo"), ("config_dir", "/silo")):
        value = config.get(field, fallback)
        if (
            not isinstance(value, str)
            or not os.path.isabs(value)
            or "\x00" in value
            or ".." in Path(value).parts
            or os.path.realpath(value)
            in {"/", "/opt", "/usr", "/etc", "/var", "/data", "/mnt", "/config"}
        ):
            raise SiloConfigurationError(
                f"Silo {field} must name its own absolute directory."
            )
        result[field] = os.path.normpath(value)
    runtime, state = (
        os.path.realpath(result[key]) for key in ("runtime_dir", "config_dir")
    )
    if os.path.commonpath((runtime, state)) in {runtime, state}:
        raise SiloConfigurationError(
            "Silo runtime and persistent state must use separate directories."
        )
    return result


def silo_uses_managed_postgres(config):
    env = config.get("env") or {}
    generated = os.path.join(config.get("config_dir") or "/silo", ".database_url")
    file = str(env.get("DATABASE_URL_FILE") or "").strip()
    return (
        config.get("postgres_enabled", True) is True
        and not str(env.get("DATABASE_URL") or "").strip()
        and (not file or os.path.normpath(file) == os.path.normpath(generated))
    )


def silo_database_url(config, controller_config, *, regenerate_managed=False):
    """Resolve the exact native target for launch, health and backup consumers."""
    env = config.get("env") or {}
    direct = str(env.get("DATABASE_URL") or "").strip()
    file = str(env.get("DATABASE_URL_FILE") or "").strip()
    if direct and file:
        raise SiloConfigurationError(
            "Configure only one of DATABASE_URL and DATABASE_URL_FILE for Silo."
        )
    if file and not (regenerate_managed and silo_uses_managed_postgres(config)):
        direct = read_private_text(
            file,
            owner_ids=(controller_config.get("puid", os.geteuid()),),
            max_bytes=16384,
        ).strip()
    if not direct:
        if not silo_uses_managed_postgres(config):
            raise SiloConfigurationError(
                "Silo requires PostgreSQL; configure DATABASE_URL or DATABASE_URL_FILE."
            )
        pg = controller_config.get("postgres") or {}
        host = str(pg.get("host") or "127.0.0.1")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        direct = (
            f"postgresql://{quote(str(pg.get('user') or 'DUMB'), safe='')}:"
            f"{quote(str(pg.get('password') or 'postgres'), safe='')}@{host}:"
            f"{int(pg.get('port') or 5432)}/silo"
        )
    try:
        parsed = urlsplit(direct)
        port = parsed.port
    except ValueError:
        raise SiloConfigurationError(
            "Silo DATABASE_URL must identify a valid PostgreSQL endpoint."
        ) from None
    if (
        parsed.scheme not in {"postgres", "postgresql"}
        or not parsed.hostname
        or not parsed.path.strip("/")
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise SiloConfigurationError(
            "Silo DATABASE_URL must identify a PostgreSQL database."
        )
    return direct


def _port(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise SiloConfigurationError(
            "Silo listener ports must be integers between 1 and 65535."
        )
    return value


def silo_launch_config(config):
    paths = silo_paths(config)
    ports = [
        _port(config.get(key, default))
        for key, default in (
            ("port", 8070),
            ("jellyfin_port", 8071),
            ("audiobookshelf_port", 8072),
        )
    ]
    if len(set(ports)) != len(ports):
        raise SiloConfigurationError("Silo's three listener ports must be different.")
    env = deepcopy(config.get("env") or {})
    ffmpeg = (
        env.get("SILO_FFMPEG_PATH")
        or os.environ.get("SILO_FFMPEG_PATH")
        or shutil.which(
            "ffmpeg", path=JELLYFIN_FFMPEG_DIR + os.pathsep + os.environ.get("PATH", "")
        )
    )
    if not ffmpeg:
        raise SiloConfigurationError(
            "Silo requires FFmpeg; update or rebuild the DUMB image."
        )
    state = paths["config_dir"]
    cache_id = hashlib.sha256(os.path.realpath(state).encode()).hexdigest()[:12]
    cache = f"/tmp/dumb-silo-{cache_id}"
    levels = {
        "DEBUG": "debug",
        "INFO": "info",
        "WARN": "warn",
        "WARNING": "warn",
        "ERROR": "error",
        "CRITICAL": "error",
    }
    level = str(config.get("log_level") or "INFO").upper()
    if level not in levels:
        raise SiloConfigurationError(
            "Silo log_level must be DEBUG, INFO, WARNING, ERROR or CRITICAL."
        )
    env.setdefault("SILO_BACKUP_ENABLED", "true")
    env.update(
        {
            "MODE": "integrated",
            "PORT": str(ports[0]),
            "JF_PORT": str(ports[1]),
            "ABS_PORT": str(ports[2]),
            "POSTGRES_TUNE": "false",
            "SILO_ARTWORK_PATH": os.path.join(state, "artwork"),
            "SILO_PLUGIN_CACHE_DIR": os.path.join(state, "plugins"),
            "SILO_TRANSCODE_DIR": os.path.join(cache, "transcode"),
            "SILO_DOWNLOAD_ARTIFACT_DIR": os.path.join(cache, "downloads"),
            "SILO_FFMPEG_PATH": ffmpeg,
            "SILO_LOG_FORMAT": "json",
            "SILO_LOG_LEVEL": levels[level],
        }
    )
    return {
        **paths,
        "command": [os.path.join(paths["runtime_dir"], "silo"), "-env", "/dev/null"],
        "env": env,
    }


def _directory_chain(path, owner, *, create=False, private_leaf=False):
    """Pin a canonical directory through no-follow descriptor-relative opens."""
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts:
        raise SiloConfigurationError(
            "Silo directory anchors must be absolute canonical paths."
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    try:
        for index, part in enumerate(target.parts[1:], 1):
            created = False
            if create:
                try:
                    os.mkdir(
                        part,
                        mode=(
                            0o700
                            if private_leaf and index == len(target.parts) - 1
                            else 0o755
                        ),
                        dir_fd=descriptor,
                    )
                    created = True
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            if os.fstat(descriptor).st_uid not in {0, os.geteuid(), owner[0]}:
                raise SiloConfigurationError(
                    "Silo state requires parent directories owned by its controller or service."
                )
            if created and private_leaf and index == len(target.parts) - 1:
                if os.fstat(descriptor).st_uid != os.geteuid():
                    raise SiloConfigurationError(
                        "Silo's new state directory changed ownership before preparation."
                    )
                os.fchmod(descriptor, 0o700)
                if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o700:
                    raise SiloConfigurationError(
                        "Silo's new private state permissions could not be verified."
                    )
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _require_local_state(path):
    from utils.user_management import _filesystem_type

    filesystem = str(_filesystem_type(str(path)) or "").lower()
    if (
        not filesystem
        or filesystem in NETWORK_FILESYSTEMS
        or filesystem.startswith("fuse.")
    ):
        raise SiloConfigurationError(
            "Silo private runtime state must use local storage; media libraries may use network mounts."
        )


def _mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise SiloConfigurationError("Silo state mount identity is unavailable.")


def _harden_empty_managed_state(path, descriptor, owner, controller_config):
    """Repair only the empty, recognized leaf left by the legacy data mapper."""
    original = os.fstat(descriptor)
    if not original.st_mode & 0o022:
        return
    managed = Path(controller_config.get("data_root") or "/data").resolve() / "silo"
    if (
        path != managed
        or original.st_uid not in {os.geteuid(), owner[0]}
        or original.st_gid not in {os.getegid(), owner[1]}
        or stat.S_IMODE(original.st_mode) & 0o7000 not in {0, stat.S_ISGID}
        or stat.S_IMODE(original.st_mode) & 0o700 != 0o700
    ):
        return
    with os.scandir(descriptor) as entries:
        if next(entries, None) is not None:
            return
    attributes = os.listxattr(descriptor)
    if any(
        "acl" in name.lower() and name != "system.posix_acl_default"
        for name in attributes
    ):
        raise SiloConfigurationError(
            "Silo state has an access or unsupported ACL; review its dedicated directory before repair."
        )
    default_acl = (
        os.getxattr(descriptor, "system.posix_acl_default")
        if "system.posix_acl_default" in attributes
        else None
    )
    parent = _directory_chain(path.parent, owner)
    try:
        if _mount_id(parent) != _mount_id(descriptor):
            raise SiloConfigurationError(
                "Silo's mounted state root requires explicit permission review; automatic repair was refused."
            )
        bound = os.stat(path.name, dir_fd=parent, follow_symlinks=False)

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

        if stamp(bound) != stamp(original) or stamp(os.fstat(descriptor)) != stamp(
            original
        ):
            raise SiloConfigurationError(
                "Silo state identity changed before permission repair."
            )
        os.fchmod(descriptor, 0o700)
        with os.scandir(descriptor) as entries:
            if next(entries, None) is not None:
                raise SiloConfigurationError(
                    "Silo state became populated during permission repair; all existing files were preserved."
                )
        current = os.fstat(descriptor)
        bound = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (
            stat.S_IMODE(current.st_mode) != 0o700
            or (current.st_dev, current.st_ino, current.st_uid, current.st_gid)
            != (original.st_dev, original.st_ino, original.st_uid, original.st_gid)
            or (bound.st_dev, bound.st_ino) != (current.st_dev, current.st_ino)
            or _mount_id(parent) != _mount_id(descriptor)
            or (
                default_acl is not None
                and os.getxattr(descriptor, "system.posix_acl_default") != default_acl
            )
        ):
            raise SiloConfigurationError(
                "Silo's empty state directory hardening could not be verified; existing state was preserved."
            )
    finally:
        os.close(parent)


def _private_directory(path, owner, *, parent_fd=None):
    target = Path(path)
    with ExitStack() as stack:
        if parent_fd is None:
            parent_fd = _directory_chain(target.parent, owner, create=True)
            stack.callback(os.close, parent_fd)
        try:
            os.mkdir(target.name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        try:
            descriptor = os.open(
                target.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_fd,
            )
        except OSError:
            raise SiloConfigurationError(
                "Silo private state directories cannot be symbolic links or non-directories."
            ) from None
        stack.callback(os.close, descriptor)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in {os.geteuid(), owner[0]}
            or info.st_mode & 0o022
        ):
            raise SiloConfigurationError(
                "Silo state must be an owned directory without group or other writes."
            )
        if (info.st_uid, info.st_gid) != owner:
            os.fchown(descriptor, *owner)
        return target


def prepare_silo_configuration(config, controller_config):
    """Prepare private persistence after installation; never change live schemas."""
    launch = silo_launch_config(config)
    owner = (
        controller_config.get("puid", os.geteuid()),
        controller_config.get("pgid", os.getegid()),
    )
    state = Path(launch["config_dir"])
    if (
        state == MANAGED_STATE_ALIAS
        and os.path.ismount(controller_config.get("data_root") or "/data")
        and not state.is_symlink()
        and not os.path.ismount(state)
    ):
        raise SiloConfigurationError(
            "Silo's default state was not safely mapped to its data root. Preserve existing directories and review the mapping before starting."
        )
    native_exists = os.path.lexists(NATIVE_STATE_ROOT)
    if native_exists and os.path.realpath(NATIVE_STATE_ROOT) != os.path.realpath(state):
        raise SiloConfigurationError(
            "Existing /var/lib/silo state differs from config_dir; preserve and migrate it before starting Silo."
        )
    # The data-root mapper may supply the top-level /silo alias. Its target is
    # preserved; private child paths never follow an application-created link.
    if state.is_symlink():
        data_root = Path(controller_config.get("data_root") or "/data")
        declared_target = Path(
            os.path.abspath(os.path.join(state.parent, os.readlink(state)))
        )
        if state != MANAGED_STATE_ALIAS or declared_target != data_root / "silo":
            raise SiloConfigurationError(
                "Silo config_dir only permits its declared data-root alias; preserve unexpected symbolic links."
            )
        canonical_state = data_root.resolve() / "silo"
    else:
        canonical_state = state.parent.resolve() / state.name
    _require_local_state(canonical_state)
    state_fd = _directory_chain(canonical_state, owner, create=True, private_leaf=True)
    try:
        _harden_empty_managed_state(canonical_state, state_fd, owner, controller_config)
        return _prepare_silo_state(
            config,
            controller_config,
            launch,
            owner,
            state,
            state_fd,
            native_exists,
            canonical_state,
        )
    finally:
        os.close(state_fd)


def _prepare_silo_state(
    config,
    controller_config,
    launch,
    owner,
    state,
    state_fd,
    native_exists,
    canonical_state,
):
    state_info = os.fstat(state_fd)
    if state_info.st_uid not in {os.geteuid(), owner[0]} or state_info.st_mode & 0o022:
        raise SiloConfigurationError(
            "Silo config_dir must be owned and not group or other writable."
        )
    from utils.user_management import _filesystem_type

    filesystem = str(_filesystem_type(str(state)) or "").lower()
    if (
        not filesystem
        or filesystem in NETWORK_FILESYSTEMS
        or filesystem.startswith("fuse.")
    ):
        raise SiloConfigurationError(
            "Silo private runtime state must use local storage; media libraries may use network mounts."
        )
    for child in ("artwork", "plugins", "compat", "userdb"):
        _private_directory(state / child, owner, parent_fd=state_fd)
    for path in (
        launch["env"]["SILO_TRANSCODE_DIR"],
        launch["env"]["SILO_DOWNLOAD_ARTIFACT_DIR"],
    ):
        _private_directory(Path(path).parent, owner)
        _private_directory(path, owner)
    # Upstream still has a fixed SQLite user-state and compatibility-web root.
    # A single managed alias retains either backend and future native defaults.
    url = silo_database_url(config, controller_config, regenerate_managed=True)
    try:
        with psycopg2.connect(url, connect_timeout=5) as connection:
            with connection.cursor() as cursor:
                if connection.server_version < 160000:
                    raise SiloConfigurationError(
                        "This Silo integration requires PostgreSQL 16 or newer."
                    )
                if silo_uses_managed_postgres(config):
                    cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')"
                )
                if not cursor.fetchone()[0]:
                    raise SiloConfigurationError(
                        "Silo's selected database requires the pgvector extension."
                    )
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'server_settings')"
                )
                existing = cursor.fetchone()[0]
    except psycopg2.Error:
        raise SiloConfigurationError(
            "Silo's PostgreSQL database or pgvector extension could not be prepared; existing state was preserved."
        ) from None
    env = launch["env"]
    if env.get("SECRET_KEY") and env.get("SECRET_KEY_FILE"):
        raise SiloConfigurationError(
            "Configure only one of SECRET_KEY and SECRET_KEY_FILE for Silo."
        )
    key_path = state / ".secret_key"
    if not env.get("SECRET_KEY") and not env.get("SECRET_KEY_FILE"):
        if os.path.lexists(key_path):
            key = read_private_text(
                key_path, owner_ids=(owner[0],), max_bytes=4096
            ).strip()
        elif existing:
            raise SiloConfigurationError(
                "Silo's database already exists but its encryption key is missing; restore the original SECRET_KEY before starting."
            )
        else:
            key = secrets.token_urlsafe(48)
            atomic_write_private_text(key_path, key + "\n", owner=owner)
        if len(key) < 32:
            raise SiloConfigurationError(
                "Silo's existing encryption key is invalid; restore its original key."
            )
        env["SECRET_KEY_FILE"] = str(key_path)
    elif env.get("SECRET_KEY_FILE"):
        if (
            len(
                read_private_text(
                    env["SECRET_KEY_FILE"], owner_ids=(owner[0],), max_bytes=4096
                ).strip()
            )
            < 32
        ):
            raise SiloConfigurationError(
                "Silo SECRET_KEY_FILE must contain the original encryption key (at least 32 characters)."
            )
    elif len(str(env["SECRET_KEY"])) < 32:
        raise SiloConfigurationError(
            "Silo SECRET_KEY must contain at least 32 characters."
        )
    if existing and os.path.lexists(key_path):
        original_key = read_private_text(
            key_path, owner_ids=(owner[0],), max_bytes=4096
        ).strip()
        supplied_key = (
            str(env["SECRET_KEY"])
            if env.get("SECRET_KEY")
            else read_private_text(
                env["SECRET_KEY_FILE"], owner_ids=(owner[0],), max_bytes=4096
            ).strip()
        )
        if not secrets.compare_digest(original_key.encode(), supplied_key.encode()):
            raise SiloConfigurationError(
                "Silo's configured encryption key differs from its preserved original; restore the original key before starting."
            )
    if silo_uses_managed_postgres(config):
        db_file = state / ".database_url"
        atomic_write_private_text(db_file, url + "\n", owner=owner)
        env["DATABASE_URL_FILE"] = str(db_file)
        env.pop("DATABASE_URL", None)
    state_info = os.fstat(state_fd)
    if (state_info.st_uid, state_info.st_gid) != owner:
        os.fchown(state_fd, *owner)
    if not native_exists:
        NATIVE_STATE_ROOT.parent.mkdir(parents=True, exist_ok=True)
        NATIVE_STATE_ROOT.symlink_to(canonical_state, target_is_directory=True)
    return launch
