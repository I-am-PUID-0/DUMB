"""Private persistent configuration setup for the Kometa service."""

from __future__ import annotations

from collections.abc import Sequence
import os
import stat
import tempfile
from pathlib import Path

MAX_KOMETA_CONFIG_BYTES = 2 * 1024 * 1024
_KOMETA_ALIAS = Path("/kometa")


def resolve_kometa_runtime_root(directory: str | Path) -> Path:
    """Accept only the direct persistence alias created by user_management."""
    root = Path(directory)
    if not root.is_symlink():
        return root.resolve(strict=False)
    from utils.config_loader import CONFIG_MANAGER

    data_root = Path(str(CONFIG_MANAGER.get("data_root") or "/data"))
    expected = data_root / "kometa"
    if (
        root != _KOMETA_ALIAS
        or not data_root.is_absolute()
        or root.readlink() != expected
        or expected.resolve(strict=True) != expected
        or not expected.is_dir()
    ):
        raise ValueError("Kometa's runtime directory cannot be an unmanaged symlink.")
    return expected


def resolve_kometa_config_path(
    config: dict, *, runtime_dir: str | Path | None = None
) -> Path:
    """Resolve Kometa's config file and keep it inside its private runtime tree."""
    configured_root = Path(str(config.get("config_dir") or runtime_dir or "/kometa"))
    if not configured_root.is_absolute():
        if runtime_dir is None:
            raise ValueError("Kometa's config directory must be absolute.")
        configured_root = Path(runtime_dir) / configured_root
    if not configured_root.is_absolute():
        raise ValueError("Kometa's config directory must be absolute.")
    root = resolve_kometa_runtime_root(configured_root)

    configured_file = config.get("config_file")
    if configured_file:
        config_path = Path(str(configured_file))
        if not config_path.is_absolute():
            config_path = configured_root / config_path
    else:
        config_path = configured_root / "config" / "config.yml"
    if config_path.is_symlink():
        raise ValueError("Kometa's config file cannot be a symlink.")

    parent = config_path.parent.resolve(strict=False)
    try:
        parent.relative_to(root)
    except ValueError as error:
        raise ValueError(
            "Kometa's config file must remain inside its runtime directory."
        ) from error
    if config_path.name in {"", ".", ".."}:
        raise ValueError("Kometa's config file path is invalid.")
    return parent / config_path.name


def kometa_launch_command(command, config: dict) -> list[str]:
    """Use the configured Kometa YAML path while preserving other argv options."""
    if isinstance(command, (str, os.PathLike)):
        arguments = [os.fspath(command)]
    elif isinstance(command, Sequence) and not isinstance(command, (bytes, bytearray)):
        arguments = [os.fspath(argument) for argument in command]
    else:
        raise ValueError("Kometa command must be a non-empty argument sequence.")
    if not arguments or not arguments[0]:
        raise ValueError("Kometa command must be a non-empty argument sequence.")

    config_path = str(resolve_kometa_config_path(config))
    filtered = []
    index = 0
    separator = arguments.index("--") if "--" in arguments else len(arguments)
    while index < separator:
        argument = arguments[index]
        if argument in {"--config", "-c"}:
            if index + 1 >= len(arguments):
                raise ValueError("Kometa's --config option requires a file path.")
            index += 2
            continue
        if argument.startswith("--config=") or argument.startswith("-c="):
            index += 1
            continue
        filtered.append(argument)
        index += 1
    return [*filtered, "--config", config_path, *arguments[separator:]]


