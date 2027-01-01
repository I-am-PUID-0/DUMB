"""Sealed Phalanx/Riven frontend programs; persistent/private inputs stay separate."""

from __future__ import annotations

import base64
import hashlib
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
import threading
import time
import tomllib
from urllib.parse import quote

from utils.major_updates import (
    check_major_update,
    hold_automatic_major,
    retain_installed_major,
    reviewed_release,
)
from utils.download import Downloader
from utils.install_cache import InstallCache, install_cache_enabled, install_cache_root
from utils.resource_limits import available_memory_bytes
from utils.runtime_artifacts import (
    _checked_root,
    artifact_key,
    canonical_digest,
    normalize_candidate,
    payload_digest,
    qualified_artifact_key,
    runtime_install_state,
    validate_program_boundary,
    is_protected_riven_python_link,
)
from utils.transactional_install import DirectoryReleaseTransaction
from utils.python_runtime_cache import python_compatibility, prepare_python_payload

SERVICES = {
    "phalanx_db": ("godver3", "phalanx_db_hyperswarm", "/phalanx_db"),
    "riven_frontend": ("rivenmedia", "riven-frontend", "/riven/frontend"),
    "riven_backend": ("rivenmedia", "riven", "/riven/backend"),
}
MARKER = ".dumb-node-program.json"
_SHA = re.compile(r"[a-f0-9]{40}")
_VERSION = re.compile(r"v?\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}")
_LOCKS = {key: threading.RLock() for key in SERVICES}
_PHALANX_STATE = {"data", "db_data", "p2p-db-storage", "logs", "autobase_storage_v4"}
_COMMON_STATE = {"data", "logs", "config"}
_DISPOSABLE = {".git", ".svelte-kit", ".npmrc", ".yarnrc", "node-compile-cache"}
_MAX_FILES = 250000
_MAX_BYTES = 8 * 1024**3


class NodeProgramError(RuntimeError):
    def __init__(self, message, *, build_output=""):
        super().__init__(message)
        # Private test/operator diagnostics; never included in the public message.
        self.build_output = build_output


class _ReleaseUnavailable(NodeProgramError):
    """Remote release metadata is unavailable, not invalid."""


def _stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _json(path):
    path = Path(path)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 1024 * 1024
    ):
        raise NodeProgramError("Node program metadata is unsafe or oversized.")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if _stamp(os.fstat(handle.fileno())) != _stamp(info):
            raise NodeProgramError("Node metadata changed while opening.")
        raw = handle.read(1024 * 1024 + 1)
        if _stamp(os.fstat(handle.fileno())) != _stamp(info) or _stamp(
            path.lstat()
        ) != _stamp(info):
            raise NodeProgramError("Node metadata changed while reading.")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise NodeProgramError("Node program metadata must be an object.")
    return value


def _private_name(name):
    return name == ".env" or name.startswith(".env.")


def _bytecode(name):
    return name == "__pycache__" or name.endswith((".pyc", ".pyo"))


def _state_name(service, name):
    return name in (
        _PHALANX_STATE if service == "phalanx_db" else _COMMON_STATE
    ) or _private_name(name)


def _database_name(name):
    return bool(
        re.search(r"\.(?:db|sqlite|sqlite3)(?:-(?:wal|shm|journal))?$", name, re.I)
    )


def _package(service, root):
    if service != "riven_backend":
        return _json(root / "package.json")
    path = root / "pyproject.toml"
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 1024 * 1024
    ):
        raise NodeProgramError("Python source metadata is unsafe.")
    value = tomllib.loads(path.read_text(encoding="utf-8"))
    return value.get("project") or (value.get("tool") or {}).get("poetry") or {}


def _safe_root(service, config, *, strict=True):
    if service not in SERVICES:
        raise NodeProgramError("Unsupported Node program service.")
    value = config.get("config_dir") or SERVICES[service][2]
    root = Path(value)
    if not root.is_absolute() or ".." in root.parts or strict and root.is_symlink():
        raise NodeProgramError("Node program directory must be a direct absolute path.")
    root = root.resolve()
    if root in {
        Path("/"),
        Path("/config"),
        Path("/data"),
        Path("/riven"),
        Path("/opt"),
        Path("/usr"),
    }:
        raise NodeProgramError("Node program directory selects a broad protected root.")
    for parent in (root.parent, *root.parent.parents) if strict else ():
        if not parent.exists():
            continue
        info = parent.stat()
        sticky = info.st_uid == 0 and bool(info.st_mode & 0o1000)
        if info.st_uid not in {0, os.geteuid()} or (
            info.st_mode & 0o022 and not sticky
        ):
            raise NodeProgramError(
                "Node program parents must be controller-owned without shared writes."
            )
    if root.exists() and not root.is_dir():
        raise NodeProgramError("Node program directory changed its type.")
    if strict:
        root.parent.mkdir(parents=True, exist_ok=True)
    return root


def node_program_selector(service, config):
    owner = str(config.get("repo_owner") or SERVICES[service][0])
    repo = str(config.get("repo_name") or SERVICES[service][1])
    if not all(_REPOSITORY.fullmatch(value) for value in (owner, repo)):
        raise NodeProgramError("Node program repository identity is invalid.")
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise NodeProgramError("Choose a full Node program source commit.")
        kind, ref = "commit", commit
    elif config.get("branch_enabled"):
        kind, ref = "branch", str(config.get("branch") or "main").strip()
        if (
            not ref
            or len(ref) > 255
            or ref.startswith(("-", "/", "."))
            or ".." in ref
            or any(c.isspace() or c in "~^:?*[\\" for c in ref)
        ):
            raise NodeProgramError("Node program branch is invalid.")
    else:
        kind = "release"
        ref = (
            str(config.get("release_version") or "latest").strip()
            if config.get("release_version_enabled")
            else "latest"
        )
        if ref != "latest" and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.+~-]{0,127}", ref
        ):
            raise NodeProgramError("Node program release selector is invalid.")
    return f"github:{owner}/{repo}@{kind}:{ref}"


