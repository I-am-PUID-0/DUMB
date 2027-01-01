"""Build and activate official Chaptarr sources outside persistent data."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import ProxyHandler, build_opener

from utils.major_updates import accepted_release_for_startup, check_major_update
from utils.download import Downloader
from utils.install_cache import (
    InstallCache,
    _repair_cache_tree,
    install_cache_root,
    install_cache_enabled,
)
from utils.runtime_install_state import RuntimeInstallStateError
from utils.runtime_origins import _immutable as _program_immutable
from utils.runtime_artifacts import (
    artifact_key,
    qualified_artifact_key,
    payload_digest,
    observation_digest,
    normalize_candidate,
    runtime_install_state,
)
from utils.chaptarr_runtime_cache import chaptarr_compatibility
from utils.transactional_install import DirectoryReleaseTransaction, TransactionError
from utils.chaptarr_settings import chaptarr_paths

CHAPTARR_REPO_OWNER = "Chaptarr"
CHAPTARR_REPO_NAME = "chaptarr"
CHAPTARR_ROUTER_BASE = "/chaptarr"
_VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?)")
_SHA = re.compile(r"[0-9a-f]{40}")
_MARKER = ".dumb-chaptarr.json"


class ChaptarrInstallError(RuntimeError):
    pass


class ChaptarrCleanupError(ChaptarrInstallError):
    """The new validated runtime is active; only previous-runtime cleanup failed."""

    runtime_activated = True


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


def chaptarr_install_selector(config: dict) -> str:
    for key, expected in (
        ("repo_owner", CHAPTARR_REPO_OWNER),
        ("repo_name", CHAPTARR_REPO_NAME),
    ):
        if str(config.get(key) or expected).lower() != expected.lower():
            raise ChaptarrInstallError(
                "Chaptarr installation uses its official Chaptarr/chaptarr repository."
            )
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise ChaptarrInstallError(
                "Chaptarr commit_sha must be a full 40-character Git commit SHA."
            )
        return f"commit:{commit}"
    if config.get("branch_enabled"):
        branch = str(config.get("branch") or "")
        if not _valid_branch(branch):
            raise ChaptarrInstallError(
                "Chaptarr branch must be a valid branch name such as develop "
                "or feature/example, without Git revision expressions."
            )
        return f"branch:{branch}"
    if not config.get("release_version_enabled"):
        return "latest"
    selector = str(config.get("release_version") or "").strip()
    if selector.lower() == "latest":
        return "latest"
    if not _VERSION.fullmatch(selector):
        raise ChaptarrInstallError(
            "Chaptarr release_version must be latest or a published release "
            "tag such as v0.9.1000."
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
        if package.get("name") == "chaptarr" and _VERSION.fullmatch(version)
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
        and _SHA.fullmatch(commit)
        and metadata.get("node_major") == 24
        and metadata.get("dotnet_major") == 10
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
        package.get("name") != "chaptarr"
        or (package.get("version") and str(package["version"]) != version)
    ):
        return False
    return True


def chaptarr_runtime_owned(runtime: str | Path) -> bool:
    """Recognize a controller-owned installation even when its build needs repair."""
    return _recognized_runtime(Path(runtime))


def _trusted_runtime_tree(root: Path) -> bool:
    try:
        for current, directories, filenames in os.walk(root, followlinks=False):
            for name in (*directories, *filenames):
                info = (Path(current) / name).lstat()
                if (
                    not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                    or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022
                ):
                    return False
    except OSError:
        return False
    return True


def chaptarr_runtime_ready(runtime: str | Path) -> bool:
    root = Path(runtime)
    if not _recognized_runtime(root) or not _trusted_runtime_tree(root):
        return False
    metadata = _metadata(root)
    version = _version(root)
    return bool(
        version
        and metadata.get("version") == version
        and metadata.get("node_major") == 24
        and _SHA.fullmatch(str(metadata.get("commit_sha") or ""))
        and all(
            path.is_file() and not path.is_symlink()
            for path in (
                root / "Chaptarr.dll",
                root / "Chaptarr.runtimeconfig.json",
                root / "Chaptarr.deps.json",
                root / "UI/index.html",
                root / "dotnet/dotnet",
                root / "LICENSE",
                root / "COPYRIGHT.md",
                root / "corresponding-source.tar.gz",
                root / "BUILD.md",
            )
        )
        and any((root / "dotnet/shared/Microsoft.AspNetCore.App").glob("10.*"))
        and any((root / "dotnet/shared/Microsoft.NETCore.App").glob("10.*"))
        and any((root / "dotnet/host/fxr").glob("10.*"))
        and any(root.glob("libe_sqlite3.so"))
    )


def chaptarr_runtime_matches_selection(runtime: str | Path, selector: str) -> bool:
    root = Path(runtime)
    if not chaptarr_runtime_ready(root):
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


def _resolve_release(downloader: Downloader, selector: str) -> dict:
    tag = selector
    if selector == "latest":
        tag, error = downloader.get_latest_release(
            CHAPTARR_REPO_OWNER, CHAPTARR_REPO_NAME, nightly=False
        )
        if not tag:
            raise ChaptarrInstallError(
                error or "Cannot resolve the latest Chaptarr release."
            )
    match = _VERSION.fullmatch(str(tag or ""))
    if not match:
        raise ChaptarrInstallError("Chaptarr returned an invalid release tag.")
    release, error = downloader.fetch_github_release_info(
        CHAPTARR_REPO_OWNER, CHAPTARR_REPO_NAME, tag
    )
    if (
        not release
        or release.get("draft")
        or release.get("tag_name") != tag
        or (selector == "latest" and release.get("prerelease"))
    ):
        raise ChaptarrInstallError(
            error or "The requested Chaptarr release is not published."
        )
    commit, error = downloader.get_ref_commit_sha(
        CHAPTARR_REPO_OWNER, CHAPTARR_REPO_NAME, f"refs/tags/{tag}"
    )
    if not _SHA.fullmatch(str(commit or "")):
        raise ChaptarrInstallError(
            error or "Cannot resolve the Chaptarr release commit."
        )
    return {
        "source_kind": "release",
        "release_tag": tag,
        "version": match.group(1),
        "commit_sha": commit,
    }


def _source_package_version(downloader: Downloader, commit: str) -> str:
    # GitHub serves the immutable file with the raw media type. Only official
    # API URLs receive the configured GitHub credentials.
    url = (
        f"https://api.github.com/repos/{CHAPTARR_REPO_OWNER}"
        f"/{CHAPTARR_REPO_NAME}/contents/package.json?ref={commit}"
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
        and package.get("name") == "chaptarr"
        and match
        and match.group(1) == version
    ):
        raise ChaptarrInstallError(
            "Cannot read a valid Chaptarr package version at the selected source commit."
        )
    return version


def _resolve_target(downloader: Downloader, selector: str) -> dict:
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
        return _resolve_release(downloader, selector)
    commit, error = downloader.get_ref_commit_sha(
        CHAPTARR_REPO_OWNER, CHAPTARR_REPO_NAME, ref
    )
    if not _SHA.fullmatch(str(commit or "")) or (kind == "commit" and commit != ref):
        raise ChaptarrInstallError(
            error or "Cannot resolve the requested Chaptarr source commit."
        )
    return {
        "source_kind": kind,
        "branch": branch,
        "release_tag": "",
        "version": _source_package_version(downloader, commit),
        "commit_sha": commit,
    }


def chaptarr_target_status(
    config: dict, *, downloader: Downloader | None = None
) -> dict:
    selector = chaptarr_install_selector(config)
    runtime = Path(config.get("runtime_dir") or "/opt/chaptarr")
    target = _resolve_target(downloader or Downloader(), selector)
    ready = chaptarr_runtime_ready(runtime)
    current = _metadata(runtime) if ready else {}
    return {
        "selector": selector,
        "source_kind": target["source_kind"],
        "branch": target.get("branch", ""),
        "current_source_kind": _source_kind(current) if ready else "",
        "current_version": _display_version(current) if ready else "",
        "available_version": _display_version(target),
        "current_package_version": current.get("version", ""),
        "available_package_version": target["version"],
        "current_commit_sha": current.get("commit_sha", ""),
        "installed": bool(
            ready
            and chaptarr_runtime_matches_selection(runtime, selector)
            and current.get("version") == target["version"]
            and current.get("commit_sha") == target["commit_sha"]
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
                raise ChaptarrInstallError(
                    f"Chaptarr build command {command[0]} timed out."
                ) from error
        finally:
            _stop_group(process)
        output.seek(0, os.SEEK_END)
        size = output.tell()
        output.seek(max(0, size - 16384))
        text = output.read().decode("utf-8", errors="replace")
        if code:
            raise ChaptarrInstallError(f"Chaptarr {' '.join(command)} failed:\n{text}")
        return text


def _safe_runtime_path(config: dict) -> Path:
    configured = Path(chaptarr_paths(config)["runtime_dir"])
    if configured.is_symlink():
        raise ChaptarrInstallError("Chaptarr runtime_dir cannot be a symbolic link.")
    runtime = configured.resolve()
    if runtime.exists():
        info = runtime.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise ChaptarrInstallError(
                "Chaptarr runtime must be a controller-owned directory without shared writes."
            )
        if any(runtime.iterdir()) and not _recognized_runtime(runtime):
            raise ChaptarrInstallError(
                "Chaptarr runtime_dir contains unrelated or unrecognized data."
            )
    # Validate existing ancestors before creating anything through them.
    current = runtime.parent
    while True:
        if current.exists():
            info = current.stat()
            system_tmp = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in {0, os.geteuid()} or (
                stat.S_IMODE(info.st_mode) & 0o022 and not system_tmp
            ):
                raise ChaptarrInstallError(
                    "Chaptarr runtime requires controller-owned parent directories "
                    "without group or other write permission."
                )
        if current.parent == current:
            break
        current = current.parent
    runtime.parent.mkdir(parents=True, exist_ok=True)
    return runtime


def _build_cache(*, cache=None) -> Path:
    cache = cache or InstallCache(root=install_cache_root())
    cache.ensure()
    path = cache.root
    try:
        for part in ("dependencies", "chaptarr", platform.machine().lower()):
            path = path / part
            if path.is_symlink():
                raise OSError("build cache namespace is a symbolic link")
            path.mkdir(mode=0o700, exist_ok=True)
            _repair_cache_tree(path, os.geteuid(), os.getegid())
            path.chmod(0o700)
    except OSError as error:
        raise ChaptarrInstallError(
            "Cannot safely prepare the Chaptarr build cache."
        ) from error
    return path


def _build_environment(cache: Path, scratch: Path) -> dict:
    # Service-supplied environment and controller credentials never reach source builds.
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "LANG": "C.UTF-8",
        "DOTNET_CLI_HOME": str(scratch / "dotnet-home"),
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
        "DOTNET_CLI_USE_MSBUILD_SERVER": "0",
        "MSBUILDDISABLENODEREUSE": "1",
        "NUGET_XMLDOC_MODE": "skip",
        "NUGET_PACKAGES": str(cache / "nuget"),
        "npm_config_cache": str(cache / "npm"),
        "YARN_CACHE_FOLDER": str(cache / "yarn"),
        "CI": "true",
    }
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def _runtime_versions(dotnet: str, env: dict) -> str:
    result = _run([dotnet, "--list-runtimes"], Path("/tmp"), env, timeout=30)
    for name in ("Microsoft.NETCore.App", "Microsoft.AspNetCore.App"):
        if not re.search(rf"^{re.escape(name)} 10\.\d+\.\d+ ", result, re.MULTILINE):
            raise ChaptarrInstallError("The .NET 10 ASP.NET runtime is required.")
    return result


def validate_chaptarr_dotnet_runtime(runtime=None) -> None:
    """Validate the installed private runtime without SDK/Node/network prerequisites."""
    dotnet = str(Path(runtime) / "dotnet/dotnet") if runtime else shutil.which("dotnet")
    if not dotnet:
        raise ChaptarrInstallError("Chaptarr requires the .NET 10 ASP.NET runtime.")
    env = {
        "PATH": "/usr/bin:/bin",
        "DOTNET_ROOT": str(Path(dotnet).resolve().parent),
        "DOTNET_MULTILEVEL_LOOKUP": "0",
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
    }
    _runtime_versions(dotnet, env)


def _prepare_dotnet_sdk(cache: Path, env: dict) -> tuple[str, str]:
    """Validate the private SDK and runtimes without requiring JS tooling."""
    # Local import avoids setup's installer dispatch import cycle.
    from utils.setup import _ensure_local_dotnet_sdk

    # The provisioner may run an existing SDK to check its version before it
    # decides to install anything. Do not adopt an unsafe pre-existing SDK.
    sdk = cache / ".dotnet-sdk"
    for path in (sdk, sdk / "dotnet"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if (
            not _program_immutable(
                info, directory=path == sdk, trusted_uid=os.geteuid()
            )
            or path.is_mount()
        ):
            raise ChaptarrInstallError("The private .NET SDK path is unsafe.")
    success, error, dotnet = _ensure_local_dotnet_sdk(str(cache), env, 10)
    if not success or not dotnet:
        raise ChaptarrInstallError(error or "Cannot provision the private .NET 10 SDK.")
    sdk_root = Path(dotnet).resolve().parent
    if sdk_root != sdk.resolve():
        raise ChaptarrInstallError("The .NET SDK must use its private build cache.")
    _repair_cache_tree(sdk_root, os.geteuid(), os.getegid())
    sdk_version = _run([dotnet, "--version"], cache, env, timeout=30).strip()
    if not re.fullmatch(r"10\.\d+\.\d+", sdk_version):
        raise ChaptarrInstallError("Source builds require the .NET 10 SDK.")
    _runtime_versions(dotnet, env)
    return dotnet, sdk_version


def _prepare_build_tools(cache: Path, env: dict) -> tuple[str, list[str]]:
    node = shutil.which("node", path=env["PATH"])
    npm = shutil.which("npm", path=env["PATH"])
    if (
        not node
        or not npm
        or not re.fullmatch(
            r"v24\.\d+\.\d+", _run([node, "--version"], cache, env, timeout=30).strip()
        )
    ):
        raise ChaptarrInstallError("Chaptarr source builds require Node.js 24 and npm.")
    dotnet, sdk_version = _prepare_dotnet_sdk(cache, env)
    tools = cache / "yarn-1.22.22"
    if tools.is_symlink():
        raise ChaptarrInstallError("Chaptarr Yarn tools cannot be a symbolic link.")
    tools.mkdir(mode=0o700, exist_ok=True)
    yarn = tools / "node_modules/yarn/bin/yarn.js"
    package = tools / "node_modules/yarn/package.json"
    if _read_json(package).get("version") != "1.22.22" or not yarn.is_file():
        _run(
            [
                npm,
                "install",
                "--prefix",
                str(tools),
                "--no-save",
                "--package-lock=false",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "yarn@1.22.22",
            ],
            cache,
            env,
        )
    if (
        _run([node, str(yarn), "--version"], cache, env, timeout=30).strip()
        != "1.22.22"
    ):
        raise ChaptarrInstallError(
            "Chaptarr requires the exact Yarn 1.22.22 toolchain."
        )
    # Upstream prebuild invokes `yarn clean`; it must resolve this same pinned copy.
    env["PATH"] = str(tools / "node_modules/.bin") + os.pathsep + env["PATH"]
    env["DUMB_CHAPTARR_SDK_VERSION"] = sdk_version
    return dotnet, [node, str(yarn)]


def _copy_private_runtime(dotnet: str, root: Path) -> None:
    source = Path(dotnet).resolve().parent
    destination = root / "dotnet"
    destination.mkdir()
    for name in ("dotnet", "LICENSE.txt", "ThirdPartyNotices.txt"):
        item = source / name
        if not item.is_file() or item.is_symlink():
            raise ChaptarrInstallError("The verified .NET runtime is incomplete.")
        shutil.copy2(item, destination / name)
    for name in (
        "host/fxr",
        "shared/Microsoft.NETCore.App",
        "shared/Microsoft.AspNetCore.App",
    ):
        versions = sorted((source / name).glob("10.*"))
        if not versions:
            raise ChaptarrInstallError("The verified .NET 10 runtime is incomplete.")
        for version in versions:
            if version.is_symlink() or not version.is_dir():
                raise ChaptarrInstallError(
                    "The verified .NET runtime has unsafe directories."
                )
            shutil.copytree(version, destination / name / version.name)


def _probe_candidate(root: Path) -> None:
    """Load the native application against disposable state before replacing a service."""
    with tempfile.TemporaryDirectory(prefix="dumb-chaptarr-check-") as temporary:
        scratch = Path(temporary)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": temporary,
            "TMPDIR": temporary,
            "DOTNET_ROOT": str(root / "dotnet"),
            "DOTNET_MULTILEVEL_LOOKUP": "0",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "Chaptarr__Server__BindAddress": "127.0.0.1",
            "Chaptarr__Server__Port": str(port),
            "Chaptarr__Server__UrlBase": CHAPTARR_ROUTER_BASE,
            "Chaptarr__Update__Automatically": "false",
            "Chaptarr__Update__Mechanism": "Script",
            "Chaptarr__Update__ScriptPath": "/usr/bin/false",
        }
        command = [
            str(root / "dotnet/dotnet"),
            str(root / "Chaptarr.dll"),
            "-nobrowser",
            "-data=" + str(scratch / "config"),
        ]
        with tempfile.TemporaryFile() as output:
            opener = build_opener(ProxyHandler({}))
            process = subprocess.Popen(
                command,
                cwd=str(root),
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 60
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        with opener.open(
                            f"http://127.0.0.1:{port}/chaptarr/ping", timeout=2
                        ) as response:
                            if (
                                response.status == 200
                                and json.loads(response.read(4096)).get("status")
                                == "OK"
                            ):
                                base = f"http://127.0.0.1:{port}/chaptarr/"
                                with opener.open(base, timeout=2) as ui:
                                    html = ui.read(1024 * 1024).decode("utf-8")
                                    if ui.status != 200 or "<html" not in html.lower():
                                        raise ValueError("native client is unavailable")
                                scripts = re.findall(
                                    r"<script\b[^>]*\bsrc=[\"\x27]([^\"\x27]+)",
                                    html,
                                    re.I,
                                )
                                local = [urljoin(base, path) for path in scripts]
                                local = [
                                    url
                                    for url in local
                                    if urlsplit(url).netloc == f"127.0.0.1:{port}"
                                ]
                                if not local:
                                    raise ValueError("native client script is missing")
                                with opener.open(local[0], timeout=2) as script:
                                    if script.status != 200 or not script.read(1):
                                        raise ValueError(
                                            "native client script is unavailable"
                                        )
                                return
                    except (OSError, URLError, ValueError):
                        pass
                    time.sleep(0.2)
                raise ChaptarrInstallError(
                    "Chaptarr candidate failed its disposable native startup/database health check."
                )
            finally:
                _stop_group(process)


def _build_candidate(root: Path, env: dict, expected_version: str) -> None:
    source = root / "source"
    if _version(source) != expected_version:
        raise ChaptarrInstallError(
            "Chaptarr source version does not match the selected target."
        )
    for name in (
        "LICENSE",
        "COPYRIGHT.md",
        "yarn.lock",
        "Dockerfile.cross",
        "src/Chaptarr.NoTests.sln",
        "src/NzbDrone.Console/Chaptarr.Console.csproj",
        "src/Directory.Packages.props",
    ):
        if not (source / name).is_file() or (source / name).is_symlink():
            raise ChaptarrInstallError("Chaptarr source is incomplete.")
    cache = Path(env["NUGET_PACKAGES"]).parent
    dotnet, yarn = _prepare_build_tools(cache, env)
    for name in ("LICENSE", "COPYRIGHT.md", "package.json"):
        shutil.copy2(source / name, root / name)
    # Retain pristine selected source, build scripts and dependency manifests,
    # never node_modules, SDKs, credentials or generated build caches.
    with tarfile.open(root / "corresponding-source.tar.gz", "w:gz") as archive:
        archive.add(source, arcname="chaptarr-source", recursive=True)
    _run(
        yarn
        + [
            "install",
            "--frozen-lockfile",
            "--non-interactive",
            "--network-concurrency",
            "4",
        ],
        source,
        env,
    )
    _run(yarn + ["typecheck"], source, env)
    _run(yarn + ["build"], source, env)
    rid = (
        "linux-arm64"
        if platform.machine().lower() in {"aarch64", "arm64"}
        else "linux-x64"
    )
    msbuild = ["/nodeReuse:false", "/p:UseSharedCompilation=false"]
    _run(
        [
            dotnet,
            "restore",
            "src/Chaptarr.NoTests.sln",
            "-r",
            rid,
            "--disable-parallel",
            *msbuild,
        ],
        source,
        env,
    )
    _run(
        [
            dotnet,
            "publish",
            "src/NzbDrone.Console/Chaptarr.Console.csproj",
            "-c",
            "Release",
            "-f",
            "net10.0",
            "-r",
            rid,
            "--self-contained",
            "false",
            "-o",
            str(root / "publish"),
            "--no-restore",
            "/p:EnableWindowsTargeting=true",
            "/p:RunAnalyzersDuringBuild=false",
            "/p:RunCodeAnalysis=false",
            "/p:PublishSingleFile=false",
            *msbuild,
        ],
        source,
        env,
    )
    # Publishing into the candidate root would exclude source/** through the
    # SDK's DefaultItemExcludes because that output is an ancestor of source.
    # Keep publish and source as siblings, then transfer the completed output.
    published = root / "publish"
    for entry in published.iterdir():
        destination = root / entry.name
        if destination.exists():
            raise ChaptarrInstallError(
                "Chaptarr publish output overlaps retained source or legal evidence."
            )
        shutil.move(str(entry), str(destination))
    published.rmdir()
    shutil.copytree(source / "_output/UI", root / "UI", dirs_exist_ok=True)
    _copy_private_runtime(dotnet, root)
    (root / "BUILD.md").write_text(
        "# Chaptarr corresponding source\n\n"
        "The adjacent corresponding-source.tar.gz preserves the exact official source, "
        "license, build scripts and dependency manifests used for this installation. "
        "Source identity is in .dumb-chaptarr.json and source-commit.txt.\n\n"
        f"Built for {rid} with .NET SDK {env['DUMB_CHAPTARR_SDK_VERSION']}, "
        "Node 24 and Yarn 1.22.22. See source Dockerfile.cross for the upstream recipe; "
        "DUMB runs frozen yarn install, yarn typecheck, yarn build, runtime-specific "
        "dotnet restore, and framework-dependent net10.0 dotnet publish. "
        "The UI output is copied into UI; only the .NET host/shared runtimes are retained. "
        ".NET license and third-party notices are in dotnet/.\n\n"
        "FFmpeg/ffprobe are supplied by DUMB. Rebuilt images and updated native "
        "helpers supply /opt/chaptarr-tools and PHP CLI. That separate bundle "
        "retains its sources and dependency notices. Conversion remains an "
        "operator-controlled native quality-profile choice.\n",
        encoding="utf-8",
    )
    shutil.rmtree(source)
    normalize_candidate(root, service_key="chaptarr")
    validate_chaptarr_dotnet_runtime(root)
    _probe_candidate(root)


def _runtime_identity(metadata):
    return {
        "source_kind": _source_kind(metadata),
        **{
            key: metadata.get(key, "")
            for key in ("version", "release_tag", "branch", "commit_sha")
        },
    }


def _accepted_runtime(receipt):
    if receipt is not None and not _valid_source_metadata(
        {
            **receipt["identity"],
            "install_selector": receipt["selector"],
            "node_major": 24,
            "dotnet_major": 10,
        }
    ):
        raise ChaptarrInstallError(
            "The accepted Chaptarr identity contradicts its selector; preserve its receipt for review."
        )


def _cache_runtime(cache, root, selector, identity, compatibility):
    digest = payload_digest(cache, root, service_key="chaptarr")
    key = None
    if install_cache_enabled():
        profile = artifact_key("chaptarr", selector, identity, compatibility)
        proposed = qualified_artifact_key(profile, digest)
        try:
            cache.store_artifact("chaptarr", proposed, root)
            stored = cache.artifacts / "chaptarr" / proposed
            if (
                payload_digest(cache, stored / "files", service_key="chaptarr")
                != digest
            ):
                cache.quarantine_path(stored, "chaptarr-receipt-mismatch")
                cache.store_artifact("chaptarr", proposed, root)
                if (
                    payload_digest(cache, stored / "files", service_key="chaptarr")
                    != digest
                ):
                    raise ValueError("Copied Chaptarr artifact changed.")
            key = proposed
        except (OSError, ValueError):
            key = None
    return key, digest


def _reuse_runtime(config, runtime, selector, state, receipt, cache, compatibility):
    if not chaptarr_runtime_matches_selection(runtime, selector):
        return None
    data = os.path.realpath(chaptarr_paths(config)["config_dir"])
    observed = _observe_runtime(runtime, cache)
    metadata = _metadata(runtime)
    identity = _runtime_identity(metadata)
    if receipt and receipt["selector"] == selector:
        if receipt["identity"] != identity:
            raise ChaptarrInstallError(
                "Installed Chaptarr identity differs from its accepted receipt."
            )
        if receipt["compatibility"] != compatibility:
            return None
        if receipt.get("artifact_manifest_sha256"):
            if (
                payload_digest(cache, runtime, service_key="chaptarr")
                != receipt["artifact_manifest_sha256"]
            ):
                raise ChaptarrInstallError("Accepted Chaptarr program bytes changed.")
            _unchanged_selection(config, selector, runtime, data, observed, cache)
            return {
                **metadata,
                "runtime_dir": str(runtime),
                "runtime_cache_status": "reused",
                "display_version": _display_version(metadata),
            }
    try:
        payload_digest(cache, runtime, service_key="chaptarr")
        immutable = True
    except ValueError:
        immutable = False
    validate_chaptarr_dotnet_runtime(runtime)
    _probe_candidate(runtime)
    key, digest = (
        _cache_runtime(cache, runtime, selector, identity, compatibility)
        if immutable
        else (None, None)
    )
    _unchanged_selection(config, selector, runtime, data, observed, cache)
    state.write(
        "chaptarr",
        runtime,
        selector=selector,
        identity=identity,
        compatibility=compatibility,
        cache_key=key,
        artifact_manifest_sha256=digest,
        package_sha256=(
            receipt.get("package_sha256")
            if receipt
            and receipt["identity"].get("commit_sha") == identity["commit_sha"]
            else None
        ),
    )
    return {
        **metadata,
        "runtime_dir": str(runtime),
        "runtime_cache_status": "reused" if immutable else "reused_uncached",
        "display_version": _display_version(metadata),
    }


def remember_chaptarr_runtime(
    config, *, install_state=None, cache=None, compatibility=None
):
    try:
        selector = chaptarr_install_selector(config)
        runtime = _safe_runtime_path(config)
        state = install_state or runtime_install_state()
        receipt = state.read("chaptarr", runtime)
        _accepted_runtime(receipt)
        return _reuse_runtime(
            config,
            runtime,
            selector,
            state,
            receipt,
            cache or InstallCache(root=install_cache_root()),
            compatibility or chaptarr_compatibility(),
        )
    except (RuntimeInstallStateError, OSError, ValueError) as error:
        raise ChaptarrInstallError(str(error)) from None


def _observe_runtime(runtime, cache):
    if not os.path.lexists(runtime):
        return None
    info = runtime.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ChaptarrInstallError("Chaptarr runtime changed its type.")
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_mtime_ns,
        info.st_ctime_ns,
        observation_digest(cache, runtime, service_key="chaptarr"),
    )


def _unchanged_selection(config, selector, runtime, data, observed, cache):
    configured = Path(chaptarr_paths(config)["runtime_dir"])
    if (
        chaptarr_install_selector(config) != selector
        or configured.is_symlink()
        or configured.resolve() != runtime
        or os.path.realpath(chaptarr_paths(config)["config_dir"]) != data
        or _observe_runtime(runtime, cache) != observed
    ):
        raise ChaptarrInstallError(
            "Chaptarr source, program or data path changed during preparation; existing changes were preserved."
        )


def install_chaptarr_runtime(
    config: dict,
    *,
    before_activate=None,
    force: bool = False,
    downloader: Downloader | None = None,
    install_state=None,
    cache=None,
    compatibility=None,
) -> dict:
    selector = chaptarr_install_selector(config)
    runtime = _safe_runtime_path(config)
    if platform.system() != "Linux" or platform.machine().lower() not in {
        "x86_64",
        "amd64",
        "aarch64",
        "arm64",
    }:
        raise ChaptarrInstallError("Chaptarr supports Linux amd64 and arm64 runtimes.")
    try:
        state = install_state or runtime_install_state()
        receipt = state.read("chaptarr", runtime)
        _accepted_runtime(receipt)
        cache = cache or InstallCache(root=install_cache_root())
        compatibility = compatibility or chaptarr_compatibility()
        if not force:
            reused = _reuse_runtime(
                config, runtime, selector, state, receipt, cache, compatibility
            )
            if reused:
                return reused
    except (RuntimeInstallStateError, OSError, ValueError) as error:
        raise ChaptarrInstallError(str(error)) from None
    client = downloader or Downloader()
    if accepted_release_for_startup(receipt, selector, force):
        release = dict(receipt["identity"])
    elif (
        not force
        and chaptarr_runtime_owned(runtime)
        and _valid_source_metadata({**_metadata(runtime), "install_selector": selector})
    ):
        release = _runtime_identity(_metadata(runtime))
    else:
        release = _resolve_target(client, selector)
        if release["source_kind"] == "release":
            check_major_update(
                (receipt or {}).get("identity", {}).get("version"), release["version"]
            )
    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Chaptarr"
    )
    try:
        candidate = Path(transaction.prepare())
    except (OSError, TransactionError) as error:
        raise ChaptarrInstallError(
            "Cannot prepare the Chaptarr install transaction."
        ) from error
    restored = False
    source_sha = (
        receipt.get("package_sha256")
        if receipt and receipt["identity"].get("commit_sha") == release["commit_sha"]
        else None
    )
    try:
        data = os.path.realpath(chaptarr_paths(config)["config_dir"])
        observed = _observe_runtime(runtime, cache)
        candidate.chmod(0o700)
        transaction.mark_building()
        if (
            not force
            and install_cache_enabled()
            and receipt
            and receipt["selector"] == selector
            and receipt["identity"] == _runtime_identity(release)
            and receipt["compatibility"] == compatibility
            and receipt.get("cache_key")
            and receipt.get("artifact_manifest_sha256")
        ):
            key = receipt["cache_key"]
            try:
                cache.ensure()
                copied, _reason = cache.restore_artifact("chaptarr", key, candidate)
                if copied:
                    if (
                        payload_digest(cache, candidate, service_key="chaptarr")
                        != receipt["artifact_manifest_sha256"]
                    ):
                        raise ValueError(
                            "Copied Chaptarr bytes differ from ROOT receipt."
                        )
                    if (
                        not chaptarr_runtime_ready(candidate)
                        or _runtime_identity(_metadata(candidate))
                        != receipt["identity"]
                    ):
                        raise ValueError(
                            "Restored Chaptarr payload is incomplete or incompatible."
                        )
                    # No cached executable, including the private .NET host,
                    # runs until the copied payload matches ROOT authority.
                    validate_chaptarr_dotnet_runtime(candidate)
                    _probe_candidate(candidate)
                    restored = True
            except (OSError, ValueError, ChaptarrInstallError):
                cache.quarantine_path(
                    cache.artifacts / "chaptarr" / key, "chaptarr-receipt-mismatch"
                )
            if not restored:
                shutil.rmtree(candidate)
                candidate.mkdir(mode=0o700)
        if not restored:
            source = candidate / "source"
            source.mkdir()
            observed_source = {}
            success, error = client.download_and_extract(
                f"https://github.com/{CHAPTARR_REPO_OWNER}/{CHAPTARR_REPO_NAME}/archive/{release['commit_sha']}.tar.gz",
                str(source),
                zip_folder_name=f"{CHAPTARR_REPO_NAME}-{release['commit_sha']}",
                expected_sha256=source_sha,
                cache_read=bool(source_sha),
                verified_content_sha256=lambda digest: observed_source.update(
                    sha256=digest
                ),
            )
            if not success:
                raise ChaptarrInstallError(
                    error or "Cannot download the Chaptarr source."
                )
            source_sha = observed_source.get("sha256")
            if not isinstance(source_sha, str) or not re.fullmatch(
                r"[a-f0-9]{64}", source_sha
            ):
                raise ChaptarrInstallError(
                    "Chaptarr source byte identity was not verified."
                )
            build_cache = _build_cache(cache=cache)
            with tempfile.TemporaryDirectory(
                prefix="build-", dir=build_cache
            ) as scratch:
                _build_candidate(
                    candidate,
                    _build_environment(build_cache, Path(scratch)),
                    release["version"],
                )
            metadata = {
                **release,
                "install_selector": selector,
                "node_major": 24,
                "dotnet_major": 10,
                "router_base_path": CHAPTARR_ROUTER_BASE,
                "runtime_compatibility": compatibility,
            }
            metadata["display_version"] = _display_version(metadata)
            (candidate / _MARKER).write_text(json.dumps(metadata), encoding="utf-8")
            for name, value in (
                ("version.txt", metadata["display_version"]),
                ("install-selector.txt", selector),
                ("source-commit.txt", release["commit_sha"]),
            ):
                (candidate / name).write_text(value + "\n", encoding="utf-8")
            normalize_candidate(candidate, service_key="chaptarr")
        else:
            metadata = _metadata(candidate)
        if not chaptarr_runtime_ready(candidate):
            raise ChaptarrInstallError(
                "Chaptarr candidate runtime is incomplete or unsafe."
            )
        identity = _runtime_identity(metadata)
        key, digest = _cache_runtime(
            cache, candidate, selector, identity, compatibility
        )
        _unchanged_selection(config, selector, runtime, data, observed, cache)
        if before_activate is not None:
            before_activate()
        _unchanged_selection(config, selector, runtime, data, observed, cache)
        candidate.chmod(0o755)
        transaction.activate()
        state.write(
            "chaptarr",
            runtime,
            selector=selector,
            identity=identity,
            compatibility=compatibility,
            cache_key=key,
            artifact_manifest_sha256=digest,
            package_sha256=source_sha,
        )
    except Exception as error:
        if transaction.activated and not transaction.rollback():
            raise ChaptarrCleanupError(
                "Chaptarr activation failed and runtime rollback could not finish; preserve transaction recovery files."
            ) from error
        if isinstance(error, ChaptarrInstallError):
            raise
        raise ChaptarrInstallError(f"Chaptarr installation failed: {error}") from error
    finally:
        if not transaction.activated:
            transaction.abandon()
    try:
        transaction.commit()
    except OSError as error:
        raise ChaptarrCleanupError(
            "Chaptarr runtime was activated, but previous-runtime cleanup did not complete. Preserve transaction recovery files and resolve cleanup permissions."
        ) from error
    return {
        **metadata,
        "runtime_dir": str(runtime),
        "display_version": _display_version(metadata),
        "runtime_cache_status": "restored" if restored else "built",
    }
