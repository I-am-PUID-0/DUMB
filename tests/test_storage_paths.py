import unittest
from dataclasses import replace
from unittest.mock import patch

from utils.service_instances import Provider, ServiceInstance
from utils.shared_storage import (
    StorageError,
    StorageInventory,
    StorageLocation,
    StorageView,
)
from utils.storage_paths import CONTROLLER, Namespace, root_for, translate


class StoragePathTests(unittest.TestCase):
    def setUp(self):
        self.local = Namespace(ServiceInstance(Provider.LOCAL, "radarr", "Movies"))
        self.downloader = Namespace(
            ServiceInstance(Provider.LOCAL, "sabnzbd", "Movies")
        )
        self.remote = Namespace(
            ServiceInstance(Provider.EXTERNAL_API, "radarr", "a" * 32), "b" * 32
        )
        self.downloads = StorageLocation(
            "downloads",
            "downloads",
            "Shared",
            "/data/downloads",
            (
                StorageView(self.local.instance, "/downloads"),
                StorageView(self.downloader.instance, "/completed"),
                StorageView(
                    self.remote.instance, "/mnt/downloads", self.remote.revision
                ),
            ),
        )
        self.inventory = StorageInventory((self.downloads,))

    def test_ordered_views_preserve_exact_suffix_and_do_not_touch_storage(self):
        with (
            patch("os.stat", side_effect=AssertionError),
            patch("socket.getaddrinfo", side_effect=AssertionError),
        ):
            for source, base in (
                (CONTROLLER, "/data/downloads"),
                (self.local, "/downloads"),
                (self.downloader, "/completed"),
            ):
                for suffix in ("", "/Movies/Film.mkv", "/Series 01/.hidden/台灣"):
                    mapped = translate(
                        self.inventory,
                        "downloads",
                        base + suffix,
                        source=source,
                        destination=self.remote,
                    )
                    self.assertFalse(mapped.verified)
                    self.assertNotIn(base, repr(mapped))
                    self.assertEqual(mapped.destination_path, "/mnt/downloads" + suffix)
                    reverse = translate(
                        self.inventory,
                        "downloads",
                        mapped.destination_path,
                        source=self.remote,
                        destination=source,
                    )
                    self.assertEqual(reverse.destination_path, base + suffix)

    def test_disjoint_library_and_debrid_namespaces(self):
        locations = tuple(
            StorageLocation(
                key, kind, key.title(), base, (StorageView(self.local.instance, view),)
            )
            for key, kind, base, view in (
                ("films", "library", "/data/movies", "/movies"),
                ("streams", "debrid", "/mnt/debrid", "/stream"),
            )
        )
        inventory = StorageInventory((*locations, self.downloads))
        self.assertEqual(root_for(inventory, "streams", self.local), "/stream")
        self.assertEqual(root_for(inventory, "films", CONTROLLER), "/data/movies")
        with self.assertRaises(StorageError):
            root_for(inventory, "films", self.remote)

    def test_missing_stale_or_changed_binding_fails_in_both_directions(self):
        for wrong in (
            replace(self.remote, revision="c" * 32),
            Namespace(replace(self.local.instance, key="Movies 4K")),
            Namespace(
                replace(self.remote.instance, service_key="sonarr"),
                self.remote.revision,
            ),
        ):
            with self.assertRaises(StorageError):
                root_for(self.inventory, "downloads", wrong)
            with self.assertRaises(StorageError):
                translate(
                    self.inventory,
                    "downloads",
                    "/completed",
                    source=self.downloader,
                    destination=wrong,
                )
        with self.assertRaises(StorageError):
            Namespace(self.remote.instance)
        with self.assertRaises(StorageError):
            Namespace(self.local.instance, "x")
        with self.assertRaises(StorageError):
            root_for(self.inventory, "missing", self.remote)

    def test_rejects_substring_matches_and_noncanonical_paths(self):
        for path in (
            "/downloads2/a",
            "/Downloads/a",
            "/downloads/../movies",
            "/downloads/./a",
            "/downloads//a",
            "relative",
            "//downloads/a",
            "/downloads/",
            "/downloads/line\nbreak",
            "/downloads/a\\b",
        ):
            with self.subTest(path=path), self.assertRaises(StorageError):
                translate(
                    self.inventory,
                    "downloads",
                    path,
                    source=self.local,
                    destination=self.remote,
                )

    def test_overlap_on_either_side_is_not_resolved_by_first_match(self):
        other = StorageLocation(
            "movies",
            "library",
            "Movies",
            "/data/movies",
            (
                StorageView(
                    self.remote.instance, "/mnt/downloads/sub", self.remote.revision
                ),
            ),
        )
        for nested, namespace in (
            (other, self.remote),
            (
                replace(other, controller_path="/data/downloads/films", views=()),
                CONTROLLER,
            ),
        ):
            for locations in ((nested, self.downloads), (self.downloads, nested)):
                with self.assertRaises(StorageError):
                    root_for(StorageInventory(locations), "downloads", namespace)