def _selection_parts(selector):
    match = re.fullmatch(
        r"github:([^/]+)/([^@]+)@(commit|branch|release):(.+)", selector
    )
    if not match:
        raise NodeProgramError("Node program source selection is invalid.")
    return match.groups()


def _resolve(service, client, selector):
    owner, repo, kind, ref = _selection_parts(selector)
    tag = ""
    if kind == "release":
        tag = ref
        if tag == "latest":
            tag, error = client.get_latest_release(owner, repo)
            if not tag:
                raise _ReleaseUnavailable(
                    error or "Cannot resolve the selected Node release."
                )
        release, error = client.fetch_github_release_info(owner, repo, tag)
        if release is None:
            raise _ReleaseUnavailable(
                error or "Cannot look up the selected Node release."
            )
        if (
            not release
            or release.get("tag_name") != tag
            or release.get("draft")
            or (ref == "latest" and release.get("prerelease"))
        ):
            raise NodeProgramError(
                error or "The selected Node release is not published."
            )
        ref = tag
    commit = ref if kind == "commit" else client.get_ref_commit_sha(owner, repo, ref)[0]
    if kind == "release" and commit is None:
        raise _ReleaseUnavailable("Cannot resolve the selected Node release commit.")
    if not isinstance(commit, str) or not _SHA.fullmatch(commit):
        raise NodeProgramError(
            "The Node source does not resolve to one immutable commit."
        )
    manifest = "pyproject.toml" if service == "riven_backend" else "package.json"
    response = client.fetch_with_retries(
        f"https://api.github.com/repos/{owner}/{repo}/contents/{manifest}?ref={quote(commit, safe='')}",
        client.get_headers(),
    )
    if kind == "release" and response is None:
        raise _ReleaseUnavailable("Cannot retrieve the selected Node release manifest.")
    try:
        value = response.json()
        encoded = value.get("content", "")
        if not isinstance(encoded, str) or len(encoded) > 2 * 1024 * 1024:
            raise ValueError()
        raw = base64.b64decode(encoded)
        if service == "riven_backend":
            document = tomllib.loads(raw.decode("utf-8"))
            package = (
                document.get("project")
                or (document.get("tool") or {}).get("poetry")
                or {}
            )
        else:
            package = json.loads(raw)
        package_version = package.get("version")
        if not isinstance(package_version, str) or not _VERSION.fullmatch(
            package_version
        ):
            raise ValueError()
    except (AttributeError, ValueError, TypeError, RecursionError):
        raise NodeProgramError(
            "The selected Node source has no verified package version."
        ) from None
    return {
        "source_kind": kind,
        "branch": ref if kind == "branch" else "",
        "release_tag": tag,
        "commit_sha": commit,
        "version": tag.removeprefix("v") if tag else package_version,
        "repo_owner": owner,
        "repo_name": repo,
    }, package_version


