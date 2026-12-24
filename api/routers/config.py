from functools import wraps
from starlette.concurrency import run_in_threadpool
from utils.lifecycle_guard import require_stopped, StopRefused
from fastapi import APIRouter, HTTPException, Depends, Query, Request, Response
from typing import Union, Optional, Dict, Any, List
from pydantic import BaseModel
import copy
from utils.dependencies import (
    get_logger,
    get_process_handler,
    resolve_path,
    get_optional_current_user,
)
from utils.config_loader import CONFIG_MANAGER, find_service_config
from utils.config_write_lock import CONFIGURATION_WRITE_LOCK
from utils.infinidysk_v2_support import generation, validate_candidate
from utils.infinidysk_migration_admission import (
    INFINIDYSK_MIGRATION_ADMISSION_LOCK,
    infinidysk_namespace_migration_active,
    infinidysk_postgres_migration_active,
)
from utils.ai_diagnostics import record_config_change
from utils.traefik_setup import (
    ensure_ui_services_config,
    get_traefik_config_dir,
    get_traefik_dynamic_config_dir,
    setup_traefik,
    build_ui_services,
)
from jsonschema import validate, ValidationError
from ruamel.yaml import YAML
import os, json, configparser, xmltodict, ast, re, stat, tempfile


def _worker(function):
    @wraps(function)
    async def dispatch(*args, **kwargs):
        return await run_in_threadpool(function, *args, **kwargs)

    return dispatch


def _serialized_ui_write(function):
    # This route controls Traefik and never enters migration admission.
    @wraps(function)
    def write(*args, **kwargs):
        with CONFIGURATION_WRITE_LOCK:
            return function(*args, **kwargs)

    return _worker(write)


def _serialized_write(function):
    @wraps(function)
    def write(*args, **kwargs):
        # Match reset/lifecycle lock order; nested migration guards are reentrant.
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK, CONFIGURATION_WRITE_LOCK:
            return function(*args, **kwargs)

    return _worker(write)


class ConfigUpdateRequest(BaseModel):
    process_name: Optional[str] = None
    updates: Dict[str, Any]
    persist: bool = False


class ServiceConfigRequest(BaseModel):
    service_name: str
    updates: Union[dict, str, list] = None


class ProcessSchemaRequest(BaseModel):
    process_name: str


config_router = APIRouter()


class ServiceUiToggleRequest(BaseModel):
    enabled: bool = True


def validate_file_path(file_path):
    if not file_path.exists():
        raise HTTPException(
            status_code=500, detail=f"File path {file_path} does not exist."
        )
    if not os.access(file_path, os.W_OK):
        raise HTTPException(
            status_code=500, detail=f"Cannot write to file path {file_path}."
        )


def write_to_file(file_path, content):
    try:
        with open(file_path, "w") as file:
            if isinstance(content, str):
                file.write(content)
            elif isinstance(content, list):
                file.writelines(content)
            file.flush()
            os.fsync(file.fileno())
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to write to file {file_path}: {e}"
        )


def _normalize_direct_url(service, request: Request):
    direct_url = service.get("direct_url")
    if not direct_url:
        return service
    if service.get("direct_url_locked"):
        return service
    host = (service.get("host") or "").lower()
    if host and host not in ("127.0.0.1", "0.0.0.0", "::", "localhost"):
        return service
    port = service.get("port")
    if not port:
        return service
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    forwarded_host = request.headers.get("x-forwarded-host")
    host_header = forwarded_host or request.headers.get("host")
    request_host = None
    if host_header:
        request_host = host_header.split(",")[0].split(":")[0].strip()
    if not request_host:
        return service
    service["direct_url"] = f"{scheme}://{request_host}:{port}/"
    return service


def find_service_config(config, service_name, parent_path=""):
    for key, value in config.items():

        if isinstance(value, dict) and value.get("process_name") == service_name:
            return value, (f"{parent_path}.{key}" if parent_path else key)

        if isinstance(value, dict) and "instances" in value:
            for instance_name, instance in value["instances"].items():
                if (
                    isinstance(instance, dict)
                    and instance.get("process_name") == service_name
                ):
                    return instance, (
                        f"{parent_path}.{key}.instances.{instance_name}"
                        if parent_path
                        else f"{key}.instances.{instance_name}"
                    )

        if isinstance(value, dict):
            found, path = find_service_config(
                value, service_name, f"{parent_path}.{key}" if parent_path else key
            )
            if found:
                return found, path

    return None, None


