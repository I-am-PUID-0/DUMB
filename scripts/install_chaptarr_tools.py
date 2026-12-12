"""Install verified, standalone Chaptarr conversion tools for images and native hosts.

This module deliberately uses only the standard library and never imports DUMB
configuration: provisioning must not initialize a controller or touch app data.
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

DEFAULT_PREFIX = Path("/opt/chaptarr-tools")
MARKER = ".dumb-chaptarr-tools.json"
M4B_VERSION = "0.5.2"
M4B_BUILD_VERSION = "0.5.2+dumb.1"
M4B_COMMIT = "d0baca0b2e4f902920c07f380f0865acd8837fd5"
MP4_VERSION = "2.1.3"
MP4_COMMIT = "f4c2f1b87446100728472d80fd1161d2f8e830b2"
ARTIFACTS = {
    "m4b-tool.phar": (
        "https://github.com/sandreas/m4b-tool/releases/download/v0.5.2/m4b-tool.phar",
        "a3ea9b81a4e8ce10ecc85c1fc712c982ba2622f2ed0318fb558dadfad4a590fa",
    ),
    "m4b-tool-source.tar.gz": (
        f"https://codeload.github.com/sandreas/m4b-tool/tar.gz/{M4B_COMMIT}",
        "b9a964f327cfd8252962e594d1dd59276caf0213b5e87bdead8faf85eda292c2",
    ),
    "mp4v2-source.tar.gz": (
        f"https://codeload.github.com/enzo1982/mp4v2/tar.gz/{MP4_COMMIT}",
        "faa22f55876ec5068dfae1fcf1aa496656a5c95aae849a8374403749ede79e27",
    ),
    "flac-php-source.tar.gz": (
        "https://codeload.github.com/bluemoehre/flac-php/tar.gz/0194a5090124983d5dd8e72440d04955da0abc42",
        "3e7c33bb56244371d3c8911bdb1a283d8c12f675cc56db6a74ee08854918abb1",
    ),
    "mp3info-source.tar.gz": (
        "https://codeload.github.com/wapmorgan/Mp3Info/tar.gz/f4e3b0d606732f667729c116e1baa4f845a65f9d",
        "fd7590a4d0471fd68d8e55af6e7ed689e645ad89e52a3d92dad2be0a72d8a233",
    ),
}
MP4_TOOLS = ("mp4info", "mp4tags", "mp4chaps", "mp4art")
PHP_EXTENSIONS = (
    "Phar",
    "json",
    "mbstring",
    "dom",
    "SimpleXML",
    "libxml",
    "zip",
    "curl",
)


class ConversionToolsError(RuntimeError):
    """A bundle could not be safely verified, built or installed."""


def _digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _url_allowed(url):
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and parsed.port in (None, 443)
        and not parsed.fragment
        and (
            parsed.hostname in {"github.com", "codeload.github.com"}
            or str(parsed.hostname).endswith(".githubusercontent.com")
        )
    )


class _Redirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        if not _url_allowed(new_url):
            raise ConversionToolsError("Unexpected conversion artifact redirect.")
        return super().redirect_request(request, fp, code, message, headers, new_url)


def _download(url, destination, expected):
    if not _url_allowed(url):
        raise ConversionToolsError("Unexpected conversion artifact source.")
    count = 0
    with (
        build_opener(_Redirects()).open(url, timeout=60) as response,
        Path(destination).open("xb") as output,
    ):
        while block := response.read(1024 * 1024):
            count += len(block)
            if count > 64 * 1024**2:
                raise ConversionToolsError(
                    "Conversion artifact exceeds its size limit."
                )
            output.write(block)
    if _digest(destination) != expected:
        raise ConversionToolsError("Conversion artifact SHA-256 verification failed.")


def _extract(archive, destination, expected_root):
    """Extract only bounded ordinary files; never follow archive links."""
    destination.mkdir()
    count = total = 0
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            count += 1
            total += max(0, member.size)
            path = PurePosixPath(member.name)
            if (
                count > 10000
                or total > 128 * 1024**2
                or path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or path.parts[0] != expected_root
                or not (member.isdir() or member.isfile())
            ):
                raise ConversionToolsError("Unsafe conversion source archive.")
            target = destination.joinpath(*path.parts[1:])
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with (
                    source.extractfile(member) as input_file,
                    target.open("xb") as output,
                ):
                    shutil.copyfileobj(input_file, output)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)


def _environment(home):
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _run(command, directory, *, timeout=600):
    with (
        tempfile.TemporaryDirectory(prefix="dumb-conversion-command-") as home,
        tempfile.TemporaryFile() as output,
    ):
        child = subprocess.Popen(
            command,
            cwd=directory,
            env=_environment(home),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = child.wait(timeout=timeout)
        finally:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - 8192))
        text = output.read().decode("utf-8", errors="replace")
    if code:
        raise ConversionToolsError(
            f"Conversion tool command failed: {command[0]}\n{text}"
        )
    return text


def _runtime_check(directory):
    php = shutil.which("php")
    if not php or not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise ConversionToolsError("Conversion requires PHP CLI, FFmpeg and ffprobe.")
    modules = json.dumps(list(PHP_EXTENSIONS))
    _run(
        [
            php,
            "-r",
            "if (PHP_VERSION_ID < 80200) {fwrite(STDERR, 'PHP 8.2+ required'); exit(1);} "
            f"foreach (json_decode('{modules}') as $name) {{"
            "if (!extension_loaded($name)) {fwrite(STDERR, 'Missing PHP extension: '.$name); exit(1);}}",
        ],
        directory,
        timeout=30,
    )
    return php


def _safe_prefix(value):
    prefix = Path(value)
    if not prefix.is_absolute() or ".." in prefix.parts:
        raise ConversionToolsError(
            "The conversion prefix must be an absolute dedicated directory."
        )
    forbidden = {"/", "/opt", "/usr", "/usr/local", "/var", "/tmp", "/data", "/config"}
    if str(prefix) in forbidden or any(
        part in prefix.parents or prefix == part
        for part in map(
            Path,
            (
                "/etc",
                "/proc",
                "/sys",
                "/dev",
                "/run",
                "/root",
                "/var/lib/dumb/credentials",
            ),
        )
    ):
        raise ConversionToolsError(
            "The conversion prefix overlaps a protected directory."
        )
    for path in (prefix, *prefix.parents):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        sticky_tmp = (
            path != prefix.parent
            and info.st_uid == 0
            and bool(info.st_mode & stat.S_ISVTX)
        )
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in {0, os.geteuid()}
            or (info.st_mode & 0o022 and not sticky_tmp)
        ):
            raise ConversionToolsError(
                "Conversion paths require controller-owned directories without shared writes or links."
            )
    return prefix


def _payload(prefix):
    files = {}
    for current, directories, filenames in os.walk(prefix, followlinks=False):
        for name in directories + filenames:
            path = Path(current) / name
            info = path.lstat()
            if (
                info.st_uid != os.geteuid()
                or info.st_mode & 0o022
                or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
            ):
                raise ConversionToolsError(
                    "Conversion bundle contains unsafe ownership, links or permissions."
                )
            if stat.S_ISREG(info.st_mode) and path != prefix / MARKER:
                files[str(path.relative_to(prefix))] = _digest(path)
    return files


def _manifest(prefix):
    marker = prefix / MARKER
    info = marker.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or info.st_size > 1024**2
    ):
        raise ConversionToolsError("Unrecognized conversion bundle marker.")
    value = json.loads(marker.read_text())
    if (
        not isinstance(value, dict)
        or value.get("format") != 1
        or value.get("application") != "dumb-chaptarr-conversion-tools"
        or not isinstance(value.get("files"), dict)
    ):
        raise ConversionToolsError("Unrecognized conversion bundle.")
    return value


def _license_manifest():
    path = Path(__file__).with_name("chaptarr_tool_licenses.json")
    value = json.loads(path.read_text())
    if (
        not isinstance(value, dict)
        or value.get("format") != 1
        or not isinstance(value.get("packages"), list)
    ):
        raise ConversionToolsError("Missing conversion dependency-license provenance.")
    return path, value


def _copy_dependency_licenses(bundle):
    manifest, value = _license_manifest()
    directory = manifest.with_suffix("")
    target = bundle / "sources/chaptarr_tool_licenses"
    target.mkdir(parents=True)
    # Supplemental texts (notably LGPL's incorporated GPL and the original FLAC
    # copyright header) are required too, not only each package's primary file.
    entries = value.get("files", value["packages"])
    recorded = {entry["license_file"] for entry in entries}
    for package in value["packages"]:
        for name in (package["license_file"], *package.get("supplementary_files", [])):
            if name not in recorded:
                raise ConversionToolsError("Missing conversion dependency notice.")
    for package in entries:
        relative = PurePosixPath(package["license_file"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ConversionToolsError("Unsafe conversion license path.")
        source = directory.joinpath(*relative.parts)
        if source.is_symlink() or _digest(source) != package["sha256"]:
            raise ConversionToolsError(
                "Conversion dependency-license verification failed."
            )
        destination = target.joinpath(*relative.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    shutil.copy2(manifest, bundle / "sources/chaptarr_tool_licenses.json")
    (bundle / "licenses/DEPENDENCIES.md").write_text(
        "# Bundled PHP dependency licenses\n\n"
        "Exact package versions, source revisions, full license texts and their hashes "
        "are retained in ../sources/chaptarr_tool_licenses.json and the adjacent "
        "chaptarr_tool_licenses directory. Unpacked runtime PHP and pristine "
        "GPL/LGPL preferred-source archives are retained in ../sources/. "
        "The original php-time component is excluded and replaced by independent "
        "GPLv3 compatibility code; see MODIFICATIONS.md.\n"
    )


def _replacement_identity():
    directory = Path(__file__).with_name("chaptarr_php_time")
    result = {}
    for vendor, name in (
        ("vendor/sandreas/php-time/src/Sandreas/Time/TimeUnit.php", "TimeUnit.php"),
        ("vendor/sandreas/php-time/src/Sandreas/DateTime/DateTime.php", "DateTime.php"),
    ):
        source = directory / name
        if not source.is_file() or source.is_symlink():
            raise ConversionToolsError(
                "Missing original PHP time compatibility source."
            )
        result[vendor] = {"file": name, "sha256": _digest(source)}
    return result


def _patch_phar(original, modified, workspace):
    """Replace only the disputed component, retaining the MIT application's code."""
    replacements = _replacement_identity()
    directory = Path(__file__).with_name("chaptarr_php_time")
    files = {
        vendor: str(directory / item["file"]) for vendor, item in replacements.items()
    }
    shutil.copy2(original, modified)
    notice = (
        "DUMB modified build, 2026-12-12. Based on m4b-tool 0.5.2 (MIT). "
        "The original sandreas/php-time component has contradictory MIT metadata "
        "and DBAD license text. Its two runtime files are excluded and replaced "
        "by independently implemented GPLv3 compatibility code. The application "
        "version identifies this as 0.5.2+dumb.1. This modified PHP application is "
        "distributed under GPL-3.0-only; original component notices remain intact. "
        "Full replacement sources, "
        "dependency notices and pristine copyleft source archives accompany this build."
    )
    _run(
        [
            "php",
            "-d",
            "phar.readonly=0",
            "-r",
            "$p=new Phar($argv[1]);$files=json_decode($argv[2],true,512,JSON_THROW_ON_ERROR);"
            "$seen=[];foreach(new RecursiveIteratorIterator($p) as $f){"
            "$name=substr($f->getPathname(),strlen('phar://'.$argv[1].'/'));"
            "if(str_starts_with($name,'vendor/sandreas/php-time/')){$seen[]=$name;}}"
            "sort($seen);$keys=array_keys($files);sort($keys);"
            "if($seen!==$keys){throw new Exception('Unexpected original time component payload');}"
            "$p->startBuffering();foreach($files as $name=>$source){"
            "$p[$name]=file_get_contents($source);}"
            "$entry='bin/m4b-tool.php';$text=$p[$entry]->getContent();"
            "$old=\"new Application('m4b-tool', '0.5.2')\";"
            "if(substr_count($text,$old)!==1){throw new Exception('Unexpected m4b version declaration');}"
            "$p[$entry]=str_replace($old,\"new Application('m4b-tool', '0.5.2+dumb.1')\",$text);"
            "$p['DUMB-MODIFICATIONS.txt']=$argv[3];"
            "$p['DUMB-LICENSE.txt']=file_get_contents($argv[4]);"
            "$p->setSignatureAlgorithm(Phar::SHA256);"
            "$p->stopBuffering();foreach($files as $name=>$source){"
            "if(hash('sha256',$p[$name]->getContent())!==hash_file('sha256',$source)){"
            "throw new Exception('PHP replacement verification failed');}}",
            str(modified),
            json.dumps(files),
            notice,
            str(directory / "LICENSE"),
        ],
        workspace,
        timeout=60,
    )
    return notice


