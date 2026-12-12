"""Chaptarr's three PostgreSQL stores and remaining local SQLite state.

The native source owns its provider-selection contract. This module only reads
its configuration and prepares explicit, managed overrides; it never opens a
SQLite database, creates appdata, or rewrites native XML.
"""

from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import re
import stat

import defusedxml.ElementTree as ET
from defusedxml.common import DefusedXmlException


class ChaptarrPostgresError(ValueError):
    """An unsafe or contradictory database selection, without credential values."""


CHAPTARR_POSTGRES_ROLES = ("main", "log", "cache")
_FIELDS = {
    "host": "Host",
    "port": "Port",
    "user": "User",
    "password": "Password",
    "maindb": "MainDb",
    "logdb": "LogDb",
    "cachedb": "CacheDb",
}
_DEFAULT_NAMES = {role: "chaptarr-" + role for role in CHAPTARR_POSTGRES_ROLES}
_DEFAULTS = {
    "host": "",
    "port": 5432,
    "user": "",
    "password": "",
    **{role + "db": name for role, name in _DEFAULT_NAMES.items()},
}
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}\Z")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_PROTECTED = {"postgres", "template0", "template1"}
_MAX_XML_BYTES = 1024 * 1024


def _config_directory(config):
    value = config.get("config_dir", "/chaptarr/config")
    if (
        not isinstance(value, str)
        or not os.path.isabs(value)
        or "\x00" in value
        or ".." in Path(value).parts
    ):
        raise ChaptarrPostgresError(
            "Chaptarr config_dir must be its absolute state directory."
        )
    return Path(value)


def chaptarr_sqlite_paths(config):
    """Match native rebrand precedence without creating or opening missing files."""
    directory = _config_directory(config)
    candidates = [
        directory / name for name in ("chaptarr.db", "readarr.db", "audioarr.db")
    ]
    main = next((path for path in candidates if path.is_file()), candidates[0])
    return {
        "main": str(main),
        "log": str(directory / "logs.db"),
        "cache": str(directory / "cache.db"),
        "staging": str(directory / "staging.db"),
    }


def _xml_values(config):
    path = _config_directory(config) / "config.xml"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise ChaptarrPostgresError(
            "Chaptarr native database configuration could not be read safely."
        ) from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_XML_BYTES:
            raise ChaptarrPostgresError(
                "Chaptarr native configuration is not a bounded regular file."
            )
        content = os.read(descriptor, _MAX_XML_BYTES + 1)
        if len(content) > _MAX_XML_BYTES:
            raise ChaptarrPostgresError(
                "Chaptarr native configuration exceeds its safe size limit."
            )
    finally:
        os.close(descriptor)
    try:
        root = ET.fromstring(content)
    except (ET.ParseError, DefusedXmlException, ValueError) as error:
        raise ChaptarrPostgresError(
            "Chaptarr native database configuration is invalid XML."
        ) from error
    if root.tag != "Config":
        raise ChaptarrPostgresError(
            "Chaptarr native configuration has an unsupported root."
        )
    result = {}
    for key, field in _FIELDS.items():
        matches = root.findall("Postgres" + field)
        if len(matches) > 1:
            raise ChaptarrPostgresError(
                "Chaptarr native configuration has duplicate database settings."
            )
        if matches:
            result[key] = (matches[0].text or "").strip()
    return result


def _environment_key(value):
    parts = str(value).replace(":", "__").casefold().split("__")
    if (
        len(parts) == 3
        and parts[0] in {"chaptarr", "readarr", "audioarr"}
        and parts[1] == "postgres"
        and parts[2] in _FIELDS
    ):
        return parts[0], parts[2]
    return None


def _native_environment(config):
    env = config.get("env") or {}
    if not isinstance(env, dict):
        raise ChaptarrPostgresError("Chaptarr environment must be an object.")
    # ProcessHandler inherits the controller environment. Inspect only native
    # database selectors, never unrelated inherited credentials or settings.
    inherited = {
        key: value
        for key, value in os.environ.items()
        if _environment_key(key) is not None
    }
    return {**inherited, **env}


