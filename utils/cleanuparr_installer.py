"""Controller-owned native Cleanuparr releases and immutable source builds."""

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
import tempfile
import time

import requests

from utils.major_updates import accepted_release_for_startup, check_major_update
from utils.cleanuparr_runtime import cleanuparr_paths
from utils.download import Downloader
from utils.install_cache import InstallCache, install_cache_root, install_cache_enabled
from utils.runtime_artifacts import (
    artifact_key,
    normalize_candidate,
    observation_digest,
    payload_digest,
    qualified_artifact_key,
    runtime_install_state,
)
from utils.transactional_install import DirectoryReleaseTransaction

OWNER = "Cleanuparr"
REPOSITORY = "Cleanuparr"
_MARKER = ".dumb-cleanuparr.json"
_SHA = re.compile(r"[a-f0-9]{40}")
_VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?)")


class CleanuparrInstallError(RuntimeError):
    pass


class CleanuparrCleanupError(CleanuparrInstallError):
    runtime_activated = True


def cleanuparr_install_selector(config):
    if (
        str(config.get("repo_owner") or OWNER).casefold() != OWNER.casefold()
        or str(config.get("repo_name") or REPOSITORY).casefold()
        != REPOSITORY.casefold()
    ):
        raise CleanuparrInstallError(
            "Managed Cleanuparr uses the official Cleanuparr/Cleanuparr repository."
        )
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise CleanuparrInstallError(
                "Cleanuparr commit_sha must be a full 40-character SHA."
            )
        return "commit:" + commit
    if config.get("branch_enabled"):
        branch = str(config.get("branch") or "")
        if (
            not branch
            or len(branch) > 255
            or branch.startswith(("-", "/", "."))
            or branch.endswith(("/", "."))
            or any(character.isspace() or ord(character) < 32 for character in branch)
            or any(character in branch for character in "~^:?*[\\")
            or ".." in branch
            or "@{" in branch
            or branch == "@"
            or any(
                not part or part.startswith(".") or part.endswith(".lock")
                for part in branch.split("/")
            )
        ):
            raise CleanuparrInstallError(
                "Cleanuparr branch must be a literal valid Git branch name."
            )
        return "branch:" + branch
    release = (
        str(config.get("release_version") or "latest")
        if config.get("release_version_enabled")
        else "latest"
    )
    if release != "latest" and not _VERSION.fullmatch(release):
        raise CleanuparrInstallError(
            "Cleanuparr release_version must be a version tag or latest."
        )
    return release


def _read_metadata(runtime):
    try:
        path = Path(runtime) / _MARKER
        if path.stat().st_size > 65536:
            return {}
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _owned_file(path, executable=False):
    try:
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o022
            and (not executable or bool(info.st_mode & 0o111))
        )
    except OSError:
        return False


def cleanuparr_runtime_owned(runtime):
    root = Path(runtime)
    try:
        info = root.lstat()
    except OSError:
        return False
    metadata = _read_metadata(root)
    return bool(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022
        and _owned_file(root / _MARKER)
        and metadata.get("format") == 1
        and _SHA.fullmatch(str(metadata.get("commit_sha") or ""))
    )


def cleanuparr_runtime_ready(runtime):
    root = Path(runtime)
    metadata = _read_metadata(root)
    return bool(
        cleanuparr_runtime_owned(root)
        and _owned_file(root / "Cleanuparr", True)
        and _owned_file(root / "wwwroot/index.html")
        and _owned_file(root / "source/LICENSE")
        and metadata.get("machine") == platform.machine().lower()
        and metadata.get("smoke_verified") is True
    )


def cleanuparr_runtime_matches_selection(runtime, selector):
    return (
        cleanuparr_runtime_ready(runtime)
        and _read_metadata(runtime).get("install_selector") == selector
    )


