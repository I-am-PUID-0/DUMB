from dataclasses import replace
import unittest
from unittest.mock import Mock

from tests import test_external_integrations as native
from utils.external_credentials import AccessDenied, ExternalAccess
from utils.external_integrations import MappingError, MappingUncertain
from utils.service_instances import Provider, ServiceInstance
from utils.shared_storage import (
    StorageError,
    StorageInventory,
    StorageLocation,
    StorageView,
)
from utils.storage_mapping import StorageBinding, StorageMappings


class DeclaredMappingTests(unittest.TestCase):
    def setUp(self):
        self.app = native.ExternalIntegrationTests()
        self.addCleanup(self.app.doCleanups)
        self.app.setUp()
        self.actor = self.app.access
        consumer = self.app.both[0]
        self.producer = ServiceInstance(Provider.LOCAL, "sabnzbd", "Primary")
        self.remote = ServiceInstance(
            Provider.EXTERNAL_API, consumer.service_key, consumer.id
        )
        self.location = StorageLocation(
            "incoming",
            "downloads",
            "Completed",
            "/data/inbox",
            (
                StorageView(self.producer, "/provider/done"),
                StorageView(self.remote, "/media/inbox", consumer.revision),
            ),
        )
        self.inventory = Mock(return_value=StorageInventory((self.location,)))
        self.binding = StorageBinding("incoming", self.producer, consumer, 7)
        self.selected = (consumer,)
        self.mapper = StorageMappings(
            self.app.links, self.inventory, lambda principal: self.selected
        )

    def preview(self):
        return self.mapper.preview(self.actor, "operator", self.binding)

    def apply(self, review):
        return self.mapper.apply(
            self.actor, "operator", self.binding, review.confirmation, consent=True
        )

    def test_real_native_contract_from_different_namespaces(self):
        preview = self.preview()
        self.assertEqual(preview.action, "create")
        self.assertEqual(preview.change.remote_path, "/provider/done")
        self.assertEqual(preview.change.local_path, "/media/inbox")
        self.assertNotIn("/provider", repr(preview))
        self.assertFalse(self.app.writes())
        with self.assertRaises(StorageError):
            self.mapper.apply(
                self.actor, "operator", self.binding, preview.confirmation
            )
        result = self.apply(preview)
        self.assertEqual(result.outcome, "created")
        self.assertFalse(result.storage_verified)
        self.assertFalse(result.import_verified)
        self.assertEqual(
            self.app.writes()[0][2],
            {k: v for k, v in self.app.row.items() if k != "id"},
        )
        self.assertEqual(self.apply(self.preview()).outcome, "already_present")
        self.assertEqual(len(self.app.writes()), 1)

    def test_review_bound_to_location_and_current_declaration(self):
        for changes in ({"id": "changed"}, {"controller_path": "/data/elsewhere"}):
            with self.subTest(changes=changes):
                self.inventory.return_value = StorageInventory((self.location,))
                self.binding = replace(self.binding, storage_id="incoming")
                review = self.preview()
                changed = replace(self.location, **changes)
                self.inventory.return_value = StorageInventory((changed,))
                self.binding = replace(self.binding, storage_id=changed.id)
                with self.assertRaises(MappingError):
                    self.apply(review)
        self.assertFalse(self.app.writes())

    def test_missing_or_unrelated_bindings_do_not_contact_the_application(self):
        for bad in (
            replace(self.location, kind="library"),
            replace(self.location, views=()),
            replace(
                self.location,
                views=tuple(
                    (
                        replace(view, revision="c" * 32)
                        if view.instance == self.remote
                        else view
                    )
                    for view in self.location.views
                ),
            ),
        ):
            self.inventory.return_value = StorageInventory((bad,))
            with self.assertRaises(StorageError):
                self.preview()
        self.assertFalse(self.app.calls)
        self.inventory.reset_mock()
        with self.assertRaises(AccessDenied):
            self.mapper.preview(ExternalAccess(), "operator", self.binding)
        self.inventory.assert_not_called()

    def test_native_client_type_must_match_the_selected_producer(self):
        self.app.client["implementation"] = "QBittorrent"
        with self.assertRaises(MappingError):
            self.preview()
        self.assertFalse(self.app.writes())

    def test_write_without_readback_is_not_replayed(self):
        review = self.preview()
        self.app.on_post = lambda: native.Response(500)
        with self.assertRaises(MappingUncertain):
            self.apply(review)
        with self.assertRaises(MappingError):
            self.apply(review)
        self.assertEqual(len(self.app.writes()), 1)

    def test_deselection_after_review_prevents_all_requests(self):
        review = self.preview()
        self.app.calls.clear()
        self.selected = ()
        with self.assertRaises(MappingError):
            self.apply(review)
        self.assertEqual(self.app.calls, [])

    def test_nested_controller_path_is_not_a_unique_binding(self):
        other = StorageLocation("nested", "library", "Other", "/data/inbox/other", ())
        self.inventory.return_value = StorageInventory((self.location, other))
        with self.assertRaises(StorageError):
            self.preview()
        self.assertEqual(self.app.calls, [])
