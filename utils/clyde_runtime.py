"""Run current Clyde and its optional mount in one isolated service supervisor."""

import errno
import hashlib
import os
from pathlib import Path
import shlex
import socket
import stat

from utils.cli_debrid_runtime import (
    cli_battery_topology,
    cli_default_launch_is_managed,
    cli_mount_backend,
    cli_native_config,
)
from utils.cli_source_capabilities import cli_source_supports_builtin
from utils.private_files import atomic_write_private_text

_DEFAULT_CLYDE_MOUNT_PATH = Path("/mnt/clid")


def _managed_command(config):
    root = Path(config.get("config_dir") or "/cli_debrid")
    return root if cli_default_launch_is_managed(config) else None


def _absolute(value, label):
    path = Path(str(value))
    if (
        not path.is_absolute()
        or ".." in path.parts
        or any(character in str(path) for character in ("\n", "\r", "\x00"))
    ):
        raise ValueError(f"Clyde's {label} must be an absolute local path.")
    return path


def _safe_executable(path):
    return path.is_file() and not path.is_symlink() and os.access(path, os.X_OK)


def _own_directory(path, uid, gid, *, private=False):
    missing = []
    current = path
    while not current.exists():
        if current.is_symlink():
            raise ValueError("Clyde's runtime directory has a dangling link.")
        missing.append(current)
        current = current.parent
    if not current.is_dir():
        raise ValueError("Clyde's runtime directory is not a directory.")
    for directory in reversed(missing):
        directory.mkdir(mode=0o700 if private else 0o755)
        if (directory.stat().st_uid, directory.stat().st_gid) != (uid, gid):
            os.chown(directory, uid, gid, follow_symlinks=False)
    if private:
        info = path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("Clyde's private supervisor directory requires review.")


