"""Navidrome paths, managed launch options, and private encryption key."""

from __future__ import annotations

import configparser
from copy import deepcopy
import json
import os
from pathlib import Path
import secrets
import stat
import tomllib
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

NAVIDROME_REPO_OWNER = "navidrome"
NAVIDROME_REPO_NAME = "navidrome"
NAVIDROME_BASE_URL = "/navidrome"
NAVIDROME_SECRET_DIRECTORY = ".dumb-secrets"
NAVIDROME_SECRET_NAME = "PasswordEncryptionKey"


class NavidromeConfigurationError(ValueError):
    """The configured Navidrome service cannot be launched safely."""


def navidrome_paths(config: dict) -> dict[str, str]:
    defaults = {
        "runtime_dir": "/opt/navidrome",
        "config_dir": "/config/navidrome",
        "data_dir": "/config/navidrome/data",
        "music_folder": "/data/music",
    }
    paths = {}
    for field, fallback in defaults.items():
        value = config.get(field) or fallback
        if (
            not isinstance(value, str)
            or not os.path.isabs(value)
            or "\x00" in value
            or os.path.realpath(value) == "/"
        ):
            raise NavidromeConfigurationError(
                f"Navidrome {field} must be an absolute directory below the filesystem root."
            )
        paths[field] = os.path.normpath(value)

    resolved = {key: os.path.realpath(value) for key, value in paths.items()}
    for left, right in (
        ("runtime_dir", "config_dir"),
        ("runtime_dir", "data_dir"),
        ("data_dir", "music_folder"),
        ("config_dir", "music_folder"),
        ("runtime_dir", "music_folder"),
    ):
        common = os.path.commonpath((resolved[left], resolved[right]))
        if common in {resolved[left], resolved[right]}:
            raise NavidromeConfigurationError(
                "Navidrome runtime, persistent data and music directories must be separate."
            )
    if (
        resolved["data_dir"] == resolved["config_dir"]
        or os.path.commonpath((resolved["data_dir"], resolved["config_dir"]))
        != resolved["config_dir"]
    ):
        raise NavidromeConfigurationError(
            "Navidrome data_dir must be inside config_dir so its state remains persistent."
        )
    return paths


def navidrome_launch_config(config: dict) -> dict:
    paths = navidrome_paths(config)
    try:
        port = config.get("port", 4533)
        if isinstance(port, bool):
            raise ValueError
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise NavidromeConfigurationError(
            "Navidrome port must be between 1 and 65535."
        ) from error

    ffmpeg = "/usr/bin/ffmpeg"
    if not os.path.isfile(ffmpeg) or not os.access(ffmpeg, os.X_OK):
        raise NavidromeConfigurationError(
            "Navidrome requires FFmpeg; update or rebuild the DUMB image."
        )

    env = deepcopy(config.get("env") or {})
    # This value belongs only in the private file; never expose or persist it
    # through the shared DUMB service environment.
    env.pop("ND_PASSWORDENCRYPTIONKEY", None)
    env.update(
        {
            "ND_ADDRESS": "0.0.0.0",
            "ND_PORT": str(port),
            "ND_MUSICFOLDER": paths["music_folder"],
            "ND_DATAFOLDER": paths["data_dir"],
            "ND_BASEURL": NAVIDROME_BASE_URL,
            "ND_FFMPEGPATH": ffmpeg,
            "ND_ENABLEINSIGHTSCOLLECTOR": "false",
            # Restrict artwork uploads to administrator accounts.
            "ND_ENABLEARTWORKUPLOAD": "false",
        }
    )
    return {
        **paths,
        "command": [os.path.join(paths["runtime_dir"], "navidrome")],
        "env": env,
    }


def remove_public_navidrome_key(config: dict) -> bool:
    """Remove a legacy key value from the shared, serializable config object."""
    env = config.get("env")
    if not isinstance(env, dict) or "ND_PASSWORDENCRYPTIONKEY" not in env:
        return False
    env.pop("ND_PASSWORDENCRYPTIONKEY", None)
    return True


def navidrome_password_key_path(config_dir: str | Path) -> Path:
    return Path(config_dir) / NAVIDROME_SECRET_DIRECTORY / NAVIDROME_SECRET_NAME