def _unpack_phar(archive, destination, directory):
    # The PHAR contains unminified preferred-form PHP, including GPL/LGPL
    # dependencies. Retain it alongside full dependency notices, not only a URL.
    _run(
        [
            "php",
            "-r",
            "$p=new Phar($argv[1]);$root='phar://'.$argv[1].'/';$count=0;$size=0;"
            "foreach(new RecursiveIteratorIterator($p) as $f){"
            "if(!$f->isFile() || $f->isLink()){throw new Exception('Unsupported PHAR entry');}"
            "$name=$f->getPathname();"
            "if(!str_starts_with($name,$root)){throw new Exception('Invalid PHAR root');}"
            "$rel=substr($name,strlen($root));"
            "if(!$rel || str_starts_with($rel,'/') || str_contains($rel,chr(92)) || "
            "preg_match('#(^|/)\\.\\.?(/|$)#',$rel)){throw new Exception('Unsafe PHAR path');}"
            "$count++;$size+=$f->getSize();"
            "if($count>20000 || $size>67108864){throw new Exception('PHAR size limit');}"
            "$out=$argv[2].'/'.$rel;$parent=dirname($out);"
            "if(!is_dir($parent) && !mkdir($parent,0755,true)){throw new Exception('PHAR directory');}"
            "if(file_put_contents($out,$f->getContent())!==$f->getSize()){throw new Exception('PHAR write');}"
            "}echo $count.' preferred-form source files retained';",
            str(archive),
            str(destination),
        ],
        directory,
        timeout=60,
    )


