"""Operator-owned storage declarations. Never interpret a client-supplied path."""

import os
import stat

from utils.service_instances import ServiceInstance, Provider
from utils.shared_storage import StorageInventory, StorageError
from utils.storage_paths import root_for, Namespace


def declarations(directory, *, read_only=False):
    """Mutations must not invalidate an unresolved storage predecessor."""
    if not read_only:
        try:
            os.stat("storage.pending.json", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise StorageError("Reconcile the pending storage replacement first.")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open("storage.json", flags, dir_fd=directory)
    except FileNotFoundError:
        return StorageInventory(())
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            info.st_uid != os.geteuid()
            or info.st_mode != stat.S_IFREG | 0o600
            or info.st_nlink != 1
            or info.st_size > 256 * 1024
        ):
            raise PermissionError
        raw = stream.read(256 * 1024 + 1)
        after = os.fstat(stream.fileno())
        if len(raw) != info.st_size or info.st_ctime_ns != after.st_ctime_ns:
            raise StorageError("Storage declarations changed while reading.")
    return StorageInventory.loads(raw)


def references(inventory, service_id):
    return any(
        view.instance.provider is Provider.EXTERNAL_API
        and view.instance.key == service_id
        for location in inventory.locations
        for view in location.views
    )


def choices(inventory, receipt):
    target = Namespace(
        ServiceInstance(Provider.EXTERNAL_API, receipt.service_key, receipt.id),
        receipt.revision,
    )
    options = []
    for location in inventory.locations:
        if location.kind != "downloads" or not any(
            view.instance == target.instance for view in location.views
        ):
            continue
        root_for(inventory, location.id, Namespace())
        root_for(inventory, location.id, target)
        for view in location.views:
            producer = view.instance
            if producer.provider is Provider.LOCAL and producer.service_key in (
                "sabnzbd",
                "qbittorrent",
            ):
                root_for(inventory, location.id, Namespace(producer))
                options.append(
                    {
                        "storage_id": location.id,
                        "label": location.label,
                        "producer_family": producer.service_key,
                        "producer_key": producer.key,
                    }
                )
    return options
