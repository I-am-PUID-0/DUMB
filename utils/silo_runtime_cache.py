"""Silo artifact identity: trusted receipts are separate from prunable caches."""

from __future__ import annotations

from functools import lru_cache
import json
import platform
import subprocess

from utils import runtime_artifacts as _artifacts

BUILDER = "silo-artifact-v1"


canonical_digest = _artifacts.canonical_digest
runtime_install_state = _artifacts.runtime_install_state


def _version(command):
    result = subprocess.run(
        command, cwd="/", capture_output=True, text=True, timeout=15, check=True
    )
    value = result.stdout.strip()
    if not value or len(value) > 4096:
        raise ValueError("The native build toolchain could not be identified.")
    return value


@lru_cache(maxsize=1)
def _platform_inputs():
    userspace = {}
    with open("/etc/os-release", encoding="utf-8") as handle:
        for line in handle.read(16384).splitlines():
            key, separator, value = line.partition("=")
            if separator and key in {"ID", "VERSION_ID"}:
                userspace[key] = value.strip('"')
    if set(userspace) != {"ID", "VERSION_ID"}:
        raise ValueError("The native runtime userspace could not be identified.")
    return (
        userspace,
        _version(["go", "version"]),
        _version(["node", "--version"]),
        _version(["pnpm", "--version"]),
        _version(["pkg-config", "--modversion", "vips"]),
    )


def silo_compatibility(patch_level):
    """Stable userspace/build inputs, not kernel names or temporary build paths."""
    userspace, go, node, pnpm, vips = _platform_inputs()
    machine = platform.machine().lower()
    libc = ":".join(platform.libc_ver())
    return {
        "system": platform.system(),
        "machine": machine,
        "libc": libc,
        "abi": canonical_digest({"userspace": userspace, "libc": libc, "vips": vips}),
        "builder": BUILDER,
        "compatibility_patch": str(patch_level),
        "toolchain": json.dumps(
            {"go": go, "node": node, "pnpm_dispatcher": pnpm},
            sort_keys=True,
            separators=(",", ":"),
        ),
        "cgo_enabled": "1",
        "goos": "linux",
        "goarch": {
            "x86_64": "amd64",
            "amd64": "amd64",
            "aarch64": "arm64",
            "arm64": "arm64",
        }.get(machine, machine),
        "build_flags": "-buildvcs=false -trimpath revisionOverride dirtyOverride",
    }


def source_identity(metadata):
    return {
        key: metadata.get(key, "") for key in ("source_kind", "branch", "commit_sha")
    }


def artifact_key(selector, identity, compatibility):
    return _artifacts.artifact_key("silo", selector, identity, compatibility)


def payload_digest(cache, root):
    return _artifacts.payload_digest(cache, root, service_key="silo")


def observation_digest(cache, root):
    return _artifacts.observation_digest(cache, root, service_key="silo")


def normalize_candidate(root):
    return _artifacts.normalize_candidate(root, service_key="silo")
