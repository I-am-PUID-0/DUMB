"""Image-bound Python runtime closures; never copy a venv across ABI profiles."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess

from utils.runtime_artifacts import (
    canonical_digest,
    is_protected_riven_python_link,
)


def python_compatibility(interpreter, runtime, *, builder):
    # Execute through the supplied path instead of its resolved target. Some
    # image Python builds use the invocation alias to locate their stdlib.
    invocation = Path(os.path.abspath(interpreter))
    executable = invocation.resolve(strict=True)
    info = executable.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid not in {0, os.geteuid()}
        or info.st_mode & 0o022
    ):
        raise ValueError("The selected image Python is not a protected executable.")
    result = subprocess.run(
        [
            str(invocation),
            "-I",
            "-c",
            "import json,sys,sysconfig;print(json.dumps({'version':sys.version,'abi':sysconfig.get_config_var('SOABI'),'prefix':sys.base_prefix}))",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    if len(result.stdout) > 4096:
        raise ValueError("Python runtime identity exceeds its bound.")
    python = json.loads(result.stdout)
    userspace = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        key, _, value = line.partition("=")
        if key in {"ID", "VERSION_ID"}:
            userspace[key] = value.strip('"')
    with executable.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {
        "system": platform.system(),
        "machine": platform.machine().lower(),
        "libc": ":".join(platform.libc_ver()),
        "builder": builder,
        "python_version": python["version"],
        "python_abi": python["abi"],
        "interpreter_sha256": digest,
        "runtime_path": str(Path(runtime).resolve()),
        "abi": canonical_digest(
            {"userspace": userspace, "python": python, "executable": str(executable)}
        ),
    }


def prepare_python_payload(candidate, runtime, *, venv_name):
    """Prepare only a newly built private candidate for its fixed final path.

    Venvs are not generally relocatable. Keep the exact final runtime path in the
    ABI key, rewrite generated entrypoints for that path, and materialize only
    interpreter links to protected image executables. Never repair restored or
    legacy environments into cache authority.
    """
    candidate, runtime = Path(candidate), Path(runtime)
    environment = candidate / venv_name
    if environment.is_symlink() or not environment.is_dir():
        raise ValueError("A private Python environment is required.")
    alias = environment / "lib64"
    if alias.is_symlink():
        if os.readlink(alias) != "lib" or not (environment / "lib").is_dir():
            raise ValueError("Unexpected Python library alias.")
        alias.unlink()
    for entry in (environment / "bin").iterdir():
        if entry.is_symlink() and re.fullmatch(r"python(?:3(?:\.\d+)?)?", entry.name):
            target = entry.resolve(strict=True)
            info = target.stat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in {0, os.geteuid()}
                or info.st_mode & 0o022
            ):
                raise ValueError(
                    "Python interpreter link does not reference the protected image."
                )
            if is_protected_riven_python_link(candidate, entry):
                continue
            temporary = entry.with_name("." + entry.name + ".materialized")
            with target.open("rb") as source, temporary.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            temporary.chmod(0o755)
            os.replace(temporary, entry)
        if not entry.is_symlink() and entry.is_file() and entry.stat().st_size <= 65536:
            body = entry.read_bytes()
            if body.startswith((b"#!", b"# ", b"# This")):
                entry.write_bytes(
                    body.replace(os.fsencode(candidate), os.fsencode(runtime))
                )
    configuration = environment / "pyvenv.cfg"
    configuration.write_bytes(
        configuration.read_bytes().replace(os.fsencode(candidate), os.fsencode(runtime))
    )
    for directory, directories, _files in os.walk(candidate, followlinks=False):
        for name in list(directories):
            path = Path(directory, name)
            if name == "__pycache__" and not path.is_symlink():
                shutil.rmtree(path)
                directories.remove(name)