def _deep_merge_dict(target: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in updates.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            _deep_merge_dict(existing, value)
        else:
            target[key] = value
    return target


def _normalize_legacy_global_config(config: Dict[str, Any]) -> Dict[str, Any]:
    if "nzbdav" in config and "infinidysk" in config:
        raise HTTPException(
            status_code=409,
            detail="Both 'nzbdav' and 'infinidysk' were supplied. DUMB will not guess which service identity owns the existing data.",
        )
    legacy_infinidysk = config.pop("nzbdav", None)
    if isinstance(legacy_infinidysk, dict):
        canonical = config.get("infinidysk")
        if isinstance(canonical, dict):
            legacy_infinidysk.update(canonical)
        config["infinidysk"] = legacy_infinidysk
    riven_backend = config.get("riven_backend")
    if isinstance(riven_backend, dict) and riven_backend.get("wait_for_dir") is None:
        riven_backend["wait_for_dir"] = ""
    return config


def _redact_notification_secrets(config: Dict[str, Any]) -> Dict[str, Any]:
    safe = copy.deepcopy(config)
    destinations = (
        safe.get("dumb", {}).get("notifications", {}).get("destinations", [])
        if isinstance(safe, dict)
        else []
    )
    for destination in destinations:
        if not isinstance(destination, dict):
            continue
        destination["url"] = ""
        destination["headers"] = {}
    services = (
        safe.get("dumb", {}).get("media_protection", {}).get("services", [])
        if isinstance(safe, dict)
        else []
    )
    for service in services:
        if not isinstance(service, dict):
            continue
        service["api_key_configured"] = bool(str(service.get("api_key") or "").strip())
        service["api_key"] = ""
    qbittorrent = (
        safe.get("dumb", {}).get("external_downloaders", {}).get("qbittorrent", {})
        if isinstance(safe, dict)
        else {}
    )
    if isinstance(qbittorrent, dict):
        qbittorrent["api_key_configured"] = bool(
            str(qbittorrent.get("api_key") or "").strip()
        )
        qbittorrent["api_key"] = ""
    return safe


def _preserve_redacted_notification_secrets(
    updates: Dict[str, Any], current_config: Dict[str, Any]
) -> Dict[str, Any]:
    """Preserve stored notification secrets in a redacted config round trip."""
    safe_updates = copy.deepcopy(updates)
    notifications = (safe_updates.get("dumb", {}) or {}).get("notifications")
    if not isinstance(notifications, dict):
        return safe_updates
    destinations = notifications.get("destinations")
    if not isinstance(destinations, list):
        return safe_updates

    current_destinations = (
        (current_config.get("dumb", {}) or {})
        .get("notifications", {})
        .get("destinations", [])
    )
    current_by_id = {
        destination.get("id"): destination
        for destination in current_destinations
        if isinstance(destination, dict) and destination.get("id")
    }
    for destination in destinations:
        if not isinstance(destination, dict):
            continue
        destination.pop("url_configured", None)
        destination.pop("headers_configured", None)
        current = current_by_id.get(destination.get("id"))
        if not isinstance(current, dict):
            continue
        if not str(destination.get("url") or "").strip():
            destination["url"] = current.get("url", "")
        if not destination.get("headers"):
            destination["headers"] = copy.deepcopy(current.get("headers", {}))
    return safe_updates


def _preserve_redacted_media_protection_secrets(
    updates: Dict[str, Any], current_config: Dict[str, Any]
) -> Dict[str, Any]:
    """Preserve media API keys omitted by a redacted full-config edit."""
    safe_updates = copy.deepcopy(updates)
    media_protection = (safe_updates.get("dumb", {}) or {}).get("media_protection")
    if not isinstance(media_protection, dict):
        return safe_updates
    services = media_protection.get("services")
    if not isinstance(services, list):
        return safe_updates
    current_services = (
        (current_config.get("dumb", {}) or {})
        .get("media_protection", {})
        .get("services", [])
    )
    current_by_name = {
        str(service.get("process_name") or "").strip().lower(): service
        for service in current_services
        if isinstance(service, dict) and service.get("process_name")
    }
    for service in services:
        if not isinstance(service, dict):
            continue
        service.pop("api_key_configured", None)
        current = current_by_name.get(
            str(service.get("process_name") or "").strip().lower()
        )
        if isinstance(current, dict) and not str(service.get("api_key") or "").strip():
            service["api_key"] = current.get("api_key", "")
    return safe_updates


def _preserve_redacted_qbittorrent_secret(
    updates: Dict[str, Any], current_config: Dict[str, Any]
) -> Dict[str, Any]:
    """Keep the stored qBittorrent API key when a redacted config is resubmitted."""
    safe_updates = copy.deepcopy(updates)
    qbittorrent = (
        (safe_updates.get("dumb", {}) or {})
        .get("external_downloaders", {})
        .get("qbittorrent")
    )
    if not isinstance(qbittorrent, dict):
        return safe_updates
    qbittorrent.pop("api_key_configured", None)
    current = (
        (current_config.get("dumb", {}) or {})
        .get("external_downloaders", {})
        .get("qbittorrent", {})
    )
    if isinstance(current, dict) and not str(qbittorrent.get("api_key") or "").strip():
        qbittorrent["api_key"] = current.get("api_key", "")
    return safe_updates


def load_config_file(config_path):
    yaml = YAML(typ="safe")
    raw_config = None
    config_data = None
    config_format = None

    try:
        if config_path.suffix == ".json":
            with config_path.open("r") as file:
                raw_config = file.read()
                config_data = json.loads(raw_config)
                config_format = "json"
        elif config_path.suffix in [".yaml", ".yml"]:
            with config_path.open("r") as file:
                raw_config = file.read()
                config_data = yaml.load(raw_config)
                config_format = "yaml"
        elif config_path.suffix in [".conf", ".config"]:
            if "postgresql" in config_path.name.lower():
                lines, config_data = parse_postgresql_conf(config_path)
                raw_config = "".join(lines)
                config_format = "postgresql"
            else:
                config_data, raw_config = parse_rclone_config(config_path)
                config_format = "rclone"
        elif config_path.suffix == ".ini":
            config_data, raw_config = parse_ini_config(config_path)
            config_format = "ini"
        elif config_path.suffix == ".py":
            config_data = parse_python_config(config_path)
            with open(config_path, "r") as file:
                raw_config = file.read()
                config_format = "python"
        elif config_path.suffix == ".xml":
            with config_path.open("r", encoding="utf-8") as file:
                raw_config = file.read()
                config_data = xmltodict.parse(raw_config)
                config_format = "xml"
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported config file format: {config_path.suffix}",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load config file: {e}")

    return raw_config, config_data, config_format


