"""Build and activate official Audiobookshelf sources outside persistent data."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import stat
import subprocess
import tempfile

from utils.audiobookshelf_build_ownership import (
    AudiobookshelfBuildOwnershipError,
    normalize_sqlite_prebuild,
    snapshot_candidate,
)
from utils.audiobookshelf_client import (
    AudiobookshelfInstallError,
    client_ready,
    install_client,
    paired_client,
    resolve_client,
)
from utils.download import Downloader
from utils.install_cache import (
    InstallCache,
    _repair_cache_tree,
    install_cache_root,
    install_cache_enabled,
    sha256_file,
)
from utils.major_updates import check_major_update, major_update_version
from utils.runtime_install_state import RuntimeInstallStateError
from utils.runtime_artifacts import (
    artifact_key as runtime_artifact_key,
    canonical_digest,
    normalize_candidate as normalize_runtime_candidate,
    observation_digest as runtime_observation_digest,
    payload_digest as runtime_payload_digest,
    qualified_artifact_key,
    runtime_install_state,
)
from utils.transactional_install import DirectoryReleaseTransaction

AUDIOBOOKSHELF_REPO_OWNER = "audiobookshelf"
AUDIOBOOKSHELF_REPO_NAME = "audiobookshelf"
AUDIOBOOKSHELF_ROUTER_BASE = "/audiobookshelf"
_VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?)")
_SHA = re.compile(r"[0-9a-f]{40}")
_MARKER = ".dumb-audiobookshelf.json"
_SERVICE = "audiobookshelf"
_BUILDER = "audiobookshelf-artifact-v1"


_LAST_V2 = "v2.39.0"
_LAST_V2_COMMIT = "59fedc7ebd3f1b623a335ec14736de6f6d8c0331"


def _valid_branch(branch: str) -> bool:
    """Accept branch names without Git revision expressions or ambiguous refs."""
    return bool(
        branch
        and len(branch) <= 255
        and not branch.startswith(("-", "/", "."))
        and not branch.endswith(("/", "."))
        and not any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in branch
        )
        and not any(char in branch for char in "~^:?*[\\")
        and ".." not in branch
        and "@{" not in branch
        and branch != "@"
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in branch.split("/")
        )
    )


def audiobookshelf_install_selector(config: dict) -> str:
    for key, expected in (
        ("repo_owner", AUDIOBOOKSHELF_REPO_OWNER),
        ("repo_name", AUDIOBOOKSHELF_REPO_NAME),
    ):
        value = str(config.get(key) or expected).lower()
        if key == "repo_owner" and value == "advplyr":
            continue  # Legacy installations predate the official organization.
        if value != expected.lower():
            raise AudiobookshelfInstallError(
                "Audiobookshelf installation uses its official audiobookshelf/audiobookshelf repository."
            )
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise AudiobookshelfInstallError(
                "Audiobookshelf commit_sha must be a full 40-character Git commit SHA."
            )
        return f"commit:{commit}"
    if config.get("branch_enabled"):
        branch = str(config.get("branch") or "")
        if not _valid_branch(branch):
            raise AudiobookshelfInstallError(
                "Audiobookshelf branch must be a valid branch name such as master "
                "or feature/example, without Git revision expressions."
            )
        return f"branch:{branch}"
    if not config.get("release_version_enabled"):
        return "latest"
    selector = str(config.get("release_version") or "").strip()
    if selector.lower() == "latest":
        return "latest"
    if not _VERSION.fullmatch(selector):
        raise AudiobookshelfInstallError(
            "Audiobookshelf release_version must be latest or a published release "
            "tag such as v2.37.1."
        )
    return selector


def _read_json(path: Path) -> dict:
    try:
        if path.stat().st_size > 1024 * 1024:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _version(runtime: Path) -> str:
    package = _read_json(runtime / "package.json")
    version = str(package.get("version") or "")
    return (
        version
        if package.get("name") == "audiobookshelf" and _VERSION.fullmatch(version)
        else ""
    )


def _metadata(runtime: Path) -> dict:
    return _read_json(runtime / _MARKER)


def _source_kind(metadata: dict) -> str:
    # Existing release installations predate explicit source identity.
    return metadata.get("source_kind", "release")


def _display_version(metadata: dict) -> str:
    kind = _source_kind(metadata)
    commit = str(metadata.get("commit_sha") or "")
    if kind == "branch":
        return f"{metadata.get('branch')}-{commit[:12]}"
    if kind == "commit":
        return f"commit-{commit[:12]}"
    return str(metadata.get("version") or "")


def _valid_source_metadata(metadata: dict) -> bool:
    version = str(metadata.get("version") or "")
    commit = str(metadata.get("commit_sha") or "")
    selector = str(metadata.get("install_selector") or "")
    package_version = _VERSION.fullmatch(version)
    if not (
        package_version
        and package_version.group(1) == version
        and (
            version.startswith("2.")
            or (version.startswith("3.") and paired_client(metadata))
        )
        and _SHA.fullmatch(commit)
        and metadata.get("node_major") == 24
    ):
        return False
    kind = _source_kind(metadata)
    if kind == "release":
        tag = _VERSION.fullmatch(str(metadata.get("release_tag") or ""))
        selected = _VERSION.fullmatch(selector)
        return bool(
            tag
            and tag.group(1) == version
            and (selector == "latest" or (selected and selected.group(1) == version))
        )
    if metadata.get("release_tag"):
        return False
    if kind == "branch":
        branch = str(metadata.get("branch") or "")
        return _valid_branch(branch) and selector == f"branch:{branch}"
    if kind == "commit":
        return not metadata.get("branch") and selector == f"commit:{commit}"
    return False


def _recognized_runtime(root: Path) -> bool:
    """Identify a controller-owned installation, including a repairable one."""
    try:
        root_info = root.lstat()
        marker_info = (root / _MARKER).lstat()
    except OSError:
        return False
    if (
        not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != os.geteuid()
        or root_info.st_mode & 0o022
        or not stat.S_ISREG(marker_info.st_mode)
        or marker_info.st_uid != os.geteuid()
        or marker_info.st_mode & 0o022
    ):
        return False
    metadata = _metadata(root)
    if not _valid_source_metadata(metadata):
        return False
    version = str(metadata["version"])
    package_path = root / "package.json"
    if package_path.is_symlink():
        return False
    package = _read_json(package_path)
    if package and (
        package.get("name") != "audiobookshelf"
        or (package.get("version") and str(package["version"]) != version)
    ):
        return False
    return True


def audiobookshelf_runtime_owned(runtime: str | Path) -> bool:
    """Recognize a controller-owned installation even when its build needs repair."""
    return _recognized_runtime(Path(runtime))


def audiobookshelf_react_path(runtime: str | Path) -> str:
    """Late 2.x enables an optional Next server on any nonempty override."""
    root = Path(runtime)
    if _recognized_runtime(root) and _version(root).startswith("3."):
        return str(root / "client-react")
    return ""


def audiobookshelf_runtime_ready(runtime: str | Path) -> bool:
    root = Path(runtime)
    if not _recognized_runtime(root):
        return False
    metadata = _metadata(root)
    version = _version(root)
    native = root / "node_modules/sqlite3"
    native_bindings = [
        native / "build/Release/node_sqlite3.node",
        *native.glob("lib/binding/**/node_sqlite3.node"),
    ]
    return bool(
        version
        and metadata.get("version") == version
        and metadata.get("node_major") == 24
        and _SHA.fullmatch(str(metadata.get("commit_sha") or ""))
        and all(
            path.is_file() and not path.is_symlink()
            for path in (
                root / "dist-server/index.js",
                root / "node_modules/sqlite3/package.json",
            )
        )
        and (
            client_ready(root, metadata)
            and _read_json(root / "package.json").get("clientReactRelease")
            == metadata["client_release"]
            if version.startswith("3.")
            else (root / "client/dist/index.html").is_file()
            and not (root / "client/dist/index.html").is_symlink()
        )
        and any(path.is_file() for path in native_bindings)
    )


def audiobookshelf_runtime_matches_selection(
    runtime: str | Path, selector: str
) -> bool:
    root = Path(runtime)
    if not audiobookshelf_runtime_ready(root):
        return False
    metadata = _metadata(root)
    kind = _source_kind(metadata)
    if selector.startswith("commit:"):
        return bool(
            kind == "commit"
            and metadata.get("commit_sha") == selector.removeprefix("commit:")
        )
    if selector.startswith("branch:"):
        return bool(
            kind == "branch"
            and metadata.get("branch") == selector.removeprefix("branch:")
        )
    if kind != "release":
        return False
    if selector == "latest":
        return True
    match = _VERSION.fullmatch(str(selector))
    return bool(match and _version(root) == match.group(1))


def _resolve_release(
    downloader: Downloader, selector: str, current_major=None, *, advisory=None
) -> dict:
    tag = selector
    if selector == "latest":
        tag, error = downloader.get_latest_release(
            AUDIOBOOKSHELF_REPO_OWNER, AUDIOBOOKSHELF_REPO_NAME, nightly=False
        )
        if not tag:
            raise AudiobookshelfInstallError(
                error or "Cannot resolve the latest Audiobookshelf release."
            )
    match = _VERSION.fullmatch(str(tag or ""))
    if not match:
        raise AudiobookshelfInstallError(
            "Audiobookshelf returned an invalid release tag."
        )
    version = match.group(1)
    fallback = (
        selector == "latest" and current_major == "2" and not version.startswith("2.")
    )
    # Report the upstream tag separately: it is not the eligible install target
    # and must never become part of the accepted source or its cache identity.
    upstream = tag if version.startswith("3.") and "-" not in version else None
    if fallback:
        tag, version = _LAST_V2, _LAST_V2.removeprefix("v")
    release, error = downloader.fetch_github_release_info(
        AUDIOBOOKSHELF_REPO_OWNER, AUDIOBOOKSHELF_REPO_NAME, tag
    )
    if (
        not release
        or release.get("draft")
        or release.get("tag_name") != tag
        or (selector == "latest" and release.get("prerelease"))
    ):
        raise AudiobookshelfInstallError(
            error or "The requested Audiobookshelf release is not published."
        )
    commit, error = downloader.get_ref_commit_sha(
        AUDIOBOOKSHELF_REPO_OWNER, AUDIOBOOKSHELF_REPO_NAME, f"refs/tags/{tag}"
    )
    if fallback and commit != _LAST_V2_COMMIT:
        raise AudiobookshelfInstallError(
            "The supported Audiobookshelf 2 release commit could not be verified."
        )
    if not _SHA.fullmatch(str(commit or "")):
        raise AudiobookshelfInstallError(
            error or "Cannot resolve the Audiobookshelf release commit."
        )
    if fallback and upstream and advisory is not None:
        suggested = major_update_version(version, upstream)
        if suggested:
            advisory["major_update_version"] = suggested
    return {
        "source_kind": "release",
        "release_tag": tag,
        "version": version,
        "commit_sha": commit,
    }


def _source_package(downloader: Downloader, commit: str) -> dict:
    # GitHub serves the immutable file with the raw media type. Only official
    # API URLs receive the configured GitHub credentials.
    url = (
        f"https://api.github.com/repos/{AUDIOBOOKSHELF_REPO_OWNER}"
        f"/{AUDIOBOOKSHELF_REPO_NAME}/contents/package.json?ref={commit}"
    )
    headers = {**downloader.get_headers(), "Accept": "application/vnd.github.raw+json"}
    response = downloader.fetch_with_retries(url, headers)
    try:
        package = (
            response.json()
            if response is not None and response.status_code == 200
            else {}
        )
    except ValueError:
        package = {}
    version = str(package.get("version") or "") if isinstance(package, dict) else ""
    match = _VERSION.fullmatch(version)
    if not (
        isinstance(package, dict)
        and package.get("name") == "audiobookshelf"
        and match
        and match.group(1) == version
    ):
        raise AudiobookshelfInstallError(
            "Cannot read a valid Audiobookshelf package version at the selected source commit."
        )
    return package


def _resolve_target(
    downloader: Downloader, selector: str, current_major=None, *, advisory=None
) -> dict:
    if selector.startswith("commit:"):
        kind = "commit"
        branch = ""
        ref = selector.removeprefix("commit:")
    elif selector.startswith("branch:"):
        kind = "branch"
        branch = selector.removeprefix("branch:")
        # A tag with the same name must never satisfy a requested branch.
        ref = f"refs/heads/{branch}"
    else:
        release = _resolve_release(
            downloader, selector, current_major, advisory=advisory
        )
        return _qualify_target(downloader, release, current_major)
    commit, error = downloader.get_ref_commit_sha(
        AUDIOBOOKSHELF_REPO_OWNER, AUDIOBOOKSHELF_REPO_NAME, ref
    )
    if not _SHA.fullmatch(str(commit or "")) or (kind == "commit" and commit != ref):
        raise AudiobookshelfInstallError(
            error or "Cannot resolve the requested Audiobookshelf source commit."
        )
    package = _source_package(downloader, commit)
    return _qualify_target(
        downloader,
        {
            "source_kind": kind,
            "branch": branch,
            "release_tag": "",
            "version": package["version"],
            "commit_sha": commit,
        },
        current_major,
        package,
    )


def _qualify_target(downloader, target, current_major, package=None):
    major = target["version"].split(".")[0]
    if major not in {"2", "3"}:
        raise AudiobookshelfInstallError(
            "Choose a supported Audiobookshelf 2.x or 3.x release."
        )
    if current_major == "3" and major == "2":
        raise AudiobookshelfInstallError(
            "Audiobookshelf 3 data cannot be downgraded to 2. Keep the existing data and use a 3.x release."
        )
    if current_major == "2" and major == "3" and target["source_kind"] == "branch":
        raise AudiobookshelfInstallError(
            "Back up Audiobookshelf data and select a specific 3.x release or full commit before upgrading from 2.x."
        )
    if major == "3":
        package = package or _source_package(downloader, target["commit_sha"])
        if package["version"] != target["version"]:
            raise AudiobookshelfInstallError(
                "Audiobookshelf source package version does not match the selected target."
            )
        target.update(resolve_client(downloader, package))
    return target


def _installed_version(config, runtime, receipt, selector):
    """A missing disposable program is not proof of an empty installation."""
    accepted = receipt["identity"]["version"] if receipt else None
    if _recognized_runtime(runtime):
        version = _metadata(runtime)["version"]
        if accepted and version.split(".")[0] != accepted.split(".")[0]:
            raise AudiobookshelfInstallError(
                "Audiobookshelf program and accepted generation disagree. Preserve both for review."
            )
        return version
    if accepted:
        return accepted
    if selector == "latest" or selector.startswith("branch:"):
        for field, fallback in (
            ("config_dir", "/audiobookshelf/config"),
            ("metadata_dir", "/audiobookshelf/metadata"),
        ):
            path = Path(config.get(field) or fallback)
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode) or any(path.iterdir()):
                raise AudiobookshelfInstallError(
                    "Existing Audiobookshelf data has no verified program version. Back it up and select its matching release or full commit before starting."
                )
    return None


def _check_client_binding(target, receipt):
    if not receipt or not paired_client(target):
        return
    accepted = receipt["identity"]
    if (
        accepted.get("client_release") == target["client_release"]
        and accepted.get("client_sha256") != target["client_sha256"]
    ):
        raise AudiobookshelfInstallError(
            "The published Audiobookshelf React archive changed for an accepted release. Preserve the existing runtime for review."
        )


def audiobookshelf_target_status(
    config: dict, *, downloader: Downloader | None = None
) -> dict:
    selector = audiobookshelf_install_selector(config)
    runtime = Path(config.get("runtime_dir") or "/opt/audiobookshelf")
    try:
        receipt = runtime_install_state().read(_SERVICE, runtime)
        _accepted_source(receipt)
        version = _installed_version(config, runtime, receipt, selector)
        major = version.split(".")[0] if version else None
    except (OSError, ValueError) as error:
        raise AudiobookshelfInstallError(
            "Cannot verify the previous Audiobookshelf installation. Preserve its data and check the installation record."
        ) from error
    advisory = {}
    target = _resolve_target(
        downloader or Downloader(), selector, major, advisory=advisory
    )
    _check_client_binding(target, receipt)
    ready = audiobookshelf_runtime_ready(runtime)
    current = _metadata(runtime) if ready else {}
    return {
        **advisory,
        "selector": selector,
        "source_kind": target["source_kind"],
        "branch": target.get("branch", ""),
        "current_source_kind": _source_kind(current) if ready else "",
        "current_version": _display_version(current) if ready else "",
        "available_version": _display_version(target),
        "current_package_version": version or "",
        "available_package_version": target["version"],
        "current_commit_sha": current.get("commit_sha", ""),
        "installed": bool(
            ready
            and audiobookshelf_runtime_matches_selection(runtime, selector)
            and current.get("version") == target["version"]
            and _source_identity(current) == _source_identity(target)
        ),
        "release_tag": target["release_tag"],
        "commit_sha": target["commit_sha"],
    }


def _stop_group(process: subprocess.Popen) -> None:
    """Reap the command and terminate any children left in its private session."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _run(command: list[str], cwd: Path, env: dict, *, timeout: int = 1200) -> str:
    with tempfile.TemporaryFile(mode="w+b") as output:
        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as error:
                raise AudiobookshelfInstallError(
                    f"Audiobookshelf build command {command[0]} timed out."
                ) from error
        finally:
            _stop_group(process)
        output.seek(0, os.SEEK_END)
        size = output.tell()
        output.seek(max(0, size - 16384))
        text = output.read().decode("utf-8", errors="replace")
        if code:
            raise AudiobookshelfInstallError(
                f"Audiobookshelf {' '.join(command)} failed:\n{text}"
            )
        return text


