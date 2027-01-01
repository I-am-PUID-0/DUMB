"""Qualified Bazarr release + fixed-path Python closure, excluding PUID bin data."""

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
import sys
import tempfile

from utils.bazarr_paths import bazarr_data_directory
from utils.download import Downloader
from utils.prebuilt_runtime import (
    PrebuiltReleaseUnavailable,
    PrebuiltRuntimeError,
    install_prebuilt_runtime,
)
from utils.python_runtime_cache import python_compatibility, prepare_python_payload
from utils.runtime_artifacts import runtime_install_state
from utils.service_postgres import service_postgres_enabled
from utils.standalone_runtime import _identity


class BazarrRuntimeError(RuntimeError):
    """Preparation failed without changing application databases or helper data."""


def bazarr_selector(config):
    selected = (
        str(config.get("release_version") or "latest").strip()
        if config.get("release_version_enabled")
        else "latest"
    )
    if (
        not selected
        or len(selected) > 128
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+~-]*", selected)
    ):
        raise BazarrRuntimeError("The configured Bazarr release is invalid.")
    owner = str(config.get("repo_owner") or "morpheus65535")
    repository = str(config.get("repo_name") or "bazarr")
    if any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", part)
        for part in (owner, repository)
    ):
        raise BazarrRuntimeError("The configured Bazarr repository is invalid.")
    return json.dumps(
        {"release": selected, "owner": owner, "repository": repository},
        sort_keys=True,
        separators=(",", ":"),
    )


def _version(root):
    path = Path(root) / "VERSION"
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > 512
            ):
                return None
            value = handle.read(513).strip()
        return (
            value
            if re.fullmatch(r"v?[0-9]+(?:\.[0-9]+)+(?:[A-Za-z0-9.+_-]*)", value)
            else None
        )
    except (OSError, UnicodeError):
        return None


def _run(command, directory, environment, *, timeout=1200):
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command,
            cwd=str(directory),
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise BazarrRuntimeError(
                "A private Bazarr preparation command timed out."
            ) from None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        output.seek(0, os.SEEK_END)
        size = output.tell()
        output.seek(max(0, size - 16384))
        text = output.read().decode("utf-8", errors="replace")
        if code:
            raise BazarrRuntimeError(
                f"Private Bazarr preparation failed ({Path(command[0]).name}, exit {code}): {text}"
            )
        return text


def _environment(home):
    return {
        "PATH": "/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(home),
        "TMPDIR": str(home),
        "XDG_CONFIG_HOME": str(home),
        "XDG_CACHE_HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_CONFIG_FILE": "/dev/null",
        "PIP_NO_CACHE_DIR": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "NO_UPDATE": "true",
        "LANG": "C.UTF-8",
    }


class _PrivatePythonHandler:
    """Use the established Bazarr builder with closed, bounded command templates."""

    def __init__(self, candidate, home):
        self.candidate = Path(candidate)
        self.environment = _environment(home)
        self.returncode = 0
        self.stdout = self.stderr = ""

    def start_process(self, name, directory, command, *_args, **_kwargs):
        if Path(directory) != self.candidate:
            raise BazarrRuntimeError(
                "Bazarr's private builder changed its working directory."
            )
        python = str(self.candidate / "venv/bin/python")
        if name == "python_env_setup":
            selected = [sys.executable, "-m", "venv", "--copies", "venv"]
        elif name == "install_requirements":
            # The legacy helper emits a shell command. Do not interpolate an
            # operator path into that shell; use a closed argv instead.
            selected = [
                python,
                "-m",
                "pip",
                "install",
                "-r",
                str(self.candidate / "requirements.txt"),
            ]
        elif name == "python_dependency_check":
            selected = [python, "-m", "pip", "check"]
        else:
            raise BazarrRuntimeError("Unsupported private Bazarr build phase.")
        self.stdout = _run(selected, self.candidate, self.environment)
        self.returncode = 0
        return True, None

    def wait(self, _name):
        return self.returncode