def save_config_file(config_path, config_data, config_format, updates=None):
    yaml = YAML(typ="rt")
    safe_yaml = YAML(typ="safe")
    try:
        if updates and config_format == "xml" and isinstance(updates, str):
            try:
                parsed_updates = json.loads(updates)
            except json.JSONDecodeError:
                try:
                    xmltodict.parse(updates)
                except Exception as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="XML updates must be valid XML or a JSON object.",
                    ) from exc
                write_to_file(config_path, updates)
                return

            if not isinstance(parsed_updates, dict):
                raise HTTPException(
                    status_code=400,
                    detail="XML updates represented as JSON must be an object.",
                )
            updates = parsed_updates

        if updates:
            if isinstance(updates, dict):
                if config_format == "xml":
                    if len(config_data) == 1:
                        root_key = next(iter(config_data))
                        root_val = config_data.get(root_key)
                        if root_key not in updates and isinstance(root_val, dict):
                            root_val.update(updates)
                        else:
                            config_data.update(updates)
                    else:
                        config_data.update(updates)
                else:
                    config_data.update(updates)
            elif isinstance(updates, str):
                if config_format == "yaml":
                    updates_dict = safe_yaml.load(updates)
                    config_data.update(updates_dict)
                elif config_format == "json":
                    updates_dict = json.loads(updates)
                    config_data.update(updates_dict)
                elif config_format == "postgresql":
                    write_postgresql_conf(config_path, updates)
                    return
                elif config_format == "rclone":
                    write_rclone_config(config_path, updates)
                    return
                elif config_format == "python":
                    write_python_config(config_path, updates)
                    return
                elif config_format == "ini":
                    write_ini_config(config_path, updates)
                    return
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Unsupported updates format for {config_format}.",
                    )

        if config_format == "json":
            write_to_file(config_path, json.dumps(config_data, indent=4))
        elif config_format == "yaml":
            yaml.indent(mapping=2, sequence=4, offset=2)
            yaml.preserve_quotes = True
            with open(config_path, "w") as file:
                yaml.dump(config_data, file)
        elif config_format == "postgresql":
            write_postgresql_conf(config_path, config_data)
        elif config_format == "rclone":
            write_rclone_config(config_path, config_data)
        elif config_format == "python":
            write_python_config(config_path, config_data)
        elif config_format == "xml":
            existing_xml = ""
            if config_path.exists():
                with open(config_path, "r", encoding="utf-8") as file:
                    existing_xml = file.read()
            existing_has_decl = existing_xml.lstrip().startswith("<?xml")
            indent_str = None
            for line in existing_xml.splitlines():
                stripped = line.lstrip()
                if not stripped or stripped.startswith("<?xml"):
                    continue
                if line.startswith(("<", "</")):
                    continue
                if stripped.startswith("<"):
                    indent_str = line[: len(line) - len(stripped)]
                    break
            existing_body_lines = [
                line
                for line in existing_xml.splitlines()
                if line.strip() and not line.lstrip().startswith("<?xml")
            ]
            pretty_xml = len(existing_body_lines) > 1
            xml_text = xmltodict.unparse(
                config_data,
                pretty=pretty_xml,
                full_document=existing_has_decl,
                short_empty_elements=existing_xml.rstrip().endswith("/>"),
            )
            if isinstance(xml_text, bytes):
                xml_text = xml_text.decode("utf-8")
            if pretty_xml and indent_str is not None:
                xml_lines = []
                for line in xml_text.splitlines():
                    tab_count = 0
                    for ch in line:
                        if ch == "\t":
                            tab_count += 1
                        else:
                            break
                    if tab_count:
                        line = f"{indent_str * tab_count}{line[tab_count:]}"
                    xml_lines.append(line)
                xml_text = "\n".join(xml_lines)
            if existing_has_decl and not xml_text.lstrip().startswith("<?xml"):
                xml_text = f'<?xml version="1.0" encoding="utf-8"?>\n{xml_text}'
            if not existing_has_decl and xml_text.lstrip().startswith("<?xml"):
                xml_text = xml_text.lstrip()
                xml_text = "\n".join(xml_text.splitlines()[1:])
            if existing_xml.endswith("\r\n"):
                xml_text = xml_text.replace("\r\n", "\n").replace("\n", "\r\n")
                if not xml_text.endswith("\r\n"):
                    xml_text += "\r\n"
            elif existing_xml.endswith("\n") and not xml_text.endswith("\n"):
                xml_text += "\n"
            write_to_file(config_path, xml_text)
        elif config_format == "ini":
            write_ini_config(config_path, config_data)
        else:
            raise HTTPException(
                status_code=400, detail=f"Unsupported config format: {config_format}"
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save config file: {e}")


_POSTGRES_SETTING_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_POSTGRES_BARE_VALUE = re.compile(r"^[A-Za-z0-9_.:+-]+$")


def _split_postgresql_value_comment(value):
    """Split a PostgreSQL value from an inline comment without unquoting it."""
    quoted = False
    index = 0
    while index < len(value):
        character = value[index]
        if character == "'":
            if quoted and index + 1 < len(value) and value[index + 1] == "'":
                index += 2
                continue
            backslashes = 0
            cursor = index - 1
            while cursor >= 0 and value[cursor] == "\\":
                backslashes += 1
                cursor -= 1
            if backslashes % 2 == 0:
                quoted = not quoted
        elif character == "#" and not quoted:
            raw_value = value[:index].rstrip(" \t")
            return raw_value, value[len(raw_value) :], quoted
        index += 1

    raw_value = value.rstrip(" \t")
    return raw_value, value[len(raw_value) :], quoted


def _parse_postgresql_setting_line(line):
    newline = ""
    body = line
    if body.endswith("\r\n"):
        body, newline = body[:-2], "\r\n"
    elif body.endswith("\n"):
        body, newline = body[:-1], "\n"

    if not body.strip() or body.lstrip().startswith("#"):
        return None

    if "\n" in body:
        raise ValueError("invalid PostgreSQL setting line")

    # Scan the key once; an overlapping key/tail regex can backtrack
    # quadratically when a future caller supplies a malformed multiline value.
    cursor = 0
    while cursor < len(body) and body[cursor] in " \t":
        cursor += 1
    key_start = cursor
    initial = "_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    if cursor == len(body) or body[cursor] not in initial:
        raise ValueError("invalid PostgreSQL setting name")
    cursor += 1
    allowed = initial + "0123456789."
    while cursor < len(body) and body[cursor] in allowed:
        cursor += 1
    key = body[key_start:cursor]
    tail = body[cursor:]
    separator_match = re.match(r"^[ \t]*=[ \t]*", tail)
    if separator_match:
        separator = separator_match.group(0)
    else:
        separator_match = re.match(r"^[ \t]+", tail)
        if not separator_match:
            raise ValueError(f"PostgreSQL setting {key} is missing a separator")
        separator = separator_match.group(0)

    raw_value, suffix, unterminated_quote = _split_postgresql_value_comment(
        tail[len(separator) :]
    )
    if not raw_value:
        raise ValueError(f"PostgreSQL setting {key} has no value")
    if unterminated_quote:
        raise ValueError(f"PostgreSQL setting {key} has an unterminated quote")

    return {
        "indent": body[:key_start],
        "key": key,
        "separator": separator,
        "raw_value": raw_value,
        "suffix": suffix,
        "newline": newline,
    }


def _decode_postgresql_value(raw_value):
    value = raw_value.strip()
    if not value.startswith("'"):
        if "'" in value:
            raise ValueError("quote must delimit the complete PostgreSQL value")
        return value, False

    decoded = []
    index = 1
    while index < len(value):
        character = value[index]
        if character == "'":
            if index + 1 < len(value) and value[index + 1] == "'":
                decoded.append("'")
                index += 2
                continue
            if value[index + 1 :].strip():
                raise ValueError("characters follow the closing PostgreSQL value quote")
            return "".join(decoded), True
        if character == "\\" and index + 1 < len(value) and value[index + 1] == "'":
            decoded.extend((character, value[index + 1]))
            index += 2
            continue
        decoded.append(character)
        index += 1

    raise ValueError("unterminated PostgreSQL value quote")


def _normalize_postgresql_update_value(value):
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str):
        raise ValueError(f"unsupported PostgreSQL value type: {type(value).__name__}")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError("PostgreSQL values cannot contain NUL or line breaks")

    # Older DUMB APIs exposed the surrounding quotes as part of the editor
    # value. Accept that stale-browser payload once without quoting it again.
    submitted = value.strip()
    if submitted.startswith("'"):
        decoded, was_quoted = _decode_postgresql_value(submitted)
        if was_quoted:
            return decoded
    return value