def _native_values(config):
    env = _native_environment(config)
    sections = {key: {} for key in ("chaptarr", "readarr", "audioarr")}
    for name, value in env.items():
        parsed = _environment_key(name)
        if parsed is None:
            continue
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ChaptarrPostgresError(
                "Chaptarr native PostgreSQL environment values must be strings or integers."
            )
        section, field = parsed
        value = str(value)
        if field in sections[section] and sections[section][field] != value:
            raise ChaptarrPostgresError(
                "Chaptarr environment has conflicting case-insensitive database keys."
            )
        sections[section][field] = value
    # PostgresOptions.GetOptions binds into the SAME object. A blank primary
    # Host triggers both legacy binds, in order, without another Host test.
    options = dict(sections["chaptarr"])
    if not str(options.get("host") or "").strip():
        options.update(sections["readarr"])
        options.update(sections["audioarr"])
    xml = _xml_values(config)
    result = {}
    for field, fallback in _DEFAULTS.items():
        if field == "port":
            try:
                selected = int(options.get(field, 0))
                value = selected if selected != 0 else int(xml.get(field, fallback))
            except (TypeError, ValueError) as error:
                raise ChaptarrPostgresError(
                    "Chaptarr PostgreSQL port must be valid."
                ) from error
            if not 1 <= value <= 65535:
                raise ChaptarrPostgresError(
                    "Chaptarr PostgreSQL port must be between 1 and 65535."
                )
            result[field] = value
        else:
            # Empty environment strings intentionally override XML, unlike null.
            result[field] = (
                options[field] if field in options else xml.get(field, fallback)
            )
    return result


def _names(values, *, allow_staging=False):
    result = {}
    for role in CHAPTARR_POSTGRES_ROLES:
        value = values.get(role)
        if (
            not isinstance(value, str)
            or not _NAME.fullmatch(value)
            or value.casefold() in _PROTECTED
            or value.casefold().startswith(("pg_", "dumb_sb_"))
            or (
                value.casefold().startswith("dumb_stage_")
                and not (allow_staging and value.startswith("dumb_stage_chaptarr_"))
            )
        ):
            raise ChaptarrPostgresError(
                "Chaptarr requires three valid, non-protected PostgreSQL database names."
            )
        result[role] = value
    if len(set(result.values())) != len(result):
        raise ChaptarrPostgresError(
            "Chaptarr main, log and cache databases must be distinct."
        )
    return result


def _resolved_names(config, native):
    return _names(
        {
            role: str(config.get("postgres_" + role + "_db") or "").strip()
            or native[role + "db"]
            for role in CHAPTARR_POSTGRES_ROLES
        }
    )


def chaptarr_postgres_databases(config):
    return _resolved_names(config, _native_values(config))


def _managed_connection(postgres_config):
    postgres = postgres_config or {}
    host = str(postgres.get("host", "127.0.0.1")).strip()
    if host.casefold() not in _LOOPBACK:
        raise ChaptarrPostgresError(
            "Managed Chaptarr PostgreSQL requires DUMB's local loopback server; external settings are retained."
        )
    try:
        port = int(postgres.get("port", 5432))
    except (TypeError, ValueError) as error:
        raise ChaptarrPostgresError("DUMB PostgreSQL port is invalid.") from error
    if isinstance(postgres.get("port"), bool) or not 1 <= port <= 65535:
        raise ChaptarrPostgresError("DUMB PostgreSQL port must be between 1 and 65535.")
    user = postgres.get("user", "DUMB")
    password = postgres.get("password", "postgres")
    if (
        not isinstance(user, str)
        or not user
        or not isinstance(password, str)
        or "\x00" in user
        or "\x00" in password
    ):
        raise ChaptarrPostgresError("DUMB PostgreSQL credentials are invalid.")
    return {"host": host, "port": port, "user": user, "password": password}


def _compatible_native(native, managed, databases):
    if not str(native["host"]).strip():
        return
    if (
        str(native["host"]).strip().casefold() != managed["host"].casefold()
        or native["port"] != managed["port"]
        or native["user"] != managed["user"]
        or any(
            native[role + "db"] != databases[role] for role in CHAPTARR_POSTGRES_ROLES
        )
    ):
        raise ChaptarrPostgresError(
            "Chaptarr has an explicit native PostgreSQL target that differs from managed DUMB PostgreSQL. Preserve it and resolve the database selection before enabling managed mode."
        )