def prepare_kometa_config(
    config: dict, *, owner: tuple[int, int] | None = None
) -> tuple[bool, str | None]:
    """Seed Kometa's persistent YAML config once, keeping credentials private."""
    try:
        configured_root = Path(config.get("config_dir") or "/kometa")
        configured_file = resolve_kometa_config_path(config)
        root = resolve_kometa_runtime_root(configured_root)
        parent = configured_file.parent

        if configured_file.exists():
            metadata = configured_file.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                return False, "Kometa's config must be a regular, unlinked file."
            if metadata.st_size > MAX_KOMETA_CONFIG_BYTES:
                return False, "Kometa's config file exceeds the 2 MiB limit."
            os.chmod(configured_file.parent, 0o700)
            if owner is not None and os.geteuid() == 0:
                os.chown(configured_file.parent, *owner)
            os.chmod(configured_file, 0o600)
            if owner is not None and os.geteuid() == 0:
                os.chown(configured_file, *owner)
            return True, None

        template = configured_file.with_name(f"{configured_file.name}.template")
        if template.is_symlink():
            return False, "Kometa's bundled config template cannot be a symlink."
        template_metadata = template.lstat()
        if not stat.S_ISREG(template_metadata.st_mode):
            return False, "Kometa's bundled config template is not a regular file."
        if template_metadata.st_size > MAX_KOMETA_CONFIG_BYTES:
            return False, "Kometa's bundled config template exceeds the 2 MiB limit."

        content = template.read_text(encoding="utf-8")
        if not content.strip():
            return False, "Kometa's bundled config template is empty."

        configured_file.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(configured_file.parent, 0o700)
        if owner is not None and os.geteuid() == 0:
            os.chown(configured_file.parent, *owner)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=configured_file.parent,
            prefix=f".{configured_file.name}.",
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            if owner is not None and owner != (os.geteuid(), os.getegid()):
                try:
                    os.fchown(descriptor, *owner)
                except PermissionError:
                    if owner[0] != os.geteuid():
                        raise
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = -1
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            # link() creates the destination only if it does not exist. This
            # keeps a concurrently created user config from being replaced.
            os.link(temporary, configured_file)
            directory_fd = os.open(configured_file.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except FileExistsError:
            return False, "Kometa's config appeared during setup; retry the setup."
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        return True, None
    except FileNotFoundError:
        return (
            False,
            "Kometa's bundled config template is missing; install Kometa first.",
        )
    except (OSError, UnicodeError, ValueError) as error:
        return False, f"Unable to prepare Kometa's private config file: {error}"


def new_kometa_instance(template, name, schedule, data_root):
    """Generate a fresh installation, never a copy of a live instance's secrets."""
    import copy
    import re

    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", name)
        or name.lower() == "default"
    ):
        raise ValueError(
            "Use a unique name of 1–40 letters, digits, hyphens or underscores, excluding Default."
        )
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", schedule):
        raise ValueError("Use a daily time in 24-hour HH:MM format.")
    slug = name.lower()
    root = Path(data_root or "/data") / "kometa-instances" / slug
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError(
            "Kometa instances require an absolute, non-linked data directory."
        )
    instance = copy.deepcopy(template)
    instance.update(
        enabled=False,
        process_name=f"Kometa {name}",
        config_dir=str(root),
        config_file=str(root / "config/config.yml"),
        log_file=f"/log/kometa-{slug}.log",
        exclude_dirs=[str(root / "venv")],
        command=[str(root / "venv/bin/python"), "kometa.py", "--times", schedule],
    )
    return instance


def validate_kometa_instances(instances):
    """Reject shared runtime trees before any setup can clear or replace them."""
    roots = []
    names = set()
    logs = set()
    for instance in instances.values():
        root = Path(instance["config_dir"]).resolve()
        log = Path(instance["log_file"]).resolve()
        name = instance["process_name"].casefold()
        if (
            name in names
            or log in logs
            or any(
                root == other or root in other.parents or other in root.parents
                for other in roots
            )
        ):
            raise ValueError(
                "Kometa instances require distinct process names, logs and non-overlapping installation directories."
            )
        names.add(name)
        logs.add(log)
        roots.append(root)


def kometa_selection(options, instances, template, data_root):
    """Resolve exactly the requested instances for both preview and startup."""
    rows = options.get("instances", [{"instance_name": "Default"}])
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError("Choose between 1 and 32 Kometa instances.")
    selected = {}
    known = {k.casefold(): k for k in instances}
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"instance_name", "schedule"}:
            raise ValueError("Expected a Kometa instance name and daily schedule.")
        name = row.get("instance_name")
        if not isinstance(name, str) or name.casefold() in {
            k.casefold() for k in selected
        }:
            raise ValueError("Choose unique Kometa instance names.")
        if name == "Default":
            if "schedule" in row:
                raise ValueError("Default retains its existing schedule.")
            selected[name] = instances[name]
            continue
        schedule = row.get("schedule")
        if not isinstance(schedule, str):
            raise ValueError("Choose a daily time for each named Kometa instance.")
        candidate = new_kometa_instance(template, name, schedule, data_root)
        if name.casefold() in known:
            # A retry may encounter a persisted instance from the same setup.
            existing = instances.get(name) or {}
            if any(
                existing.get(k) != candidate[k]
                for k in ("process_name", "config_dir", "config_file", "command")
            ):
                raise ValueError(
                    "That Kometa instance already exists with different settings."
                )
            candidate = existing
        elif os.path.lexists(candidate["config_dir"]):
            raise ValueError("A retained Kometa installation already uses this name.")
        selected[name] = candidate
    validate_kometa_instances({**instances, **selected})
    return selected
