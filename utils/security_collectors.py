"""Local, read-only security collectors. Run off the API event loop."""

import ctypes
import hashlib
import os
import stat
import struct
from functools import cached_property
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from utils import security_package
from utils.runtime_paths import project_path
from utils.security_access import access_posture
from utils.security_targets import (
    _excluded_mounts,
    binding,
    mapping_for,
    safe_reason,
    verified_target,
)
from utils.security_lxc import GuestScopeLost, guest_account_file, lxc_guest_available
from utils.security_inventory import MAX_ROWS, Inventory, label, service_label, services

_HASH_BUDGET_BYTES = 256 * 1024 * 1024


def _coverage(issues):
    return "Partial: " + "; ".join(sorted(issues)) if issues else "Available"


@contextmanager
def _account_source(root, name, guest):
    if guest:
        with guest_account_file(name) as fd:
            yield fd
        return
    fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        yield fd
    finally:
        os.close(fd)


def _accounts(old, root=Path("/etc"), *, guest=False):
    rows = []
    issues = set()
    for name in ("passwd", "group"):
        try:
            with (
                _account_source(root, name, guest) as fd,
                os.fdopen(fd, errors="replace", closefd=False) as handle,
            ):
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                    raise OSError
                for line in handle:
                    if len(rows) >= MAX_ROWS:
                        issues.add("account limit reached")
                        break
                    fields = line.rstrip().split(":")
                    principal = label(fields[0])
                    if principal == "unknown" or len(fields) < 4:
                        issues.add("some account entries unavailable")
                        continue
                    key = f"{name}:{principal}"
                    row = dict(key=key, service="Linux", severity="info")
                    if name == "passwd":
                        uid, gid = int(fields[2]), int(fields[3])
                        row.update(
                            user=principal,
                            uid=uid,
                            gid=gid,
                            summary=f"User {principal}: UID {uid}, GID {gid}",
                        )
                        if uid == 0 and principal != "root":
                            row.update(
                                rule="additional-uid-zero",
                                severity="high",
                                remediation="Review this root-equivalent user and its origin.",
                            )
                    else:
                        gid = int(fields[2])
                        row.update(
                            group=principal,
                            gid=gid,
                            summary=f"Group {principal}: GID {gid}",
                        )
                        if (
                            principal in {"wheel", "root", "sudo", "docker", "adm"}
                            or gid == 0
                        ):
                            # Compare the complete set, not a shortened display.
                            # Sorting also makes ordering and repeats immaterial.
                            members = sorted(set(fields[3].split(",")) - {""})
                            row["membership_digest"] = hashlib.sha256(
                                "\0".join(members).encode()
                            ).hexdigest()
                            row["members"] = ", ".join(label(m) for m in members)[:512]
                    prior = old.get(key)
                    if (
                        old
                        and not row.get("rule")
                        and (
                            not prior
                            or prior.get("removed")
                            or (
                                "membership_digest" in prior
                                and prior["membership_digest"]
                                != row.get("membership_digest")
                            )
                            or any(
                                row.get(k) != prior.get(k)
                                for k in ("uid", "gid", "members")
                            )
                        )
                    ):
                        row.update(
                            rule=(
                                "privileged-group-change"
                                if "members" in row
                                else "account-change"
                            ),
                            severity="high" if "members" in row else "medium",
                            remediation="Verify the identity or membership change was intentional.",
                        )
                    rows.append(row)
        except (OSError, ValueError):
            issues.add(f"{name} unavailable")
    if not issues:
        seen = {row["key"] for row in rows}
        for key, previous in old.items():
            if key not in seen and not previous.get("removed"):
                rows.append(
                    dict(
                        key=key,
                        service="Linux",
                        summary=f"{key} no longer listed",
                        removed=True,
                        rule="account-removal",
                        severity="medium",
                        remediation="Check planned account and group changes.",
                    )
                )
    return rows, _coverage(issues)


def _sensitive(config, expanded):
    targets = {
        os.path.abspath(
            config.get("_controller_config_path") or "/config/dumb_config.json"
        ): ("DUMB", "controller settings"),
        os.path.abspath(os.getenv("DUMB_AUTH_CONFIG_PATH") or "/config/users.json"): (
            "DUMB",
            "authentication database",
        ),
        "/config/.env": ("DUMB", "environment"),
    }
    if expanded:
        for name, (_, app) in services(config):
            path = app.get("config_file")
            if app.get("enabled") and isinstance(path, str) and path.startswith("/"):
                label_name = service_label(name)
                owner, target = targets.setdefault(
                    path, (label_name, "application settings")
                )
                # Multiple instances can intentionally share one file (rclone).
                # A service declaration never co-owns a controller target.
                if target == "application settings" and label_name != owner:
                    names = owner if isinstance(owner, tuple) else (owner,)
                    if label_name not in names:
                        targets[path] = ((*names, label_name), target)
    return targets


