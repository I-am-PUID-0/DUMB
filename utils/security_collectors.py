"""Local, read-only security collectors. Run off the API event loop."""

import ctypes
import hashlib
import os
import re
import stat
import struct
from functools import cached_property
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from utils.runtime_paths import project_path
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
                targets[path] = (service_label(name), "application settings")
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


def _excluded_mounts():
    """Fail closed for unknown filesystems, even at a bind-mounted file."""
    excluded = set()
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as mounts:
        for line in mounts:
            head, _, tail = line.partition(" - ")
            if tail.split()[0] not in {
                "overlay",
                "ext2",
                "ext3",
                "ext4",
                "btrfs",
                "xfs",
                "zfs",
                "tmpfs",
                "ramfs",
                "squashfs",
                "f2fs",
                "rootfs",
                "bcachefs",
            }:
                excluded.add(
                    Path(
                        re.sub(
                            r"\\([0-7]{3})",
                            lambda m: chr(int(m[1], 8)),
                            head.split()[4],
                        )
                    )
                )
    return excluded


@contextmanager
def _directory(path, excluded):
    if (
        not path.is_absolute()
        or path.anchor != "/"
        or ".." in path.parts
        or path in excluded
        or any(parent in excluded for parent in path.parents)
    ):
        raise PermissionError
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_PATH
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:-1]:
            replacement = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = replacement
        yield fd
    finally:
        os.close(fd)


def _digest(directory, name, expected):
    # Even an atomic swap to a FIFO cannot block the collector. Only regular
    # executables and trusted controller source paths are read and hashed.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before != expected:
            raise OSError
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


def _file_row(directory, name, row, prior, executable, budget, digests, issues):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        row.update(state="absent")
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
    if executable:
        if signature in digests:
            row["fingerprint"] = digests[signature]
        elif prior.get("signature") == signature and prior.get("fingerprint"):
            row["fingerprint"] = prior["fingerprint"]
        elif info.st_size <= budget[0]:
            budget[0] -= info.st_size
            # Only newly computed hashes can satisfy another target's forced
            # refresh. Its sibling's old fingerprint is not fresh evidence.
            row["fingerprint"] = digests[signature] = _digest(directory, name, info)
        else:
            issues.add("hash budget reached; metadata only for remaining files")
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


def _posture(config, inventory):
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
    for path, (_, target) in _sensitive(config, False).items():
        try:
            info = os.lstat(path)
            unsafe = (
                bool(info.st_mode & (stat.S_IROTH | stat.S_IWOTH))
                if stat.S_ISREG(info.st_mode)
                else None
            )
        except OSError:
            unsafe = None
        check(
            "permission-" + target.replace(" ", "-"),
            f"{target}: not world-readable or writable",
            unsafe,
            "Restrict access while retaining permissions for the configured service account.",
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
        for filename in ("main.py", "utils/processes.py", "api/api_service.py"):
            targets[str(project_path(filename))] = ("DUMB", filename, True)
        # Shared runtimes (e.g. Node) still need independent service baselines,
        # update context and findings. Never promote a sensitive file to code.
        candidates = list(targets.items())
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
            # On coarse filesystems a same-size rewrite can preserve all
            # sampled metadata. An observed write invalidates the digest cache.
            if executable and (
                self._watch_lost
                or os.fsencode(path.name) in self._dirty_names
                or self._verified.get(key) != prior.get("fingerprint")
            ):
                prior = {**prior, "fingerprint": None}
            try:
                with _directory(path, excluded) as directory:
                    if not self._watcher.watch(directory, path.name):
                        issues.add(
                            "file notifications unavailable; periodic checks only"
                        )
                    _file_row(
                        directory,
                        path.name,
                        row,
                        prior,
                        executable,
                        budget,
                        digests,
                        issues,
                    )
            except (OSError, AttributeError, ValueError):
                issues.add("some targets unavailable or excluded")
                row.update(state="unavailable")
            if row.get("fingerprint") and row.get("state") == "present":
                self._inspected[key] = row["fingerprint"]
            if prior.get("baseline"):
                row["baseline"] = prior["baseline"]
            if executable and service in updating:
                row["context"] = "service update; verify provenance separately"
            row["summary"] = f"{target}: {row.get('change', row['state'])}"
            rows.append(row)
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
            sensitive = _sensitive(config, True) if "files" in sections else {}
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
                result["files"] = inventory.files(sensitive)
                complete["files"] = getattr(
                    inventory, "complete", not inventory.partial
                )
                coverage["files"] = _coverage(
                    inventory.partial | {"sampled descriptors, not reads"}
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
                result["posture"] = _posture(config, inventory)
                coverage["posture"] = _coverage(
                    {"external reachability and TLS termination unknown"}
                )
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
