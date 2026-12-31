"""Exact accepted prebuilt programs, separate from application state.

Directory releases use the existing journaled transaction. Mixed-state services
replace only their executable, and native probes always run a private copy.
"""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import ssl
import stat
import sysconfig
import tempfile

import requests

from utils.major_updates import (
    MajorUpdateRequired,
    check_major_update,
    retain_installed_major,
)
from utils.install_cache import InstallCache, install_cache_enabled, install_cache_root
from utils.runtime_artifacts import (
    artifact_key,
    canonical_digest,
    normalize_candidate,
    observation_digest,
    payload_digest,
    qualified_artifact_key,
    runtime_install_state,
)
from utils.runtime_install_state import RuntimeInstallState
from utils.transactional_install import (
    DirectoryReleaseTransaction,
    RuntimeRollbackSnapshot,
)


class PrebuiltRuntimeError(RuntimeError):
    """Preparation failed without authorizing a different runtime or data restore."""


class PrebuiltReleaseUnavailable(PrebuiltRuntimeError):
    """A release lookup failed, not an invalid or unverified candidate."""


def prebuilt_compatibility():
    userspace = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        if line.startswith(("ID=", "VERSION_ID=")):
            name, value = line.split("=", 1)
            userspace[name] = value.strip('"')
    triple = sysconfig.get_config_var("MULTIARCH") or ""
    libraries = sorted(
        {
            path.name
            for directory in (Path("/usr/lib") / triple, Path("/lib") / triple)
            for pattern in ("libicuuc.so.*", "libstdc++.so.*")
            for path in directory.glob(pattern)
        }
    )
    return {
        "system": platform.system(),
        "machine": platform.machine().lower(),
        "libc": ":".join(platform.libc_ver()),
        "builder": "prebuilt-artifact-v1",
        "abi": canonical_digest(
            {
                "userspace": userspace,
                "openssl": ssl.OPENSSL_VERSION,
                "native_libraries": libraries,
            }
        ),
    }


def _stat_identity(info):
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


def _file_observation(path):
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise PrebuiltRuntimeError(
                "The runtime executable has unsafe type/link metadata."
            )
        digest = hashlib.sha256()
        count = 0
        while block := os.read(descriptor, 1024 * 1024):
            count += len(block)
            if count > 2 * 1024**3:
                raise PrebuiltRuntimeError(
                    "The runtime executable exceeds its size bound."
                )
            digest.update(block)
        if _stat_identity(before) != _stat_identity(os.fstat(descriptor)):
            raise PrebuiltRuntimeError(
                "The runtime executable changed during observation."
            )
        return (_stat_identity(before), digest.hexdigest())
    finally:
        os.close(descriptor)


def _copy_regular(source, destination, *, mode=0o755):
    source_fd = os.open(
        source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    )
    try:
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PrebuiltRuntimeError(
                "Runtime copy source is not a regular unlinked file."
            )
        with os.fdopen(
            os.open(
                destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            ),
            "wb",
        ) as output:
            with os.fdopen(os.dup(source_fd), "rb") as input_file:
                total = 0
                while block := input_file.read(1024 * 1024):
                    total += len(block)
                    if total > 2 * 1024**3:
                        raise PrebuiltRuntimeError(
                            "Runtime copy exceeds its size bound."
                        )
                    output.write(block)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        if _stat_identity(info) != _stat_identity(os.fstat(source_fd)):
            raise PrebuiltRuntimeError("Runtime copy source changed while copying.")
    finally:
        os.close(source_fd)


def _runtime_path(value, *, single_file):
    configured = Path(os.path.abspath(value))
    if configured.is_symlink():
        raise PrebuiltRuntimeError("The managed runtime cannot be a symbolic link.")
    target = configured.resolve()
    if target == Path("/") or target == target.parent:
        raise PrebuiltRuntimeError("Invalid managed runtime path.")
    if target.exists():
        info = target.lstat()
        expected_type = stat.S_ISREG if single_file else stat.S_ISDIR
        if not expected_type(info.st_mode):
            raise PrebuiltRuntimeError("The managed runtime changed its type.")
    if not single_file:
        current = target.parent
        while True:
            if current.exists():
                info = current.stat()
                sticky_tmp = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
                if info.st_uid not in {0, os.geteuid()} or (
                    info.st_mode & 0o022 and not sticky_tmp
                ):
                    raise PrebuiltRuntimeError(
                        "A managed program directory requires controller-owned parent directories."
                    )
            if current.parent == current:
                break
            current = current.parent
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