def chaptarr_database_selection(config, postgres_config=None):
    """Return internal-only effective provider/targets; never expose its credentials."""
    native = _native_values(config)
    if config.get("postgres_enabled") is True:
        databases = _resolved_names(config, native)
        managed = _managed_connection(postgres_config)
        _compatible_native(native, managed, databases)
        return {
            "provider": "postgresql",
            "managed": True,
            "connection": managed,
            "databases": databases,
        }
    native_postgres = bool(str(native["host"]).strip())
    databases = (
        _names({role: native[role + "db"] for role in CHAPTARR_POSTGRES_ROLES})
        if native_postgres
        else _resolved_names(config, native)
    )
    return {
        "provider": "postgresql" if native_postgres else "sqlite",
        "managed": False,
        "connection": {
            field: native[field] for field in ("host", "port", "user", "password")
        },
        "databases": databases,
    }


def chaptarr_postgres_environment(
    config, postgres_config, *, databases=None, enabled=None, override_native=False
):
    """Prepare managed overrides on a COPY; unrelated native/profile secrets survive.

    A false opt-in preserves explicit native selections. Only an authorized
    isolated migration caller may force an explicit SQLite/provider override.
    """
    env = deepcopy(config.get("env") or {})
    selected = (
        config.get("postgres_enabled") is True if enabled is None else enabled is True
    )
    if not selected and not override_native:
        _native_values(config)
        return env
    _native_environment(config)  # Validate the service environment shape.
    inherited_selection = {
        key: value
        for key, value in os.environ.items()
        if _environment_key(key) is not None
    }
    env = {
        key: value
        for key, value in env.items()
        if _environment_key(key) is None
        or (not override_native and _environment_key(key)[0] != "chaptarr")
    }
    if not selected:
        env["Chaptarr__Postgres__Host"] = ""
        for key in inherited_selection:
            parsed = _environment_key(key)
            if parsed is not None and parsed[1] == "host":
                env[key] = ""
        return env
    target = (
        _names(databases, allow_staging=override_native)
        if databases is not None
        else chaptarr_postgres_databases(config)
    )
    managed = _managed_connection(postgres_config)
    if not override_native:
        _compatible_native(_native_values(config), managed, target)
    values = {
        **managed,
        **{role + "db": target[role] for role in CHAPTARR_POSTGRES_ROLES},
    }
    # Avoid case/colon aliases surviving ProcessHandler's environment overlay
    # with a different value in .NET's case-insensitive configuration provider.
    for key in inherited_selection:
        parsed = _environment_key(key)
        if parsed is not None and parsed[0] == "chaptarr":
            env[key] = str(values[parsed[1]])
    env.update(
        {
            "Chaptarr__Postgres__" + _FIELDS[key]: str(value)
            for key, value in values.items()
        }
    )
    return env


def configure_chaptarr_postgres_runtime(config_manager):
    """Register exactly three databases only for an enabled explicit managed opt-in."""
    service = config_manager.get("chaptarr") or {}
    if not service.get("enabled") or service.get("postgres_enabled") is not True:
        return False
    postgres = config_manager.get("postgres") or {}
    selection = chaptarr_database_selection(service, postgres)
    # Reuse the selected-service ownership inventory without changing the live
    # configuration or widening another service's retained database scope.
    from utils.service_backup_postgres import service_databases, ServicePostgresError

    snapshot = deepcopy(config_manager.config)
    snapshot.setdefault("postgres", {})["enabled"] = True
    try:
        specs = service_databases(snapshot, "chaptarr")
    except ServicePostgresError as error:
        raise ChaptarrPostgresError(
            "Chaptarr managed database ownership is shared or unavailable; no databases were registered."
        ) from error
    if {item["database"] for item in specs} != set(selection["databases"].values()):
        raise ChaptarrPostgresError(
            "Chaptarr managed database inventory is incomplete."
        )
    changed = postgres.get("enabled") is not True
    postgres["enabled"] = True
    entries = postgres.setdefault("databases", [])
    for name in selection["databases"].values():
        entry = next(
            (
                item
                for item in entries
                if isinstance(item, dict) and item.get("name") == name
            ),
            None,
        )
        if entry is None:
            entries.append({"name": name, "enabled": True})
            changed = True
        elif entry.get("enabled") is not True:
            entry["enabled"] = True
            changed = True
    if not config_manager.get("postgres"):
        config_manager.config["postgres"] = postgres
    return changed
