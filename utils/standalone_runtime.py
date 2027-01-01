"""Executable-only release adapters; application state never enters artifacts."""

from __future__ import annotations

import os
import json
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import tarfile
import zipfile
from urllib.parse import urlparse

import requests

from utils.download import Downloader
from utils.private_files import atomic_write_private_text
from utils.prebuilt_runtime import PrebuiltReleaseUnavailable


class StandaloneRuntimeError(RuntimeError):
    """A standalone executable could not be safely qualified or activated."""


class NativeReleaseUnavailable(StandaloneRuntimeError, PrebuiltReleaseUnavailable):
    """A standalone release could not be looked up for this channel."""


def _https_url(value):
    value = str(value or "")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise StandaloneRuntimeError(
            "The native release URL must use HTTPS without credentials or fragments."
        )
    return value


def _version(value):
    value = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}", value):
        raise StandaloneRuntimeError("The native release version is invalid.")
    return value


def _identity(
    service, tag, architecture, url, *, owner=None, repository=None, release=None
):
    # GitHub's authenticated release response may follow a repository rename.
    # Bind its canonical repository to the asset, not an obsolete configured alias.
    if release and release.get("html_url"):
        parsed = urlparse(str(release["html_url"]))
        parts = parsed.path.split("/")
        asset = urlparse(str(url or ""))
        asset_parts = asset.path.split("/")
        if (
            parsed.scheme == "https"
            and parsed.hostname == "github.com"
            and len(parts) >= 6
            and parts[3:5] == ["releases", "tag"]
        ):
            if (
                asset.scheme != "https"
                or asset.hostname != "github.com"
                or asset_parts[1:3] != parts[1:3]
            ):
                raise StandaloneRuntimeError(
                    "The native asset does not belong to its authoritative release repository."
                )
            owner, repository = parts[1:3]
    return {
        "source_kind": "release",
        "version": _version(tag),
        "release_tag": _version(tag),
        "architecture": architecture,
        "package_url": _https_url(url),
        "repo_owner": owner or service,
        "repo_name": repository or service,
    }


def read_native_marker(
    binary,
    *,
    service,
    selector,
    architecture,
    owner=None,
    repository=None,
    package_url=None,
    marker=None,
):
    """Legacy metadata only: never execute a service-owned installed program."""
    marker = Path(marker) if marker is not None else Path(binary).parent / "version.txt"
    try:
        version = read_native_version_marker(marker)
        if version is None:
            return None
        if selector != "latest" and version.lstrip("v") != str(selector).lstrip("v"):
            return False
    except (OSError, UnicodeError, StandaloneRuntimeError):
        return None
    url = package_url(version) if callable(package_url) else package_url
    if not url:
        return None
    return _identity(
        service, version, architecture, url, owner=owner, repository=repository
    )


def read_program_version_marker(marker):
    """Read bounded marker text, including legacy non-release markers, without following links."""
    try:
        descriptor = os.open(
            marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "rb") as handle:
            before = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_size > 512
            ):
                return None
            raw = handle.read(513)
            after = os.fstat(handle.fileno())
            if len(raw) > 512 or (
                before.st_dev,
                before.st_ino,
                before.st_mtime_ns,
                before.st_ctime_ns,
                before.st_size,
            ) != (
                after.st_dev,
                after.st_ino,
                after.st_mtime_ns,
                after.st_ctime_ns,
                after.st_size,
            ):
                return None
        return raw.decode("utf-8").strip()
    except (OSError, UnicodeError):
        return None


def read_native_version_marker(marker):
    raw = read_program_version_marker(marker)
    try:
        return _version(raw) if raw is not None else None
    except StandaloneRuntimeError:
        return None


def write_native_marker(path, version):
    atomic_write_private_text(path, _version(version))