def bundle_ready(prefix):
    """Read-only validation, including actual PHP and native executable loading."""
    try:
        prefix = _safe_prefix(prefix)
        value = _manifest(prefix)
        if (
            value.get("artifacts")
            != {name: digest for name, (_, digest) in ARTIFACTS.items()}
            or value.get("recipe_sha256") != _digest(__file__)
            or value.get("licenses_sha256") != _digest(_license_manifest()[0])
            or value.get("php_time_replacement") != _replacement_identity()
            or value["files"] != _payload(prefix)
            or not all(
                (prefix / "bin" / name).is_file() for name in ("m4b-tool", *MP4_TOOLS)
            )
        ):
            return False
        php = _runtime_check(prefix)
        if not re.search(
            r"\b0\.5\.2\+dumb\.1\b",
            _run([php, str(prefix / "bin/m4b-tool"), "--version"], prefix, timeout=30),
        ):
            return False
        return all(
            "2.1.3"
            in _run([str(prefix / "bin" / name), "--version"], prefix, timeout=30)
            for name in MP4_TOOLS
        )
    except (OSError, ValueError, ConversionToolsError, subprocess.TimeoutExpired):
        return False


def _build(workspace, bundle, jobs):
    _runtime_check(workspace)
    for name in ("cmake", "ninja", "c++"):
        if not shutil.which(name):
            raise ConversionToolsError(f"Building conversion tools requires {name}.")
    for name, (url, digest) in ARTIFACTS.items():
        _download(url, workspace / name, digest)
    source = workspace / "mp4v2"
    m4b_source = workspace / "m4b-source"
    _extract(workspace / "mp4v2-source.tar.gz", source, "mp4v2-" + MP4_COMMIT)
    _extract(workspace / "m4b-tool-source.tar.gz", m4b_source, "m4b-tool-" + M4B_COMMIT)
    installed = workspace / "installed"
    _run(
        [
            "cmake",
            "-S",
            str(source),
            "-B",
            str(workspace / "build"),
            "-G",
            "Ninja",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED=OFF",
            "-DBUILD_UTILS=ON",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
            "-DCMAKE_INSTALL_PREFIX=" + str(installed),
        ],
        workspace,
    )
    _run(
        ["cmake", "--build", str(workspace / "build"), "--parallel", str(jobs)],
        workspace,
    )
    _run(["cmake", "--install", str(workspace / "build")], workspace)
    shutil.copytree(installed / "bin", bundle / "bin")
    modified = workspace / "m4b-tool-modified.phar"
    notice = _patch_phar(workspace / "m4b-tool.phar", modified, workspace)
    shutil.copy2(modified, bundle / "bin/m4b-tool")
    (bundle / "bin/m4b-tool").chmod(0o755)
    (bundle / "licenses").mkdir()
    shutil.copy2(source / "COPYING", bundle / "licenses/mp4v2-MPL-1.1.txt")
    license_path = next(
        (
            m4b_source / name
            for name in ("LICENSE", "LICENSE.md", "LICENSE.txt")
            if (m4b_source / name).is_file()
        ),
        None,
    )
    if license_path is None:
        raise ConversionToolsError("Missing m4b-tool license.")
    shutil.copy2(license_path, bundle / "licenses/m4b-tool-MIT.txt")
    (bundle / "sources").mkdir()
    _unpack_phar(modified, bundle / "sources/phar", workspace)
    _copy_dependency_licenses(bundle)
    for name in ARTIFACTS:
        if name.endswith("-source.tar.gz"):
            shutil.copy2(workspace / name, bundle / "sources" / name)
    shutil.copytree(
        Path(__file__).with_name("chaptarr_php_time"),
        bundle / "sources/chaptarr_php_time",
    )
    (bundle / "licenses/MODIFICATIONS.md").write_text(notice + "\n")
    shutil.copy2(__file__, bundle / "sources/install_chaptarr_tools.py")
    (bundle / "BUILD.md").write_text(
        "# Chaptarr conversion tools\n\n"
        "m4b-tool 0.5.2+dumb.1 (modified PHP application distributed under GPL-3.0-only, "
        "retaining original MIT/BSD/LGPL component notices) "
        "and mp4v2 2.1.3 (MPL 1.1). See licenses/MODIFICATIONS.md for the original "
        "GPLv3 time-component replacement. Exact artifact URLs and "
        "SHA-256 digests are in sources/install_chaptarr_tools.py and the bundle manifest. "
        "Pristine source archives and notices are retained here. The verified PHAR "
        "contains its PHP dependencies. Modified runtime PHP is unpacked under "
        "sources/phar; pristine GPL/LGPL package sources are archived separately, "
        "with full notices and the original replacement source under sources/. "
        "mp4v2 is built with BUILD_SHARED=OFF and "
        "BUILD_UTILS=ON; only executables are shipped, not the compiler or build tree.\n\n"
        "Rebuild using Python 3.11+, CMake, Ninja, a C++ compiler, PHP 8.2+ with "
        "Phar/json/mbstring/DOM/SimpleXML/libxml/ZIP/cURL, and FFmpeg/ffprobe: "
        "`python3 sources/install_chaptarr_tools.py --prefix /opt/chaptarr-tools`. "
        "The original MP4 source may also be built with the equivalent CMake flags. "
        "Retain these sources/notices when redistributing. Native conversion remains "
        "an operator-controlled Chaptarr quality-profile choice.\n"
    )


