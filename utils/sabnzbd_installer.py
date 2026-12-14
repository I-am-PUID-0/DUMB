"""Stage official SABnzbd sources and an isolated Python runtime before activation."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading

from utils.download import Downloader
from utils.sabnzbd_settings import sabnzbd_paths
from utils.transactional_install import DirectoryReleaseTransaction

SABNZBD_REPO_OWNER = "sabnzbd"
SABNZBD_REPO_NAME = "sabnzbd"
SABNZBD_INSTALL_LOCK = threading.RLock()
_MARKER = ".dumb-sabnzbd.json"
_SHA = re.compile(r"[0-9a-f]{40}")
_RELEASE = re.compile(
    r"v?(\d+\.\d+\.\d+(?:(?:RC|Beta|Alpha)\d+|-[0-9A-Za-z.-]+)?)", re.I
)
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,99}")
_SOURCE_FILES = (
    "SABnzbd.py",
    "requirements.txt",
    "sabnzbd/version.py",
    "interfaces/Glitter/templates/main.tmpl",
    "LICENSE.txt",
    "GPL2.txt",
    "GPL3.txt",
    "tools/make_mo.py",
)


class SABnzbdInstallError(RuntimeError):
    """The selected SABnzbd source could not be safely prepared or activated."""


def _valid_branch(value):
    return bool(
        value
        and len(value) <= 255
        and not value.startswith(("-", "/", "."))
        and not value.endswith(("/", "."))
        and not any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value
        )
        and not any(char in value for char in "~^:?*[\\")
        and ".." not in value
        and "@{" not in value
        and value != "@"
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
    )


def sabnzbd_install_selector(config: dict) -> str:
    for field in ("repo_owner", "repo_name"):
        if str(config.get(field) or "sabnzbd").lower() != "sabnzbd":
            raise SABnzbdInstallError(
                "SABnzbd installs use the official sabnzbd/sabnzbd repository."
            )
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise SABnzbdInstallError(
                "SABnzbd commit_sha must be a full 40-character commit SHA."
            )
        return f"commit:{commit}"
    if config.get("branch_enabled"):
        branch = str(config.get("branch") or "")
        if not _valid_branch(branch):
            raise SABnzbdInstallError(
                "SABnzbd branch must be a valid branch name, not a revision expression."
            )
        return f"branch:{branch}"
    selector = (
        str(config.get("release_version") or "").strip()
        if config.get("release_version_enabled")
        else "latest"
    )
    if selector.lower() == "latest":
        return "latest"
    if not _RELEASE.fullmatch(selector):
        raise SABnzbdInstallError(
            "SABnzbd release_version must be latest or a published release tag such as 5.1.3."
        )
    return selector


def _parse_version(text):
    try:
        module = ast.parse(text)
        for node in module.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "__version__"
                for target in node.targets
            ):
                value = ast.literal_eval(node.value)
                return (
                    value
                    if isinstance(value, str) and _VERSION.fullmatch(value)
                    else ""
                )
    except (ValueError, SyntaxError, TypeError):
        pass
    return ""


def read_sabnzbd_version(runtime: str | Path) -> str:
    path = Path(runtime) / "sabnzbd/version.py"
    try:
        if path.is_symlink() or path.stat().st_size > 65536:
            return ""
        return _parse_version(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return ""


def _metadata(root):
    path = Path(root) / _MARKER
    try:
        if path.is_symlink() or path.stat().st_size > 65536:
            return {}
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _valid_metadata(value):
    if not (
        _SHA.fullmatch(str(value.get("commit_sha") or ""))
        and _VERSION.fullmatch(str(value.get("version") or ""))
        and re.fullmatch(r"3\.\d+", str(value.get("python_version") or ""))
    ):
        return False
    kind = value.get("source_kind")
    selector = str(value.get("install_selector") or "")
    if kind == "commit":
        return (
            not value.get("branch")
            and not value.get("release_tag")
            and selector == f"commit:{value['commit_sha']}"
        )
    if kind == "branch":
        branch = str(value.get("branch") or "")
        return (
            _valid_branch(branch)
            and not value.get("release_tag")
            and selector == f"branch:{branch}"
        )
    tag = _RELEASE.fullmatch(str(value.get("release_tag") or ""))
    selected = _RELEASE.fullmatch(selector)
    return bool(
        kind == "release"
        and tag
        and tag.group(1) == value["version"]
        and (
            selector == "latest" or (selected and selected.group(1) == value["version"])
        )
    )


def sabnzbd_runtime_owned(runtime: str | Path) -> bool:
    root = Path(runtime)
    try:
        for path, directory in ((root, True), (root / _MARKER, False)):
            info = path.lstat()
            if (
                not (
                    stat.S_ISDIR(info.st_mode)
                    if directory
                    else stat.S_ISREG(info.st_mode)
                )
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o022
            ):
                return False
        return _valid_metadata(_metadata(root))
    except OSError:
        return False


def sabnzbd_runtime_ready(runtime: str | Path) -> bool:
    root = Path(runtime)
    return bool(
        sabnzbd_runtime_owned(root)
        and _metadata(root).get("python_version")
        == f"{sys.version_info.major}.{sys.version_info.minor}"
        and read_sabnzbd_version(root) == _metadata(root).get("version")
        and all(
            (root / path).is_file() and not (root / path).is_symlink()
            for path in _SOURCE_FILES
        )
        and (root / ".venv/pyvenv.cfg").is_file()
        and os.access(root / ".venv/bin/python", os.X_OK)
    )


def sabnzbd_runtime_matches_selection(runtime: str | Path, selector: str) -> bool:
    if not sabnzbd_runtime_ready(runtime):
        return False
    metadata = _metadata(runtime)
    if selector.startswith(("commit:", "branch:")):
        return metadata.get("install_selector") == selector
    if metadata.get("source_kind") != "release":
        return False
    version = _RELEASE.fullmatch(selector)
    return selector == "latest" or bool(
        version and version.group(1) == metadata["version"]
    )


def _display_version(metadata):
    kind = metadata.get("source_kind")
    if kind == "commit":
        return "commit-" + metadata["commit_sha"][:12]
    if kind == "branch":
        return metadata["branch"] + "-" + metadata["commit_sha"][:12]
    return metadata.get("version", "")


def _source_version(client, commit):
    url = f"https://api.github.com/repos/sabnzbd/sabnzbd/contents/sabnzbd/version.py?ref={commit}"
    headers = {**client.get_headers(), "Accept": "application/vnd.github.raw+json"}
    response = client.fetch_with_retries(url, headers)
    version = (
        _parse_version(response.text)
        if response is not None and response.status_code == 200
        else ""
    )
    if not version:
        raise SABnzbdInstallError(
            "Cannot read SABnzbd's version at the selected source commit."
        )
    return version


def _resolve_target(client, selector):
    if selector.startswith("commit:"):
        kind, branch, tag = "commit", "", ""
        ref = selector.removeprefix("commit:")
    elif selector.startswith("branch:"):
        kind, branch, tag = "branch", selector.removeprefix("branch:"), ""
        ref = f"refs/heads/{branch}"
    else:
        kind, branch, tag = "release", "", selector
        if selector == "latest":
            tag, error = client.get_latest_release("sabnzbd", "sabnzbd", nightly=False)
            if not tag:
                raise SABnzbdInstallError(
                    error or "Cannot resolve the latest SABnzbd release."
                )
        if not _RELEASE.fullmatch(str(tag or "")):
            raise SABnzbdInstallError("SABnzbd returned an invalid release tag.")
        release, error = client.fetch_github_release_info("sabnzbd", "sabnzbd", tag)
        if (
            not release
            or release.get("draft")
            or release.get("tag_name") != tag
            or (selector == "latest" and release.get("prerelease"))
        ):
            raise SABnzbdInstallError(
                error or "The selected SABnzbd release is not published."
            )
        ref = f"refs/tags/{tag}"
    commit, error = client.get_ref_commit_sha("sabnzbd", "sabnzbd", ref)
    if not _SHA.fullmatch(str(commit or "")) or (kind == "commit" and commit != ref):
        raise SABnzbdInstallError(
            error or "Cannot resolve the selected SABnzbd source commit."
        )
    version = _source_version(client, commit)
    if kind == "release" and _RELEASE.fullmatch(tag).group(1) != version:
        raise SABnzbdInstallError(
            "SABnzbd source version does not match its published release tag."
        )
    return {
        "source_kind": kind,
        "branch": branch,
        "release_tag": tag,
        "version": version,
        "commit_sha": commit,
    }


def sabnzbd_target_status(
    config: dict, *, downloader: Downloader | None = None
) -> dict:
    selector = sabnzbd_install_selector(config)
    runtime = sabnzbd_paths(config)["runtime_dir"]
    target = _resolve_target(downloader or Downloader(), selector)
    ready = sabnzbd_runtime_ready(runtime)
    current = _metadata(runtime) if ready else {}
    return {
        **target,
        "selector": selector,
        "current_source_kind": current.get("source_kind", ""),
        "current_version": _display_version(current),
        "available_version": _display_version(target),
        "current_package_version": current.get("version", ""),
        "available_package_version": target["version"],
        "current_commit_sha": current.get("commit_sha", ""),
        "installed": bool(
            ready
            and sabnzbd_runtime_matches_selection(runtime, selector)
            and current.get("commit_sha") == target["commit_sha"]
        ),
    }


def validate_sabnzbd_dependencies():
    """Missing unpack/repair essentials must fail before replacing a runtime."""
    for name in ("par2", "unrar"):
        if not shutil.which(name):
            raise SABnzbdInstallError(
                f"SABnzbd requires {name}; update or rebuild the DUMB image/native installation."
            )


def _safe_runtime(config):
    runtime = Path(sabnzbd_paths(config)["runtime_dir"])
    if runtime.is_symlink():
        raise SABnzbdInstallError("SABnzbd runtime_dir cannot be a symbolic link.")
    runtime = runtime.resolve()
    if runtime.exists():
        info = runtime.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise SABnzbdInstallError(
                "SABnzbd runtime must be a controller-owned directory without group/other write permission."
            )
        if any(runtime.iterdir()) and not sabnzbd_runtime_owned(runtime):
            raise SABnzbdInstallError(
                "SABnzbd runtime_dir contains unrecognized data; existing contents will not be replaced."
            )
    runtime.parent.mkdir(parents=True, exist_ok=True)
    for parent in (runtime.parent, *runtime.parent.parents):
        info = parent.stat()
        system_tmp = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in {0, os.geteuid()} or (
            info.st_mode & 0o022 and not system_tmp
        ):
            raise SABnzbdInstallError(
                "SABnzbd runtime requires controller-owned parents without group/other write permission."
            )
    return runtime


def _run(command, root, env, *, timeout=1200):
    """Bound build commands and always reap their private process group."""
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command,
            cwd=str(root),
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=timeout)
            if code:
                raise SABnzbdInstallError(
                    f"SABnzbd build command {Path(command[0]).name} failed (exit {code})."
                )
        except subprocess.TimeoutExpired as error:
            raise SABnzbdInstallError("SABnzbd build command timed out.") from error
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def _build_candidate(root, env, expected_version):
    if read_sabnzbd_version(root) != expected_version or not all(
        (root / path).is_file() and not (root / path).is_symlink()
        for path in _SOURCE_FILES
    ):
        raise SABnzbdInstallError(
            "SABnzbd selected source archive is incomplete or has an unexpected version."
        )
    if (root / ".venv").exists() or (root / ".venv").is_symlink():
        raise SABnzbdInstallError(
            "SABnzbd source archive unexpectedly contains a virtual environment."
        )
    _run([sys.executable, "-m", "venv", "--copies", str(root / ".venv")], root, env)
    python = str(root / ".venv/bin/python")
    _run(
        [
            python,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "-r",
            "requirements.txt",
        ],
        root,
        env,
    )
    _run([python, "tools/make_mo.py"], root, env, timeout=120)
    _run([python, "-OO", "SABnzbd.py", "--version"], root, env, timeout=60)
    validation = (
        "import importlib.metadata; import sabnzbd.constants as c; "
        "assert importlib.metadata.version('sabctools') == c.SABCTOOLS_VERSION_REQUIRED"
    )
    _run([python, "-c", validation], root, env, timeout=60)


def install_sabnzbd_runtime(
    config: dict,
    *,
    before_activate=None,
    force: bool = False,
    downloader: Downloader | None = None,
    install_state=None,
    cache=None,
    compatibility=None,
) -> dict:
    from utils.sabnzbd_cache import install_cached_sabnzbd

    with SABNZBD_INSTALL_LOCK:
        return install_cached_sabnzbd(
            config,
            before_activate=before_activate,
            force=force,
            downloader=downloader,
            install_state=install_state,
            cache=cache,
            compatibility=compatibility,
        )


def _install(
    config,
    before_activate,
    force,
    downloader,
    *,
    target_override=None,
    download_options=None,
    qualify_candidate=None,
    after_activate=None,
):
    selector = sabnzbd_install_selector(config)
    runtime = _safe_runtime(config)
    validate_sabnzbd_dependencies()
    if not force and sabnzbd_runtime_matches_selection(runtime, selector):
        metadata = _metadata(runtime)
        return {
            **metadata,
            "display_version": _display_version(metadata),
            "runtime_dir": str(runtime),
        }
    client = downloader or Downloader()
    target = target_override or _resolve_target(client, selector)
    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "SABnzbd"
    )
    candidate = Path(transaction.prepare())
    try:
        candidate.chmod(0o700)
        transaction.mark_building()
        url = (
            f"https://github.com/sabnzbd/sabnzbd/archive/{target['commit_sha']}.tar.gz"
        )
        success, error = client.download_and_extract(
            url,
            str(candidate),
            zip_folder_name=f"sabnzbd-{target['commit_sha']}",
            **(download_options or {}),
        )
        if not success:
            raise SABnzbdInstallError(
                error or "Cannot download the selected SABnzbd source."
            )
        with tempfile.TemporaryDirectory(prefix="dumb-sab-build-") as scratch:
            env = os.environ.copy()
            env.update(
                {
                    "HOME": scratch,
                    "PYTHONPYCACHEPREFIX": str(Path(scratch) / "pycache"),
                    "PIP_NO_CACHE_DIR": "1",
                }
            )
            _build_candidate(candidate, env, target["version"])
        metadata = {
            **target,
            "install_selector": selector,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        }
        metadata["display_version"] = _display_version(metadata)
        (candidate / _MARKER).write_text(json.dumps(metadata), encoding="utf-8")
        (candidate / _MARKER).chmod(0o644)
        for name, value in (
            ("version.txt", metadata["display_version"]),
            ("install-selector.txt", selector),
            ("source-commit.txt", target["commit_sha"]),
        ):
            (candidate / name).write_text(value + "\n", encoding="utf-8")
        if qualify_candidate is not None:
            qualify_candidate(candidate, metadata)
        if not sabnzbd_runtime_ready(candidate):
            raise SABnzbdInstallError(
                "SABnzbd candidate runtime failed readiness validation."
            )
        candidate.chmod(0o755)
        if before_activate is not None:
            before_activate()
        if _safe_runtime(config) != runtime:
            raise SABnzbdInstallError(
                "SABnzbd runtime configuration changed during installation."
            )
        transaction.activate()
        if after_activate is not None:
            after_activate(metadata)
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
        raise SABnzbdInstallError(
            "SABnzbd runtime activated but previous-runtime cleanup failed; preserve transaction recovery files."
        ) from error
    return {**metadata, "runtime_dir": str(runtime)}