def probe_native_version(
    candidate, identity, *, filename, arguments, required_tokens=()
):
    """Bounded configuration-free probe with verified process-group cleanup."""
    binary = Path(candidate) / filename
    with (
        tempfile.TemporaryDirectory(prefix=".native-probe-", dir=candidate) as home,
        tempfile.TemporaryFile() as output,
    ):
        environment = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": home,
            "XDG_CONFIG_HOME": home,
            "XDG_CACHE_HOME": home,
            "LC_ALL": "C",
            "LANG": "C",
        }
        process = subprocess.Popen(
            [str(binary), *arguments],
            cwd=home,
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            try:
                result = process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                raise StandaloneRuntimeError(
                    "The native release version probe timed out."
                ) from None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        output.seek(0, os.SEEK_END)
        length = output.tell()
        if length > 65536:
            raise StandaloneRuntimeError(
                "The native release version probe exceeded its output limit."
            )
        output.seek(0)
        text = output.read().decode("utf-8", errors="replace")
    expected = str(identity["version"]).lstrip("v")
    valid_output = (
        all(token in text for token in required_tokens)
        if required_tokens
        else bool(
            re.search(
                r"(?<![A-Za-z0-9.])v?" + re.escape(expected) + r"(?![A-Za-z0-9.])", text
            )
        )
    )
    if result != 0 or not valid_output:
        raise StandaloneRuntimeError(
            "The native program did not report its accepted release version."
        )


def download_native(
    candidate,
    identity,
    expected_sha,
    observe_sha,
    *,
    downloader,
    filename,
    allowed_names,
    published_sha=None,
    source_url=None,
):
    """First download is HTTPS200; cached inputs need the controller's SHA."""
    candidate = Path(candidate)
    unpack = candidate / ".download"
    unpack.mkdir(mode=0o700)
    try:
        success, error = downloader.download_and_extract(
            _https_url(source_url or identity["package_url"]),
            str(unpack),
            expected_sha256=expected_sha or published_sha,
            cache_read=bool(expected_sha),
            verified_content_sha256=observe_sha,
        )
        if not success:
            raise StandaloneRuntimeError(
                error or "The native release could not be downloaded."
            )
        matches = []
        for path in unpack.rglob("*"):
            info = path.lstat()
            if (
                stat.S_ISREG(info.st_mode)
                and not path.is_symlink()
                and allowed_names(path.name)
            ):
                if info.st_nlink != 1 or info.st_uid != os.geteuid():
                    raise StandaloneRuntimeError(
                        "The native archive executable has unsafe ownership or links."
                    )
                matches.append(path)
        if len(matches) != 1:
            raise StandaloneRuntimeError(
                "The native release did not contain one unambiguous executable."
            )
        shutil.copyfile(matches[0], candidate / filename, follow_symlinks=False)
        (candidate / filename).chmod(0o755)
    finally:
        shutil.rmtree(unpack)


def install_native_release(
    service,
    binary,
    *,
    selector,
    resolve,
    filename,
    allowed_names,
    arguments,
    process_name=None,
    legacy_identity=None,
    configuration_guard=None,
    force=False,
    install_state=None,
    cache=None,
    compatibility=None,
    downloader=None,
    published_sha=None,
    source_url=None,
    probe_tokens=(),
):
    from utils.prebuilt_runtime import install_prebuilt_runtime

    client = downloader or Downloader()
    return install_prebuilt_runtime(
        service,
        binary,
        process_name=process_name,
        selector=selector,
        resolve=resolve,
        download=lambda candidate, identity, expected, observed: download_native(
            candidate,
            identity,
            expected,
            observed,
            downloader=client,
            filename=filename,
            allowed_names=allowed_names,
            published_sha=published_sha() if callable(published_sha) else published_sha,
            source_url=source_url() if callable(source_url) else source_url,
        ),
        probe=lambda candidate, identity: probe_native_version(
            candidate,
            identity,
            filename=filename,
            arguments=arguments,
            **({"required_tokens": probe_tokens} if probe_tokens else {}),
        ),
        force=force,
        legacy_identity=legacy_identity,
        legacy_untrusted_identity=legacy_identity,
        configuration_guard=configuration_guard,
        install_state=install_state,
        cache=cache,
        compatibility=compatibility,
        single_file=True,
        filename=filename,
    )


def install_uncached_native(
    binary, *, url, version, filename, arguments, configuration_guard=None
):
    """Private operator URLs never enter download indexes or ROOT receipts."""
    from utils.prebuilt_runtime import (
        _FileReleaseTransaction,
        _file_observation,
        _runtime_path,
    )

    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.fragment:
        raise StandaloneRuntimeError("A private native download requires an HTTPS URL.")
    target = _runtime_path(binary, single_file=True)
    observed = _file_observation(target)
    parent = (target.parent.stat().st_dev, target.parent.stat().st_ino)
    transaction = _FileReleaseTransaction(target)
    candidate = Path(transaction.prepare())
    archive = transaction.root / "private-download"
    bound = 512 * 1024 * 1024
    try:
        # Do not print exceptions or URLs: an operator URL may contain secrets.
        try:
            with requests.get(url, stream=True, timeout=60) as response:
                if (
                    response.status_code != 200
                    or urlparse(response.url).scheme != "https"
                ):
                    raise StandaloneRuntimeError(
                        "The private native download was not an authoritative HTTPS200 response."
                    )
                size = 0
                with archive.open("wb") as output:
                    for chunk in response.iter_content(1024 * 1024):
                        size += len(chunk)
                        if size > bound:
                            raise StandaloneRuntimeError(
                                "The private native download exceeded its size bound."
                            )
                        output.write(chunk)
        except requests.RequestException:
            raise StandaloneRuntimeError(
                "The private native download failed."
            ) from None
        matches = []
        if zipfile.is_zipfile(archive):
            with zipfile.ZipFile(archive) as bundle:
                for entry in bundle.infolist():
                    path = Path(entry.filename)
                    if path.name != filename:
                        continue
                    if (
                        path.is_absolute()
                        or ".." in path.parts
                        or entry.is_dir()
                        or stat.S_ISLNK(entry.external_attr >> 16)
                        or entry.file_size > bound
                    ):
                        raise StandaloneRuntimeError(
                            "The private native archive contains an unsafe executable."
                        )
                    matches.append(entry)
                if len(matches) != 1:
                    raise StandaloneRuntimeError(
                        "The private native archive must contain one executable."
                    )
                with (
                    bundle.open(matches[0]) as source,
                    (candidate / filename).open("wb") as output,
                ):
                    shutil.copyfileobj(source, output)
        elif tarfile.is_tarfile(archive):
            with tarfile.open(archive, "r:*") as bundle:
                for count, entry in enumerate(bundle):
                    if count > 100000:
                        raise StandaloneRuntimeError(
                            "The private native archive exceeds its entry bound."
                        )
                    path = Path(entry.name)
                    if path.name != filename:
                        continue
                    if (
                        path.is_absolute()
                        or ".." in path.parts
                        or not entry.isfile()
                        or entry.size > bound
                    ):
                        raise StandaloneRuntimeError(
                            "The private native archive contains an unsafe executable."
                        )
                    matches.append(entry)
                if len(matches) != 1:
                    raise StandaloneRuntimeError(
                        "The private native archive must contain one executable."
                    )
                with (
                    bundle.extractfile(matches[0]) as source,
                    (candidate / filename).open("wb") as output,
                ):
                    shutil.copyfileobj(source, output)
        else:
            with archive.open("rb") as source:
                if source.read(4) != b"\x7fELF":
                    raise StandaloneRuntimeError(
                        "The private native download is not an executable or archive."
                    )
            shutil.copyfile(archive, candidate / filename)
        (candidate / filename).chmod(0o755)
        probe_native_version(
            candidate, {"version": version}, filename=filename, arguments=arguments
        )
        if configuration_guard is not None:
            configuration_guard()
        if (
            _runtime_path(binary, single_file=True) != target
            or (target.parent.stat().st_dev, target.parent.stat().st_ino) != parent
            or _file_observation(target) != observed
        ):
            raise StandaloneRuntimeError(
                "The runtime changed during private download preparation."
            )
        transaction.activate_file(candidate / filename, expected=observed)
    except Exception:
        if transaction.activated and not transaction.rollback():
            raise StandaloneRuntimeError(
                "The private runtime rollback is incomplete; preserve its recovery files."
            ) from None
        raise
    finally:
        if not transaction.activated:
            transaction.abandon()
    transaction.commit()


def install_named_native_release(
    service,
    config,
    *,
    selector=None,
    resolved_release=None,
    force=False,
    downloader=None,
    install_state=None,
    cache=None,
    compatibility=None,
):
    """Decypharr/Zurg release binaries only; source-build state stays separate."""
    if service not in {"decypharr", "zurg"}:
        raise StandaloneRuntimeError("Unsupported named native release.")
    client = downloader or Downloader()
    owner = config.get("repo_owner") or (
        "debridmediamanager" if service == "zurg" else "sirrobot01"
    )
    repository = config.get("repo_name") or (
        "zurg-testing" if service == "zurg" else "decypharr"
    )
    selected = (
        str(
            selector
            if selector is not None
            else (
                config.get("release_version")
                if config.get("release_version_enabled")
                else "latest"
            )
        ).strip()
        or "latest"
    )
    binary = Path(config["config_dir"]) / service
    architecture = client.get_architecture()
    source_selector = json.dumps(
        {"release": selected, "repo_owner": owner, "repo_name": repository},
        sort_keys=True,
        separators=(",", ":"),
    )

    def selection():
        return (
            config.get("repo_owner"),
            config.get("repo_name"),
            config.get("release_version_enabled"),
            config.get("release_version"),
            config.get("pinned_version"),
            config.get("branch_enabled"),
            config.get("branch"),
            config.get("commit_sha"),
            os.path.realpath(config["config_dir"]),
        )

    captured = selection()
    published = {}

    def guard():
        if selection() != captured:
            raise StandaloneRuntimeError(
                "The native release selection or configuration path changed during preparation."
            )

    def resolve():
        # The receipt describes the operator's channel. The tag is bound
        # by the check, even if a nightly tag includes the word nightly.
        tag = resolved_release or selected
        if not resolved_release and (
            tag == "latest" or service == "zurg" and "nightly" in tag.lower()
        ):
            tag, error = client.get_latest_release(
                owner,
                repository,
                nightly=service == "zurg" and "nightly" in selected.lower(),
            )
            if not tag:
                raise NativeReleaseUnavailable(
                    error or "The native release could not be resolved."
                )
        release, error = client.fetch_github_release_info(owner, repository, tag)
        if error or not release:
            raise NativeReleaseUnavailable(
                error or "The native release metadata is unavailable."
            )
        if resolved_release and release.get("tag_name") != resolved_release:
            raise StandaloneRuntimeError(
                "The native release changed after the update check."
            )
        arch = (
            architecture.replace("-", "_")
            .replace("amd64", "x86_64")
            .replace("aarch64", "arm64")
        )
        matches = []
        excluded_asset_markers = [
            ".sig",
            ".sha",
            "checksum",
            ".deb",
            ".rpm",
            "musl",
        ]
        if service == "zurg":
            # Zurg also publishes a vmlimit build for each platform. DUMB's
            # ordinary process configuration has no selector for that variant,
            # so prefer the standard binary instead of treating both assets as
            # an ambiguous platform match.
            excluded_asset_markers.append("vmlimit")
        for asset in release.get("assets", []):
            name = (
                str(asset.get("name") or "")
                .lower()
                .replace("-", "_")
                .replace("amd64", "x86_64")
                .replace("aarch64", "arm64")
            )
            if (
                name.startswith(service)
                and arch in name
                and not any(token in name for token in excluded_asset_markers)
            ):
                matches.append(asset)
        if len(matches) != 1:
            raise StandaloneRuntimeError(
                "No unambiguous native release asset matches this platform."
            )
        digest = str(matches[0].get("digest") or "").removeprefix("sha256:")
        if re.fullmatch(r"[a-f0-9]{64}", digest):
            published["sha256"] = digest
        return _identity(
            service,
            release.get("tag_name") or tag,
            architecture,
            matches[0].get("browser_download_url"),
            owner=owner,
            repository=repository,
            release=release,
        )

    def legacy(_binary):
        # Without a historical URL marker this is only a presentation hint.
        # Missing/unknown versions retain PUID startup but gain no ROOT receipt.
        version = read_native_version_marker(binary.parent / "version.txt")
        if version is None:
            return None
        if selected != "latest" and version.lstrip("v") != selected.lstrip("v"):
            return False
        return {
            "source_kind": "release",
            "version": version,
            "release_tag": version,
            "architecture": architecture,
            "repo_owner": owner,
            "repo_name": repository,
        }

    record = install_native_release(
        service,
        binary,
        process_name=config.get("process_name") or service.capitalize(),
        selector=source_selector,
        resolve=resolve,
        filename=service,
        allowed_names=lambda name: name == service
        or name.startswith(service + "-")
        and not name.endswith((".txt", ".md", ".json")),
        arguments=("-h",) if service == "decypharr" else ("version",),
        probe_tokens=("Usage", "-config") if service == "decypharr" else (),
        legacy_identity=legacy,
        configuration_guard=guard,
        force=force,
        install_state=install_state,
        cache=cache,
        compatibility=compatibility,
        downloader=client,
        published_sha=lambda: published.get("sha256"),
    )
    if record.get("identity"):
        write_native_marker(
            binary.parent / "version.txt", record["identity"]["version"]
        )
    return record