def _format_postgresql_value(value, *, prefer_quoted=False):
    if prefer_quoted or not _POSTGRES_BARE_VALUE.fullmatch(value):
        return "'" + value.replace("'", "''") + "'"
    return value


def _validate_postgresql_conf_text(content):
    for number, line in enumerate(content.splitlines(keepends=True), start=1):
        try:
            parsed = _parse_postgresql_setting_line(line)
            if parsed:
                _decode_postgresql_value(parsed["raw_value"])
        except ValueError as error:
            raise ValueError(
                f"invalid PostgreSQL configuration on line {number}: {error}"
            ) from error


def _atomic_write_postgresql_conf(file_path, content):
    target = os.path.realpath(os.fspath(file_path))
    existing = os.stat(target, follow_symlinks=False)
    directory = os.path.dirname(target)
    descriptor, temporary = tempfile.mkstemp(
        dir=directory, prefix=f".{os.path.basename(target)}.", suffix=".tmp"
    )
    try:
        os.fchmod(descriptor, stat.S_IMODE(existing.st_mode))
        temporary_stat = os.fstat(descriptor)
        if (temporary_stat.st_uid, temporary_stat.st_gid) != (
            existing.st_uid,
            existing.st_gid,
        ):
            os.fchown(descriptor, existing.st_uid, existing.st_gid)
        with os.fdopen(descriptor, "w", newline="") as file:
            descriptor = -1
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, target)
        temporary = None
        try:
            directory_descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        except OSError:
            # Some network/FUSE filesystems do not support directory fsync.
            # The file itself is already flushed and atomically replaced.
            pass
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def parse_postgresql_conf(file_path):
    config = {}
    lines = []
    with open(file_path, "r", newline="") as file:
        for number, line in enumerate(file, start=1):
            lines.append(line)
            try:
                parsed = _parse_postgresql_setting_line(line)
                if parsed:
                    config[parsed["key"]] = _decode_postgresql_value(
                        parsed["raw_value"]
                    )[0]
            except ValueError as error:
                raise ValueError(
                    f"invalid PostgreSQL configuration on line {number}: {error}"
                ) from error
    return lines, config


def write_postgresql_conf(file_path, updates):
    validate_file_path(file_path)

    try:
        with open(file_path, "r", newline="") as file:
            lines = file.readlines()

        if isinstance(updates, str):
            _validate_postgresql_conf_text(updates)
            _atomic_write_postgresql_conf(file_path, updates)
            return

        elif isinstance(updates, dict):
            setting_lines = {}
            for index, line in enumerate(lines):
                parsed = _parse_postgresql_setting_line(line)
                if parsed:
                    # PostgreSQL applies the last active occurrence.
                    setting_lines[parsed["key"]] = (index, parsed)

            for key, value in updates.items():
                if not isinstance(key, str) or not _POSTGRES_SETTING_KEY.fullmatch(key):
                    raise ValueError(f"invalid PostgreSQL setting name: {key!r}")
                semantic_value = _normalize_postgresql_update_value(value)
                current = setting_lines.get(key)
                if current:
                    index, parsed = current
                    current_value, was_quoted = _decode_postgresql_value(
                        parsed["raw_value"]
                    )
                    if semantic_value == current_value:
                        continue
                    formatted_value = _format_postgresql_value(
                        semantic_value, prefer_quoted=was_quoted
                    )
                    lines[index] = (
                        f"{parsed['indent']}{key}{parsed['separator']}"
                        f"{formatted_value}{parsed['suffix']}{parsed['newline']}"
                    )
                else:
                    if lines and not lines[-1].endswith(("\n", "\r")):
                        lines[-1] += "\n"
                    formatted_value = _format_postgresql_value(semantic_value)
                    lines.append(f"{key} = {formatted_value}\n")

        content = "".join(lines)
        _validate_postgresql_conf_text(content)
        _atomic_write_postgresql_conf(file_path, content)

    except HTTPException:
        raise
    except ValueError as error:
        raise HTTPException(
            status_code=400, detail=f"Invalid PostgreSQL configuration: {error}"
        ) from None
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to write PostgreSQL config: {e}"
        ) from None


def parse_rclone_config(file_path):
    parser = configparser.ConfigParser()
    parser.read(file_path)
    config_data = {
        section: dict(parser.items(section)) for section in parser.sections()
    }

    with open(file_path, "r") as file:
        raw_text = file.read()

    return config_data, raw_text


def write_rclone_config(file_path, config_data):
    validate_file_path(file_path)

    if isinstance(config_data, str):
        write_to_file(file_path, config_data)
        return
    if not isinstance(config_data, dict):
        raise ValueError("Expected raw string or dict for Rclone config.")

    parser = configparser.ConfigParser()
    parser.optionxform = str
    for section, values in config_data.items():
        parser[section] = {}
        if isinstance(values, dict):
            for key, value in values.items():
                parser[section][key] = str(value)

    with open(file_path, "w") as file:
        parser.write(file)