def _check_node(env: dict) -> None:
    version = _run(["node", "--version"], Path("/tmp"), env, timeout=30).strip()
    if not re.fullmatch(r"v24\.\d+\.\d+", version):
        raise AudiobookshelfInstallError(
            "Audiobookshelf requires Node.js 24. Update the DUMB image before installing."
        )


def validate_audiobookshelf_node_runtime() -> None:
    """Check the managed Node runtime before configure-only startup as well."""
    _check_node(os.environ.copy())


def _safe_runtime_path(config: dict) -> Path:
    configured = Path(config.get("runtime_dir") or "/opt/audiobookshelf")
    if configured.is_symlink():
        raise AudiobookshelfInstallError(
            "Audiobookshelf runtime_dir cannot be a symbolic link."
        )
    runtime = configured.resolve()
    if runtime == Path("/"):
        raise AudiobookshelfInstallError("Audiobookshelf runtime_dir cannot be root.")
    for field, default in (
        ("config_dir", "/audiobookshelf/config"),
        ("metadata_dir", "/audiobookshelf/metadata"),
    ):
        data = Path(config.get(field) or default).resolve()
        if runtime == data or runtime in data.parents or data in runtime.parents:
            raise AudiobookshelfInstallError(
                "Audiobookshelf runtime, config and metadata must use separate directories."
            )
    if runtime.exists():
        info = runtime.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise AudiobookshelfInstallError(
                "Audiobookshelf runtime_dir must be a directory."
            )
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise AudiobookshelfInstallError(
                "An existing Audiobookshelf runtime directory must be owned and "
                "writable only by the DUMB controller."
            )
    runtime.parent.mkdir(parents=True, exist_ok=True)
    current = runtime.parent
    while True:
        info = current.stat()
        system_tmp = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in {0, os.geteuid()} or (
            stat.S_IMODE(info.st_mode) & 0o022 and not system_tmp
        ):
            raise AudiobookshelfInstallError(
                "Audiobookshelf runtime requires controller-owned parent directories "
                "without group or other write permission."
            )
        if current.parent == current:
            break
        current = current.parent
    return runtime