def _private_write(path, value, uid, gid, *, executable=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("Clyde's existing supervisor files require review.")
    atomic_write_private_text(path, value, owner=(uid, gid))
    if executable:
        path.chmod(0o700)


def _ini(value):
    # Supervisor expands percent escapes even in quoted command arguments.
    text = str(value)
    if any(character in text for character in ("\n", "\r", "\x00")):
        raise ValueError("Clyde's supervisor paths cannot contain control characters.")
    return text.replace("%", "%%")


def _storage_path(path):
    protected = {
        "/",
        "/app",
        "/config",
        "/data",
        "/home",
        "/mnt",
        "/mnt/debrid",
        "/opt",
        "/tmp",
        "/var",
    }
    blocked_trees = (
        "/app",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/lib",
        "/lib64",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/sys",
        "/usr",
    )
    if any(
        str(candidate) in protected
        or any(
            candidate == Path(base) or Path(base) in candidate.parents
            for base in blocked_trees
        )
        for candidate in (path, path.resolve())
    ):
        raise ValueError(
            "Clyde needs a dedicated storage directory outside protected system paths."
        )


def _writable_directory(info, uid, gid):
    if uid == 0:
        return True
    mode = info.st_mode
    return bool(
        (info.st_uid == uid and mode & 0o300 == 0o300)
        or (info.st_gid == gid and mode & 0o030 == 0o030)
        or mode & 0o003 == 0o003
    )


def _mountinfo_escape(path):
    return (
        os.fspath(path)
        .replace("\\", "\\134")
        .replace(" ", "\\040")
        .replace("\t", "\\011")
        .replace("\n", "\\012")
    )


def _is_mountpoint(path):
    """Detect exact mount targets, including bind mounts on the same device."""
    if os.path.ismount(path):
        return True
    mountinfo = Path("/proc/self/mountinfo")
    try:
        with mountinfo.open("r", encoding="utf-8") as handle:
            target = _mountinfo_escape(path)
            for line in handle:
                fields = line.split()
                if len(fields) > 4 and fields[4] == target:
                    return True
    except OSError as error:
        raise ValueError(
            "Clyde's mount state could not be verified; existing ownership was preserved."
        ) from error
    return False


def _directory_is_empty(path):
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError as error:
        raise ValueError(
            "Clyde's mountpoint contents could not be reviewed; existing ownership was preserved."
        ) from error


def _prepare_storage_directory(path, uid, gid, *, mount=False, canonical=False):
    _storage_path(path)
    if mount and any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("Clyde's built-in mount path cannot follow symbolic links.")
    if path.exists():
        if mount and _is_mountpoint(path):
            raise ValueError(
                "Clyde's selected mount path is already mounted; no ownership was changed."
            )
        if not path.is_dir():
            raise ValueError("Clyde's selected storage path is not a directory.")
        info = path.stat()
        if not _writable_directory(info, uid, gid):
            if (
                mount
                and canonical
                and path == _DEFAULT_CLYDE_MOUNT_PATH
                and os.geteuid() == 0
                and info.st_uid == 0
            ):
                if not _directory_is_empty(path):
                    raise ValueError(
                        "Clyde's default mountpoint must be empty before ownership can be repaired."
                    )
                mode = stat.S_IMODE(info.st_mode)
                if mode & 0o300 != 0o300:
                    raise ValueError(
                        "Clyde's default mountpoint must retain owner write and execute access."
                    )
                os.chown(path, uid, gid, follow_symlinks=False)
                if stat.S_IMODE(path.stat().st_mode) != mode:
                    os.chmod(path, mode, follow_symlinks=False)
                if not _writable_directory(path.stat(), uid, gid):
                    raise ValueError(
                        "Clyde's default mountpoint remains unwritable after ownership repair."
                    )
                return
            raise ValueError(
                "Clyde's selected storage directory must be writable by its running service; existing ownership was preserved."
            )
        return
    parent = path.parent
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir():
        raise ValueError("Clyde's selected storage parent is not a directory.")
    if not _writable_directory(parent.stat(), uid, gid):
        # Only the fixed mount default needs help under controller-owned /mnt.
        # Native paths cannot grant ownership beneath other protected parents.
        if not (
            mount
            and canonical
            and path == _DEFAULT_CLYDE_MOUNT_PATH
            and parent == Path("/mnt")
            and parent.stat().st_uid == os.geteuid()
        ):
            raise ValueError(
                "Clyde's selected storage parent must be writable by its running service; no directories were created."
            )
        _own_directory(path, uid, gid)
    elif os.geteuid() == uid:
        path.mkdir(parents=True, exist_ok=True)
    # Otherwise the launcher creates it after ProcessHandler drops to the
    # service UID. Never mkdir/chown through a service-writable parent as root.


def _prepare_mountpoint(path, uid, gid, *, canonical=False):
    _prepare_storage_directory(path, uid, gid, mount=True, canonical=canonical)


def _pid_value(path, uid):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != uid
            or before.st_nlink != 1
            or before.st_mode & 0o022
            or before.st_size > 32
        ):
            raise ValueError("Clyde's saved supervisor process requires review.")
        raw = handle.read(33)
        after = os.fstat(handle.fileno())
    stamp = lambda value: (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_uid,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )
    if (
        len(raw) > 32
        or stamp(before) != stamp(after)
        or stamp(before) != stamp(path.lstat())
    ):
        raise ValueError("Clyde's saved supervisor process changed while being read.")
    value = raw.decode("ascii").strip()
    if not value.isdigit() or len(value) > 10 or int(value) <= 1:
        raise ValueError("Clyde's saved supervisor process requires review.")
    return int(value)


def _process_start_token(path):
    raw = path.read_bytes()
    close = raw.rfind(b")")
    if close < 0:
        raise ValueError("Clyde's supervisor process state requires review.")
    fields = raw[close + 1 :].split()
    if len(fields) <= 19:
        raise ValueError("Clyde's supervisor process state requires review.")
    return fields[0], fields[19]


