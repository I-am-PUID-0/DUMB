import json
import unittest
from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch

from utils.service_instances import Provider, ServiceInstance, local_arr_options
from utils.shared_storage import (
    StorageError,
    StorageInventory,
    StorageLocation,
    StorageView,
    validate_root,
)


class SharedStorageTests(unittest.TestCase):
    def setUp(self):
        self.local = ServiceInstance(Provider.LOCAL, "radarr", "Movies UHD")
        self.external = ServiceInstance(Provider.EXTERNAL_API, "radarr", "a" * 32)
        self.local_view = StorageView(self.local, "/media/Movies")
        self.external_view = StorageView(self.external, "/movies", "b" * 32)
        self.movies = StorageLocation(
            "movies",
            "library",
            "Movies",
            "/data/media/Movies",
            (self.local_view, self.external_view),
        )
        self.downloads = StorageLocation(
            "completed",
            "downloads",
            "Completed",
            "/data/downloads",
            (StorageView(self.local, "/downloads"),),
        )
        self.debrid = StorageLocation("debrid", "debrid", "Mounted", "/mnt/debrid", ())
        self.inventory = StorageInventory((self.movies, self.downloads, self.debrid))
        self.document = self.inventory.dumps()

    def test_canonical_round_trip_preserves_case_and_explicit_external_revision(self):
        reordered = StorageInventory(
            (
                self.debrid,
                self.downloads,
                replace(self.movies, views=tuple(reversed(self.movies.views))),
            )
        )
        self.assertEqual(reordered, self.inventory)
        self.assertEqual(reordered.dumps(), self.document)
        self.assertEqual(StorageInventory.loads(self.document.encode()), self.inventory)
        loaded = StorageInventory.loads(self.document)
        self.assertEqual(loaded.location("movies"), self.movies)
        self.assertEqual(
            [item.id for item in loaded.locations], ["completed", "debrid", "movies"]
        )
        views = json.loads(self.document)["locations"][2]["views"]
        self.assertEqual(
            views,
            [
                {
                    "provider": "external_api",
                    "service_key": "radarr",
                    "key": "a" * 32,
                    "revision": "b" * 32,
                    "path": "/movies",
                },
                {
                    "provider": "local",
                    "service_key": "radarr",
                    "key": "Movies UHD",
                    "path": "/media/Movies",
                },
            ],
        )
        with self.assertRaises(StorageError):
            loaded.location("Movies")
        with self.assertRaises(FrozenInstanceError):
            self.movies.label = "Changed"
        self.assertEqual(
            StorageInventory.loads('{"locations":[],"version":1}').locations, ()
        )

    def test_namespaces_are_independent_and_never_consult_live_configuration(self):
        legacy = {
            "radarr": {"instances": {"Movies UHD": {"enabled": True}}},
            "setup::external_arrs": [{"api_key": "private-marker"}],
        }
        before = json.dumps(legacy)
        with (
            patch("builtins.open", side_effect=AssertionError),
            patch("os.open", side_effect=AssertionError),
            patch("os.stat", side_effect=AssertionError),
            patch("os.mkdir", side_effect=AssertionError),
            patch("socket.getaddrinfo", side_effect=AssertionError),
        ):
            view = replace(self.external_view, path=self.local_view.path)
            inventory = StorageInventory(
                (replace(self.movies, views=(view, self.local_view)),)
            )
            self.assertEqual(StorageInventory.loads(inventory.dumps()), inventory)
            self.assertNotIn("private-marker", inventory.dumps())
            self.assertNotIn("/media", repr(inventory))
            self.assertEqual(
                local_arr_options(legacy, ["radarr"]),
                [{"value": "radarr.Movies UHD", "label": "Radarr — Movies UHD"}],
            )
        self.assertEqual(json.dumps(legacy), before)
        with self.assertRaises(StorageError):
            StorageInventory.loads(before)

    def test_only_canonical_linux_roots_below_control_boundaries(self):
        for path in (
            "",
            None,
            7,
            "/",
            "/data",
            "/mnt",
            "/tmp",
            "/srv",
            "/etc/private",
            "/config",
            "/config/secret",
            "/root/files",
            "/proc/self/fd",
            "/dev/null",
            "/run/service",
            "/log/current",
            "/data/.dumb-setup/connections",
            "/workspace/repo",
            "relative",
            "/x/../y",
            "/x/.",
            "/x//y",
            "/x/",
            "//x",
            "/x\\y",
            "/x\ny",
            "/x\x00",
            "/foo\u202e",
            "/x ",
            "/" + "x" * 256,
            "/" + "ñ" * 128,
            "/x" * 2048,
        ):
            with self.subTest(path=repr(path)[:35]):
                with self.assertRaises(StorageError):
                    replace(self.movies, controller_path=path)
                with self.assertRaises(StorageError):
                    replace(self.local_view, path=path)
        for path in (
            "/configuration",
            "/mnt/debrid",
            "/data/TV Shows",
            "/data/日本語",
            "/srv/media",
        ):
            self.assertEqual(validate_root(path), path)

    def test_reject_ambiguous_or_conflicting_identities(self):
        for change in (
            {"id": "UPPER"},
            {"id": "a" * 65},
            {"id": "movies/hd"},
            {"label": ""},
            {"label": " name"},
            {"label": "a" * 121},
            {"kind": "config"},
            {"views": [self.local_view]},
            {"views": (self.local_view, replace(self.local_view, path="/elsewhere"))},
        ):
            with self.assertRaises(StorageError):
                replace(self.movies, **change)
        for change in (
            {"id": self.movies.id},
            {"label": self.movies.label.upper()},
            {"controller_path": self.movies.controller_path},
            {"views": (self.local_view,)},
            {
                "views": (
                    replace(self.external_view, path="/incoming", revision="c" * 32),
                )
            },
            {
                "views": (
                    replace(
                        self.external_view,
                        path="/incoming",
                        instance=replace(self.external, service_key="sonarr"),
                    ),
                )
            },
        ):
            with self.assertRaises(StorageError):
                StorageInventory((self.movies, replace(self.downloads, **change)))
        same_instance = replace(self.external_view, path="/incoming")
        StorageInventory((self.movies, replace(self.downloads, views=(same_instance,))))

    def test_token_and_service_validation_applies_to_direct_construction(self):
        for revision in (None, 1, "abc", "!" * 32, self.external.key):
            with self.assertRaises(StorageError):
                replace(self.external_view, revision=revision)
        with self.assertRaises(StorageError):
            replace(self.local_view, revision="b" * 32)
        for instance in (
            replace(self.external, key="Movies UHD"),
            replace(self.local, key=""),
            replace(self.local, service_key="../invalid"),
            replace(self.local, key="foo\nbar"),
        ):
            with self.assertRaises(StorageError):
                replace(
                    (
                        self.external_view
                        if instance.provider is Provider.EXTERNAL_API
                        else self.local_view
                    ),
                    instance=instance,
                )

    def test_unknown_or_missing_fields_and_duplicate_keys_never_leak(self):
        invalid = [
            b"\xff",
            "private-marker",
            "[]",
            "null",
            "1",
            None,
            {},
            '{"version":1,"locations":[],"version":1}',
            self.document.replace(
                '"kind":"library"', '"kind":"library","kind":"library"'
            ),
            self.document.replace(
                '"key":"Movies UHD"', '"key":"Movies UHD","key":"Movies UHD"'
            ),
            "[" * 5000 + "]" * 5000,
        ]
        for location, changes in (
            (
                "root",
                (
                    {"version": True},
                    {"version": 1.0},
                    {"version": 2},
                    {"locations": {}},
                    {"api_key": "private-marker"},
                ),
            ),
            (
                "item",
                ({"credentials": "private-marker"}, {"views": None}, {"id": None}),
            ),
            (
                "external",
                (
                    {"key": None},
                    {"revision": None},
                    {"provider": "private-marker"},
                    {"provider": []},
                    {"service_key": ""},
                    {"enabled": True},
                ),
            ),
            ("local", ({"revision": None}, {"path": "bad"}, {"key": False})),
        ):

            def target(data):
                movie = data["locations"][2]
                return {
                    "root": data,
                    "item": movie,
                    "external": movie["views"][0],
                    "local": movie["views"][1],
                }[location]

            for change in changes:
                data = json.loads(self.document)
                target(data).update(change)
                invalid.append(json.dumps(data))
            for key in target(json.loads(self.document)):
                data = json.loads(self.document)
                del target(data)[key]
                invalid.append(json.dumps(data))
        for raw in invalid:
            with self.assertRaises(StorageError) as caught:
                StorageInventory.loads(raw)
            self.assertIsNone(caught.exception.__context__)
            self.assertNotIn("private-marker", str(caught.exception))

    def test_document_and_collection_limits(self):
        for value in (b" " * (256 * 1024 + 1), "ñ" * 140000):
            with (
                patch("utils.shared_storage.json.loads", side_effect=AssertionError),
                self.assertRaises(StorageError),
            ):
                StorageInventory.loads(value)
        locations = tuple(
            replace(
                self.debrid, id=f"s{i}", label=f"L{i}", controller_path=f"/data/{i}"
            )
            for i in range(65)
        )
        self.assertEqual(len(StorageInventory(locations[:64]).locations), 64)
        with self.assertRaises(StorageError):
            StorageInventory(locations)
        views = tuple(
            StorageView(replace(self.local, key=str(i)), "/data/files")
            for i in range(65)
        )
        replace(self.movies, views=views[:64])
        with self.assertRaises(StorageError):
            replace(self.movies, views=views)
        with self.assertRaises(StorageError):
            StorageInventory(
                tuple(
                    replace(
                        item,
                        views=tuple(
                            replace(view, path=item.controller_path)
                            for view in views[:64]
                        ),
                    )
                    for item in locations[:64]
                )
            )