def _npm_cache() -> str:
    """Reuse the controller cache without accepting service-writable roots."""
    cache = InstallCache(root=install_cache_root())
    cache.ensure()
    path = cache.root
    try:
        for part in ("dependencies", "npm", "node24", platform.machine().lower()):
            path = path / part
            if path.is_symlink():
                raise OSError("build cache namespace is a symbolic link")
            path.mkdir(mode=0o700, exist_ok=True)
            _repair_cache_tree(path, os.geteuid(), os.getegid())
            path.chmod(0o700)
    except OSError as error:
        raise AudiobookshelfInstallError(
            "Cannot safely prepare the Audiobookshelf npm build cache."
        ) from error
    return str(path)


def _build_candidate(root: Path, env: dict, expected_version: str) -> None:
    if _version(root) != expected_version:
        raise AudiobookshelfInstallError(
            "Audiobookshelf source package version does not match the selected target."
        )
    react = expected_version.startswith("3.")
    required = ["package-lock.json"]
    if not react:
        required.extend(("client/package.json", "client/package-lock.json"))
    for relative in required:
        if not (root / relative).is_file():
            raise AudiobookshelfInstallError("Audiobookshelf source is incomplete.")
    if not react and (
        str(_read_json(root / "client/package.json").get("version") or "")
        != expected_version
    ):
        raise AudiobookshelfInstallError(
            "Audiobookshelf server and client versions do not match."
        )
    try:
        candidate_identity = snapshot_candidate(root)
    except AudiobookshelfBuildOwnershipError as exc:
        raise AudiobookshelfInstallError(str(exc)) from exc
    _run(["npm", "ci", "--include=dev", "--no-audit", "--no-fund"], root, env)
    _run(["npm", "run", "build:server"], root, env)
    if not react:
        _run(
            ["npm", "ci", "--include=dev", "--no-audit", "--no-fund"],
            root / "client",
            env,
        )
        _run(["npm", "run", "generate"], root / "client", env)
    _run(["npm", "prune", "--omit=dev", "--no-audit", "--no-fund"], root, env)
    # Root-run prebuild-install preserves SQLite archive UID/GID and modes.
    # Adopt only this fresh candidate's pinned build output before native code
    # executes; restored/live runtimes still face the unchanged strict guard.
    try:
        normalize_sqlite_prebuild(root, expected_root=candidate_identity)
    except AudiobookshelfBuildOwnershipError as exc:
        raise AudiobookshelfInstallError(str(exc)) from exc
    validation = (
        "const sqlite=require('sqlite3');"
        "const db=new sqlite.Database(':memory:');"
        "db.get('SELECT 1 AS healthy',(error,row)=>{"
        "if(error||row.healthy!==1){process.exitCode=1;}db.close();});"
    )
    _run(["node", "-e", validation], root, env, timeout=30)
    _run(["node", "--check", "dist-server/index.js"], root, env, timeout=30)
    for relative in (
        ("dist-server/index.js",)
        if react
        else ("dist-server/index.js", "client/dist/index.html")
    ):
        if not (root / relative).is_file():
            raise AudiobookshelfInstallError(
                "Audiobookshelf build did not produce the server and web client."
            )
    for relative in ("client/node_modules", "client/.nuxt", "node-compile-cache"):
        path = root / relative
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