def _reject_symlink_components(path: Path) -> None:
    """Reject symlinked directories along a secret path, including ancestors."""
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise NavidromeConfigurationError(
                "Cannot safely inspect Navidrome's private key path."
            ) from error
        if stat.S_ISLNK(info.st_mode):
            raise NavidromeConfigurationError(
                "Navidrome config and private-key directories cannot contain symbolic links; "
                f"found {current}."
            )
        if current != absolute and not stat.S_ISDIR(info.st_mode):
            raise NavidromeConfigurationError(
                f"Navidrome private-key path component {current} is not a directory."
            )


def validate_navidrome_storage_paths(config: dict) -> dict[str, str]:
    defaults = {
        "config_dir": "/config/navidrome",
        "data_dir": "/config/navidrome/data",
    }
    for field, fallback in defaults.items():
        value = config.get(field) or fallback
        if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
            raise NavidromeConfigurationError(
                f"Navidrome {field} must be an absolute path."
            )
        _reject_symlink_components(Path(value))
    config_dir = config.get("config_dir") or defaults["config_dir"]
    _reject_symlink_components(navidrome_password_key_path(config_dir).parent)
    return navidrome_paths(config)


def _configured_database_path(
    config_dir: Path, data_dir: Path, env: dict
) -> tuple[Path | None, bool]:
    configured_config_file = env.get("ND_CONFIGFILE") or ""
    configured_db_path = env.get("ND_DBPATH") or ""
    if not isinstance(configured_config_file, str) or not isinstance(
        configured_db_path, str
    ):
        raise NavidromeConfigurationError(
            "Navidrome ND_CONFIGFILE and ND_DBPATH settings must be text paths."
        )
    configured_config_file = configured_config_file.strip()
    configured_db_path = configured_db_path.strip()
    if "\x00" in configured_config_file or "\x00" in configured_db_path:
        raise NavidromeConfigurationError(
            "Navidrome configuration paths cannot contain null bytes."
        )
    config_file = (
        Path(configured_config_file)
        if configured_config_file
        else config_dir / "navidrome.toml"
    )
    if not config_file.is_absolute():
        config_file = config_dir / config_file
    if configured_db_path:
        candidate, is_memory_database = _sqlite_database_path(
            configured_db_path, config_dir
        )
        if is_memory_database:
            return None, False
        return candidate, True

    try:
        file_config = _load_navidrome_config_file(config_file)
    except FileNotFoundError:
        if configured_config_file:
            raise NavidromeConfigurationError(
                "The configured Navidrome configuration file does not exist."
            )
        file_config = {}
    except NavidromeConfigurationError:
        raise
    except (
        OSError,
        UnicodeError,
        ValueError,
        configparser.Error,
        yaml.YAMLError,
    ) as error:
        raise NavidromeConfigurationError(
            "Cannot safely inspect Navidrome's custom configuration for its database path."
        ) from error
    configured_db_path = _case_insensitive_config_value(file_config, "DbPath") or ""
    if not isinstance(configured_db_path, str):
        raise NavidromeConfigurationError(
            "Navidrome's DbPath setting must be a text path."
        )
    configured_db_path = configured_db_path.strip()
    if configured_db_path:
        candidate, is_memory_database = _sqlite_database_path(
            configured_db_path, config_dir
        )
        if is_memory_database:
            return None, False
        return candidate, True
    return data_dir / "navidrome.db", False


def _load_navidrome_config_file(config_file: Path) -> dict:
    extension = config_file.suffix.lower()
    if extension == ".toml":
        with config_file.open("rb") as handle:
            value = tomllib.load(handle)
    elif extension == ".json":
        with config_file.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    elif extension in {".yaml", ".yml"}:
        with config_file.open("r", encoding="utf-8") as handle:
            value = yaml.safe_load(handle)
    elif extension == ".ini":
        parser = configparser.ConfigParser(
            default_section="__dumb_defaults__", interpolation=None
        )
        with config_file.open("r", encoding="utf-8") as handle:
            parser.read_file(handle)
        default_section = next(
            (
                section
                for section in parser.sections()
                if section.casefold() == "default"
            ),
            None,
        )
        if default_section is None:
            raise NavidromeConfigurationError(
                "Navidrome INI configuration must contain a [default] section."
            )
        value = dict(parser.items(default_section))
    else:
        raise NavidromeConfigurationError(
            "Navidrome configuration files must use TOML, JSON, YAML, or INI format."
        )
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise NavidromeConfigurationError(
            "Navidrome configuration must contain a top-level object."
        )
    return value


def _case_insensitive_config_value(config: dict, key: str):
    expected = key.casefold()
    return next(
        (value for name, value in config.items() if str(name).casefold() == expected),
        None,
    )