# Watch only selected names. Directory watches survive atomic replacement.
_WATCH = 0x4 | 0x8 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800
_LOST = (
    0x400 | 0x800 | 0x2000 | 0x4000 | 0x8000
)  # delete/move self, unmount, overflow, ignored
_EVENT = struct.Struct("iIII")


class _Watcher:
    def __init__(self):
        self.fd = -1
        self.names = defaultdict(set)
        self.lost = False
        self.changed_names = set()

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self.names.clear()

    @cached_property
    def libc(self):
        return ctypes.CDLL(None, use_errno=True)

    def watch(self, directory, name):
        libc = self.libc
        if self.fd < 0:
            self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            return False
        wd = libc.inotify_add_watch(
            self.fd, f"/proc/self/fd/{directory}".encode(), _WATCH
        )
        if wd < 0:
            return False
        self.names[wd].add(os.fsencode(name))
        return True

    def changed(self):
        if self.fd < 0:
            return False
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return False
        except OSError:
            self.close()
            self.lost = True
            return True
        offset = 0
        dirty = False
        while offset < len(data):
            wd, mask, _, length = _EVENT.unpack_from(data, offset)
            offset += _EVENT.size
            name = data[offset : offset + length].rstrip(b"\x00")
            offset += length
            if mask & _LOST:
                self.lost = True
                return True
            if name in self.names.get(wd, ()):
                self.changed_names.add(name)
                dirty = True
        return dirty


def _mappings(config):
    return {
        service_label(name): mapping_for(config, kind, settings)
        for name, (kind, settings) in services(config)
        if settings.get("enabled") is True
    }


def _descriptor_targets(config, problems):
    # A literal procfs path can provide evidence without reading the target.
    # Translating a managed alias always requires positive local evidence.
    try:
        excluded = _excluded_mounts()
    except (OSError, IndexError):
        problems.add("local mount scope unknown")
        excluded = None
    mappings = _mappings(config)
    targets, checks = {}, {}
    conflicts = set()
    for index, (location, owner) in enumerate(_sensitive(config, True).items()):
        if index >= 256:
            problems.add("sensitive target limit reached")
            break
        path = Path(location)
        names = owner[0] if isinstance(owner[0], tuple) else (owner[0],)
        mapping = mappings.get(names[0])
        if any(mappings.get(name) != mapping for name in names):
            problems.add("ambiguous protected target")
            continue
        if (
            excluded is None
            or path in excluded
            or any(parent in excluded for parent in path.parents)
        ):
            problems.add("local target verification unavailable")
            if (
                path.anchor != "/"
                or ".." in path.parts
                or len(location) > 4096
                or mapping
                and path.is_relative_to(mapping.logical)
            ):
                continue
            observed = None
            actual = location
        else:
            try:
                observed = binding(path, excluded, mapping)
            except (OSError, ValueError):
                problems.add("some protected targets unavailable")
                continue
            # An unlinked file may still have an open descriptor.
            if observed.info is not None and not stat.S_ISREG(observed.info.st_mode):
                problems.add("some protected targets unavailable")
                continue
            actual = str(observed.physical)
        if actual in conflicts or (actual in targets and targets[actual] != owner):
            conflicts.add(actual)
            targets.pop(actual, None)
            problems.add("ambiguous protected target")
            continue
        targets[actual] = owner
        checks[owner] = (
            path,
            excluded,
            mapping,
            observed.holder_identity if observed else None,
        )
    return targets, checks


def _verified_files(inventory, sensitive, checks, problems):
    literal = {
        str(path) for path, _, _, identity in checks.values() if identity is None
    }
    rows = inventory.files(sensitive, literal_only=literal)
    invalid = set()
    for owner, (path, excluded, mapping, identity) in checks.items():
        if identity is None:
            continue
        try:
            if binding(path, excluded, mapping).holder_identity == identity:
                continue
        except (OSError, ValueError):
            pass
        names = owner[0] if isinstance(owner[0], tuple) else (owner[0],)
        invalid.update((name, owner[1]) for name in names)
        problems.add("protected target changed during inspection")
    return [row for row in rows if (row["owner"], row["path"]) not in invalid]