def payload_digest(cache, root):
    return runtime_payload_digest(cache, root, service_key=_SERVICE)


def observation_digest(cache, root):
    return runtime_observation_digest(cache, root, service_key=_SERVICE)


def audiobookshelf_compatibility():
    env = os.environ.copy()
    raw = _run(
        [
            "node",
            "-p",
            "JSON.stringify({version:process.version,abi:process.versions.modules,napi:process.versions.napi})",
        ],
        Path("/"),
        env,
        timeout=30,
    )
    if len(raw) > 4096:
        raise AudiobookshelfInstallError("Audiobookshelf Node ABI identity is invalid.")
    try:
        node = json.loads(raw)
    except ValueError:
        raise AudiobookshelfInstallError(
            "Audiobookshelf Node ABI identity is invalid."
        ) from None
    if not isinstance(node, dict) or not re.fullmatch(
        r"v24\.\d+\.\d+", str(node.get("version") or "")
    ):
        raise AudiobookshelfInstallError(
            "Audiobookshelf requires an identified Node.js 24 runtime."
        )
    for key in ("abi", "napi"):
        value = node.get(key)
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"[0-9]{1,5}", value)
            or int(value) > 65535
        ):
            raise AudiobookshelfInstallError(
                "Audiobookshelf native module ABI identity is invalid."
            )
    npm = _run(["npm", "--version"], Path("/"), env, timeout=30).strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", npm):
        raise AudiobookshelfInstallError(
            "Audiobookshelf npm build identity is invalid."
        )
    userspace = {}
    with open("/etc/os-release", encoding="utf-8") as handle:
        for line in handle.read(16384).splitlines():
            key, separator, value = line.partition("=")
            if separator and key in {"ID", "VERSION_ID"}:
                userspace[key] = value.strip('"')
    if set(userspace) != {"ID", "VERSION_ID"}:
        raise AudiobookshelfInstallError(
            "Audiobookshelf runtime userspace is unidentified."
        )
    libc = ":".join(platform.libc_ver())
    return {
        "system": platform.system(),
        "machine": platform.machine().lower(),
        "libc": libc,
        "abi": canonical_digest(
            {
                "userspace": userspace,
                "libc": libc,
                "node_abi": node["abi"],
                "napi": node["napi"],
            }
        ),
        "builder": _BUILDER,
        "toolchain": node["version"],
        "node_major": 24,
        "node_abi": node["abi"],
        "napi": node["napi"],
        "npm_version": npm,
        "build_flags": "npm-ci+server-build+client-generate+production-prune;router-base=/audiobookshelf",
    }


