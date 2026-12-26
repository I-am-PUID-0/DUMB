from utils.config_loader import CONFIG_MANAGER as config
from utils.global_logger import logger
from utils.setup_storage import block_setup_storage
from utils.security_storage_marker import (
    SECURITY_MARKER,
    PENDING_MARKER,
    has_security_marker,
    note_relocated,
)
from utils.resource_limits import available_cpu_count
from utils.infinidysk_v2_state_permissions import repair_infinidysk_v2_state
from utils.runtime_install_state import validate_runtime_installations
from utils.cli_debrid_runtime import cli_battery_is_managed, prepare_cli_debrid_runtime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os
import time
import grp
import pwd
import subprocess
import shutil
import secrets
import stat
import json
import re

user_id = config.get("puid")
group_id = config.get("pgid")

NETWORK_FILESYSTEM_TYPES = {
    "9p",
    "ceph",
    "cifs",
    "davfs",
    "davfs2",
    "glusterfs",
    "lustre",
    "nfs",
    "nfs4",
    "smb3",
    "sshfs",
}
NETWORK_FILESYSTEM_WORKER_LIMIT = 16
MANAGED_CONFIG_MAX_ENTRIES = 100000
MANAGED_CONFIG_MAX_DEPTH = 64
PRIVATE_CONTROLLER_CONFIG_ENTRIES = frozenset(
    {
        ".dumb-setup",
        "installation-backups",
        "backup-storage",
        "silo-updates",
        "notice-preferences",
        "startup-notice-preferences",
        "cleanuparr-notice-preferences",
        "cleanuparr-native-signin-preferences",
    }
)
STRICT_CONTROLLER_CONFIG_ENTRIES = frozenset({"runtime-installations"})
CONTROLLER_OWNED_CONFIG_ENTRIES = (
    frozenset({"arr-postgres-migration", "migrations", ".dumb-security"})
    | PRIVATE_CONTROLLER_CONFIG_ENTRIES
    | STRICT_CONTROLLER_CONFIG_ENTRIES
)


def _controller_state_mount_id(descriptor):
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
        for line in handle.read(16384).splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split(":", 1)[1])
    raise ValueError("Mount identity is unavailable.")


def _controller_state_stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _validate_silo_receipt_record(descriptor, relative):
    """Recognize bounded native receipt bytes before repairing a legacy owner."""

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate Silo receipt field.")
            result[key] = value
        return result

    info = os.fstat(descriptor)
    if (
        len(relative) != 1
        or not re.fullmatch(r"[a-f0-9]{24}\.json", relative[0])
        or not stat.S_ISREG(info.st_mode)
        or not 0 < info.st_size <= 16384
    ):
        raise ValueError(
            "Silo recovery state must contain bounded flat native receipts."
        )
    try:
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            raw = handle.read(16385)
        if len(raw) != info.st_size or _controller_state_stamp(
            os.fstat(descriptor)
        ) != _controller_state_stamp(info):
            raise ValueError("Silo recovery state changed during validation.")
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
    except (ValueError, RecursionError):
        raise ValueError("Silo recovery receipt JSON is invalid or changed.") from None
    valid = (
        isinstance(value, dict)
        and type(value.get("format")) is int
        and value["format"] == 1
        and isinstance(value.get("status"), str)
        and value["status"]
        in {
            "prepared",
            "starting",
            "healthy",
            "activation_failed",
            "configuration_failed",
            "recovery_required",
        }
        and type(value.get("updated_at")) is int
        and 0 < value["updated_at"] < 2**63
        and isinstance(value.get("config_fingerprint"), str)
        and re.fullmatch(r"[a-f0-9]{64}", value["config_fingerprint"]) is not None
        and type(value.get("native_pre_migration_backup_enabled")) is bool
        and value.get("automatic_database_rollback") is False
        and isinstance(value.get("reason"), str)
        and len(value["reason"]) <= 1000
    )
    if valid:
        for key in ("config_dir", "runtime_dir"):
            path = value.get(key)
            if (
                not isinstance(path, str)
                or not os.path.isabs(path)
                or len(path) > 4096
                or "\x00" in path
                or ".." in path.split("/")
            ):
                valid = False
        for key in ("previous_commit_sha", "selected_commit_sha"):
            commit = value.get(key)
            if not isinstance(commit, str) or not re.fullmatch(
                r"(?:|[a-fA-F0-9]{40})", commit
            ):
                valid = False
    if not valid:
        raise ValueError(
            "Silo recovery receipt does not match its native writer format."
        )