class _UnverifiedLinks(Exception):
    """A shared executable inode cannot safely be read as application code."""


def _hardlink_guard(info, protected, excluded):
    """Check every sensitive binding before reading, even on a digest cache hit."""
    if info.st_nlink == 1:
        return None

    def snapshot():
        if len(protected) > 256:
            raise _UnverifiedLinks
        identities = []
        for path, mapping in protected:
            try:
                target = binding(path, excluded, mapping)
            except (OSError, ValueError) as exc:
                raise _UnverifiedLinks from exc
            other = target.info
            if other is not None and (
                not stat.S_ISREG(other.st_mode) or os.path.samestat(info, other)
            ):
                raise _UnverifiedLinks
            identities.append(target.identity)
        return identities

    initial = snapshot()

    def recheck():
        if initial != snapshot():
            raise _UnverifiedLinks

    return recheck


def _digest(directory, name, expected, recheck=None):
    # Even an atomic swap to a FIFO cannot block the collector. Only regular
    # executables and trusted controller source paths are read and hashed.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before != expected
            or before.st_ctime_ns != expected.st_ctime_ns
        ):
            raise OSError
        if recheck:
            recheck()
        digest = hashlib.sha256()
        remaining = expected.st_size
        while remaining:
            chunk = source.read(min(remaining, 262144))
            if not chunk:
                raise OSError
            digest.update(chunk)
            remaining -= len(chunk)
        if os.fstat(fd).st_ctime_ns != expected.st_ctime_ns:
            raise OSError
        return digest.hexdigest()


def _signature(metadata):
    return ":".join(
        map(
            str,
            (
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
                metadata.st_size,
            ),
        )
    )


def _file_row(
    directory,
    name,
    info,
    row,
    prior,
    executable,
    budget,
    digests,
    issues,
    protected,
    excluded,
):
    if info is None:
        row.update(
            state="absent",
            coverage="absent",
            reason="No file at the monitored location.",
        )
        if prior.get("state") == "present" or prior.get("rule") == "target-missing":
            row.update(
                rule="target-missing",
                severity="high",
                remediation="Check for a planned removal or restore the required file.",
            )
        return
    if not stat.S_ISREG(info.st_mode):
        row.update(
            state="not a regular file",
            coverage="unavailable",
            reason="Not a regular file; links and devices are not followed.",
            rule="unexpected-file-type",
            severity="high",
            remediation="Review the file type. Symlinks and devices are not followed.",
        )
        return

    signature = _signature(info)
    row.update(
        state="present",
        mode=oct(stat.S_IMODE(info.st_mode)),
        owner=info.st_uid,
        group=info.st_gid,
        signature=signature,
    )
    row["coverage"] = "metadata"
    if executable:
        try:
            recheck = _hardlink_guard(info, protected, excluded)
            fingerprint = None
            fresh = False
            if signature in digests:
                fingerprint = digests[signature]
            elif prior.get("signature") == signature and prior.get("fingerprint"):
                fingerprint = prior["fingerprint"]
            elif info.st_size <= budget[0]:
                budget[0] -= info.st_size
                fingerprint = _digest(directory, name, info, recheck)
                fresh = True
            else:
                issues.add("hash budget reached; metadata only for remaining files")
                row["reason"] = "Hash budget reached."
            if fingerprint:
                if recheck:
                    recheck()
                row["fingerprint"] = fingerprint
                if fresh:
                    # Only new, verified hashes satisfy another target's refresh.
                    digests[signature] = fingerprint
        except _UnverifiedLinks:
            row["reason"] = "Cannot exclude a hard link to protected contents."
            issues.add("some executable hashes unavailable")
        if row.get("fingerprint"):
            row["coverage"] = "fingerprinted"
    else:
        row["reason"] = "Sensitive contents are not hashed."
    # Never store a digest of credentials. Metadata including inode and nanosecond
    # ctime detects replacements, ownership, permission and content changes.
    if (
        prior.get("state") == "present"
        and prior.get("signature")
        and prior["signature"] != signature
    ):
        row["change"] = (
            "replaced"
            if prior["signature"].split(":")[:2] != signature.split(":")[:2]
            else "modified"
        )
        if not executable:
            row.update(
                rule="settings-changed",
                severity="low",
                remediation="Compare with expected configuration and account changes. The writer is unknown.",
            )
    if prior.get("state") == "absent":
        row["change"] = "created"
    if executable:
        baseline = (
            prior.get("baseline") or prior.get("fingerprint") or row.get("fingerprint")
        )
        if baseline:
            row["baseline"] = baseline
        if baseline and row.get("fingerprint") and baseline != row["fingerprint"]:
            row.update(
                rule="executable-integrity",
                severity="high",
                remediation="Compare with the expected release or startup source. A local hash is not proof of provenance.",
            )
    if info.st_mode & (stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID):
        row.update(
            rule="unsafe-mode",
            severity="high",
            remediation="Review world-write and set-ID bits before changing permissions.",
        )


