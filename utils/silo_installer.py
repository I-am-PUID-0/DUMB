"""Build immutable official Silo sources outside the persistent server state."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile

from utils.download import Downloader
from utils.install_cache import InstallCache, _repair_cache_tree, install_cache_root
from utils.resource_limits import available_memory_bytes
from utils.transactional_install import DirectoryReleaseTransaction

SILO_REPO_OWNER = "Silo-Server"
SILO_REPO_NAME = "silo-server"
SILO_DEFAULT_COMMIT = "cf67b46d5d5074e56d2cd0e98d6f4ef1f009a737"
_SHA = re.compile(r"[0-9a-f]{40}")
_MARKER = ".dumb-silo.json"
_GO_VERSION = re.compile(r"^go (\d+)\.(\d+)(?:\.(\d+))?$", re.MULTILINE)
SILO_COMPATIBILITY_PATCH = 1
_PG16_TIMEOUT_STATEMENT = "SET transaction_timeout = 0;"
_PG16_TIMEOUT_BLOCK = """DO $dumb_pg16$
BEGIN
    IF pg_catalog.current_setting('transaction_timeout', true) IS NOT NULL THEN
        PERFORM pg_catalog.set_config('transaction_timeout', '0', false);
    END IF;
END
$dumb_pg16$;"""


class SiloInstallError(RuntimeError):
    pass


def _valid_branch(branch: str) -> bool:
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


def silo_install_selector(config: dict) -> str:
    for key, expected in (
        ("repo_owner", SILO_REPO_OWNER),
        ("repo_name", SILO_REPO_NAME),
    ):
        if str(config.get(key) or expected).lower() != expected.lower():
            raise SiloInstallError(
                "Silo installation uses its official Silo-Server/silo-server repository."
            )
    if config.get("release_version_enabled"):
        raise SiloInstallError(
            "Silo has no supported release assets. Select an official source commit or branch."
        )
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise SiloInstallError(
                "Silo commit_sha must be a full 40-character Git commit SHA."
            )
        return f"commit:{commit}"
    if config.get("branch_enabled"):
        branch = str(config.get("branch") or "")
        if not _valid_branch(branch):
            raise SiloInstallError(
                "Silo branch must be a valid branch name without Git revision expressions."
            )
        return f"branch:{branch}"
    return f"commit:{SILO_DEFAULT_COMMIT}"


def _read_json(path: Path) -> dict:
    try:
        if path.stat().st_size > 1024 * 1024:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _metadata(root: Path) -> dict:
    return _read_json(root / _MARKER)


def _display_version(metadata: dict) -> str:
    commit = str(metadata.get("commit_sha") or "")
    return (
        f"{metadata.get('branch')}-{commit[:12]}"
        if metadata.get("source_kind") == "branch"
        else f"commit-{commit[:12]}"
    )


def _valid_metadata(metadata: dict) -> bool:
    commit = str(metadata.get("commit_sha") or "")
    selector = metadata.get("install_selector")
    kind = metadata.get("source_kind")
    if not (
        _SHA.fullmatch(commit)
        and metadata.get("node_major") == 24
        and metadata.get("format") == 1
    ):
        return False
    if kind == "commit":
        return not metadata.get("branch") and selector == f"commit:{commit}"
    branch = str(metadata.get("branch") or "")
    return kind == "branch" and _valid_branch(branch) and selector == f"branch:{branch}"


def _owned_file(path: Path, *, executable: bool = False) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022
        and (not executable or info.st_mode & 0o111)
    )


def silo_runtime_owned(runtime: str | Path) -> bool:
    root = Path(runtime)
    try:
        info = root.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022
        and _owned_file(root / _MARKER)
        and _valid_metadata(_metadata(root))
    )


def silo_runtime_ready(runtime: str | Path) -> bool:
    root = Path(runtime)
    if not silo_runtime_owned(root) or not _owned_file(root / "silo", executable=True):
        return False
    metadata = _metadata(root)
    if (
        metadata.get("machine") != platform.machine().lower()
        or metadata.get("compatibility_patch") != SILO_COMPATIBILITY_PATCH
        or metadata.get("smoke_verified") is not True
    ):
        return False
    try:
        with (root / "silo").open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def silo_runtime_matches_selection(runtime: str | Path, selector: str) -> bool:
    return (
        silo_runtime_ready(runtime)
        and _metadata(Path(runtime)).get("install_selector") == selector
    )


def _resolve_target(downloader: Downloader, selector: str) -> dict:
    kind, value = selector.split(":", 1)
    ref = f"refs/heads/{value}" if kind == "branch" else value
    commit, error = downloader.get_ref_commit_sha(SILO_REPO_OWNER, SILO_REPO_NAME, ref)
    if not _SHA.fullmatch(str(commit or "")) or (kind == "commit" and commit != value):
        raise SiloInstallError(
            error or "Cannot resolve the requested Silo source commit."
        )
    return {
        "source_kind": kind,
        "branch": value if kind == "branch" else "",
        "commit_sha": commit,
        "release_tag": "",
    }


def silo_target_status(config: dict, *, downloader: Downloader | None = None) -> dict:
    selector = silo_install_selector(config)
    root = Path(config.get("runtime_dir") or "/opt/silo")
    target = _resolve_target(downloader or Downloader(), selector)
    current = _metadata(root) if silo_runtime_ready(root) else {}
    return {
        **target,
        "selector": selector,
        "current_source_kind": current.get("source_kind", ""),
        "current_version": _display_version(current) if current else "",
        "available_version": _display_version(target),
        "current_commit_sha": current.get("commit_sha", ""),
        "installed": bool(
            current
            and current.get("install_selector") == selector
            and current.get("commit_sha") == target["commit_sha"]
        ),
    }


def _stop_group(process: subprocess.Popen) -> None:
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
                raise SiloInstallError(
                    f"Silo build command {command[0]} timed out."
                ) from error
        finally:
            _stop_group(process)
        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - 16384))
        result = output.read().decode("utf-8", errors="replace")
        if code:
            raise SiloInstallError(f"Silo {' '.join(command)} failed:\n{result}")
        return result


def _safe_runtime_path(config: dict) -> Path:
    configured = Path(config.get("runtime_dir") or "/opt/silo")
    if configured.is_symlink():
        raise SiloInstallError("Silo runtime_dir cannot be a symbolic link.")
    runtime = configured.resolve()
    data = Path(config.get("config_dir") or "/silo").resolve()
    if (
        runtime == Path("/")
        or runtime == data
        or runtime in data.parents
        or data in runtime.parents
    ):
        raise SiloInstallError(
            "Silo runtime and persistent config must use separate directories."
        )
    if runtime.exists():
        info = runtime.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise SiloInstallError(
                "An existing Silo runtime directory must be owned and writable only by the DUMB controller."
            )
        if any(runtime.iterdir()) and not silo_runtime_owned(runtime):
            raise SiloInstallError(
                "Silo runtime_dir contains unrelated or unrecognized data; existing contents will not be replaced."
            )
    runtime.parent.mkdir(parents=True, exist_ok=True)
    current = runtime.parent
    while True:
        info = current.stat()
        system_tmp = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in {0, os.geteuid()} or (
            stat.S_IMODE(info.st_mode) & 0o022 and not system_tmp
        ):
            raise SiloInstallError(
                "Silo runtime requires controller-owned parent directories without group or other write permission."
            )
        if current.parent == current:
            break
        current = current.parent
    return runtime


def _build_cache(namespace: str) -> str:
    cache = InstallCache(root=install_cache_root())
    cache.ensure()
    path = cache.root
    try:
        for part in ("dependencies", "silo", platform.machine().lower(), namespace):
            path = path / part
            if path.is_symlink():
                raise OSError("build cache namespace is a symbolic link")
            path.mkdir(mode=0o700, exist_ok=True)
            _repair_cache_tree(path, os.geteuid(), os.getegid())
            path.chmod(0o700)
    except OSError as error:
        raise SiloInstallError("Cannot safely prepare the Silo build cache.") from error
    return str(path)


def _prepare_silo_source(root: Path) -> bool:
    """Keep the baseline dump's no-timeout setting portable to PostgreSQL 16.

    PostgreSQL 17 added transaction_timeout. A missing setting on PostgreSQL 16
    already means no such timeout; newer servers retain upstream's explicit
    zero. Refuse a changed statement instead of rewriting arbitrary SQL.
    """
    path = root / "migrations/sql/001_schema.sql"
    if path.is_symlink() or not path.is_file():
        raise SiloInstallError("Silo source is missing its baseline schema migration.")
    source = path.read_text(encoding="utf-8")
    occurrences = source.lower().count("transaction_timeout")
    if _PG16_TIMEOUT_BLOCK in source:
        if source.count(_PG16_TIMEOUT_BLOCK) != 1 or occurrences != 2:
            raise SiloInstallError(
                "Silo baseline transaction_timeout SQL changed; PostgreSQL compatibility must be requalified."
            )
        return True
    if not occurrences:
        return False
    matches = [
        line for line in source.splitlines() if "transaction_timeout" in line.lower()
    ]
    if matches != [_PG16_TIMEOUT_STATEMENT]:
        raise SiloInstallError(
            "Silo baseline transaction_timeout SQL changed; PostgreSQL compatibility must be requalified."
        )
    path.write_text(
        source.replace(_PG16_TIMEOUT_STATEMENT, _PG16_TIMEOUT_BLOCK, 1),
        encoding="utf-8",
    )
    return True


def _frontend_build_env(env: dict) -> dict:
    """Budget the frontend heap without changing caller-selected Node options."""
    build_env = env.copy()
    options = env.get("NODE_OPTIONS", "")
    try:
        flags = shlex.split(options)
    except ValueError:
        # Let Node report malformed caller options without rewriting them.
        return build_env
    if any(
        flag.split("=", 1)[0].replace("_", "-")
        in {"--max-old-space-size", "--max-old-space-size-percentage"}
        for flag in flags
    ):
        return build_env
    memory = available_memory_bytes()
    if memory is None:
        return build_env
    # Node's default heap can be too small for Silo even on an 8 GiB LXC.
    # Leave half of currently available memory for non-heap allocations and
    # other processes, and never request more than 4 GiB of old space.
    heap_mib = min(4096, memory // (2 * 1024**2))
    if heap_mib >= 512:
        build_env["NODE_OPTIONS"] = f"{options} --max-old-space-size={heap_mib}".strip()
    return build_env


def _build_candidate(root: Path, env: dict, commit: str) -> dict:
    required = (
        "go.mod",
        "go.sum",
        "cmd/silo/main.go",
        "web/embed.go",
        "web/package.json",
        "web/pnpm-lock.yaml",
        "web/vendor/foliate-js/package.json",
        "contracts/settings/v1/embed.go",
        "migrations/embed.go",
        "migrations/sql/001_schema.sql",
    )
    if not all(
        (root / relative).is_file() and not (root / relative).is_symlink()
        for relative in required
    ):
        raise SiloInstallError(
            "Silo source is incomplete; the backend, web client, contracts and migrations are required."
        )
    go_module = (root / "go.mod").read_text(encoding="utf-8")
    minimum = _GO_VERSION.search(go_module)
    if (
        not go_module.startswith("module github.com/Silo-Server/silo-server\n")
        or not minimum
    ):
        raise SiloInstallError(
            "Silo source has an unexpected Go module or toolchain declaration."
        )
    expected = tuple(int(value or 0) for value in minimum.groups())
    source_modified = _prepare_silo_source(root)
    version = _run(["go", "version"], root, env, timeout=30)
    actual = re.search(r"\bgo(\d+)\.(\d+)(?:\.(\d+))?\b", version)
    if not actual or tuple(int(value or 0) for value in actual.groups()) < expected:
        raise SiloInstallError(
            f"Silo requires Go {minimum.group(0).removeprefix('go ')} or newer. Update the DUMB image before installing."
        )
    node = _run(["node", "--version"], root, env, timeout=30).strip()
    if not re.fullmatch(r"v24\.\d+\.\d+", node):
        raise SiloInstallError(
            "Silo requires Node.js 24. Update the DUMB image before installing."
        )
    package = _read_json(root / "web/package.json")
    manager = str(package.get("packageManager") or "")
    if package.get("name") != "silo-web" or not re.fullmatch(
        r"pnpm@10\.\d+\.\d+", manager
    ):
        raise SiloInstallError(
            "Silo source has an unsupported frontend package manager."
        )
    pnpm_version = manager.removeprefix("pnpm@")
    # Match DUMB's existing source builders: pnpm dispatches the exact
    # packageManager pinned by the source without changing the image install.
    pnpm = ["pnpm", "--config.manage-package-manager-versions=true"]
    _run(
        [
            *pnpm,
            "install",
            "--frozen-lockfile",
            "--prod=false",
            "--store-dir",
            env["SILO_PNPM_STORE"],
        ],
        root / "web",
        env,
    )
    _run([*pnpm, "run", "build"], root / "web", _frontend_build_env(env))
    if not (root / "web/dist/index.html").is_file():
        raise SiloInstallError(
            "Silo frontend build did not produce its embedded web client."
        )
    _run(["go", "mod", "download"], root, env)
    flags = f"-X github.com/Silo-Server/silo-server/internal/buildinfo.revisionOverride={commit} -X github.com/Silo-Server/silo-server/internal/buildinfo.dirtyOverride={str(source_modified).lower()}"
    _run(
        [
            "go",
            "build",
            "-buildvcs=false",
            "-trimpath",
            "-ldflags",
            flags,
            "-o",
            str(root / "silo"),
            "./cmd/silo/",
        ],
        root,
        env,
    )
    if not _owned_file(root / "silo", executable=True):
        raise SiloInstallError("Silo build did not produce an executable server.")
    # Sources and licenses stay available, but generated frontend dependencies
    # are unnecessary after go:embed has included the web assets in the binary.
    shutil.rmtree(root / "web/node_modules")
    return {
        "go_version": minimum.group(0).removeprefix("go "),
        "pnpm_version": pnpm_version,
        "source_modified": source_modified,
    }


def _smoke_candidate(root: Path, env: dict) -> None:
    """Check native execution and dynamic linking without bootstrap or services."""
    isolated = dict(env)
    for key in (
        "DATABASE_URL",
        "DATABASE_URL_FILE",
        "SECRET_KEY",
        "SECRET_KEY_FILE",
        "REDIS_URL",
        "REDIS_URL_FILE",
    ):
        isolated.pop(key, None)
    _run([str(root / "silo"), "-h"], root, isolated, timeout=30)


def install_silo_runtime(
    config: dict,
    *,
    before_activate=None,
    force: bool = False,
    downloader: Downloader | None = None,
) -> dict:
    selector = silo_install_selector(config)
    runtime = _safe_runtime_path(config)
    if platform.system() != "Linux" or platform.machine().lower() not in {
        "x86_64",
        "amd64",
        "aarch64",
        "arm64",
    }:
        raise SiloInstallError(
            "Silo currently supports Linux amd64 and arm64 runtimes."
        )
    if not force and silo_runtime_matches_selection(runtime, selector):
        return {**_metadata(runtime), "runtime_dir": str(runtime)}
    client = downloader or Downloader()
    target = _resolve_target(client, selector)
    env = os.environ.copy()
    env.update(
        {
            "CGO_ENABLED": "1",
            "GOTOOLCHAIN": "local",
            "GOOS": "linux",
            "GOARCH": {
                "x86_64": "amd64",
                "amd64": "amd64",
                "aarch64": "arm64",
                "arm64": "arm64",
            }[platform.machine().lower()],
            "NODE_ENV": "development",
            "GOCACHE": _build_cache("go-build"),
            "GOMODCACHE": _build_cache("go-mod"),
            "SILO_PNPM_STORE": _build_cache("pnpm"),
            "PNPM_HOME": _build_cache("pnpm-home"),
            "XDG_CACHE_HOME": _build_cache("xdg"),
        }
    )
    transaction = DirectoryReleaseTransaction(
        str(runtime), config.get("process_name") or "Silo"
    )
    candidate = Path(transaction.prepare())
    try:
        candidate.chmod(0o700)
        transaction.mark_building()
        success, error = client.download_and_extract(
            f"https://github.com/{SILO_REPO_OWNER}/{SILO_REPO_NAME}/archive/{target['commit_sha']}.tar.gz",
            str(candidate),
            zip_folder_name=f"{SILO_REPO_NAME}-{target['commit_sha']}",
        )
        if not success:
            raise SiloInstallError(error or "Cannot download the Silo source.")
        toolchain = _build_candidate(candidate, env, target["commit_sha"])
        _smoke_candidate(candidate, env)
        metadata = {
            **target,
            **toolchain,
            "format": 1,
            "install_selector": selector,
            "node_major": 24,
            "machine": platform.machine().lower(),
            "compatibility_patch": SILO_COMPATIBILITY_PATCH,
            "smoke_verified": True,
        }
        metadata["display_version"] = _display_version(metadata)
        (candidate / _MARKER).write_text(json.dumps(metadata), encoding="utf-8")
        (candidate / _MARKER).chmod(0o644)
        for filename, value in (
            ("version.txt", metadata["display_version"]),
            ("install-selector.txt", selector),
            ("source-commit.txt", target["commit_sha"]),
        ):
            (candidate / filename).write_text(value + "\n", encoding="utf-8")
        if not silo_runtime_ready(candidate):
            raise SiloInstallError("Silo candidate runtime is incomplete.")
        candidate.chmod(0o755)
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
        raise SiloInstallError(
            "Silo runtime was activated, but previous-runtime cleanup did not complete. Preserve transaction recovery files before retrying."
        ) from error
    return {**metadata, "runtime_dir": str(runtime)}
