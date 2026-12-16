"""Cleanuparr's native database selection, without implicit data migration.

Upstream uses one PostgreSQL database with data/events/users schemas. Its server
loads cleanuparr.json after environment variables, so native file overrides must
be inspected as well as the managed environment. No SQLite file is opened here.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import secrets
import stat


class CleanuparrPostgresError(ValueError):
    """A database-selection error whose message contains no credentials."""


SQLITE_FILES = {"main": "cleanuparr.db", "events": "events.db", "users": "users.db"}
POSTGRES_SCHEMAS = ("data", "events", "users")
_KEYS = {
    "DATABASE_PROVIDER",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_USER",
    "POSTGRES_PASS",
    "POSTGRES_DB",
    "POSTGRES_EXTRA_PARAMS",
}
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}\Z")
_RESERVED = {"postgres", "template0", "template1"}
_MAX_CONFIG = 1024 * 1024


def _directory(instance):
    value = instance.get("config_dir") or "/cleanuparr/default"
    if (
        not isinstance(value, str)
        or not os.path.isabs(value)
        or "\x00" in value
        or ".." in Path(value).parts
    ):
        raise CleanuparrPostgresError(
            "Cleanuparr requires an absolute configuration directory."
        )
    return Path(value)


def cleanuparr_sqlite_paths(instance):
    return {key: str(_directory(instance) / name) for key, name in SQLITE_FILES.items()}


def _unique_object(pairs):
    result = {}
    seen = set()
    for key, value in pairs:
        normalized = str(key).casefold()
        if normalized in seen:
            raise CleanuparrPostgresError(
                "Cleanuparr native configuration contains duplicate keys."
            )
        seen.add(normalized)
        result[key] = value
    return result


def read_cleanuparr_native_config(instance):
    """Read a bounded native file without following a symbolic link."""
    path = _directory(instance) / "cleanuparr.json"
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise CleanuparrPostgresError(
            "Cleanuparr native configuration cannot be read safely."
        ) from error
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > _MAX_CONFIG
        ):
            raise CleanuparrPostgresError(
                "Cleanuparr native configuration must be a bounded regular file."
            )
        raw = os.read(descriptor, _MAX_CONFIG + 1)
        if len(raw) > _MAX_CONFIG:
            raise CleanuparrPostgresError(
                "Cleanuparr native configuration exceeds its size limit."
            )
    finally:
        os.close(descriptor)
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise CleanuparrPostgresError(
            "Cleanuparr native configuration is invalid JSON."
        ) from error
    if not isinstance(value, dict):
        raise CleanuparrPostgresError(
            "Cleanuparr native configuration must be an object."
        )
    return value


def _native_values(instance, environ=None):
    inherited = os.environ if environ is None else environ
    configured = instance.get("env") or {}
    if not isinstance(configured, dict):
        raise CleanuparrPostgresError("Cleanuparr environment must be an object.")
    values = {}
    for source in (inherited, configured, read_cleanuparr_native_config(instance)):
        for key, value in source.items():
            canonical = str(key).upper()
            if canonical in _KEYS:
                if value is not None and not isinstance(value, (str, int)):
                    raise CleanuparrPostgresError(
                        "Cleanuparr database selectors must be scalar values."
                    )
                text = str(value or "")
                values[canonical] = text if text.strip() else ""
    return values


def cleanuparr_postgres_database(instance):
    value = instance.get("postgres_database")
    if not value:
        name = (
            instance.get("instance_name")
            or instance.get("name")
            or Path(str(instance.get("config_dir") or "default")).name
        )
        slug = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_") or "default"
        value = "cleanuparr_" + slug
    if (
        not isinstance(value, str)
        or not _NAME.fullmatch(value)
        or value.lower() in _RESERVED
    ):
        raise CleanuparrPostgresError(
            "Cleanuparr requires a distinct, valid PostgreSQL database name."
        )
    return value


def _managed_values(instance, postgres):
    postgres = postgres or {}
    host = str(postgres.get("host") or "127.0.0.1").strip()
    try:
        port = int(postgres.get("port") or 5432)
    except (TypeError, ValueError) as error:
        raise CleanuparrPostgresError(
            "The managed PostgreSQL port is invalid."
        ) from error
    user = str(postgres.get("user") or "DUMB")
    password = str(postgres.get("password") or "")
    if host.lower() not in {"localhost", "127.0.0.1", "::1"} or not 1 <= port <= 65535:
        raise CleanuparrPostgresError(
            "Managed Cleanuparr PostgreSQL must use DUMB's local database endpoint."
        )
    if not user or not password:
        raise CleanuparrPostgresError(
            "Managed PostgreSQL credentials have not been configured."
        )
    return {
        "DATABASE_PROVIDER": "postgres",
        "POSTGRES_HOST": host,
        "POSTGRES_PORT": str(port),
        "POSTGRES_USER": user,
        "POSTGRES_PASS": password,
        "POSTGRES_DB": cleanuparr_postgres_database(instance),
        "POSTGRES_EXTRA_PARAMS": "",
    }


def _same_value(key, left, right):
    if key == "POSTGRES_PORT":
        try:
            return int(left) == int(right)
        except (TypeError, ValueError):
            return False
    if key == "POSTGRES_HOST":
        return left.lower() == right.lower() or {left.lower(), right.lower()} <= {
            "localhost",
            "127.0.0.1",
            "::1",
        }
    return str(left) == str(right)


def cleanuparr_database_selection(instance, postgres_config=None, *, environ=None):
    native = _native_values(instance, environ)
    provider = (native.get("DATABASE_PROVIDER") or "sqlite").strip().lower()
    if provider not in {"sqlite", "postgres"}:
        raise CleanuparrPostgresError(
            "Cleanuparr supports only sqlite and postgres database providers."
        )
    managed = instance.get("postgres_enabled") is True
    if managed:
        target = _managed_values(instance, postgres_config)
        for key, value in native.items():
            if key == "DATABASE_PROVIDER" and value.strip().lower() != "postgres":
                raise CleanuparrPostgresError(
                    "Native SQLite selection conflicts with managed PostgreSQL; use the migration workflow."
                )
            if (
                key != "DATABASE_PROVIDER"
                and value
                and not _same_value(key, value, target[key])
            ):
                raise CleanuparrPostgresError(
                    "Native PostgreSQL selection conflicts with DUMB's managed target; existing selections are preserved."
                )
        effective = target
        provider = "postgres"
    else:
        effective = native
    return {
        "provider": provider,
        "managed": managed,
        "host": effective.get("POSTGRES_HOST") if provider == "postgres" else None,
        "port": (
            effective.get("POSTGRES_PORT", "5432") if provider == "postgres" else None
        ),
        "user": effective.get("POSTGRES_USER") if provider == "postgres" else None,
        "database": effective.get("POSTGRES_DB") if provider == "postgres" else None,
        "schemas": list(POSTGRES_SCHEMAS) if provider == "postgres" else [],
    }


def cleanuparr_postgres_environment(instance, postgres_config=None, *, environ=None):
    selection = cleanuparr_database_selection(
        instance, postgres_config, environ=environ
    )
    env = copy.deepcopy(instance.get("env") or {})
    if selection["managed"]:
        # Case-insensitive .NET configuration must not see conflicting aliases.
        env = {
            key: value for key, value in env.items() if str(key).upper() not in _KEYS
        }
        env.update(_managed_values(instance, postgres_config))
    return env


def prepare_cleanuparr_database_config(instance, postgres_config=None):
    """Validate launch routing; an enable checkbox never migrates existing SQLite."""
    selection = cleanuparr_database_selection(instance, postgres_config)
    if selection["managed"]:
        native = _native_values(instance)
        if native.get(
            "DATABASE_PROVIDER", "sqlite"
        ).strip().lower() != "postgres" and any(
            os.path.lexists(path) for path in cleanuparr_sqlite_paths(instance).values()
        ):
            raise CleanuparrPostgresError(
                "Existing Cleanuparr SQLite data requires a successful rehearsal and explicit PostgreSQL migration; switching the provider is not migration."
            )
    return selection


def apply_cleanuparr_postgres_selection(instance, postgres_config, *, enabled):
    """Migration-only publication of the native provider and endpoint selection."""
    path = _directory(instance) / "cleanuparr.json"
    native = read_cleanuparr_native_config(instance)
    native = {
        key: value for key, value in native.items() if str(key).upper() not in _KEYS
    }
    selected = (
        _managed_values(instance, postgres_config)
        if enabled
        else {"DATABASE_PROVIDER": "sqlite"}
    )
    native.update(selected)
    if path.exists():
        write_cleanuparr_native_config(instance, native)
    instance["postgres_enabled"] = bool(enabled)
    if enabled:
        instance["postgres_database"] = selected["POSTGRES_DB"]
    env = {
        key: value
        for key, value in (instance.get("env") or {}).items()
        if str(key).upper() not in _KEYS
    }
    env.update(selected)
    instance["env"] = env


def write_cleanuparr_native_config(instance, document):
    """Publish through a held directory and file descriptor, never path chmod.

    The native directory is service-writable. Retain its owning user before any
    credential is written and keep the newly published file private (0600).
    """
    path = _directory(instance) / "cleanuparr.json"
    parent_fd = os.open(
        path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    original_fd = temporary_fd = None
    temporary = ".dumb-cleanuparr-" + secrets.token_hex(16)
    try:
        original_fd = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
        original = os.fstat(original_fd)
        if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
            raise CleanuparrPostgresError(
                "Cleanuparr native configuration changed before publication."
            )
        temporary_fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent_fd,
        )
        os.fchmod(temporary_fd, 0o600)
        if (original.st_uid, original.st_gid) != (os.geteuid(), os.getegid()):
            os.fchown(temporary_fd, original.st_uid, original.st_gid)
        with os.fdopen(os.dup(temporary_fd), "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        parent = os.fstat(parent_fd)
        observed_parent = path.parent.stat()
        if (parent.st_dev, parent.st_ino) != (
            observed_parent.st_dev,
            observed_parent.st_ino,
        ) or (
            current.st_dev,
            current.st_ino,
            current.st_mode,
            current.st_nlink,
            current.st_uid,
            current.st_gid,
            current.st_ctime_ns,
        ) != (
            original.st_dev,
            original.st_ino,
            original.st_mode,
            original.st_nlink,
            original.st_uid,
            original.st_gid,
            original.st_ctime_ns,
        ):
            raise CleanuparrPostgresError(
                "Cleanuparr native configuration identity changed; no publication was authorized."
            )
        staged = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
        descriptor = os.fstat(temporary_fd)
        if (staged.st_dev, staged.st_ino, staged.st_mode, staged.st_nlink) != (
            descriptor.st_dev,
            descriptor.st_ino,
            descriptor.st_mode,
            1,
        ):
            raise CleanuparrPostgresError(
                "Cleanuparr native staging identity changed; no publication was authorized."
            )
        os.replace(temporary, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        if original_fd is not None:
            os.close(original_fd)
        if temporary_fd is not None:
            os.close(temporary_fd)
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        os.close(parent_fd)


def _configure_target_postgres_runtime(config_manager, name):
    from utils.cleanuparr_settings import CleanuparrSetupError
    from utils.cleanuparr_transition_persistence import (
        _put,
        capture_configuration,
        configuration_changes,
        persist_configuration,
        present,
        validate_changes,
    )

    configuration = config_manager.config
    source = ((configuration.get("cleanuparr") or {}).get("instances") or {}).get(name)
    if (
        not isinstance(source, dict)
        or not source.get("enabled")
        or source.get("postgres_enabled") is not True
    ):
        return False
    postgres = configuration.get("postgres") or {}
    instance = {**source, "instance_name": name}
    prepare_cleanuparr_database_config(instance, postgres)
    env = cleanuparr_postgres_environment(instance, postgres)
    paths = [("cleanuparr", "instances", name, "env"), ("postgres", "enabled")]
    retained = getattr(config_manager, "_cleanuparr_postgres_persistence", {})
    guard = retained.get(name)
    changed = source.get("env") != env or postgres.get("enabled") is not True
    if not changed and guard is None:
        return False
    previous = configuration_changes(config_manager, paths)
    mutated = False
    try:
        if guard is None:
            guard = capture_configuration(config_manager, paths)
        changes = {paths[0]: present(env), paths[1]: present(True)}
        validate_changes(
            config_manager, guard, changes, owned_ram_changes=name in retained
        )
        # Keep the exact uncertainty proof for an explicit retry if atomic
        # publication raises after replacement. No other RAM field is restored.
        retained[name] = guard
        config_manager._cleanuparr_postgres_persistence = retained
        for path, state in changes.items():
            _put(configuration, path, state)
        mutated = True
        persist_configuration(config_manager, guard)
    except (CleanuparrSetupError, OSError, ValueError) as error:
        if guard is None or not guard.get("write_attempted"):
            if mutated:
                for path, state in previous.items():
                    _put(configuration, path, state)
            retained.pop(name, None)
        message = (
            str(error)
            if isinstance(error, CleanuparrSetupError)
            else "The saved controller configuration could not be read safely during scoped PostgreSQL setup; no unrelated settings were saved."
        )
        raise CleanuparrPostgresError(message) from None
    retained.pop(name, None)
    return True


def configure_cleanuparr_postgres_runtime(config_manager, *, target_instance_name=None):
    """Prepare explicit managed targets; never activate or migrate a service."""
    if target_instance_name is not None:
        return _configure_target_postgres_runtime(config_manager, target_instance_name)
    configuration = config_manager.config
    postgres = configuration.get("postgres") or {}
    changed = False
    for name, source in (
        (configuration.get("cleanuparr") or {}).get("instances") or {}
    ).items():
        if (
            not isinstance(source, dict)
            or not source.get("enabled")
            or source.get("postgres_enabled") is not True
        ):
            continue
        instance = {**source, "instance_name": name}
        prepare_cleanuparr_database_config(instance, postgres)
        env = cleanuparr_postgres_environment(instance, postgres)
        if source.get("env") != env:
            source["env"] = env
            changed = True
        if postgres.get("enabled") is not True:
            postgres["enabled"] = True
            configuration["postgres"] = postgres
            changed = True
    if changed:
        config_manager.save_config()
    return changed