def _posture(config, inventory, problems):
    rows = []

    def check(key, title, risky, advice, severity="medium", service="DUMB"):
        row = dict(
            key=key,
            service=service,
            summary=title if risky is None else f"{title}: {'no' if risky else 'yes'}",
            result="unknown" if risky is None else ("finding" if risky else "pass"),
            severity="info",
            remediation=advice,
        )
        if risky:
            row.update(rule=key, severity=severity)
        rows.append(row)

    auth = config.get("_auth_enabled")
    check(
        "authentication",
        "DUMB authentication enabled",
        not auth if auth is not None else None,
        "Enable local or external sign-in before exposing the dashboard.",
        "high",
    )
    check(
        "proxy-trust",
        "Forwarded IP allowlist is not a wildcard",
        "*"
        in [entry.strip() for entry in os.getenv("FORWARDED_ALLOW_IPS", "").split(",")],
        "Trust only the proxies that actually forward requests.",
    )
    check(
        "management-socket",
        "No accessible Docker management socket",
        any(
            os.access(path, os.W_OK)
            for path in ("/var/run/docker.sock", "/run/docker.sock")
        ),
        "Remove unnecessary management socket mounts.",
        "high",
    )
    cap = inventory.rows.get(inventory.pid, {}).get("capabilities")
    check(
        "mount-privileges",
        "Controller runs without CAP_SYS_ADMIN",
        bool(int(cap, 16) & (1 << 21)) if cap else None,
        "FUSE and mount services can require this capability. Review enabled services before reducing it.",
        "low",
    )
    try:
        excluded = _excluded_mounts()
    except (OSError, IndexError):
        excluded = None
        problems.add("local mount scope unknown")
    rows.extend(
        access_posture(
            config,
            _sensitive(config, config.get("_integrity_expanded", False)),
            _mappings(config),
            excluded,
            problems,
        )
    )
    for name, (kind, settings) in services(config):
        if not settings.get("enabled"):
            continue
        if kind in {"postgres", "dumb_api_service", "pgadmin"}:
            host = settings.get("host") or settings.get("default_server")
            check(
                "bind-" + kind,
                "Configured administrative bind is not a wildcard",
                host in {"0.0.0.0", "::", "[::]", "*"} if host else None,
                "Review actual listeners and host firewall. A wildcard bind is not proof of Internet exposure.",
                service=service_label(name),
            )
    return rows


