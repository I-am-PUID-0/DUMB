"""Install the official Kavita Linux release with digest and rollback checks."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import struct

from utils.kavita_settings import (
    KAVITA_BASE_URL,
    KAVITA_REPO_NAME,
    KAVITA_REPO_OWNER,
    KavitaConfigurationError,
    configure_kavita_first_run_template,
    ensure_private_kavita_data_dir,
    kavita_paths,
    sync_kavita_appsettings,
    validate_kavita_storage_paths,
)
from utils.transactional_install import DirectoryReleaseTransaction

_VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?)")
_SHA256 = re.compile(r"sha256:([0-9a-f]{64})")
_MARKER = ".dumb-kavita.json"
_MIN_SAFE_VERSION = (0, 9, 2, 0)
_ARCHITECTURES = {
    "x86_64": ("x64", 62),
    "amd64": ("x64", 62),
    "aarch64": ("arm64", 183),
    "arm64": ("arm64", 183),
}


class KavitaInstallError(RuntimeError):
    """The official Kavita runtime could not be installed safely."""


def _new_downloader():
    from utils.download import Downloader

    return Downloader()


def _version_parts(value: str) -> tuple[int, int, int, int] | None:
    match = _VERSION.fullmatch(str(value or ""))
    if not match:
        return None
    numbers = match.group(1).split("-", 1)[0].split(".")
    return tuple(int(number) for number in (numbers + ["0"] * 4)[:4])


def kavita_install_selector(config: dict) -> str:
    for key, expected in (
        ("repo_owner", KAVITA_REPO_OWNER),
        ("repo_name", KAVITA_REPO_NAME),
    ):
        if str(config.get(key) or expected).lower() != expected.lower():
            raise KavitaInstallError(
                "Kavita managed installs only accept the official Kareadita/Kavita repository."
            )
    if config.get("branch_enabled") or str(config.get("commit_sha") or "").strip():
        raise KavitaInstallError(
            "Kavita managed installs support only latest or an exact official stable release."
        )
    if not config.get("release_version_enabled"):
        return "latest"
    selector = str(config.get("release_version") or "").strip()
    if selector.lower() == "latest":
        return "latest"
    match = _VERSION.fullmatch(selector)
    if not match or "-" in match.group(1):
        raise KavitaInstallError(
            "Kavita release_version must be latest or an exact stable release tag, such as v0.9.2."
        )
    parts = _version_parts(selector)
    if parts is None or parts < _MIN_SAFE_VERSION:
        raise KavitaInstallError(
            "Kavita releases older than v0.9.2 contain a known authorization vulnerability and are not installable."
        )
    return f"v{match.group(1)}"


def kavita_architecture(
    machine: str | None = None, system: str | None = None
) -> tuple[str, int]:
    operating_system = str(system or platform.system()).lower()
    if operating_system != "linux":
        raise KavitaInstallError(
            f"Kavita managed installs require Linux; found {operating_system or 'unknown'}."
        )
    value = str(machine or platform.machine()).lower()
    architecture = _ARCHITECTURES.get(value)
    if not architecture:
        raise KavitaInstallError(
            f"Kavita managed installs support Linux amd64 and arm64; found {value or 'unknown'}."
        )
    return architecture


def _resolve_release(downloader, selector: str, architecture: str) -> dict:
    tag = selector
    if selector == "latest":
        tag, error = downloader.get_latest_release(
            KAVITA_REPO_OWNER, KAVITA_REPO_NAME, nightly=False
        )
        if not tag:
            raise KavitaInstallError(
                error or "Cannot resolve the latest Kavita release."
            )
    match = _VERSION.fullmatch(str(tag or ""))
    if not match:
        raise KavitaInstallError("Kavita returned an invalid release tag.")
    tag = f"v{match.group(1)}"
    parts = _version_parts(tag)
    if parts is None or parts < _MIN_SAFE_VERSION or "-" in tag:
        raise KavitaInstallError(
            "Kavita releases older than v0.9.2 or prerelease builds are not installable."
        )
    release, error = downloader.fetch_github_release_info(
        KAVITA_REPO_OWNER, KAVITA_REPO_NAME, tag
    )
    if (
        not isinstance(release, dict)
        or release.get("tag_name") != tag
        or release.get("draft")
        or release.get("prerelease")
    ):
        raise KavitaInstallError(
            error or "The requested Kavita release is not a published stable release."
        )

    asset_name = f"kavita-linux-{architecture}.tar.gz"
    assets = release.get("assets")
    asset = (
        next(
            (
                item
                for item in assets
                if isinstance(item, dict) and item.get("name") == asset_name
            ),
            None,
        )
        if isinstance(assets, list)
        else None
    )
    if not asset:
        raise KavitaInstallError(
            f"Kavita release {tag} has no exact Linux {architecture} archive."
        )
    digest = str(asset.get("digest") or "").lower()
    digest_match = _SHA256.fullmatch(digest)
    if not digest_match:
        raise KavitaInstallError(
            f"Kavita release asset {asset_name} has no published SHA-256 digest; refusing to install it."
        )
    expected_url = (
        f"https://github.com/{KAVITA_REPO_OWNER}/{KAVITA_REPO_NAME}"
        f"/releases/download/{tag}/{asset_name}"
    )
    if str(asset.get("browser_download_url") or "") != expected_url:
        raise KavitaInstallError(
            f"Kavita release asset {asset_name} does not use its official release URL."
        )
    return {
        "selector": selector,
        "version": match.group(1),
        "release_tag": tag,
        "architecture": architecture,
        "asset_name": asset_name,
        "download_url": expected_url,
        "digest": digest,
        "digest_hex": digest_match.group(1),
    }


def _read_metadata(runtime: Path) -> dict:
    marker = runtime / _MARKER
    try:
        if marker.stat().st_size > 64 * 1024:
            return {}
        value = json.loads(marker.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _valid_metadata(metadata: dict) -> bool:
    version = str(metadata.get("version") or "")
    tag = str(metadata.get("release_tag") or "")
    digest = str(metadata.get("digest") or "").lower()
    architecture = metadata.get("architecture")
    asset_name = str(metadata.get("asset_name") or "")
    parts = _version_parts(tag)
    version_match = _VERSION.fullmatch(version)
    tag_match = _VERSION.fullmatch(tag)
    return bool(
        metadata.get("repo_owner") == KAVITA_REPO_OWNER
        and metadata.get("repo_name") == KAVITA_REPO_NAME
        and version_match
        and tag_match
        and parts is not None
        and parts >= _MIN_SAFE_VERSION
        and "-" not in tag
        and version == tag_match.group(1)
        and architecture in {"x64", "arm64"}
        and _SHA256.fullmatch(digest)
        and asset_name == f"kavita-linux-{architecture}.tar.gz"
        and metadata.get("asset_url")
        == f"https://github.com/{KAVITA_REPO_OWNER}/{KAVITA_REPO_NAME}/releases/download/{tag}/{asset_name}"
        and isinstance(metadata.get("data_dir"), str)
        and os.path.isabs(metadata["data_dir"])
    )


def kavita_runtime_owned(runtime: str | Path) -> bool:
    root = Path(runtime)
    try:
        root_info = root.lstat()
        marker_info = (root / _MARKER).lstat()
    except OSError:
        return False
    effective_uid = getattr(os, "geteuid", lambda: root_info.st_uid)()
    if (
        not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != effective_uid
        or root_info.st_mode & 0o022
        or not stat.S_ISREG(marker_info.st_mode)
        or marker_info.st_uid != effective_uid
        or marker_info.st_mode & 0o022
    ):
        return False
    return _valid_metadata(_read_metadata(root))


def _service_can_traverse(path: str | Path, service_uid, service_gid) -> bool:
    """Return whether the configured service identity can search a directory tree."""
    if service_uid is None:
        return True
    try:
        service_uid = int(service_uid)
        service_gid = int(service_gid) if service_gid is not None else None
        if service_uid == 0:
            return True
        directory = Path(path).resolve()
        for candidate in (directory, *directory.parents):
            info = candidate.stat()
            if not stat.S_ISDIR(info.st_mode):
                return False
            if info.st_uid == service_uid:
                searchable = bool(info.st_mode & stat.S_IXUSR)
            elif service_gid is not None and info.st_gid == service_gid:
                searchable = bool(info.st_mode & stat.S_IXGRP)
            else:
                searchable = bool(info.st_mode & stat.S_IXOTH)
            if not searchable:
                return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    return True


def kavita_runtime_ready(
    runtime: str | Path,
    data_dir: str | Path | None = None,
    *,
    service_uid=None,
    service_gid=None,
) -> bool:
    root = Path(runtime)
    if not kavita_runtime_owned(root):
        return False
    metadata = _read_metadata(root)
    binary = root / "Kavita"
    version_file = root / "version.txt"
    config_link = root / "config"
    expected_data_dir = Path(data_dir or metadata.get("data_dir") or "").resolve()
    try:
        host_architecture, expected_machine_code = kavita_architecture()
        if metadata.get("architecture") != host_architecture:
            return False
        version = version_file.read_text(encoding="utf-8").strip()
        link_info = config_link.lstat()
        machine_code = _read_elf_machine(binary)
        if expected_data_dir != Path(metadata["data_dir"]).resolve():
            return False
    except (KavitaInstallError, OSError, KeyError, ValueError):
        return False
    return bool(
        stat.S_ISLNK(link_info.st_mode)
        and config_link.resolve() == expected_data_dir
        and expected_data_dir.is_dir()
        and binary.is_file()
        and not binary.is_symlink()
        and os.access(binary, os.X_OK)
        and machine_code == expected_machine_code
        and version == metadata.get("version")
        and metadata.get("web_base_url") == KAVITA_BASE_URL
        and (root / "wwwroot" / "index.html").is_file()
        and (root / "LICENSE.txt").is_file()
        and _service_can_traverse(root, service_uid, service_gid)
    )


def _read_elf_machine(binary: Path) -> int:
    with binary.open("rb") as handle:
        header = handle.read(20)
    if len(header) < 20 or header[:4] != b"\x7fELF" or header[5] != 1:
        raise ValueError("Kavita binary is not a little-endian ELF executable.")
    return struct.unpack("<H", header[18:20])[0]


def kavita_runtime_matches_selection(
    runtime: str | Path,
    selector: str,
    data_dir: str | Path | None = None,
    *,
    service_uid=None,
    service_gid=None,
) -> bool:
    root = Path(runtime)
    if not kavita_runtime_ready(
        root, data_dir, service_uid=service_uid, service_gid=service_gid
    ):
        return False
    metadata = _read_metadata(root)
    if selector == "latest":
        return True
    normalized = kavita_install_selector(
        {"release_version_enabled": True, "release_version": selector}
    )
    return metadata.get("release_tag") == normalized


def kavita_target_status(
    config: dict,
    *,
    downloader=None,
    machine: str | None = None,
    service_uid=None,
    service_gid=None,
) -> dict:
    selector = kavita_install_selector(config)
    architecture, _ = kavita_architecture(machine)
    target = _resolve_release(downloader or _new_downloader(), selector, architecture)
    paths = kavita_paths(config)
    runtime = Path(paths["runtime_dir"])
    ready = kavita_runtime_ready(
        runtime,
        paths["data_dir"],
        service_uid=service_uid,
        service_gid=service_gid,
    )
    current = _read_metadata(runtime) if ready else {}
    installed = bool(
        ready
        and kavita_runtime_matches_selection(
            runtime,
            selector,
            paths["data_dir"],
            service_uid=service_uid,
            service_gid=service_gid,
        )
        and current.get("version") == target["version"]
        and current.get("digest") == target["digest"]
    )
    return {
        **target,
        "current_version": current.get("version", ""),
        "available_version": target["version"],
        "current_release_tag": current.get("release_tag", ""),
        "current_digest": current.get("digest", ""),
        "installed": installed,
    }


def _safe_runtime_path(config: dict) -> Path:
    paths = validate_kavita_storage_paths(config)
    configured = Path(paths["runtime_dir"])
    if configured.is_symlink():
        raise KavitaInstallError("Kavita runtime_dir cannot be a symbolic link.")
    runtime = configured.resolve()
    if runtime == Path("/"):
        raise KavitaInstallError("Kavita runtime_dir cannot be root.")
    if runtime.exists():
        info = runtime.lstat()
        effective_uid = getattr(os, "geteuid", lambda: info.st_uid)()
        if not stat.S_ISDIR(info.st_mode):
            raise KavitaInstallError("Kavita runtime_dir must be a directory.")
        if info.st_uid != effective_uid or info.st_mode & 0o022:
            raise KavitaInstallError(
                "An existing Kavita runtime must be owned and writable only by the DUMB controller."
            )
        if any(runtime.iterdir()) and not kavita_runtime_owned(runtime):
            raise KavitaInstallError(
                "Kavita runtime_dir contains unrelated or unrecognized data; choose an empty controller-owned directory."
            )
    runtime.parent.mkdir(parents=True, exist_ok=True)
    return runtime


def _safe_data_dir(config: dict) -> Path:
    try:
        return ensure_private_kavita_data_dir(config)
    except KavitaConfigurationError as error:
        raise KavitaInstallError(str(error)) from error


def _prepare_candidate(
    candidate: Path, data_dir: Path, port: int, architecture: str
) -> None:
    template = candidate / "appsettings-init.json"
    configure_kavita_first_run_template(template, port)
    config_link = candidate / "config"
    if config_link.is_symlink():
        raise KavitaInstallError(
            "Kavita release unexpectedly contains a symbolic-link config directory."
        )
    if config_link.exists():
        if config_link.is_dir():
            shutil.rmtree(config_link)
        else:
            config_link.unlink()
    os.symlink(str(data_dir), str(config_link), target_is_directory=True)

    binary = candidate / "Kavita"
    if not binary.is_file() or binary.is_symlink():
        raise KavitaInstallError("Kavita release archive has no regular Kavita binary.")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    try:
        _, expected_machine_code = _ARCHITECTURES[
            "x86_64" if architecture == "x64" else "aarch64"
        ]
        if _read_elf_machine(binary) != expected_machine_code:
            raise KavitaInstallError(
                "Kavita binary architecture does not match the selected release asset."
            )
    except (OSError, ValueError, struct.error) as error:
        raise KavitaInstallError(
            "Kavita release binary failed its ELF architecture check."
        ) from error
    if (candidate / "wwwroot").is_symlink():
        raise KavitaInstallError("Kavita web root cannot be a symbolic link.")
    for path in (
        candidate / "wwwroot" / "index.html",
        candidate / "LICENSE.txt",
    ):
        if not path.is_file() or path.is_symlink():
            raise KavitaInstallError(
                f"Kavita release archive is missing {path.relative_to(candidate)}."
            )

    # The unprivileged server cannot rewrite controller-owned web assets.
    # Set the same base as appsettings before publishing the staged release.
    index = candidate / "wwwroot" / "index.html"
    if index.stat().st_nlink != 1 or index.stat().st_size > 2 * 1024 * 1024:
        raise KavitaInstallError("Unexpected Kavita web entry point.")
    page = index.read_bytes()
    managed = f'<base href="{KAVITA_BASE_URL}">'.encode()
    if page.count(b'<base href="/">') == 1:
        index.write_bytes(page.replace(b'<base href="/">', managed))
    elif page.count(managed) != 1:
        raise KavitaInstallError("Unrecognized Kavita web base URL.")


def install_kavita_runtime(
    config: dict,
    *,
    before_activate=None,
    force: bool = False,
    downloader=None,
    target: dict | None = None,
    service_uid=None,
    service_gid=None,
) -> dict:
    selector = kavita_install_selector(config)
    paths = kavita_paths(config)
    runtime = _safe_runtime_path(config)
    data_dir = _safe_data_dir(config)
    client = downloader or _new_downloader()
    architecture, _ = kavita_architecture()
    resolved = target or _resolve_release(client, selector, architecture)
    if resolved.get("selector") != selector:
        raise KavitaInstallError(
            "Resolved Kavita release does not match the configured selector."
        )
    if not force and kavita_runtime_matches_selection(
        runtime,
        selector,
        data_dir,
        service_uid=service_uid,
        service_gid=service_gid,
    ):
        current = _read_metadata(runtime)
        if (
            current.get("version") == resolved["version"]
            and current.get("digest") == resolved["digest"]
        ):
            return {**current, "runtime_dir": str(runtime)}

    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Kavita"
    )
    candidate = Path(transaction.prepare())
    try:
        candidate.chmod(0o700)
        transaction.mark_building()
        success, error = client.download_and_extract(
            resolved["download_url"],
            str(candidate),
            zip_folder_name="Kavita",
            expected_sha256=resolved["digest"],
        )
        if not success:
            raise KavitaInstallError(
                error or "Cannot download and verify the Kavita release asset."
            )
        _prepare_candidate(
            candidate, data_dir, int(config.get("port", 5000)), architecture
        )
        metadata = {
            "repo_owner": KAVITA_REPO_OWNER,
            "repo_name": KAVITA_REPO_NAME,
            "version": resolved["version"],
            "release_tag": resolved["release_tag"],
            "selector": selector,
            "architecture": architecture,
            "asset_name": resolved["asset_name"],
            "asset_url": resolved["download_url"],
            "digest": resolved["digest"],
            "data_dir": str(data_dir),
            "web_base_url": KAVITA_BASE_URL,
        }
        (candidate / _MARKER).write_text(
            json.dumps(metadata, sort_keys=True), encoding="utf-8"
        )
        (candidate / _MARKER).chmod(0o644)
        (candidate / "version.txt").write_text(
            resolved["version"] + "\n", encoding="utf-8"
        )
        (candidate / "version.txt").chmod(0o644)
        candidate.chmod(0o755)
        if not kavita_runtime_ready(
            candidate,
            data_dir,
            service_uid=service_uid,
            service_gid=service_gid,
        ):
            raise KavitaInstallError("Kavita candidate runtime is incomplete.")
        if before_activate is not None:
            before_activate()
        sync_kavita_appsettings(data_dir, int(config.get("port", 5000)))
        transaction.activate()
    except Exception:
        if transaction.activated:
            transaction.rollback()
        raise
    finally:
        if not transaction.activated:
            transaction.abandon()
    try:
        transaction.commit()
    except OSError as error:
        raise KavitaInstallError(
            "Kavita runtime was activated, but previous-runtime cleanup did not complete."
        ) from error
    return {**metadata, "runtime_dir": str(runtime)}