def _stop(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
    # Build tools can leave helpers after their immediate parent exits.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        live = False
        for path in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = path.read_text().rsplit(") ", 1)[1].split()
                if int(fields[2]) == process.pid and fields[0] not in {"Z", "X"}:
                    live = True
                    break
            except (OSError, ValueError, IndexError):
                continue
        if not live:
            return
        time.sleep(0.02)
    raise NodeProgramError("Node build helper termination could not be confirmed.")


def _run(command, root, env, *, timeout=1200):
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command,
            cwd=root,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            if process.wait(timeout=timeout):
                output.seek(0, os.SEEK_END)
                output.seek(max(0, output.tell() - 16384))
                raise NodeProgramError(
                    "Program preparation command failed; the existing program was retained.",
                    build_output=output.read().decode("utf-8", errors="replace"),
                )
            output.seek(0, os.SEEK_END)
            output.seek(max(0, output.tell() - 65536))
            return output.read().decode("utf-8", errors="replace")
        finally:
            _stop(process)


def node_program_compatibility():
    result = subprocess.run(
        [
            "node",
            "-p",
            "JSON.stringify({version:process.version,abi:process.versions.modules,napi:process.versions.napi})",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    node = json.loads(result.stdout)
    if not isinstance(node, dict) or not re.fullmatch(
        r"v24\.\d+\.\d+", str(node.get("version") or "")
    ):
        raise NodeProgramError("An identified Node.js 24 runtime is required.")
    userspace = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        key, _, value = line.partition("=")
        if key in {"ID", "VERSION_ID"}:
            userspace[key] = value.strip('"')
    libc = ":".join(platform.libc_ver())
    npm = subprocess.run(
        ["npm", "--version"], capture_output=True, text=True, timeout=15, check=True
    ).stdout.strip()
    pnpm = subprocess.run(
        ["pnpm", "--version"], capture_output=True, text=True, timeout=15, check=True
    ).stdout.strip()
    return {
        "system": platform.system(),
        "machine": platform.machine().lower(),
        "libc": libc,
        "node_major": 24,
        "node_abi": str(node.get("abi") or ""),
        "napi": str(node.get("napi") or ""),
        "npm_version": npm,
        "pnpm_version": pnpm,
        "builder": "node-program-projection-v1",
        "abi": canonical_digest({"userspace": userspace, "libc": libc, "node": node}),
        "build_flags": "clean-env;authored-lock;hoisted-copy;private-state-excluded",
    }


def _python(config):
    branch = bool(
        config.get("branch_enabled") or str(config.get("commit_sha") or "").strip()
    )
    interpreter = shutil.which("python3.13" if branch else "python3.11")
    if not interpreter:
        raise NodeProgramError(
            "Riven requires its selected image Python (3.13 for source branches/commits, 3.11 for release setup). Update the image/native prerequisites before rebuilding."
        )
    return interpreter


def program_compatibility(service, config, runtime):
    if service == "riven_backend":
        profile = python_compatibility(
            _python(config), runtime, builder="riven-python-program-v1"
        )
    else:
        profile = node_program_compatibility()
    recipes = [Path(__file__), Path(__file__).with_name("runtime_artifacts.py")]
    if service == "riven_backend":
        recipes.extend(
            [
                Path(__file__).with_name("setup.py"),
                Path(__file__).with_name("python_runtime_cache.py"),
            ]
        )
    profile["runtime_path"] = str(runtime)
    profile["build_flags"] = canonical_digest(
        {
            "recipe": profile.get("build_flags", ""),
            "files": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in recipes
            },
        }
    )
    return profile


class _PrivateBuildHandler:
    def __init__(self, base_env):
        self.base_env = base_env
        self.stdout = self.stderr = ""
        self.returncode = 0
        self.build_output = ""

    def start_process(self, name, config_dir, command, *args, env=None, **kwargs):
        allowed = {
            "PATH",
            "VIRTUAL_ENV",
            "PIP_CACHE_DIR",
            "POETRY_CACHE_DIR",
            "POETRY_CONFIG_DIR",
            "POETRY_VIRTUALENVS_PATH",
            "POETRY_VIRTUALENVS_CREATE",
            "PYTHONPYCACHEPREFIX",
            "PYTHON_KEYRING_BACKEND",
            "POETRY_KEYRING_ENABLED",
        }
        selected = {
            **self.base_env,
            **{key: value for key, value in (env or {}).items() if key in allowed},
        }
        if command[:2] == ["/bin/bash", "-c"]:
            root = Path(config_dir)
            requirements = root / "requirements.txt"
            expected = f"{root / 'venv/bin/pip'} install -r {requirements}"
            if len(command) != 3 or command[2] != expected:
                return False, "An unsupported shell build command was refused."
            command = [
                str(root / "venv/bin/python"),
                "-m",
                "pip",
                "install",
                "-r",
                str(requirements),
            ]
        try:
            self.stdout = _run(command, Path(config_dir), selected)
            self.stderr, self.returncode = "", 0
            return True, None
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self.build_output = getattr(error, "build_output", "")
            self.stdout, self.stderr, self.returncode = (
                "",
                "A private build command failed; input values are omitted.",
                1,
            )
            return False, self.stderr

    def wait(self, _name):
        return None


def _build_python(root, env):
    from utils.setup import setup_python_environment

    handler = _PrivateBuildHandler(env)
    success, _error = setup_python_environment(handler, "riven_backend", str(root))
    if not success:
        raise NodeProgramError(
            "Riven's selected Python environment could not be prepared; the previous program and private inputs were retained.",
            build_output=handler.build_output,
        )


def _private_env(home):
    """A disposable home and allowlisted process settings, without build caches."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "CI": "true",
    }
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def _node_build_env(cache, home):
    cache.ensure()
    path = cache.root
    for name in ("dependencies", "node-program"):
        path = path / name
        if path.is_symlink():
            raise NodeProgramError("A Node dependency-cache path is redirected.")
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise NodeProgramError("Node dependency-cache ownership is unsafe.")
    memory = available_memory_bytes()
    heap = min(4096, max(512, memory // (2 * 1024**2))) if memory else 2048
    return {
        **_private_env(home),
        "NODE_ENV": "development",
        "NODE_OPTIONS": f"--max-old-space-size={heap}",
        "npm_config_cache": str(path / "npm"),
    }


def _entry(service, root):
    if service == "riven_backend":
        path = root / "src/main.py"
        if path.is_file() and not path.is_symlink():
            return "src/main.py"
    elif service == "riven_frontend":
        for path in ("build/index.js", "build"):
            target = root / path
            if target.is_file() and not target.is_symlink():
                return path
    else:
        matches = [
            path
            for path in root.glob("phalanx_db_rest_v*.js")
            if re.fullmatch(r"phalanx_db_rest_v\d+\.js", path.name)
            and path.is_file()
            and not path.is_symlink()
        ]
        if matches:
            return max(
                matches, key=lambda p: int(re.search(r"_v(\d+)", p.name).group(1))
            ).name
        if (root / "phalanx_db_rest.js").is_file() and not (
            root / "phalanx_db_rest.js"
        ).is_symlink():
            return "phalanx_db_rest.js"
    raise NodeProgramError("The Node program entrypoint is missing or unsafe.")


def _strip_fresh_state(service, root):
    validate_program_boundary(root, service_key=service)
    for path in list(root.iterdir()):
        if (
            _state_name(service, path.name)
            or path.name in _DISPOSABLE
            or _database_name(path.name)
        ):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()


def _build(service, root, env):
    if service == "riven_backend":
        _build_python(root, env)
        return
    package = _json(root / "package.json")
    if (root / "pnpm-lock.yaml").is_file():
        command = [
            "pnpm",
            "--config.manage-package-manager-versions=true",
            "install",
            "--frozen-lockfile",
            "--config.node-linker=hoisted",
            "--package-import-method=copy",
        ]
        _run(command, root, env)
        if service == "phalanx_db" and _phalanx_uses_corestore(package):
            _pin_phalanx_storage_compatibility(root, env, "pnpm")
            _patch_phalanx_corestore_storage_api(root)
        if (package.get("scripts") or {}).get("build"):
            _run(
                [
                    "pnpm",
                    "--config.manage-package-manager-versions=true",
                    "run",
                    "build",
                ],
                root,
                env,
            )
    elif (root / "package-lock.json").is_file():
        _run(["npm", "ci", "--include=dev", "--no-audit", "--no-fund"], root, env)
        if service == "phalanx_db" and _phalanx_uses_corestore(package):
            _pin_phalanx_storage_compatibility(root, env, "npm")
            _patch_phalanx_corestore_storage_api(root)
        if (package.get("scripts") or {}).get("build"):
            _run(["npm", "run", "build"], root, env)
    else:
        raise NodeProgramError(
            "A committed npm or pnpm lockfile is required for reusable Node programs."
        )
    _entry(service, root)


def _phalanx_uses_corestore(package):
    """Return whether authored runtime dependencies select Corestore."""
    return any(
        isinstance(package.get(section), dict) and "corestore" in package[section]
        for section in ("dependencies", "optionalDependencies")
    )


def _pin_phalanx_storage_compatibility(root, env, package_manager):
    """Pin and validate the Hypercore storage format used by Phalanx."""
    root = Path(root)
    if package_manager == "npm":
        command = [
            "npm",
            "install",
            "--save-exact",
            "--no-audit",
            "--no-fund",
            "hypercore@11.42.1",
            "hypercore-storage@3.3.2",
        ]
    elif package_manager == "pnpm":
        command = [
            "pnpm",
            "--config.manage-package-manager-versions=true",
            "add",
            "--save-exact",
            "hypercore@11.42.1",
            "hypercore-storage@3.3.2",
        ]
    else:
        raise NodeProgramError("Phalanx storage format compatibility is unavailable.")

    _run(command, root, env)

    try:
        package = _json(root / "package.json")
        dependencies = package.get("dependencies") or {}
        if (
            dependencies.get("hypercore") != "11.42.1"
            or dependencies.get("hypercore-storage") != "3.3.2"
        ):
            raise NodeProgramError(
                "Phalanx storage format compatibility is unavailable."
            )

        hypercore_package = root / "node_modules/hypercore/package.json"
        hypercore_metadata = _json(hypercore_package)
        if hypercore_metadata.get("version") != "11.42.1":
            raise NodeProgramError(
                "Phalanx storage format compatibility is unavailable."
            )
        hypercore_root = hypercore_package.parent
        nested_storage = hypercore_root / "node_modules/hypercore-storage/package.json"
        storage_package = (
            nested_storage
            if nested_storage.exists()
            else root / "node_modules/hypercore-storage/package.json"
        )
        storage_metadata = _json(storage_package)
        if storage_metadata.get("version") != "3.3.2":
            raise NodeProgramError(
                "Phalanx storage format compatibility is unavailable."
            )

        storage_source = storage_package.parent / "index.js"
        info = storage_source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
            raise NodeProgramError(
                "Phalanx storage format compatibility is unavailable."
            )
        source = storage_source.read_text(encoding="utf-8")
        if not re.search(r"\bconst\s+VERSION\s*=\s*2\b", source):
            raise NodeProgramError(
                "Phalanx storage format compatibility is unavailable."
            )
    except (OSError, ValueError, TypeError) as error:
        raise NodeProgramError(
            "Phalanx storage format compatibility is unavailable."
        ) from error


def _patch_phalanx_corestore_storage_api(root):
    """Adapt Phalanx's locked Corestore to the Hypercore 11 storage API."""
    path = Path(root) / "node_modules/corestore/index.js"
    try:
        info = path.lstat()
    except FileNotFoundError:
        # Some locked Phalanx revisions do not depend on Corestore. The
        # compatibility patch is only relevant when the installed artifact
        # actually contains the package entry point.
        return False
    except OSError as error:
        raise NodeProgramError("Phalanx Corestore source is unavailable.") from error
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
        raise NodeProgramError("Phalanx Corestore source is unsafe or oversized.")
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as error:
        raise NodeProgramError("Phalanx Corestore source is unavailable.") from error

    legacy_call = "this.storage.has("
    current_call = "this.storage.hasCore("
    if legacy_call not in source:
        if current_call in source:
            return False
        raise NodeProgramError("Phalanx Corestore has an unsupported storage API.")

    patched = source.replace(legacy_call, current_call)
    path.write_text(patched, encoding="utf-8")
    return True


def _project(service, source, destination, *, fresh=False):
    """Materialize only contained program links; never follow a state alias."""
    source = _checked_root(source, service)
    count = total = 0
    linked = {}
    if fresh:
        # Vite/SvelteKit hard-link generated assets between private build
        # directories. Materialize those links, but never accept a link to an
        # inode whose other names live outside this qualified private build.
        for directory, _directories, files in os.walk(source, followlinks=False):
            for name in files:
                info = Path(directory, name).lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                    identity = (info.st_dev, info.st_ino)
                    linked[identity] = linked.get(identity, 0) + 1

    def walk(current, target, relative, ancestors):
        nonlocal count, total
        actual = current.resolve(strict=True)
        protected_python_link = (
            service == "riven_backend"
            and is_protected_riven_python_link(source, current)
        )
        if (
            actual != source
            and source not in actual.parents
            and not protected_python_link
        ):
            raise NodeProgramError("A program link points outside its source tree.")
        info = actual.lstat()
        if info.st_uid != os.geteuid() or (not fresh and info.st_mode & 0o022):
            raise NodeProgramError("A program payload is not controller-owned.")
        count += 1
        if count > _MAX_FILES:
            raise NodeProgramError("Node program projection exceeds its entry budget.")
        if current.is_symlink() and actual.is_file():
            if protected_python_link:
                target.symlink_to(os.readlink(current))
            else:
                counterpart = destination / actual.relative_to(source)
                target.symlink_to(os.path.relpath(counterpart, target.parent))
        elif actual.is_dir():
            identity = (info.st_dev, info.st_ino)
            if identity in ancestors:
                raise NodeProgramError("A program link forms a directory cycle.")
            target.mkdir(mode=0o700)
            for child in sorted(actual.iterdir()):
                rel = relative / child.name
                if (
                    (
                        len(rel.parts) == 1
                        and (
                            _state_name(service, child.name)
                            or child.name in _DISPOSABLE
                        )
                    )
                    or _private_name(child.name)
                    or _bytecode(child.name)
                ):
                    continue
                if len(rel.parts) == 1 and _database_name(child.name):
                    raise NodeProgramError(
                        "A database cannot be included in a Node program payload."
                    )
                walk(child, target / child.name, rel, ancestors | {identity})
        elif (
            actual.is_file()
            and not actual.is_symlink()
            and (
                info.st_nlink == 1
                or fresh
                and linked.get((info.st_dev, info.st_ino)) == info.st_nlink
            )
        ):
            total += info.st_size
            if total > _MAX_BYTES:
                raise NodeProgramError(
                    "Node program projection exceeds its size budget."
                )
            shutil.copy2(actual, target)
            if _stamp(actual.lstat()) != _stamp(info):
                raise NodeProgramError(
                    "Node program changed while sealing its payload."
                )
        else:
            raise NodeProgramError(
                f"Node program file/link metadata is unsupported: {relative} (links={info.st_nlink})."
            )

    walk(source, destination, Path(), set())
    normalize_candidate(destination, service_key=service)


def _pure(service, root):
    validate_program_boundary(root, service_key=service)
    if any(
        _state_name(service, path.name)
        or path.name in _DISPOSABLE
        or _database_name(path.name)
        for path in root.iterdir()
    ):
        raise NodeProgramError(
            "A cached program contains private, disposable or application-state paths."
        )
    if any(_private_name(path.name) for path in root.rglob("*")):
        raise NodeProgramError("A cached program contains private environment input.")


def _link_target(path):
    target = path.resolve(strict=False)
    try:
        info = target.stat()
    except FileNotFoundError:
        return None
    descriptor = os.open(target, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as handle:
            mount = next(line.strip() for line in handle if line.startswith("mnt_id:"))
    finally:
        os.close(descriptor)
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, mount)


def _private_file(source, destination=None):
    info = source.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 1024 * 1024
        or info.st_mode & 0o7077
    ):
        raise NodeProgramError(
            "Private Node configuration must remain bounded and private."
        )
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if _stamp(os.fstat(handle.fileno())) != _stamp(info):
            raise NodeProgramError("Private Node configuration changed while opening.")
        raw = handle.read(1024 * 1024 + 1)
        if _stamp(os.fstat(handle.fileno())) != _stamp(info) or _stamp(
            source.lstat()
        ) != _stamp(info):
            raise NodeProgramError("Private Node configuration changed while reading.")
    if destination is not None:
        output = os.open(
            destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(output, "wb") as handle:
            handle.write(raw)
            if os.geteuid() == 0:
                os.fchown(handle.fileno(), info.st_uid, info.st_gid)
            os.fchmod(handle.fileno(), stat.S_IMODE(info.st_mode))
            handle.flush()
            os.fsync(handle.fileno())
    return (_stamp(info), hashlib.sha256(raw).hexdigest())


def _program_observation(service, root):
    if not root.exists():
        return None
    validate_program_boundary(root, service_key=service)
    rows = [(".", _stamp(root.lstat()))]
    for current, directories, files in os.walk(root, followlinks=False):
        relative = Path(current).relative_to(root)
        directories[:] = sorted(
            name
            for name in directories
            if not _bytecode(name)
            and not (
                relative == Path()
                and (_state_name(service, name) or name in _DISPOSABLE)
            )
        )
        for name in [*directories, *files]:
            rel = relative / name
            if (
                _private_name(name)
                or _bytecode(name)
                or (
                    len(rel.parts) == 1
                    and (_state_name(service, name) or name in _DISPOSABLE)
                )
            ):
                continue
            path = root / rel
            info = path.lstat()
            rows.append(
                (str(rel), _stamp(info), os.readlink(path) if path.is_symlink() else "")
            )
            if len(rows) > _MAX_FILES:
                raise NodeProgramError(
                    "Installed program observation exceeds its bound."
                )
    return canonical_digest(rows)


def _private_inputs(service, root, destination=None):
    """Preserve known aliases or bounded private configuration, not databases."""
    rows = []
    if not root.exists():
        return rows
    validate_program_boundary(root, service_key=service)
    for path in sorted(root.iterdir()):
        if _database_name(path.name):
            raise NodeProgramError(
                "An in-program database requires a separate persistent layout before replacement."
            )
        if not _state_name(service, path.name):
            continue
        info = path.lstat()
        if path.is_symlink():
            target = path.resolve(strict=False)
            if root == target or root in target.parents:
                raise NodeProgramError(
                    "A persistent alias still points inside the replaceable program tree."
                )
            row = (path.name, _stamp(info), os.readlink(path), _link_target(path))
            if destination is not None:
                copied = destination / path.name
                copied.symlink_to(os.readlink(path), target_is_directory=path.is_dir())
                if os.geteuid() == 0:
                    os.lchown(copied, info.st_uid, info.st_gid)
        elif path.is_dir():
            children = list(path.iterdir())
            if path.name != "config" or any(
                child.name != "server.json" or not child.is_file() or child.is_symlink()
                for child in children
            ):
                if children:
                    raise NodeProgramError(
                        "Persistent data directories cannot be moved or copied into a program replacement."
                    )
            row = (path.name, _stamp(info), [])
            if destination is not None:
                (destination / path.name).mkdir(mode=info.st_mode & 0o777)
                (destination / path.name).chmod(stat.S_IMODE(info.st_mode))
            for child in children:
                row[2].append(
                    (
                        child.name,
                        _private_file(
                            child,
                            (
                                destination / path.name / child.name
                                if destination is not None
                                else None
                            ),
                        ),
                    )
                )
            if destination is not None and os.geteuid() == 0:
                os.chown(destination / path.name, info.st_uid, info.st_gid)
        elif (
            path.is_file()
            and _private_name(path.name)
            and info.st_nlink == 1
            and info.st_size <= 1024 * 1024
            and not info.st_mode & 0o077
        ):
            row = (
                path.name,
                _private_file(
                    path, destination / path.name if destination is not None else None
                ),
            )
        else:
            raise NodeProgramError(
                "Unrecognized private state was retained for review."
            )
        rows.append(row)
    return rows


def _state_observation(service, root):
    if not root.exists():
        return []
    validate_program_boundary(root, service_key=service)
    rows = []
    for path in sorted(root.iterdir()):
        if not _state_name(service, path.name) and not _database_name(path.name):
            continue
        info = path.lstat()
        rows.append(
            (
                path.name,
                (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid),
                os.readlink(path) if path.is_symlink() else None,
                _link_target(path) if path.is_symlink() else None,
            )
        )
    return rows


def _guard(service, config, selector, root, observation, private, *, replacing=True):
    if (
        node_program_selector(service, config) != selector
        or _safe_root(service, config) != root
        or _program_observation(service, root) != observation
        or (
            _private_inputs(service, root)
            if replacing
            else _state_observation(service, root)
        )
        != private
    ):
        raise NodeProgramError(
            "Node source, program or private-input paths changed during preparation; existing changes were preserved."
        )


def _smoke(service, root, env):
    if service == "riven_backend":
        python = str(root / "venv/bin/python")
        _run([python, "-I", "-B", "-m", "pip", "check"], root, env, timeout=60)
        probe = "import importlib,importlib.util;names=('pydantic_core','lxml.etree','cryptography.hazmat.bindings._rust','asyncpg','cppbitset','pyfuse3');[(importlib.import_module(name)) for name in names if importlib.util.find_spec(name.split('.')[0]) is not None]"
        _run([python, "-I", "-B", "-c", probe], root, env, timeout=60)
        return
    _run(["node", "--check", _entry(service, root)], root, env, timeout=30)
    package = _json(root / "package.json")
    dependencies = package.get("dependencies") or {}
    if service == "phalanx_db":
        imports = [
            name
            for name in ("hyperswarm", "hyperbee", "corestore")
            if name in dependencies
        ]
        _run(
            [
                "node",
                "--input-type=module",
                "-e",
                "for(const name of " + json.dumps(imports) + "){await import(name)}",
            ],
            root,
            env,
            timeout=30,
        )
    elif "better-sqlite3" in dependencies:
        _run(
            [
                "node",
                "-e",
                "const DB=require('better-sqlite3');const db=new DB(':memory:');if(db.prepare('SELECT 1 AS healthy').get().healthy!==1)process.exitCode=1;db.close()",
            ],
            root,
            env,
            timeout=30,
        )


def _metadata(root, service, *, runtime_path=None):
    try:
        marker = root / MARKER
        info = marker.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or info.st_nlink != 1:
            return None
        value = _json(marker)
        if (
            value.get("format") != 1
            or value.get("service") != service
            or value.get("runtime_path") != str(runtime_path or root)
            or not isinstance(value.get("identity"), dict)
        ):
            return None
        if _package(service, root).get("version") != value.get("package_version"):
            return None
        if value.get("entrypoint") != _entry(service, root):
            return None
        return value
    except (OSError, ValueError, NodeProgramError):
        return None


def _validate_source(state, service, selector, identity, compatibility):
    state.validate_target(service, selector, identity, compatibility)
    owner, repo, kind, ref = _selection_parts(selector)
    if (
        identity.get("repo_owner") != owner
        or identity.get("repo_name") != repo
        or identity.get("source_kind") != kind
        or (kind == "commit" and identity.get("commit_sha") != ref)
        or (kind == "branch" and identity.get("branch") != ref)
        or (
            kind == "release"
            and (
                not identity.get("release_tag")
                or identity.get("version") != identity["release_tag"].removeprefix("v")
                or (ref != "latest" and identity.get("release_tag") != ref)
            )
        )
    ):
        raise NodeProgramError(
            "Accepted Node source contradicts its configured selector."
        )


def install_node_program(
    service,
    config,
    *,
    force=False,
    resolved_release=None,
    before_activate=None,
    downloader=None,
    install_state=None,
    cache=None,
    compatibility=None,
):
    with _LOCKS[service]:
        return _install(
            service,
            config,
            force,
            before_activate,
            downloader,
            install_state,
            cache,
            compatibility,
            resolved_release=resolved_release,
        )


def _install(
    service,
    config,
    force,
    before_activate,
    downloader,
    state,
    cache,
    compatibility,
    *,
    resolved_release=None,
):
    requested_selector = selector = node_program_selector(service, config)
    reviewed = reviewed_release(config.get("process_name") or service)
    if reviewed and resolved_release and reviewed != resolved_release:
        raise NodeProgramError("The checked Node release changed after review.")
    # Tag binding is independent of SemVer classification. A short tag such
    # as v0.50 also needs to survive a moving channel changing after a check.
    checked = reviewed or resolved_release
    if checked:
        _, _, kind, ref = _selection_parts(requested_selector)
        if kind != "release" or ref not in {"latest", checked}:
            raise NodeProgramError(
                "Node source selection changed during update review."
            )
        # Resolve the exact reviewed tag, but bind the receipt and mutation
        # guards to the live selector (including the default release channel).
        checked_selector = node_program_selector(
            service,
            {**config, "release_version_enabled": True, "release_version": checked},
        )
    root = _safe_root(service, config, strict=False)
    state = state or runtime_install_state()
    receipt = state.read(service, root)
    if checked and not force and not receipt:
        raise NodeProgramError("The reviewed Node release has no accepted receipt.")
    cache = cache or InstallCache(root=install_cache_root())
    if not force and not receipt and root.exists():
        try:
            _package(service, root)
            entry = _entry(service, root)
            if service == "riven_backend" and not (root / "venv/bin/python").is_file():
                raise NodeProgramError(
                    "The historical Python environment is incomplete."
                )
        except (OSError, ValueError, NodeProgramError):
            pass
        else:
            # A performance feature must not demand new build prerequisites or
            # chown/adopt a previously running, untracked service-user tree.
            # A deliberate controlled install creates future ROOT authority.
            return {
                "entrypoint": entry,
                "runtime_dir": str(root),
                "runtime_cache_status": "reused_untracked",
            }
    root = _safe_root(service, config)
    compatibility = compatibility or program_compatibility(service, config, root)
    metadata = _metadata(root, service) if root.exists() else None
    client = downloader or Downloader()
    resolved = None
    if receipt:
        _validate_source(
            state,
            service,
            receipt["selector"],
            receipt["identity"],
            receipt["compatibility"],
        )
        if checked and not force:
            # Setup immediately after activation must reuse this operation's
            # verified receipt, not ask a moving source to approve itself again.
            _validate_source(
                state,
                service,
                checked_selector,
                receipt["identity"],
                receipt["compatibility"],
            )
            selector = receipt["selector"]
        elif (
            not force
            and receipt["selector"] != selector
            and _selection_parts(selector)[2:] == ("release", "latest")
        ):
            try:
                resolved = _resolve(service, client, selector)
            except (_ReleaseUnavailable, ConnectionError, TimeoutError):
                resolved = None
            process_name = config.get("process_name") or service
            current = receipt["identity"]["version"]
            if resolved is None or hold_automatic_major(
                process_name, current, resolved[0]["version"]
            ):
                # Both offline recovery and online holds are release-to-release
                # only. Never present a switch to a fork as a version update.
                if (
                    _selection_parts(receipt["selector"])[:3]
                    != _selection_parts(selector)[:3]
                ):
                    raise NodeProgramError(
                        "Cannot retain the existing Node program: the repository or source kind changed. Select an exact release or restore the previous source."
                    )
                if node_program_selector(service, config) != requested_selector:
                    raise NodeProgramError(
                        "Node source changed during release discovery."
                    )
                if resolved is not None:
                    retain_installed_major(
                        process_name, current, resolved[0]["version"]
                    )
                # Reuse or reconstruct the accepted source under its original
                # authority. The guards still watch the live moving selection.
                selector = receipt["selector"]
    if (
        not force
        and metadata
        and metadata.get("selector") == selector
        and (not receipt or receipt["compatibility"] == compatibility)
    ):
        _validate_source(state, service, selector, metadata["identity"], compatibility)
        observation, private = _program_observation(service, root), _state_observation(
            service, root
        )
        if (
            receipt
            and receipt["selector"] == selector
            and receipt["identity"] != metadata["identity"]
        ):
            raise NodeProgramError(
                "Installed Node program differs from its accepted source."
            )
        with tempfile.TemporaryDirectory(prefix="dumb-node-observe-") as temporary:
            projection = Path(temporary) / "program"
            _project(service, root, projection)
            digest = payload_digest(cache, projection, service_key=service)
            if (
                receipt
                and receipt["compatibility"] == compatibility
                and receipt.get("artifact_manifest_sha256")
            ):
                if receipt["artifact_manifest_sha256"] != digest:
                    raise NodeProgramError("Accepted Node program bytes changed.")
                _guard(
                    service,
                    config,
                    requested_selector,
                    root,
                    observation,
                    private,
                    replacing=False,
                )
                return {
                    **metadata,
                    "runtime_dir": str(root),
                    "runtime_cache_status": "reused",
                }
            _smoke(service, projection, _private_env(temporary))
            key = _cache(
                service,
                cache,
                projection,
                selector,
                metadata["identity"],
                compatibility,
                digest,
            )
            _guard(
                service,
                config,
                requested_selector,
                root,
                observation,
                private,
                replacing=False,
            )
            state.write(
                service,
                root,
                selector=selector,
                identity=metadata["identity"],
                compatibility=compatibility,
                cache_key=key,
                artifact_manifest_sha256=digest,
                package_sha256=metadata.get("source_sha256"),
            )
            return {
                **metadata,
                "runtime_dir": str(root),
                "runtime_cache_status": "reused",
            }
    source_sha = receipt.get("package_sha256") if receipt else None
    identity = (
        dict(receipt["identity"])
        if not force and receipt and receipt["selector"] == selector
        else None
    )
    package_version = (
        metadata.get("package_version")
        if metadata and identity == metadata["identity"]
        else None
    )
    if identity is None:
        identity, package_version = resolved or _resolve(
            service, client, checked_selector if checked else selector
        )
        if checked:
            _validate_source(state, service, checked_selector, identity, compatibility)
        if identity["source_kind"] == "release":
            check_major_update(
                (receipt or {}).get("identity", {}).get("version"),
                identity["release_tag"],
            )
        if (
            not receipt
            or receipt["identity"].get("commit_sha") != identity["commit_sha"]
        ):
            source_sha = None
    _validate_source(state, service, selector, identity, compatibility)
    observation = _program_observation(service, root)
    private = _private_inputs(service, root)
    transaction = DirectoryReleaseTransaction(
        str(root), config.get("process_name") or service
    )
    candidate = Path(transaction.prepare())
    restored = False
    try:
        candidate.chmod(0o700)
        transaction.mark_building()
        if (
            not force
            and install_cache_enabled()
            and receipt
            and receipt["selector"] == selector
            and receipt["identity"] == identity
            and receipt["compatibility"] == compatibility
            and receipt.get("cache_key")
            and receipt.get("artifact_manifest_sha256")
        ):
            copied, _reason = cache.restore_artifact(
                service, receipt["cache_key"], candidate
            )
            if copied:
                try:
                    _pure(service, candidate)
                    digest = payload_digest(cache, candidate, service_key=service)
                    metadata = _metadata(candidate, service, runtime_path=root)
                    if (
                        digest != receipt["artifact_manifest_sha256"]
                        or not metadata
                        or metadata["identity"] != identity
                        or metadata.get("selector") != selector
                    ):
                        raise NodeProgramError(
                            "Copied Node program differs from ROOT authority."
                        )
                    with tempfile.TemporaryDirectory(
                        prefix="dumb-node-check-"
                    ) as temporary:
                        _smoke(service, candidate, _private_env(temporary))
                    restored = True
                except (OSError, ValueError, NodeProgramError):
                    cache.quarantine_path(
                        cache.artifacts / service / receipt["cache_key"],
                        "node-receipt-mismatch",
                    )
            if not restored:
                shutil.rmtree(candidate)
                candidate.mkdir(mode=0o700)
        if not restored:
            with tempfile.TemporaryDirectory(
                prefix="dumb-node-build-", dir=root.parent
            ) as temporary:
                build = Path(temporary) / "source"
                build.mkdir(mode=0o700)
                observed = {}
                success, error = client.download_and_extract(
                    f"https://github.com/{identity['repo_owner']}/{identity['repo_name']}/archive/{identity['commit_sha']}.tar.gz",
                    str(build),
                    zip_folder_name=f"{identity['repo_name']}-{identity['commit_sha']}",
                    expected_sha256=source_sha,
                    cache_read=bool(source_sha),
                    verified_content_sha256=lambda value: observed.update(sha256=value),
                )
                if not success:
                    raise NodeProgramError(
                        error or "Cannot download the accepted Node source."
                    )
                source_sha = observed.get("sha256")
                if not isinstance(source_sha, str) or not re.fullmatch(
                    r"[a-f0-9]{64}", source_sha
                ):
                    raise NodeProgramError(
                        "The Node source has no verified byte identity."
                    )
                package = _package(service, build)
                if package_version and package.get("version") != package_version:
                    raise NodeProgramError(
                        "Node source archive package identity changed."
                    )
                package_version = package.get("version")
                if not isinstance(package_version, str) or not _VERSION.fullmatch(
                    package_version
                ):
                    raise NodeProgramError("Node source package version is invalid.")
                _strip_fresh_state(service, build)
                environment = (
                    _private_env(temporary)
                    if service == "riven_backend"
                    else _node_build_env(cache, temporary)
                )
                _build(service, build, environment)
                if service == "riven_backend":
                    prepare_python_payload(build, root, venv_name="venv")
                    observed_python = python_compatibility(
                        build / "venv/bin/python",
                        root,
                        builder="riven-python-program-v1",
                    )
                    for field in ("python_abi", "interpreter_sha256"):
                        if observed_python[field] != compatibility[field]:
                            raise NodeProgramError(
                                "The Python builder did not use the selected image interpreter."
                            )
                shutil.rmtree(candidate)
                _project(service, build, candidate, fresh=True)
                metadata = {
                    "format": 1,
                    "service": service,
                    "runtime_path": str(root),
                    "selector": selector,
                    "identity": identity,
                    "package_version": package_version,
                    "entrypoint": _entry(service, candidate),
                    "source_sha256": source_sha,
                }
                (candidate / MARKER).write_text(
                    json.dumps(metadata, sort_keys=True), encoding="utf-8"
                )
                (candidate / MARKER).chmod(0o644)
                marker_version = (
                    identity["release_tag"]
                    or f"{identity.get('branch') or 'commit'}-{identity['commit_sha'][:8]}"
                )
                (candidate / "version.txt").write_text(
                    marker_version + "\n", encoding="utf-8"
                )
                normalize_candidate(candidate, service_key=service)
                payload_digest(cache, candidate, service_key=service)
                _smoke(service, candidate, _private_env(temporary))
        digest = payload_digest(cache, candidate, service_key=service)
        key = _cache(
            service, cache, candidate, selector, identity, compatibility, digest
        )
        _guard(service, config, requested_selector, root, observation, private)
        if before_activate is not None:
            before_activate()
        _guard(service, config, requested_selector, root, observation, private)
        _private_inputs(service, root, candidate)
        _guard(service, config, requested_selector, root, observation, private)
        candidate.chmod(0o755)
        transaction.activate()
        state.write(
            service,
            root,
            selector=selector,
            identity=identity,
            compatibility=compatibility,
            cache_key=key,
            artifact_manifest_sha256=digest,
            package_sha256=source_sha,
        )
    except Exception:
        if transaction.activated and not transaction.rollback():
            raise NodeProgramError(
                "Node activation rollback failed; preserve transaction recovery files."
            ) from None
        raise
    finally:
        if not transaction.activated:
            transaction.abandon()
    transaction.commit()
    return {
        **metadata,
        "runtime_dir": str(root),
        "runtime_cache_status": "restored" if restored else "built",
    }


def _cache(service, cache, root, selector, identity, compatibility, digest):
    if not install_cache_enabled():
        return None
    key = qualified_artifact_key(
        artifact_key(service, selector, identity, compatibility), digest
    )
    try:
        cache.store_artifact(service, key, root)
        if (
            payload_digest(
                cache, cache.artifacts / service / key / "files", service_key=service
            )
            != digest
        ):
            cache.quarantine_path(cache.artifacts / service / key, "node-copy-mismatch")
            cache.store_artifact(service, key, root)
            if (
                payload_digest(
                    cache,
                    cache.artifacts / service / key / "files",
                    service_key=service,
                )
                != digest
            ):
                raise NodeProgramError(
                    "Copied Node cache bytes differ from the private candidate."
                )
    except (OSError, ValueError, NodeProgramError):
        return None
    return key
