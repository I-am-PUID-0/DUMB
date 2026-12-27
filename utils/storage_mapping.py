"""Derive native mapping reviews from a trusted, current storage declaration.

Rebuild on both preview and apply. The operator identifies the matching native
client number; there is no discovery by label or permission to add a client.
"""

from dataclasses import dataclass, field

from utils.external_enrollment import EnrollmentReceipt
from utils.external_integrations import ExternalIntegrations, MappingRequest
from utils.service_instances import Provider, ServiceInstance
from utils.shared_storage import StorageError, StorageInventory
from utils.storage_paths import CONTROLLER, Namespace, root_for, translate


@dataclass(frozen=True, slots=True)
class DeclaredMapping(MappingRequest):
    """Included in the keyed review fingerprint, not forwarded to the Arr."""

    storage_id: str
    producer_key: str = field(repr=False)
    controller_path: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class StorageBinding:
    storage_id: str
    producer: ServiceInstance
    consumer: EnrollmentReceipt
    client_id: int

    def resolve(self, inventory: StorageInventory) -> DeclaredMapping:
        location = inventory.location(self.storage_id)
        if location.kind != "downloads" or self.producer.provider is not Provider.LOCAL:
            raise StorageError("Choose a local download client and downloads location.")
        implementation = {"sabnzbd": "Sabnzbd", "qbittorrent": "QBittorrent"}.get(
            self.producer.service_key
        )
        if not implementation:
            raise StorageError("Unsupported native download client.")
        source = Namespace(self.producer)
        destination = Namespace(
            ServiceInstance(
                Provider.EXTERNAL_API, self.consumer.service_key, self.consumer.id
            ),
            self.consumer.revision,
        )
        mapping = translate(
            inventory,
            self.storage_id,
            root_for(inventory, self.storage_id, source),
            source=source,
            destination=destination,
        )
        return DeclaredMapping(
            self.consumer,
            self.client_id,
            mapping.source_path,
            mapping.destination_path,
            self.storage_id,
            self.producer.key,
            expected_implementation=implementation,
            controller_path=root_for(inventory, self.storage_id, CONTROLLER),
        )


class StorageMappings:
    """Reuse the enrollment-bound native review; no independent write path."""

    def __init__(self, links: ExternalIntegrations, inventory, selection):
        self.links = links
        self.inventory = inventory
        self.selection = selection

    def preview(self, access, principal, binding: StorageBinding):
        access.require_manage()
        return self.links.preview(
            access,
            principal,
            self.selection(principal),
            binding.resolve(self.inventory()),
        )

    def apply(
        self, access, principal, binding: StorageBinding, confirmation, *, consent=False
    ):
        access.require_manage()
        if consent is not True:
            raise StorageError("Confirm the storage mapping explicitly.")
        return self.links.apply(
            access,
            principal,
            self.selection(principal),
            binding.resolve(self.inventory()),
            confirmation,
            consent=True,
        )