class _FileReleaseTransaction:
    """Replace only a binary; never move the containing application directory."""

    def __init__(self, target):
        self.target = target
        self.temporary = tempfile.TemporaryDirectory(prefix="dumb-prebuilt-")
        self.root = Path(self.temporary.name)
        self.candidate = self.root / "candidate"
        self.candidate.mkdir(mode=0o700)
        self.previous = self.root / "previous"
        self.activated = False
        self.installed = None
        self.old_info = None
        parent = target.parent.stat()
        self.parent_identity = (parent.st_dev, parent.st_ino)

    def prepare(self):
        return str(self.candidate)

    def mark_building(self):
        pass

    def activate_file(self, source, *, expected, expected_parent=None):
        parent = self.target.parent
        parent_before = parent.stat()
        expected_parent = (
            self.parent_identity if expected_parent is None else expected_parent
        )
        if (parent_before.st_dev, parent_before.st_ino) != expected_parent:
            raise PrebuiltRuntimeError("The runtime parent changed before activation.")
        old = _file_observation(self.target)
        if old != expected:
            raise PrebuiltRuntimeError("The runtime changed before activation.")
        if old is not None:
            self.old_info = self.target.lstat()
            _copy_regular(
                self.target, self.previous, mode=stat.S_IMODE(self.old_info.st_mode)
            )
            if _file_observation(self.target) != old:
                raise PrebuiltRuntimeError("The old runtime changed before activation.")
        name = f".dumb-runtime-{secrets.token_hex(16)}"
        descriptor = os.open(
            parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        try:
            if (parent_before.st_dev, parent_before.st_ino) != (
                os.fstat(descriptor).st_dev,
                os.fstat(descriptor).st_ino,
            ):
                raise PrebuiltRuntimeError(
                    "The runtime parent changed before activation."
                )
            destination_fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=descriptor,
            )
            try:
                with (
                    open(source, "rb") as input_file,
                    os.fdopen(destination_fd, "wb") as output,
                ):
                    shutil.copyfileobj(input_file, output)
                    output.flush()
                    os.fchmod(output.fileno(), 0o755)
                    os.fsync(output.fileno())
                if (
                    _file_observation(self.target) != old
                    or parent.stat().st_ino != parent_before.st_ino
                ):
                    raise PrebuiltRuntimeError("The runtime changed before activation.")
                os.replace(
                    name, self.target.name, src_dir_fd=descriptor, dst_dir_fd=descriptor
                )
                self.activated = True
                self.installed = _file_observation(self.target)
                os.fsync(descriptor)
            finally:
                try:
                    os.unlink(name, dir_fd=descriptor)
                except FileNotFoundError:
                    pass
        finally:
            os.close(descriptor)

    def rollback(self):
        if _file_observation(self.target) != self.installed:
            return False
        if self.previous.exists():
            name = self.target.parent / f".dumb-rollback-{secrets.token_hex(16)}"
            _copy_regular(self.previous, name, mode=stat.S_IMODE(self.old_info.st_mode))
            if os.geteuid() == 0:
                os.chown(
                    name,
                    self.old_info.st_uid,
                    self.old_info.st_gid,
                    follow_symlinks=False,
                )
            os.replace(name, self.target)
        else:
            self.target.unlink()
        self.activated = False
        return True

    def commit(self):
        self.temporary.cleanup()

    def abandon(self):
        self.temporary.cleanup()


class _BazarrProgramTransaction(DirectoryReleaseTransaction):
    """Keep PUID helper data in place, including across interrupted updates.

    Only program entries enter the rollback snapshot. A crash can leave a
    partial program and its snapshot for review; the ROOT receipt then holds
    startup instead of treating the partial program as a new accepted target.
    """

    def __init__(self, target, cache):
        super().__init__(str(target), "bazarr")
        self.snapshot = RuntimeRollbackSnapshot(str(target), "bazarr", ["bin"])
        self.cache = cache
        self.existed = target.exists()
        self.installed = None

    def activate(self):
        if (self.candidate / "bin").exists() or (self.candidate / "bin").is_symlink():
            raise PrebuiltRuntimeError(
                "The qualified Bazarr payload cannot contain mutable helpers."
            )
        if self.existed:
            self.snapshot.capture()
        self._write_journal("bazarr_program_activating")
        self.activated = True
        self.target.mkdir(mode=0o755, exist_ok=True)
        for entry in list(self.target.iterdir()):
            if entry.name == "bin":
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        for entry in list(self.candidate.iterdir()):
            os.replace(entry, self.target / entry.name)
        self.target.chmod(0o755)
        self.installed = payload_digest(self.cache, self.target, service_key="bazarr")
        self._write_journal("bazarr_program_activated")

    def rollback(self):
        if (
            self.installed is not None
            and payload_digest(self.cache, self.target, service_key="bazarr")
            != self.installed
        ):
            self._write_journal("bazarr_program_rollback_hold")
            return False
        restored = self.snapshot.rollback() if self.existed else True
        if not self.existed:
            for entry in list(self.target.iterdir()):
                if entry.name == "bin":
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            try:
                self.target.rmdir()
            except OSError:
                pass
        if restored:
            self.activated = False
            self.snapshot.commit()
            self.journal.unlink(missing_ok=True)
        return restored

    def commit(self, keep_previous=False):
        self.snapshot.commit()
        super().commit(keep_previous=keep_previous)