def _safe_runtime(config):
    configured = Path(cleanuparr_paths(config)["runtime_dir"])
    if configured.is_symlink():
        raise CleanuparrInstallError("Cleanuparr runtime cannot be a symbolic link.")
    if any(parent.is_symlink() for parent in configured.parents):
        raise CleanuparrInstallError(
            "Cleanuparr program parents cannot be symbolic links."
        )
    runtime = configured.resolve()
    if runtime.exists():
        info = runtime.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
            or (any(runtime.iterdir()) and not cleanuparr_runtime_owned(runtime))
        ):
            raise CleanuparrInstallError(
                "Cleanuparr runtime must be its own recognized controller-owned program directory."
            )
    for parent in runtime.parents:
        if not parent.exists():
            continue
        info = parent.lstat()
        system_tmp = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in {0, os.geteuid()}
            or (info.st_mode & 0o022 and not system_tmp)
        ):
            raise CleanuparrInstallError(
                "Cleanuparr runtime parents must be controller-owned without shared writes."
            )
    return runtime


def _compatibility():
    return {
        "system": platform.system(),
        "machine": platform.machine().lower(),
        "libc": ":".join(platform.libc_ver()),
        "dotnet_major": 10,
        "builder": "cleanuparr-native-v1",
    }


def _identity(metadata):
    return {
        key: metadata.get(key, "")
        for key in ("source_kind", "branch", "commit_sha", "version", "release_tag")
    }


def _resolve_target(client, selector):
    if selector.startswith(("branch:", "commit:")):
        kind, value = selector.split(":", 1)
        commit, error = client.get_ref_commit_sha(
            OWNER, REPOSITORY, "refs/heads/" + value if kind == "branch" else value
        )
        if not _SHA.fullmatch(str(commit or "")) or (
            kind == "commit" and commit != value
        ):
            raise CleanuparrInstallError(
                error or "Cannot resolve Cleanuparr source commit."
            )
        return {
            "source_kind": kind,
            "branch": value if kind == "branch" else "",
            "commit_sha": commit,
            "version": "0.0.1",
            "release_tag": "",
        }, None
    tag = selector
    if selector == "latest":
        tag, error = client.get_latest_release(OWNER, REPOSITORY, nightly=False)
        if not tag:
            raise CleanuparrInstallError(
                error or "Cannot resolve the latest Cleanuparr release."
            )
    if not _VERSION.fullmatch(str(tag or "")):
        raise CleanuparrInstallError("Cleanuparr returned an invalid release tag.")
    release, error = client.fetch_github_release_info(OWNER, REPOSITORY, tag)
    if (
        not release
        or release.get("draft")
        or release.get("tag_name") != tag
        or (selector == "latest" and release.get("prerelease"))
    ):
        raise CleanuparrInstallError(
            error or "The Cleanuparr release is not published."
        )
    commit, error = client.get_ref_commit_sha(OWNER, REPOSITORY, "refs/tags/" + tag)
    if not _SHA.fullmatch(str(commit or "")):
        raise CleanuparrInstallError(
            error or "Cannot resolve Cleanuparr release source."
        )
    architecture = (
        "amd64" if platform.machine().lower() in {"x86_64", "amd64"} else "arm64"
    )
    version = _VERSION.fullmatch(tag).group(1)
    name = f"Cleanuparr-{version}-linux-{architecture}.zip"
    matches = [
        asset for asset in release.get("assets", []) if asset.get("name") == name
    ]
    if len(matches) != 1 or not re.fullmatch(
        r"sha256:[a-f0-9]{64}", str(matches[0].get("digest") or "")
    ):
        raise CleanuparrInstallError(
            "Cleanuparr requires an official release asset with a published SHA-256 digest."
        )
    asset = matches[0]
    expected_url = (
        f"https://github.com/{OWNER}/{REPOSITORY}/releases/download/{tag}/{name}"
    )
    if asset.get("browser_download_url") != expected_url:
        raise CleanuparrInstallError(
            "Cleanuparr returned an unexpected release asset URL."
        )
    return {
        "source_kind": "release",
        "branch": "",
        "commit_sha": commit,
        "version": version,
        "release_tag": tag,
    }, asset


