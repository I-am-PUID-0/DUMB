"""Private persistent configuration setup for the Kometa service."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

MAX_KOMETA_CONFIG_BYTES = 2 * 1024 * 1024


def prepare_kometa_config(
    config: dict, *, owner: tuple[int, int] | None = None
) -> tuple[bool, str | None]:
    """Seed Kometa's persistent YAML config once, keeping credentials private."""
    try:
        configured_root = Path(config.get("config_dir") or "/kometa")
        configured_file = Path(
            config.get("config_file") or configured_root / "config" / "config.yml"
        )
        if not configured_root.is_absolute() or not configured_file.is_absolute():
            return False, "Kometa paths must be absolute."

        root = configured_root.resolve()
        parent = configured_file.parent.resolve()
        try:
            parent.relative_to(root)
        except ValueError:
            return (
                False,
                "Kometa's config file must remain inside its runtime directory.",
            )

        if configured_file.is_symlink():
            return False, "Kometa's config file cannot be a symlink."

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
