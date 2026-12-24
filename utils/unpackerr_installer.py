"""Pinned, checksum-verified installer for the optional Unpackerr service."""

from __future__ import annotations

import os
import platform
import stat
from pathlib import Path

from utils.unpackerr_config import UnpackerrConfigurationError, unpackerr_config_path

UNPACKERR_RELEASE_VERSION = "v1.1.1"
UNPACKERR_RELEASE_ASSETS = {
    "386": {
        "asset_arch": "linux_386",
        "sha256": "bdaa0d2ca10df22841f8876906ed2176e3de3df6030db37d15f2c2b9172e18e6",
    },
    "amd64": {
        "asset_arch": "linux_amd64",
        "sha256": "19f924e08641ba84b6f386771ca0e90fbc22823f0565fa932f2bfade4fcf9806",
    },
    "arm64": {
        "asset_arch": "linux_arm64",
        "sha256": "d508acde7c30b30360744c184a712609e9920a9c9fbdb8a79bfbc8edc6055411",
    },
    "armv7": {
        "asset_arch": "linux_armv7",
        "sha256": "8625bfca78060264228e859e9e9a9cb12e2455425fc28eba04abcdd07038bf88",
    },
}
DEFAULT_UNPACKERR_CONFIG = """# Unpackerr is managed by DUMB. Configure an explicit [sonarr.<name>],
# [radarr.<name>] (including Whisparr as [radarr.whisparr]),
# [lidarr.<name>], [readarr.<name>],
# or [folder.<name>] table before starting the service.
# DUMB never imports Arr credentials or download paths automatically.

[webserver]
metrics = false
pprof = false
listen_addr = ""
ui_password = ""
"""


class UnpackerrInstallError(RuntimeError):
    """Unpackerr could not be installed with the pinned safe defaults."""


def unpackerr_asset_for_platform(machine: str | None = None) -> dict:
    machine = (machine or platform.machine()).strip().lower()
    arch = {
        "x86_64": "amd64",
        "x64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "armv7l": "armv7",
        "armv7": "armv7",
        "armhf": "armv7",
        "i386": "386",
        "i486": "386",
        "i586": "386",
        "i686": "386",
    }.get(machine)
    if not arch:
        raise UnpackerrInstallError(
            f"Unpackerr has no pinned Linux release asset for architecture {machine!r}."
        )
    return dict(UNPACKERR_RELEASE_ASSETS[arch])


def ensure_unpackerr_default_config(config: dict, owner: tuple[int, int] | None = None):
    """Create a minimal, non-extracting config without replacing user data."""
    try:
        path = unpackerr_config_path(config)
    except UnpackerrConfigurationError as error:
        raise UnpackerrInstallError(str(error)) from error
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise UnpackerrInstallError(
                "Unpackerr config_file must be a regular file, not a symbolic link."
            )
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            if owner and os.name != "nt":
                os.chown(path, owner[0], owner[1])
        except OSError as error:
            raise UnpackerrInstallError(
                "Unable to secure the existing Unpackerr config file permissions."
            ) from error
        return path

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(DEFAULT_UNPACKERR_CONFIG)
            handle.flush()
            os.fsync(handle.fileno())
        if owner and os.name != "nt":
            os.chown(path, owner[0], owner[1])
    except FileExistsError:
        return ensure_unpackerr_default_config(config, owner=owner)
    except OSError as error:
        raise UnpackerrInstallError(
            "Unable to create the safe Unpackerr config file."
        ) from error
    return path


def install_unpackerr_runtime(
    config: dict,
    downloader,
    force: bool = False,
    owner: tuple[int, int] | None = None,
) -> Path:
    """Install the exact Linux release asset and ensure its safe config exists."""
    version = str(config.get("release_version") or "").strip()
    if version != UNPACKERR_RELEASE_VERSION:
        raise UnpackerrInstallError(
            f"Only the pinned Unpackerr release {UNPACKERR_RELEASE_VERSION} is supported."
        )
    asset = unpackerr_asset_for_platform()
    runtime_dir = Path(str(config.get("runtime_dir") or "/opt/unpackerr"))
    if not runtime_dir.is_absolute():
        raise UnpackerrInstallError("Unpackerr runtime_dir must be an absolute path.")
    binary = runtime_dir / "unpackerr"
    marker = runtime_dir / "version.txt"

    installed_version = ""
    try:
        if marker.is_file() and not marker.is_symlink():
            installed_version = marker.read_text(encoding="ascii").strip()
    except OSError:
        installed_version = ""

    if (
        force
        or installed_version != version
        or not binary.is_file()
        or binary.is_symlink()
    ):
        runtime_dir.mkdir(parents=True, exist_ok=True)
        archive_name = (
            f"unpackerr_{version.removeprefix('v')}_{asset['asset_arch']}.tar.gz"
        )
        success, error = downloader.download_release_version(
            process_name=str(config.get("process_name") or "Unpackerr"),
            key="unpackerr",
            repo_owner="Unpackerr",
            repo_name="unpackerr",
            release_version=version,
            target_dir=str(runtime_dir),
            zip_folder_name=None,
            expected_sha256_override=asset["sha256"],
            cache_read=False,
            staging_validator=lambda staged: _validate_release_stage(staged),
        )
        if not success:
            raise UnpackerrInstallError(f"Unpackerr download failed: {error}")
        if not binary.is_file() or binary.is_symlink():
            raise UnpackerrInstallError(
                f"The verified Unpackerr asset did not contain {archive_name}'s binary."
            )
        try:
            binary.chmod(0o755)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(version + "\n", encoding="ascii")
        except OSError as error:
            raise UnpackerrInstallError(
                "Unable to finalize the Unpackerr runtime marker."
            ) from error

    ensure_unpackerr_default_config(config, owner=owner)
    return binary


def _validate_release_stage(staged_dir) -> tuple[bool, str | None]:
    binary = Path(staged_dir) / "unpackerr"
    if not binary.is_file() or binary.is_symlink():
        return False, "The release archive does not contain a regular unpackerr binary."
    return True, None