def parse_ini_config(file_path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(file_path)
    config_data = {
        section: dict(parser.items(section, raw=True)) for section in parser.sections()
    }

    with open(file_path, "r") as file:
        raw_text = file.read()

    return config_data, raw_text


def write_ini_config(file_path, config_data):
    validate_file_path(file_path)

    if isinstance(config_data, str):
        write_to_file(file_path, config_data)
        return
    if not isinstance(config_data, dict):
        raise ValueError("Expected raw string or dict for INI config.")

    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    for section, values in config_data.items():
        parser[section] = {}
        if isinstance(values, dict):
            for key, value in values.items():
                parser[section][key] = str(value)

    with open(file_path, "w") as file:
        parser.write(file)


def parse_python_config(file_path):
    with open(file_path, "r") as file:
        tree = ast.parse(file.read(), filename=str(file_path))

    parsed = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or target.id.startswith("__"):
            continue
        try:
            parsed[target.id] = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            continue
    return parsed


def write_python_config(file_path, config_data):
    validate_file_path(file_path)

    if isinstance(config_data, str):
        config_data = ast.literal_eval(config_data)

    with open(file_path, "w") as file:
        for key, value in config_data.items():
            if isinstance(value, str):
                file.write(f'{key} = "{value}"\n')
            elif isinstance(value, dict):
                file.write(f"{key} = {value}\n")
            else:
                file.write(f"{key} = {value}\n")


def find_schema(schema, path_parts):
    schema_section = schema

    for idx, part in enumerate(path_parts):

        if isinstance(schema_section, dict) and part in schema_section:
            schema_section = schema_section[part]
            continue

        if "properties" in schema_section and part in schema_section["properties"]:
            schema_section = schema_section["properties"][part]
            continue

        if "patternProperties" in schema_section:
            for pattern, sub_schema in schema_section["patternProperties"].items():
                if re.search(pattern, part) is not None:
                    schema_section = sub_schema
                    break
            else:
                return None

        else:
            return None

    return schema_section


def _reject_infinidysk_postgres_reversal(
    current_service: dict,
    candidate_service: dict,
    current_postgres_config: dict,
    candidate_postgres_config: dict | None = None,
) -> None:
    """Reject API edits that would break PostgreSQL data or cutover evidence."""

    safe, error = validate_candidate(
        current_service,
        candidate_service,
        data_root=CONFIG_MANAGER.get("data_root") or "/data",
    )
    if not safe:
        raise HTTPException(status_code=400, detail=error)
    if generation(candidate_service) == "2":
        if candidate_postgres_config is not None:
            guarded = ("host", "port", "user", "password", "config_dir")
            if any(
                current_postgres_config.get(key) != candidate_postgres_config.get(key)
                for key in guarded
            ):
                from utils.infinidysk_v2_runtime import native_database_url

                url = native_database_url(
                    candidate_service, CONFIG_MANAGER.get("data_root") or "/data"
                )
                if str(url or "").startswith(("postgres:", "postgresql:")):
                    raise HTTPException(
                        status_code=409,
                        detail="Native PostgreSQL connection changes need a coordinated provider maintenance operation.",
                    )
        return

    from utils.service_postgres import validate_infinidysk_postgres_candidate_update

    safe, error = validate_infinidysk_postgres_candidate_update(
        current_service,
        candidate_service,
        current_postgres_config,
        candidate_postgres_config,
    )
    if not safe:
        raise HTTPException(status_code=400, detail=error)


def _validate_whisparr_update(
    candidate_service, previous_service=None, *, instance_name=None
):
    from utils.whisparr_profiles import (
        plan_whisparr_profile,
        whisparr_profile_defaults,
    )
    from utils.whisparr_settings import (
        WhisparrConfigurationError,
        resolve_whisparr_version,
    )

    try:
        candidate_service = copy.deepcopy(candidate_service)
        if previous_service:
            candidate_service.setdefault(
                "whisparr_profiles", whisparr_profile_defaults()
            )
        else:
            # New instances have no controller history to restore. Never turn
            # submitted profile tables into authoritative pending seed state.
            candidate_service["whisparr_profiles"] = whisparr_profile_defaults()
        candidate = plan_whisparr_profile(
            previous_service if previous_service else candidate_service,
            candidate_service,
            instance_name=instance_name,
        )
        resolve_whisparr_version(candidate)
        return candidate
    except WhisparrConfigurationError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@config_router.get("/")
@_worker
def get_config(
    process_name: Optional[str] = Query(
        None, description="If set, return only that service's config"
    ),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    if process_name:
        service_cfg, _ = find_service_config(CONFIG_MANAGER.config, process_name)
        if not service_cfg:
            logger.error(f"Service not found: {process_name}")
            raise HTTPException(status_code=404, detail="Service not found")
        return service_cfg

    return _redact_notification_secrets(CONFIG_MANAGER.config)


@config_router.post("/")
@_serialized_write
def update_config(
    request: ConfigUpdateRequest,
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    if request.process_name:
        process_name = request.process_name
        updates = request.updates
        persist = request.persist

        logger.info(
            f"Received update request for service '{process_name}' (persist={persist})"
        )

        service_config, service_path = find_service_config(
            CONFIG_MANAGER.config, process_name
        )
        if not service_config:
            logger.error(f"Service not found: {process_name}")
            raise HTTPException(status_code=404, detail="Service not found.")
        before_service_config = copy.deepcopy(service_config)

        path_parts = service_path.split(".")
        instance_schema = find_schema(
            CONFIG_MANAGER.schema.get("properties", {}), path_parts
        )
        if not instance_schema:
            logger.error(f"Schema not found for service: {process_name}")
            raise HTTPException(
                status_code=400,
                detail=f"Schema not found for service: {process_name}",
            )
        try:
            validate(instance=updates, schema=instance_schema)
        except ValidationError as e:
            loc = " -> ".join(map(str, e.absolute_path)) or "root"
            raise HTTPException(
                status_code=400,
                detail=f"Validation error in updates at '{loc}': {e.message}",
            )

        try:
            merged = {**service_config, **updates}
            validate(instance=merged, schema=instance_schema)
            if path_parts[:2] == ["kometa", "instances"]:
                from utils.kometa_settings import validate_kometa_instances

                try:
                    validate_kometa_instances(
                        {
                            **CONFIG_MANAGER.config["kometa"]["instances"],
                            path_parts[2]: merged,
                        }
                    )
                except ValueError as exc:
                    raise HTTPException(400, detail=str(exc)) from None
        except ValidationError as e:
            loc = " -> ".join(map(str, e.absolute_path)) or "root"
            raise HTTPException(
                status_code=400,
                detail=f"Validation error in merged config at '{loc}': {e.message}",
            )

        allowed_schema_keys = set((instance_schema.get("properties") or {}).keys())
        allowed_dynamic_keys = {
            "backup_destination_id",
            "symlink_backup_enabled",
            "symlink_backup_interval",
            "symlink_backup_start_time",
            "symlink_backup_path",
            "symlink_backup_include_broken",
            "symlink_backup_retention_count",
            "symlink_backup_roots",
        }
        config_key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
        if config_key == "whisparr":
            normalized = _validate_whisparr_update(
                merged, service_config, instance_name=path_parts[-1]
            )
            updates = {
                **updates,
                **{
                    key: value
                    for key, value in normalized.items()
                    if key not in merged or value != merged[key]
                },
            }
            merged = normalized
            validate(instance=merged, schema=instance_schema)
        guarded_service = config_key in {"infinidysk", "postgres"}
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            namespace_blocked = infinidysk_namespace_migration_active()
            postgres_blocked = (
                guarded_service and infinidysk_postgres_migration_active()
            )
            if namespace_blocked or postgres_blocked:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Configuration cannot change while an InfiniDysk namespace "
                        "migration is active or awaiting recovery. InfiniDysk and "
                        "PostgreSQL configuration is also frozen during its guarded "
                        "database migration."
                    ),
                )
            if config_key == "infinidysk":
                _reject_infinidysk_postgres_reversal(
                    service_config,
                    merged,
                    CONFIG_MANAGER.config.get("postgres", {}) or {},
                )
            elif config_key == "postgres":
                current_infinidysk = CONFIG_MANAGER.config.get("infinidysk", {}) or {}
                if isinstance(current_infinidysk, dict):
                    _reject_infinidysk_postgres_reversal(
                        current_infinidysk,
                        current_infinidysk,
                        service_config,
                        merged,
                    )
            if service_config != before_service_config:
                raise HTTPException(
                    status_code=409,
                    detail="Configuration changed. Reload and try again.",
                )
            for key in updates:
                if (
                    key not in service_config
                    and key not in allowed_schema_keys
                    and key not in allowed_dynamic_keys
                ):
                    logger.error(f"Invalid configuration key for {process_name}: {key}")
                    raise HTTPException(
                        status_code=400, detail=f"Invalid configuration key: {key}"
                    )

            service_config.update(updates)
            if persist:
                logger.info(f"Persisting updated config for service '{process_name}'")
                try:
                    CONFIG_MANAGER.save_config(process_name=process_name)
                except Exception:
                    service_config.clear()
                    service_config.update(before_service_config)
                    raise
                if config_key == "infinidysk":
                    try:
                        from utils.nzbdav_settings import patch_nzbdav_config

                        patched, err = patch_nzbdav_config()
                        if not patched and err:
                            logger.warning(
                                "InfiniDysk auto-sync after config update failed: %s",
                                err,
                            )
                    except Exception as exc:
                        logger.warning(
                            "InfiniDysk auto-sync after config update skipped: %s",
                            exc,
                        )

        if persist:
            record_config_change(
                before_service_config,
                service_config,
                process_name=process_name,
                actor=current_user,
                source="dumb_config",
                logger=logger,
            )
            try:
                config_key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
                if config_key in ("sonarr", "radarr", "lidarr", "sportarr", "whisparr"):
                    from utils.nzbdav_settings import patch_nzbdav_config

                    patched, err = patch_nzbdav_config()
                    if not patched and err:
                        logger.warning(
                            "InfiniDysk auto-sync after config update failed: %s", err
                        )
            except Exception as exc:
                logger.warning(
                    "InfiniDysk auto-sync after config update skipped: %s", exc
                )

        result = {
            "status": "service config updated",
            "process_name": process_name,
            "persisted": persist,
        }
        if config_key == "whisparr":
            result["config"] = copy.deepcopy(service_config)
        return result

    before_global_config = copy.deepcopy(CONFIG_MANAGER.config)
    updates = _preserve_redacted_notification_secrets(
        request.updates, CONFIG_MANAGER.config
    )
    updates = _preserve_redacted_media_protection_secrets(
        updates, CONFIG_MANAGER.config
    )
    updates = _preserve_redacted_qbittorrent_secret(updates, CONFIG_MANAGER.config)
    updates = _normalize_legacy_global_config(copy.deepcopy(updates))
    if not updates:
        raise HTTPException(
            status_code=400, detail="No updates provided for global config."
        )

    schema_root = getattr(CONFIG_MANAGER, "schema", None) or {}
    allowed_root_keys = set((schema_root.get("properties") or {}).keys())
    if allowed_root_keys:
        unknown_keys = set(updates.keys()) - allowed_root_keys
        if unknown_keys:
            unknown_key = next(iter(sorted(unknown_keys)))
            logger.error(f"Invalid global configuration key: {unknown_key}")
            raise HTTPException(
                status_code=400,
                detail=f"Invalid global configuration key: {unknown_key}",
            )

    logger.info("Performing global config update (deep merge)")

    merged_config = copy.deepcopy(CONFIG_MANAGER.config)
    _deep_merge_dict(merged_config, updates)
    _normalize_legacy_global_config(merged_config)

    try:
        validate(instance=merged_config, schema=schema_root)
    except ValidationError as e:
        path = getattr(e, "absolute_path", [])
        loc = " -> ".join(map(str, path)) or getattr(e, "path", None) or "root"
        detail = getattr(e, "message", str(e))
        raise HTTPException(
            status_code=400,
            detail=f"Validation error in global update at '{loc}': {detail}",
        )

    if "whisparr" in updates:
        previous_instances = (
            CONFIG_MANAGER.config.get("whisparr", {}).get("instances", {}) or {}
        )
        candidates = merged_config.get("whisparr", {}).get("instances", {}) or {}
        for instance_name, instance in candidates.items():
            normalized = _validate_whisparr_update(
                instance,
                previous_instances.get(instance_name, {}),
                instance_name=instance_name,
            )
            candidates[instance_name] = normalized
        # Persist the normalized profile paths along with the user's updates.
        updates["whisparr"] = copy.deepcopy(merged_config["whisparr"])

    infinidysk_updates = updates.get("infinidysk")
    guarded_update = isinstance(infinidysk_updates, dict) or "postgres" in updates
    with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
        namespace_blocked = infinidysk_namespace_migration_active()
        postgres_blocked = guarded_update and infinidysk_postgres_migration_active()
        if namespace_blocked or postgres_blocked:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Configuration cannot change while an InfiniDysk namespace "
                    "migration is active or awaiting recovery. InfiniDysk and "
                    "PostgreSQL configuration is also frozen during its guarded "
                    "database migration."
                ),
            )
        if guarded_update:
            current_infinidysk = CONFIG_MANAGER.config.get("infinidysk", {}) or {}
            candidate_infinidysk = merged_config.get("infinidysk", {}) or {}
            if isinstance(current_infinidysk, dict) and isinstance(
                candidate_infinidysk, dict
            ):
                _reject_infinidysk_postgres_reversal(
                    current_infinidysk,
                    candidate_infinidysk,
                    CONFIG_MANAGER.config.get("postgres", {}) or {},
                    merged_config.get("postgres", {}) or {},
                )

        if CONFIG_MANAGER.config != before_global_config:
            raise HTTPException(
                status_code=409, detail="Configuration changed. Reload and try again."
            )
        try:
            _deep_merge_dict(CONFIG_MANAGER.config, updates)
            _normalize_legacy_global_config(CONFIG_MANAGER.config)
            CONFIG_MANAGER.save_config()
        except Exception:
            CONFIG_MANAGER.config.clear()
            CONFIG_MANAGER.config.update(before_global_config)
            raise
        if isinstance(infinidysk_updates, dict):
            try:
                from utils.nzbdav_settings import patch_nzbdav_config

                patched, err = patch_nzbdav_config()
                if not patched and err:
                    logger.warning(
                        "InfiniDysk auto-sync after config update failed: %s", err
                    )
            except Exception as exc:
                logger.warning(
                    "InfiniDysk auto-sync after config update skipped: %s", exc
                )
    record_config_change(
        before_global_config,
        CONFIG_MANAGER.config,
        process_name=None,
        actor=current_user,
        source="dumb_config",
        logger=logger,
    )
    try:
        touched_keys = set(updates.keys())
        if not isinstance(infinidysk_updates, dict) and touched_keys.intersection(
            {"sonarr", "radarr", "lidarr", "sportarr", "whisparr"}
        ):
            from utils.nzbdav_settings import patch_nzbdav_config

            patched, err = patch_nzbdav_config()
            if not patched and err:
                logger.warning(
                    "InfiniDysk auto-sync after config update failed: %s", err
                )
    except Exception as exc:
        logger.warning("InfiniDysk auto-sync after config update skipped: %s", exc)

    if "seerr_sync" in updates:
        try:
            from utils.seerr_sync import start_seerr_sync_service

            start_seerr_sync_service()
        except Exception as exc:
            logger.warning("Seerr sync start after config update skipped: %s", exc)

    return {"status": "global config updated", "keys": list(updates.keys())}


