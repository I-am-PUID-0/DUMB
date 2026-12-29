"""Image-built runtime origins, independent of runtime overrides and user data.

This module is deliberately standard-library-only so Docker can stamp a fresh
image after copying its finished programs. It never executes those programs.
An identical cached image layer keeps its origin; a newly executed local build
without an explicit build ID receives a fresh random origin token.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import sys
import tempfile
import uuid

ORIGIN_PATH = Path("/usr/share/dumb/runtime-origins.json")
ORIGIN_RELATIVE = Path("usr/share/dumb/runtime-origins.json")
CONTROLLER_MANIFEST = "controller-package.json"
CONTROLLER_TARGETS = ("main.py", "utils/processes.py", "api/api_service.py")
TRUSTED_UID = 0
MAX_MANIFEST_BYTES = 128 * 1024
MAX_ENTRIES = 300_000
MAX_PROGRAM_BYTES = 8 * 1024**3
MAX_FILE_BYTES = 2 * 1024**3
_IMAGE_PYTHON_ALIASES = frozenset(
    {Path("/usr/bin/python3.11"), Path("/usr/local/bin/python3.11")}
)
RUNTIME_PATHS = {
    "dumb_frontend": "/dumb/frontend",
    "cli_debrid": "/cli_debrid",
    "zilean": "/zilean",
}
_EXCLUSIONS = {
    "dumb_frontend": (
        ".env",
        ".env.local",
        ".env.production",
        ".output/cache",
        ".output/server/.cache",
        ".output/logs",
        ".output/server/logs",
        ".nuxt",
        "node_modules",
        "node-compile-cache",
        ".pnpm-store",
    ),
    "cli_debrid": (
        "data",
        "static/img/collection_poster_previews",
        ".env",
    ),
    "zilean": ("app/data", "app/src", ".env", "app/.env", ".dotnet-sdk"),
}
_REQUIRED = {
    "dumb_frontend": ("package.json", ".output/server/index.mjs"),
    "cli_debrid": (
        "main.py",
        "venv/pyvenv.cfg",
        "utilities/settings.py",
        "utilities/paths.py",
        "utilities/builtin_engine.py",
    ),
    "zilean": (
        "app/zilean-api.runtimeconfig.json",
        "app/scraper.runtimeconfig.json",
        "venv/pyvenv.cfg",
    ),
}
_IDENTITY_FIELDS = {
    "service_key",
    "build_id_sha256",
    "controller_sha256",
    "recipe_sha256",
    "abi_sha256",
    "repository",
    "source_kind",
    "requested_ref",
    "source_commit",
    "package_version",
}
_HASH = re.compile(r"[a-f0-9]{64}")


class RuntimeOriginError(RuntimeError):
    """Existing image-origin evidence is unsafe or inconsistent; preserve it."""


def _service(service_key):
    service_key = "cli_debrid" if service_key == "cli_battery" else service_key
    if service_key not in RUNTIME_PATHS:
        raise RuntimeOriginError("Unsupported image-built runtime origin.")
    return service_key


def runtime_exclusions(service_key):
    """Closed program/data boundary; callers cannot add arbitrary exclusions."""
    return _EXCLUSIONS[_service(service_key)]


def runtime_excluded(service_key, relative):
    """Shared projection predicate; never inspect excluded mutable contents."""
    relative = Path(relative)
    name = relative.name
    if (
        name == ".env"
        or name.startswith(".env.")
        or name.endswith((".pyc", ".pyo"))
        or any(part in {"__pycache__", "node-compile-cache"} for part in relative.parts)
    ):
        return True
    value = relative.as_posix()
    return any(
        value == item or value.startswith(item + "/")
        for item in runtime_exclusions(service_key)
    )


def _canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _stat_key(info):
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


def _immutable(info, *, directory=False, trusted_uid=None):
    trusted_uid = TRUSTED_UID if trusted_uid is None else trusted_uid
    return (
        info.st_uid == trusted_uid
        and not info.st_mode & 0o6022
        and (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        )
    )


def _directory(path, *, trusted_uid=None):
    """Pin every ancestor without following links; permit only system /tmp."""
    path = Path(os.path.abspath(path))
    trusted_uid = TRUSTED_UID if trusted_uid is None else trusted_uid
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            child = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=fd,
            )
            info = os.fstat(child)
            sticky = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if (
                info.st_uid not in {0, trusted_uid}
                or info.st_mode & 0o022
                and not sticky
            ):
                os.close(child)
                raise RuntimeOriginError("Runtime origin has an unsafe path ancestor.")
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _mounts():
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise RuntimeOriginError("Runtime mount inventory exceeds its bound.")
    result = []
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) < 6:
            raise RuntimeOriginError("Runtime mount inventory is unavailable.")
        value = fields[4]
        for encoded, decoded in (
            (r"\040", " "),
            (r"\011", "\t"),
            (r"\012", "\n"),
            (r"\134", "\\"),
        ):
            value = value.replace(encoded, decoded)
        result.append(Path(value))
    return result


def _read_at(parent, name, limit, *, immutable=True):
    fd = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
    )
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > limit
            or immutable
            and not _immutable(before)
        ):
            raise RuntimeOriginError(
                "Runtime origin requires bounded immutable regular files."
            )
        data = bytearray()
        while block := os.read(fd, min(1024 * 1024, limit + 1 - len(data))):
            data.extend(block)
            if len(data) > limit:
                raise RuntimeOriginError("Runtime origin file exceeds its bound.")
        try:
            named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            raise RuntimeOriginError(
                "An existing runtime origin file disappeared while reading."
            ) from None
        if _stat_key(before) != _stat_key(os.fstat(fd)) or _stat_key(
            before
        ) != _stat_key(named):
            raise RuntimeOriginError("Runtime origin file changed while reading.")
        return bytes(data)
    finally:
        os.close(fd)


def _hash_at(parent, name, *, trusted_uid=None):
    fd = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
    )
    try:
        before = os.fstat(fd)
        if (
            not _immutable(before, trusted_uid=trusted_uid)
            or before.st_size > MAX_FILE_BYTES
        ):
            raise RuntimeOriginError(
                "Baked runtime file is not immutable and controller-owned."
            )
        digest = hashlib.sha256()
        total = 0
        while block := os.read(fd, 1024 * 1024):
            total += len(block)
            if total > MAX_FILE_BYTES:
                raise RuntimeOriginError("Baked runtime file exceeds its bound.")
            digest.update(block)
        if _stat_key(before) != _stat_key(os.fstat(fd)) or _stat_key(
            before
        ) != _stat_key(os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise RuntimeOriginError("Baked runtime file changed while hashing.")
        return digest.hexdigest(), total
    finally:
        os.close(fd)


def _validate_legacy_zilean_webroot(root, root_fd, info, trusted_uid):
    """Recognize only setup's historical alias; its public target stays hashed."""
    if not stat.S_ISLNK(info.st_mode) or info.st_nlink != 1:
        raise RuntimeOriginError("Legacy Zilean webroot is not a single alias.")
    target = os.readlink("wwwroot", dir_fd=root_fd)
    if target not in {"app/wwwroot", str(root / "app" / "wwwroot")}:
        raise RuntimeOriginError("Legacy Zilean webroot has an unexpected target.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    app_fd = os.open("app", flags, dir_fd=root_fd)
    try:
        if not _immutable(os.fstat(app_fd), directory=True, trusted_uid=trusted_uid):
            raise RuntimeOriginError("Legacy Zilean webroot parent is unsafe.")
        target_fd = os.open("wwwroot", flags, dir_fd=app_fd)
        try:
            if not _immutable(
                os.fstat(target_fd), directory=True, trusted_uid=trusted_uid
            ):
                raise RuntimeOriginError("Legacy Zilean webroot target is unsafe.")
        finally:
            os.close(target_fd)
    finally:
        os.close(app_fd)
    if _stat_key(info) != _stat_key(
        os.stat("wwwroot", dir_fd=root_fd, follow_symlinks=False)
    ):
        raise RuntimeOriginError("Legacy Zilean webroot changed while reading.")


def _program_digest(
    service_key, runtime_dir, *, trusted_uid=None, legacy_zilean_webroot=False
):
    service = _service(service_key)
    if legacy_zilean_webroot and service != "zilean":
        raise RuntimeOriginError("Legacy webroot projection is only for Zilean.")
    trusted_uid = TRUSTED_UID if trusted_uid is None else trusted_uid
    root = Path(os.path.abspath(runtime_dir))
    excludes = runtime_exclusions(service)
    for mount in _mounts():
        if mount == root or root in mount.parents:
            relative = mount.relative_to(root).as_posix()
            if not runtime_excluded(service, relative):
                raise RuntimeOriginError("Baked program contains a runtime mount.")
    root_fd = _directory(root, trusted_uid=trusted_uid)
    entries, total = [], 0
    legacy_alias_seen = False

    def walk(fd, prefix, depth):
        nonlocal total, legacy_alias_seen
        if depth > 96:
            raise RuntimeOriginError("Baked program exceeds its depth bound.")
        before = os.fstat(fd)
        if not _immutable(before, directory=True, trusted_uid=trusted_uid):
            raise RuntimeOriginError(
                "Baked runtime directory is not immutable and controller-owned."
            )
        with os.scandir(fd) as children:
            names = sorted(entry.name for entry in children)
        for name in names:
            relative = (prefix / name).as_posix()
            if runtime_excluded(service, relative):
                continue
            if len(entries) >= MAX_ENTRIES:
                raise RuntimeOriginError("Baked runtime exceeds its entry bound.")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if info.st_uid != trusted_uid:
                raise RuntimeOriginError("Baked runtime entry is not controller-owned.")
            if legacy_zilean_webroot and not prefix.parts and name == "wwwroot":
                _validate_legacy_zilean_webroot(root, fd, info, trusted_uid)
                legacy_alias_seen = True
                continue
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=fd,
                )
                try:
                    if _stat_key(info) != _stat_key(os.fstat(child)):
                        raise RuntimeOriginError(
                            "Baked runtime directory identity changed."
                        )
                    entries.append([relative, "directory", mode])
                    walk(child, prefix / name, depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                digest, size = _hash_at(fd, name, trusted_uid=trusted_uid)
                total += size
                if total > MAX_PROGRAM_BYTES:
                    raise RuntimeOriginError("Baked runtime exceeds its byte bound.")
                entries.append([relative, "file", mode, digest])
            elif stat.S_ISLNK(info.st_mode):
                target = os.readlink(name, dir_fd=fd)
                if (
                    info.st_nlink != 1
                    or len(target) > 4096
                    or not target
                    or "\x00" in target
                    or "\\" in target
                ):
                    raise RuntimeOriginError("Baked runtime link is invalid.")
                resolved = (root / prefix / target).resolve(strict=True)
                image_python = (
                    service in {"cli_debrid", "zilean"}
                    and relative
                    in {"venv/bin/python", "venv/bin/python3", "venv/bin/python3.11"}
                    and resolved in _IMAGE_PYTHON_ALIASES
                )
                if not resolved.is_relative_to(root) and not image_python:
                    raise RuntimeOriginError(
                        "Baked runtime link escapes its program boundary."
                    )
                if _stat_key(info) != _stat_key(
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                ):
                    raise RuntimeOriginError(
                        "Baked runtime link changed while reading."
                    )
                entries.append([relative, "symlink", target])
            else:
                raise RuntimeOriginError("Baked runtime contains a special file.")
        if _stat_key(before) != _stat_key(os.fstat(fd)):
            raise RuntimeOriginError("Baked runtime directory changed while reading.")

    try:
        walk(root_fd, Path(), 0)
        if legacy_zilean_webroot and not legacy_alias_seen:
            raise RuntimeOriginError("Legacy Zilean webroot alias is absent.")
        names = {entry[0] for entry in entries if entry[1] == "file"}
        if not all(name in names for name in _REQUIRED[service]):
            raise RuntimeOriginError("Baked runtime is missing a required entry point.")
        return _digest(
            {"schema_version": 1, "service_key": service, "entries": entries}
        )
    finally:
        os.close(root_fd)


def _valid_record(service, value):
    if not isinstance(value, dict):
        return False
    if not isinstance(value.get("baked_manifest_sha256"), str) or not isinstance(
        value.get("origin_sha256"), str
    ):
        return False
    if (
        not isinstance(value, dict)
        or set(value)
        != {"origin_sha256", "baked_manifest_sha256", "runtime_dir", "identity"}
        or value.get("runtime_dir") != RUNTIME_PATHS[service]
    ):
        return False
    identity = value.get("identity")
    if (
        not isinstance(identity, dict)
        or set(identity) != _IDENTITY_FIELDS
        or identity.get("service_key") != service
    ):
        return False
    if not all(
        isinstance(item, str)
        and len(item) <= 512
        and all(character.isprintable() for character in item)
        for item in identity.values()
    ):
        return False
    if (
        not all(
            _HASH.fullmatch(identity.get(name, ""))
            for name in (
                "build_id_sha256",
                "controller_sha256",
                "recipe_sha256",
                "abi_sha256",
            )
        )
        or _HASH.fullmatch(value.get("baked_manifest_sha256", "")) is None
        or _HASH.fullmatch(value.get("origin_sha256", "")) is None
    ):
        return False
    body = {key: item for key, item in value.items() if key != "origin_sha256"}
    return _digest(body) == value["origin_sha256"]


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RuntimeOriginError(
                "Runtime origin metadata contains duplicate fields."
            )
        result[key] = value
    return result


def _read_runtime_records():
    """Missing old-image evidence is normal; existing unsafe evidence is not."""
    path = Path(ORIGIN_PATH)
    try:
        parent = _directory(path.parent)
    except FileNotFoundError:
        return None
    try:
        if (
            not _immutable(os.fstat(parent), directory=True)
            or path.parent in _mounts()
            or path in _mounts()
        ):
            raise RuntimeOriginError("Runtime origin directory is unsafe or mounted.")
        try:
            raw = _read_at(parent, path.name, MAX_MANIFEST_BYTES)
        except FileNotFoundError:
            return None
        try:
            document = json.loads(raw, object_pairs_hook=_no_duplicates)
        except (ValueError, UnicodeError):
            raise RuntimeOriginError(
                "Existing runtime origin metadata is unreadable."
            ) from None
        if (
            not isinstance(document, dict)
            or set(document) != {"schema_version", "services"}
            or document["schema_version"] != 1
            or type(document["schema_version"]) is not int
            or not isinstance(document["services"], dict)
            or set(document["services"]) != set(RUNTIME_PATHS)
            or not all(
                _valid_record(key, item) for key, item in document["services"].items()
            )
        ):
            raise RuntimeOriginError("Existing runtime origin metadata is invalid.")
        return document["services"]
    finally:
        os.close(parent)


def read_runtime_origin(service_key):
    try:
        service = _service(service_key)
        records = _read_runtime_records()
        return records[service] if records is not None else None
    except RuntimeOriginError:
        raise
    except (OSError, ValueError, TypeError):
        raise RuntimeOriginError(
            "Existing runtime origin evidence is unavailable or unsafe."
        ) from None


def baked_payload_matches(service_key, runtime_dir, origin):
    service = _service(service_key)
    if not _valid_record(service, origin):
        return False
    try:
        return _program_digest(service, runtime_dir) == origin["baked_manifest_sha256"]
    except (OSError, ValueError, RuntimeOriginError):
        return False


def program_manifest_sha256(service_key, runtime_dir, *, trusted_uid=None):
    """Immutable ROOT program projection, not cache/executable admission."""
    try:
        return _program_digest(service_key, runtime_dir, trusted_uid=trusted_uid)
    except RuntimeOriginError:
        raise
    except (OSError, ValueError):
        raise RuntimeOriginError(
            "The immutable program projection is unavailable or unsafe."
        ) from None


def legacy_zilean_wwwroot_manifest_sha256(runtime_dir, *, trusted_uid=None):
    """Prove a setup-added alias against an old receipt, never adopt other drift.

    Only the validated root alias is omitted. Its app/wwwroot assets, every other
    program entry and their modes retain the ordinary immutable manifest rules.
    Callers may use a match to reconstruct a qualified candidate, not to rebaseline
    changed live bytes or rewrite the protected accepted receipt in place.
    """
    try:
        return _program_digest(
            "zilean",
            runtime_dir,
            trusted_uid=trusted_uid,
            legacy_zilean_webroot=True,
        )
    except RuntimeOriginError:
        raise
    except (OSError, ValueError):
        raise RuntimeOriginError(
            "The legacy Zilean webroot projection is unavailable or unsafe."
        ) from None


def origin_compatibility(origin):
    if (
        not isinstance(origin, dict)
        or not isinstance(origin.get("identity"), dict)
        or origin["identity"].get("service_key") not in RUNTIME_PATHS
        or not _valid_record(origin["identity"]["service_key"], origin)
    ):
        raise RuntimeOriginError(
            "Runtime origin compatibility requires validated evidence."
        )
    return {"image_origin_sha256": origin["origin_sha256"]}


def _source_fingerprint(root, *, controller_files=None):
    root = Path(root)
    result = []
    fixed = [
        root / item
        for item in ("Dockerfile", "pyproject.toml", "poetry.lock", "main.py")
    ]
    for name in ("api", "utils", "scripts"):
        directory = root / name
        if directory.is_dir() and not directory.is_symlink():
            fixed.extend(
                path
                for path in directory.rglob("*")
                if path.suffix
                in {".py", ".json", ".toml", ".lock", ".sh", ".js", ".mjs", ".cjs"}
                and "__pycache__" not in path.parts
            )
    if len(fixed) > 20000:
        raise RuntimeOriginError("Controller source fingerprint exceeds its bound.")
    for path in sorted(fixed):
        if not path.exists():
            continue
        relative = path.relative_to(root).as_posix()
        selected = controller_files is not None and relative in CONTROLLER_TARGETS
        parent = _directory(path.parent)
        try:
            data = _read_at(parent, path.name, 16 * 1024 * 1024, immutable=selected)
        finally:
            os.close(parent)
        digest = hashlib.sha256(data).hexdigest()
        result.append([relative, digest])
        if selected:
            controller_files[relative] = digest
    if not result:
        raise RuntimeOriginError("Controller source fingerprint is unavailable.")
    return _digest(result)


def _abi_profile():
    profile = {
        "system": platform.system(),
        "machine": platform.machine(),
        "libc": ":".join(platform.libc_ver()),
        "python_tag": str(sys.implementation.cache_tag),
    }
    for name, path in (
        ("python", Path(sys.executable).resolve()),
        ("node", Path("/usr/bin/node")),
        ("dotnet", Path("/usr/share/dotnet/dotnet")),
    ):
        if path.is_file():
            parent = _directory(path.parent)
            try:
                profile[name] = _hash_at(parent, path.name)[0]
            finally:
                os.close(parent)
    return profile


def write_runtime_origins(
    image_root="/",
    *,
    build_id=None,
    source_root=None,
    sources=None,
    abi=None,
    stamp_controller=False,
):
    """Build-only entry point: stamp finished fresh-image payloads, never adopt."""
    root = Path(image_root)
    build_id = str(build_id or uuid.uuid4())
    if len(build_id) > 4096 or not build_id.isprintable():
        raise RuntimeOriginError("Image build identity is invalid.")
    build_digest = hashlib.sha256(build_id.encode()).hexdigest()
    files = {} if stamp_controller else None
    controller = _source_fingerprint(source_root or root, controller_files=files)
    package = None
    if files is not None:
        if source_root is not None or set(files) != set(CONTROLLER_TARGETS):
            raise RuntimeOriginError("Expected the complete packaged controller.")
        # Bind a small projection of the exact source pass to the image origin.
        # Keep the runtime-origin schema closed and compatible with older readers.
        package = dict(
            schema_version=1,
            build_id_sha256=build_digest,
            source_sha256=controller,
            files=files,
        )
        controller = _digest(package)
    recipe_path = Path(source_root or root) / "Dockerfile"
    recipe_parent = _directory(recipe_path.parent)
    try:
        recipe = hashlib.sha256(
            _read_at(recipe_parent, recipe_path.name, 1024 * 1024, immutable=False)
        ).hexdigest()
    finally:
        os.close(recipe_parent)
    sources = sources or {}
    records = {}
    abi_sha = _digest(abi if abi is not None else _abi_profile())
    for service, directory in RUNTIME_PATHS.items():
        source = sources.get(service) or {}
        identity = {
            "service_key": service,
            "build_id_sha256": build_digest,
            "controller_sha256": controller,
            "recipe_sha256": recipe,
            "abi_sha256": abi_sha,
            "repository": str(
                source.get("repository")
                or {
                    "dumb_frontend": "I-am-PUID-0/dmbdb",
                    "cli_debrid": "godver3/clyde",
                    "zilean": "iPromKnight/zilean",
                }[service]
            ),
            "source_kind": str(source.get("source_kind") or "release"),
            "requested_ref": str(source.get("requested_ref") or "image-built"),
            "source_commit": str(source.get("source_commit") or ""),
            "package_version": str(
                source.get("package_version")
                or source.get("requested_ref")
                or "image-built"
            ),
        }
        record = {
            "baked_manifest_sha256": _program_digest(
                service, root / directory.lstrip("/")
            ),
            "runtime_dir": directory,
            "identity": identity,
        }
        record["origin_sha256"] = _digest(record)
        if not _valid_record(service, record):
            raise RuntimeOriginError("Image runtime source metadata is invalid.")
        records[service] = record
    path = root / ORIGIN_RELATIVE
    if package is not None:
        _publish_manifest(path.with_name(CONTROLLER_MANIFEST), package)
    _publish_manifest(path, {"schema_version": 1, "services": records})
    return records


def _publish_manifest(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = _directory(path.parent)
    try:
        if (
            not _immutable(os.fstat(parent), directory=True)
            or path.parent in _mounts()
            or path in _mounts()
        ):
            raise RuntimeOriginError("Image origin destination is unsafe or mounted.")
        try:
            existing = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not _immutable(existing):
            raise RuntimeOriginError("Existing image origin file is unsafe.")
        parent_before = os.fstat(parent)
        temporary = ".runtime-origins-" + uuid.uuid4().hex
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=parent,
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                os.fchmod(handle.fileno(), 0o644)
                handle.write(_canonical(document) + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            named_parent = _directory(path.parent)
            try:
                if (
                    parent_before.st_dev,
                    parent_before.st_ino,
                    parent_before.st_uid,
                    parent_before.st_gid,
                    parent_before.st_mode,
                ) != (
                    os.fstat(named_parent).st_dev,
                    os.fstat(named_parent).st_ino,
                    os.fstat(named_parent).st_uid,
                    os.fstat(named_parent).st_gid,
                    os.fstat(named_parent).st_mode,
                ):
                    raise RuntimeOriginError(
                        "The image origin destination changed during preparation."
                    )
            finally:
                os.close(named_parent)
            os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
    finally:
        os.close(parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="/")
    parser.add_argument("--source-root")
    parser.add_argument("--build-id", default=os.environ.get("DUMB_IMAGE_BUILD_ID"))
    arguments = parser.parse_args()
    source = {
        "dumb_frontend": {
            "repository": os.environ.get(
                "DUMB_FRONTEND_REPOSITORY", "I-am-PUID-0/dmbdb"
            ),
            "source_kind": os.environ.get("DUMB_FRONTEND_SOURCE_KIND", "release"),
            "requested_ref": os.environ.get("DUMB_FRONTEND_REF", "image-built"),
            "source_commit": os.environ.get("DUMB_FRONTEND_SHA", ""),
            "package_version": os.environ.get(
                "DUMB_FRONTEND_PACKAGE_VERSION", "image-built"
            ),
        },
        "cli_debrid": {
            "requested_ref": os.environ.get("CLI_DEBRID_TAG", "image-built")
        },
        "zilean": {"requested_ref": os.environ.get("ZILEAN_TAG", "image-built")},
    }
    write_runtime_origins(
        arguments.root,
        build_id=arguments.build_id,
        source_root=arguments.source_root,
        stamp_controller=arguments.source_root is None,
        sources=source,
    )


if __name__ == "__main__":
    main()
