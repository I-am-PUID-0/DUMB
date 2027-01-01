"""Reviewed replacements of private v1 documents under the connection policy lock.

The host, never the dashboard, chooses the administrators, exact path set and
probe identity. Recovery files contain the previous validated documents only.
Restore them locally under the same directory lock, never through an API flag.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time

from utils import external_connection_policy as policy
from utils.external_credentials import AccessDenied
from utils.external_registry import ExternalRegistry
from utils.service_instances import Provider
from utils.shared_storage import StorageInventory, validate_root
from utils.storage_paths import Namespace, root_for

_LIMITS = {"access": 16384, "storage": 256 * 1024}
_GRANTS = ("manage", "inspect", "activity", "mappings")
_REVIEW_LOCK = threading.Lock()
_REVIEWS = {}


class InvalidEdit(ValueError):
    """An operator should review the proposed change."""


class ReviewConflict(ValueError):
    """The requested review is no longer valid."""


class UncertainEdit(RuntimeError):
    """A replacement is visible but its directory barrier did not complete."""


def _encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=policy._unique)


def _authority(directory, principal):
    try:
        raw, identity = policy.read_private(directory, "admin.json", 65536)
    except FileNotFoundError:
        raise AccessDenied("Connection administration is not enabled.") from None
    rules = _decode(raw)
    options = {"allow_probes", "allow_write_probes", "probe_uid", "probe_gid"}
    if (
        not isinstance(rules, dict)
        or set(rules) - options != {"version", "admins", "roots"}
        or type(rules["version"]) is not int
        or rules["version"] != 1
    ):
        raise ValueError
    policy.validate_grants({"version": 1, "manage": rules["admins"], "inspect": []})
    if principal not in rules["admins"]:
        raise AccessDenied("Connection administration permission required.")
    roots = rules["roots"]
    if (
        not isinstance(roots, list)
        or len(roots) > 256
        or len(set(map(validate_root, roots))) != len(roots)
        or len(set(rules["admins"])) != len(rules["admins"])
        or type(rules.setdefault("allow_probes", False)) is not bool
        or type(rules.setdefault("allow_write_probes", False)) is not bool
        or (rules["allow_write_probes"] and not rules["allow_probes"])
    ):
        raise ValueError
    for key in ("probe_uid", "probe_gid"):
        if rules["allow_probes"] or key in rules:
            value = rules.get(key)
            if type(value) is not int or not 0 < value <= 2147483647:
                raise ValueError
    return rules, (identity.st_dev, identity.st_ino, identity.st_ctime_ns)


def _grants(raw):
    data = _decode(raw)
    policy.validate_grants(data)
    return {"version": 1, **{key: data.get(key, []) for key in _GRANTS}}


def _generation(info):
    # The staging inode and mtime survive rename. Do not depend on a second
    # read of any private document after a successful publication.
    return (info.st_dev, info.st_ino, info.st_mtime_ns) if info else None


def _replace(directory, name, raw):
    temporary = f".admin-{secrets.token_hex(16)}"
    flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
            generation = _generation(os.fstat(fd))
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=directory)
        except OSError:
            pass
        raise
    try:
        os.fsync(directory)
        return generation
    except OSError:
        pass
    raise UncertainEdit


def _publish(directory, kind, previous, proposed):
    # Never follow or clobber an unrelated object in the recovery slot.
    if kind == "access":
        active, backup, pending = (
            "access.json",
            "access.previous.json",
            "access.pending.json",
        )
    elif kind == "storage":
        active, backup, pending = (
            "storage.json",
            "storage.previous.json",
            "storage.pending.json",
        )
    else:
        raise InvalidEdit
    try:
        raw, _ = policy.read_private(directory, backup, _LIMITS[kind])
    except FileNotFoundError:
        pass
    else:
        if kind == "storage":
            StorageInventory.loads(raw)
        else:
            _grants(raw)
    # Do not overwrite a predecessor left by a previous interrupted transaction.
    try:
        os.stat(pending, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise UncertainEdit
    _replace(directory, pending, previous)
    try:
        generation = _replace(directory, active, proposed)
    except OSError:
        # No replacement was published. Keep the existing recovery slot.
        try:
            os.unlink(pending, dir_fd=directory)
            os.fsync(directory)
        except OSError:
            raise UncertainEdit from None
        raise
    # Do not consume the durable fence to promote the predecessor. A failed
    # backup directory barrier must still block further replacements.
    try:
        _replace(directory, backup, previous)
        os.unlink(pending, dir_fd=directory)
    except OSError:
        raise UncertainEdit from None
    try:
        os.fsync(directory)
    except OSError:
        # Active and previous are already durable. Only the retirement of
        # the fence can be lost; a resurrected pending file fails closed.
        pass
    return generation


class Administration:
    """Short-lived snapshot. The caller holds the authorized lease throughout."""

    def __init__(self, directory, principal):
        self.directory = directory
        self.principal = principal
        self.rules, identity = _authority(directory, principal)
        grants, grant_id = policy.read_private(
            directory, "access.json", _LIMITS["access"]
        )
        self.access = _grants(grants)
        if principal not in self.access["manage"]:
            raise AccessDenied("Connection administration requires management.")
        try:
            storage, storage_id = policy.read_private(
                directory, "storage.json", _LIMITS["storage"]
            )
        except FileNotFoundError:
            storage, storage_id = b'{"version":1,"locations":[]}', None
        self.inventory = StorageInventory.loads(storage)
        self._previous = {"access": grants, "storage": storage}
        self._enrolled = {
            row.id: (row.service_key, row.revision)
            for row in ExternalRegistry(policy.ROOT / "registry").list()
        }
        self._storage = json.loads(self.inventory.dumps())
        self._generations = {
            "admin": identity,
            "access": _generation(grant_id),
            "storage": _generation(storage_id),
        }

    @property
    def revision(self):
        stamp = [
            self._generations,
            self._enrolled,
            self.rules,
            self.access,
            self._storage,
        ]
        return hashlib.sha256(_encode(stamp)).hexdigest()

    def view(self):
        return {
            "revision": self.revision,
            "storage": self._storage,
            "access": self.access,
            "protected_principals": self.rules["admins"],
            "roots": self.rules["roots"],
            "allow_probes": self.rules["allow_probes"],
            "allow_write_probes": self.rules["allow_write_probes"],
        }

    def _validate_access(self, raw):
        proposed = _grants(raw)
        for name in _GRANTS:
            if len(set(proposed[name])) != len(proposed[name]):
                raise InvalidEdit
            for admin in self.rules["admins"]:
                if (admin in proposed[name]) != (admin in self.access[name]):
                    raise AccessDenied("Only the host can change administrator grants.")
        if not proposed["manage"]:
            raise InvalidEdit
        return proposed

    def _validate_storage(self, raw):
        inventory = StorageInventory.loads(raw)
        roots = set(self.rules["roots"])
        for location in inventory.locations:
            if root_for(inventory, location.id, Namespace()) not in roots:
                raise InvalidEdit
            for view in location.views:
                ref = view.instance
                if view.path not in roots:
                    raise InvalidEdit
                root_for(inventory, location.id, Namespace(ref, view.revision))
                if ref.provider is Provider.EXTERNAL_API and self._enrolled.get(
                    ref.key
                ) != (ref.service_key, view.revision):
                    raise InvalidEdit
        return json.loads(inventory.dumps())

    def _review(self, kind, document):
        try:
            raw = _encode(document)
            if kind not in _LIMITS or len(raw) > _LIMITS[kind]:
                raise InvalidEdit
            normalized = (
                self._validate_access(raw)
                if kind == "access"
                else self._validate_storage(raw)
            )
            if len(_encode(normalized)) > _LIMITS[kind]:
                raise InvalidEdit
            binding = hashlib.sha256(
                _encode([self.principal, self.revision, kind, normalized])
            ).digest()
            return normalized, binding
        except (TypeError, ValueError, RecursionError):
            pass
        raise InvalidEdit

    def preview(self, kind, document):
        normalized, binding = self._review(kind, document)
        with _REVIEW_LOCK:
            now = time.monotonic()
            for token, (deadline, _) in list(_REVIEWS.items()):
                if deadline <= now:
                    del _REVIEWS[token]
            if len(_REVIEWS) >= 64:
                raise ReviewConflict
            token = secrets.token_urlsafe(32)
            _REVIEWS[token] = now + 300, binding
        return {"document": normalized, "confirmation": token}

    def apply(self, kind, document, confirmation, consent):
        if consent is not True or not isinstance(confirmation, str):
            raise InvalidEdit
        normalized, binding = self._review(kind, document)
        with _REVIEW_LOCK:
            review = _REVIEWS.get(confirmation)
            if (
                not review
                or time.monotonic() >= review[0]
                or not secrets.compare_digest(binding, review[1])
            ):
                raise ReviewConflict
            del _REVIEWS[confirmation]
        self._generations[kind] = _publish(
            self.directory, kind, self._previous[kind], _encode(normalized)
        )
        if kind == "access":
            self.access = normalized
        else:
            self._storage = normalized
        return self.view()