@config_router.get("/schema")
def get_config_schema(current_user: str = Depends(get_optional_current_user)):
    return CONFIG_MANAGER.schema


@config_router.post("/process-config/schema")
def get_service_config_schema(
    req: ProcessSchemaRequest, current_user: str = Depends(get_optional_current_user)
) -> Dict[str, Any]:
    if not (CONFIG_MANAGER and CONFIG_MANAGER.schema and CONFIG_MANAGER.config):
        raise HTTPException(status_code=503, detail="Config/schema not loaded")

    node, path = find_service_config(CONFIG_MANAGER.config, req.process_name)
    if not node or not path:
        raise HTTPException(
            status_code=404, detail=f"process_name '{req.process_name}' not found"
        )

    path_parts: List[str] = [p for p in path.split(".") if p]
    root_props = (CONFIG_MANAGER.schema or {}).get("properties", {}) or {}
    schema_subtree: Optional[Dict[str, Any]] = find_schema(root_props, path_parts)
    if not schema_subtree:
        raise HTTPException(
            status_code=404,
            detail=f"Schema not found for config path '{path}' derived from '{req.process_name}'",
        )

    return schema_subtree


@config_router.post("/service-config")
@_serialized_write
def handle_service_config(
    request: ServiceConfigRequest,
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    service_name = request.service_name
    updates = request.updates
    logger.info(f"Handling config for service: {service_name}")

    service_config, service_path = find_service_config(
        CONFIG_MANAGER.config, service_name
    )

    if not service_config:
        logger.error(f"Service not found: {service_name}")
        raise HTTPException(status_code=404, detail="Service not found.")

    config_file_path = service_config.get("config_file")
    if not config_file_path:
        raise HTTPException(status_code=400, detail="No config file path defined.")

    config_path = resolve_path(config_file_path)
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="Config file not found.")

    if updates:
        config_key = str(service_path or "").split(".", 1)[0].strip().lower()
        guarded_service = config_key in {"infinidysk", "postgres"}
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            namespace_blocked = infinidysk_namespace_migration_active()
            postgres_blocked = (
                guarded_service and infinidysk_postgres_migration_active()
            )
            if namespace_blocked or postgres_blocked:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Service configuration files cannot change while an "
                        "InfiniDysk namespace migration is active or awaiting "
                        "recovery. InfiniDysk and PostgreSQL application "
                        "configuration is also frozen during its guarded "
                        "database migration."
                    ),
                )
            raw_config, config_data, config_format = load_config_file(config_path)
            before_service_file = copy.deepcopy(config_data)
            try:
                save_config_file(config_path, config_data, config_format, updates)
            except HTTPException:
                logger.error("Failed to validate service config update.")
                raise
            except Exception as e:
                logger.error(f"Failed to save config file: {e}")
                raise HTTPException(
                    status_code=500, detail=f"Failed to save config file: {e}"
                )

        logger.info(f"Config for {service_name} updated successfully.")
        try:
            _, after_service_file, _ = load_config_file(config_path)
        except Exception:
            after_service_file = config_data
        record_config_change(
            before_service_file,
            after_service_file,
            process_name=service_name,
            actor=current_user,
            source="service_config_file",
            logger=logger,
        )
        return {
            "status": "Config updated successfully",
            "service": service_name,
            "service_path": service_path,
        }

    raw_config, config_data, config_format = load_config_file(config_path)
    logger.info(f"Config for {service_name} retrieved successfully.")
    return {
        "service": service_name,
        "service_path": service_path,
        "config_format": config_format,
        "config": config_data,
        "raw": raw_config,
    }


