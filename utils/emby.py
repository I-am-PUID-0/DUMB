"""Exact accepted Emby package inputs across disposable containers.

Emby deliberately retains DUMB's extraction policy, not dpkg registration. A
private accepted receipt is source authority, while a separate program-only
manifest verifies a completed extraction. Neither includes application data.
"""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import struct
import subprocess
import tempfile
import threading

import requests

from utils.config_loader import CONFIG_MANAGER
from utils.debian_package_inputs import (
    PackageInputError,
    copy_package,
    download_package,
    guard_program_path,
    package_digest,
    package_fields,
)
from utils.download import Downloader
from utils.global_logger import logger
from utils.install_cache import INSTALL_CACHE
from utils.runtime_install_state import RuntimeInstallState, validate_target

_LOCK = threading.RLock()
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){2,3}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_MARKER = ".dumb-package.json"


class EmbyInstallError(PackageInputError):
    pass


def _version(value):
    if not isinstance(value, str) or len(value) > 128:
        raise EmbyInstallError("An exact valid Emby package version is required.")
    result = value.removeprefix("v")
    if not _VERSION.fullmatch(result):
        raise EmbyInstallError("An exact valid Emby package version is required.")
    return result


def _trusted(path, *, directory=False, nonempty=False):
    info = path.lstat()
    if (
        (
            not stat.S_ISDIR(info.st_mode)
            if directory
            else not stat.S_ISREG(info.st_mode)
        )
        or info.st_uid not in {0, os.geteuid()}
        or info.st_mode & 0o022
        or (not directory and (info.st_nlink != 1 or (nonempty and info.st_size <= 0)))
    ):
        raise EmbyInstallError("Emby program ownership or file identity is unsafe.")
    return info


def _assembly_version(path):
    """Read a PE VERSIONINFO fixed record without executing the server."""
    info = _trusted(path, nonempty=True)
    if info.st_size > 128 * 1024 * 1024:
        raise EmbyInstallError("Emby managed assembly is oversized.")
    with open(path, "rb") as handle:
        data = handle.read(128 * 1024 * 1024 + 1)
    if data[:2] != b"MZ" or len(data) < 64:
        return None
    try:
        pe = struct.unpack_from("<I", data, 60)[0]
        if data[pe : pe + 4] != b"PE\x00\x00":
            return None
        sections = struct.unpack_from("<H", data, pe + 6)[0]
        optional_size = struct.unpack_from("<H", data, pe + 20)[0]
        optional = pe + 24
        magic = struct.unpack_from("<H", data, optional)[0]
        directory = optional + ({0x10B: 96, 0x20B: 112}[magic])
        resource_rva, resource_size = struct.unpack_from("<II", data, directory + 16)

        def offset(rva):
            for index in range(min(sections, 96)):
                section = optional + optional_size + index * 40
                _, virtual, size, raw = struct.unpack_from("<IIII", data, section + 8)
                if virtual <= rva < virtual + size:
                    result = raw + rva - virtual
                    if result < len(data):
                        return result
            raise ValueError

        start = offset(resource_rva)
        if not 0 < resource_size <= 1024 * 1024:
            return None
        block = data[start : start + resource_size]
        key = "VS_VERSION_INFO\x00".encode("utf-16-le")
        position = block.find(key)
        if position < 6 or block.find(key, position + 1) != -1:
            return None
        fixed = (position + len(key) + 3) & ~3
        if struct.unpack_from("<I", block, fixed)[0] != 0xFEEF04BD:
            return None
        high, low = struct.unpack_from("<II", block, fixed + 8)
        return _version(f"{high >> 16}.{high & 65535}.{low >> 16}.{low & 65535}")
    except (KeyError, ValueError, struct.error):
        return None