def cleanuparr_target_status(config, downloader=None):
    selector = cleanuparr_install_selector(config)
    target, _ = _resolve_target(downloader or Downloader(), selector)
    current = _read_metadata(config.get("runtime_dir") or "/opt/cleanuparr/default")
    ready = cleanuparr_runtime_ready(
        config.get("runtime_dir") or "/opt/cleanuparr/default"
    )
    installed = (
        ready
        and current.get("install_selector") == selector
        and _identity(current) == _identity(target)
    )
    return {
        **target,
        "selector": selector,
        "display_version": _display_version(target),
        "available_version": _display_version(target),
        "current_version": _display_version(current) if ready else "",
        "current_commit_sha": current.get("commit_sha", ""),
        "installed": bool(installed),
        "update_available": not installed,
    }


def _display_version(metadata):
    if metadata.get("source_kind") == "release":
        return str(metadata.get("version") or "")
    return f"{metadata.get('branch') or 'commit'}-{str(metadata.get('commit_sha') or '')[:12]}"


def _stop_group(process):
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


def _run(command, cwd, env, timeout=1200):
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise CleanuparrInstallError(
                f"Cleanuparr build command {command[0]} timed out."
            ) from error
        finally:
            _stop_group(process)
        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - 16384))
        text = output.read().decode(errors="replace")
        if code:
            raise CleanuparrInstallError(
                f"Cleanuparr build command {command[0]} failed:\n{text}"
            )
        return text


def _private_cache():
    root = install_cache_root()
    InstallCache(root=root).ensure()
    path = root
    for name in ("dependencies", "cleanuparr", platform.machine().lower()):
        path = path / name
        if path.is_symlink():
            raise CleanuparrInstallError(
                "Cleanuparr build cache must not be a symbolic link."
            )
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise CleanuparrInstallError(
                "Cleanuparr build cache must be private and controller-owned."
            )
        path.chmod(0o700)
    return path


def _build_environment(cache, scratch):
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "LANG": "C.UTF-8",
        "CI": "true",
        "DOTNET_CLI_HOME": str(scratch / "dotnet-home"),
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_CLI_USE_MSBUILD_SERVER": "0",
        "MSBUILDDISABLENODEREUSE": "1",
        "NUGET_PACKAGES": str(cache / "nuget"),
        "npm_config_cache": str(cache / "npm"),
    }


def _node_tools(source, cache, env, client):
    package = json.loads((source / "code/frontend/package.json").read_text())
    engine = str((package.get("engines") or {}).get("node") or "")
    match = re.fullmatch(r">=(\d+)(?:\.\d+(?:\.\d+)?)?", engine)
    if not match or int(match.group(1)) not in {24, 26}:
        raise CleanuparrInstallError(
            "Cleanuparr source declares an unsupported Node engine; review the selected source."
        )
    major = int(match.group(1))
    node = shutil.which("node", path=env["PATH"])
    npm = shutil.which("npm", path=env["PATH"])
    if (
        node
        and npm
        and re.fullmatch(
            rf"v{major}\.\d+\.\d+", _run([node, "--version"], cache, env, 30).strip()
        )
    ):
        return node, npm
    tools = cache / f"node-{major}"
    node = tools / "bin/node"
    npm = tools / "bin/npm"
    if node.is_file() and npm.is_file():
        env["PATH"] = str(tools / "bin") + os.pathsep + env["PATH"]
        if re.fullmatch(
            rf"v{major}\.\d+\.\d+",
            _run([str(node), "--version"], cache, env, 30).strip(),
        ):
            return str(node), str(npm)
    architecture = (
        "x64" if platform.machine().lower() in {"x86_64", "amd64"} else "arm64"
    )
    url = f"https://nodejs.org/dist/latest-v{major}.x/SHASUMS256.txt"
    response = client.fetch_with_retries(url, {})
    if response is None or response.status_code != 200:
        raise CleanuparrInstallError(
            "Cannot obtain Cleanuparr's private Node toolchain checksums."
        )
    pattern = re.compile(
        rf"([a-f0-9]{{64}})  (node-v{major}\.\d+\.\d+-linux-{architecture}\.tar\.xz)"
    )
    entries = [
        match
        for line in response.text.splitlines()
        if (match := pattern.fullmatch(line))
    ]
    if len(entries) != 1:
        raise CleanuparrInstallError(
            "Cannot identify Cleanuparr's exact private Node toolchain."
        )
    digest, filename = entries[0].groups()
    tools.mkdir(mode=0o700, exist_ok=True)
    success, error = client.download_and_extract(
        f"https://nodejs.org/dist/latest-v{major}.x/{filename}",
        str(tools),
        zip_folder_name=filename.removesuffix(".tar.xz"),
        expected_sha256=digest,
    )
    if not success:
        raise CleanuparrInstallError(
            error or "Cannot install Cleanuparr's private Node toolchain."
        )
    env["PATH"] = str(tools / "bin") + os.pathsep + env["PATH"]
    return str(node), str(npm)


