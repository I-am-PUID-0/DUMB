"""Bounded permission evidence for selected settings, independent of integrity."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from utils.security_targets import _mount, open_target
from utils.settings_inheritance import inheritance

_LIMIT = 256
_APPLICATION = "application settings"


@dataclass(frozen=True)
class _Snapshot:
    identity: tuple
    mode: int
    request: list
    mounts: tuple
    inheritance: str

    @property
    def same_mount(self):
        return self.mounts[0] == self.mounts[1]


def _snapshot(path, excluded, mapping):
    if excluded is None:
        return None
    try:
        ancestry = []
        with open_target(path, excluded, mapping, ancestry=ancestry) as (
            directory,
            target,
            _,
        ):
            info = target.info
            if not info or not stat.S_ISREG(info.st_mode):
                return None
            # A writable containing directory alone does not establish a
            # replacement risk for an individually mounted settings file.
            leaf = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
            try:
                if not os.path.samestat(info, os.fstat(leaf)):
                    return None
                mounts = _mount(directory), _mount(leaf)
            finally:
                os.close(leaf)
            request = [
                str(target.physical),
                ancestry,
                [
                    info.st_dev,
                    info.st_ino,
                    info.st_ctime_ns,
                    info.st_mode,
                    info.st_uid,
                    info.st_gid,
                ],
            ]
            return _Snapshot(
                target.identity,
                info.st_mode,
                request,
                mounts,
                inheritance(directory) if mounts[0] == mounts[1] else "unknown",
            )
    except (OSError, ValueError, IndexError):
        return None


def _probe(identity, requests):
    if not requests:
        return {}
    uid, gid = identity
    if os.geteuid() != 0 or any(
        type(i) is not int or not 0 < i < 2**32 - 1 for i in identity
    ):
        return {}
    try:
        child = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-S",
                str(Path(__file__).with_name("security_access_probe.py")),
            ],
            user=uid,
            group=gid,
            extra_groups=[],
            input=json.dumps([uid, gid, list(requests.values())]).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            timeout=1.5,
            check=True,
        )
        answers = json.loads(child.stdout)
        if not isinstance(answers, list) or len(answers) != len(requests):
            return {}
        return {
            key: result
            for key, result in zip(requests, answers)
            if isinstance(result, list)
            and len(result) == 3
            and all(type(flag) is bool for flag in result)
        }
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return {}


def _rows(service, role, actor, result, snapshot):
    """Keep file and parent evidence separate, including review and expiry."""
    shared = actor == "service"
    subject = "Managed service identity" if shared else "Non-service test identity"
    prefix = f"access-{actor}-{role.replace(' ', '-')}"
    for kind in ("file", "parent"):
        rule = f"{prefix}-{kind}"
        row = dict(
            key=f"{service}:{rule}",
            service=service,
            severity="info",
            result="unknown",
            summary=f"{role} {kind}: {subject} access unknown",
            remediation="Check local target coverage and whether unprivileged permission checks are available.",
        )
        if not snapshot or result is None:
            if snapshot is None:
                row["summary"] = f"{role} {kind}: target absent, changed or unverified"
            yield row
            continue
        read, write, replace = result
        if kind == "parent":
            if role == _APPLICATION:
                row["inheritance"] = snapshot.inheritance
                if snapshot.inheritance == "permissive":
                    row["context"] = (
                        "A default ACL can reintroduce access when the application replaces a file."
                    )
            if not snapshot.same_mount:
                row.update(
                    summary=f"{role}: {subject} — separate mount; parent replacement not assessed",
                    remediation="Review the source directory and its permissions on the host.",
                )
                yield row
                continue
            risky = replace
            detail = (
                "parent permits potential replacement"
                if risky
                else "no parent replacement access detected"
            )
            advice = "Review directory ownership, ACLs and write/search access. No replacement was attempted."
        else:
            risky = read or write
            access = " and ".join(
                name for name, yes in (("read", read), ("write", write)) if yes
            )
            detail = f"can {access}" if risky else "no read or write access detected"
            advice = (
                "Restrict private settings to the controller. Verify ownership as well as permissions."
                if role == "authentication database"
                else "Review file ownership and ACLs. Preserve access required by the responsible service."
            )
        row.update(
            result="finding" if risky else "pass",
            summary=f"{role}: {subject} — {detail}",
            remediation=advice,
        )
        if risky:
            severity = "high"
            if shared and role == "controller settings":
                # Some configurations intentionally share controller settings.
                severity = "medium" if kind == "parent" or write else "low"
            elif role == _APPLICATION and kind == "file" and not write:
                severity = "medium"
            row.update(rule=rule, severity=severity)
        yield row


def _inherited(service, snapshot):
    state = snapshot.inheritance if snapshot else "unknown"
    row = dict(
        key=f"{service}:application-settings-inheritance",
        service=service,
        severity="info",
        inheritance=state,
        result="unknown" if state == "unknown" else "pass",
        summary={
            "permissive": "Default ACL can grant other accounts access to replacement settings",
            "none": "No POSIX default ACL detected on the settings directory",
            "restricted": "Default ACL does not grant other accounts read or write access",
            "unknown": "Settings directory inheritance could not be verified",
        }[state],
        context="Applies to new entries. This does not prove access to the current settings file.",
        remediation="Review the exact settings directory and inherited permissions on the host. Keep the service account's access. Do not change the entire mount.",
    )
    if state == "permissive":
        row.update(
            rule="permissive-settings-inheritance", severity="medium", result="finding"
        )
    return row


def access_posture(config, targets, mappings, excluded, problems):
    """Run at most one isolated interpreter per identity per posture pass."""
    pending = []
    candidates = (
        (service, role, Path(location))
        for location, (owner, role) in targets.items()
        for service in (owner if isinstance(owner, tuple) else (owner,))
    )
    for service, role, path in candidates:
        if len(pending) >= _LIMIT:
            problems.add("settings access target limit reached")
            break
        mapping = mappings.get(service)
        snapshot = _snapshot(path, excluded, mapping)
        pending.append((service, role, path, mapping, snapshot))

    managed = config.get("puid"), config.get("pgid")
    # Do not accidentally use the shared service account for both tests.
    sample = next(i for i in (65534, 65533, 65532) if i not in managed)
    results = {
        actor: _probe(
            identity,
            {
                n: snapshot.request
                for n, (_, role, _, _, snapshot) in enumerate(pending)
                if snapshot and (actor != "service" or role != _APPLICATION)
            },
        )
        for actor, identity in (("service", managed), ("sample", (sample, sample)))
    }
    rows = []
    for index, (service, role, path, mapping, snapshot) in enumerate(pending):
        if snapshot and _snapshot(path, excluded, mapping) != snapshot:
            snapshot = None
        if role != _APPLICATION:
            # Preserve the original static rule and evidence key across upgrades.
            key = "permission-" + role.replace(" ", "-")
            risky = (
                bool(snapshot.mode & (stat.S_IROTH | stat.S_IWOTH))
                if snapshot
                else None
            )
            row = dict(
                key=key,
                service=service,
                severity="info",
                result="unknown" if risky is None else "finding" if risky else "pass",
                summary=f"{role}: world read/write mode bits "
                + ("unknown" if risky is None else "set" if risky else "clear"),
                remediation="Restrict public access and verify the effective access checks separately.",
            )
            if risky:
                row.update(rule=key, severity="medium")
            rows.append(row)
        else:
            rows.append(_inherited(service, snapshot))
        for actor, answers in results.items():
            if actor == "service" and role == _APPLICATION:
                continue
            rows.extend(_rows(service, role, actor, answers.get(index), snapshot))
    if any(row["result"] == "unknown" for row in rows):
        problems.add("some settings access checks unavailable")
    return rows