def _build_profile(compatibility, identity):
    if not paired_client(identity):
        return compatibility
    return {
        **compatibility,
        "builder": "audiobookshelf-react-artifact-v1",
        "build_flags": "npm-ci+server-build+verified-react+production-prune;router-base=/audiobookshelf",
    }


def _source_identity(metadata):
    kind = _source_kind(metadata)
    result = {
        "source_kind": kind,
        "commit_sha": metadata.get("commit_sha", ""),
        "version": metadata.get("version", ""),
    }
    if kind == "release":
        result["release_tag"] = metadata.get("release_tag", "")
    elif kind == "branch":
        result["branch"] = metadata.get("branch", "")
    if paired_client(metadata):
        result.update(
            client_release=metadata["client_release"],
            client_sha256=metadata["client_sha256"],
        )
    return result


def _accepted_source(receipt):
    if receipt is not None and not _valid_source_metadata(
        {
            **receipt["identity"],
            "install_selector": receipt["selector"],
            "node_major": 24,
        }
    ):
        raise AudiobookshelfInstallError(
            "Accepted Audiobookshelf source identity contradicts its selector. Preserve its receipt for review."
        )


def _overlay_remnant(target, previous):
    """After interrupted overlay removal, every surviving entry must be original."""

    def unreadable(error):
        raise error

    for current, dirs, files in os.walk(target, onerror=unreadable, followlinks=False):
        for name in dirs + files:
            path = Path(current) / name
            original = previous / path.relative_to(target)
            info, before = path.lstat(), original.lstat()
            if info.st_uid != os.geteuid() or info.st_mode != before.st_mode:
                return False
            if stat.S_ISDIR(info.st_mode):
                continue
            if stat.S_ISLNK(info.st_mode):
                if path.readlink() != original.readlink():
                    return False
            elif (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size != before.st_size
                or sha256_file(path) != sha256_file(original)
            ):
                return False
    return True


def _unknown_program(runtime):
    return (
        runtime.exists() and any(runtime.iterdir()) and not _recognized_runtime(runtime)
    )