def _build_candidate(candidate, runtime, config):
    from utils.setup import setup_python_environment, _patch_bazarr_postgres_job_cleanup

    required = ("bazarr.py", "VERSION", "requirements.txt", "bazarr/app/get_args.py")
    if not all(
        (candidate / name).is_file() and not (candidate / name).is_symlink()
        for name in required
    ):
        raise BazarrRuntimeError("The selected Bazarr release archive is incomplete.")
    if (candidate / "venv").exists() or (candidate / "venv").is_symlink():
        raise BazarrRuntimeError(
            "The release unexpectedly contains a Python environment."
        )
    mutable = candidate / "bin"
    if mutable.is_symlink():
        raise BazarrRuntimeError("The release has a symbolic-link helper directory.")
    if mutable.exists():
        shutil.rmtree(mutable)
    with tempfile.TemporaryDirectory(prefix="dumb-bazarr-build-") as temporary:
        handler = _PrivatePythonHandler(candidate, temporary)
        success, error = setup_python_environment(handler, "bazarr", str(candidate))
        if not success:
            raise BazarrRuntimeError(
                error or "Cannot prepare the private Bazarr environment."
            )
        if service_postgres_enabled(config):
            success, error = _patch_bazarr_postgres_job_cleanup(str(candidate))
            if not success:
                raise BazarrRuntimeError(
                    error or "The PostgreSQL integration patch is unavailable."
                )
            requirements = candidate / "postgres-requirements.txt"
            if not requirements.is_file() or requirements.is_symlink():
                raise BazarrRuntimeError(
                    "The release has no PostgreSQL driver requirements."
                )
            _run(
                [
                    str(candidate / "venv/bin/python"),
                    "-m",
                    "pip",
                    "install",
                    "-r",
                    str(requirements),
                ],
                candidate,
                handler.environment,
            )
        _run(
            [str(candidate / "venv/bin/python"), "-m", "pip", "check"],
            candidate,
            handler.environment,
        )
    prepare_python_payload(candidate, runtime, venv_name="venv")


def _probe_candidate(candidate, identity, config):
    actual = _version(candidate)
    if not actual or actual.lstrip("v") != identity["version"].lstrip("v"):
        raise BazarrRuntimeError(
            "The Bazarr release VERSION differs from its accepted target."
        )
    python = candidate / "venv/bin/python"
    if not python.is_file() or python.is_symlink():
        raise BazarrRuntimeError("The private Bazarr Python closure is incomplete.")
    with tempfile.TemporaryDirectory(prefix="dumb-bazarr-probe-") as temporary:
        environment = _environment(temporary)
        modules = "import sqlite3,lxml.etree,numpy,webrtcvad,PIL.Image"
        if service_postgres_enabled(config):
            modules += ",psycopg2"
        _run(
            [str(python), "-I", "-B", "-c", modules], candidate, environment, timeout=30
        )
        output = _run(
            [
                str(python),
                "-B",
                str(candidate / "bazarr.py"),
                "--help",
                "--config",
                temporary,
            ],
            candidate,
            environment,
            timeout=30,
        )
        if "--config" not in output or "--port" not in output:
            raise BazarrRuntimeError("The Bazarr command-line probe is incompatible.")


