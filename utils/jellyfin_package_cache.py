"""Signed APT DEB sets; program files and dpkg databases remain disposable."""

import json
import os
from pathlib import Path
import platform
import re
import shlex
import stat
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

import requests

from utils.apt_lock import apt_lock
from utils.config_loader import CONFIG_MANAGER
from utils.debian_package_inputs import (
    PackageInputError,
    copy_package,
    download_package,
    guard_program_path,
    package_digest,
    package_fields,
)
from utils.global_logger import logger
from utils.install_cache import INSTALL_CACHE
from utils.runtime_install_state import (
    RuntimeInstallState,
    validate_target,
    validate_packages,
)

_LOCK = threading.RLock()
_CORE = frozenset({"jellyfin", "jellyfin-server", "jellyfin-web"})
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+:~_-]{0,127}")
_APT_SECURITY = [
    "-o",
    "APT::Get::AllowUnauthenticated=false",
    "-o",
    "Acquire::AllowInsecureRepositories=false",
    "-o",
    "Acquire::AllowDowngradeToInsecureRepositories=false",
]


class JellyfinInstallError(PackageInputError):
    pass


def _version(value):
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise JellyfinInstallError(
            "An exact valid Jellyfin Debian package version is required."
        )
    return value


class JellyfinPackageInstaller:
    def __init__(
        self,
        *,
        config_manager=None,
        install_cache=None,
        runtime_state=None,
        runtime_dir="/usr/lib/jellyfin",
        web_dir="/usr/share/jellyfin/web",
        system_root="/",
        runner=None,
        http=None,
    ):
        self.logger = logger
        self.config = config_manager if config_manager is not None else CONFIG_MANAGER
        self.cache = install_cache if install_cache is not None else INSTALL_CACHE
        self.state = (
            runtime_state
            if runtime_state is not None
            else RuntimeInstallState(
                getattr(self.config, "file_path", "/config/dumb_config.json")
            )
        )
        self.runtime_dir, self.web_dir, self.system_root = (
            Path(runtime_dir),
            Path(web_dir),
            Path(system_root),
        )
        for path in (self.runtime_dir, self.web_dir, self.system_root):
            if not path.is_absolute() or ".." in path.parts:
                raise JellyfinInstallError(
                    "Jellyfin paths must be absolute and canonical."
                )
        self.run = runner if runner is not None else subprocess.run
        self.http = http if http is not None else requests
        self.last_status = None

    def _selector(self):
        pin = (self.config.get("jellyfin") or {}).get("pinned_version")
        if pin is None:
            pin = ""
        if not isinstance(pin, str):
            raise JellyfinInstallError("Jellyfin version pin must be text.")
        return json.dumps(
            {"pinned_version": _version(pin) if pin else ""},
            sort_keys=True,
            separators=(",", ":"),
        )

    def _compatibility(self):
        release = platform.freedesktop_os_release()
        architecture = {
            "aarch64": "arm64",
            "arm64": "arm64",
            "x86_64": "amd64",
            "amd64": "amd64",
        }.get(platform.machine().lower())
        if (
            platform.system() != "Linux"
            or architecture is None
            or release.get("ID") not in {"debian", "ubuntu"}
        ):
            raise JellyfinInstallError("Jellyfin APT platform is unsupported.")
        return {
            "system": "linux",
            "machine": platform.machine().lower(),
            "package_architecture": architecture,
            "libc": "-".join(platform.libc_ver()),
            "abi": "-".join(
                release.get(key, "unknown")
                for key in ("ID", "VERSION_ID", "VERSION_CODENAME")
            ),
        }

    def _accepted(self):
        record = self.state.read("jellyfin", str(self.runtime_dir))
        if record and record["compatibility"] != self._compatibility():
            raise JellyfinInstallError(
                "Accepted Jellyfin platform changed. Preserve its receipt and review the target."
            )
        return record

    def _accept(self, selector, version, packages):
        if self._selector() != selector:
            raise JellyfinInstallError(
                "Jellyfin source selection changed; no packages were installed."
            )
        identity = {
            "source_kind": "package",
            "version": _version(version),
            "architecture": self._compatibility()["package_architecture"],
        }
        validate_target("jellyfin", selector, identity, self._compatibility())
        self.state.write(
            "jellyfin",
            str(self.runtime_dir),
            selector=selector,
            identity=identity,
            compatibility=self._compatibility(),
            packages=packages,
        )

    def _installed_package(self, name, *, architecture=None):
        result = self.run(
            [
                "dpkg-query",
                "--show",
                "--showformat=${db:Status-Status}\t${Version}\t${Architecture}",
                name,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        parts = result.stdout.strip().split("\t")
        if (
            result.returncode
            or len(parts) != 3
            or parts[0] != "installed"
            or parts[2] not in {"all", self._compatibility()["package_architecture"]}
            or (architecture is not None and parts[2] != architecture)
        ):
            return None
        return _version(parts[1])

    @staticmethod
    def _program_file(path):
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid in {0, os.geteuid()}
            and info.st_nlink == 1
            and info.st_size > 0
            and not info.st_mode & 0o022
        )

    def installed_version(self):
        try:
            self._guard_destination()
            for directory in (self.runtime_dir, self.web_dir):
                info = directory.lstat()
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_uid not in {0, os.geteuid()}
                    or info.st_mode & 0o022
                ):
                    return None
            binary = self.runtime_dir / "bin/jellyfin"
            if not all(
                self._program_file(path)
                for path in (
                    binary,
                    self.runtime_dir / "bin/jellyfin.dll",
                    self.web_dir / "index.html",
                )
            ) or not os.access(binary, os.X_OK):
                return None
            versions = {self._installed_package(name) for name in _CORE}
            if len(versions) != 1 or None in versions:
                return None
            version = versions.pop()
            verification = self.run(
                ["dpkg", "--verify", "jellyfin-server", "jellyfin-web"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if verification.returncode or verification.stdout.strip():
                return None
            native = self.run(
                [str(binary), "--version"], capture_output=True, text=True, timeout=15
            )
            if not self.native_version_matches(native, version):
                return None
            ffmpeg = self.system_root / "usr/lib/jellyfin-ffmpeg/ffmpeg"
            if not ffmpeg.is_file():
                ffmpeg = self.system_root / "usr/bin/ffmpeg"
            if not ffmpeg.is_file() or not os.access(ffmpeg, os.X_OK):
                return None
            probe = self.run(
                [str(ffmpeg), "-version"], capture_output=True, text=True, timeout=15
            )
            return version if probe.returncode == 0 else None
        except (OSError, ValueError, PackageInputError, subprocess.SubprocessError):
            return None

    def _guard_destination(self):
        triplet = {"arm64": "aarch64-linux-gnu", "amd64": "x86_64-linux-gnu"}[
            self._compatibility()["package_architecture"]
        ]
        allocator = self.system_root / "usr/lib" / triplet / "libjemalloc.so.2"
        # The official package installs this one architecture-specific alias
        # to its signed distro dependency, not an arbitrary external path.
        if (
            self.runtime_dir / "libjemalloc.so"
        ).is_symlink() and not self._program_file(allocator):
            raise JellyfinInstallError(
                "Jellyfin's packaged allocator target is unavailable or unsafe."
            )
        guard_program_path(
            self.runtime_dir,
            allowed_links={
                "bin/jellyfin-web": str(self.web_dir),
                "libjemalloc.so": str(allocator),
            },
        )
        guard_program_path(self.web_dir)
        for path in (self.runtime_dir, self.web_dir):
            if path.resolve() != path:
                raise JellyfinInstallError(
                    "Jellyfin program destination contains a symlink; review it before replacement."
                )
        data = Path(
            (self.config.get("jellyfin") or {}).get("config_dir") or "/jellyfin"
        ).resolve()
        if any(
            data == path or data.is_relative_to(path) or path.is_relative_to(data)
            for path in (self.runtime_dir, self.web_dir)
        ):
            raise JellyfinInstallError(
                "Jellyfin appdata and disposable program paths must not overlap."
            )

    @staticmethod
    def native_version_matches(result, version):
        expected = re.match(r"(?:[0-9]+:)?([0-9]+(?:\.[0-9]+){1,3})", version)
        output = (result.stdout + result.stderr).strip()
        # Jellyfin's CommandLineParser reports its successful --version path
        # on stderr with exit 1. Accept only that exact canonical version line,
        # never a general failing executable or additional error diagnostics.
        return bool(
            expected
            and result.returncode in {0, 1}
            and len(output) <= 256
            and re.fullmatch(
                r"Jellyfin\.Server\s+" + re.escape(expected.group(1)) + r"(?:\.0){0,2}",
                output,
            )
        )

    def ensure_installed(self, *, allow_install=True):
        with _LOCK:
            try:
                if type(allow_install) is not bool:
                    raise JellyfinInstallError(
                        "Jellyfin installation phase must be explicit."
                    )
                selector, accepted = self._selector(), self._accepted()
                self._guard_destination()
                current = self.installed_version()
                pin = json.loads(selector)["pinned_version"]
                if current and (not pin or current == pin):
                    if (
                        accepted
                        and accepted["selector"] == selector
                        and accepted["identity"]["version"] != current
                    ):
                        raise JellyfinInstallError(
                            "Jellyfin native packages differ from the accepted target. Preserve incomplete installation evidence."
                        )
                    if not accepted or accepted["selector"] != selector:
                        packages = (
                            accepted.get("packages")
                            if accepted and accepted["identity"]["version"] == current
                            else None
                        )
                        self._accept(selector, current, packages)
                    self.last_status = "reused"
                    return True, None
                if not allow_install:
                    raise JellyfinInstallError(
                        "Jellyfin native packages are not verified. Run installation while stopped before configuring it."
                    )
                if (
                    not current
                    and not accepted
                    and not pin
                    and self.runtime_dir.exists()
                    and any(self.runtime_dir.iterdir())
                ):
                    raise JellyfinInstallError(
                        "An unverified partial Jellyfin runtime has no accepted target. Select an exact version before repair."
                    )
                return self.install_jellyfin_server(restore_accepted=True)
            except Exception as error:
                return self._failure(error)

    def _failure(self, error):
        message = (
            str(error)
            if isinstance(error, PackageInputError)
            else f"Jellyfin package operation failed ({type(error).__name__})."
        )
        logger.error(
            "%s Accepted source evidence was retained; no appdata or dpkg database rollback was attempted.",
            message,
        )
        return False, message

    def _guard_restore_conflict(self, accepted):
        for name in sorted(_CORE):
            result = self.run(
                [
                    "dpkg-query",
                    "--show",
                    "--showformat=${db:Status-Status}\t${Version}\t${Architecture}",
                    name,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            parts = result.stdout.strip().split("\t")
            if (
                result.returncode
                or len(parts) != 3
                or parts[0] in {"not-installed", "unknown"}
                or parts[2]
                not in {"all", self._compatibility()["package_architecture"]}
            ):
                continue
            evidence = _version(parts[1])
            comparison = self.run(
                [
                    "dpkg",
                    "--compare-versions",
                    evidence,
                    "gt",
                    accepted["identity"]["version"],
                ],
                timeout=10,
            )
            if comparison.returncode == 0:
                raise JellyfinInstallError(
                    "A newer Jellyfin package version is present but the native installation is not verified. Preserve its state before restoring an older accepted target."
                )
            if comparison.returncode != 1:
                raise JellyfinInstallError(
                    "Jellyfin package version evidence could not be compared safely."
                )

    def download_and_install_jellyfin_gpg_key(self):
        directory = self.system_root / "etc/apt/keyrings"
        directory.mkdir(parents=True, exist_ok=True)
        response = self.http.get(
            "https://repo.jellyfin.org/jellyfin_team.gpg.key", timeout=30
        )
        if response.status_code != 200 or not 0 < len(response.content) <= 1024 * 1024:
            raise JellyfinInstallError(
                "Official Jellyfin repository key request failed."
            )
        self.run(
            ["gpg", "--dearmor", "--yes", "-o", str(directory / "jellyfin.gpg")],
            input=response.content,
            check=True,
            capture_output=True,
            timeout=30,
        )

    def _prepare_repository(self):
        self.download_and_install_jellyfin_gpg_key()
        release = platform.freedesktop_os_release()
        source = self.system_root / "etc/apt/sources.list.d/jellyfin.sources"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            f"Types: deb\nURIs: https://repo.jellyfin.org/{release['ID']}\nSuites: {release['VERSION_CODENAME']}\nComponents: main\nArchitectures: {self._compatibility()['package_architecture']}\nSigned-By: {self.system_root / 'etc/apt/keyrings/jellyfin.gpg'}\n"
        )
        self.run(
            ["apt-get", *_APT_SECURITY, "update"],
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def _prepare_packages(self, directory, version, accepted):
        """Only successful signed APT downloads create initial SHA authority."""
        with apt_lock():
            self._prepare_repository()
            if version is None:
                policy = self.run(
                    ["apt-cache", "policy", "jellyfin"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                match = re.search(
                    r"^\s*Candidate:\s*(\S+)\s*$", policy.stdout, re.MULTILINE
                )
                version = _version(match.group(1) if match else None)
            targets = [f"{name}={_version(version)}" for name in sorted(_CORE)]
            archives = directory / "apt-archives"
            archives.mkdir(mode=0o700)
            (archives / "partial").mkdir(mode=0o700)
            options = [
                "apt-get",
                *_APT_SECURITY,
                "-o",
                f"Dir::Cache::archives={archives}",
                "-o",
                "APT::Sandbox::User=root",
                "--download-only",
                "--reinstall",
                "--allow-downgrades",
                "-y",
            ]
            printed = self.run(
                [*options, "--print-uris", "install", *targets],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            addresses = {}
            for line in printed.stdout.splitlines():
                if not line.startswith("'"):
                    continue
                fields = shlex.split(line)
                if (
                    len(fields) != 4
                    or Path(fields[1]).name != fields[1]
                    or not fields[1].endswith(".deb")
                ):
                    raise JellyfinInstallError(
                        "APT package download descriptor is malformed."
                    )
                addresses[fields[1]] = fields[0]
            self.run(
                [*options, "install", *targets],
                check=True,
                capture_output=True,
                text=True,
                timeout=600,
            )
            rows = {
                row["name"]: row
                for row in (accepted or {}).get("packages") or []
                if row["name"] not in _CORE
            }
            paths = {}
            for package in sorted(archives.glob("*.deb")):
                fields = package_fields(self.run, package)
                if package.name not in addresses:
                    raise JellyfinInstallError(
                        "APT package lacks its authenticated download descriptor."
                    )
                name = fields["Package"]
                rows[name] = {
                    "name": name,
                    "version": fields["Version"],
                    "architecture": fields["Architecture"],
                    "url": addresses[package.name],
                    "sha256": package_digest(package),
                }
                paths[name] = package
            if not _CORE.issubset(paths) or any(
                rows[name]["version"] != version for name in _CORE
            ):
                raise JellyfinInstallError(
                    "APT did not prepare the complete exact Jellyfin server/web package set."
                )
            return version, sorted(rows.values(), key=lambda row: row["name"]), paths

    def _private_packages(self, directory, rows, paths, enabled):
        for row in rows:
            if row["name"] in paths:
                continue
            package = directory / (row["name"] + ".deb")
            cached = self.cache.lookup_content(row["sha256"]) if enabled else None
            if cached is not None:
                try:
                    copy_package(cached, package, row["sha256"])
                except (OSError, PackageInputError):
                    package.unlink(missing_ok=True)
            if not package.exists():
                digest = download_package(
                    self.http,
                    row["url"],
                    package,
                    allowed_hosts={urlsplit(row["url"]).hostname},
                    authenticated_digest=True,
                )
                if digest != row["sha256"]:
                    raise JellyfinInstallError(
                        "Accepted Jellyfin package bytes changed. Preserve the receipt and review an explicit update."
                    )
            if package_fields(self.run, package) != {
                "Package": row["name"],
                "Version": row["version"],
                "Architecture": row["architecture"],
            }:
                raise JellyfinInstallError(
                    "Jellyfin cached package control identity changed."
                )
            paths[row["name"]] = package

    def _install_packages(self, directory, rows, paths, selector):
        selected = {}
        for row in rows:
            if package_digest(paths[row["name"]]) != row["sha256"]:
                raise JellyfinInstallError(
                    "Private Jellyfin package changed before installation."
                )
            current = self._installed_package(row["name"])
            if row["name"] not in _CORE and current:
                # Do not downgrade newer image-owned shared FFmpeg/libraries.
                comparison = self.run(
                    ["dpkg", "--compare-versions", current, "ge", row["version"]],
                    timeout=10,
                )
                if comparison.returncode == 0:
                    continue
            selected[row["name"]] = row
        # dpkg processes normal Depends after unpack, but Pre-Depends must be
        # configured before the consumer is even unpacked (e.g. sudo-common).
        # Respect edges within the authenticated closure instead of forcing
        # dependencies or allowing APT to fetch unrecorded replacement inputs.
        dependencies = {}
        for name in selected:
            result = self.run(
                ["dpkg-deb", "--field", str(paths[name]), "Depends", "Pre-Depends"],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if len(result.stdout) > 65536:
                raise JellyfinInstallError(
                    "Jellyfin package dependency metadata exceeds its bound."
                )
            from email.parser import Parser

            fields = Parser().parsestr(result.stdout)
            dependencies[name] = set()
            for field in ("Depends", "Pre-Depends"):
                for group in fields.get(field, "").split(","):
                    if not group.strip():
                        continue
                    alternatives = [
                        re.match(r"\s*([a-z0-9][a-z0-9+.-]*)", item)
                        for item in group.split("|")
                    ]
                    choices = [match.group(1) for match in alternatives if match]
                    # Already installed external providers remain the native
                    # package manager's responsibility; it will fail closed if
                    # the base no longer satisfies them. Never guess/fetch one.
                    matching = next(
                        (item for item in choices if item in selected), None
                    )
                    if field == "Pre-Depends":
                        matching = self._predependency(group, selected)
                    if matching and matching != name:
                        dependencies[name].add(matching)
        remaining = set(selected)
        batches = []
        while remaining:
            ready = sorted(
                name for name in remaining if not dependencies[name] & remaining
            )
            if not ready:
                raise JellyfinInstallError(
                    "Accepted Jellyfin package dependencies contain an unresolved cycle; no package was installed."
                )
            batches.append(ready)
            remaining.difference_update(ready)
        with apt_lock():
            for ready in batches:
                for name in ready:
                    if package_digest(paths[name]) != selected[name]["sha256"]:
                        raise JellyfinInstallError(
                            "Private Jellyfin package changed before its installation batch."
                        )
                if self._selector() != selector:
                    raise JellyfinInstallError(
                        "Jellyfin source selection changed before an installation batch."
                    )
                self.run(
                    [
                        "dpkg",
                        "-i",
                        "--force-confold",
                        *(str(paths[name]) for name in ready),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )

    def _predependency(self, group, selected):
        choices = []
        for alternative in group.split("|"):
            match = re.fullmatch(
                r"\s*([a-z0-9][a-z0-9+.-]*)(?::(?:any|native|[a-z0-9_-]+))?(?:\s*\((<<|<=|=|>=|>>)\s*([A-Za-z0-9.+:~_-]+)\))?\s*",
                alternative,
            )
            if match is None:
                raise JellyfinInstallError(
                    "Accepted Jellyfin package predependency cannot be safely ordered."
                )
            name, operator, required = match.groups()
            current = self._installed_package(name)
            if current and (
                not operator
                or self.run(
                    ["dpkg", "--compare-versions", current, operator, required],
                    timeout=10,
                ).returncode
                == 0
            ):
                return None
            if name in selected and (
                not operator
                or self.run(
                    [
                        "dpkg",
                        "--compare-versions",
                        selected[name]["version"],
                        operator,
                        required,
                    ],
                    timeout=10,
                ).returncode
                == 0
            ):
                choices.append(name)
        if not choices:
            raise JellyfinInstallError(
                "Accepted Jellyfin package predependency is unavailable; no package was installed."
            )
        return choices[0]

    def _verify_installed_packages(self, rows):
        for row in rows:
            current = self._installed_package(
                row["name"], architecture=row["architecture"]
            )
            if (
                not current
                or (row["name"] in _CORE and current != row["version"])
                or (
                    row["name"] not in _CORE
                    and self.run(
                        ["dpkg", "--compare-versions", current, "ge", row["version"]],
                        timeout=10,
                    ).returncode
                    != 0
                )
            ):
                raise JellyfinInstallError(
                    "Jellyfin package closure is not completely installed/configured at its accepted versions."
                )

    def install_jellyfin_server(self, version=None, *, restore_accepted=False):
        with _LOCK:
            try:
                if type(restore_accepted) is not bool:
                    raise JellyfinInstallError(
                        "Jellyfin package restoration mode must be explicit."
                    )
                selector, accepted = self._selector(), self._accepted()
                self._guard_destination()
                pin = json.loads(selector)["pinned_version"]
                explicit_target = version is not None
                if version is not None:
                    version = _version(version)
                    if pin and version != pin:
                        raise JellyfinInstallError(
                            "Requested Jellyfin package conflicts with the configured pin."
                        )
                elif pin:
                    version = pin
                elif restore_accepted and accepted:
                    if accepted["selector"] != selector:
                        raise JellyfinInstallError(
                            "Jellyfin source selection changed without an exact target. Review an explicit update; the accepted receipt was preserved."
                        )
                    version = accepted["identity"]["version"]
                if restore_accepted and not explicit_target and not pin and accepted:
                    self._guard_restore_conflict(accepted)
                enabled = (
                    (self.config.get("dumb") or {}).get("install_cache") or {}
                ).get("enabled", True)
                if type(enabled) is not bool:
                    raise JellyfinInstallError(
                        "Jellyfin package cache setting must be boolean."
                    )
                reusable = (
                    restore_accepted
                    and accepted
                    and accepted["identity"]["version"] == version
                    and accepted.get("packages")
                )
                with tempfile.TemporaryDirectory(
                    prefix="dumb-jellyfin-packages-"
                ) as temporary:
                    directory = Path(temporary)
                    if reusable:
                        rows, paths = accepted["packages"], {}
                    else:
                        version, rows, paths = self._prepare_packages(
                            directory, version, accepted
                        )
                    identity = {
                        "source_kind": "package",
                        "version": version,
                        "architecture": self._compatibility()["package_architecture"],
                    }
                    validate_target(
                        "jellyfin", selector, identity, self._compatibility()
                    )
                    self._validate_rows(rows, version)
                    self._private_packages(directory, rows, paths, enabled)
                    if enabled:
                        for row in rows:
                            try:
                                self.cache.store_content_file(
                                    paths[row["name"]], row["sha256"]
                                )
                            except OSError:
                                logger.warning(
                                    "Jellyfin cache write failed; exact package identities will still be retained."
                                )
                    self._accept(selector, version, rows)
                    self._guard_destination()
                    if self._selector() != selector:
                        raise JellyfinInstallError(
                            "Jellyfin source selection changed before installation."
                        )
                    self._install_packages(directory, rows, paths, selector)
                    self._verify_installed_packages(rows)
                    expected_web = self.runtime_dir / "bin/jellyfin-web"
                    if (
                        not expected_web.exists()
                        and not expected_web.is_symlink()
                        and self.web_dir.is_dir()
                    ):
                        expected_web.symlink_to(self.web_dir)
                    if self.installed_version() != version:
                        raise JellyfinInstallError(
                            "Jellyfin install did not produce verified matching native server/web packages and media helpers."
                        )
                    self.last_status = "restored" if reusable else "downloaded"
                    return True, None
            except Exception as error:
                return self._failure(error)

    def _validate_rows(self, rows, version):
        validate_packages("jellyfin", rows)
        if not rows:
            raise JellyfinInstallError("Accepted Jellyfin package set is empty.")
        if any(
            row["architecture"]
            not in {"all", self._compatibility()["package_architecture"]}
            for row in rows
        ):
            raise JellyfinInstallError(
                "Accepted Jellyfin package set has a foreign architecture."
            )
        by_name = {row["name"]: row for row in rows}
        if not _CORE.issubset(by_name) or any(
            by_name[name]["version"] != version for name in _CORE
        ):
            raise JellyfinInstallError(
                "Accepted Jellyfin package set lacks the matching exact core triplet."
            )