@config_router.get("/service-ui-map")
@_worker
def get_service_ui_map(
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    """Get mapping of service names to config_key for routing."""
    try:
        services = build_ui_services()
        # Build a map of sanitized service name -> config_key
        # The sanitized name matches what appears in the URL path
        service_map = {}
        for service in services:
            if service.get("name") and service.get("config_key"):
                # Sanitize the name the same way Traefik config does
                # Replace spaces and forward slashes with underscores, then lowercase
                sanitized_name = (
                    service["name"].replace(" ", "_").replace("/", "_").lower()
                )
                service_map[sanitized_name] = service["config_key"]

        return service_map

    except Exception as e:
        logger.error(f"Failed to build service map: {e}")
        raise HTTPException(status_code=500, detail="Failed to build service map")


@config_router.get("/embedded-ui-routing/{service_name}")
async def get_embedded_ui_routing(
    service_name: str,
    response: Response,
    logger=Depends(get_logger),
):
    """Return minimal identity needed to select a native embedded adapter.

    An iframe cannot send the dashboard bearer stored in browser storage. This
    deliberately public, read-only identity contains no connection details and
    does not grant access to the service; its own authentication still applies.
    The full service inventory remains protected by dashboard authentication.
    """
    from starlette.concurrency import run_in_threadpool

    response.headers["Cache-Control"] = "no-store"
    if service_name in {".", ".."} or not re.fullmatch(
        r"[a-z0-9_.-]{1,128}", service_name
    ):
        raise HTTPException(
            status_code=404,
            detail="Embedded route not available",
            headers={"Cache-Control": "no-store"},
        )
    try:
        services = [
            service
            for service in await run_in_threadpool(build_ui_services)
            if service.get("config_key") in {"infinidysk", "nzbdav", "silo"}
            and str(service.get("name") or "")
            .replace(" ", "_")
            .replace("/", "_")
            .lower()
            == service_name
        ]
        if len(services) != 1:
            raise HTTPException(
                status_code=404,
                detail="Embedded route not available",
                headers={"Cache-Control": "no-store"},
            )
        service = services[0]
        return {
            key: service[key]
            for key in (
                "name",
                "config_key",
                "runtime_generation",
                "embedded_ui_protocol",
            )
            if key in service
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to identify embedded InfiniDysk routing")
        raise HTTPException(
            status_code=503,
            detail="Embedded route not available",
            headers={"Cache-Control": "no-store"},
        )


@config_router.get("/service-ui")
async def get_service_ui_links(
    request: Request,
    metadata_only: bool = False,
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    """Retrieve service UI links and generate Traefik configs dynamically."""
    from starlette.concurrency import run_in_threadpool

    try:
        if metadata_only:
            services = await run_in_threadpool(build_ui_services)
        else:
            traefik_config_dir = get_traefik_config_dir()
            services = await run_in_threadpool(
                ensure_ui_services_config, str(traefik_config_dir)
            )
        services = [_normalize_direct_url(service, request) for service in services]
        traefik_config_path = get_traefik_dynamic_config_dir() / "services.yaml"

        if not metadata_only:
            logger.info("Updated Traefik configuration for service UIs.")
        return {
            "enabled": bool(CONFIG_MANAGER.config.get("traefik", {}).get("enabled")),
            "services": services,
            "traefik_config": str(traefik_config_path),
        }

    except Exception as e:
        logger.error(f"Failed to fetch services: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch services")


@config_router.post("/service-ui")
@_serialized_ui_write
def toggle_service_ui(
    request: Request,
    body: ServiceUiToggleRequest,
    process_handler=Depends(get_process_handler),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    """Enable or disable embedded service UIs and manage Traefik."""
    traefik_cfg = CONFIG_MANAGER.config.setdefault("traefik", {})
    process_name = traefik_cfg.get("process_name", "Traefik")
    enabled = bool(body.enabled)
    previous = traefik_cfg.get("enabled", False)
    processes = getattr(process_handler, "process_names", {})
    was_running = isinstance(processes, dict) and process_name in processes
    stopped = started = False
    try:
        require_stopped(process_handler.stop_process(process_name))
        stopped = True
        traefik_cfg["enabled"] = enabled
        services = ensure_ui_services_config(str(get_traefik_config_dir()))
        services = [_normalize_direct_url(service, request) for service in services]
        if enabled:
            require_stopped(setup_traefik(process_handler))
            require_stopped(process_handler.start_process(process_name))
            started = True
        CONFIG_MANAGER.save_config(process_name=process_name)
        return {
            "enabled": enabled,
            "services": services,
            "traefik_config": str(get_traefik_dynamic_config_dir() / "services.yaml"),
        }
    except Exception as error:
        traefik_cfg["enabled"] = previous
        logger.error("Failed to toggle service UI: %s", error)
        if stopped:
            try:
                if started:
                    require_stopped(process_handler.stop_process(process_name))
                if was_running:
                    require_stopped(setup_traefik(process_handler))
                    require_stopped(process_handler.start_process(process_name))
            except Exception:
                logger.exception("Service UI recovery failed")
                raise HTTPException(
                    status_code=500,
                    detail="Service UI recovery failed. Check Traefik before retrying.",
                ) from None
        raise HTTPException(
            status_code=409 if isinstance(error, StopRefused) else 500,
            detail="Service UI change failed. Check Traefik and the service logs.",
        ) from None


@config_router.get("/onboarding-status")
async def onboarding_status(current_user: str = Depends(get_optional_current_user)):
    cfg = CONFIG_MANAGER.config
    return {
        "needs_onboarding": not cfg.get("dumb", {}).get("onboarding_completed", False)
    }


def _persist_onboarding(completed):
    with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
        section = CONFIG_MANAGER.config["dumb"]
        key = "onboarding_completed"
        previous = section.get(key)
        existed = key in section
        section[key] = completed
        try:
            CONFIG_MANAGER.save_config()
        except Exception:
            if existed:
                section[key] = previous
            else:
                section.pop(key, None)
            raise


@config_router.post("/onboarding-completed")
@_serialized_write
def onboarding_completed(
    logger=Depends(get_logger), current_user: str = Depends(get_optional_current_user)
):
    _persist_onboarding(True)
    logger.info("Onboarding completed successfully.")
    return {"status": "Onboarding completed successfully"}


@config_router.post("/reset-onboarding")
@_serialized_write
def reset_onboarding(
    logger=Depends(get_logger), current_user: str = Depends(get_optional_current_user)
):
    _persist_onboarding(False)
    logger.info("Onboarding status reset to false.")
    return {"status": "Onboarding status reset to false"}
