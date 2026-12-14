"""Chaptarr target ABI observation without Node or a source-build SDK."""

import glob
import platform
import ssl
import sysconfig

from utils.runtime_artifacts import canonical_digest


def chaptarr_compatibility():
    userspace = {}
    with open("/etc/os-release", encoding="utf-8") as handle:
        for line in handle.read(16384).splitlines():
            key, separator, value = line.partition("=")
            if separator and key in {"ID", "VERSION_ID"}:
                userspace[key] = value.strip('"')
    if set(userspace) != {"ID", "VERSION_ID"}:
        raise ValueError("Chaptarr userspace cannot be identified.")
    triple = sysconfig.get_config_var("MULTIARCH") or ""
    icu = sorted(
        {
            path.rsplit("/", 1)[-1]
            for prefix in ("/usr/lib", "/lib")
            for path in glob.glob(f"{prefix}/{triple}/libicuuc.so.*")
        }
    )
    libc = ":".join(platform.libc_ver())
    return {
        "system": platform.system(),
        "machine": platform.machine().lower(),
        "libc": libc,
        "dotnet_major": 10,
        "builder": "chaptarr-artifact-v1",
        "abi": canonical_digest(
            {
                "userspace": userspace,
                "libc": libc,
                "openssl": ssl.OPENSSL_VERSION,
                "icu": icu,
            }
        ),
    }