def _cache_payload(cache, service, root, selector, identity, compatibility):
    digest = payload_digest(cache, root, service_key=service)
    key = None
    if install_cache_enabled():
        proposed = qualified_artifact_key(
            artifact_key(service, selector, identity, compatibility), digest
        )
        try:
            cache.store_artifact(service, proposed, root)
            stored = cache.artifacts / service / proposed
            if payload_digest(cache, stored / "files", service_key=service) != digest:
                cache.quarantine_path(stored, "prebuilt-receipt-mismatch")
                cache.store_artifact(service, proposed, root)
                if (
                    payload_digest(cache, stored / "files", service_key=service)
                    != digest
                ):
                    raise ValueError("Stored prebuilt artifact changed.")
            key = proposed
        except (OSError, ValueError):
            key = None
    return key, digest


_MOVING_RELEASES = ("latest", "prerelease", "nightly", "")


def _release_selection(selector):
    """Separate just the active release field from its source and profile."""
    if not isinstance(selector, str):
        return None, None
    if not selector.startswith("{"):
        return selector, None
    try:
        source = json.loads(selector)
    except ValueError:
        return None, None
    if not isinstance(source, dict):
        return None, None
    # Arr uses pin for the native channel and release for GitHub releases.
    # AltMount and Traefik use version; all other fields must still agree.
    if "pin" in source and not source.get("release"):
        field = "pin"
    elif source.get("pin"):
        return None, None
    else:
        field = "release" if "release" in source else "version"
    release = source.pop(field, None)
    if not isinstance(release, str):
        return None, None
    return release, (field, source)


def _accepted_pin(receipt, release, compatibility):
    identity = receipt["identity"]
    return bool(
        release not in _MOVING_RELEASES
        and identity.get("source_kind") == "release"
        and any(
            release.removeprefix("v") == identity.get(key, "").removeprefix("v")
            for key in ("version", "release_tag")
        )
        and receipt["compatibility"] == compatibility
        and receipt.get("artifact_manifest_sha256")
    )