def _repair_private_controller_tree(
    directory, owner_uid, owner_gid, managed_uid, managed_gid
):
    """Repair only fixed private controller state after a complete safe preflight.

    Old startup ownership traversal could assign these trees to the configured
    service UID. That known owner is eligible for migration; links, mounts,
    foreign owners, writable shared directories and shared payloads are not.
    Eligible directories may retain inherited read/search or SGID bits. Remove
    those bits only after the entire tree passes validation, then verify privacy.
    Record bytes and the SetupStore validation contract remain unchanged.
    Silo receipts additionally require their bounded flat native record format.
    Only the controller or the exact configured service identity is eligible
    for legacy ownership repair; receipt bytes and recovery holds are retained.
    """
    from utils.security_storage_marker import has_security_marker, note_relocated

    root_fd = -1
    parent_fd = -1
    rows = []
    silo_receipts = Path(directory).name == "silo-updates"
    allowed_uids = {owner_uid, managed_uid}
    allowed_gids = {owner_gid, managed_gid}

    registry = Path(directory).name == "backup-storage"
    setup = Path(directory).name == ".dumb-setup"
    legacy_parents = set()

    def inspect(descriptor, mount_id, relative=()):
        info = os.fstat(descriptor)
        kind = "Directory" if stat.S_ISDIR(info.st_mode) else "State file"
        if info.st_uid not in allowed_uids:
            raise ValueError(
                f"{kind} owner UID {info.st_uid} is not an eligible controller or configured service owner."
            )
        if info.st_gid not in allowed_gids:
            raise ValueError(
                f"{kind} owner GID {info.st_gid} is not an eligible controller or configured service group."
            )
        mode = stat.S_IMODE(info.st_mode)
        # Path.mkdir(parents=True) previously used 0777 for these implicit
        # parents. NAS ACLs can similarly broaden the registry directories.
        # Only a private controller root shields them from other users.
        if (
            (
                (setup and relative in {("connections",), ("transitions",)})
                or (
                    registry
                    and relative in {("profiles",), ("pending",), ("artifacts",)}
                )
            )
            and stat.S_ISDIR(info.st_mode)
            and mode & 0o022
            and mode & 0o700 == 0o700
            and (root_identity.st_uid, root_identity.st_gid) == (owner_uid, owner_gid)
            and root_identity.st_mode & 0o777 == 0o700
        ):
            legacy_parents.add(relative)
        if relative[:1] in legacy_parents and (info.st_uid, info.st_gid) != (
            owner_uid,
            owner_gid,
        ):
            raise ValueError(
                "Legacy setup storage must be controller-owned."
                if setup
                else "Backup registry repair requires controller-owned state."
            )
        if (
            relative not in legacy_parents
            and mode & 0o077
            and (not stat.S_ISDIR(info.st_mode) or mode & 0o022)
        ):
            raise ValueError(
                f"{kind} mode {mode:04o} grants group or other access; private controller state must remain private. "
                f"{Path(directory).joinpath(*relative)} requires {'0700' if stat.S_ISDIR(info.st_mode) else '0600'}."
            )
        special = mode & 0o7000
        if special and not (stat.S_ISDIR(info.st_mode) and special == stat.S_ISGID):
            raise ValueError(
                f"{kind} mode {mode:04o} has unsupported special permission bits."
            )
        if _controller_state_mount_id(descriptor) != mount_id:
            raise ValueError(
                "Private state crosses a mounted filesystem or its mount identity changed."
            )
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1 or info.st_size > 8 * 1024 * 1024:
                raise ValueError("Unsafe hard link or oversized state file.")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unsupported state file type.")
        return info

    def walk(descriptor, relative, depth, mount_id):
        if depth > 64 or len(rows) >= 10000:
            raise ValueError("Private state exceeds the supported traversal bound.")
        # Boot preflight also invokes this walker before the normal ownership
        # dispatcher. Never interpret relocated evidence as another tool's state.
        if has_security_marker(descriptor):
            note_relocated(descriptor)
            return
        info = inspect(descriptor, mount_id, relative)
        if silo_receipts and relative:
            _validate_silo_receipt_record(descriptor, relative)
        rows.append((relative, _controller_state_stamp(info)))
        if not stat.S_ISDIR(info.st_mode):
            return
        before = _controller_state_stamp(info)
        with os.scandir(descriptor) as entries:
            for entry in entries:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
                child = os.open(entry.name, flags, dir_fd=descriptor)
                try:
                    walk(
                        child,
                        relative + (entry.name,),
                        depth + 1,
                        mount_id,
                    )
                finally:
                    os.close(child)
        if before != _controller_state_stamp(os.fstat(descriptor)):
            raise ValueError("Private state changed during validation.")

    def open_relative(relative, mount_id):
        current = os.dup(root_fd)
        try:
            for index, part in enumerate(relative):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
                if index < len(relative) - 1:
                    flags |= os.O_DIRECTORY
                child = os.open(part, flags, dir_fd=current)
                os.close(current)
                current = child
                if _controller_state_mount_id(current) != mount_id:
                    raise ValueError("Private state mount changed.")
            return os.dup(current)
        finally:
            os.close(current)

    try:
        root_fd = os.open(
            directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        parent_fd = os.open(
            str(Path(directory).parent),
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
        )
        mount_id = _controller_state_mount_id(parent_fd)
        root_identity = os.fstat(root_fd)
        walk(root_fd, (), 0, mount_id)
        if not rows:  # The marked root was deliberately left untouched.
            return True, None
        # No ownership changes occur until every entry has passed preflight.
        for relative, expected in rows:
            descriptor = open_relative(relative, mount_id)
            try:
                info = inspect(descriptor, mount_id, relative)
                if _controller_state_stamp(info) != expected:
                    raise ValueError("Private state changed before ownership repair.")
                if (info.st_uid, info.st_gid) != (owner_uid, owner_gid):
                    os.fchown(descriptor, owner_uid, owner_gid)
                mode = stat.S_IMODE(info.st_mode)
                target_mode = mode & 0o700 if stat.S_ISDIR(info.st_mode) else mode
                if mode != target_mode:
                    os.fchmod(descriptor, target_mode)
                current = inspect(descriptor, mount_id)
                if (
                    (current.st_dev, current.st_ino, stat.S_IFMT(current.st_mode))
                    != (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))
                    or (current.st_uid, current.st_gid) != (owner_uid, owner_gid)
                    or stat.S_IMODE(current.st_mode) != target_mode
                ):
                    raise ValueError(
                        "Private controller state hardening could not be verified."
                    )
            finally:
                os.close(descriptor)
        bound = os.open(
            Path(directory).name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        try:
            current = inspect(bound, mount_id)
            if (
                (current.st_dev, current.st_ino)
                != (root_identity.st_dev, root_identity.st_ino)
                or (current.st_uid, current.st_gid) != (owner_uid, owner_gid)
                or stat.S_IMODE(current.st_mode)
                != stat.S_IMODE(root_identity.st_mode) & 0o700
                or _controller_state_mount_id(bound) != mount_id
                or _controller_state_mount_id(parent_fd) != mount_id
            ):
                raise ValueError(
                    "Private controller state directory was replaced during repair."
                )
        finally:
            os.close(bound)
        return True, None
    except (OSError, ValueError) as error:
        if setup:
            block_setup_storage(directory)
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        message = (
            f"Private controller state {Path(directory).name} requires review "
            f"(controller UID {owner_uid}, configured PUID {managed_uid}): {reason} "
            "Preserve existing records. Restore controller ownership only for "
            "reviewed private regular files, or recover a verified private backup; "
            "do not delete state or follow links."
        )
        logger.error("%s", message)
        return False, message
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)
        if root_fd >= 0:
            os.close(root_fd)


def _available_cpu_count():
    return available_cpu_count()