class Collector:
    """Invoke serially, including close/notification polling, from the security worker."""

    def __init__(self):
        self._watcher = _Watcher()
        self._dirty_names = set()
        self._watch_lost = False
        self._verified = {}
        self._inspected = {}
        self._images = None
        self._recheck = False

    def close(self):
        self._watcher.close()
        self._verified.clear()
        self._inspected.clear()
        self._images = None
        self._recheck = False

    def files_changed(self):
        return (
            self._watcher.changed()
            or self._recheck
            or self._watch_lost
            or bool(self._dirty_names)
        )

    def committed(self):
        """Permit reuse only for targets inspected in this committed pass."""
        # Unavailable, stopped, truncated and over-budget targets retain their
        # last successful baseline, but must be rehashed on their next scan.
        # Do not treat their absence as a new event and spin while unavailable.
        self._verified, self._inspected = self._inspected, {}
        self._dirty_names.clear()
        self._watch_lost = False

    def _integrity(self, config, inventory, old):
        expanded = config.get("_integrity_expanded", False)
        targets = {
            path: (owner, target, False)
            for path, (owner, target) in _sensitive(config, expanded).items()
        }
        if inventory.container:
            for filename in ("passwd", "group", "crontab"):
                targets[f"/etc/{filename}"] = ("Linux", filename, False)
        mappings = _mappings(config)
        # Never hash a protected file through its other, physical spelling,
        # even if expanded settings inspection is currently off.
        protected = set()
        protected_bindings = []
        for location, (owner, _) in _sensitive(config, True).items():
            path = Path(location)
            protected.add(path)
            for name in owner if isinstance(owner, tuple) else (owner,):
                mapping = mappings.get(name)
                protected_bindings.append((path, mapping))
                if mapping and path.is_relative_to(mapping.logical):
                    protected.add(mapping.translated(path))
        for location, (_, _, executable) in targets.items():
            if not executable and Path(location) not in protected:
                protected_bindings.append((Path(location), None))
                protected.add(Path(location))
        for filename in security_package.TARGETS:
            targets.setdefault(str(project_path(filename)), ("DUMB", filename, True))
        # Shared runtimes (e.g. Node) still need independent service baselines,
        # update context and findings. Never promote a sensitive file to code.
        candidates = [
            (location, (name, target, executable))
            for location, (owner, target, executable) in targets.items()
            for name in (owner if isinstance(owner, tuple) else (owner,))
        ]
        candidates.extend(
            (path, (service_label(service), "executable", True))
            for service, path in inventory.executables.items()
            if path not in targets or targets[path][2]
        )

        updating = {service_label(name) for name in config.get("_updating", ())}
        issues = set(inventory.partial)
        self._watcher.changed()
        # Watchers are rebuilt below; retain every observed invalidation until
        # the monitor confirms its transaction, including across failed retries.
        self._dirty_names.update(self._watcher.changed_names)
        self._watcher.changed_names.clear()
        self._watch_lost |= self._watcher.lost
        self._watcher.lost = False
        if self._watch_lost:
            issues.add("file watch interrupted; rechecked current targets")
        self._watcher.close()
        self._recheck = False
        self._inspected.clear()
        self._images = dict(inventory.executables)
        try:
            excluded = _excluded_mounts()
        except (OSError, IndexError):
            return [], "Unavailable: local mount scope unknown"
        rows = []
        package_root = project_path("main.py").parent
        package = security_package.snapshot(inventory, package_root, protected)
        controller_rows = []
        budget = [_HASH_BUDGET_BYTES]
        digests = {}
        for location, (service, target, executable) in candidates:
            if len(rows) >= 256:
                issues.add("target limit reached")
                break
            path = Path(location)
            key = f"{service}:{target}"
            row = dict(key=key, service=service, path=target, severity="info")
            prior = old.get(key, {})
            controller_file = (
                executable
                and service == "DUMB"
                and target in security_package.TARGETS
                and path == package_root / target
            )
            observed = None
            # On coarse filesystems a same-size rewrite can preserve all
            # sampled metadata. An observed write invalidates the digest cache.
            if executable and (
                # Never claim an image match using an old cached digest.
                (controller_file and package is not None)
                or self._watch_lost
                or os.fsencode(path.name) in self._dirty_names
                or self._verified.get(key) != prior.get("fingerprint")
            ):
                prior = {**prior, "fingerprint": None}
            try:
                with verified_target(
                    path, excluded, mappings.get(service), self._watcher.watch
                ) as (directory, observed, watched):
                    row["watch"] = "active" if watched else "periodic"
                    if not watched:
                        issues.add(
                            "file notifications unavailable; periodic checks only"
                        )
                    _file_row(
                        directory,
                        path.name,
                        observed.info,
                        row,
                        prior,
                        executable and observed.physical not in protected,
                        budget,
                        digests,
                        issues,
                        protected_bindings,
                        excluded,
                    )
                if not watched:
                    row["reason"] = (
                        row.get("reason", "")
                        + " File notifications unavailable; periodic checks only."
                    ).strip()
            except (OSError, AttributeError, ValueError) as exc:
                issues.add("some targets unavailable or excluded")
                # Do not retain evidence captured through a changed binding.
                row = dict(
                    key=key,
                    service=service,
                    path=target,
                    severity="info",
                    state="unavailable",
                    coverage="unavailable",
                    watch="unavailable",
                    reason=safe_reason(exc),
                )
            if row.get("fingerprint") and row.get("state") == "present":
                self._inspected[key] = row["fingerprint"]
            if prior.get("baseline"):
                row["baseline"] = prior["baseline"]
            if (
                executable
                and prior.get("baseline")
                and row.get("coverage") == "metadata"
                and (row.get("change") or prior.get("rule") == "executable-unverified")
                and row.get("rule") != "unsafe-mode"
            ):
                row.update(
                    rule="executable-unverified",
                    severity="high",
                    remediation="The executable changed, but its saved hash could not be checked. Review its identity and links.",
                )
            if executable and service in updating:
                row["context"] = "service update; verify provenance separately"
            row["summary"] = f"{target}: {row.get('change', row['state'])}"
            rows.append(row)
            if controller_file:
                controller_rows.append(
                    (row, prior, observed.info if observed else None)
                )
        security_package.annotate(
            controller_rows,
            package,
            (
                security_package.snapshot(inventory, package_root, protected)
                if package
                else None
            ),
        )
        # Keep the expected hash even when an enabled application is stopped
        # or temporarily unreadable. Never consult a previously saved path.
        active = {
            service_label(name)
            for name, (_, profile) in services(config)
            if profile.get("enabled")
        }
        present = {row["key"] for row in rows}
        for key, prior in old.items():
            if (
                prior.get("path") == "executable"
                and prior.get("baseline")
                and prior.get("service") in active
                and key not in present
            ):
                rows.append(
                    dict(
                        key=key,
                        path="executable",
                        service=prior["service"],
                        state="unavailable",
                        coverage="unavailable",
                        watch="unavailable",
                        reason="No verified running executable.",
                        summary="Executable not currently observed",
                        baseline=prior["baseline"],
                        severity="info",
                    )
                )
                issues.add("some executable targets not observed")
        return rows, _coverage(issues)

    def _reject_guest_batch(self):
        # A transient loss may recover before the scheduler next checks
        # scope. Keep a rescan pending until rebuilt watches are committed.
        self.close()
        self._watch_lost = True
        raise GuestScopeLost("Guest scope changed during collection")

    def collect(self, sections, config, managed, previous):
        coverage = {}
        # Inherent limits (e.g. owned sockets only) differ from losing a
        # sample to a read error or budget. Only the latter blocks comparison
        # against earlier observations within the same scope.
        complete = {}
        result = {"coverage": coverage, "_complete": complete}
        inventory = Inventory(config, managed)
        guest = getattr(inventory, "lxc_guest", False)
        if guest:
            coverage["scope"] = (
                "Dedicated LXC: guest processes and local accounts, not the Proxmox host"
            )
        elif config.get("_lxc_guest"):
            # The scheduler already selected guest scope. Do not merge a
            # narrower sample into it if evidence vanished in between.
            self._reject_guest_batch()

        def old(section):
            return {item["key"]: item for item in previous.get(section, [])}

        if "accounts" in sections:
            if inventory.container:
                result["accounts"], coverage["accounts"] = _accounts(
                    old("accounts"), guest=guest
                )
            else:
                result["accounts"] = []
                coverage["accounts"] = (
                    "Unavailable: installation account boundary not established"
                )

        if sections - {"accounts"}:
            file_problems = set()
            sensitive, checks = (
                _descriptor_targets(config, file_problems)
                if "files" in sections
                else ({}, {})
            )
            processes = inventory.scan("network" in sections, sensitive)
            if "processes" in sections:
                # Services launched after the initial scan need file watches
                # before the next scheduled multi-hour integrity pass.
                if self._images is not None and any(
                    self._images.get(name) != image
                    for name, image in inventory.executables.items()
                ):
                    self._recheck = True
                result["processes"] = processes
                complete["processes"] = getattr(
                    inventory, "complete", not inventory.partial
                )
                coverage["processes"] = _coverage(inventory.partial)
            if "files" in sections:
                result["files"] = _verified_files(
                    inventory, sensitive, checks, file_problems
                )
                complete["files"] = not file_problems and getattr(
                    inventory, "complete", not inventory.partial
                )
                coverage["files"] = _coverage(
                    inventory.partial
                    | file_problems
                    | {"sampled descriptors, not reads"}
                )
            if "network" in sections:
                result["network"] = inventory.network(
                    config.get("_listeners_only", False)
                )
                complete["network"] = getattr(
                    inventory, "complete", not inventory.partial
                )
                coverage["network"] = _coverage(
                    inventory.partial
                    | {"sampled owned sockets only; shared interfaces excluded"}
                )
            if "integrity" in sections:
                result["integrity"], coverage["integrity"] = self._integrity(
                    config, inventory, old("integrity")
                )
            if "posture" in sections:
                problems = {"external reachability and TLS termination unknown"}
                result["posture"] = _posture(config, inventory, problems)
                coverage["posture"] = _coverage(problems)
        if guest and not lxc_guest_available():
            self._reject_guest_batch()
        for section in sections:
            if len(result[section]) > MAX_ROWS:
                complete[section] = False
                result[section] = result[section][:MAX_ROWS]
                coverage[section] = (
                    f"Partial: truncated at {MAX_ROWS} rows; " + coverage[section]
                )
        return result
