from utils.global_logger import logger
from utils.apt_lock import run_locked
from utils.config_loader import CONFIG_MANAGER
from utils.versions import Versions
from utils.install_cache import INSTALL_CACHE
from utils.runtime_install_state import RuntimeInstallState
import hashlib
import os
import platform
import re
import stat
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import requests
import defusedxml.ElementTree as ET

PLEX_REQUEST_TIMEOUT = 10
PLEX_DOWNLOAD_TIMEOUT = 60
PLEX_RUNTIME_DIR = "/usr/lib/plexmediaserver"
PLEX_PACKAGE_LIMIT = 1024 * 1024 * 1024
PLEX_CHANNEL = 16
PLEX_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){2,3}(?:-[A-Za-z0-9]{1,64})?")
_PLEX_INSTALL_LOCK = threading.RLock()


class PlexInstallError(RuntimeError):
    """A bounded public installation diagnostic, never upstream secret content."""


class PlexInstaller:
    def __init__(
        self,
        *,
        config_manager=None,
        install_cache=None,
        runtime_state=None,
        runtime_dir=PLEX_RUNTIME_DIR,
        runner=None,
        http=None,
        versions=None,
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
        self.runtime_dir = Path(runtime_dir)
        if not self.runtime_dir.is_absolute() or ".." in self.runtime_dir.parts:
            raise PlexInstallError("Plex runtime path must be absolute and canonical.")
        self.run = runner if runner is not None else subprocess.run
        self.http = http if http is not None else requests
        self.versions = versions if versions is not None else Versions()

    def normalize_version(self, version):
        if version is None:
            return None
        if not isinstance(version, str) or len(version) > 128:
            raise PlexInstallError("Plex package version is invalid.")
        value = version[1:] if version.startswith("v") else version
        if not value:
            return None
        if not PLEX_VERSION.fullmatch(value):
            raise PlexInstallError("Plex package version is invalid.")
        return value

    def get_architecture(self):
        system_arch = platform.machine().lower()
        system_os = platform.system().lower()

        if system_arch in ("x86_64", "amd64") and system_os == "linux":
            return "linux-x86_64"
        elif system_arch in ("aarch64", "arm64") and system_os == "linux":
            return "linux-aarch64"
        else:
            self.logger.error(f"Unsupported architecture: {system_arch} / {system_os}")
            return None

    def get_download_info_for_version(self, version, distro="debian"):
        version = self.normalize_version(version)
        if not version or distro != "debian":
            raise PlexInstallError("A supported exact Plex Debian version is required.")
        build = self.get_architecture()
        if not build:
            raise Exception("Unsupported architecture")

        package_suffix = {"linux-x86_64": "amd64", "linux-aarch64": "arm64"}.get(build)
        if not package_suffix:
            raise Exception(f"Unsupported build for Plex package: {build}")

        file_url = (
            "https://downloads.plex.tv/plex-media-server-new/"
            f"{version}/debian/plexmediaserver_{version}_{package_suffix}.deb"
        )
        self.logger.debug(f"Using pinned Plex version URL: {file_url}")
        return version, file_url

    def get_download_info(
        self, build, distro="debian", channel=PLEX_CHANNEL, token=None
    ):
        if (
            build != self.get_architecture()
            or distro != "debian"
            or type(channel) is not int
            or channel not in {8, 16}
        ):
            raise PlexInstallError("Plex release architecture or channel is invalid.")
        url = f"https://plex.tv/downloads/details/5?build={build}&channel={channel}&distro={distro}"
        if (self.config.get("dumb") or {}).get("plex_token"):
            token = self.config.get("dumb").get("plex_token")
        if token:
            url += f"&X-Plex-Token={token}"

        self.logger.info(
            "Fetching Plex release metadata for %s, channel %s.", build, channel
        )
        try:
            response = self.http.get(
                url, headers={"User-Agent": "Mozilla/5.0"}, timeout=PLEX_REQUEST_TIMEOUT
            )
        except Exception:
            raise PlexInstallError("Plex release metadata request failed.") from None
        if response.status_code != 200:
            raise Exception(
                f"Failed to fetch version info. Status: {response.status_code}"
            )

        try:
            root = ET.fromstring(response.content)
            release = root.find(".//Release")
            if release is None:
                raise Exception("No <Release> found in version info")

            version = self.normalize_version(release.attrib.get("version"))
            package = release.find("Package")
            if package is None:
                raise Exception("No <Package> element found in <Release>")

            file_url = package.attrib.get("url")
            if not file_url:
                raise Exception("No download URL found in <Package>")

            # Reconstruct a credential-free official package URL. The release
            # metadata URL can contain a Plex token and must never enter a cache
            # identity, receipt or diagnostic.
            return self.get_download_info_for_version(version, distro)

        except ET.ParseError as e:
            raise Exception(f"Failed to parse XML: {e}")

    def _package_architecture(self):
        return {"linux-x86_64": "amd64", "linux-aarch64": "arm64"}.get(
            self.get_architecture()
        )

    def _compatibility(self):
        architecture = self._package_architecture()
        if not architecture:
            raise PlexInstallError("Unsupported Plex package architecture.")
        return {
            "system": "linux",
            "machine": self.get_architecture()[6:],
            "package_architecture": architecture,
        }

    def _selector(self):
        plex = self.config.get("plex") or {}
        dumb = self.config.get("dumb") or {}
        return {
            "pinned_version": self.normalize_version(plex.get("pinned_version")) or "",
            "channel": PLEX_CHANNEL,
            "distro": "debian",
            "authenticated": bool(dumb.get("plex_token")),
        }

    def _accepted(self):
        value = self.state.read("plex", str(self.runtime_dir))
        if value is None:
            return None
        identity = value.get("identity") or {}
        version = self.normalize_version(identity.get("version"))
        if (
            not version
            or identity.get("architecture") != self.get_architecture()
            or value.get("compatibility") != self._compatibility()
        ):
            raise PlexInstallError(
                "Retained Plex package identity is incompatible; preserve its receipt and review the selected runtime."
            )
        if (
            identity.get("package_url")
            != self.get_download_info_for_version(version)[1]
        ):
            raise PlexInstallError(
                "Retained Plex package source is inconsistent; preserve its receipt for review."
            )
        return value

    def _accept(self, version, selector, digest=None):
        if self._selector() != selector:
            raise PlexInstallError(
                "Plex source selection changed during package preparation; no package was installed."
            )
        self.state.write(
            "plex",
            str(self.runtime_dir),
            selector=selector,
            identity={
                "source_kind": "package",
                "version": version,
                "architecture": self.get_architecture(),
                "package_url": self.get_download_info_for_version(version)[1],
            },
            compatibility=self._compatibility(),
            cache_key=digest,
            package_sha256=digest,
        )

    def installed_version(self):
        """Verify the complete package's native entrypoints and dpkg identity."""
        try:
            if self.runtime_dir.is_symlink():
                return None
            directory = self.runtime_dir.lstat()
            if (
                not stat.S_ISDIR(directory.st_mode)
                or directory.st_uid not in {0, os.geteuid()}
                or directory.st_mode & 0o022
            ):
                return None
            for name in ("Plex Media Server", "Plex SQLite"):
                info = (self.runtime_dir / name).lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size <= 0
                    or info.st_uid not in {0, os.geteuid()}
                    or info.st_nlink != 1
                    or not info.st_mode & 0o111
                    or info.st_mode & 0o022
                ):
                    return None
            result = self.run(
                [str(self.runtime_dir / "Plex Media Server"), "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0 or len(result.stdout) > 256:
                return None
            version = self.normalize_version(result.stdout.strip())
            package = self.run(
                [
                    "dpkg-query",
                    "--show",
                    "--showformat=${db:Status-Status}\t${Version}\t${Architecture}",
                    "plexmediaserver",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if package.returncode != 0 or package.stdout.strip().split("\t") != [
                "installed",
                version,
                self._package_architecture(),
            ]:
                return None
            return version
        except (OSError, ValueError, PlexInstallError, subprocess.SubprocessError):
            return None

    def ensure_installed(self, *, allow_install=True):
        """Reuse a verified package, or restore the same accepted source target."""
        with _PLEX_INSTALL_LOCK:
            return self._ensure_installed(allow_install=allow_install)

    def _ensure_installed(self, *, allow_install):
        try:
            if type(allow_install) is not bool:
                raise PlexInstallError("Plex installation phase must be explicit.")
            selector = self._selector()
            accepted = self._accepted()
            current = self.installed_version()
            pin = selector["pinned_version"]
            if current and (not pin or current == pin):
                if (
                    accepted
                    and accepted["selector"] == selector
                    and accepted["identity"]["version"] != current
                ):
                    raise PlexInstallError(
                        "Installed Plex and its accepted target differ. Preserve both states and review the incomplete installation before retrying."
                    )
                if not accepted or accepted["selector"] != selector:
                    digest = (
                        accepted.get("package_sha256")
                        if accepted and accepted["identity"]["version"] == current
                        else None
                    )
                    self._accept(current, selector, digest)
                return True, None
            if not allow_install:
                raise PlexInstallError(
                    "Plex native package is not verified for the configured target. Run its installation phase while stopped before configuring it."
                )
            if (
                not current
                and not pin
                and not accepted
                and self.runtime_dir.exists()
                and any(self.runtime_dir.iterdir())
            ):
                raise PlexInstallError(
                    "An unverified partial Plex installation has no accepted target. Select an exact version or review installation evidence before retrying."
                )
            return self.install_plex_media_server(
                version=pin or None, restore_accepted=True
            )
        except Exception as error:
            return self._failure(error)

    def _cache_enabled(self):
        enabled = ((self.config.get("dumb") or {}).get("install_cache") or {}).get(
            "enabled", True
        )
        if type(enabled) is not bool:
            raise PlexInstallError("Plex installation cache setting must be boolean.")
        return enabled

    def _copy_cached(self, source, destination, expected):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(source, flags)
        with os.fdopen(descriptor, "rb") as handle, open(destination, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or not 0 < info.st_size <= PLEX_PACKAGE_LIMIT
            ):
                raise PlexInstallError("Cached Plex package identity is unsafe.")
            digest = hashlib.sha256()
            count = 0
            while chunk := handle.read(1024 * 1024):
                count += len(chunk)
                if count > PLEX_PACKAGE_LIMIT:
                    raise PlexInstallError(
                        "Cached Plex package exceeds its size bound."
                    )
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if digest.hexdigest() != expected:
            raise PlexInstallError("Cached Plex package changed while being copied.")

    def _download_package(self, url, destination):
        for _ in range(5):
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "downloads.plex.tv"
                or parsed.port not in {None, 443}
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise PlexInstallError(
                    "Plex package must come from its official HTTPS source."
                )
            with self.http.get(
                url, stream=True, timeout=PLEX_DOWNLOAD_TIMEOUT, allow_redirects=False
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    url = urljoin(url, response.headers.get("Location", ""))
                    continue
                if response.status_code != 200:
                    raise PlexInstallError("Official Plex package request failed.")
                digest = hashlib.sha256()
                count = 0
                with open(destination, "wb") as output:
                    os.fchmod(output.fileno(), 0o600)
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        count += len(chunk)
                        if count > PLEX_PACKAGE_LIMIT:
                            raise PlexInstallError(
                                "Official Plex package exceeds its size bound."
                            )
                        digest.update(chunk)
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if not count:
                    raise PlexInstallError("Official Plex package is empty.")
                return digest.hexdigest()
        raise PlexInstallError("Official Plex package redirected too many times.")

    def _verify_package(self, path, version):
        native = self.run(
            ["dpkg", "--print-architecture"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if native.stdout.strip() != self._package_architecture():
            raise PlexInstallError(
                "Plex package does not match the native package-manager architecture."
            )
        result = self.run(
            ["dpkg-deb", "--field", str(path), "Package", "Version", "Architecture"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        fields = {}
        for line in result.stdout.splitlines():
            key, separator, value = line.partition(":")
            if not separator or key in fields:
                raise PlexInstallError("Plex package metadata is malformed.")
            fields[key] = value.strip()
        if fields != {
            "Package": "plexmediaserver",
            "Version": version,
            "Architecture": self._package_architecture(),
        }:
            raise PlexInstallError(
                "Plex package name, version or architecture does not match the accepted target."
            )

    def _private_package_digest(self, path):
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or not 0 < info.st_size <= PLEX_PACKAGE_LIMIT
            ):
                raise PlexInstallError("Private Plex package identity is unsafe.")
            digest = hashlib.sha256()
            count = 0
            while chunk := handle.read(1024 * 1024):
                count += len(chunk)
                if count > PLEX_PACKAGE_LIMIT:
                    raise PlexInstallError(
                        "Private Plex package exceeds its size bound."
                    )
                digest.update(chunk)
            return digest.hexdigest()

    def _failure(self, error):
        message = (
            str(error)
            if isinstance(error, PlexInstallError)
            else f"Plex package operation failed ({type(error).__name__})."
        )
        self.logger.error(
            "%s Accepted target evidence was retained; no database rollback was attempted.",
            message,
        )
        return False, message

    def install_plex_media_server(self, version=None, *, restore_accepted=False):
        with _PLEX_INSTALL_LOCK:
            return self._install_plex_media_server(
                version, restore_accepted=restore_accepted
            )

    def _install_plex_media_server(self, version=None, *, restore_accepted=False):
        build = self.get_architecture()
        if not build:
            return False, "Unsupported architecture"

        try:
            selector = self._selector()
            accepted = self._accepted()
            if version is None and selector["pinned_version"]:
                version = selector["pinned_version"]
            if version is not None:
                version = self.normalize_version(version)
                if not version:
                    raise PlexInstallError("An exact Plex version is required.")
                if selector["pinned_version"] and version != selector["pinned_version"]:
                    raise PlexInstallError(
                        "The requested Plex package conflicts with the configured version pin."
                    )
            elif restore_accepted and accepted and accepted["selector"] == selector:
                version = accepted["identity"]["version"]
            elif restore_accepted and accepted:
                raise PlexInstallError(
                    "Plex source selection changed without an exact target. Select a pinned version or explicitly review an update; the retained accepted target was preserved."
                )
            else:
                version, _ = self.get_download_info(build)
            version, download_url = self.get_download_info_for_version(version)
            expected = (
                accepted.get("package_sha256")
                if accepted and accepted["identity"]["version"] == version
                else None
            )
            with tempfile.TemporaryDirectory(prefix="dumb-plex-package-") as directory:
                package = Path(directory) / "plexmediaserver.deb"
                hit = False
                if expected and self._cache_enabled():
                    try:
                        cached = self.cache.lookup_content(expected)
                    except OSError:
                        cached = None
                    if cached is not None:
                        try:
                            self._copy_cached(cached, package, expected)
                            hit = True
                        except (OSError, PlexInstallError):
                            self.logger.warning(
                                "Plex cached package could not be copied safely; reacquiring the same target."
                            )
                if hit:
                    digest = expected
                else:
                    digest = self._download_package(download_url, package)
                    if expected and digest != expected and restore_accepted:
                        raise PlexInstallError(
                            "Official Plex package bytes changed for the accepted version. Preserve the receipt and explicitly review an update before accepting replacement bytes."
                        )
                self._verify_package(package, version)
                if not hit and self._cache_enabled():
                    try:
                        self.cache.store_content_file(package, digest)
                    except OSError:
                        self.logger.warning(
                            "Verified Plex package could not be cached; exact version and digest will still be retained."
                        )
                # This is acceptance of verified source bytes, not an installed
                # or healthy declaration. It survives pruning and failed dpkg.
                self._accept(version, selector, digest)
                if self._private_package_digest(package) != digest:
                    raise PlexInstallError(
                        "Private Plex package changed before installation. The accepted source identity was retained."
                    )
                if self._selector() != selector:
                    raise PlexInstallError(
                        "Plex source selection changed before installation; the accepted package was not installed."
                    )
                run_locked(["dpkg", "-i", "--force-confold", str(package)], check=True)
                if self.installed_version() != version:
                    raise PlexInstallError(
                        "Plex package installation did not produce a verified native runtime. The accepted target is retained for an exact retry."
                    )
            self.logger.info(
                "Plex Media Server package %s installed and verified.", version
            )
            return True, None

        except Exception as e:
            return self._failure(e)

    def check_for_update(self, process_name, instance_name=None):
        current_version, error = self.versions.version_check(
            process_name, instance_name, "plex"
        )
        if not current_version:
            return False, f"Failed to get current Plex version: {error}"
        current_version = self.normalize_version(current_version)

        build = self.get_architecture()
        if not build:
            return False, "Unsupported architecture"

        try:
            latest_version, download_url = self.get_download_info(build)
        except Exception as e:
            return False, f"Failed to fetch latest Plex version: {e}"
        latest_version = self.normalize_version(latest_version)

        if current_version == latest_version:
            return False, "No updates available"

        return True, {
            "current_version": current_version,
            "latest_version": latest_version,
            "download_url": download_url,
        }


def perform_plex_claim(claim_token, preferences_path, logger):
    import os, uuid, hashlib, defusedxml.ElementTree as ET, requests

    if not os.path.exists(preferences_path):
        os.makedirs(os.path.dirname(preferences_path), exist_ok=True)
        with open(preferences_path, "w") as f:
            f.write('<?xml version="1.0" encoding="utf-8"?><Preferences/>')

    tree = ET.parse(preferences_path)
    root = tree.getroot()

    def get_attr(attr):
        return root.attrib.get(attr)

    def set_attr(attr, value):
        root.set(attr, value)

    if get_attr("PlexOnlineToken"):
        logger.info("Plex server already claimed.")
        return True, None

    machine_id = get_attr("MachineIdentifier") or str(uuid.uuid4())
    set_attr("MachineIdentifier", machine_id)

    processed_id = (
        get_attr("ProcessedMachineIdentifier")
        or hashlib.sha1(f"{machine_id}- Plex Media Server".encode()).hexdigest()
    )
    set_attr("ProcessedMachineIdentifier", processed_id)

    headers = {
        "X-Plex-Client-Identifier": processed_id,
        "X-Plex-Product": "Plex Media Server",
        "X-Plex-Version": "1.1",
        "X-Plex-Provides": "server",
        "X-Plex-Platform": "Linux",
        "X-Plex-Platform-Version": "1.0",
        "X-Plex-Device-Name": "PlexMediaServer",
        "X-Plex-Device": "Linux",
    }

    try:
        logger.info("Attempting to claim Plex server using token...")
        response = requests.post(
            f"https://plex.tv/api/claim/exchange?token={claim_token}",
            headers=headers,
            timeout=10,
        )
        if response.status_code != 200:
            logger.error(f"Claim failed: HTTP {response.status_code} - {response.text}")
            return False, f"Claim failed: HTTP {response.status_code}"

        auth_token = ET.fromstring(response.text).findtext("authentication-token")
        if auth_token:
            set_attr("PlexOnlineToken", auth_token)
            tree.write(preferences_path)
            logger.info("Plex server claimed successfully.")
            return True, None
        else:
            logger.warning("No authentication token found in response.")
            return False, "No authentication token found in response."
    except Exception as e:
        logger.error(f"Claim request failed: {e}")
        return False, str(e)
