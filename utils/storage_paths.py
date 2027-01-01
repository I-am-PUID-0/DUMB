"""Translate declared Linux paths without probing either filesystem.

A mapping is evidence of configuration only: a symlink, mount, remote view or
permission may still prevent access. Never use it as authorization to open a file.
"""

from dataclasses import dataclass, field
from pathlib import PurePosixPath

from utils.service_instances import Provider, ServiceInstance
from utils.shared_storage import StorageError, StorageInventory, validate_root


@dataclass(frozen=True, slots=True)
class Namespace:
    """A trusted caller supplies the current registration revision, not a form."""

    instance: ServiceInstance | None = None
    revision: str | None = None

    def __post_init__(self):
        if self.instance is not None and not isinstance(self.instance, ServiceInstance):
            raise StorageError("Expected a typed service instance.")
        if self.instance and self.instance.provider is Provider.EXTERNAL_API:
            if not isinstance(self.revision, str) or not self.revision:
                raise StorageError("An enrolled service needs a current revision.")
        elif self.revision is not None:
            raise StorageError("Only enrolled services have registration revisions.")


CONTROLLER = Namespace()


@dataclass(frozen=True, slots=True)
class Translation:
    location_id: str
    source: Namespace
    destination: Namespace
    source_path: str = field(repr=False)
    destination_path: str = field(repr=False)
    verified: bool = field(default=False, init=False)


def root_for(inventory: StorageInventory, storage_id: str, namespace: Namespace) -> str:
    """Resolve one exact binding. Never guess a target from its display name."""
    location = inventory.location(storage_id)
    if not isinstance(namespace, Namespace):
        raise StorageError("Select an explicit namespace.")
    if namespace.instance is None:
        root = location.controller_path
    else:
        view = next(
            (v for v in location.views if v.instance == namespace.instance), None
        )
        if view is None or view.revision != namespace.revision:
            raise StorageError("Storage view is missing or its registration changed.")
        root = view.path

    selected = PurePosixPath(root)
    for other in inventory.locations:
        if other.id == storage_id:
            continue
        paths = (
            (other.controller_path,)
            if namespace.instance is None
            else (v.path for v in other.views if v.instance == namespace.instance)
        )
        for path in paths:
            peer = PurePosixPath(path)
            if selected.is_relative_to(peer) or peer.is_relative_to(selected):
                raise StorageError("Overlapping storage locations in this namespace.")
    return root


def translate(
    inventory: StorageInventory,
    storage_id: str,
    path: str,
    *,
    source: Namespace,
    destination: Namespace,
) -> Translation:
    """Translate a root or descendant by relative components, with no fallback."""
    base = PurePosixPath(root_for(inventory, storage_id, source))
    source_path = PurePosixPath(validate_root(path))
    if not source_path.is_relative_to(base):
        raise StorageError("The path is outside the selected storage location.")
    target = PurePosixPath(root_for(inventory, storage_id, destination))
    mapped = validate_root(str(target / source_path.relative_to(base)))
    return Translation(storage_id, source, destination, path, mapped)