def _build_source(candidate, source, metadata, client):
    cache = _private_cache()
    with tempfile.TemporaryDirectory(prefix="build-", dir=cache) as temporary:
        scratch = Path(temporary)
        env = _build_environment(cache, scratch)
        _, npm = _node_tools(source, cache, env, client)
        frontend = source / "code/frontend"
        angular_cache_existed = (frontend / ".angular/cache").exists()
        _run([npm, "ci", "--no-audit", "--no-fund"], frontend, env)
        _run([npm, "run", "build"], frontend, env)
        from utils.setup import _ensure_local_dotnet_sdk

        success, error, dotnet = _ensure_local_dotnet_sdk(str(cache), env, 10)
        if not success or not dotnet:
            raise CleanuparrInstallError(
                error or "Cannot install the private .NET 10 SDK."
            )
        runtime = (
            "linux-x64"
            if platform.machine().lower() in {"x86_64", "amd64"}
            else "linux-arm64"
        )
        project = source / "code/backend/Cleanuparr.Api/Cleanuparr.Api.csproj"
        if "<TargetFramework>net10.0</TargetFramework>" not in project.read_text():
            raise CleanuparrInstallError(
                "Cleanuparr selected source requires an unqualified .NET target."
            )
        output = scratch / "publish"
        _run(
            [
                dotnet,
                "publish",
                str(project),
                "-c",
                "Release",
                "--runtime",
                runtime,
                "--self-contained",
                "-o",
                str(output),
                "/p:PublishSingleFile=true",
                "/p:DebugSymbols=false",
                f"/p:Version={metadata['version']}",
            ],
            source,
            env,
        )
        shutil.copytree(output, candidate, dirs_exist_ok=True)
        shutil.copytree(
            frontend / "dist/ui/browser", candidate / "wwwroot", dirs_exist_ok=True
        )
        shutil.rmtree(frontend / "node_modules", ignore_errors=True)
        shutil.rmtree(frontend / "dist", ignore_errors=True)
        if not angular_cache_existed:
            shutil.rmtree(frontend / ".angular/cache", ignore_errors=True)
            try:
                (frontend / ".angular").rmdir()
            except FileNotFoundError:
                pass
            except OSError:
                # Preserve any unrelated upstream files in the parent directory.
                pass
        for directory in sorted((source / "code/backend").rglob("obj"), reverse=True):
            if directory.is_dir():
                shutil.rmtree(directory)
        for directory in sorted((source / "code/backend").rglob("bin"), reverse=True):
            if directory.is_dir():
                shutil.rmtree(directory)


def _probe_candidate(candidate):
    with tempfile.TemporaryDirectory(
        prefix=".cleanuparr-probe-", dir=candidate.parent
    ) as temporary:
        state = Path(temporary)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(state),
            "TMPDIR": str(state),
            "DOTNET_RUNNING_IN_CONTAINER": "false",
            "ASPNETCORE_ENVIRONMENT": "Production",
            "CLEANUPARR_CONFIG_PATH": str(state),
            "PORT": str(port),
            "BIND_ADDRESS": "127.0.0.1",
            "DATABASE_PROVIDER": "sqlite",
            "BASE_PATH": "/cleanuparr",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        }
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                [str(candidate / "Cleanuparr")],
                cwd=candidate,
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            session = requests.Session()
            session.trust_env = False
            try:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        response = session.get(
                            f"http://127.0.0.1:{port}/cleanuparr/health/ready",
                            timeout=1,
                        )
                        if response.status_code == 200:
                            page = session.get(
                                f"http://127.0.0.1:{port}/cleanuparr/", timeout=5
                            )
                            if page.status_code == 200 and "<html" in page.text.lower():
                                return
                    except requests.RequestException:
                        pass
                    time.sleep(0.2)
                output.seek(0, os.SEEK_END)
                output.seek(max(0, output.tell() - 4096))
                raise CleanuparrInstallError(
                    "Cleanuparr candidate failed native readiness/UI probe:\n"
                    + output.read().decode(errors="replace")
                )
            finally:
                session.close()
                _stop_group(process)


