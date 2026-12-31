"""Accepted frontend/CLI/Zilean overrides, bound to their originating image.

Default image payloads are not cached here. A different image's fresh baked
program always takes precedence over an old accepted override.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from utils.major_updates import (
    check_major_update,
    hold_automatic_major,
    retain_installed_major,
)
from utils.frontend_source import canonical_frontend_repository
from utils.download import Downloader
from utils.install_cache import InstallCache, install_cache_enabled, install_cache_root
from utils.node_program_runtime import (
    _PrivateBuildHandler,
    _node_build_env,
    _private_env,
    _run,
)
from utils.prebuilt_runtime import PrebuiltRuntimeError
from utils.python_runtime_cache import python_compatibility, prepare_python_payload
from utils.runtime_artifacts import (
    artifact_key,
    canonical_digest,
    normalize_candidate,
    payload_digest,
    qualified_artifact_key,
    runtime_install_state,
    validate_program_boundary,
)
from utils.runtime_install_state import RuntimeInstallState
from utils.runtime_origins import (
    RuntimeOriginError,
    _directory as _program_directory,
    _immutable as _program_immutable,
    _mounts as _program_mounts,
    baked_payload_matches,
    legacy_zilean_wwwroot_manifest_sha256,
    origin_compatibility,
    program_manifest_sha256,
    read_runtime_origin,
    runtime_excluded,
    runtime_exclusions,
)
from utils.zilean_runtime_layout import prepare_zilean_webroot
from utils.transactional_install import (
    DirectoryReleaseTransaction,
    RuntimeRollbackSnapshot,
)

SERVICES = {"dumb_frontend", "cli_debrid", "zilean"}
MARKER = ".dumb-image-override.json"
_SHA = re.compile(r"[a-f0-9]{40}")


class ImageRuntimeOverrideError(RuntimeError):
    """An override could not be safely prepared; baked/private state is retained."""


class _ReleaseUnavailable(ImageRuntimeOverrideError):
    """A moving release could not be looked up, not a failed local trust check."""


def _canonical_repository(service, repository):
    if service == "dumb_frontend":
        return canonical_frontend_repository(repository)
    if service == "cli_debrid" and repository.casefold() == "godver3/cli_debrid":
        return "godver3/clyde"
    return repository


def _selector(service, config):
    owner = str(
        config.get("repo_owner")
        or {
            "dumb_frontend": "I-am-PUID-0",
            "cli_debrid": "godver3",
            "zilean": "iPromKnight",
        }[service]
    )
    repository = str(
        config.get("repo_name")
        or {"dumb_frontend": "dmbdb", "cli_debrid": "clyde", "zilean": "zilean"}[
            service
        ]
    )
    if any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", item)
        for item in (owner, repository)
    ):
        raise ImageRuntimeOverrideError("Invalid image-runtime repository selection.")
    owner, repository = _canonical_repository(service, f"{owner}/{repository}").split(
        "/", 1
    )
    commit = str(config.get("commit_sha") or "").strip().lower()
    if commit:
        if not _SHA.fullmatch(commit):
            raise ImageRuntimeOverrideError(
                "Image-runtime commit selection requires its full SHA."
            )
        kind, ref = "commit", commit
    elif config.get("release_version_enabled"):
        kind, ref = "release", str(config.get("release_version") or "latest").strip()
    elif config.get("branch_enabled"):
        kind, ref = "branch", str(config.get("branch") or "main").strip()
    else:
        kind, ref = "default", "image-channel"
    if (
        not ref
        or len(ref) > 256
        or any(not char.isprintable() or char.isspace() for char in ref)
    ):
        raise ImageRuntimeOverrideError("Invalid image-runtime source reference.")
    return json.dumps(
        {"owner": owner, "repository": repository, "kind": kind, "ref": ref},
        sort_keys=True,
        separators=(",", ":"),
    )


def _matches_selector(service, stored, selector):
    if stored == selector:
        return True
    if service != "dumb_frontend":
        return False
    try:
        source = json.loads(stored)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(source, dict):
        return False
    repository = f"{source.get('owner')}/{source.get('repository')}"
    canonical = canonical_frontend_repository(repository)
    if canonical == repository:
        return False
    source["owner"], source["repository"] = canonical.split("/")
    return source == json.loads(selector)


def _resolve(client, service, selector, origin):
    source = json.loads(selector)
    owner, repository, kind, ref = (
        source[key] for key in ("owner", "repository", "kind", "ref")
    )
    if kind == "default":
        baked = origin["identity"]
        if baked["source_kind"] == "branch":
            kind, ref = "branch", baked["requested_ref"]
        else:
            kind, ref = "release", "latest"
    if kind == "release":
        if ref in {"latest", "nightly", "prerelease"}:
            ref, error = client.get_latest_release(
                owner,
                repository,
                nightly=ref == "nightly",
                prerelease=ref == "prerelease",
            )
            if not ref:
                raise _ReleaseUnavailable(
                    error or "Cannot resolve the selected image-runtime release."
                )
        commit, error = client.get_ref_commit_sha(owner, repository, "refs/tags/" + ref)
        if commit is None:
            raise _ReleaseUnavailable(
                error or "Cannot verify the image-runtime source commit."
            )
    elif kind == "branch":
        commit, error = client.get_ref_commit_sha(
            owner, repository, "refs/heads/" + ref
        )
    else:
        commit, error = ref, None
    if not isinstance(commit, str) or not _SHA.fullmatch(commit):
        raise ImageRuntimeOverrideError(
            error or "Cannot verify the image-runtime source commit."
        )
    result = {
        "source_kind": kind,
        "commit_sha": commit,
        "version": str(ref if kind == "release" else commit[:12]),
        "repo_owner": owner,
        "repo_name": repository,
    }
    if kind == "release":
        result["release_tag"] = ref
    elif kind == "branch":
        result["branch"] = ref
    return result


def _baked_satisfies(selector, origin):
    selected, baked = json.loads(selector), origin["identity"]
    if (
        f"{selected['owner']}/{selected['repository']}".casefold()
        != _canonical_repository(baked["service_key"], baked["repository"]).casefold()
    ):
        return False
    kind, ref = selected["kind"], selected["ref"]
    if kind == "default":
        return True
    if kind == "commit":
        return baked["source_commit"].lower() == ref
    # Branch names and release tags (including "latest") can move after an
    # image is built. Only the image's own default and an exact commit selector
    # identify immutable content without resolving the remote ref again.
    return False


def _hash(service, root):
    return program_manifest_sha256(service, root, trusted_uid=os.geteuid())


def _validate_private_locations(service, config, runtime):
    values = [config.get("config_file"), config.get("log_file")]
    environment = config.get("env") or {}
    if isinstance(environment, dict):
        values.extend(
            environment.get(name)
            for name in ("USER_CONFIG", "USER_LOGS", "USER_DB_CONTENT")
        )
    copied = config.get("env_copy") or {}
    if isinstance(copied, dict):
        values.extend((copied.get("source"), copied.get("destination")))
    for value in values:
        if not value:
            continue
        lexical = Path(os.path.abspath(value))
        bases = {lexical}
        if not Path(value).is_absolute():
            # The service executes with its program directory as cwd, while
            # the controller may validate it from a different directory.
            bases.add(Path(os.path.abspath(runtime / value)))
        for candidate in {path for base in bases for path in (base, base.resolve())}:
            try:
                relative = candidate.relative_to(runtime)
            except ValueError:
                continue
            if not runtime_excluded(service, relative):
                raise ImageRuntimeOverrideError(
                    "A configured private input overlaps program code outside its supported state boundary; existing files were preserved."
                )


def _opaque(service, root):
    entries = []
    if not root.exists():
        return entries
    for directory, directories, files in os.walk(root, followlinks=False):
        for name in [*directories, *files]:
            path = Path(directory) / name
            relative = path.relative_to(root)
            if runtime_excluded(service, relative):
                info = path.lstat()
                entries.append(
                    (
                        relative.as_posix(),
                        info.st_dev,
                        info.st_ino,
                        stat.S_IFMT(info.st_mode),
                    )
                )
                if name in directories:
                    directories.remove(name)
    return sorted(entries)


def _project(service, source, destination):
    """Copy a NEW private build only; excluded data aliases are never followed."""
    source, destination = Path(source), Path(destination)
    count = total = 0

    def walk(current, target, relative, ancestors):
        nonlocal count, total
        if runtime_excluded(service, relative) and relative.parts:
            return
        actual = current.resolve(strict=True)
        if actual != source and source not in actual.parents:
            raise ImageRuntimeOverrideError(
                "A new program link escapes its private build."
            )
        info = actual.lstat()
        count += 1
        if count > 300000:
            raise ImageRuntimeOverrideError(
                "Image-runtime projection exceeds its entry bound."
            )
        if stat.S_ISDIR(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if key in ancestors:
                raise ImageRuntimeOverrideError(
                    "An image-runtime link forms a directory cycle."
                )
            target.mkdir(mode=0o700, exist_ok=True)
            for entry in sorted(actual.iterdir()):
                walk(
                    entry, target / entry.name, relative / entry.name, ancestors | {key}
                )
        elif stat.S_ISREG(info.st_mode):
            total += info.st_size
            if total > 8 * 1024**3:
                raise ImageRuntimeOverrideError(
                    "Image-runtime projection exceeds its byte bound."
                )
            with actual.open("rb") as incoming, target.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
            target.chmod(0o755 if info.st_mode & 0o111 else 0o644)
        else:
            raise ImageRuntimeOverrideError(
                "A private image-runtime build contains a special file."
            )

    walk(source, destination, Path(), set())


class _PrivateHandler(_PrivateBuildHandler):
    def start_process(self, name, config_dir, command, *args, env=None, **kwargs):
        root = Path(config_dir)
        if command[:2] == ["/bin/bash", "-c"] and len(command) == 3:
            expected = (
                f"{root / 'venv/bin/pip'} install -r {root / 'requirements-linux.txt'}"
            )
            if command[2] == expected:
                command = [
                    str(root / "venv/bin/python"),
                    "-m",
                    "pip",
                    "install",
                    "-r",
                    str(root / "requirements-linux.txt"),
                ]
        return super().start_process(
            name, config_dir, command, *args, env=env, **kwargs
        )


def _build(service, source, runtime, identity, cache):
    if service == "cli_debrid":
        from utils.setup import _validate_cli_debrid_source

        valid, error = _validate_cli_debrid_source(str(source))
        if not valid:
            raise ImageRuntimeOverrideError(
                error or "The CLI source import graph is incomplete."
            )
    from utils.setup import (
        setup_python_environment,
        setup_pnpm_environment,
        setup_dotnet_environment,
    )

    with tempfile.TemporaryDirectory(prefix="dumb-image-build-home-") as temporary:
        environment = (
            _node_build_env(cache, temporary)
            if service == "dumb_frontend"
            else _private_env(temporary)
        )
        environment.update(PIP_CONFIG_FILE="/dev/null", PYTHONDONTWRITEBYTECODE="1")
        handler = _PrivateHandler(environment)
        if service == "dumb_frontend":
            success, error = setup_pnpm_environment(handler, str(source))
        else:
            success, error = setup_python_environment(handler, service, str(source))
            if success and service == "zilean":
                from utils.chaptarr_installer import _prepare_dotnet_sdk

                cache.ensure()
                tools = cache.root / "dependencies/image-runtime-dotnet"
                tools.mkdir(mode=0o700, exist_ok=True)
                if (
                    not _program_immutable(
                        tools.lstat(), directory=True, trusted_uid=os.geteuid()
                    )
                    or tools.is_mount()
                ):
                    raise ImageRuntimeOverrideError(
                        "Zilean requires a private .NET build cache."
                    )
                dotnet, _version = _prepare_dotnet_sdk(tools, environment)
                environment["DUMB_DOTNET_BIN"] = dotnet
                handler.base_env.update(environment)
                success, error = setup_dotnet_environment(
                    handler, "zilean", str(source), env=environment
                )
            if success:
                prepare_python_payload(source, runtime, venv_name="venv")
        if not success:
            raise ImageRuntimeOverrideError(
                error or "The selected image-runtime program could not be built."
            )


def _probe(service, candidate, identity, cache):
    with tempfile.TemporaryDirectory(prefix="dumb-image-probe-") as temporary:
        environment = _private_env(temporary)
        environment.update(NO_UPDATE="true", PYTHONDONTWRITEBYTECODE="1")
        if service == "dumb_frontend":
            entry = candidate / ".output/server/index.mjs"
            if not entry.is_file():
                raise ImageRuntimeOverrideError(
                    "The frontend closure has no server entrypoint."
                )
            _run(["node", "--check", str(entry)], candidate, environment, timeout=30)
        else:
            python = candidate / "venv/bin/python"
            _run(
                [str(python), "-I", "-B", "-m", "pip", "check"],
                candidate,
                environment,
                timeout=30,
            )
            modules = (
                "import sqlite3,lxml.etree,flask,flask_cors,flask_login,flask_sqlalchemy"
                if service == "cli_debrid"
                else "import sqlite3"
            )
            if service == "cli_debrid":
                for name in ("config", "logs", "db_content"):
                    (Path(temporary) / name).mkdir()
                environment.update(
                    USER_CONFIG=str(Path(temporary) / "config"),
                    USER_LOGS=str(Path(temporary) / "logs"),
                    USER_DB_CONTENT=str(Path(temporary) / "db_content"),
                )
                modules += (
                    ";import sys,os;sys.path.insert(0,"
                    + repr(str(candidate))
                    + ");import utilities.settings,utilities.paths,utilities.builtin_engine;assert utilities.settings.get_config_dir()==os.environ['USER_CONFIG'];assert utilities.paths.config_dir()==os.environ['USER_CONFIG'];assert not utilities.builtin_engine.selected({})"
                )
            _run(
                [str(python), "-I", "-B", "-c", modules],
                candidate,
                environment,
                timeout=30,
            )
            if service == "zilean":
                for name in (
                    "zilean-api.runtimeconfig.json",
                    "scraper.runtimeconfig.json",
                ):
                    data = json.loads((candidate / "app" / name).read_text())
                    if data["runtimeOptions"]["tfm"] != "net10.0":
                        raise ImageRuntimeOverrideError(
                            "Zilean's compiled closure does not target its image runtime."
                        )
                runtimes = _run(
                    ["dotnet", "--list-runtimes"], candidate, environment, timeout=30
                )
                if "Microsoft.AspNetCore.App 10." not in runtimes:
                    raise ImageRuntimeOverrideError(
                        "The image has no matching ASP.NET runtime."
                    )


class _ProgramTransaction(DirectoryReleaseTransaction):
    """Replace only program entries; mutable/private leaves never move."""

    def __init__(self, service, target, *, before_digest=None):
        super().__init__(str(target), service)
        self.service = service
        paths = set(runtime_exclusions(service)) | {
            entry[0] for entry in _opaque(service, target)
        }
        self.snapshot = RuntimeRollbackSnapshot(str(target), service, sorted(paths))
        self.existed = target.exists()
        self.installed = None
        self.before_digest = before_digest
        self.retained_directories = {}
        self.created_directories = {}
        self.missing_ancestors = set()
        self._capture_retained_directories()

    @staticmethod
    def _binding(info):
        return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode)

    def _check_retained_mounts(self):
        for mount in _program_mounts():
            try:
                relative = mount.relative_to(self.target)
            except ValueError:
                continue
            if not runtime_excluded(self.service, relative):
                raise ImageRuntimeOverrideError(
                    "Retained program ancestry contains a mounted program path."
                )

    def _open_directory(self, root, relative, *, create=False):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = _program_directory(root, trusted_uid=os.geteuid())
        try:
            bindings = (
                {**self.retained_directories, **self.created_directories}
                if root == self.target
                else {}
            )
            if (
                Path() in bindings
                and self._binding(os.fstat(descriptor)) != bindings[Path()]
            ):
                raise ImageRuntimeOverrideError(
                    "Retained program ancestry changed during directory traversal."
                )
            relative_part = Path()
            for part in relative.parts:
                relative_part /= part
                try:
                    before = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                    before = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                if not _program_immutable(
                    before, directory=True, trusted_uid=os.geteuid()
                ):
                    raise ImageRuntimeOverrideError(
                        "Retained program ancestry requires real immutable controller-owned directories."
                    )
                child = os.open(part, flags, dir_fd=descriptor)
                if self._binding(before) != self._binding(os.fstat(child)):
                    os.close(child)
                    raise ImageRuntimeOverrideError(
                        "Program directory binding changed during qualification."
                    )
                if (
                    relative_part in bindings
                    and self._binding(os.fstat(child)) != bindings[relative_part]
                ):
                    os.close(child)
                    raise ImageRuntimeOverrideError(
                        "Retained program ancestry changed during directory traversal."
                    )
                os.close(descriptor)
                descriptor = child
                if create:
                    # Only the private candidate copy becomes owner-writable
                    # while missing descendants are seeded; final modes follow.
                    os.fchmod(descriptor, stat.S_IMODE(before.st_mode) | 0o700)
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    @staticmethod
    def _writable_directory(descriptor):
        return os.access(".", os.W_OK | os.X_OK, dir_fd=descriptor, effective_ids=True)

    def _read_binding(self, relative, *, require_write=False):
        try:
            descriptor = self._open_directory(self.target, relative)
        except FileNotFoundError:
            return None
        try:
            if require_write and not self._writable_directory(descriptor):
                raise ImageRuntimeOverrideError(
                    "The controller cannot safely replace program entries under a readonly parent; existing permissions were retained."
                )
            return self._binding(os.fstat(descriptor))
        finally:
            os.close(descriptor)

    def _capture_retained_directories(self):
        if not self.existed:
            return
        self._check_retained_mounts()
        parents = {Path()}
        for path in self.snapshot.persistent:
            relative = Path(path)
            if len(relative.parts) > 96:
                raise ImageRuntimeOverrideError(
                    "Retained program ancestry exceeds its depth bound."
                )
            parents.update(relative.parents)
            if len(parents) > 300000:
                raise ImageRuntimeOverrideError(
                    "Retained program ancestry exceeds its entry bound."
                )
        for relative in sorted(parents, key=lambda path: (len(path.parts), str(path))):
            observed = self._read_binding(relative, require_write=True)
            if observed is None:
                self.missing_ancestors.add(relative)
            else:
                self.retained_directories[relative] = observed

    def verify_retained_directories(self):
        self._check_retained_mounts()
        if not self.existed and not self.activated and not self.created_directories:
            if os.path.lexists(self.target):
                raise ImageRuntimeOverrideError(
                    "An unclaimed program root appeared during qualification."
                )
            return
        for relative, expected in {
            **self.retained_directories,
            **self.created_directories,
        }.items():
            if self._read_binding(relative, require_write=True) != expected:
                raise ImageRuntimeOverrideError(
                    "Retained program ancestry changed; private state and recovery evidence were preserved."
                )
        for relative in self.missing_ancestors:
            if (
                relative not in self.created_directories
                and self._read_binding(relative) is not None
            ):
                raise ImageRuntimeOverrideError(
                    "Retained program namespace changed during qualification."
                )

    def qualify_retained_directories(self):
        """Model retained ancestors, never retained contents, in a NEW candidate."""
        self.verify_retained_directories()
        validate_program_boundary(self.candidate, service_key=self.service)
        paths = [path for path in self.retained_directories if path.parts]
        for relative in paths:
            descriptor = self._open_directory(self.candidate, relative, create=True)
            os.close(descriptor)
        # Root stays private while being prepared. Its existing live mode is
        # separately bound and preserved; it is not part of the legacy hash.
        for relative in sorted(
            paths, key=lambda path: (len(path.parts), str(path)), reverse=True
        ):
            descriptor = self._open_directory(self.candidate, relative)
            try:
                os.fchmod(
                    descriptor, stat.S_IMODE(self.retained_directories[relative][-1])
                )
            finally:
                os.close(descriptor)
        # A copied readonly layout must not fail only after live entries were
        # removed. Reject unsupported write access before activation. Only a
        # disposable candidate copy is made writable so it can be discarded.
        unsupported = False
        for current, directories, _files in os.walk(self.candidate, followlinks=False):
            directories[:] = [
                name
                for name in directories
                if not runtime_excluded(
                    self.service, (Path(current) / name).relative_to(self.candidate)
                )
            ]
            relative = Path(current).relative_to(self.candidate)
            descriptor = self._open_directory(self.candidate, relative)
            try:
                if not self._writable_directory(descriptor):
                    unsupported = True
                    os.fchmod(
                        descriptor, stat.S_IMODE(os.fstat(descriptor).st_mode) | 0o700
                    )
            finally:
                os.close(descriptor)
        if unsupported:
            raise ImageRuntimeOverrideError(
                "The copied program layout is readonly for this controller; existing program and private permissions were retained."
            )

    def _below(self, relative):
        value = relative.as_posix().strip("/")
        return any(path.startswith(value + "/") for path in self.snapshot.persistent)

    def _verify_mutation_directory(self, relative):
        expected = self.created_directories.get(
            relative, self.retained_directories.get(relative)
        )
        if expected is None or self._read_binding(relative) != expected:
            raise ImageRuntimeOverrideError(
                "Retained program ancestry changed before program replacement."
            )

    def _clear(self, directory, relative=Path()):
        self._verify_mutation_directory(relative)
        for entry in list(directory.iterdir()):
            path = relative / entry.name
            if runtime_excluded(self.service, path):
                continue
            if entry.is_dir() and not entry.is_symlink() and self._below(path):
                self._clear(entry, path)
            elif entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()

    def _install(self, source, target, relative=Path()):
        self._verify_mutation_directory(relative)
        for entry in list(source.iterdir()):
            path = relative / entry.name
            destination = target / entry.name
            if runtime_excluded(self.service, path):
                raise ImageRuntimeOverrideError(
                    "A qualified override contains private or mutable input."
                )
            if entry.is_dir() and self._below(path):
                mode = stat.S_IMODE(entry.lstat().st_mode)
                source_directory = self._open_directory(self.candidate, path)
                try:
                    os.fchmod(source_directory, mode | 0o700)
                finally:
                    os.close(source_directory)
                if path in self.retained_directories:
                    if self._read_binding(path) != self.retained_directories[path]:
                        raise ImageRuntimeOverrideError(
                            "Retained program ancestry changed before replacement."
                        )
                else:
                    destination.mkdir(mode=0o700)
                    self.created_directories[path] = self._binding(destination.lstat())
                    descriptor = self._open_directory(self.target, path)
                    try:
                        self.created_directories[path] = self._binding(
                            os.fstat(descriptor)
                        )
                    finally:
                        os.close(descriptor)
                self._install(entry, destination, path)
                if path in self.created_directories:
                    if self._read_binding(path) != self.created_directories[path]:
                        raise ImageRuntimeOverrideError(
                            "A transaction-created program directory changed during installation."
                        )
                    descriptor = self._open_directory(self.target, path)
                    try:
                        os.fchmod(descriptor, mode)
                        self.created_directories[path] = self._binding(
                            os.fstat(descriptor)
                        )
                    finally:
                        os.close(descriptor)
            else:
                os.replace(entry, destination)

    def activate(self):
        self.verify_retained_directories()
        if self.existed:
            self.snapshot.capture()
        self.verify_retained_directories()
        self._write_journal("image_program_activating")
        if not self.existed:
            self.target.mkdir(mode=0o700)
            self.created_directories[Path()] = self._binding(self.target.lstat())
            descriptor = self._open_directory(self.target, Path())
            try:
                os.fchmod(descriptor, 0o755)
                self.created_directories[Path()] = self._binding(os.fstat(descriptor))
            finally:
                os.close(descriptor)
        self.activated = True
        self._clear(self.target)
        self._install(self.candidate, self.target)
        self.verify_retained_directories()
        self.installed = _hash(self.service, self.target)
        self._write_journal("image_program_activated")

    def rollback(self):
        try:
            self.verify_retained_directories()
        except (OSError, ValueError, RuntimeOriginError, ImageRuntimeOverrideError):
            self._write_journal("image_program_rollback_hold")
            return False
        if (
            self.installed is not None
            and _hash(self.service, self.target) != self.installed
        ):
            self._write_journal("image_program_rollback_hold")
            return False
        self.snapshot.persistent.update(
            entry[0] for entry in _opaque(self.service, self.target)
        )
        restored = self.snapshot.rollback() if self.existed else True
        if not self.existed:
            self._clear(self.target)
        if restored:
            # Rollback's generic projection deliberately retains declared state
            # parents. Remove ONLY transaction-owned empty additions so the old
            # visible program namespace is restored without entering state.
            for relative in sorted(
                self.created_directories,
                key=lambda path: (len(path.parts), str(path)),
                reverse=True,
            ):
                if self._read_binding(relative) != self.created_directories[relative]:
                    restored = False
                    break
                try:
                    (self.target / relative).rmdir()
                except OSError:
                    restored = False
                    break
                del self.created_directories[relative]
        if restored and self.before_digest is not None:
            restored = _hash(self.service, self.target) == self.before_digest
        if not restored:
            self._write_journal("image_program_rollback_hold")
        if restored:
            self.activated = False
            self.snapshot.commit()
            self.journal.unlink(missing_ok=True)
        return restored

    def commit(self, keep_previous=False):
        self.snapshot.commit()
        super().commit(keep_previous=keep_previous)


def _store(service, cache, candidate, selector, identity, compatibility):
    payload_digest(cache, candidate, service_key=service)
    digest = _hash(service, candidate)
    key = None
    if install_cache_enabled():
        proposed = qualified_artifact_key(
            artifact_key(service, selector, identity, compatibility), digest
        )
        try:
            cache.store_artifact(service, proposed, candidate)
            artifact = cache.artifacts / service / proposed
            if _hash(service, artifact / "files") != digest:
                cache.quarantine_path(artifact, "image-override-receipt-mismatch")
                cache.store_artifact(service, proposed, candidate)
                if _hash(service, artifact / "files") != digest:
                    raise ValueError("Stored override bytes changed.")
            key = proposed
        except (OSError, ValueError, RuntimeOriginError):
            key = None
    return key, digest


def ensure_image_runtime_override(
    service,
    config,
    *,
    force=False,
    before_activate=None,
    install_state=None,
    cache=None,
    downloader=None,
    origin=None,
    compatibility=None,
    builder=None,
    probe=None,
):
    if service == "cli_battery":
        return None
    if service not in SERVICES:
        raise ImageRuntimeOverrideError("Unsupported image-runtime override service.")
    try:
        origin = origin if origin is not None else read_runtime_origin(service)
        if origin is None:
            return None
        runtime = Path(config.get("config_dir") or origin["runtime_dir"])
        if runtime.is_symlink():
            return None
        runtime = runtime.resolve()
        # The origin describes the image's managed path. Custom native/source
        # layouts retain their existing installer and are never guessed to be
        # fresh image payloads.
        if str(runtime) != origin["runtime_dir"]:
            return None
        _validate_private_locations(service, config, runtime)
        requested_selector = selector = _selector(service, config)
        state = install_state or runtime_install_state()
        receipt = state.read(service, runtime)
        origin_changed = bool(
            receipt
            and receipt["compatibility"].get("image_origin_sha256")
            != origin["origin_sha256"]
        )
        baked = baked_payload_matches(service, runtime, origin)
        if not force and origin_changed and _baked_satisfies(selector, origin):
            if not baked:
                raise ImageRuntimeOverrideError(
                    "The new image's baked program is unavailable; preserve the old override and review runtime mounts."
                )
            return {"runtime_cache_status": "baked_new_image", "identity": None}
        accepted_target = bool(
            receipt and _matches_selector(service, receipt["selector"], selector)
        )
        selected = accepted_target and not origin_changed
        if not force and receipt is None and not baked:
            return {"runtime_cache_status": "reused_uncached", "identity": None}
        if force and receipt is None and not baked:
            raise ImageRuntimeOverrideError(
                "An untracked legacy program cannot be safely replaced as an image override; preserve its code and private files and start from the managed baked program."
            )
        if not force and receipt is None and _baked_satisfies(selector, origin):
            return {"runtime_cache_status": "baked", "identity": None}
        cache = cache or InstallCache(root=install_cache_root())
        profile = compatibility
        if profile is None:
            profile = (
                python_compatibility(
                    sys.executable, runtime, builder="image-runtime-override-v1"
                )
                if service != "dumb_frontend"
                else {
                    "system": "Linux",
                    "machine": os.uname().machine,
                    "builder": "image-runtime-override-v1",
                }
            )
            profile = {
                **profile,
                **origin_compatibility(origin),
                "build_flags": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            }
            if service == "dumb_frontend":
                node = subprocess.run(
                    [
                        "node",
                        "-p",
                        "JSON.stringify({version:process.version,abi:process.versions.modules,napi:process.versions.napi})",
                    ],
                    env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                node = json.loads(node.stdout)
                profile.update(
                    node_version=str(node["version"]),
                    node_abi=str(node["abi"]),
                    napi=str(node["napi"]),
                )
            if service == "zilean":
                dotnet = subprocess.run(
                    ["dotnet", "--list-runtimes"],
                    env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                profile.update(
                    dotnet_major=10,
                    toolchain=hashlib.sha256(dotnet.stdout.encode()).hexdigest(),
                )
        profile = {**profile, **origin_compatibility(origin)}
        state.validate_target(
            service,
            selector,
            (
                receipt["identity"]
                if selected
                else {
                    "source_kind": "commit",
                    "commit_sha": "0" * 40,
                    "version": "pending",
                }
            ),
            profile,
        )
        initial = _hash(service, runtime) if runtime.exists() else None
        private = _opaque(service, runtime)
        watched = copy.deepcopy(
            {
                key: config.get(key)
                for key in (
                    "repo_owner",
                    "repo_name",
                    "commit_sha",
                    "release_version",
                    "release_version_enabled",
                    "branch",
                    "branch_enabled",
                    "config_dir",
                    "config_file",
                    "env_copy",
                )
            }
        )

        def guard():
            _validate_private_locations(service, config, runtime)
            current = {key: config.get(key) for key in watched}
            if (
                current != watched
                or _selector(service, config) != requested_selector
                or runtime.is_symlink()
                or (runtime.exists() and _hash(service, runtime) != initial)
                or _opaque(service, runtime) != private
            ):
                raise ImageRuntimeOverrideError(
                    "Image-runtime source, program or private-input namespace changed during preparation."
                )

        client = downloader or Downloader()
        resolved = None
        source = json.loads(selector)
        moving = (
            source["kind"] == "default"
            and origin["identity"]["source_kind"] != "branch"
        ) or (
            source["kind"] == "release"
            and source["ref"] in {"latest", "nightly", "prerelease"}
        )
        use_baked = baked and (not receipt or origin_changed)
        current = (
            origin["identity"].get("package_version")
            if use_baked
            else (receipt or {}).get("identity", {}).get("version")
        )
        if moving and not force and not accepted_target:
            try:
                resolved = _resolve(client, service, selector, origin)
            except (_ReleaseUnavailable, ConnectionError, TimeoutError):
                resolved = None
            process_name = config.get("process_name") or service
            if resolved is None or hold_automatic_major(
                process_name, current, resolved["version"]
            ):
                guard()
                # A release hold cannot silently keep a fork, branch or commit.
                # Check the actual retained authority before publishing a notice.
                approved = origin["identity"] if use_baked else receipt["identity"]
                previous = (
                    approved["repository"]
                    if use_baked
                    else f"{approved.get('repo_owner', '')}/{approved.get('repo_name', '')}"
                )
                requested = f"{source['owner']}/{source['repository']}"
                if (
                    approved.get("source_kind") != "release"
                    or _canonical_repository(service, previous).casefold()
                    != requested.casefold()
                ):
                    raise ImageRuntimeOverrideError(
                        "Cannot retain the existing image program: the repository or source kind changed. Select an exact release or restore the previous source."
                    )
                if resolved is not None:
                    retain_installed_major(process_name, current, resolved["version"])
                if use_baked:
                    if (
                        not runtime.exists()
                        or initial != origin["baked_manifest_sha256"]
                    ):
                        raise ImageRuntimeOverrideError(
                            "The baked program changed during review."
                        )
                    return {"runtime_cache_status": "baked", "identity": None}
                # Keep the original receipt and all its runtime integrity checks.
                # The live source selection remains unchanged and guarded.
                selector = receipt["selector"]
                accepted_target = True
                selected = not origin_changed
        if (
            selected
            and runtime.exists()
            and initial == receipt.get("artifact_manifest_sha256")
            and receipt["compatibility"] == profile
            and not force
        ):
            guard()
            return {**receipt, "runtime_cache_status": "reused"}
        if (
            selected
            and runtime.exists()
            and initial != receipt.get("artifact_manifest_sha256")
            and not baked
        ):
            # Older configuration added this one public alias after qualification.
            # Prove all other bytes/modes against the protected receipt before
            # reconstructing a candidate from its accepted artifact/source. Never
            # rebaseline changed live bytes or allow arbitrary webroot exclusions.
            legacy_alias_only = False
            if service == "zilean":
                try:
                    legacy_alias_only = legacy_zilean_wwwroot_manifest_sha256(
                        runtime, trusted_uid=os.geteuid()
                    ) == receipt.get("artifact_manifest_sha256")
                except RuntimeOriginError:
                    pass
            if not legacy_alias_only:
                raise ImageRuntimeOverrideError(
                    "The installed override differs from both its accepted bytes and the baked image; existing files were preserved."
                )
        transaction = _ProgramTransaction(service, runtime, before_digest=initial)
        candidate = Path(transaction.prepare())
        candidate.chmod(0o700)
        restored = False
        try:
            transaction.mark_building()
            if accepted_target and not force:
                identity = dict(receipt["identity"])
            else:
                identity = resolved or _resolve(client, service, selector, origin)
                if identity.get("source_kind") == "release":
                    check_major_update(current, identity.get("version"))
            state.validate_target(service, selector, identity, profile)
            package_sha = (
                receipt.get("package_sha256")
                if accepted_target and receipt["identity"] == identity
                else None
            )
            if (
                selected
                and not force
                and receipt["compatibility"] == profile
                and receipt.get("cache_key")
                and receipt.get("artifact_manifest_sha256")
                and install_cache_enabled()
            ):
                try:
                    restored, _reason = cache.restore_artifact(
                        service, receipt["cache_key"], candidate
                    )
                    if restored:
                        payload_digest(cache, candidate, service_key=service)
                        if _hash(service, candidate) != receipt[
                            "artifact_manifest_sha256"
                        ] or _opaque(service, candidate):
                            raise ValueError(
                                "Copied override differs from its protected program receipt."
                            )
                except (OSError, ValueError, RuntimeOriginError):
                    cache.quarantine_path(
                        cache.artifacts / service / receipt["cache_key"],
                        "image-override-receipt-mismatch",
                    )
                    restored = False
                if not restored:
                    shutil.rmtree(candidate)
                    candidate.mkdir(mode=0o700)
            if not restored:
                with tempfile.TemporaryDirectory(
                    prefix="dumb-private-image-build-"
                ) as temporary:
                    source = Path(temporary) / "source"
                    source.mkdir(mode=0o700)
                    observed = {}
                    commit = identity["commit_sha"]
                    if service == "dumb_frontend":
                        slug = canonical_frontend_repository(
                            f"{identity['repo_owner']}/{identity['repo_name']}"
                        )
                        identity["repo_owner"], identity["repo_name"] = slug.split(
                            "/", 1
                        )
                    repository = identity["repo_name"]
                    success, error = client.download_and_extract(
                        f"https://github.com/{identity['repo_owner']}/{repository}/archive/{commit}.zip",
                        str(source),
                        zip_folder_name=f"{repository}-{commit}",
                        expected_sha256=package_sha,
                        cache_read=bool(package_sha),
                        verified_content_sha256=lambda digest: observed.update(
                            sha256=digest
                        ),
                    )
                    if not success:
                        raise ImageRuntimeOverrideError(
                            error or "Cannot download the accepted override source."
                        )
                    package_sha = observed.get("sha256")
                    if (
                        not isinstance(package_sha, str)
                        or re.fullmatch(r"[a-f0-9]{64}", package_sha) is None
                    ):
                        raise ImageRuntimeOverrideError(
                            "Override source byte identity was not verified."
                        )
                    (builder or _build)(service, source, runtime, identity, cache)
                    _project(service, source, candidate)
                normalize_candidate(candidate, service_key=service)
                if service == "dumb_frontend":
                    from utils.frontend_source import write_frontend_source

                    write_frontend_source(
                        candidate,
                        {
                            "repository": identity["repo_owner"]
                            + "/"
                            + identity["repo_name"],
                            "source_kind": identity["source_kind"],
                            "requested_ref": identity.get("release_tag")
                            or identity.get("branch")
                            or identity["commit_sha"],
                            "commit_sha": identity["commit_sha"],
                        },
                    )
                display = identity.get("release_tag") or (
                    (identity.get("branch") or "commit")
                    + "-"
                    + identity["commit_sha"][:8]
                )
                (candidate / "version.txt").write_text(display + "\n")
                marker = {
                    "format": 1,
                    "service": service,
                    "origin_sha256": origin["origin_sha256"],
                    "identity": identity,
                }
                (candidate / MARKER).write_text(json.dumps(marker, sort_keys=True))
                (candidate / MARKER).chmod(0o644)
            # No copied interpreter/server program is invoked before ROOT's
            # exact accepted payload hash has been checked above.
            if service == "zilean":
                prepare_zilean_webroot(candidate)
            transaction.qualify_retained_directories()
            (probe or _probe)(service, candidate, identity, cache)
            if _opaque(service, candidate):
                raise ImageRuntimeOverrideError(
                    "A probe introduced private or mutable state into an override artifact."
                )
            key, digest = _store(service, cache, candidate, selector, identity, profile)
            guard()
            if before_activate is not None:
                before_activate()
            guard()
            transaction.activate()
            if transaction.installed != digest:
                raise ImageRuntimeOverrideError(
                    "The activated program does not match its verified candidate; restoring the previous program."
                )
            saved = state.write(
                service,
                runtime,
                selector=selector,
                identity=identity,
                compatibility=profile,
                cache_key=key,
                artifact_manifest_sha256=digest,
                package_sha256=package_sha,
            )
        except Exception:
            if transaction.activated and not transaction.rollback():
                raise ImageRuntimeOverrideError(
                    "Override activation failed and program rollback is incomplete; private inputs and snapshots were preserved."
                ) from None
            raise
        finally:
            if not transaction.activated:
                transaction.abandon()
        transaction.commit()
        return {**saved, "runtime_cache_status": "restored" if restored else "built"}
    except (
        RuntimeOriginError,
        PrebuiltRuntimeError,
        OSError,
        ValueError,
        RuntimeError,
    ) as error:
        if isinstance(error, ImageRuntimeOverrideError):
            raise
        raise ImageRuntimeOverrideError(str(error)) from None


def image_runtime_override_target_status(service, config, *, downloader=None):
    """Presentation-only update check; never execute an installed program."""
    try:
        return _target_status(service, config, downloader=downloader)
    except (RuntimeOriginError, OSError, ValueError) as error:
        raise ImageRuntimeOverrideError(str(error)) from None


def image_runtime_override_preinstall_required(service, config):
    """Pure startup admission: never resolve, build, or execute a program."""
    try:
        origin = read_runtime_origin(service)
        if origin is None:
            return False
        configured = Path(config.get("config_dir") or origin["runtime_dir"])
        if (
            configured.is_symlink()
            or str(configured.resolve()) != origin["runtime_dir"]
        ):
            return False
        runtime = configured.resolve()
        _validate_private_locations(service, config, runtime)
        selector = _selector(service, config)
        receipt = runtime_install_state().read(service, runtime)
        baked = baked_payload_matches(service, runtime, origin)
        if receipt is None:
            return baked and not _baked_satisfies(selector, origin)
        if (
            receipt["compatibility"].get("image_origin_sha256")
            != origin["origin_sha256"]
        ):
            return not (baked and _baked_satisfies(selector, origin))
        if not _matches_selector(service, receipt["selector"], selector):
            return True
        recipe = receipt["compatibility"].get("build_flags")
        if recipe and recipe != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            return True
        return _hash(service, runtime) != receipt.get("artifact_manifest_sha256")
    except (OSError, ValueError, RuntimeError):
        # Let ordinary preinstall report the bounded ownership/source failure;
        # do not launch a stale UI before that decision has been made.
        return True


def _target_status(service, config, *, downloader=None):
    origin = read_runtime_origin(service)
    if origin is None:
        return None
    configured = Path(config.get("config_dir") or origin["runtime_dir"])
    if configured.is_symlink() or str(configured.resolve()) != origin["runtime_dir"]:
        return None
    _validate_private_locations(service, config, configured.resolve())
    selector = _selector(service, config)
    target = _resolve(downloader or Downloader(), service, selector, origin)
    runtime = configured.resolve()
    receipt = runtime_install_state().read(service, runtime)
    installed, current = False, None
    if (
        receipt
        and receipt["compatibility"].get("image_origin_sha256")
        == origin["origin_sha256"]
    ):
        current = receipt["identity"].get("version")
        installed = receipt["identity"].get("commit_sha") == target[
            "commit_sha"
        ] and _hash(service, runtime) == receipt.get("artifact_manifest_sha256")
    if not installed and baked_payload_matches(service, runtime, origin):
        baked = origin["identity"]
        current = baked["package_version"]
        installed = target["commit_sha"] == baked["source_commit"] or (
            target["source_kind"] == "release"
            and target.get("release_tag") == baked["requested_ref"]
        )
    return {
        "installed": installed,
        "current_version": current,
        "available_version": target["version"],
        "commit_sha": target["commit_sha"],
    }