def _sqlite_database_path(
    configured_path: str, config_dir: Path
) -> tuple[Path | None, bool]:
    if configured_path == ":memory:":
        return None, True
    if configured_path.casefold().startswith("file:"):
        try:
            uri = urlsplit(configured_path)
        except ValueError as error:
            raise NavidromeConfigurationError(
                "Navidrome's SQLite file URI is invalid."
            ) from error
        if (
            uri.scheme.casefold() != "file"
            or (uri.netloc and uri.netloc.casefold() != "localhost")
            or uri.fragment
        ):
            raise NavidromeConfigurationError(
                "Navidrome SQLite file URIs must identify a local file without a fragment."
            )
        query = parse_qs(uri.query, keep_blank_values=True)
        modes = [value.casefold() for value in query.get("mode", [])]
        if len(modes) > 1:
            raise NavidromeConfigurationError(
                "Navidrome SQLite file URIs cannot repeat the mode option."
            )
        candidate_text = unquote(uri.path)
        if candidate_text == ":memory:" or modes == ["memory"]:
            return None, True
    else:
        # Navidrome's SQLite driver accepts query options after a file path.
        candidate_text = configured_path.split("?", 1)[0]
    if not candidate_text:
        raise NavidromeConfigurationError(
            "Navidrome's SQLite database path cannot be empty."
        )
    if "\x00" in candidate_text:
        raise NavidromeConfigurationError(
            "Navidrome's SQLite database path cannot contain null bytes."
        )
    candidate = Path(candidate_text)
    return (candidate if candidate.is_absolute() else config_dir / candidate), False


def navidrome_database_path(config: dict) -> Path | None:
    """Return Navidrome's effective SQLite path from its managed settings."""
    if not isinstance(config, dict):
        raise NavidromeConfigurationError("Navidrome configuration must be an object.")
    paths = navidrome_paths(config)
    env = config.get("env") or {}
    if not isinstance(env, dict):
        raise NavidromeConfigurationError(
            "Navidrome environment settings must be an object."
        )
    database_path, _custom = _configured_database_path(
        Path(paths["config_dir"]), Path(paths["data_dir"]), env
    )
    return database_path


def _database_state_exists(database_path: Path) -> bool:
    return any(
        Path(f"{database_path}{suffix}").exists() for suffix in ("", "-wal", "-shm")
    )


def _read_private_key(path: Path) -> str:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise NavidromeConfigurationError(
                "Navidrome's private encryption key must be a regular file."
            )
        os.chmod(path, 0o600)
        value = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise NavidromeConfigurationError(
            "Cannot read Navidrome's private encryption key. Restore it from backup."
        ) from error
    if not value:
        raise NavidromeConfigurationError(
            "Navidrome's private encryption key is empty. Restore it from backup."
        )
    return value


