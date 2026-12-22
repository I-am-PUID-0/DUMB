"""Install official Navidrome Linux release assets transactionally."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess

from utils.transactional_install import DirectoryReleaseTransaction
from utils.navidrome_settings import navidrome_paths

NAVIDROME_REPO_OWNER = "navidrome"
NAVIDROME_REPO_NAME = "navidrome"
_VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?)")
_SHA256 = re.compile(r"sha256:([0-9a-f]{64})")
_MARKER = ".dumb-navidrome.json"


class NavidromeInstallError(RuntimeError):
    """The official Navidrome runtime could not be installed safely."""


def _new_downloader():
    from utils.download import Downloader

    return Downloader()


def navidrome_install_selector(config: dict) -> str:
    if config.get("branch_enabled") or str(config.get("commit_sha") or "").strip():
        raise NavidromeInstallError(
            "Navidrome managed installs support only latest or an exact official release; branch and commit selectors are not supported."
        )
    for key, expected in (
        ("repo_owner", NAVIDROME_REPO_OWNER),
        ("repo_name", NAVIDROME_REPO_NAME),
    ):
        if str(config.get(key) or expected).lower() != expected:
            raise NavidromeInstallError(
                "Navidrome installation only accepts the official navidrome/navidrome repository."
            )
    if not config.get("release_version_enabled"):
        return "latest"
    selector = str(config.get("release_version") or "").strip()
    if selector.lower() == "latest":
        return "latest"
    match = _VERSION.fullmatch(selector)
    if not match:
        raise NavidromeInstallError(
            "Navidrome release_version must be latest or an exact release version such as v0.65.0."
        )
    return f"v{match.group(1)}"


def navidrome_architecture(
    machine: str | None = None, system: str | None = None
) -> str:
    operating_system = str(system or platform.system()).lower()
    if operating_system != "linux":
        raise NavidromeInstallError(
            f"Navidrome managed installs require Linux; found {operating_system or 'unknown'}."
        )
    value = str(machine or platform.machine()).lower()
    if value in {"x86_64", "amd64"}:
        return "amd64"
    if value in {"aarch64", "arm64"}:
        return "arm64"
    raise NavidromeInstallError(
        f"Navidrome managed installs support Linux amd64 and arm64; found {value or 'unknown'}."
    )


def _resolve_release(downloader, selector: str, architecture: str) -> dict:
    tag = selector
    if selector == "latest":
        tag, error = downloader.get_latest_release(
            NAVIDROME_REPO_OWNER, NAVIDROME_REPO_NAME, nightly=False
        )
        if not tag:
            raise NavidromeInstallError(
                error or "Cannot resolve the latest Navidrome release."
            )
    match = _VERSION.fullmatch(str(tag or ""))
    if not match:
        raise NavidromeInstallError("Navidrome returned an invalid release tag.")
    tag = f"v{match.group(1)}"
    release, error = downloader.fetch_github_release_info(
        NAVIDROME_REPO_OWNER, NAVIDROME_REPO_NAME, tag
    )
    if (
        not isinstance(release, dict)
        or release.get("tag_name") != tag
        or release.get("draft")
        or (selector == "latest" and release.get("prerelease"))
    ):
        raise NavidromeInstallError(
            error or "The requested Navidrome release is not published."
        )

    version = match.group(1)
    asset_name = f"navidrome_{version}_linux_{architecture}.tar.gz"
    assets = release.get("assets")
    asset = (
        next(
            (
                entry
                for entry in assets
                if isinstance(entry, dict) and entry.get("name") == asset_name
            ),
            None,
        )
        if isinstance(assets, list)
        else None
    )
    if not asset:
        raise NavidromeInstallError(
            f"Navidrome release {tag} has no exact Linux {architecture} tar.gz asset."
        )
    digest = str(asset.get("digest") or "").lower()
    if not _SHA256.fullmatch(digest):
        raise NavidromeInstallError(
            f"Navidrome release asset {asset_name} has no published SHA-256 digest; refusing to install it."
        )
    download_url = str(asset.get("browser_download_url") or "")
    expected_url = (
        f"https://github.com/{NAVIDROME_REPO_OWNER}/{NAVIDROME_REPO_NAME}"
        f"/releases/download/{tag}/{asset_name}"
    )
    if download_url != expected_url:
        raise NavidromeInstallError(
            f"Navidrome release asset {asset_name} does not use its official release URL."
        )
    return {
        "selector": selector,
        "version": version,
        "release_tag": tag,
        "architecture": architecture,
        "asset_name": asset_name,
        "download_url": expected_url,
        "digest": digest,
        "digest_hex": _SHA256.fullmatch(digest).group(1),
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
    asset_name = str(metadata.get("asset_name") or "")
    architecture = metadata.get("architecture")
    match = _VERSION.fullmatch(tag)
    return bool(match) and bool(
        metadata.get("repo_owner") == NAVIDROME_REPO_OWNER
        and metadata.get("repo_name") == NAVIDROME_REPO_NAME
        and _VERSION.fullmatch(version)
        and version == match.group(1)
        and architecture in {"amd64", "arm64"}
        and _SHA256.fullmatch(digest)
        and asset_name == f"navidrome_{version}_linux_{architecture}.tar.gz"
        and metadata.get("asset_url")
        == f"https://github.com/{NAVIDROME_REPO_OWNER}/{NAVIDROME_REPO_NAME}/releases/download/{tag}/{asset_name}"
    )


def navidrome_runtime_owned(runtime: str | Path) -> bool:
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


def navidrome_runtime_ready(runtime: str | Path) -> bool:
    root = Path(runtime)
    if not navidrome_runtime_owned(root):
        return False
    try:
        expected_architecture = navidrome_architecture()
    except NavidromeInstallError:
        return False
    binary = root / "navidrome"
    version_file = root / "version.txt"
    try:
        version = version_file.read_text(encoding="utf-8").strip()
        metadata = _read_metadata(root)
    except OSError:
        return False
    return bool(
        binary.is_file()
        and not binary.is_symlink()
        and version == metadata.get("version")
        and metadata.get("architecture") == expected_architecture
        and os.access(binary, os.X_OK)
    )


def navidrome_runtime_matches_selection(runtime: str | Path, selector: str) -> bool:
    root = Path(runtime)
    if not navidrome_runtime_ready(root):
        return False
    metadata = _read_metadata(root)
    if selector == "latest":
        return True
    normalized = navidrome_install_selector(
        {"release_version_enabled": True, "release_version": selector}
    )
    return metadata.get("release_tag") == normalized


def navidrome_target_status(
    config: dict, *, downloader=None, machine: str | None = None
) -> dict:
    selector = navidrome_install_selector(config)
    architecture = navidrome_architecture(machine)
    target = _resolve_release(downloader or _new_downloader(), selector, architecture)
    runtime = Path(config.get("runtime_dir") or "/opt/navidrome")
    ready = navidrome_runtime_ready(runtime)
    current = _read_metadata(runtime) if ready else {}
    installed = bool(
        ready
        and navidrome_runtime_matches_selection(runtime, selector)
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
    paths = navidrome_paths(config)
    configured = Path(paths["runtime_dir"])
    if configured.is_symlink():
        raise NavidromeInstallError("Navidrome runtime_dir cannot be a symbolic link.")
    runtime = configured.resolve()
    if runtime == Path("/"):
        raise NavidromeInstallError("Navidrome runtime_dir cannot be root.")
    if runtime.exists():
        info = runtime.lstat()
        effective_uid = getattr(os, "geteuid", lambda: info.st_uid)()
        if not stat.S_ISDIR(info.st_mode):
            raise NavidromeInstallError("Navidrome runtime_dir must be a directory.")
        if info.st_uid != effective_uid or info.st_mode & 0o022:
            raise NavidromeInstallError(
                "An existing Navidrome runtime must be owned and writable only by the DUMB controller."
            )
        if any(runtime.iterdir()) and not navidrome_runtime_owned(runtime):
            raise NavidromeInstallError(
                "Navidrome runtime_dir contains unrelated or unrecognized data; choose an empty controller-owned directory."
            )
    runtime.parent.mkdir(parents=True, exist_ok=True)
    return runtime


def _verify_candidate_binary(binary: Path, expected_version: str) -> None:
    if not binary.is_file() or binary.is_symlink():
        raise NavidromeInstallError("Navidrome release archive has no regular binary.")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NavidromeInstallError(
            "The Navidrome release binary could not be executed for validation."
        ) from error
    output = "\n".join((result.stdout or "", result.stderr or ""))
    if result.returncode != 0 or not re.search(
        rf"(?<!\d){re.escape(expected_version)}(?!\d)", output
    ):
        raise NavidromeInstallError(
            "Navidrome release binary validation failed or reported a different version."
        )


def install_navidrome_runtime(
    config: dict,
    *,
    before_activate=None,
    force: bool = False,
    downloader=None,
    target: dict | None = None,
) -> dict:
    selector = navidrome_install_selector(config)
    runtime = _safe_runtime_path(config)
    client = downloader or _new_downloader()
    resolved = target or _resolve_release(client, selector, navidrome_architecture())
    if resolved.get("selector") != selector:
        raise NavidromeInstallError(
            "Resolved Navidrome release does not match the configured selector."
        )
    if not force and navidrome_runtime_matches_selection(runtime, selector):
        current = _read_metadata(runtime)
        if (
            current.get("version") == resolved["version"]
            and current.get("digest") == resolved["digest"]
        ):
            return {**current, "runtime_dir": str(runtime)}

    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Navidrome"
    )
    candidate = Path(transaction.prepare())
    try:
        candidate.chmod(0o700)
        transaction.mark_building()
        success, error = client.download_and_extract(
            resolved["download_url"],
            str(candidate),
            expected_sha256=resolved["digest"],
        )
        if not success:
            raise NavidromeInstallError(
                error or "Cannot download and verify the Navidrome release asset."
            )
        binary = candidate / "navidrome"
        _verify_candidate_binary(binary, resolved["version"])
        metadata = {
            "repo_owner": NAVIDROME_REPO_OWNER,
            "repo_name": NAVIDROME_REPO_NAME,
            "version": resolved["version"],
            "release_tag": resolved["release_tag"],
            "selector": selector,
            "architecture": resolved["architecture"],
            "asset_name": resolved["asset_name"],
            "asset_url": resolved["download_url"],
            "digest": resolved["digest"],
        }
        marker = candidate / _MARKER
        marker.write_text(json.dumps(metadata, sort_keys=True), encoding="utf-8")
        marker.chmod(0o644)
        (candidate / "version.txt").write_text(
            resolved["version"] + "\n", encoding="utf-8"
        )
        (candidate / "version.txt").chmod(0o644)
        candidate.chmod(0o755)
        if not navidrome_runtime_ready(candidate):
            raise NavidromeInstallError("Navidrome candidate runtime is incomplete.")
        if before_activate is not None:
            before_activate()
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
        raise NavidromeInstallError(
            "Navidrome runtime was activated, but previous-runtime cleanup did not complete."
        ) from error
    return {**metadata, "runtime_dir": str(runtime)}