def install_bundle(prefix=DEFAULT_PREFIX, jobs=4):
    if platform.system() != "Linux" or platform.machine().lower() not in {
        "aarch64",
        "arm64",
        "x86_64",
        "amd64",
    }:
        raise ConversionToolsError("Conversion bundle supports Linux amd64 and arm64.")
    if not isinstance(jobs, int) or isinstance(jobs, bool) or not 1 <= jobs <= 16:
        raise ConversionToolsError("Build jobs must be between 1 and 16.")
    prefix = _safe_prefix(prefix)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    _safe_prefix(prefix)
    lock = os.open(
        prefix.parent / ("." + prefix.name + ".lock"),
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        info = os.fstat(lock)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ConversionToolsError("Unsafe conversion installation lock.")
        fcntl.flock(lock, fcntl.LOCK_EX)
        if bundle_ready(prefix):
            return False
        if prefix.exists() and any(prefix.iterdir()):
            try:
                recorded = _manifest(prefix)
                if set(_payload(prefix)) - set(recorded["files"]):
                    raise ConversionToolsError(
                        "Unrelated files exist in the conversion prefix."
                    )
            except (OSError, ValueError) as error:
                raise ConversionToolsError(
                    "Refusing to replace an unrecognized conversion directory."
                ) from error
        workspace = Path(
            tempfile.mkdtemp(prefix=".dumb-chaptarr-tools-", dir=prefix.parent)
        )
        retain = False
        try:
            bundle = workspace / "bundle"
            bundle.mkdir()
            recipe_identity = _digest(__file__)
            licenses_identity = _digest(_license_manifest()[0])
            replacement_identity = _replacement_identity()
            _build(workspace, bundle, jobs)
            if (
                recipe_identity != _digest(__file__)
                or licenses_identity != _digest(_license_manifest()[0])
                or replacement_identity != _replacement_identity()
            ):
                raise ConversionToolsError(
                    "Conversion recipe changed during preparation; retry from a stable source tree."
                )
            for current, _, files in os.walk(bundle):
                Path(current).chmod(0o755)
                for name in files:
                    path = Path(current) / name
                    path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
            manifest = {
                "format": 1,
                "application": "dumb-chaptarr-conversion-tools",
                "artifacts": {name: digest for name, (_, digest) in ARTIFACTS.items()},
                "recipe_sha256": _digest(__file__),
                "licenses_sha256": _digest(_license_manifest()[0]),
                "php_time_replacement": _replacement_identity(),
                "files": _payload(bundle),
            }
            (bundle / MARKER).write_text(json.dumps(manifest, indent=2) + "\n")
            (bundle / MARKER).chmod(0o644)
            if not bundle_ready(bundle):
                raise ConversionToolsError(
                    "Conversion candidate failed native validation."
                )
            _safe_prefix(prefix)
            backup = workspace / "previous"
            if prefix.exists():
                os.replace(prefix, backup)
            try:
                os.replace(bundle, prefix)
            except BaseException:
                if backup.exists():
                    retain = True
                    os.replace(backup, prefix)
                    retain = False
                raise
            if backup.exists():
                retain = True
                shutil.rmtree(backup)
                retain = False
        finally:
            if not retain:
                shutil.rmtree(workspace)
    finally:
        os.close(lock)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, default=DEFAULT_PREFIX)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.check:
            return 0 if bundle_ready(args.prefix) else 1
        changed = install_bundle(args.prefix, args.jobs)
    except (
        OSError,
        ValueError,
        ConversionToolsError,
        subprocess.SubprocessError,
    ) as error:
        parser.exit(1, f"Chaptarr conversion tools: {error}\n")
    print(
        "Chaptarr conversion tools installed."
        if changed
        else "Chaptarr conversion tools already verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