def validate_managed_user_ids(puid, pgid):
    invalid = []
    for name, value in (("PUID", puid), ("PGID", pgid)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            invalid.append(f"{name}={value!r}")

    if invalid:
        raise ValueError(
            "PUID and PGID must be positive integers greater than 0; "
            "UID/GID 0 would run managed services with root privileges "
            f"(invalid: {', '.join(invalid)})."
        )


def _generate_user_password():
    return secrets.token_urlsafe(18)


def _hash_user_password(user_password):
    result = subprocess.run(
        ["openssl", "passwd", "-6", "-stdin"],
        input=user_password,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _set_user_password(username, hashed_password):
    subprocess.run(["usermod", "-p", hashed_password, username], check=True)


def _preserve_monitor_storage(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
    try:
        if has_security_marker(fd):
            note_relocated(fd)
            return True
        return False
    finally:
        os.close(fd)


def chown_single(path, user_id, group_id):
    try:
        stat_info = os.stat(path, follow_symlinks=False)
        if stat_info.st_uid == user_id and stat_info.st_gid == group_id:
            return True, None
        if (
            stat.S_ISDIR(stat_info.st_mode)
            and not stat_info.st_mode & 0o077
            and _preserve_monitor_storage(path)
        ):
            return True, None
        if stat.S_ISREG(stat_info.st_mode) and stat_info.st_nlink > 1:
            raise ValueError(f"Refusing to change shared file ownership: {path}")
        os.chown(path, user_id, group_id, follow_symlinks=False)
        updated_stat = os.stat(path, follow_symlinks=False)
        if (
            not os.path.samestat(stat_info, updated_stat)
            or updated_stat.st_uid != user_id
            or updated_stat.st_gid != group_id
        ):
            raise OSError(
                f"filesystem kept ownership {updated_stat.st_uid}:{updated_stat.st_gid}"
            )
        return True, None
    except FileNotFoundError:
        return True, None
    except Exception as error:
        message = f"Error changing ownership of '{path}': {error}"
        logger.error(message)
        raise RuntimeError(message) from error


def _decode_mountinfo_path(value):
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _filesystem_type(path):
    resolved = os.path.realpath(path)
    best_match = None
    best_type = None
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as mountinfo:
            for line in mountinfo:
                left, separator, right = line.rstrip("\n").partition(" - ")
                if not separator:
                    continue
                left_fields = left.split()
                right_fields = right.split()
                if len(left_fields) < 5 or not right_fields:
                    continue
                mount_point = os.path.realpath(_decode_mountinfo_path(left_fields[4]))
                try:
                    inside_mount = (
                        os.path.commonpath([resolved, mount_point]) == mount_point
                    )
                except ValueError:
                    continue
                if inside_mount and (
                    best_match is None or len(mount_point) > len(best_match)
                ):
                    best_match = mount_point
                    best_type = right_fields[0].lower()
    except OSError:
        return None
    return best_type


def get_dynamic_workers(directory=None):
    available = _available_cpu_count()
    if directory is None:
        return available
    filesystem_type = _filesystem_type(directory)
    if filesystem_type is None or filesystem_type in NETWORK_FILESYSTEM_TYPES:
        return min(available, NETWORK_FILESYSTEM_WORKER_LIMIT)
    if filesystem_type.startswith("fuse."):
        return min(available, NETWORK_FILESYSTEM_WORKER_LIMIT)
    return available


def _mounted_paths():
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        return {_decode_mountinfo_path(line.split()[4]) for line in mounts}


def _chown_discovered_entry(path, user_id, group_id):
    try:
        success, error = chown_single(path, user_id, group_id)
        if not success:
            raise OSError(error or f"Ownership could not be verified for {path}.")
    except FileNotFoundError:
        # SQLite can unlink WAL/SHM sidecars between enumeration and repair.
        # A replacement, inaccessible path or missing required root is not OK.
        try:
            os.lstat(path)
        except FileNotFoundError:
            return
        raise


def chown_recursive(
    directory, user_id, group_id, *, allow_mounted_root_descendants=False
):
    """Repair descendants, optionally beneath a root mount checked by the caller."""
    try:
        try:
            root_stat = os.lstat(directory)
        except FileNotFoundError:
            return True, None
        if stat.S_ISLNK(root_stat.st_mode):
            return chown_single(directory, user_id, group_id)

        root_path = os.path.normpath(os.path.abspath(directory))
        mounted_paths = {
            os.path.normpath(os.path.abspath(path)) for path in _mounted_paths()
        }
        if root_path in mounted_paths and not allow_mounted_root_descendants:
            if (root_stat.st_uid, root_stat.st_gid) == (user_id, group_id):
                return True, None
            return False, (
                f"Mounted path '{directory}' must be owned on the host by "
                f"{user_id}:{group_id}; no ownership change was attempted."
            )

        max_workers = get_dynamic_workers(directory)
        start_time = time.time()
        logger.debug(
            "Using %s workers for chown operation on %s",
            max_workers,
            _filesystem_type(directory) or "unknown filesystem",
        )
        ownership_errors = []
        submitted = 0
        pending = []

        def finish_pending():
            nonlocal pending
            for entry_path, future in pending:
                try:
                    success, error = future.result()
                except Exception as worker_error:
                    ownership_errors.append(
                        f"Error changing ownership of '{entry_path}': {worker_error}"
                    )
                    continue
                if not success:
                    ownership_errors.append(
                        error or f"Ownership could not be verified for '{entry_path}'."
                    )
            pending = []

        def record_walk_error(error):
            ownership_errors.append(str(error))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for root, dirs, files in os.walk(
                directory, followlinks=False, onerror=record_walk_error
            ):
                root_abs = os.path.normpath(os.path.abspath(root))
                if root_abs in mounted_paths and not (
                    allow_mounted_root_descendants and root_abs == root_path
                ):
                    dirs[:] = []
                    continue
                if (
                    SECURITY_MARKER in files or PENDING_MARKER in files
                ) and _preserve_monitor_storage(root):
                    dirs[:] = []
                    continue
                safe_dirs = []
                for name in dirs:
                    entry_path = os.path.join(root, name)
                    entry_abs = os.path.normpath(os.path.abspath(entry_path))
                    if entry_abs in mounted_paths:
                        continue
                    safe_dirs.append(name)
                    pending.append(
                        (
                            entry_path,
                            executor.submit(
                                chown_single, entry_path, user_id, group_id
                            ),
                        )
                    )
                    submitted += 1
                    if len(pending) >= max_workers * 4:
                        finish_pending()
                dirs[:] = safe_dirs
                for name in files:
                    entry_path = os.path.join(root, name)
                    if os.path.normpath(os.path.abspath(entry_path)) in mounted_paths:
                        continue
                    pending.append(
                        (
                            entry_path,
                            executor.submit(
                                chown_single, entry_path, user_id, group_id
                            ),
                        )
                    )
                    submitted += 1
                    if len(pending) >= max_workers * 4:
                        finish_pending()

            pending.append(
                (directory, executor.submit(chown_single, directory, user_id, group_id))
            )
            submitted += 1
            finish_pending()

        end_time = time.time()
        logger.debug(
            "chown_recursive for %s checked %s entries in %.2f seconds",
            directory,
            submitted,
            end_time - start_time,
        )
        if ownership_errors:
            details = "; ".join(str(error) for error in ownership_errors[:10])
            if len(ownership_errors) > 10:
                details += f"; and {len(ownership_errors) - 10} more error(s)"
            message = (
                f"Could not ensure ownership under '{directory}' for "
                f"{len(ownership_errors)} item(s): {details}"
            )
            logger.error(message)
            return False, message
        return True, None
    except Exception as error:
        return False, f"Error changing ownership of '{directory}': {error}"


def _require_ownership(operation_result, path):
    success, error = operation_result
    if not success:
        raise RuntimeError(error or f"Could not ensure managed ownership of '{path}'.")


def _chown_config_entry_at(directory_fd, name, user_id, group_id, config_mount_id):
    try:
        entry_fd = os.open(
            name,
            os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        return
    try:
        entry_mount_id = _controller_state_mount_id(entry_fd)
        info = os.fstat(entry_fd)
    finally:
        os.close(entry_fd)
    if entry_mount_id != config_mount_id:
        if info.st_uid != user_id or info.st_gid != group_id:
            raise ValueError(
                f"Nested mount '{name}' is owned by "
                f"{info.st_uid}:{info.st_gid}; "
                f"set its ownership on the host to {user_id}:{group_id}."
            )
        logger.debug(
            "Skipping nested config mount %s; " "its ownership is managed by the host.",
            name,
        )
        return
    if info.st_uid == user_id and info.st_gid == group_id:
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise ValueError(f"Refusing to change shared file ownership: {name}")
    os.chown(
        name,
        user_id,
        group_id,
        dir_fd=directory_fd,
        follow_symlinks=False,
    )
    updated = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if updated.st_uid != user_id or updated.st_gid != group_id:
        raise OSError(f"filesystem kept ownership {updated.st_uid}:{updated.st_gid}")


def _reconcile_managed_config_tree(directory, user_id, group_id, config_mount_id):
    """Repair managed config ownership without following links or nested mounts."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        try:
            root_stat = os.lstat(directory)
        except FileNotFoundError:
            return True, None
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            entry_fd = os.open(
                directory,
                os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
            )
            try:
                entry_mount_id = _controller_state_mount_id(entry_fd)
                entry_info = os.fstat(entry_fd)
            finally:
                os.close(entry_fd)
            if entry_mount_id != config_mount_id:
                if entry_info.st_uid != user_id or entry_info.st_gid != group_id:
                    raise ValueError(
                        "Nested mount is owned by "
                        f"{entry_info.st_uid}:{entry_info.st_gid}; "
                        f"set its ownership on the host to {user_id}:{group_id}."
                    )
                logger.debug(
                    "Skipping nested config mount %s; "
                    "its ownership is managed by the host.",
                    directory,
                )
                return True, None
            return chown_single(directory, user_id, group_id)

        root_fd = os.open(directory, flags)
        try:
            entry_mount_id = _controller_state_mount_id(root_fd)
            root_info = os.fstat(root_fd)
        finally:
            os.close(root_fd)
        if entry_mount_id != config_mount_id:
            if root_info.st_uid != user_id or root_info.st_gid != group_id:
                raise ValueError(
                    "Nested mount is owned by "
                    f"{root_info.st_uid}:{root_info.st_gid}; "
                    f"set its ownership on the host to {user_id}:{group_id}."
                )
            logger.debug(
                "Skipping nested config mount %s; "
                "its ownership is managed by the host.",
                directory,
            )
            return True, None

        checked = 0
        repaired = 0
        depth_skipped = 0
        entry_limit_reached = False

        for current_root, directories, files, directory_fd in os.fwalk(
            directory, topdown=True, follow_symlinks=False
        ):
            if _controller_state_mount_id(directory_fd) != config_mount_id:
                raise ValueError("Config mount changed during ownership repair.")
            # A service owning the configuration parent can rename a private
            # directory. Check the opened object before changing any ownership.
            if has_security_marker(directory_fd):
                if note_relocated(directory_fd):
                    logger.error(
                        "Relocated private security state was preserved. Review the monitoring store before restarting."
                    )
                else:
                    logger.warning(
                        "An interrupted security initialization was preserved; it does not supersede the active policy."
                    )
                directories[:] = []
                continue
            relative_root = os.path.relpath(current_root, directory)
            depth = 0 if relative_root == "." else relative_root.count(os.sep) + 1
            if depth > MANAGED_CONFIG_MAX_DEPTH:
                # Bound one startup's work without making a large but otherwise
                # usable installation fail to start. fwalk will not descend
                # further into this branch; other siblings remain checkable.
                directories[:] = []
                depth_skipped += 1
                continue
            if relative_root == ".":
                if checked >= MANAGED_CONFIG_MAX_ENTRIES:
                    entry_limit_reached = True
                    break
                checked += 1
            info = os.fstat(directory_fd)
            if info.st_uid != user_id or info.st_gid != group_id:
                os.fchown(directory_fd, user_id, group_id)
                updated = os.fstat(directory_fd)
                if updated.st_uid != user_id or updated.st_gid != group_id:
                    raise OSError(
                        f"filesystem kept ownership {updated.st_uid}:{updated.st_gid}"
                    )
                repaired += 1

            # The installer owns this cache, including shared pnpm store inodes.
            # Leave sibling application caches under normal ownership checks.
            if (
                relative_root == "."
                and Path(directory).name == ".cache"
                and "dumb" in directories
            ):
                directories.remove("dumb")

            for name in tuple(directories):
                if checked >= MANAGED_CONFIG_MAX_ENTRIES:
                    entry_limit_reached = True
                    break
                checked += 1
                child_info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISLNK(child_info.st_mode) or not stat.S_ISDIR(
                    child_info.st_mode
                ):
                    directories.remove(name)
                    _chown_config_entry_at(
                        directory_fd, name, user_id, group_id, config_mount_id
                    )
                    continue

                child_fd = os.open(name, flags, dir_fd=directory_fd)
                try:
                    child_mount_id = _controller_state_mount_id(child_fd)
                    child_info = os.fstat(child_fd)
                finally:
                    os.close(child_fd)
                if child_mount_id != config_mount_id:
                    directories.remove(name)
                    if child_info.st_uid != user_id or child_info.st_gid != group_id:
                        raise ValueError(
                            f"Nested mount '{os.path.join(current_root, name)}' "
                            f"is owned by {child_info.st_uid}:{child_info.st_gid}; "
                            f"set its ownership on the host to {user_id}:{group_id}."
                        )
                    logger.debug(
                        "Skipping nested config mount %s; "
                        "its ownership is managed by the host.",
                        os.path.join(current_root, name),
                    )

            if entry_limit_reached:
                directories[:] = []
                break

            for name in files:
                if checked >= MANAGED_CONFIG_MAX_ENTRIES:
                    entry_limit_reached = True
                    break
                checked += 1
                _chown_config_entry_at(
                    directory_fd, name, user_id, group_id, config_mount_id
                )

            if entry_limit_reached:
                directories[:] = []
                break

        if depth_skipped:
            logger.warning(
                "Config ownership check for %s skipped %s branch(es) deeper than %s levels.",
                directory,
                depth_skipped,
                MANAGED_CONFIG_MAX_DEPTH,
            )
        if entry_limit_reached:
            logger.warning(
                "Config ownership check for %s stopped after %s entries; remaining entries were left unchanged.",
                directory,
                checked,
            )

        logger.debug(
            "Config ownership check for %s checked %s entries and repaired %s.",
            directory,
            checked,
            repaired,
        )
        return True, None
    except Exception as error:
        return False, f"Error repairing startup ownership of '{directory}': {error}"


def _repair_controller_owned_tree(directory, owner_uid, owner_gid):
    """Restore one fixed private controller tree without following links."""

    try:
        root_stat = os.lstat(directory)
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            return (
                False,
                f"Controller-owned path '{directory}' is not a real directory.",
            )
        if Path(directory).name == "arr-postgres-migration":
            from utils.migration_history_permissions import (
                harden_legacy_migration_history,
            )

            success, error = harden_legacy_migration_history(
                directory, owner_uid, owner_gid
            )
            if not success:
                return False, error
        root_device = root_stat.st_dev
        pending = [directory]
        checked = 0
        repaired = 0
        while pending:
            current = pending.pop()
            current_stat = os.lstat(current)
            if (
                stat.S_ISLNK(current_stat.st_mode)
                or current_stat.st_dev != root_device
                or (current != directory and os.path.ismount(current))
            ):
                return (
                    False,
                    f"Controller-owned tree '{directory}' contains an unsafe link or mount.",
                )
            if stat.S_ISDIR(current_stat.st_mode):
                if _preserve_monitor_storage(current):
                    continue
                with os.scandir(current) as entries:
                    pending.extend(entry.path for entry in entries)
            elif not stat.S_ISREG(current_stat.st_mode):
                return (
                    False,
                    f"Controller-owned tree '{directory}' contains an unsupported entry.",
                )
            if (current_stat.st_uid, current_stat.st_gid) != (owner_uid, owner_gid):
                os.chown(current, owner_uid, owner_gid, follow_symlinks=False)
                repaired += 1
            checked += 1
        logger.debug(
            "Controller ownership check for %s checked %s entries and repaired %s.",
            directory,
            checked,
            repaired,
        )
        return True, None
    except Exception as error:
        return False, f"Error repairing controller ownership of '{directory}': {error}"


def chown_startup_directory(
    directory,
    user_id,
    group_id,
    *,
    controller_owned_entries=(),
    controller_uid=None,
    controller_gid=None,
):
    """Verify and repair managed config ownership, including nested entries."""
    try:
        os.makedirs(directory, exist_ok=True)
        root_owned, ownership_error = chown_single(directory, user_id, group_id)
        if not root_owned:
            return False, ownership_error
        config_fd = os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        try:
            config_mount_id = _controller_state_mount_id(config_fd)
        finally:
            os.close(config_fd)
        controller_owned_entries = frozenset(controller_owned_entries or ())
        controller_uid = os.geteuid() if controller_uid is None else controller_uid
        controller_gid = os.getegid() if controller_gid is None else controller_gid
        repaired = []
        skipped = 0
        mounted_paths = _mounted_paths()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name in controller_owned_entries:
                    if entry.name == ".dumb-security":
                        # Optional, controller-private evidence. Never adopt an
                        # untrusted tree or block startup; its store checks access.
                        skipped += 1
                        continue
                    # The parent owner can also rename a security store to an
                    # unused controller entry. Check before *any* special repair.
                    if entry.is_dir(
                        follow_symlinks=False
                    ) and _preserve_monitor_storage(entry.path):
                        skipped += 1
                        continue
                    if entry.name in STRICT_CONTROLLER_CONFIG_ENTRIES:
                        # Executable authority is never eligible for legacy
                        # service-user adoption or generic ownership repair.
                        success, error = validate_runtime_installations(
                            directory, controller_uid, controller_gid
                        )
                    elif entry.name == "migrations":
                        # This mixed tree includes retained service databases.
                        # Never recursively assign it to either identity.
                        success, error = repair_infinidysk_v2_state(
                            directory,
                            controller_uid,
                            controller_gid,
                            user_id,
                            group_id,
                        )
                    elif entry.name in PRIVATE_CONTROLLER_CONFIG_ENTRIES:
                        success, error = _repair_private_controller_tree(
                            entry.path,
                            controller_uid,
                            controller_gid,
                            user_id,
                            group_id,
                        )
                    else:
                        success, error = _repair_controller_owned_tree(
                            entry.path, controller_uid, controller_gid
                        )
                    if not success and entry.name != ".dumb-setup":
                        return False, error
                    # Failed setup preflight already blocked its readers and
                    # writers. Never pass that tree to ordinary service chown.
                    skipped += 1
                    continue
                try:
                    stat_info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                success, error = _reconcile_managed_config_tree(
                    entry.path, user_id, group_id, config_mount_id
                )
                if not success:
                    return False, error
                if stat_info.st_uid == user_id and stat_info.st_gid == group_id:
                    skipped += 1
                else:
                    repaired.append(entry.path)
        logger.debug(
            "Startup ownership check for %s checked %s top-level entries "
            "and repaired %s.",
            directory,
            skipped,
            len(repaired),
        )
        return True, None
    except Exception as error:
        return False, f"Error checking startup ownership of '{directory}': {error}"


def is_mount(path):
    return os.path.ismount(path)


def _prepare_silo_data_alias(original_path, data_path):
    """Create only private, empty Silo state; never adopt legacy contents."""
    if is_mount(original_path):
        logger.info("Preserving Silo's directly mounted state directory.")
        return
    original = Path(original_path)
    target = Path(data_path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    allowed_owners = {os.geteuid(), user_id}
    original_fd = target_parent_fd = target_fd = -1
    try:
        original_fd = os.open(original.parent, flags)
        try:
            previous = os.stat(original.name, dir_fd=original_fd, follow_symlinks=False)
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if stat.S_ISLNK(previous.st_mode):
                declared = os.readlink(original.name, dir_fd=original_fd)
                if os.path.abspath(os.path.join(original.parent, declared)) != str(
                    target.absolute()
                ):
                    raise ValueError(
                        "Silo has an unexpected state alias; preserve it for review."
                    )
            elif stat.S_ISDIR(previous.st_mode) and previous.st_uid in allowed_owners:
                descriptor = os.open(original.name, flags, dir_fd=original_fd)
                try:
                    if os.listdir(descriptor):
                        raise ValueError(
                            "Existing Silo state requires an explicit migration; original contents were preserved."
                        )
                finally:
                    os.close(descriptor)
            else:
                raise ValueError(
                    "Silo's original state is not an owned empty directory or declared alias."
                )

        target_parent_fd = os.open(target.parent, flags)
        created = False
        try:
            os.mkdir(target.name, mode=0o700, dir_fd=target_parent_fd)
            created = True
        except FileExistsError:
            pass
        target_fd = os.open(target.name, flags, dir_fd=target_parent_fd)
        info = os.fstat(target_fd)
        if info.st_uid not in allowed_owners:
            raise ValueError(
                "Silo's mapped state has an unexpected owner; existing state was preserved."
            )
        if created:
            # An inherited default ACL ignores umask, and SGID may be inherited.
            # Set the requested leaf owner and exact mode without touching its parent.
            if (info.st_uid, info.st_gid) != (user_id, group_id):
                os.fchown(target_fd, user_id, group_id)
            os.fchmod(target_fd, 0o700)
            info = os.fstat(target_fd)
            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
                user_id,
                group_id,
                0o700,
            ):
                raise ValueError(
                    "Silo's new private state permissions could not be verified."
                )
        bound = os.stat(target.name, dir_fd=target_parent_fd, follow_symlinks=False)
        if (bound.st_dev, bound.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError("Silo's mapped state changed during preparation.")
        if previous is not None and stat.S_ISLNK(previous.st_mode):
            return
        if previous is not None:
            current = os.stat(original.name, dir_fd=original_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_uid) != (
                previous.st_dev,
                previous.st_ino,
                previous.st_uid,
            ):
                raise ValueError("Silo's original state changed during preparation.")
            os.rmdir(original.name, dir_fd=original_fd)
        os.symlink(str(target), original.name, dir_fd=original_fd)
    finally:
        for descriptor in (target_fd, target_parent_fd, original_fd):
            if descriptor >= 0:
                os.close(descriptor)


def _prepare_chaptarr_data_alias(original_path, data_path):
    """Use the anchored private-state mapper; never migrate or chown a populated tree."""
    try:
        _prepare_silo_data_alias(original_path, data_path)
    except (OSError, ValueError) as error:
        raise ValueError(str(error).replace("Silo", "Chaptarr")) from error


def migrate_and_symlink(
    original_path, data_path, *, private_silo=False, private_cleanuparr=False
):
    try:
        if private_cleanuparr:
            try:
                _prepare_silo_data_alias(original_path, data_path)
            except (OSError, ValueError) as error:
                raise ValueError(str(error).replace("Silo", "Cleanuparr")) from error
            return
        if private_silo:
            _prepare_silo_data_alias(original_path, data_path)
            return
        if not os.path.exists(data_path):
            os.makedirs(data_path, exist_ok=True)
            logger.debug(f"Created data path: {data_path}")
            _require_ownership(chown_recursive(data_path, user_id, group_id), data_path)

        def empty_dir(path):
            return not os.path.exists(path) or (
                os.path.isdir(path) and not os.listdir(path)
            )

        if (
            os.path.exists(original_path)
            and not os.path.islink(original_path)
            and not empty_dir(original_path)
        ):
            if not os.listdir(data_path):
                logger.info(f"Migrating data from {original_path} → {data_path}")
                try:
                    shutil.copytree(
                        original_path, data_path, dirs_exist_ok=True, symlinks=True
                    )
                    _require_ownership(
                        chown_recursive(data_path, user_id, group_id), data_path
                    )
                    original_size = sum(
                        os.path.getsize(os.path.join(root, file))
                        for root, _, files in os.walk(original_path)
                        for file in files
                    )
                    data_size = sum(
                        os.path.getsize(os.path.join(root, file))
                        for root, _, files in os.walk(data_path)
                        for file in files
                    )
                    if original_size != data_size:
                        raise Exception(
                            f"Data size mismatch: {original_size} bytes in original, {data_size} bytes in data path"
                        )
                    logger.debug(
                        f"Data migration successful: {original_path} (bytes: {original_size}) → {data_path} (bytes: {data_size})"
                    )
                except Exception as e:
                    logger.error(
                        f"Error copying data from {original_path} to {data_path}: {e}"
                    )
                    raise
            else:
                logger.debug(f"{data_path} already has content, skipping copy")

        if is_mount(original_path):
            logger.info(
                f"Cannot symlink {original_path} → {data_path} because it is a mount. Remove the mount in Docker Compose to complete migration."
            )
            return

        if os.path.exists(original_path) and not os.path.islink(original_path):
            shutil.rmtree(original_path)
            logger.debug(f"Removed original path: {original_path}")

        if not os.path.exists(original_path):
            os.makedirs(os.path.dirname(original_path), exist_ok=True)
            os.symlink(data_path, original_path)
            if (
                os.path.islink(original_path)
                and os.readlink(original_path) == data_path
            ):
                logger.debug(f"Created symlink: {original_path} → {data_path}")
            else:
                raise Exception(
                    f"Failed to create symlink: {original_path} → {data_path}"
                )

    except Exception as e:
        raise RuntimeError(
            f"Migration failed for {original_path} to {data_path}: {e}"
        ) from e


def cleanup_broken_symlinks(directory):
    if not os.path.exists(directory):
        return
    for item in os.listdir(directory):
        path = os.path.join(directory, item)
        if os.path.islink(path) and not os.path.exists(os.readlink(path)):
            try:
                os.unlink(path)
                logger.debug(f"Removed broken symlink: {path}")
            except Exception as e:
                logger.warning(f"Failed to remove broken symlink: {path}: {e}")


def _prepare_managed_cli_runtime():
    cli = config.get("cli_debrid", {}) or {}
    battery = config.get("cli_battery", {}) or {}
    if not isinstance(cli, dict) or not isinstance(battery, dict):
        return
    if not (
        cli.get("enabled")
        or (battery.get("enabled") and cli_battery_is_managed(cli, battery))
    ):
        return
    # Fresh/custom checkouts are installed later. Their mandatory post-extract
    # and prelaunch checks create the data alias once the runtime exists.
    if not Path(cli.get("config_dir") or "/cli_debrid").is_dir():
        return
    success, error = prepare_cli_debrid_runtime(
        cli, config.get("data_root", "/data"), user_id, group_id
    )
    if not success:
        raise RuntimeError(error)


def _major_migration_recovery_pending():
    from utils.infinidysk_migration_admission import infinidysk_major_recovery_pending

    return infinidysk_major_recovery_pending()


def migrate_symlinks():
    data_root = str(config.get("data_root")) or "/data"
    logger.debug(f"Data root for symlinks: {data_root}")
    try:
        if is_mount(data_root):
            _prepare_managed_cli_runtime()
            cleanup_broken_symlinks(data_root)

            symlink_map = [
                ("/zurg/RD", os.path.join(data_root, "zurg_RD")),
                ("/riven/backend/data", os.path.join(data_root, "riven")),
                ("/postgres_data", os.path.join(data_root, "postgres")),
                ("/pgadmin/data", os.path.join(data_root, "pgadmin")),
                ("/zilean/app/data", os.path.join(data_root, "zilean")),
                ("/phalanx_db/data", os.path.join(data_root, "phalanx_db")),
                ("/decypharr", os.path.join(data_root, "decypharr")),
                ("/plex", os.path.join(data_root, "plex")),
                ("/tautulli", os.path.join(data_root, "tautulli")),
                ("/bazarr", os.path.join(data_root, "bazarr")),
                ("/seerr", os.path.join(data_root, "seerr")),
                ("/jellyfin", os.path.join(data_root, "jellyfin")),
                ("/silo", os.path.join(data_root, "silo")),
                ("/emby", os.path.join(data_root, "emby")),
                ("/sonarr", os.path.join(data_root, "sonarr")),
                ("/radarr", os.path.join(data_root, "radarr")),
                ("/sportarr", os.path.join(data_root, "sportarr")),
                ("/lidarr", os.path.join(data_root, "lidarr")),
                ("/prowlarr", os.path.join(data_root, "prowlarr")),
                ("/readarr", os.path.join(data_root, "readarr")),
                ("/whisparr", os.path.join(data_root, "whisparr")),
                ("/traefik", os.path.join(data_root, "traefik")),
                (
                    "/traefik-proxy-admin",
                    os.path.join(data_root, "traefik_proxy_admin"),
                ),
                ("/cloudflared", os.path.join(data_root, "cloudflared")),
                ("/neutarr", os.path.join(data_root, "neutarr")),
                ("/cleanuparr", os.path.join(data_root, "cleanuparr")),
                ("/profilarr", os.path.join(data_root, "profilarr")),
                ("/pulsarr", os.path.join(data_root, "pulsarr")),
                ("/maintainerr", os.path.join(data_root, "maintainerr")),
                ("/kometa", os.path.join(data_root, "kometa")),
                ("/aiostreams", os.path.join(data_root, "aiostreams")),
                ("/audiobookshelf", os.path.join(data_root, "audiobookshelf")),
                ("/chaptarr", os.path.join(data_root, "chaptarr")),
                ("/sabnzbd", os.path.join(data_root, "sabnzbd")),
                ("/mediastorm", os.path.join(data_root, "mediastorm")),
                ("/altmount", os.path.join(data_root, "altmount")),
            ]

            legacy_nzbdav_data = os.path.join(data_root, "nzbdav")
            infinidysk_config = config.get("infinidysk") or {}
            configured_root = str(infinidysk_config.get("config_dir") or "")
            legacy_namespace = (
                config.uses_legacy_infinidysk_identity()
                or configured_root == "/nzbdav"
                or configured_root.startswith("/nzbdav/")
                or os.path.lexists("/nzbdav")
                or os.path.exists(legacy_nzbdav_data)
            )
            if (
                str(infinidysk_config.get("runtime_generation") or "1") == "2"
                or _major_migration_recovery_pending()
            ):
                # A low-space job may deliberately leave this legacy source
                # absent. Recreating it here would obstruct archive recovery.
                logger.debug(
                    "Preserving legacy InfiniDysk paths during native/recovery boot."
                )
            elif legacy_namespace:
                # Existing installations keep this root until a guarded full
                # namespace migration is available and explicitly selected.
                symlink_map.append(("/nzbdav", legacy_nzbdav_data))
            else:
                symlink_map.append(
                    ("/infinidysk", os.path.join(data_root, "infinidysk"))
                )

            for original_path, data_path in symlink_map:
                if original_path == "/chaptarr":
                    try:
                        _prepare_chaptarr_data_alias(original_path, data_path)
                    except (OSError, ValueError, RuntimeError) as error:
                        logger.warning(
                            "Chaptarr state mapping requires review: %s", error
                        )
                    continue
                if original_path == "/silo":
                    try:
                        migrate_and_symlink(original_path, data_path, private_silo=True)
                    except (OSError, ValueError, RuntimeError) as error:
                        # Silo may be disabled. Preserve questionable state and let
                        # its selected-service launch guard reject an unsafe alias.
                        logger.warning("Silo state mapping requires review: %s", error)
                    continue
                if original_path == "/cleanuparr":
                    try:
                        migrate_and_symlink(
                            original_path, data_path, private_cleanuparr=True
                        )
                    except (OSError, ValueError, RuntimeError) as error:
                        logger.warning(
                            "Cleanuparr state mapping requires review: %s", error
                        )
                    continue
                migrate_and_symlink(original_path, data_path)
        else:
            logger.warning(
                f"Data root {data_root} is not a mount. Skipping symlink migration."
            )
    except Exception as e:
        logger.error(f"Error during symlink migration: {e}")
        raise


def ensure_gpu_group_membership(username):
    """Grant the managed account existing GPU groups without changing devices."""
    if not os.path.isdir("/dev/dri"):
        return
    account = pwd.getpwnam(username)
    groups = []
    for name in ("render", "video"):
        try:
            group = grp.getgrnam(name)
        except KeyError:
            continue
        if account.pw_gid != group.gr_gid and username not in group.gr_mem:
            groups.append(name)
    if groups:
        subprocess.run(["usermod", "-aG", ",".join(groups), username], check=True)


def create_system_user(username="DUMB"):
    validate_managed_user_ids(user_id, group_id)

    try:
        start_time = time.time()
        user_check_start = time.time()
        existing_user = None
        try:
            existing_user = pwd.getpwnam(username)
        except KeyError:
            logger.info(f"User '{username}' does not exist. Creating user...")
        user_check_end = time.time()
        logger.debug(f"User check took {user_check_end - user_check_start:.2f} seconds")

        if existing_user is not None and (
            existing_user.pw_uid != user_id or existing_user.pw_gid != group_id
        ):
            raise ValueError(
                f"Existing user '{username}' has UID:GID "
                f"{existing_user.pw_uid}:{existing_user.pw_gid}, but "
                f"configured PUID/PGID are {user_id}:{group_id}. Align the "
                "configured IDs with the existing account or perform a "
                "controlled account and persistent-data ownership migration."
            )

        group_check_start = time.time()
        try:
            grp.getgrgid(group_id)
            logger.debug(f"Group with GID {group_id} already exists.")
        except KeyError:
            logger.info(f"Group with GID {group_id} does not exist. Creating group...")
            with open("/etc/group", "a") as group_file:
                group_file.write(f"{username}:x:{group_id}:\n")
        group_check_end = time.time()
        logger.debug(
            f"Group check/creation took {group_check_end - group_check_start:.2f} seconds"
        )

        home_dir = f"/home/{username}"
        os.makedirs(home_dir, exist_ok=True)
        if existing_user is not None:
            logger.debug(
                "User '%s' already exists with configured UID:GID %s:%s.",
                username,
                user_id,
                group_id,
            )
        else:
            passwd_write_start = time.time()
            with open("/etc/passwd", "a") as passwd_file:
                passwd_file.write(
                    f"{username}:x:{user_id}:{group_id}::/home/{username}:/bin/bash\n"
                )
            passwd_write_end = time.time()
            logger.debug(
                "Writing to /etc/passwd took %.2f seconds",
                passwd_write_end - passwd_write_start,
            )
            user_password = _generate_user_password()
            hashed_password = _hash_user_password(user_password)
            _set_user_password(username, hashed_password)
            logger.info(
                "Password set for user '%s'. Stored securely in memory.", username
            )

        ensure_gpu_group_membership(username)

        zurg_dir = "/zurg"
        log_dir = config.get("dumb").get("log_dir")
        config_dir = "/config"
        debrid_mount_base_dir = "/mnt/debrid"
        riven_dir = "/riven/backend/data"
        zilean_dir = "/zilean/app/data"

        rclone_instances = config.get("rclone", {}).get("instances", {})

        chown_start = time.time()
        # Create the managed fallback directory before checking its ownership.
        # Otherwise chown_single() treats the missing path as a no-op and the
        # directory is then created with root ownership below.
        os.makedirs(debrid_mount_base_dir, exist_ok=True)
        mounted_paths = {
            os.path.normpath(os.path.abspath(path)) for path in _mounted_paths()
        }
        for path in (zurg_dir, debrid_mount_base_dir):
            normalized = os.path.normpath(os.path.abspath(path))
            ownership = (
                chown_recursive(path, user_id, group_id)
                if normalized in mounted_paths
                else chown_single(path, user_id, group_id)
            )
            _require_ownership(ownership, path)
        normalized_log_dir = os.path.normpath(os.path.abspath(log_dir))
        if normalized_log_dir in mounted_paths:
            # Repair the exact managed log mount root before recursive ownership
            # traversal skips mounted roots. Nested mounts remain untouched.
            _require_ownership(chown_single(log_dir, user_id, group_id), log_dir)
        _require_ownership(
            chown_recursive(
                log_dir,
                user_id,
                group_id,
                allow_mounted_root_descendants=normalized_log_dir in mounted_paths,
            ),
            log_dir,
        )
        config_ownership_ok, config_ownership_error = chown_startup_directory(
            config_dir,
            user_id,
            group_id,
            controller_owned_entries=CONTROLLER_OWNED_CONFIG_ENTRIES,
            controller_uid=os.geteuid(),
            controller_gid=os.getegid(),
        )
        if not config_ownership_ok:
            raise RuntimeError(
                config_ownership_error
                or "Could not ensure ownership of the managed config directory."
            )
        _require_ownership(chown_recursive(riven_dir, user_id, group_id), riven_dir)
        _require_ownership(chown_recursive(home_dir, user_id, group_id), home_dir)
        _require_ownership(chown_recursive(zilean_dir, user_id, group_id), zilean_dir)
        _prepare_managed_cli_runtime()

        for instance_name, instance_config in rclone_instances.items():
            if instance_config.get("enabled", False):
                rclone_dir = instance_config.get("mount_dir")
                if rclone_dir and os.path.exists(rclone_dir):
                    if (
                        is_mount(rclone_dir)
                        or os.path.realpath(rclone_dir) in _mounted_paths()
                    ):
                        stat_info = os.stat(rclone_dir, follow_symlinks=False)
                        if stat_info.st_uid != user_id or stat_info.st_gid != group_id:
                            raise RuntimeError(
                                f"Mounted Rclone path '{rclone_dir}' for {instance_name} "
                                f"must be owned on the host by {user_id}:{group_id}."
                            )
                    else:
                        _require_ownership(
                            chown_single(rclone_dir, user_id, group_id),
                            f"rclone mount directory '{rclone_dir}' for {instance_name}",
                        )
                else:
                    logger.warning(
                        f"Mount directory for {instance_name} does not exist or is not set: {rclone_dir}"
                    )

        chown_end = time.time()
        logger.debug(f"Chown operations took {chown_end - chown_start:.2f} seconds")

        migration_start = time.time()
        migrate_symlinks()
        migration_end = time.time()
        logger.debug(
            f"Migration of symlinks took {migration_end - migration_start:.2f} seconds"
        )

        end_time = time.time()
        logger.info(
            f"Total time to create system user '{username}' was {end_time - start_time:.2f} seconds"
        )

    except Exception as e:
        logger.error(f"Error creating system user '{username}': {e}")
        raise
