"""Controller-qualified immutable runtime payloads, never application data."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from utils.runtime_install_state import RuntimeInstallState, SERVICES
from utils.zilean_runtime_layout import is_zilean_webroot_alias


def canonical_digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def runtime_install_state():
    from utils.config_loader import CONFIG_MANAGER

    path = getattr(CONFIG_MANAGER, "file_path", None)
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError("The actual controller configuration path is unavailable.")
    return RuntimeInstallState(path)


def artifact_key(service_key, selector, identity, compatibility):
    return canonical_digest(
        {
            "format": 1,
            "service": service_key,
            "selector": selector,
            "identity": identity,
            "compatibility": compatibility,
        }
    )


def qualified_artifact_key(profile_key, payload_digest):
    return canonical_digest(
        {"profile_key": profile_key, "artifact_manifest_sha256": payload_digest}
    )


def _checked_root(root, service_key, *, immutable=False):
    if service_key not in SERVICES:
        raise ValueError("Unsupported runtime artifact service.")
    root = Path(os.path.abspath(root))
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or (immutable and info.st_mode & 0o022)
    ):
        raise ValueError("Runtime payload root is not a controller-owned directory.")
    root = root.resolve()
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        contents = handle.read(4 * 1024 * 1024 + 1)
    if len(contents) > 4 * 1024 * 1024:
        raise ValueError("Runtime mount inventory exceeds its bound.")
    for line in contents.splitlines():
        fields = line.split()
        if len(fields) < 6:
            raise ValueError("Runtime mount inventory is unavailable.")
        value = fields[4]
        for encoded, decoded in (
            (r"\040", " "),
            (r"\011", "\t"),
            (r"\012", "\n"),
            (r"\134", "\\"),
        ):
            value = value.replace(encoded, decoded)
        if root in Path(value).parents:
            raise ValueError(
                "Runtime payload contains a nested mount; keep media/data separate."
            )
    return root


def validate_program_boundary(root, *, service_key):
    """Admit a program root without traversing nested mounts or application data."""
    return _checked_root(root, service_key)


def is_protected_riven_python_link(root, path):
    """Recognize Riven's image-bound relocatable Python 3.13 aliases.

    The DUMB image's Python 3.13 binary uses its /opt/python3.13/bin alias to
    locate the relocated standard library. Venv links must retain that alias;
    copying the binary or resolving the alias changes CPython's base prefix.
    """
    root = Path(root).absolute()
    path = Path(path).absolute()
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return False
    if (
        relative
        not in {
            "venv/bin/python",
            "venv/bin/python3",
            "venv/bin/python3.13",
        }
        or not path.is_symlink()
    ):
        return False
    alias = Path("/opt/python3.13/bin/python3.13")
    try:
        expected = alias.resolve(strict=True)
        target = path.resolve(strict=True)
        info = target.stat()
    except OSError:
        return False
    return bool(
        target == expected
        and stat.S_ISREG(info.st_mode)
        and info.st_uid in {0, os.geteuid()}
        and not info.st_mode & 0o022
        and info.st_mode & 0o111
    )


def _tree_digest(cache, root, *, immutable, service_key):
    root = _checked_root(root, service_key, immutable=immutable)
    excluded = ("bin",) if service_key == "bazarr" else ()
    zilean_alias = False
    count = 0
    for directory, directories, files in os.walk(root, followlinks=False):
        if Path(directory) == root and excluded:
            mutable = root / "bin"
            if os.path.lexists(mutable) and not stat.S_ISDIR(mutable.lstat().st_mode):
                raise ValueError(
                    "Bazarr's mutable helper directory must not be a symlink or file."
                )
            directories[:] = [name for name in directories if name not in excluded]
            files = [name for name in files if name not in excluded]
        for name in [*directories, *files]:
            count += 1
            if count > 250000:
                raise ValueError("Runtime artifact exceeds its entry budget.")
            path = Path(directory) / name
            info = path.lstat()
            if info.st_uid != os.geteuid():
                raise ValueError(
                    f"Runtime artifact owner is unsafe: {path.relative_to(root)}"
                )
            if stat.S_ISLNK(info.st_mode):
                if (
                    service_key == "zilean"
                    and path.relative_to(root).as_posix() == "wwwroot"
                ):
                    if not is_zilean_webroot_alias(root):
                        raise ValueError(
                            "Runtime artifact contains an unsafe Zilean alias."
                        )
                    zilean_alias = True
                elif path.is_dir():
                    raise ValueError("Runtime artifact contains a directory symlink.")
            elif not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError(
                    f"Runtime artifact type is unsafe: {path.relative_to(root)}"
                )
            elif immutable and info.st_mode & 0o022:
                raise ValueError(
                    f"Runtime artifact has group/other write permissions: {path.relative_to(root)}"
                )
            elif immutable and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ValueError(
                    f"Runtime artifact is hard-linked: {path.relative_to(root)}"
                )
    manifest_options = {}
    if service_key == "riven_backend":
        manifest_options["service_key"] = service_key
    if excluded:
        manifest_options["excluded"] = excluded
    if zilean_alias:
        manifest_options["service_key"] = "zilean"
    return canonical_digest(
        {
            "format": 1,
            "service": service_key,
            "entries": cache._manifest_for_tree(root, **manifest_options),
        }
    )


def payload_digest(cache, root, *, service_key):
    """Executable/cache authority: immutable controller-owned payload only."""
    return _tree_digest(cache, root, immutable=True, service_key=service_key)


def observation_digest(cache, root, *, service_key):
    """Concurrency observation only; never qualifies cache or executable bytes."""
    return _tree_digest(cache, root, immutable=False, service_key=service_key)


def normalize_candidate(root, *, service_key):
    """Normalize only new private builds, never live or restored artifacts."""
    root = _checked_root(root, service_key)
    rows = []
    for directory, directories, files in os.walk(root, followlinks=False):
        for path in [Path(directory), *(Path(directory) / name for name in files)]:
            if len(rows) >= 250000:
                raise ValueError("Runtime candidate exceeds its entry budget.")
            info = path.lstat()
            if info.st_uid != os.geteuid():
                raise ValueError(
                    f"Runtime candidate owner is unsafe: {path.relative_to(root)}"
                )
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(path)
                resolved = (path.parent / target).resolve()
                if (
                    os.path.isabs(target)
                    or root not in resolved.parents
                    or not resolved.is_file()
                ) and not (
                    service_key == "riven_backend"
                    and is_protected_riven_python_link(root, path)
                ):
                    raise ValueError(
                        f"Runtime candidate symlink is unsafe: {path.relative_to(root)}"
                    )
                continue
            if (
                not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                or stat.S_IMODE(info.st_mode) & 0o7000
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
            ):
                raise ValueError(
                    f"Runtime candidate type/link metadata is unsafe: {path.relative_to(root)}"
                )
            mode = (
                0o700
                if path == root
                else (
                    0o755
                    if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111
                    else 0o644
                )
            )
            rows.append((path, info, mode))
        for name in directories:
            if Path(directory, name).is_symlink():
                raise ValueError(
                    f"Runtime candidate contains a directory symlink: {Path(directory, name).relative_to(root)}"
                )
    for path, expected, mode in reversed(rows):
        current = path.lstat()
        if (
            current.st_dev,
            current.st_ino,
            current.st_mode,
            current.st_uid,
            current.st_nlink,
        ) != (
            expected.st_dev,
            expected.st_ino,
            expected.st_mode,
            expected.st_uid,
            expected.st_nlink,
        ):
            raise ValueError("Runtime candidate changed during permission validation.")
        path.chmod(mode, follow_symlinks=False)
