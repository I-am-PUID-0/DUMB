"""Acquire the React runtime paired with a particular Audiobookshelf server."""

import json
import os
from pathlib import Path
import re
import stat

_CLIENT_REPO = "audiobookshelf-client-react"
_ASSET = "audiobookshelf-client-runtime.tar.gz"
_RELEASE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BASE = "/audiobookshelf"


class AudiobookshelfInstallError(RuntimeError):
    pass


def paired_client(identity):
    return (
        isinstance(identity.get("client_release"), str)
        and _RELEASE.fullmatch(identity["client_release"]) is not None
        and isinstance(identity.get("client_sha256"), str)
        and _DIGEST.fullmatch(identity["client_sha256"]) is not None
    )


def _url(tag):
    return f"https://github.com/audiobookshelf/{_CLIENT_REPO}/releases/download/{tag}/{_ASSET}"


def resolve_client(downloader, package):
    """The server chooses the tag, never a repository or a download URL."""
    tag = package.get("clientReactRelease")
    if not isinstance(tag, str) or not _RELEASE.fullmatch(tag):
        raise AudiobookshelfInstallError(
            "This Audiobookshelf 3 source does not identify a supported React release."
        )
    release, _ = downloader.fetch_github_release_info(
        "audiobookshelf", _CLIENT_REPO, tag
    )
    if (
        not isinstance(release, dict)
        or release.get("tag_name") != tag
        or release.get("draft") is not False
        or not isinstance(release.get("assets"), list)
    ):
        raise AudiobookshelfInstallError(
            "The matching Audiobookshelf React release could not be verified."
        )
    assets = [
        item
        for item in release["assets"]
        if isinstance(item, dict) and item.get("name") == _ASSET
    ]
    if (
        len(assets) != 1
        or assets[0].get("browser_download_url") != _url(tag)
        or assets[0].get("state") != "uploaded"
        or not isinstance(assets[0].get("digest"), str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", assets[0]["digest"])
    ):
        raise AudiobookshelfInstallError(
            "The matching Audiobookshelf React archive or its published SHA-256 is unavailable."
        )
    return {"client_release": tag, "client_sha256": assets[0]["digest"][7:]}


def _json(path):
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("Client manifest exceeds the supported size.")
    return json.loads(path.read_bytes())


def client_ready(root, identity, *, prepared=True):
    """Validate the pinned application layout, not a directory name alone."""
    client = Path(root) / "client-react"
    try:
        if not paired_client(identity) or client.is_symlink():
            return False
        for relative in (
            "package.json",
            "next.config.mjs",
            "scripts/rewriteBuildBasePath.mjs",
            ".next/BUILD_ID",
            ".next/routes-manifest.json",
            ".next/required-server-files.json",
            "node_modules/next/package.json",
        ):
            item = client / relative
            if item.is_symlink() or not item.is_file() or not item.stat().st_size:
                return False
        for relative in (".next/static", ".next/server", "public"):
            directory = client / relative
            if (
                directory.is_symlink()
                or not directory.is_dir()
                or not any(directory.iterdir())
            ):
                return False
        package = _json(client / "package.json")
        base = _BASE if prepared else "/__ABS_BASE_PATH__"
        return (
            package.get("name") == _CLIENT_REPO
            and package.get("version") == identity["client_release"][1:]
            and _json(client / "node_modules/next/package.json").get("name") == "next"
            and _json(client / ".next/routes-manifest.json").get("basePath") == base
            and _json(client / ".next/required-server-files.json")["config"]["basePath"]
            == base
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _validate_staging(root, identity):
    """Reject extra archive roots and links before merging into the candidate."""
    root = Path(root)
    if {entry.name for entry in root.iterdir()} != {"client-react"}:
        return False, "Unexpected React archive contents."
    for path in root.rglob("*"):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) and not (
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        ):
            return False, "Unexpected React archive link or file type."
    if not client_ready(root, identity, prepared=False):
        return False, "Invalid React runtime layout."
    return True, None


def install_client(downloader, root, identity, env, run):
    """Only run the verified release's local base-path rewrite, never fetch-client."""
    if not paired_client(identity) or os.path.lexists(root / "client-react"):
        raise AudiobookshelfInstallError(
            "The Audiobookshelf React destination is not empty or unverified."
        )
    digest = identity["client_sha256"]
    verified = []
    ok, _ = downloader.download_and_extract(
        _url(identity["client_release"]),
        str(root),
        headers={"Accept": "application/octet-stream"},
        expected_sha256=digest,
        verified_content_sha256=verified.append,
        staging_validator=lambda path: _validate_staging(path, identity),
    )
    if (
        not ok
        or verified != [digest]
        or not client_ready(root, identity, prepared=False)
    ):
        raise AudiobookshelfInstallError(
            "Could not verify the paired Audiobookshelf React runtime. The existing installation was retained."
        )
    client = root / "client-react"
    script = (
        "import {rewriteBuildBasePath} from './scripts/rewriteBuildBasePath.mjs';"
        "import {resolve} from 'node:path';"
        "await rewriteBuildBasePath(resolve('.next'), process.env.ROUTER_BASE_PATH);"
    )
    try:
        run(
            ["node", "--input-type=module", "-e", script],
            client,
            env,
            timeout=120,
        )
    except (OSError, AudiobookshelfInstallError):
        raise AudiobookshelfInstallError(
            "Could not prepare the Audiobookshelf React base path."
        ) from None
    if not client_ready(root, identity):
        raise AudiobookshelfInstallError(
            "The Audiobookshelf React build does not use the managed base path."
        )