def _recover_program_swap(runtime, receipt, cache):
    """Reconcile both sides of the rename/receipt boundary under the install lock."""

    def accepted(root):
        if not receipt or not receipt.get("artifact_manifest_sha256"):
            return False
        if not audiobookshelf_runtime_matches_selection(root, receipt["selector"]):
            return False
        metadata = _metadata(root)
        return (
            _source_identity(metadata) == receipt["identity"]
            and payload_digest(cache, root) == receipt["artifact_manifest_sha256"]
        )

    def keep_active(phase, target, previous, candidate):
        # Recovery itself may have crashed just after the previous program
        # was renamed back. Its old path is gone, but the journal and even
        # the candidate can remain. Only the accepted payload may finish.
        if (
            phase == "replacing_overlay_target"
            and target.exists()
            and not previous.exists()
        ):
            if accepted(target):
                return True
            raise AudiobookshelfInstallError(
                "The restored Audiobookshelf program could not be verified. Preserve the install journal for review."
            )
        # Overlay replacement first copies the original tree, then deletes
        # the live files individually. The marker may be one of the first
        # to go. A verified backup alone must never authorize deleting an
        # unrelated directory that has since appeared at the same path.
        if _unknown_program(target) or (
            phase == "replacing_overlay_target"
            and candidate.exists()
            and target.exists()
        ):
            if (
                phase == "replacing_overlay_target"
                and previous.exists()
                and accepted(previous)
                and _overlay_remnant(target, previous)
            ):
                return False
            raise AudiobookshelfInstallError(
                "Cannot verify the interrupted Audiobookshelf program. Preserve the install journal and both program directories."
            )
        if phase == "copying_previous":
            return False
        activated = phase == "activated" or (
            phase == "activating" and not candidate.exists()
        )
        if not previous.exists() and not (activated and target.exists()):
            return False
        if target.exists() and accepted(target):
            return True
        # Once commit cleanup begins the previous tree may be incomplete.
        if (
            phase
            in {
                "activating",
                "activated",
                "rolling_back",
                "rollback_failed",
                "replacing_overlay_target",
            }
            and previous.exists()
            and accepted(previous)
        ):
            return False
        raise AudiobookshelfInstallError(
            "No safe match for the accepted program. Preserve the install journal and both program directories for review."
        )

    DirectoryReleaseTransaction.recover_incomplete(
        str(runtime), keep_active=keep_active
    )
    if _unknown_program(runtime):
        raise AudiobookshelfInstallError(
            "Audiobookshelf runtime_dir contains unrelated or unrecognized "
            "data. Choose an empty controller-owned directory; existing contents will not be replaced."
        )
    return keep_active


def _runtime_result(metadata, runtime, selector, status):
    return {
        **metadata,
        "runtime_dir": str(runtime),
        "install_selector": selector,
        "display_version": _display_version(metadata),
        "source_kind": _source_kind(metadata),
        "runtime_cache_status": status,
    }


def _smoke_candidate(root, env):
    """Load native SQLite in memory, without bootstrapping an app or library."""
    validation = "const sqlite=require('sqlite3');const db=new sqlite.Database(':memory:');db.get('SELECT 1 AS healthy',(error,row)=>{if(error||row.healthy!==1){process.exitCode=1;}db.close();});"
    _run(["node", "-e", validation], Path(root), env, timeout=30)
    _run(["node", "--check", "dist-server/index.js"], Path(root), env, timeout=30)


def _qualified_cache(cache, root, selector, identity, compatibility):
    digest = payload_digest(cache, root)
    key = None
    if install_cache_enabled():
        proposed = qualified_artifact_key(
            runtime_artifact_key(_SERVICE, selector, identity, compatibility), digest
        )
        try:
            cache.store_artifact(_SERVICE, proposed, root)
            cached = cache.artifacts / _SERVICE / proposed
            if payload_digest(cache, cached / "files") != digest:
                cache.quarantine_path(cached, "audiobookshelf-receipt-mismatch")
                cache.store_artifact(_SERVICE, proposed, root)
                if payload_digest(cache, cached / "files") != digest:
                    raise ValueError(
                        "Copied Audiobookshelf artifact differs from its qualified candidate."
                    )
            key = proposed
        except (OSError, ValueError):
            key = None
    return key, digest


def _runtime_observation(runtime, cache):
    if not os.path.lexists(runtime):
        return None
    info = runtime.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise AudiobookshelfInstallError("Audiobookshelf runtime changed its type.")
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_mtime_ns,
        info.st_ctime_ns,
        observation_digest(cache, runtime),
    )


def _assert_prepared_selection(
    config, selector, runtime, data_paths, observation, cache
):
    configured = Path(config.get("runtime_dir") or "/opt/audiobookshelf")
    current_data = tuple(
        os.path.realpath(config.get(key) or default)
        for key, default in (
            ("config_dir", "/audiobookshelf/config"),
            ("metadata_dir", "/audiobookshelf/metadata"),
        )
    )
    if (
        audiobookshelf_install_selector(config) != selector
        or configured.is_symlink()
        or configured.resolve() != runtime
        or current_data != data_paths
        or _runtime_observation(runtime, cache) != observation
    ):
        raise AudiobookshelfInstallError(
            "Audiobookshelf source, paths or program changed during preparation. Existing changes were preserved; preview the install again."
        )