class EmbyInstaller:
    def __init__(
        self,
        *,
        config_manager=None,
        install_cache=None,
        runtime_state=None,
        runtime_dir="/opt/emby-server",
        extraction_root="/",
        runner=None,
        http=None,
        downloader=None,
    ):
        self.config = config_manager if config_manager is not None else CONFIG_MANAGER
        self.cache = install_cache if install_cache is not None else INSTALL_CACHE
        self.state = (
            runtime_state
            if runtime_state is not None
            else RuntimeInstallState(
                getattr(self.config, "file_path", "/config/dumb_config.json")
            )
        )
        self.runtime_dir = Path(runtime_dir)
        self.extraction_root = Path(extraction_root)
        for path in (self.runtime_dir, self.extraction_root):
            if not path.is_absolute() or ".." in path.parts:
                raise EmbyInstallError(
                    "Emby package paths must be absolute and canonical."
                )
        self.run = runner if runner is not None else subprocess.run
        self.http = http if http is not None else requests
        self.downloader = downloader if downloader is not None else Downloader()
        self.last_status = None

    def _selector(self):
        config = self.config.get("emby") or {}
        owner, name = config.get("repo_owner", "MediaBrowser"), config.get(
            "repo_name", "Emby.Releases"
        )
        if not all(
            isinstance(value, str) and _REPOSITORY.fullmatch(value)
            for value in (owner, name)
        ):
            raise EmbyInstallError("Emby package repository is invalid.")
        enabled = config.get("release_version_enabled", False)
        if type(enabled) is not bool:
            raise EmbyInstallError("Emby release selection must be boolean.")
        pin = config.get("release_version") if enabled else ""
        if enabled:
            _version(pin)
        return json.dumps(
            {"repo_owner": owner, "repo_name": name, "pinned_version": pin},
            sort_keys=True,
            separators=(",", ":"),
        )

    def _compatibility(self):
        architecture = {
            "aarch64": "arm64",
            "arm64": "arm64",
            "x86_64": "amd64",
            "amd64": "amd64",
        }.get(platform.machine().lower())
        if platform.system() != "Linux" or architecture is None:
            raise EmbyInstallError("Emby package architecture is unsupported.")
        return {
            "system": "linux",
            "machine": platform.machine().lower(),
            "package_architecture": architecture,
            "libc": "-".join(platform.libc_ver()),
        }

    def _identity(self, version, selector, *, url=None):
        selection = json.loads(selector)
        if selection["pinned_version"] and _version(
            selection["pinned_version"]
        ) == _version(version):
            version = selection["pinned_version"]
        architecture = self._compatibility()["package_architecture"]
        return {
            "source_kind": "package",
            "version": _version(version),
            "architecture": architecture,
            "repo_owner": selection["repo_owner"],
            "repo_name": selection["repo_name"],
            "package_url": url
            or f"https://github.com/{selection['repo_owner']}/{selection['repo_name']}/releases/download/{version}/emby-server-deb_{_version(version)}_{architecture}.deb",
        }

    def _accepted(self):
        record = self.state.read("emby", str(self.runtime_dir))
        if record and record["compatibility"] != self._compatibility():
            raise EmbyInstallError(
                "Accepted Emby package platform changed; preserve its receipt and review the target."
            )
        return record

    def _accept(self, selector, identity, digest):
        if self._selector() != selector:
            raise EmbyInstallError(
                "Emby source selection changed; no package was extracted."
            )
        validate_target("emby", selector, identity, self._compatibility())
        self.state.write(
            "emby",
            str(self.runtime_dir),
            selector=selector,
            identity=identity,
            compatibility=self._compatibility(),
            cache_key=digest,
            package_sha256=digest,
        )

    def _guard_destination(self):
        guard_program_path(
            self.runtime_dir,
            allowed_links={
                "bin/emby-ffmpeg": "/usr/bin/ffmpeg",
                "bin/ffprobe": "/usr/bin/ffprobe",
            },
        )
        if self.runtime_dir.resolve() != self.runtime_dir:
            raise EmbyInstallError(
                "Emby program destination contains a symlink; review it before replacement."
            )
        if self.runtime_dir.exists():
            _trusted(self.runtime_dir, directory=True)
        data = Path(
            (self.config.get("emby") or {}).get("config_dir") or "/emby"
        ).resolve()
        if (
            data == self.runtime_dir
            or data.is_relative_to(self.runtime_dir)
            or self.runtime_dir.is_relative_to(data)
        ):
            raise EmbyInstallError(
                "Emby appdata and disposable program paths must not overlap."
            )

    def binary_path(self):
        for relative in (
            "bin/emby-server",
            "system/EmbyServer",
            "system/EmbyServer.dll",
            "bin/EmbyServer",
        ):
            path = self.runtime_dir / relative
            if path.is_file():
                return str(path)
        return None

    def _manifest(self):
        _trusted(self.runtime_dir, directory=True)
        if (
            not self.binary_path()
            or not (self.runtime_dir / "system/dashboard-ui/index.html").is_file()
        ):
            raise EmbyInstallError("Emby executable or bundled web client is missing.")
        for helper in ("emby-ffdetect", "emby-ffmpeg", "ffprobe"):
            path = self.runtime_dir / "bin" / helper
            if not path.is_file() or not os.access(path, os.X_OK):
                raise EmbyInstallError("Emby bundled media helper is missing.")
        digest = hashlib.sha256()
        count = 0
        for directory, folders, files in os.walk(self.runtime_dir, followlinks=False):
            folders.sort()
            for name in sorted(folders + files):
                path = Path(directory) / name
                relative = path.relative_to(self.runtime_dir).as_posix()
                if relative == _MARKER:
                    continue
                count += 1
                if count > 100000:
                    raise EmbyInstallError("Emby runtime has too many program entries.")
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    target = os.readlink(path)
                    if (
                        relative in {"bin/emby-ffmpeg", "bin/ffprobe"}
                        and target
                        == {
                            "bin/emby-ffmpeg": "/usr/bin/ffmpeg",
                            "bin/ffprobe": "/usr/bin/ffprobe",
                        }[relative]
                    ):
                        continue
                    if Path(target).is_absolute() or not path.resolve().is_relative_to(
                        self.runtime_dir
                    ):
                        raise EmbyInstallError("Emby program link escapes its bundle.")
                    value = [relative, "link", target]
                elif stat.S_ISDIR(info.st_mode):
                    _trusted(path, directory=True)
                    value = [relative, "directory", stat.S_IMODE(info.st_mode)]
                else:
                    _trusted(path)
                    if relative in {
                        "bin/emby-ffmpeg",
                        "bin/ffprobe",
                        "bin/emby-ffmpeg.bak",
                        "bin/ffprobe.bak",
                    }:
                        continue
                    file_hash = hashlib.sha256()
                    if info.st_size > 1024 * 1024 * 1024:
                        raise EmbyInstallError("Emby program entry is oversized.")
                    with open(path, "rb") as handle:
                        while chunk := handle.read(1024 * 1024):
                            file_hash.update(chunk)
                    value = [
                        relative,
                        stat.S_IMODE(info.st_mode),
                        file_hash.hexdigest(),
                    ]
                digest.update(json.dumps(value, separators=(",", ":")).encode())
        return digest.hexdigest()

    def installed_version(self):
        try:
            self._guard_destination()
            marker = self.runtime_dir / _MARKER
            if marker.exists():
                if _trusted(marker).st_size > 2048:
                    return None
                value = json.loads(marker.read_text())
                if (
                    set(value) != {"version", "package_sha256", "manifest_sha256"}
                    or value["manifest_sha256"] != self._manifest()
                ):
                    return None
                accepted = self._accepted()
                if (
                    accepted
                    and accepted.get("package_sha256")
                    and value["package_sha256"] != accepted["package_sha256"]
                ):
                    return None
                return _version(value["version"])
            # A root-owned legacy assembly may establish its own version, never
            # the service-writable appdata version.txt. It cannot establish a DEB hash.
            accepted = self._accepted()
            if accepted and accepted.get("package_sha256"):
                return None
            self._manifest()
            assembly = self.runtime_dir / "system/EmbyServer.dll"
            return _assembly_version(assembly)
        except (OSError, ValueError, PackageInputError):
            return None

    def _write_marker(self, identity, digest):
        manifest = self._manifest()
        marker = self.runtime_dir / _MARKER
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.runtime_dir, prefix=".package-", delete=False
        ) as output:
            temporary = Path(output.name)
            try:
                os.fchmod(output.fileno(), 0o600)
                json.dump(
                    {
                        "version": identity["version"],
                        "package_sha256": digest,
                        "manifest_sha256": manifest,
                    },
                    output,
                    sort_keys=True,
                )
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, marker)
            finally:
                temporary.unlink(missing_ok=True)

    def _failure(self, error):
        message = (
            str(error)
            if isinstance(error, PackageInputError)
            else f"Emby package operation failed ({type(error).__name__})."
        )
        logger.error(
            "%s Accepted target evidence was retained; appdata was not rolled back.",
            message,
        )
        return False, message

    def _guard_restore_conflict(self, accepted):
        try:
            evidence = _assembly_version(self.runtime_dir / "system/EmbyServer.dll")
        except (OSError, ValueError, PackageInputError):
            evidence = None
        if evidence:

            def components(value):
                parts = tuple(int(item) for item in _version(value).split("."))
                return parts + (0,) * (4 - len(parts))

            if components(evidence) > components(accepted["identity"]["version"]):
                raise EmbyInstallError(
                    "A newer Emby program version is present but its installation is not verified. Preserve the accepted target and review the newer state before restoring an older package."
                )

    def ensure_installed(self, *, allow_install=True):
        with _LOCK:
            try:
                if type(allow_install) is not bool:
                    raise EmbyInstallError("Emby installation phase must be explicit.")
                selector, accepted = self._selector(), self._accepted()
                self._guard_destination()
                current = self.installed_version()
                selection = json.loads(selector)
                pin = (
                    _version(selection["pinned_version"])
                    if selection["pinned_version"]
                    else ""
                )
                same_repository = not accepted or all(
                    accepted["identity"].get(key) == selection[key]
                    for key in ("repo_owner", "repo_name")
                )
                if current and (not pin or pin == current) and same_repository:
                    if (
                        accepted
                        and accepted["selector"] == selector
                        and accepted["identity"]["version"] != current
                    ):
                        raise EmbyInstallError(
                            "Emby runtime differs from its accepted target; preserve incomplete installation evidence."
                        )
                    if not accepted or accepted["selector"] != selector:
                        identity = self._identity(current, selector)
                        digest = (
                            accepted.get("package_sha256")
                            if accepted and accepted["identity"] == identity
                            else None
                        )
                        self._accept(selector, identity, digest)
                    self.last_status = "reused"
                    return True, None
                if not allow_install:
                    raise EmbyInstallError(
                        "Emby native package is not verified. Run the installation phase while stopped before configuring it."
                    )
                if (
                    not current
                    and not accepted
                    and not pin
                    and self.runtime_dir.exists()
                    and any(self.runtime_dir.iterdir())
                ):
                    raise EmbyInstallError(
                        "Unverified partial Emby runtime has no accepted target. Select an exact release before repair."
                    )
                return self.install_emby_server(restore_accepted=True)
            except Exception as error:
                return self._failure(error)

    def install_emby_server(self, version=None, *, restore_accepted=False):
        with _LOCK:
            try:
                if type(restore_accepted) is not bool:
                    raise EmbyInstallError(
                        "Emby package restoration mode must be explicit."
                    )
                selector, accepted = self._selector(), self._accepted()
                self._guard_destination()
                selection = json.loads(selector)
                raw_tag = version
                explicit_target = version is not None
                pin = (
                    _version(selection["pinned_version"])
                    if selection["pinned_version"]
                    else ""
                )
                if version is not None:
                    version = _version(version)
                    if pin and version != pin:
                        raise EmbyInstallError(
                            "Requested Emby target conflicts with the configured release pin."
                        )
                elif pin:
                    version = pin
                elif restore_accepted and accepted:
                    if accepted["selector"] != selector:
                        raise EmbyInstallError(
                            "Emby source selection changed without an exact release. Review an explicit update; the old receipt was preserved."
                        )
                    version = accepted["identity"]["version"]
                else:
                    raw_tag, _ = self.downloader.get_latest_release(
                        repo_owner=selection["repo_owner"],
                        repo_name=selection["repo_name"],
                    )
                    version = _version(raw_tag)
                identity = self._identity(raw_tag or version, selector)
                if restore_accepted and not explicit_target and not pin and accepted:
                    self._guard_restore_conflict(accepted)
                if (
                    accepted
                    and accepted["selector"] == selector
                    and accepted["identity"]["version"] == version
                ):
                    identity = accepted["identity"]
                validate_target("emby", selector, identity, self._compatibility())
                enabled = (
                    (self.config.get("dumb") or {}).get("install_cache") or {}
                ).get("enabled", True)
                if type(enabled) is not bool:
                    raise EmbyInstallError(
                        "Emby package cache setting must be boolean."
                    )
                expected = (
                    accepted.get("package_sha256")
                    if accepted and accepted["identity"] == identity
                    else None
                )
                with tempfile.TemporaryDirectory(
                    prefix="dumb-emby-package-"
                ) as temporary:
                    package = Path(temporary) / "emby.deb"
                    hit = False
                    if expected and enabled:
                        cached = self.cache.lookup_content(expected)
                        if cached is not None:
                            try:
                                copy_package(cached, package, expected)
                                hit = True
                            except (OSError, PackageInputError):
                                package.unlink(missing_ok=True)
                    digest = (
                        expected
                        if hit
                        else download_package(
                            self.http,
                            identity["package_url"],
                            package,
                            allowed_hosts={
                                "github.com",
                                "release-assets.githubusercontent.com",
                                "objects.githubusercontent.com",
                                "emby.media",
                            },
                            headers=self.downloader.get_headers(),
                        )
                    )
                    if expected and digest != expected and restore_accepted:
                        raise EmbyInstallError(
                            "Official Emby bytes changed for the accepted version. Explicitly review an update before accepting replacements."
                        )
                    if package_fields(self.run, package) != {
                        "Package": "emby-server",
                        "Version": version,
                        "Architecture": self._compatibility()["package_architecture"],
                    }:
                        raise EmbyInstallError(
                            "Emby package name, version or architecture does not match its target."
                        )
                    native = self.run(
                        ["dpkg", "--print-architecture"],
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if native.stdout.strip() != identity["architecture"]:
                        raise EmbyInstallError(
                            "Emby package does not match the package-manager architecture."
                        )
                    # Prove all archive paths before extraction; appdata and
                    # arbitrary roots are not part of the accepted package input.
                    stage = Path(temporary) / "stage"
                    stage.mkdir(mode=0o700)
                    self.run(
                        ["dpkg-deb", "-x", str(package), str(stage)],
                        check=True,
                        timeout=120,
                    )
                    self._validate_stage(stage)
                    if not hit and enabled:
                        try:
                            self.cache.store_content_file(package, digest)
                        except OSError:
                            logger.warning(
                                "Emby package cache write failed; exact accepted source evidence will still be retained."
                            )
                    self._accept(selector, identity, digest)
                    if (
                        package_digest(package) != digest
                        or self._selector() != selector
                    ):
                        raise EmbyInstallError(
                            "Private Emby input or source selection changed before extraction."
                        )
                    self._guard_destination()
                    # Remove the completion marker first. A failed/partial
                    # extraction must not appear installed merely from one DLL.
                    (self.runtime_dir / _MARKER).unlink(missing_ok=True)
                    self.run(
                        ["dpkg-deb", "-x", str(package), str(self.extraction_root)],
                        check=True,
                        timeout=120,
                    )
                    self._write_marker(identity, digest)
                    if self.installed_version() != version:
                        raise EmbyInstallError(
                            "Emby package extraction did not produce a verified complete program bundle."
                        )
                    for relative in (
                        "usr/lib/systemd/system/emby-server.service",
                        "lib/systemd/system/emby-server.service",
                    ):
                        (self.extraction_root / relative).unlink(missing_ok=True)
                    self.last_status = "restored" if hit else "downloaded"
                    return True, None
            except Exception as error:
                return self._failure(error)

    @staticmethod
    def _validate_stage(stage):
        allowed = {
            "etc/emby-server.conf",
            "etc/init/emby-server.conf",
            "etc/firewalld/services/emby-server.xml",
            "usr/lib/systemd/system/emby-server.service",
            "usr/lib/systemd/system/emby-server@.service",
            "lib/systemd/system/emby-server.service",
            "lib/systemd/system/emby-server@.service",
            "usr/share/doc/emby-server/changelog.gz",
            "usr/share/doc/emby-server/copyright",
        }
        parents = {str(parent) for item in allowed for parent in Path(item).parents}
        parents.add("opt")
        count = 0
        for directory, folders, files in os.walk(stage, followlinks=False):
            for name in folders + files:
                count += 1
                path = Path(directory) / name
                relative = path.relative_to(stage).as_posix()
                info = path.lstat()
                inside = relative == "opt/emby-server" or relative.startswith(
                    "opt/emby-server/"
                )
                if count > 100000 or (
                    not inside and relative not in allowed and relative not in parents
                ):
                    raise EmbyInstallError(
                        "Emby package contains a path outside its program bundle."
                    )
                if stat.S_ISLNK(info.st_mode):
                    if (
                        not inside
                        or Path(os.readlink(path)).is_absolute()
                        or not path.resolve().is_relative_to(stage / "opt/emby-server")
                    ):
                        raise EmbyInstallError(
                            "Emby archive link escapes its program bundle."
                        )
                elif stat.S_ISDIR(info.st_mode):
                    _trusted(path, directory=True)
                elif stat.S_ISREG(info.st_mode):
                    _trusted(path)
                else:
                    raise EmbyInstallError(
                        "Emby package contains a special program entry."
                    )