def remember_cleanuparr_runtime(config, *, install_state=None, cache=None):
    runtime = _safe_runtime(config)
    selector = cleanuparr_install_selector(config)
    if not cleanuparr_runtime_matches_selection(runtime, selector):
        return None
    state = install_state or runtime_install_state()
    receipt = state.read("cleanuparr", runtime)
    if (
        not receipt
        or receipt["selector"] != selector
        or receipt["identity"] != _identity(_read_metadata(runtime))
        or receipt["compatibility"] != _compatibility()
    ):
        return None
    digest = payload_digest(
        cache or InstallCache(root=install_cache_root()),
        runtime,
        service_key="cleanuparr",
    )
    if digest != receipt.get("artifact_manifest_sha256"):
        raise CleanuparrInstallError(
            "Accepted Cleanuparr program bytes changed; preserve its runtime and receipt."
        )
    return {
        **_read_metadata(runtime),
        "runtime_dir": str(runtime),
        "runtime_cache_status": "reused",
    }


def _restore_accepted(config, state, cache, runtime, selector, before_activate):
    receipt = state.read("cleanuparr", runtime)
    if (
        not receipt
        or receipt["selector"] != selector
        or receipt["compatibility"] != _compatibility()
        or not receipt.get("cache_key")
        or not receipt.get("artifact_manifest_sha256")
    ):
        return None
    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Cleanuparr"
    )
    candidate = Path(transaction.prepare())
    original = (
        observation_digest(cache, runtime, service_key="cleanuparr")
        if runtime.exists()
        else None
    )
    try:
        restored, _ = cache.restore_artifact(
            "cleanuparr", receipt["cache_key"], candidate
        )
        if not restored:
            return None
        if (
            payload_digest(cache, candidate, service_key="cleanuparr")
            != receipt["artifact_manifest_sha256"]
            or not cleanuparr_runtime_matches_selection(candidate, selector)
            or _identity(_read_metadata(candidate)) != receipt["identity"]
        ):
            cache.quarantine_path(
                cache.artifacts / "cleanuparr" / receipt["cache_key"],
                "cleanuparr-receipt-mismatch",
            )
            return None
        # Cached executables are never run before exact ROOT receipt verification.
        _probe_candidate(candidate)
        if (
            cleanuparr_install_selector(config) != selector
            or _safe_runtime(config) != runtime
        ):
            raise CleanuparrInstallError(
                "Cleanuparr selection changed during cache recovery."
            )
        if before_activate:
            before_activate()
        if (
            cleanuparr_install_selector(config) != selector
            or _safe_runtime(config) != runtime
            or (
                observation_digest(cache, runtime, service_key="cleanuparr")
                if runtime.exists()
                else None
            )
            != original
        ):
            raise CleanuparrInstallError(
                "Cleanuparr selection/runtime changed before cache activation."
            )
        candidate.chmod(0o755)
        transaction.activate()
    except BaseException:
        if transaction.activated and not transaction.rollback():
            raise CleanuparrInstallError(
                "Cleanuparr cache recovery rollback failed; preserve transaction files."
            ) from None
        raise
    finally:
        if not transaction.activated:
            transaction.abandon()
    try:
        transaction.commit()
    except OSError as error:
        raise CleanuparrCleanupError(
            "Cleanuparr cache runtime is active but previous-runtime cleanup needs review."
        ) from error
    return {
        **_read_metadata(runtime),
        "runtime_dir": str(runtime),
        "runtime_cache_status": "restored",
    }


