"""Bounded private copies of authenticated package inputs, not runtime state.

The caller supplies the trust anchor (an official HTTPS download, authenticated
APT transaction, or controller-private accepted digest). A mutable cache is never
that authority. Package installation policy remains in each service adapter.
"""

import hashlib
import os
from pathlib import Path
import stat
from urllib.parse import urljoin, urlsplit

PACKAGE_LIMIT = 1024 * 1024 * 1024


class PackageInputError(RuntimeError):
    pass


def guard_program_path(root, *, allowed_links=None):
    """A program repair must never follow a data mount or escaped old link."""
    root = Path(root)
    if root.resolve() != root:
        raise PackageInputError("Program destination contains a symlink.")
    if not root.exists():
        return
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid not in {0, os.geteuid()}
        or info.st_mode & 0o022
    ):
        raise PackageInputError("Program destination ownership or mode is unsafe.")
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        inventory = handle.read(4 * 1024 * 1024 + 1)
    if len(inventory) > 4 * 1024 * 1024:
        raise PackageInputError("Program mount inventory exceeds its bound.")
    for line in inventory.splitlines():
        fields = line.split()
        if len(fields) < 6:
            raise PackageInputError("Program mount inventory is unavailable.")
        target = fields[4]
        for encoded, decoded in (
            (r"\040", " "),
            (r"\011", "\t"),
            (r"\012", "\n"),
            (r"\134", "\\"),
        ):
            target = target.replace(encoded, decoded)
        if root in Path(target).parents:
            raise PackageInputError(
                "Program destination contains a nested mount; keep appdata separate."
            )
    count = 0
    for directory, folders, files in os.walk(root, followlinks=False):
        for name in folders + files:
            count += 1
            if count > 100000:
                raise PackageInputError("Program destination has too many entries.")
            path = Path(directory) / name
            if path.is_symlink():
                relative = path.relative_to(root).as_posix()
                if (allowed_links or {}).get(relative) == os.readlink(path):
                    continue
                if not path.resolve().is_relative_to(root):
                    raise PackageInputError(
                        "Existing program link escapes its bundle; preserve it before repair."
                    )


def _reader(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = os.fdopen(descriptor, "rb")
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not 0 < info.st_size <= PACKAGE_LIMIT
    ):
        handle.close()
        raise PackageInputError("Package input is not a bounded regular file.")
    return handle


def package_digest(path):
    with _reader(path) as source:
        digest = hashlib.sha256()
        count = 0
        while chunk := source.read(1024 * 1024):
            count += len(chunk)
            if count > PACKAGE_LIMIT:
                raise PackageInputError("Package input exceeds its size bound.")
            digest.update(chunk)
        return digest.hexdigest()


def copy_package(source, destination, expected):
    """Hash the private copy; never execute/extract the mutable cache object."""
    with _reader(source) as handle, open(destination, "xb") as output:
        os.fchmod(output.fileno(), 0o600)
        digest = hashlib.sha256()
        count = 0
        while chunk := handle.read(1024 * 1024):
            count += len(chunk)
            if count > PACKAGE_LIMIT:
                raise PackageInputError("Package input exceeds its size bound.")
            output.write(chunk)
            digest.update(chunk)
        output.flush()
        os.fsync(output.fileno())
    if digest.hexdigest() != expected:
        Path(destination).unlink(missing_ok=True)
        raise PackageInputError("Package input changed while being copied.")


def download_package(
    http, url, destination, *, allowed_hosts, headers=None, authenticated_digest=False
):
    """HTTPS only; credentials are never forwarded onto release asset CDNs."""
    origin = urlsplit(url).hostname
    for _ in range(6):
        parsed = urlsplit(url)
        if (
            parsed.scheme
            not in ({"http", "https"} if authenticated_digest else {"https"})
            or parsed.hostname not in allowed_hosts
            or parsed.port
            not in ({None, 80, 443} if authenticated_digest else {None, 443})
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise PackageInputError("Package download left its official HTTPS source.")
        request_headers = headers if parsed.hostname == origin else {}
        with http.get(
            url,
            headers=request_headers or {},
            stream=True,
            timeout=60,
            allow_redirects=False,
        ) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                url = urljoin(url, response.headers.get("Location", ""))
                continue
            if response.status_code != 200:
                raise PackageInputError("Official package download failed.")
            count = 0
            digest = hashlib.sha256()
            with open(destination, "xb") as output:
                os.fchmod(output.fileno(), 0o600)
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    count += len(chunk)
                    if count > PACKAGE_LIMIT:
                        raise PackageInputError(
                            "Package download exceeds its size bound."
                        )
                    output.write(chunk)
                    digest.update(chunk)
                output.flush()
                os.fsync(output.fileno())
            if not count:
                raise PackageInputError("Official package download is empty.")
            return digest.hexdigest()
    raise PackageInputError("Official package redirected too many times.")


def package_fields(runner, path):
    result = runner(
        ["dpkg-deb", "--field", str(path), "Package", "Version", "Architecture"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    fields = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition(":")
        if not separator or key in fields:
            raise PackageInputError("Package control metadata is malformed.")
        fields[key] = value.strip()
    if set(fields) != {"Package", "Version", "Architecture"}:
        raise PackageInputError("Package control metadata is incomplete.")
    return fields