def _reuse_runtime(
    config, runtime, selector, state, receipt, cache, compatibility, env
):
    if not audiobookshelf_runtime_matches_selection(runtime, selector):
        return None
    _installed_version(config, runtime, receipt, selector)
    data_paths = tuple(
        os.path.realpath(config.get(key) or default)
        for key, default in (
            ("config_dir", "/audiobookshelf/config"),
            ("metadata_dir", "/audiobookshelf/metadata"),
        )
    )
    before = _runtime_observation(runtime, cache)
    metadata = _metadata(runtime)
    identity = _source_identity(metadata)
    compatibility = _build_profile(compatibility, identity)
    _check_client_binding(identity, receipt)
    if receipt and receipt["selector"] == selector:
        if receipt["identity"] != identity:
            raise AudiobookshelfInstallError(
                "Installed Audiobookshelf and its accepted source differ. Preserve both states for review."
            )
        if receipt["compatibility"] != compatibility:
            return None
        if receipt.get("artifact_manifest_sha256"):
            if payload_digest(cache, runtime) != receipt["artifact_manifest_sha256"]:
                raise AudiobookshelfInstallError(
                    "Accepted Audiobookshelf program payload changed."
                )
            _assert_prepared_selection(
                config, selector, runtime, data_paths, before, cache
            )
            return _runtime_result(metadata, runtime, selector, "reused")
    source_sha = (
        receipt.get("package_sha256")
        if receipt and receipt["identity"] == identity
        else None
    )
    try:
        payload_digest(cache, runtime)
    except (OSError, ValueError):
        if paired_client(identity):
            raise AudiobookshelfInstallError(
                "The Audiobookshelf React runtime failed controller ownership checks."
            ) from None
        # Preserve historically runnable trees without changing their modes or
        # treating them as cache execution authority. Only their source choice
        # is remembered so recreation can rebuild that exact official source.
        if (
            not receipt
            or receipt["selector"] != selector
            or receipt["identity"] != identity
        ):
            _assert_prepared_selection(
                config, selector, runtime, data_paths, before, cache
            )
            state.write(
                _SERVICE,
                runtime,
                selector=selector,
                identity=identity,
                compatibility=compatibility,
                package_sha256=source_sha,
            )
        return _runtime_result(metadata, runtime, selector, "reused_uncached")
    _smoke_candidate(runtime, env)
    key, digest = _qualified_cache(cache, runtime, selector, identity, compatibility)
    _assert_prepared_selection(config, selector, runtime, data_paths, before, cache)
    state.write(
        _SERVICE,
        runtime,
        selector=selector,
        identity=identity,
        compatibility=compatibility,
        cache_key=key,
        artifact_manifest_sha256=digest,
        package_sha256=source_sha,
    )
    return _runtime_result(metadata, runtime, selector, "reused")


