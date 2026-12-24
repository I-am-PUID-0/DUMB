"""Safe configuration checks for the managed Unpackerr process."""

from __future__ import annotations

import ipaddress
import re
import tomllib
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

MAX_UNPACKERR_CONFIG_BYTES = 1_048_576
UNPACKERR_ARR_SECTIONS = frozenset({"sonarr", "radarr", "lidarr", "readarr"})


class UnpackerrConfigurationError(ValueError):
    """The configured Unpackerr file is missing, unsafe, or incomplete."""


def unpackerr_config_path(config: dict) -> Path:
    """Return the one supported config path, constrained to its config dir."""
    config_dir_value = str(config.get("config_dir") or "/config/unpackerr").strip()
    config_file_value = str(
        config.get("config_file") or f"{config_dir_value}/unpackerr.conf"
    ).strip()
    config_dir = Path(config_dir_value)
    config_file = Path(config_file_value)
    if not config_dir.is_absolute() or not config_file.is_absolute():
        raise UnpackerrConfigurationError(
            "Unpackerr config_dir and config_file must be absolute paths."
        )
    try:
        root = config_dir.resolve(strict=False)
        resolved_file = config_file.resolve(strict=False)
    except OSError as error:
        raise UnpackerrConfigurationError(
            "Unpackerr configuration path cannot be resolved."
        ) from error
    if resolved_file.parent != root or resolved_file.name != "unpackerr.conf":
        raise UnpackerrConfigurationError(
            "Unpackerr config_file must be config_dir/unpackerr.conf."
        )
    if config_file.is_symlink():
        raise UnpackerrConfigurationError(
            "Unpackerr config_file cannot be a symbolic link."
        )
    return config_file


def validate_unpackerr_config_file(config: dict) -> Path:
    """Require an explicit extraction source and a safe web-server setting."""
    path = unpackerr_config_path(config)
    try:
        if not path.is_file() or path.is_symlink():
            raise UnpackerrConfigurationError(
                f"Unpackerr config is not ready. Edit {path} and add one explicit "
                "Arr connection or folder watcher before starting the service."
            )
        if path.stat().st_size > MAX_UNPACKERR_CONFIG_BYTES:
            raise UnpackerrConfigurationError(
                "Unpackerr config exceeds the 1 MiB safety limit."
            )
        raw = path.read_text(encoding="utf-8")
        document = tomllib.loads(raw)
    except UnpackerrConfigurationError:
        raise
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise UnpackerrConfigurationError(
            f"Unpackerr config at {path} must be readable, valid UTF-8 TOML."
        ) from error

    _validate_webserver(document)
    if not _has_explicit_extraction_source(document):
        raise UnpackerrConfigurationError(
            f"Unpackerr config at {path} has no extraction source. Add an Arr table "
            "with url and api_key, or a [folder.<name>] table with an absolute path."
        )
    return path


def _validate_webserver(document: dict) -> None:
    webserver = document.get("webserver")
    if not isinstance(webserver, dict):
        raise UnpackerrConfigurationError(
            "Unpackerr config must include [webserver] and set listen_addr explicitly."
        )
    listen_addr = webserver.get("listen_addr")
    if not isinstance(listen_addr, str):
        raise UnpackerrConfigurationError(
            "Unpackerr webserver.listen_addr must be an explicit string."
        )
    listen_addr = listen_addr.strip()
    if not listen_addr:
        return

    host = _loopback_listener_host(listen_addr)
    if host is None:
        raise UnpackerrConfigurationError(
            "Unpackerr web UI must be disabled or bound to an explicit loopback IP."
        )
    password = webserver.get("ui_password")
    if not isinstance(password, str) or not _is_strong_ui_password(password):
        raise UnpackerrConfigurationError(
            "An enabled Unpackerr loopback web UI needs a strong local ui_password; "
            "noauth and temporary generated passwords are not allowed."
        )


def _loopback_listener_host(value: str) -> str | None:
    """Parse an explicit loopback IP and port; reject port-only listeners."""
    host = ""
    port_text = ""
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0 or value[closing + 1 : closing + 2] != ":":
            return None
        host = value[1:closing]
        port_text = value[closing + 2 :]
    elif value.count(":") == 1:
        host, port_text = value.rsplit(":", 1)
    else:
        return None
    try:
        address = ipaddress.ip_address(host)
        port = int(port_text)
    except ValueError:
        return None
    if not address.is_loopback or not 1 <= port <= 65535:
        return None
    return str(address)


def _is_strong_ui_password(value: str) -> bool:
    normalized = value.strip()
    if not normalized or normalized.casefold() == "noauth":
        return False
    if normalized.startswith("!!cryptd!!"):
        return bool(
            re.fullmatch(
                r"!!cryptd!![^:\r\n]{1,128}:\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}",
                normalized,
            )
        )
    username, separator, password = normalized.partition(":")
    return bool(
        separator
        and username.strip()
        and len(password) >= 20
        and not any(character in normalized for character in "\r\n\x00")
    )


def _table_entries(value) -> list[dict]:
    if isinstance(value, dict):
        return [entry for entry in value.values() if isinstance(entry, dict)]
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    return []


def _has_explicit_extraction_source(document: dict) -> bool:
    for section in UNPACKERR_ARR_SECTIONS:
        for entry in _table_entries(document.get(section)):
            url = entry.get("url")
            api_key = entry.get("api_key")
            if not isinstance(url, str) or not isinstance(api_key, str):
                continue
            try:
                parsed = urlsplit(url.strip())
                if (
                    parsed.scheme in {"http", "https"}
                    and parsed.hostname
                    and parsed.username is None
                    and parsed.password is None
                    and api_key.strip()
                    and not any(character in api_key for character in "\r\n\x00")
                ):
                    return True
            except ValueError:
                continue

    for entry in _table_entries(document.get("folder")):
        path = entry.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        value = path.strip()
        pure = PurePosixPath(value)
        if (
            pure.is_absolute()
            and value != "/"
            and ".." not in pure.parts
            and len(value) <= 4096
            and not any(character in value for character in "\r\n\x00")
        ):
            return True
    return False