def _clyde_supervisor_process_state(pid, configuration):
    """Return True/False for an identified supervisor, or None if unverifiable."""
    process = Path("/proc") / str(pid)
    try:
        before = _process_start_token(process / "stat")
        command = (process / "cmdline").read_bytes().split(b"\x00")
        after = _process_start_token(process / "stat")
    except FileNotFoundError:
        return False
    except OSError:
        return None
    except ValueError:
        return None
    if before != after:
        return None
    if before[0] == b"Z":
        return False
    arguments = [os.fsdecode(value) for value in command if value]
    if "supervisor.supervisord" not in arguments:
        return False
    expected = str(configuration)
    return any(
        option in {"-c", "--configuration"}
        and index + 1 < len(arguments)
        and arguments[index + 1] == expected
        for index, option in enumerate(arguments)
    )


def _supervisor_socket_is_live(path):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(1)
        client.connect(str(path))
        return True
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    except OSError as error:
        if error.errno in {errno.ENOENT, errno.ECONNREFUSED}:
            return False
        return None
    finally:
        client.close()


def _control_file_stamp(path, uid, *, socket_file=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    valid_type = (
        stat.S_ISSOCK(info.st_mode) if socket_file else stat.S_ISREG(info.st_mode)
    )
    if (
        not valid_type
        or info.st_uid != uid
        or info.st_nlink != 1
        or (not socket_file and (info.st_mode & 0o022 or info.st_size > 32))
    ):
        raise ValueError("Clyde's saved supervisor control state requires review.")
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _unlink_stale_control_file(path, uid, stamp, *, socket_file=False):
    if stamp is None:
        return
    current = _control_file_stamp(path, uid, socket_file=socket_file)
    if current is None:
        return
    if current != stamp:
        raise ValueError("Clyde's supervisor control state changed during review.")
    path.unlink()


def prepare_clyde_launch(config, data_root, uid, gid, *, control_root=None):
    """Return a dynamic command and env without changing the saved command.

    Legacy packages, custom repositories and custom launch commands are kept.
    Current official source retains its own mount choices; no provider, account,
    host capability or mount setting is changed by preparing the supervisor.
    """
    command = config.get("command") or []
    root = _managed_command(config)
    if (
        root is None
        or not cli_source_supports_builtin(config, installed=True)
        or cli_battery_topology(config) != "embedded"
    ):
        return command, {}
    root = _absolute(root, "source directory")
    env = config.get("env") or {}
    python = root / "venv/bin/python"
    config_dir = _absolute(
        env.get("USER_CONFIG")
        or Path(config.get("config_file") or root / "data/config/config.json").parent,
        "configuration directory",
    )
    logs = _absolute(env.get("USER_LOGS") or root / "data/logs", "log directory")
    databases = _absolute(
        env.get("USER_DB_CONTENT") or root / "data/db_content", "database directory"
    )
    native_value = cli_native_config(config)
    native = native_value or {}
    builtin = native.get("Built-in Mount") or {}
    if not isinstance(builtin, dict):
        raise ValueError("Clyde's native mount configuration requires review.")
    usenet = native.get("Usenet Provider") or {}
    if not isinstance(usenet, dict):
        raise ValueError("Clyde's native provider configuration requires review.")
    prepare_storage = (
        builtin.get("enabled") is True
        or builtin.get("run_alongside") is True
        or (
            usenet.get("enabled") is True
            and str(usenet.get("provider") or "").lower() == "builtin"
        )
        or (native_value is None and cli_mount_backend(config) == "builtin")
    )
    bundled_engine = _absolute(root / "bin/clid-engine", "mount binary")
    persistent_engine = (
        _absolute(data_root or "/data", "data directory") / "cli_debrid/bin/clid-engine"
    )
    engine_override = env.get("CLID_ENGINE_BIN")
    if engine_override:
        configured_engine = _absolute(engine_override, "mount binary")
        if _safe_executable(configured_engine):
            engine = configured_engine
        elif configured_engine == bundled_engine and _safe_executable(
            persistent_engine
        ):
            # Older DUMB process settings pin Clyde's source-tree default. If
            # an updater omits that binary, prefer our persistent same-source
            # build instead of rejecting an otherwise valid configuration.
            engine = persistent_engine
        else:
            engine = configured_engine
    else:
        engine = (
            bundled_engine if _safe_executable(bundled_engine) else persistent_engine
        )
    if prepare_storage and not _safe_executable(engine):
        raise ValueError(
            "Clyde's built-in mount binary is missing or unsafe while the feature is enabled; build or install the engine before starting."
        )
    for directory in (config_dir, logs, databases):
        _own_directory(directory, uid, gid)
    # Keep native cache contents on persistent storage, never in the extracted
    # source tree or the container's writable /user/cache layer.
    cache = _absolute(
        env.get("CLID_ENGINE_CACHE_DIR") or databases / "engine-cache",
        "mount cache directory",
    )
    if prepare_storage and str(builtin.get("cache_dir") or "").strip():
        cache = _absolute(builtin["cache_dir"], "configured mount cache directory")
    if prepare_storage:
        _prepare_storage_directory(cache, uid, gid)
    builtin = native.get("Built-in Mount") or {}
    mountpoint = _absolute(
        (builtin.get("mount_path") if prepare_storage else None)
        or env.get("CLID_ENGINE_MOUNT_PATH")
        or "/mnt/clid",
        "mount directory",
    )
    prepare_mount = prepare_storage
    if prepare_mount:
        _prepare_mountpoint(
            mountpoint, uid, gid, canonical=not builtin.get("mount_path")
        )
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
    private = _absolute(
        control_root or Path("/tmp") / f"dumb-clyde-{uid}-{key}", "supervisor directory"
    )
    _own_directory(private, uid, gid, private=True)
    socket = private / "supervisor.sock"
    pid = private / "supervisor.pid"
    configuration = private / "supervisord.conf"
    if len(os.fsencode(socket)) > 100:
        raise ValueError("Clyde's private supervisor socket path is too long.")
    for path in (socket, pid):
        if path.is_symlink():
            raise ValueError(
                "Clyde's supervisor control state cannot follow symbolic links."
            )
    pid_stamp = _control_file_stamp(pid, uid)
    socket_stamp = _control_file_stamp(socket, uid, socket_file=True)
    saved_pid = _pid_value(pid, uid) if pid_stamp is not None else None
    process_state = (
        _clyde_supervisor_process_state(saved_pid, configuration)
        if saved_pid is not None
        else False
    )
    socket_state = (
        _supervisor_socket_is_live(socket) if socket_stamp is not None else False
    )
    if process_state is None or socket_state is None:
        raise ValueError(
            "Clyde's saved supervisor state cannot be verified; review it."
        )
    if process_state:
        raise ValueError(
            "Clyde's private supervisor process is already running; "
            "stop it before preparing another launch."
        )
    if socket_state:
        raise ValueError(
            "Clyde's supervisor socket is active but its saved process does not "
            "match; review it before launching."
        )
    # A missing process or a PID reused by another program is stale state when
    # the private supervisor socket also refuses connections. Remove only the
    # validated files; never signal the process currently using that PID.
    _unlink_stale_control_file(pid, uid, pid_stamp)
    _unlink_stale_control_file(socket, uid, socket_stamp, socket_file=True)
    launcher = private / "launch.py"
    ctl = private / "control.py"
    # Native Linux source normally delegates this first synchronization to its
    # Docker startup script, which also manages unrelated Battery/Phalanx jobs.
    # Synchronize only the optional mount, then become the unchanged main app.
    _private_write(
        launcher,
        "import os, runpy, sys\n"
        + (f"os.makedirs({str(cache)!r}, exist_ok=True)\n" if prepare_storage else "")
        + (
            f"os.makedirs({str(mountpoint)!r}, exist_ok=True)\n"
            if prepare_mount
            else ""
        )
        + f"sys.path.insert(0, {str(root)!r})\n"
        "from utilities import builtin_engine\n"
        "from utilities.settings_schema import SETTINGS_SCHEMA\n"
        f"SETTINGS_SCHEMA['Built-in Mount']['cache_dir']['default'] = {str(cache)!r}\n"
        f"SETTINGS_SCHEMA['Built-in Mount']['mount_path']['default'] = {str(mountpoint)!r}\n"
        "_native_cache_dir = builtin_engine.cache_dir\n"
        f"builtin_engine.cache_dir = lambda settings: _native_cache_dir(settings) if str(settings.get('cache_dir') or '').strip() else {str(cache)!r}\n"
        "_native_mount_path = builtin_engine.mount_path\n"
        f"builtin_engine.mount_path = lambda settings: _native_mount_path(settings) if str(settings.get('mount_path') or '').strip() else {str(mountpoint)!r}\n"
        "print('Clyde mount startup: ' + builtin_engine.startup(), flush=True)\n"
        f"sys.argv = [{str(root / 'main.py')!r}]\n"
        f"runpy.run_path({str(root / 'main.py')!r}, run_name='__main__')\n",
        uid,
        gid,
    )
    _private_write(
        ctl,
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "if not args or args[0] not in {'status', 'start', 'stop', 'restart'} or len(args) > 2 or (len(args) == 2 and args[1] not in {'primary_app', 'mount_engine'}):\n"
        "    raise SystemExit('This supervisor controls only Clyde and its mount.')\n"
        f"os.execv({str(python)!r}, [{str(python)!r}, '-m', 'supervisor.supervisorctl', '-c', {str(configuration)!r}, *args])\n",
        uid,
        gid,
    )
    shim = private / "supervisorctl"
    _private_write(
        shim,
        "#!/bin/sh\nexec " + shlex.join([str(python), str(ctl)]) + ' "$@"\n',
        uid,
        gid,
        executable=True,
    )
    app_command = _ini(shlex.join([str(python), str(launcher)]))
    engine_command = _ini(
        shlex.join([str(engine), "--config", str(config_dir / "engine.json")])
    )
    content = f"""[unix_http_server]
file={_ini(socket)}
chmod=0600

[supervisord]
nodaemon=true
logfile={_ini(private / 'supervisord.log')}
pidfile={_ini(pid)}
childlogdir={_ini(private)}

[rpcinterface:supervisor]
supervisor.rpcinterface_factory=supervisor.rpcinterface:make_main_rpcinterface

[supervisorctl]
serverurl=unix://{_ini(socket)}

[program:primary_app]
command={app_command}
directory={_ini(root)}
autostart=true
autorestart=unexpected
startsecs=1
startretries=3
stopsignal=TERM
stopwaitsecs=10
stopasgroup=true
killasgroup=true
priority=10
stdout_logfile=/dev/stdout
stdout_logfile_maxbytes=0
stderr_logfile=/dev/stderr
stderr_logfile_maxbytes=0

[program:mount_engine]
command={engine_command}
directory={_ini(root)}
autostart=false
autorestart=true
startretries=5
stopsignal=TERM
stopwaitsecs=30
stopasgroup=true
killasgroup=true
priority=1000
stdout_logfile={_ini(logs / 'mount_engine.log')}
redirect_stderr=true
stdout_logfile_maxbytes=50MB
stdout_logfile_backups=2
"""
    _private_write(configuration, content, uid, gid)
    return [
        str(python),
        "-m",
        "supervisor.supervisord",
        "-n",
        "-c",
        str(configuration),
    ], {
        "PATH": os.pathsep.join(
            [
                str(private),
                str(python.parent),
                str(env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"),
            ]
        ),
        "CLID_ENGINE_BIN": str(engine),
        "PUID": str(env.get("PUID") if env.get("PUID") not in (None, "") else uid),
        "PGID": str(env.get("PGID") if env.get("PGID") not in (None, "") else gid),
    }
