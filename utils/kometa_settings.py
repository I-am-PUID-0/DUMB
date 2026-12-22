"""Private persistent configuration setup for the Kometa service."""

from __future__ import annotations

from collections.abc import Sequence
import os
import stat
import tempfile
from pathlib import Path

MAX_KOMETA_CONFIG_BYTES = 2 * 1024 * 1024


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
    if configured_root.is_symlink():
        raise ValueError("Kometa's runtime directory cannot be a symlink.")
    root = configured_root.resolve(strict=False)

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
        root = configured_root.resolve(strict=False)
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
