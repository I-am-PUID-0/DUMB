"""Operator-declared logical storage, not evidence of access or mount identity.

This module only reads and writes an in-memory document supplied by the caller.
It never opens a path, resolves a symlink, imports setup settings or probes a
service. Consumers must still validate enrollment, current grants and mounts
before use. Labels are display text; only stable IDs are references.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from utils.service_instances import Provider, ServiceInstance


class StorageError(ValueError):
    """Invalid or ambiguous declaration; never echo private document contents."""


_VERSION = 1
_MAX_BYTES = 256 * 1024
_MAX_LOCATIONS = 64
_MAX_VIEWS = 64
_PROVIDERS = {"local": Provider.LOCAL, "external_api": Provider.EXTERNAL_API}
_RESERVED = frozenset("""
    api bin boot cache config dev dumb etc healthcheck home lib lib32 lib64
    log main.py opt proc root run sbin sys usr utils var venv workspace workspaces
    """.split())
_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_TOKEN = re.compile(r"[0-9a-f]{32}")


def _text(value, limit=120):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.isprintable()
        and value.strip() == value
    )


def validate_root(path: str) -> str:
    """Accept canonical absolute Linux directories without resolving them."""
    if (
        not _text(path, 4095)
        or not path.startswith("/")
        or "\\" in path
        or len(path.encode("utf-8")) > 4095
        or path in {"/data", "/mnt", "/srv", "/tmp"}
    ):
        raise StorageError("Invalid storage directory.")
    parts = path.split("/")[1:]
    if parts[0] in _RESERVED or any(
        part in ("", ".", "..")
        or part.startswith(".dumb-")
        or len(part.encode("utf-8")) > 255
        for part in parts
    ):
        raise StorageError("Unsafe or ambiguous storage directory.")
    return path


@dataclass(frozen=True, slots=True)
class StorageView:
    instance: ServiceInstance
    path: str = field(repr=False)
    revision: str | None = None

    def __post_init__(self):
        ref = self.instance
        if (
            not isinstance(ref, ServiceInstance)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", ref.service_key)
            or not _text(ref.key)
        ):
            raise StorageError("Invalid consumer identity.")
        if ref.provider is Provider.EXTERNAL_API:
            if (
                not _TOKEN.fullmatch(ref.key)
                or not isinstance(self.revision, str)
                or not _TOKEN.fullmatch(self.revision)
                or self.revision == ref.key
            ):
                raise StorageError("Expected an external identity and revision.")
        elif ref.provider is not Provider.LOCAL or self.revision is not None:
            raise StorageError("Unexpected provider or revision.")
        validate_root(self.path)

    def _document(self):
        ref = self.instance
        document = {
            "provider": ref.provider.name.lower(),
            "service_key": ref.service_key,
            "key": ref.key,
            "path": self.path,
        }
        if self.revision is not None:
            document["revision"] = self.revision
        return document


@dataclass(frozen=True, slots=True)
class StorageLocation:
    id: str
    kind: str
    label: str = field(repr=False)
    controller_path: str = field(repr=False)
    views: tuple[StorageView, ...]

    def __post_init__(self):
        if (
            not isinstance(self.id, str)
            or not _ID.fullmatch(self.id)
            or self.kind not in ("downloads", "library", "debrid")
            or not _text(self.label)
        ):
            raise StorageError("Invalid storage identity, role or label.")
        validate_root(self.controller_path)
        if (
            not isinstance(self.views, tuple)
            or len(self.views) > _MAX_VIEWS
            or not all(isinstance(view, StorageView) for view in self.views)
            or len({view.instance for view in self.views}) != len(self.views)
        ):
            raise StorageError("Invalid or duplicate storage views.")
        ordered = sorted(
            self.views,
            key=lambda view: (
                view.instance.provider.name,
                view.instance.service_key,
                view.instance.key,
            ),
        )
        object.__setattr__(self, "views", tuple(ordered))

    def _document(self):
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "controller_path": self.controller_path,
            "views": [view._document() for view in self.views],
        }


def _object(pairs):
    document = dict(pairs)
    if len(document) != len(pairs):
        raise StorageError("Duplicate storage document keys.")
    return document


def _view(item):
    if not isinstance(item, dict):
        raise StorageError("Invalid storage view.")
    keys = {"provider", "service_key", "key", "path"}
    provider = _PROVIDERS[item["provider"]]
    if provider is Provider.EXTERNAL_API:
        keys.add("revision")
    if set(item) != keys:
        raise StorageError("Unexpected storage view fields.")
    instance = ServiceInstance(provider, item["service_key"], item["key"])
    return StorageView(instance, item["path"], item.get("revision"))


def _location(item):
    if (
        not isinstance(item, dict)
        or set(item) != {"id", "kind", "label", "controller_path", "views"}
        or not isinstance(item["views"], list)
        or len(item["views"]) > _MAX_VIEWS
    ):
        raise StorageError("Invalid storage location fields.")
    return StorageLocation(
        item["id"],
        item["kind"],
        item["label"],
        item["controller_path"],
        tuple(_view(view) for view in item["views"]),
    )


@dataclass(frozen=True, slots=True)
class StorageInventory:
    locations: tuple[StorageLocation, ...]

    def __post_init__(self):
        if (
            not isinstance(self.locations, tuple)
            or len(self.locations) > _MAX_LOCATIONS
        ):
            raise StorageError("Invalid storage inventory size.")
        ids, labels, roots, paths = set(), set(), set(), set()
        external = {}
        for location in self.locations:
            if not isinstance(location, StorageLocation):
                raise StorageError("Expected a storage location.")
            label = location.label.casefold()
            if (
                location.id in ids
                or label in labels
                or location.controller_path in roots
            ):
                raise StorageError("Ambiguous storage identity, label or root.")
            ids.add(location.id)
            labels.add(label)
            roots.add(location.controller_path)
            for view in location.views:
                ref = view.instance
                if (ref, view.path) in paths:
                    raise StorageError("A consumer path names multiple locations.")
                paths.add((ref, view.path))
                if ref.provider is Provider.EXTERNAL_API:
                    current = (ref.service_key, view.revision)
                    if external.setdefault(ref.key, current) != current:
                        raise StorageError(
                            "Inconsistent external identity or revision."
                        )
        ordered = sorted(self.locations, key=lambda location: location.id)
        object.__setattr__(self, "locations", tuple(ordered))
        if len(self.dumps().encode("utf-8")) > _MAX_BYTES:
            raise StorageError("Storage document exceeds the size limit.")

    def location(self, storage_id: str) -> StorageLocation:
        for location in self.locations:
            if location.id == storage_id:
                return location
        raise StorageError("Unknown storage location.")

    def dumps(self) -> str:
        return json.dumps(
            {
                "version": _VERSION,
                "locations": [loc._document() for loc in self.locations],
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def loads(cls, raw: bytes | str) -> StorageInventory:
        """Parse bounded UTF-8 JSON, including duplicate key checks at every level."""
        if not isinstance(raw, (bytes, str)) or len(raw) > _MAX_BYTES:
            raise StorageError("Expected a bounded storage document.")
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            elif len(raw.encode("utf-8")) > _MAX_BYTES:
                raise StorageError("Storage document exceeds the size limit.")
            data = json.loads(raw, object_pairs_hook=_object)
            if (
                not isinstance(data, dict)
                or set(data) != {"version", "locations"}
                or type(data["version"]) is not int
                or data["version"] != _VERSION
                or not isinstance(data["locations"], list)
                or len(data["locations"]) > _MAX_LOCATIONS
            ):
                raise StorageError("Unsupported storage inventory document.")
            return cls(tuple(_location(item) for item in data["locations"]))
        except (ValueError, TypeError, KeyError, RecursionError):
            # Decoder and lookup errors may retain private input.
            pass
        raise StorageError("Invalid storage inventory document.")