def install_cleanuparr_runtime(
    config,
    *,
    force=False,
    before_activate=None,
    downloader=None,
    install_state=None,
    cache=None,
):
    selector = cleanuparr_install_selector(config)
    runtime = _safe_runtime(config)
    if platform.system() != "Linux" or platform.machine().lower() not in {
        "amd64",
        "x86_64",
        "arm64",
        "aarch64",
    }:
        raise CleanuparrInstallError(
            "Cleanuparr managed runtime supports Linux amd64 and arm64."
        )
    state = install_state or runtime_install_state()
    cache = cache or InstallCache(root=install_cache_root())
    if not force:
        reused = remember_cleanuparr_runtime(config, install_state=state, cache=cache)
        if reused:
            return reused
        if install_cache_enabled():
            restored = _restore_accepted(
                config, state, cache, runtime, selector, before_activate
            )
            if restored:
                return restored
    client = downloader or Downloader()
    receipt = state.read("cleanuparr", runtime)
    accepted = (
        receipt if accepted_release_for_startup(receipt, selector, force) else None
    )
    if accepted:
        identity = accepted["identity"]
        exact_selector = (
            identity["release_tag"]
            if identity["source_kind"] == "release"
            else "commit:" + identity["commit_sha"]
        )
        resolved, asset = _resolve_target(client, exact_selector)
        if resolved["commit_sha"] != identity["commit_sha"] or (
            asset
            and asset["digest"].removeprefix("sha256:")
            != accepted.get("package_sha256")
        ):
            raise CleanuparrInstallError(
                "Accepted Cleanuparr release/source identity changed upstream; preserve its receipt and request an explicit update."
            )
        metadata = dict(identity)
    else:
        metadata, asset = _resolve_target(client, selector)
        if metadata["source_kind"] == "release":
            check_major_update(
                (receipt or {}).get("identity", {}).get("version"), metadata["version"]
            )
    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Cleanuparr"
    )
    candidate = Path(transaction.prepare())
    original = _identity(_read_metadata(runtime))
    original_bytes = (
        observation_digest(cache, runtime, service_key="cleanuparr")
        if runtime.exists()
        else None
    )
    original_state = os.path.realpath(cleanuparr_paths(config)["config_dir"])
    try:
        transaction.mark_building()
        if asset:
            success, error = client.download_and_extract(
                asset["browser_download_url"],
                str(candidate),
                zip_folder_name=asset["name"].removesuffix(".zip"),
                expected_sha256=asset["digest"].removeprefix("sha256:"),
            )
            if not success:
                raise CleanuparrInstallError(
                    error or "Cannot install Cleanuparr release."
                )
        source = candidate / "source"
        source.mkdir()
        observed = {}
        success, error = client.download_and_extract(
            f"https://github.com/{OWNER}/{REPOSITORY}/archive/{metadata['commit_sha']}.tar.gz",
            str(source),
            zip_folder_name=f"{REPOSITORY}-{metadata['commit_sha']}",
            expected_sha256=(
                accepted.get("package_sha256") if accepted and not asset else None
            ),
            verified_content_sha256=lambda digest: observed.update(sha256=digest),
        )
        if not success:
            raise CleanuparrInstallError(
                error
                or "Cannot preserve Cleanuparr's exact preferred-form source and licenses."
            )
        if not re.fullmatch(r"[a-f0-9]{64}", str(observed.get("sha256") or "")):
            raise CleanuparrInstallError("Cleanuparr source bytes were not verified.")
        license_text = (source / "LICENSE").read_text()
        if (
            "GNU GENERAL PUBLIC LICENSE" not in license_text
            or "Version 3" not in license_text
        ):
            raise CleanuparrInstallError(
                "Selected Cleanuparr source has an unqualified license."
            )
        if not asset:
            _build_source(candidate, source, metadata, client)
        if (
            not (candidate / "Cleanuparr").is_file()
            or not (candidate / "wwwroot/index.html").is_file()
        ):
            raise CleanuparrInstallError(
                "Cleanuparr package does not contain the native server and web client."
            )
        (candidate / "Cleanuparr").chmod(0o755)
        _probe_candidate(candidate)
        metadata.update(
            format=1,
            install_selector=selector,
            machine=platform.machine().lower(),
            smoke_verified=True,
            source_sha256=observed.get("sha256"),
            display_version=_display_version(metadata),
            asset_sha256=asset["digest"].removeprefix("sha256:") if asset else None,
        )
        (candidate / _MARKER).write_text(json.dumps(metadata, sort_keys=True) + "\n")
        for filename, value in (
            ("version.txt", metadata["display_version"]),
            ("install-selector.txt", selector),
            ("source-commit.txt", metadata["commit_sha"]),
        ):
            (candidate / filename).write_text(value + "\n")
        (candidate / "DUMB-NOTICES.txt").write_text(
            "Cleanuparr: GNU GPL version 3. Unmodified upstream source is retained in source/.\nOfficial repository: https://github.com/Cleanuparr/Cleanuparr\nThe native server and embedded web client run without Docker-in-Docker.\n"
        )
        normalize_candidate(candidate, service_key="cleanuparr")
        digest = payload_digest(cache, candidate, service_key="cleanuparr")
        key = None
        if install_cache_enabled():
            key = qualified_artifact_key(
                artifact_key(
                    "cleanuparr", selector, _identity(metadata), _compatibility()
                ),
                digest,
            )
            cache.store_artifact("cleanuparr", key, candidate)
            if (
                payload_digest(
                    cache,
                    cache.artifacts / "cleanuparr" / key / "files",
                    service_key="cleanuparr",
                )
                != digest
            ):
                cache.quarantine_path(
                    cache.artifacts / "cleanuparr" / key, "cleanuparr-receipt-mismatch"
                )
                cache.store_artifact("cleanuparr", key, candidate)
                if (
                    payload_digest(
                        cache,
                        cache.artifacts / "cleanuparr" / key / "files",
                        service_key="cleanuparr",
                    )
                    != digest
                ):
                    raise CleanuparrInstallError(
                        "Stored Cleanuparr artifact does not match the verified candidate."
                    )
        if (
            cleanuparr_install_selector(config) != selector
            or _identity(_read_metadata(runtime)) != original
            or _safe_runtime(config) != runtime
            or os.path.realpath(cleanuparr_paths(config)["config_dir"])
            != original_state
            or (
                observation_digest(cache, runtime, service_key="cleanuparr")
                if runtime.exists()
                else None
            )
            != original_bytes
        ):
            raise CleanuparrInstallError(
                "Cleanuparr selection or installed runtime changed during candidate preparation."
            )
        if before_activate:
            before_activate()
        if (
            cleanuparr_install_selector(config) != selector
            or _safe_runtime(config) != runtime
            or os.path.realpath(cleanuparr_paths(config)["config_dir"])
            != original_state
            or (
                observation_digest(cache, runtime, service_key="cleanuparr")
                if runtime.exists()
                else None
            )
            != original_bytes
        ):
            raise CleanuparrInstallError(
                "Cleanuparr selection/runtime changed before activation."
            )
        candidate.chmod(0o755)
        transaction.activate()
        state.write(
            "cleanuparr",
            runtime,
            selector=selector,
            identity=_identity(metadata),
            compatibility=_compatibility(),
            cache_key=key,
            artifact_manifest_sha256=digest,
            package_sha256=metadata.get("asset_sha256")
            or metadata.get("source_sha256"),
        )
    except BaseException:
        if transaction.activated:
            if not transaction.rollback():
                raise CleanuparrInstallError(
                    "Cleanuparr runtime rollback failed; preserve transaction recovery files."
                ) from None
        raise
    finally:
        if not transaction.activated:
            transaction.abandon()
    try:
        transaction.commit()
    except OSError as error:
        raise CleanuparrCleanupError(
            "Cleanuparr runtime was activated but previous-runtime cleanup needs review; preserve transaction recovery files."
        ) from error
    return {
        **metadata,
        "runtime_dir": str(runtime),
        "runtime_cache_status": "installed",
    }