def ensure_navidrome_password_key(
    config_dir: str | Path,
    data_dir: str | Path,
    *,
    env: dict | None = None,
    uid: int | None = None,
    gid: int | None = None,
    runtime_dir: str | Path | None = None,
    music_folder: str | Path | None = None,
) -> str:
    """Create the key only for a new database; never replace a lost key."""
    config_path = Path(config_dir)
    data_path = Path(data_dir)
    if not config_path.is_absolute() or not data_path.is_absolute():
        raise NavidromeConfigurationError(
            "Navidrome config_dir and data_dir must be absolute paths."
        )
    key_path = navidrome_password_key_path(config_path)
    try:
        path_config = {"config_dir": str(config_path), "data_dir": str(data_path)}
        if runtime_dir is not None:
            path_config["runtime_dir"] = str(runtime_dir)
        if music_folder is not None:
            path_config["music_folder"] = str(music_folder)
        validate_navidrome_storage_paths(path_config)
        _prepare_navidrome_config_directory(config_path, uid=uid, gid=gid)
        _reject_symlink_components(config_path)
        key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _reject_symlink_components(key_path.parent)
        if not key_path.parent.is_dir():
            raise NavidromeConfigurationError(
                "Navidrome's private encryption key directory is not a safe directory."
            )
        os.chmod(key_path.parent, 0o700)
    except OSError as error:
        raise NavidromeConfigurationError(
            "Cannot safely prepare Navidrome's private encryption key directory."
        ) from error

    if key_path.exists() or key_path.is_symlink():
        if key_path.is_symlink():
            raise NavidromeConfigurationError(
                "Navidrome's private encryption key cannot be a symbolic link."
            )
        value = _read_private_key(key_path)
        _set_private_key_owner(key_path, uid, gid)
        return value

    database_path, custom_database_path = _configured_database_path(
        config_path, data_path, env or {}
    )
    if custom_database_path:
        raise NavidromeConfigurationError(
            "Navidrome has a custom DbPath but its private PasswordEncryptionKey file is missing. "
            "Restore the original key, or provision a new private key at "
            f"{key_path} only after confirming that this custom database is a new installation."
        )
    if database_path is not None and _database_state_exists(database_path):
        raise NavidromeConfigurationError(
            "Navidrome's database exists but its private PasswordEncryptionKey file is missing. "
            "Restore the original key at "
            f"{key_path}; DUMB will not generate a replacement that would block existing users."
        )

    key = secrets.token_urlsafe(64)
    try:
        descriptor = os.open(
            key_path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except FileExistsError:
        return _read_private_key(key_path)
    except OSError as error:
        raise NavidromeConfigurationError(
            "Cannot persist Navidrome's private encryption key."
        ) from error
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(key_path, 0o600)
        _set_private_key_owner(key_path, uid, gid)
    except OSError as error:
        try:
            key_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise NavidromeConfigurationError(
            "Cannot persist Navidrome's private encryption key."
        ) from error
    return key


def _prepare_navidrome_config_directory(
    config_path: Path, *, uid: int | None, gid: int | None
) -> None:
    """Create traversable config parents and assign the managed config directory.

    A restrictive process umask must not turn a newly-created parent into a
    root-only directory. Newly-created ancestors get traversal-only access;
    the service-owned config directory stays private. The separate key
    directory and key file retain their stricter 0700/0600 modes below.
    """
    missing = []
    current = config_path
    while not current.exists():
        missing.append(current)
        current = current.parent
    if current.is_symlink() or not current.is_dir():
        raise NavidromeConfigurationError(
            "Navidrome config directory ancestors must be regular directories."
        )

    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o711)
        except FileExistsError:
            if directory.is_symlink() or not directory.is_dir():
                raise NavidromeConfigurationError(
                    "Navidrome config directory changed while it was being created."
                )
        if directory != config_path:
            os.chmod(directory, 0o711)
            if uid is not None and gid is not None and hasattr(os, "chown"):
                os.chown(directory, uid, gid)

    if config_path.is_symlink() or not config_path.is_dir():
        raise NavidromeConfigurationError(
            "Navidrome config_dir must be a regular directory."
        )
    if uid is not None and gid is not None and hasattr(os, "chown"):
        os.chown(config_path, uid, gid)
    os.chmod(config_path, 0o750)


def _set_private_key_owner(path: Path, uid: int | None, gid: int | None) -> None:
    if uid is None or gid is None or not hasattr(os, "chown"):
        return
    try:
        os.chown(path.parent, uid, gid)
        os.chown(path, uid, gid)
        os.chmod(path.parent, 0o700)
        os.chmod(path, 0o600)
    except OSError as error:
        raise NavidromeConfigurationError(
            "Cannot assign Navidrome's private encryption key to the service account."
        ) from error


def load_navidrome_password_key(config_dir: str | Path) -> str:
    config_path = Path(config_dir)
    key_path = navidrome_password_key_path(config_path)
    _reject_symlink_components(config_path)
    _reject_symlink_components(key_path.parent)
    if key_path.is_symlink() or not key_path.is_file():
        raise NavidromeConfigurationError(
            "Navidrome's private encryption key is missing. Restore it from backup before starting the service."
        )
    return _read_private_key(key_path)


def navidrome_process_environment(
    config_env: dict | None, config_dir: str | Path
) -> dict:
    """Inject the private key only into a child-process environment."""
    if os.name == "posix":
        # This function is called by ProcessHandler for every Navidrome spawn,
        # after service-start admission and immediately before Popen. A prior
        # hard crash may have left only part of SQLite's file set unlinked; do
        # not let Navidrome open it until the durable reset journal is resolved.
        from utils.config_loader import CONFIG_MANAGER
        from utils.service_reset import recover_navidrome_reset_journals

        recover_navidrome_reset_journals(CONFIG_MANAGER)
    env = deepcopy(config_env or {})
    env.pop("ND_PASSWORDENCRYPTIONKEY", None)
    env["ND_PASSWORDENCRYPTIONKEY"] = load_navidrome_password_key(config_dir)
    return env
