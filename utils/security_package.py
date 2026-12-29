"""Compare controller observations with local Docker build evidence.

The image's own files cannot authenticate their publisher. Never change the
saved integrity baseline, assign trust, or disclose paths from a manifest.
"""

import json
import os
from pathlib import Path

from utils import runtime_origins as origins

IMAGE_ROOT = Path("/")
TARGETS = origins.CONTROLLER_TARGETS
_ERRORS = (OSError, ValueError, TypeError, RecursionError, origins.RuntimeOriginError)


def _mounted(path, mounts):
    return path in mounts or any(p != Path("/") and p in mounts for p in path.parents)


def _manifest(path):
    parent = origins._directory(path.parent)
    try:
        if not origins._immutable(os.fstat(parent), directory=True):
            return None
        raw = origins._read_at(parent, path.name, 4096)
    finally:
        os.close(parent)
    data = json.loads(raw, object_pairs_hook=origins._no_duplicates)
    if (
        not isinstance(data, dict)
        or set(data) != {"schema_version", "build_id_sha256", "source_sha256", "files"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(data["files"], dict)
        or set(data["files"]) != set(TARGETS)
        or not all(
            isinstance(d, str) and origins._HASH.fullmatch(d)
            for d in (
                data["source_sha256"],
                data["build_id_sha256"],
                *data["files"].values(),
            )
        )
    ):
        return None
    records = origins._read_runtime_records()
    digest = origins._digest(data)
    if not records or any(
        record["identity"]["controller_sha256"] != digest
        or record["identity"]["build_id_sha256"] != data["build_id_sha256"]
        for record in records.values()
    ):
        return None
    return data


def snapshot(inventory, root, protected):
    """Sample only the fixed image layout. A bind or drift cannot prove origin."""
    if (
        root != IMAGE_ROOT
        or not inventory.container
        or getattr(inventory, "lxc_guest", False)
    ):
        return None
    origin = origins.ORIGIN_PATH
    path = origin.with_name(origins.CONTROLLER_MANIFEST)
    try:
        mounts = set(origins._mounts())
        if any(x in protected or _mounted(x, mounts) for x in (origin, path)):
            return None
        package = _manifest(path)
        if not package:
            return None
        identities = {}
        for name in TARGETS:
            file = root / name
            if file in protected or _mounted(file, mounts):
                continue
            try:
                directory = origins._directory(file.parent)
                try:
                    info = os.stat(file.name, dir_fd=directory, follow_symlinks=False)
                    if origins._immutable(info) and origins._immutable(
                        os.fstat(directory), directory=True
                    ):
                        identities[name] = origins._stat_key(info)
                finally:
                    os.close(directory)
            except _ERRORS:
                continue
        return package, identities
    except _ERRORS:
        return None


def annotate(rows, before, after):
    """Keep local package evidence separate from the operator's original hash."""
    for row, prior, info in rows:
        row["package_state"] = "unavailable"
        actual = row.get("fingerprint")
        if not actual:
            continue
        if prior.get("baseline"):
            row["baseline_changed"] = actual != prior["baseline"]
        name = row["path"]
        if (
            not before
            or not after
            or before[0] != after[0]
            or info is None
            or name not in before[1]
            or before[1][name] != origins._stat_key(info)
            or before[1][name] != after[1].get(name)
        ):
            if row.get("baseline_changed"):
                row["context"] = (
                    "Saved hash differs. Local image comparison unavailable."
                )
            continue
        if before[0]["files"][name] == actual:
            row["package_state"] = "matched"
            if row.get("baseline_changed"):
                row["context"] = (
                    "Changed from the saved baseline, but matches the local Docker image manifest. "
                    "This can follow an upgrade and does not verify the publisher."
                )
            continue
        # A package mismatch is independent of first-use learning, behavioral
        # reset, or a previously acknowledged change against the saved baseline.
        row.update(
            package_state="mismatch",
            rule="controller-package-mismatch",
            severity="high",
            context="Controller file differs from the local Docker image manifest.",
            remediation="Compare the installed image and controller files with a trusted release.",
        )
