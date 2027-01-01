"""Keep installed top-level service aliases outside restore transactions.

The backup contains both the link and its physical directory. Prove that the
link is already correct; never open / as a writable restore or storage root.
"""

import hashlib
import os
from pathlib import Path
import stat

from utils.backup_storage import BackupStorageError, _directory, require_local_path
from utils.installation_backup_archive import IMAGE_PROGRAMS as _IMAGE_PROGRAMS
from utils.installation_backup_archive import (
    InstallationArchiveError,
    identity,
    image_program_digest,
    inventory,
)
from utils.managed_data_aliases import managed_data_aliases, service_data_alias


def _link_state(path):
    before = path.lstat()
    if not stat.S_ISLNK(before.st_mode) or before.st_nlink != 1:
        raise InstallationArchiveError("Expected a single managed service alias.")
    target = os.readlink(path)
    after = path.lstat()
    stamp = [*identity(before), before.st_ctime_ns]
    if stamp != [*identity(after), after.st_ctime_ns]:
        raise InstallationArchiveError(
            "A managed service alias changed during inspection."
        )
    return target, stamp


def alias_bindings(config, roots, proof, *, stage=None):
    """Bind only existing, verified aliases backed by a separate archived directory."""
    data = Path(config.get("data_root") or "/data")
    expected = dict(managed_data_aliases(str(data)))
    profile = config.get("infinidysk") or {}
    legacy = service_data_alias("infinidysk", profile, data)
    if legacy:
        expected[str(legacy[0])] = str(legacy[1])

    by_path = {root["path"]: root for root in roots}
    if len(by_path) != len(roots):
        raise InstallationArchiveError("Duplicate restore paths are not supported.")
    bindings = {}
    for path, root in by_path.items():
        link = Path(path)
        if (
            link.anchor != "/"
            or link == Path("/")
            or str(link) != path
            or ".." in link.parts
        ):
            raise InstallationArchiveError("Expected a canonical installation root.")
        if root["kind"] != "symlink" or link.parent != Path("/"):
            continue
        target = expected.get(path)
        physical = by_path.get(target)
        identifier = root["id"]
        if (
            not target
            or not physical
            or physical["kind"] != "directory"
            or physical.get("link_only")
            or not data.is_absolute()
            or data == Path("/")
            or ".." in data.parts
            or proof.get("root_link_sha256", {}).get(identifier)
            != hashlib.sha256(os.fsencode(target)).hexdigest()
            or any(link in Path(other).parents for other in by_path)
        ):
            raise InstallationArchiveError(
                "A top-level link does not match a managed directory in this installation and archive."
            )
        try:
            with _directory(Path(target)) as fd:
                literal, stamp = _link_state(link)
                destination = identity(os.fstat(fd))
            if literal != target or (
                stage is not None and os.readlink(stage / identifier) != target
            ):
                raise InstallationArchiveError(
                    "A managed service alias has a different target."
                )
        except (OSError, BackupStorageError) as error:
            raise InstallationArchiveError(
                "A managed service alias is missing or unreadable."
            ) from error
        bindings[identifier] = {"link": stamp, "directory": destination}
    return bindings


def verify_aliases(config, plan, *, stage=None):
    """Only complete restores have invariant aliases; older journals have none."""
    if "aliases" in plan and plan["aliases"] != alias_bindings(
        config, plan["roots"], plan["proof"], stage=stage
    ):
        raise InstallationArchiveError(
            "A managed service alias or its directory changed after preview."
        )


def _check_program(root, roots, expected):
    def check(database, fingerprint):
        if (
            fingerprint != expected
            and image_program_digest(database, root, roots) != expected
        ):
            raise InstallationArchiveError(
                "An image program directory differs from the backup. Restore requires matching local program contents on overlay storage."
            )

    return check


def runtime_bindings(roots, proof, scratch):
    """Never rename lower-layer program directories across overlay layers."""
    retained = {}
    for root in roots:
        path = root["path"]
        if path not in _IMAGE_PROGRAMS or root["kind"] != "directory":
            continue
        mount = require_local_path(path)
        if mount["filesystem"] != "overlay" or mount["path"] != "/":
            continue
        identifier = root["id"]
        expected = proof.get("runtime_sha256", {}).get(identifier)
        if not expected:
            raise InstallationArchiveError("Missing image program comparison evidence.")
        try:
            with _directory(Path(path)) as fd:
                stamp = identity(os.fstat(fd))
                observed = inventory(
                    [{"id": identifier, "path": path, "identity": stamp}],
                    scratch,
                    content=True,
                    _ledger_complete=_check_program(root, roots, expected),
                )
                if identity(os.lstat(path)) != stamp:
                    raise InstallationArchiveError(
                        "The image program directory was replaced during inspection."
                    )
        except (OSError, BackupStorageError) as error:
            raise InstallationArchiveError(
                "Cannot verify an image program directory."
            ) from error
        # Freeze the complete live tree, including both local boot timestamps,
        # from preview through replacement, recovery and rollback.
        retained[identifier] = [stamp, observed["fingerprint"]]
    return retained


def verify_runtimes(plan, scratch):
    if "runtimes" in plan and plan["runtimes"] != runtime_bindings(
        plan["roots"], plan["proof"], scratch
    ):
        raise InstallationArchiveError(
            "The image program filesystem changed after preview."
        )