def install_prebuilt_runtime(
    service_key,
    runtime_path,
    *,
    selector,
    resolve,
    download,
    process_name=None,
    probe,
    force=False,
    before_activate=None,
    legacy_identity=None,
    legacy_untrusted_identity=None,
    configuration_guard=None,
    install_state=None,
    cache=None,
    compatibility=None,
    single_file=False,
    filename=None,
):
    """Callbacks operate on private candidates; no service data enters artifacts.

    ``download`` must report SHA-256 of authoritative HTTPS200 bytes on an
    unbound first install, or enforce the provided accepted package SHA on reuse.
    ``legacy_identity`` receives a private copy, never an installed executable.
    """
    target = _runtime_path(runtime_path, single_file=single_file)
    state = install_state or runtime_install_state()
    cache = cache or InstallCache(root=install_cache_root())
    compatibility = compatibility or prebuilt_compatibility()
    receipt = state.read(service_key, target)
    selected = receipt is not None and receipt["selector"] == selector
    resolved = None
    release, source = _release_selection(selector)
    if receipt and not force and not selected and release in _MOVING_RELEASES:
        previous, previous_source = _release_selection(receipt["selector"])
        same_source = previous is not None and previous_source == source
        try:
            resolved = dict(resolve())
        except (
            PrebuiltReleaseUnavailable,
            ConnectionError,
            TimeoutError,
            requests.ConnectionError,
            requests.Timeout,
        ):
            # A failed lookup after unpinning must not strand a verified program.
            # Never treat a change of repository, channel or profile as an unpin.
            if not same_source or not _accepted_pin(receipt, previous, compatibility):
                raise
            selected = True
        else:
            selected = retain_installed_major(
                process_name or service_key,
                receipt["identity"].get("version"),
                resolved.get("version"),
            )
            if selected and not same_source:
                raise PrebuiltRuntimeError(
                    "The new release source requires a major upgrade; review it before switching."
                )
        if selected:
            # Preserve the original receipt and every byte/configuration check.
            selector = receipt["selector"]
    name = filename or target.name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
        raise PrebuiltRuntimeError("Invalid runtime executable name.")

    def observe():
        if single_file:
            return _file_observation(target)
        if not target.exists():
            return None
        mutable = target / "bin"
        mutable_identity = None
        if service_key == "bazarr" and os.path.lexists(mutable):
            info = mutable.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise PrebuiltRuntimeError(
                    "Bazarr's mutable bin must be a directory, never a symlink."
                )
            mutable_identity = (info.st_dev, info.st_ino)
        return (
            _stat_identity(target.lstat()),
            observation_digest(cache, target, service_key=service_key),
            mutable_identity,
        )

    observed = observe()
    parent_identity = (target.parent.stat().st_dev, target.parent.stat().st_ino)

    def unchanged():
        if configuration_guard is not None:
            configuration_guard()
        if (
            _runtime_path(runtime_path, single_file=single_file) != target
            or (target.parent.stat().st_dev, target.parent.stat().st_ino)
            != parent_identity
            or observe() != observed
        ):
            raise PrebuiltRuntimeError(
                "The runtime or selected configuration changed during preparation."
            )

    transaction = (
        _FileReleaseTransaction(target)
        if single_file
        else (
            _BazarrProgramTransaction(target, cache)
            if service_key == "bazarr"
            else DirectoryReleaseTransaction(str(target), service_key)
        )
    )
    candidate = Path(transaction.prepare())
    candidate.chmod(0o700)
    activated = False
    try:
        transaction.mark_building()
        if (
            not force
            and single_file
            and target.exists()
            and receipt is None
            and legacy_untrusted_identity is not None
        ):
            legacy = legacy_untrusted_identity(target)
            if legacy is not False:
                unchanged()
                return {"identity": legacy, "runtime_cache_status": "reused_uncached"}
        # Existing programs are copied first. Even mixed-state writable parents
        # cannot cause the controller to execute their installed path directly.
        program_present = target.exists() and (
            service_key != "bazarr"
            or any(entry.name != "bin" for entry in target.iterdir())
        )
        if (
            not force
            and program_present
            and (selected or receipt is None and legacy_identity and not single_file)
        ):
            if single_file:
                _copy_regular(target, candidate / name)
            else:
                payload_digest(cache, target, service_key=service_key)
                shutil.copytree(
                    target,
                    candidate,
                    dirs_exist_ok=True,
                    symlinks=True,
                    ignore=(
                        (
                            lambda directory, names: (
                                ["bin"]
                                if Path(directory) == target and "bin" in names
                                else []
                            )
                        )
                        if service_key == "bazarr"
                        else None
                    ),
                )
            current_digest = payload_digest(cache, candidate, service_key=service_key)
            if selected and receipt.get("artifact_manifest_sha256"):
                if current_digest != receipt["artifact_manifest_sha256"]:
                    raise PrebuiltRuntimeError(
                        "Installed program differs from its accepted runtime receipt."
                    )
                if receipt["compatibility"] == compatibility:
                    unchanged()
                    return {**receipt, "runtime_cache_status": "reused"}
            elif single_file:
                # A writable application parent can replace even a root-owned
                # filename. Unknown legacy bytes retain PUID-only startup,
                # never controller execution or new executable authority.
                legacy = (
                    legacy_untrusted_identity(target)
                    if legacy_untrusted_identity is not None
                    else None
                )
                if legacy:
                    unchanged()
                    return {
                        "identity": legacy,
                        "runtime_cache_status": "reused_uncached",
                    }
                raise PrebuiltRuntimeError(
                    "The legacy executable has no controller receipt; preserve it for review."
                )
            elif legacy_identity is not None:
                identity = legacy_identity(
                    candidate / name if single_file else candidate
                )
                if identity:
                    RuntimeInstallState.validate_target(
                        service_key, selector, identity, compatibility
                    )
                    probe(candidate, identity)
                    key, digest = _cache_payload(
                        cache, service_key, candidate, selector, identity, compatibility
                    )
                    unchanged()
                    saved = state.write(
                        service_key,
                        target,
                        selector=selector,
                        identity=identity,
                        compatibility=compatibility,
                        cache_key=key,
                        artifact_manifest_sha256=digest,
                    )
                    return {**saved, "runtime_cache_status": "reused"}
            shutil.rmtree(candidate)
            candidate.mkdir(mode=0o700)
        identity = (
            dict(receipt["identity"])
            if selected and not force
            else resolved or dict(resolve())
        )
        if force:
            check_major_update(
                (receipt or {}).get("identity", {}).get("version"),
                identity.get("version"),
            )
        RuntimeInstallState.validate_target(
            service_key, selector, identity, compatibility
        )
        package_sha = (
            receipt.get("package_sha256")
            if selected and receipt["identity"] == identity
            else None
        )
        restored = False
        if (
            not force
            and selected
            and receipt["compatibility"] == compatibility
            and receipt.get("cache_key")
            and receipt.get("artifact_manifest_sha256")
            and install_cache_enabled()
        ):
            try:
                restored, _reason = cache.restore_artifact(
                    service_key, receipt["cache_key"], candidate
                )
                if (
                    restored
                    and payload_digest(cache, candidate, service_key=service_key)
                    != receipt["artifact_manifest_sha256"]
                ):
                    raise ValueError(
                        "Copied artifact differs from controller-pinned program bytes."
                    )
                if (
                    restored
                    and service_key == "bazarr"
                    and os.path.lexists(candidate / "bin")
                ):
                    raise ValueError(
                        "A Bazarr artifact unexpectedly includes mutable helper data."
                    )
            except (OSError, ValueError):
                cache.quarantine_path(
                    cache.artifacts / service_key / receipt["cache_key"],
                    "prebuilt-receipt-mismatch",
                )
                restored = False
            if not restored:
                shutil.rmtree(candidate)
                candidate.mkdir(mode=0o700)
        if not restored:
            captured = {}
            expected_package_sha = package_sha
            download(
                candidate,
                identity,
                package_sha,
                lambda digest: captured.update(sha256=digest),
            )
            package_sha = captured.get("sha256")
            if (
                not isinstance(package_sha, str)
                or re.fullmatch(r"[a-f0-9]{64}", package_sha) is None
            ):
                raise PrebuiltRuntimeError(
                    "The downloaded package byte identity was not verified."
                )
            if expected_package_sha and package_sha != expected_package_sha:
                raise PrebuiltRuntimeError(
                    "The downloaded package differs from the accepted package bytes."
                )
            if single_file and set(item.name for item in candidate.iterdir()) != {name}:
                raise PrebuiltRuntimeError(
                    "A binary artifact must contain only its selected executable."
                )
            normalize_candidate(candidate, service_key=service_key)
        # Restore authority is checked BEFORE any native executable is run.
        if service_key == "bazarr" and os.path.lexists(candidate / "bin"):
            raise PrebuiltRuntimeError(
                "Mutable Bazarr helper data cannot enter a qualified program payload."
            )
        probe(candidate, identity)
        if service_key == "bazarr" and os.path.lexists(candidate / "bin"):
            raise PrebuiltRuntimeError(
                "The Bazarr probe unexpectedly created mutable helper data."
            )
        key, digest = _cache_payload(
            cache, service_key, candidate, selector, identity, compatibility
        )
        unchanged()
        if before_activate is not None:
            before_activate()
        unchanged()
        if single_file:
            transaction.activate_file(
                candidate / name, expected=observed, expected_parent=parent_identity
            )
        else:
            candidate.chmod(0o755)
            transaction.activate()
        activated = True
        saved = state.write(
            service_key,
            target,
            selector=selector,
            identity=identity,
            compatibility=compatibility,
            cache_key=key,
            artifact_manifest_sha256=digest,
            package_sha256=package_sha,
        )
    except Exception as error:
        if transaction.activated and not transaction.rollback():
            raise PrebuiltRuntimeError(
                "Runtime activation failed and rollback is incomplete; preserve recovery files."
            ) from error
        if isinstance(error, (PrebuiltRuntimeError, MajorUpdateRequired)):
            raise
        raise PrebuiltRuntimeError(str(error)) from error
    finally:
        if not transaction.activated:
            transaction.abandon()
    if activated:
        transaction.commit()
    return {**saved, "runtime_cache_status": "restored" if restored else "built"}