def install_bazarr_runtime(
    config,
    *,
    force=False,
    before_activate=None,
    downloader=None,
    install_state=None,
    cache=None,
    compatibility=None,
):
    try:
        selector = bazarr_selector(config)
        selected = json.loads(selector)
        runtime = Path(config.get("config_dir") or "/opt/bazarr")
        data = Path(bazarr_data_directory(config)).resolve()
        canonical = runtime.resolve()
        if canonical == data or canonical in data.parents or data in canonical.parents:
            raise BazarrRuntimeError(
                "Bazarr program and application data directories must be separate."
            )
        state = install_state or runtime_install_state()
        receipt = state.read("bazarr", canonical)
        # Legacy PUID-owned environments remain usable but never execute as the
        # controller or acquire new cache authority merely because they exist.
        if (
            not force
            and receipt is None
            and (runtime / "bazarr.py").is_file()
            and (runtime / "venv/bin/python").is_file()
        ):
            current = _version(runtime)
            if (
                selected["release"] in {"latest", "nightly", "prerelease"}
                or current is None
                or current.lstrip("v") == selected["release"].lstrip("v")
            ):
                return {
                    "runtime_cache_status": "reused_uncached",
                    "identity": {"version": current} if current else None,
                }
        client = downloader or Downloader()
        published = {}

        def guard():
            if (
                bazarr_selector(config) != selector
                or Path(config.get("config_dir") or "/opt/bazarr").resolve()
                != canonical
                or Path(bazarr_data_directory(config)).resolve() != data
                or service_postgres_enabled(config) != profile
            ):
                raise BazarrRuntimeError(
                    "Bazarr source, storage paths or dependency profile changed during preparation."
                )

        def resolve():
            tag = selected["release"]
            if tag in {"latest", "nightly", "prerelease"}:
                tag, error = client.get_latest_release(
                    selected["owner"],
                    selected["repository"],
                    nightly=tag == "nightly",
                    prerelease=tag == "prerelease",
                )
                if not tag:
                    raise PrebuiltReleaseUnavailable(
                        error or "Cannot resolve the Bazarr release."
                    )
            release, error = client.fetch_github_release_info(
                selected["owner"], selected["repository"], tag
            )
            if not release:
                raise PrebuiltReleaseUnavailable(
                    error or "Cannot read the Bazarr release."
                )
            assets = [
                asset
                for asset in release.get("assets", [])
                if str(asset.get("name") or "").lower() == "bazarr.zip"
            ]
            if len(assets) != 1:
                raise BazarrRuntimeError(
                    "The release has no unique official Bazarr ZIP asset."
                )
            published["sha256"] = client._github_asset_sha256(assets[0])
            return _identity(
                "bazarr",
                str(release.get("tag_name") or tag),
                platform.machine().lower(),
                assets[0].get("browser_download_url"),
                owner=selected["owner"],
                repository=selected["repository"],
                release=release,
            )

        def download(candidate, identity, expected, report):
            success, error = client.download_and_extract(
                identity["package_url"],
                str(candidate),
                expected_sha256=expected or published.get("sha256"),
                cache_read=bool(expected),
                verified_content_sha256=report,
            )
            if not success:
                raise BazarrRuntimeError(
                    error or "Cannot download the accepted Bazarr release."
                )
            _build_candidate(candidate, canonical, config)

        profile = service_postgres_enabled(config)
        compatibility = compatibility or {
            **python_compatibility(
                sys.executable, canonical, builder="bazarr-artifact-v1"
            ),
            "build_flags": "postgres" if profile else "sqlite",
            "compatibility_patch": 1,
        }
        return install_prebuilt_runtime(
            "bazarr",
            canonical,
            process_name=config.get("process_name") or "Bazarr",
            selector=selector,
            resolve=resolve,
            download=download,
            probe=lambda candidate, identity: _probe_candidate(
                candidate, identity, config
            ),
            force=force,
            before_activate=before_activate,
            configuration_guard=guard,
            install_state=state,
            cache=cache,
            compatibility=compatibility,
        )
    except (PrebuiltRuntimeError, OSError, ValueError) as error:
        raise BazarrRuntimeError(str(error)) from None


def bazarr_target_status(config, *, downloader=None):
    client = downloader or Downloader()
    selected = json.loads(bazarr_selector(config))
    tag = selected["release"]
    if tag in {"latest", "nightly", "prerelease"}:
        tag, error = client.get_latest_release(
            selected["owner"],
            selected["repository"],
            nightly=tag == "nightly",
            prerelease=tag == "prerelease",
        )
        if not tag:
            raise BazarrRuntimeError(error or "Cannot resolve the Bazarr release.")
    current = _version(config.get("config_dir") or "/opt/bazarr")
    return {
        "current_version": current,
        "available_version": tag,
        "installed": bool(current and current.lstrip("v") == str(tag).lstrip("v")),
    }