def remember_audiobookshelf_runtime(
    config, *, install_state=None, cache=None, compatibility=None
):
    try:
        selector = audiobookshelf_install_selector(config)
        runtime = _safe_runtime_path(config)
        state = install_state or runtime_install_state()
        receipt = state.read(_SERVICE, runtime)
        _accepted_source(receipt)
        cache = cache or InstallCache(root=install_cache_root())
        _recover_program_swap(runtime, receipt, cache)
        compatibility = compatibility or audiobookshelf_compatibility()
        return _reuse_runtime(
            config,
            runtime,
            selector,
            state,
            receipt,
            cache,
            compatibility,
            os.environ.copy(),
        )
    except (
        RuntimeInstallStateError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        raise AudiobookshelfInstallError(str(error)) from None


def install_audiobookshelf_runtime(
    config: dict,
    *,
    before_activate=None,
    force: bool = False,
    downloader: Downloader | None = None,
    install_state=None,
    cache=None,
    compatibility=None,
) -> dict:
    selector = audiobookshelf_install_selector(config)
    runtime = _safe_runtime_path(config)
    env = os.environ.copy()
    env.update(
        {
            "NODE_ENV": "production",
            "CYPRESS_INSTALL_BINARY": "0",
            "NUXT_TELEMETRY_DISABLED": "1",
            "ROUTER_BASE_PATH": AUDIOBOOKSHELF_ROUTER_BASE,
        }
    )
    if platform.system() != "Linux" or platform.machine().lower() not in {
        "x86_64",
        "amd64",
        "aarch64",
        "arm64",
    }:
        raise AudiobookshelfInstallError(
            "Audiobookshelf currently supports Linux amd64 and arm64 runtimes."
        )
    data_paths = tuple(
        os.path.realpath(config.get(key) or default)
        for key, default in (
            ("config_dir", "/audiobookshelf/config"),
            ("metadata_dir", "/audiobookshelf/metadata"),
        )
    )
    try:
        state = install_state or runtime_install_state()
        receipt = state.read(_SERVICE, runtime)
        _accepted_source(receipt)
        cache = cache or InstallCache(root=install_cache_root())
        keep_active = _recover_program_swap(runtime, receipt, cache)
        _check_node(env)
        current_version = _installed_version(config, runtime, receipt, selector)
        current_major = current_version.split(".")[0] if current_version else None
        compatibility = compatibility or audiobookshelf_compatibility()
        if not force:
            reused = _reuse_runtime(
                config, runtime, selector, state, receipt, cache, compatibility, env
            )
            if reused:
                return reused
    except (
        RuntimeInstallStateError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        raise AudiobookshelfInstallError(str(error)) from None
    client = downloader or Downloader()
    if not force and receipt and receipt["selector"] == selector:
        release = dict(receipt["identity"])
    elif (
        not force
        and audiobookshelf_runtime_owned(runtime)
        and _metadata(runtime).get("install_selector") == selector
    ):
        release = _source_identity(_metadata(runtime))
    else:
        release = _resolve_target(client, selector, current_major)
    _check_client_binding(release, receipt)
    if _source_kind(release) == "release":
        check_major_update(current_version, release["version"])
    compatibility = _build_profile(compatibility, release)
    source_sha = (
        receipt.get("package_sha256")
        if receipt and receipt["identity"].get("commit_sha") == release["commit_sha"]
        else None
    )
    runtime_observation = _runtime_observation(runtime, cache)
    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Audiobookshelf"
    )
    candidate = Path(transaction.prepare(keep_active=keep_active))
    restored = False
    try:
        candidate.chmod(0o700)
        transaction.mark_building()
        if (
            not force
            and install_cache_enabled()
            and receipt
            and receipt["selector"] == selector
            and receipt["identity"] == _source_identity(release)
            and receipt["compatibility"] == compatibility
            and receipt.get("cache_key")
            and receipt.get("artifact_manifest_sha256")
        ):
            key = receipt["cache_key"]
            try:
                cache.ensure()
                copied, _reason = cache.restore_artifact(_SERVICE, key, candidate)
                if copied:
                    if (
                        payload_digest(cache, candidate)
                        != receipt["artifact_manifest_sha256"]
                    ):
                        raise ValueError(
                            "Copied Audiobookshelf program differs from its trusted receipt."
                        )
                    if not audiobookshelf_runtime_ready(candidate) or _source_identity(
                        _metadata(candidate)
                    ) != _source_identity(release):
                        raise ValueError(
                            "Restored Audiobookshelf artifact is incompatible."
                        )
                    _smoke_candidate(candidate, env)
                    restored = True
            except (OSError, ValueError):
                cache.quarantine_path(
                    cache.artifacts / _SERVICE / key, "audiobookshelf-receipt-mismatch"
                )
            if not restored:
                shutil.rmtree(candidate)
                candidate.mkdir(mode=0o700)
        if not restored:
            env["npm_config_cache"] = _npm_cache()
            archive_url = f"https://github.com/{AUDIOBOOKSHELF_REPO_OWNER}/{AUDIOBOOKSHELF_REPO_NAME}/archive/{release['commit_sha']}.tar.gz"
            observed = {}
            success, error = client.download_and_extract(
                archive_url,
                str(candidate),
                zip_folder_name=f"{AUDIOBOOKSHELF_REPO_NAME}-{release['commit_sha']}",
                expected_sha256=source_sha,
                cache_read=bool(source_sha),
                verified_content_sha256=lambda digest: observed.update(sha256=digest),
            )
            if not success:
                raise AudiobookshelfInstallError(
                    error or "Cannot download the Audiobookshelf source."
                )
            source_sha = observed.get("sha256")
            if not isinstance(source_sha, str) or not re.fullmatch(
                r"[a-f0-9]{64}", source_sha
            ):
                raise AudiobookshelfInstallError(
                    "Audiobookshelf source download did not provide verified byte identity."
                )
            if release["version"].startswith("3."):
                package = _read_json(candidate / "package.json")
                if (
                    _version(candidate) != release["version"]
                    or package.get("clientReactRelease") != release["client_release"]
                ):
                    raise AudiobookshelfInstallError(
                        "The downloaded Audiobookshelf server does not match its selected React release."
                    )
                install_client(client, candidate, release, env, _run)
            _build_candidate(candidate, env, release["version"])
            metadata = {
                **release,
                "install_selector": selector,
                "node_major": 24,
                "router_base_path": AUDIOBOOKSHELF_ROUTER_BASE,
                "runtime_compatibility": compatibility,
            }
            metadata["display_version"] = _display_version(metadata)
            (candidate / _MARKER).write_text(json.dumps(metadata), encoding="utf-8")
            (candidate / _MARKER).chmod(0o644)
            for name, value in (
                ("version.txt", metadata["display_version"]),
                ("install-selector.txt", selector),
                ("source-commit.txt", release["commit_sha"]),
            ):
                (candidate / name).write_text(value + "\n", encoding="utf-8")
            normalize_runtime_candidate(candidate, service_key=_SERVICE)
            payload_digest(cache, candidate)
            _smoke_candidate(candidate, env)
        else:
            metadata = _metadata(candidate)
        if not audiobookshelf_runtime_ready(candidate):
            raise AudiobookshelfInstallError(
                "Audiobookshelf candidate runtime is incomplete."
            )
        identity = _source_identity(metadata)
        key, digest = _qualified_cache(
            cache, candidate, selector, identity, compatibility
        )
        candidate.chmod(0o755)
        _assert_prepared_selection(
            config, selector, runtime, data_paths, runtime_observation, cache
        )
        if current_major is None:
            _installed_version(config, runtime, receipt, selector)
        if before_activate is not None:
            before_activate()
        _assert_prepared_selection(
            config, selector, runtime, data_paths, runtime_observation, cache
        )
        if current_major is None:
            _installed_version(config, runtime, receipt, selector)
        transaction.activate()
        state.write(
            _SERVICE,
            runtime,
            selector=selector,
            identity=identity,
            compatibility=compatibility,
            cache_key=key,
            artifact_manifest_sha256=digest,
            package_sha256=source_sha,
        )
    except Exception as error:
        if transaction.activated:
            # The receipt can already have been replaced when fsync or a
            # final binding check fails. Preserve both programs and the journal
            # for verified recovery unless the old receipt is still current.
            try:
                unchanged = state.read(_SERVICE, runtime) == receipt
            except (OSError, ValueError):
                unchanged = False
            if not unchanged:
                raise AudiobookshelfInstallError(
                    "Audiobookshelf activation could not confirm its receipt. "
                    "Keep both programs and the install journal; retry setup to verify the accepted runtime."
                ) from None
            transaction.rollback()
        if isinstance(error, RuntimeInstallStateError):
            raise AudiobookshelfInstallError(str(error)) from None
        raise
    finally:
        if not transaction.activated:
            transaction.abandon()
    # The validated replacement is committed before old-backup cleanup. A
    # partial cleanup must never restore an already-partially-deleted backup.
    try:
        transaction.commit()
    except OSError as error:
        raise AudiobookshelfInstallError(
            "Audiobookshelf runtime was activated, but previous-runtime cleanup "
            "did not complete. Preserve the transaction recovery files and "
            "resolve cleanup permissions before retrying."
        ) from error
    return _runtime_result(
        metadata, runtime, selector, "restored" if restored else "built"
    )
