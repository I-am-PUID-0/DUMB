"""Stateful, local-only Chaptarr v1 and Audiobookshelf setup contracts."""

import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from utils import chaptarr_library as books
from utils.arrangement_http import ApiResponse
from utils.arrangement_plan import public_values


def response(value, status=200):
    return ApiResponse(status, json.dumps(value).encode())


class NativeBooks:
    def __init__(self):
        self.roots = []
        self.notifications = []
        self.posts = []
        self.queries = []
        self.qualities = [
            {"profileType": "audiobook", "id": 8, "name": "Speech"},
            {"profileType": "ebook", "id": 1, "name": "Text"},
        ]
        self.metadata = [
            {"profileType": 0, "id": 5, "name": "Other"},
            {"profileType": 1, "id": 3, "name": "Audio"},
            {"profileType": 2, "id": 2, "name": "Print"},
        ]
        self.schema = {
            "implementation": "AudioBookShelf",
            "configContract": "AudioBookShelfSettings",
            "supportsOnReleaseImport": True,
            "onBookDelete": True,
            "fields": [
                {"name": name}
                for name in (
                    "host",
                    "port",
                    "useSsl",
                    "urlBase",
                    "apiKey",
                    "libraryMappingsJson",
                )
            ],
        }
        self.test_result = None
        self.drop_mapping = False
        self.incorrect_monitor = False
        self.notification_race = False

    def get(self, path):
        self.queries.append(path)
        if path == "/rootfolder":
            return response(self.roots)
        if path in (
            "/qualityprofile?mediaType=audiobook",
            "/qualityprofile?mediaType=ebook",
        ):
            return response(self.qualities)
        if path in (
            "/metadataprofile?mediaType=audiobook",
            "/metadataprofile?mediaType=ebook",
        ):
            return response(self.metadata)
        if path == "/notification":
            return response(self.notifications)
        if path == "/notification/schema":
            return response([self.schema])
        raise AssertionError(path)

    def post(self, path, *, json):
        self.posts.append(path)
        saved = copy.deepcopy(json)
        if path == "/rootfolder":
            saved["id"] = len(self.roots) + 1
            if self.incorrect_monitor:
                saved["audiobook"]["monitored"] = True
            self.roots.append(saved)
        elif path == "/notification/test":
            if self.notification_race:
                self.notifications.append({"implementation": "AudioBookShelf"})
            return response(
                self.test_result
                if self.test_result is not None
                else {"successMessages": [], "resource": saved}
            )
        elif path == "/notification":
            saved["id"] = 31
            if self.drop_mapping:
                saved["audioBookShelfLibraryMappings"] = []
            self.notifications.append(saved)
        else:
            raise AssertionError(path)
        return response(saved, 201)


class ChaptarrLibraryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.audio = self.base / "Audio"
        self.ebooks = self.base / "Text"
        self.audio.mkdir()
        self.ebooks.mkdir()
        self.cfg = {
            "core_service": "decypharr",
            "audiobook_root": str(self.audio),
            "ebook_root": str(self.ebooks),
            "use_audiobookshelf": True,
        }
        self.client = NativeBooks()
        self.values = {"audiobookshelf::api_key": "fixture-authorization"}
        self.config = {"audiobookshelf": {"enabled": True, "port": 14441}}
        self.libraries = [
            {
                "id": "books",
                "mediaType": "book",
                "folders": [
                    {"id": "audio-id", "fullPath": str(self.audio)},
                    {"id": "text-id", "fullPath": str(self.ebooks)},
                ],
                "settings": {"audiobooksOnly": False},
            }
        ]
        self.admin = {"isActive": True, "type": "admin"}
        self.abs_calls = []
        factory = patch.object(books, "ApiClient")
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.factory.return_value.get.side_effect = self.abs_get

    def abs_get(self, path):
        self.abs_calls.append(path)
        if path == "/api/me":
            return response(self.admin)
        if path == "/api/libraries":
            return response({"libraries": self.libraries})
        raise AssertionError(path)

    def roots(self, *, read_only=False):
        return books.reconcile_roots(
            self.client, self.cfg, self.values, read_only=read_only, config=self.config
        )

    def connect(self, *, read_only=False):
        result = books.reconcile_audiobookshelf(
            self.client, self.cfg, self.config, self.values, read_only=read_only
        )
        self.assertNotIn("fixture-authorization", str(result))
        self.factory.return_value.post.assert_not_called()
        return result

    def managed_default(self):
        self.cfg.update(audiobook_root="", ebook_root="")
        root = self.base / "provider_symlinks" / "chaptarr"
        self.config.update(puid=os.geteuid(), pgid=os.getegid())
        patched = patch(
            "utils.chaptarr_connections.managed_book_root", return_value=str(root)
        )
        patched.start()
        self.addCleanup(patched.stop)
        return root

    def test_blank_roots_provision_one_mixed_directory_on_apply_only(self):
        root = self.managed_default()
        fields = books.schema_fields(
            {"service_key": "chaptarr", "id": "chaptarr"}, self.cfg
        )
        self.assertEqual(len([f for f in fields if f["key"].endswith("_profile")]), 4)
        self.assertEqual(self.roots(read_only=True)["execution"], "planned")
        self.assertEqual(self.connect()["execution"], "waiting_dependency")
        self.assertFalse(root.parent.exists())
        self.assertEqual(self.client.posts, [])
        self.assertEqual(self.roots()["execution"], "applied")
        self.assertEqual(self.client.roots[0]["path"], str(root))
        self.assertEqual(self.client.roots[0]["folderType"], 0)
        self.assertTrue(root.is_dir())
        self.assertEqual(root.stat().st_uid, os.geteuid())
        self.assertEqual(root.stat().st_gid, os.getegid())
        self.assertEqual(list(root.parent.iterdir()), [root])
        self.assertEqual(self.roots()["execution"], "already_present")
        self.assertEqual(self.client.posts, ["/rootfolder"])

    def test_prefers_unique_advertised_default_and_preserves_existing_directories(self):
        root = self.managed_default()
        root.mkdir(parents=True, mode=0o750)
        unique = root / "file.txt"
        unique.write_text("kept")
        original = root.stat()
        self.client.qualities.append(
            {
                "id": 19,
                "profileType": "audiobook",
                "name": "Standard",
                "isDefault": True,
            }
        )
        self.cfg.update(
            audiobook_root=str(root / "Audio"), ebook_root=str(root / "Text")
        )
        with patch.object(
            books.os,
            "fchown",
            side_effect=AssertionError("unexpected ownership change"),
        ):
            self.assertEqual(self.roots()["execution"], "applied")
        self.assertEqual(root.stat().st_mode, original.st_mode)
        self.assertEqual(unique.read_text(), "kept")
        self.assertTrue((root / "Audio").is_dir())
        self.assertTrue((root / "Text").is_dir())
        self.assertEqual(self.client.roots[0]["audiobook"]["qualityProfileId"], 19)

    def test_missing_anchor_custom_sibling_or_link_never_provisions(self):
        root = self.managed_default()
        with patch(
            "utils.chaptarr_connections.managed_book_root",
            return_value=str(self.base / "absent" / "provider" / "chaptarr"),
        ):
            self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertFalse((self.base / "absent").exists())
        self.cfg["ebook_root"] = str(root.parent / "another-app")
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertFalse(root.parent.exists())
        self.cfg["ebook_root"] = ""
        root.parent.symlink_to(self.audio, target_is_directory=True)
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(list(self.audio.iterdir()), [])
        self.assertEqual(self.client.posts, [])

    def test_competing_directory_or_link_is_never_replaced_or_repermissioned(self):
        root = self.managed_default()
        root.parent.mkdir()
        publish = books._publish_new

        def race(parent, temporary, name):
            root.symlink_to(self.audio, target_is_directory=True)
            publish(parent, temporary, name)

        before = self.audio.stat()
        with patch.object(books, "_publish_new", side_effect=race):
            self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertTrue(root.is_symlink())
        self.assertEqual(self.audio.stat().st_mode, before.st_mode)
        self.assertEqual(list(root.parent.iterdir()), [root])
        self.assertEqual(self.client.posts, [])

    def test_ambiguous_profiles_and_invalid_owner_leave_storage_alone(self):
        root = self.managed_default()
        self.config["puid"] = True
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.config["puid"] = os.geteuid()
        self.client.metadata.extend([dict(self.client.metadata[1], id=27)])
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertFalse(root.parent.exists())
        self.assertEqual(self.client.posts, [])

    def test_opt_out_before_directory_publication_and_before_native_writes(self):
        original = dict(self.cfg)
        root = self.managed_default()

        def cancelled():
            raise books.InputNeeded("Setup cancelled.")

        def before_publish():
            if list(self.base.glob(".dumb-books-*")):
                cancelled()

        outcome = books.reconcile_roots(
            self.client,
            self.cfg,
            self.values,
            read_only=False,
            config=self.config,
            check=before_publish,
        )
        self.assertEqual(outcome["execution"], "waiting_input")
        self.assertFalse(root.parent.exists())
        self.assertFalse(list(self.base.glob(".dumb-books-*")))
        self.cfg = original
        outcome = books.reconcile_roots(
            self.client,
            self.cfg,
            self.values,
            read_only=False,
            config=self.config,
            check=cancelled,
        )
        self.assertEqual(outcome["execution"], "waiting_input")
        self.assertEqual(self.client.posts, [])
        self.roots()

        def after_test():
            if "/notification/test" in self.client.posts:
                cancelled()

        result = books.reconcile_audiobookshelf(
            self.client,
            self.cfg,
            self.config,
            self.values,
            read_only=False,
            check=after_test,
        )
        self.assertEqual(result["execution"], "waiting_input")
        self.assertEqual(self.client.posts[-1], "/notification/test")
        self.assertEqual(self.client.notifications, [])

    def test_unchosen_core_and_abs_are_inert(self):
        self.cfg["core_service"] = ""
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(
            books.schema_fields(
                {"service_key": "chaptarr", "id": "chaptarr"}, self.cfg
            ),
            [],
        )
        self.cfg.update(core_service="altmount", use_audiobookshelf=False)
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(self.client.queries, [])
        self.assertEqual(self.client.posts, [])
        self.factory.assert_not_called()

    def test_fields_only_apply_to_selected_formats_and_key_is_redacted(self):
        self.cfg["ebook_root"] = ""
        fields = books.schema_fields(
            {"service_key": "chaptarr", "id": "chaptarr"}, self.cfg
        )
        self.assertEqual(
            [x["key"] for x in fields],
            [
                "chaptarr::audiobook_quality_profile",
                "chaptarr::audiobook_metadata_profile",
                "chaptarr::audiobookshelf_api_key",
            ],
        )
        self.assertEqual(fields[-1]["type"], "password")
        self.assertNotIn(
            "fixture-authorization",
            str(public_values({fields[-1]["key"]: "fixture-authorization"}, fields)),
        )

    def test_separate_roots_and_profiles_without_automatic_monitoring(self):
        self.assertEqual(self.roots(read_only=True)["execution"], "planned")
        self.assertEqual(self.client.posts, [])
        self.assertEqual(self.roots()["execution"], "applied")
        audio, ebook = self.client.roots
        self.assertEqual([audio["folderType"], ebook["folderType"]], [1, 2])
        self.assertNotIn("ebook", audio)
        self.assertNotIn("audiobook", ebook)
        for root, media, quality, metadata in [
            (audio, "audiobook", 8, 3),
            (ebook, "ebook", 1, 2),
        ]:
            self.assertEqual(
                root[media],
                {
                    "qualityProfileId": quality,
                    "metadataProfileId": metadata,
                    "monitored": False,
                    "monitorExistingMode": "none",
                    "monitorNewItems": "none",
                    "writeAudioBookShelfMetadataJson": False,
                    "writeAudioBookShelfCover": False,
                },
            )
            self.assertIs(root["defaultSyncMonitoredAcrossFormats"], False)
        audio["audiobook"]["monitored"] = True
        self.assertEqual(self.roots()["execution"], "already_present")
        self.assertIs(audio["audiobook"]["monitored"], True)
        self.assertEqual(self.client.posts, ["/rootfolder", "/rootfolder"])

    def test_profile_ambiguity_blocks_both_until_selected_by_name_or_id(self):
        self.client.qualities.append(
            {"id": 7, "profileType": "ebook", "name": "Other text"}
        )
        self.client.metadata.append(
            {"id": 8, "profileType": 2, "name": "Other metadata"}
        )
        self.assertEqual(
            self.roots()["missing_inputs"], ["chaptarr::ebook_quality_profile"]
        )
        self.values["chaptarr::ebook_quality_profile"] = "Other text"
        self.assertEqual(
            self.roots()["missing_inputs"], ["chaptarr::ebook_metadata_profile"]
        )
        self.values["chaptarr::ebook_metadata_profile"] = 3
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, [])
        self.values["chaptarr::ebook_metadata_profile"] = "8"
        self.assertEqual(self.roots()["execution"], "applied")
        self.assertEqual(self.client.roots[1]["ebook"]["metadataProfileId"], 8)
        self.assertEqual(self.client.roots[1]["ebook"]["qualityProfileId"], 7)

    def test_missing_settings_symlink_overlapping_and_noncanonical_paths_block_all_writes(
        self,
    ):
        link = self.base / "Link"
        link.symlink_to(self.ebooks)
        for path in [
            str(link),
            str(self.base / "Missing"),
            str(self.base),
            "/config",
            "/etc",
            "relative",
            str(self.base) + "/../Text",
        ]:
            with self.subTest(path=path):
                self.cfg["ebook_root"] = path
                self.assertEqual(self.roots()["execution"], "waiting_input")
        self.cfg.update(ebook_root=str(self.ebooks), config_dir=str(self.ebooks))
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, [])

    def test_never_widen_or_duplicate_an_existing_root(self):
        existing = {"id": 9, "path": str(self.audio), "folderType": 1}
        self.client.roots = [existing]
        self.cfg["ebook_root"] = str(self.audio)
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(existing["folderType"], 1)
        existing["folderType"] = 0
        self.client.roots.append(dict(existing, id=10))
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.client.roots = [dict(existing, path=str(self.base))]
        self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, [])

    def test_competing_root_added_during_save_is_not_posted_again(self):
        post = self.client.post

        def concurrent(path, **kwargs):
            result = post(path, **kwargs)
            self.client.roots.append(
                {"id": 42, "folderType": 2, "path": str(self.ebooks)}
            )
            return result

        with patch.object(self.client, "post", side_effect=concurrent):
            self.assertEqual(self.roots()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, ["/rootfolder"])

    def test_new_root_monitoring_drift_stops_before_second_root(self):
        self.client.incorrect_monitor = True
        self.assertEqual(self.roots()["verification"], "failed")
        self.assertEqual(self.client.posts, ["/rootfolder"])

    def test_mixed_root_connector_uses_two_explicit_mappings_and_readback(self):
        self.cfg["ebook_root"] = self.cfg["audiobook_root"]
        self.assertEqual(self.roots()["verification"], "passed")
        self.assertEqual(self.client.roots[0]["folderType"], 0)
        self.assertEqual(self.connect(read_only=True)["execution"], "planned")
        self.assertEqual(self.client.posts, ["/rootfolder"])
        self.assertEqual(self.connect()["execution"], "applied")
        self.factory.assert_called_with(
            "http://127.0.0.1:14441/audiobookshelf",
            headers={"Authorization": "Bearer fixture-authorization"},
            managed=True,
        )
        row = self.client.notifications[0]
        fields = {f["name"]: f.get("value") for f in row["fields"]}
        self.assertEqual(fields["urlBase"], "/audiobookshelf")
        self.assertEqual(fields["port"], 14441)
        self.assertEqual(fields["host"], "127.0.0.1")
        self.assertIs(fields["useSsl"], False)
        self.assertIs(row["onReleaseImport"], True)
        self.assertIs(row["onBookDelete"], False)
        self.assertIs(row["audioBookShelfLibraryMappingsConfigured"], True)
        expected = [
            {
                "rootFolderId": 1,
                "mediaType": media,
                "libraryId": "books",
                "libraryFolderId": "audio-id",
                "libraryFolderPath": str(self.audio),
            }
            for media in ["audiobook", "ebook"]
        ]
        self.assertEqual(row["audioBookShelfLibraryMappings"], expected)
        self.assertEqual(json.loads(fields["libraryMappingsJson"]), expected)
        self.assertEqual(self.connect()["execution"], "already_present")
        self.assertEqual(self.connect(read_only=True)["verification"], "passed")
        self.assertEqual(
            self.client.posts, ["/rootfolder", "/notification/test", "/notification"]
        )

    def test_no_key_non_admin_or_wrong_book_library_cannot_write(self):
        self.roots()
        self.client.posts.clear()
        self.values.clear()
        self.assertEqual(
            self.connect()["missing_inputs"], ["chaptarr::audiobookshelf_api_key"]
        )
        self.values["chaptarr::audiobookshelf_api_key"] = "bad\r\nvalue"
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.factory.assert_not_called()
        self.values["chaptarr::audiobookshelf_api_key"] = "fixture-authorization"
        self.admin["type"] = "user"
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.admin["type"] = "root"
        self.libraries[0]["settings"]["audiobooksOnly"] = True
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.libraries[0]["settings"]["audiobooksOnly"] = False
        self.libraries.append(copy.deepcopy(self.libraries[0]))
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.libraries.clear()
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, [])

    def test_manual_connector_or_missing_schema_stays_untouched(self):
        self.roots()
        self.client.posts.clear()
        self.client.notifications = [
            dict(self.client.schema, id=8, name="User library")
        ]
        original = copy.deepcopy(self.client.notifications)
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(self.client.notifications, original)
        self.client.notifications.clear()
        self.client.schema["fields"].pop()
        self.assertEqual(self.connect()["verification"], "unavailable")
        self.assertEqual(self.client.posts, [])

    def test_test_failure_or_concurrent_create_never_saves_over_another_connector(self):
        self.roots()
        self.client.posts.clear()
        self.client.test_result = [{"error": "fixture-authorization"}]
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.client.test_result = {}
        self.client.notification_race = True
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, ["/notification/test"] * 2)

    def test_empty_mapping_readback_fails_and_prevents_duplicate(self):
        self.roots()
        self.client.drop_mapping = True
        self.assertEqual(self.connect()["verification"], "failed")
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(len(self.client.notifications), 1)

    def test_credential_drift_or_folder_change_blocks_reuse(self):
        self.roots()
        self.assertEqual(self.connect()["execution"], "applied")
        row = self.client.notifications[0]
        api_key = next(field for field in row["fields"] if field["name"] == "apiKey")
        api_key["value"] = "different"
        self.assertEqual(self.connect()["execution"], "waiting_input")
        api_key["value"] = "********"
        self.assertEqual(self.connect(read_only=True)["verification"], "not_checked")
        self.client.test_result = [{"error": "rejected"}]
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.client.test_result = None
        self.assertEqual(self.connect()["execution"], "already_present")
        self.libraries[0]["folders"][0]["id"] = "other-folder"
        self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(self.client.posts.count("/notification"), 1)

    def _mask_saved_notification(self):
        self.roots()
        self.assertEqual(self.connect()["execution"], "applied")
        row = self.client.notifications[0]
        next(f for f in row["fields"] if f["name"] == "apiKey")["value"] = "********"
        self.client.posts.clear()
        return row

    def test_saved_test_revalidates_both_native_ends_and_does_not_retry_a_write(self):
        self._mask_saved_notification()
        post = self.client.post
        for target in (
            self.client.roots[0],
            self.libraries[0],
            self.libraries[0]["folders"][0],
            self.client.notifications[0],
        ):
            with self.subTest(original_id=target["id"]):
                original = target["id"]

                def changed(path, **kwargs):
                    result = post(path, **kwargs)
                    target["id"] = 73 if isinstance(original, int) else "replaced"
                    return result

                self.client.posts.clear()
                with patch.object(self.client, "post", side_effect=changed):
                    result = self.connect()
                target["id"] = original
                self.assertEqual(result["execution"], "waiting_input")
                self.assertNotEqual(result["verification"], "passed")
                self.assertEqual(self.client.posts, ["/notification/test"])

    def test_saved_test_rejects_changed_notification_policy(self):
        row = self._mask_saved_notification()
        post = self.client.post

        def changed(path, **kwargs):
            result = post(path, **kwargs)
            row["onBookDelete"] = True
            return result

        with patch.object(self.client, "post", side_effect=changed):
            self.assertEqual(self.connect()["execution"], "waiting_input")
        self.assertEqual(self.client.posts, ["/notification/test"])

    def test_saved_test_allows_reordered_fields_roots_and_mappings(self):
        row = self._mask_saved_notification()
        post = self.client.post

        def reordered(path, **kwargs):
            result = post(path, **kwargs)
            self.client.roots.reverse()
            self.libraries[0]["folders"].reverse()
            row["fields"].reverse()
            row["audioBookShelfLibraryMappings"].reverse()
            field = next(f for f in row["fields"] if f["name"] == "libraryMappingsJson")
            field["value"] = json.dumps(
                row["audioBookShelfLibraryMappings"], sort_keys=True
            )
            return result

        with patch.object(self.client, "post", side_effect=reordered):
            self.assertEqual(self.connect()["verification"], "passed")
        self.assertEqual(self.client.posts, ["/notification/test"])

    def test_create_rechecks_live_folder_before_and_after_notification_save(self):
        self.roots()
        post = self.client.post
        for phase in ("/notification/test", "/notification"):
            with self.subTest(phase=phase):
                self.client.posts.clear()

                def changed(path, **kwargs):
                    result = post(path, **kwargs)
                    if path == phase:
                        self.libraries[0]["folders"][0]["id"] = "changed"
                    return result

                with patch.object(self.client, "post", side_effect=changed):
                    outcome = self.connect()
                self.assertNotEqual(outcome["verification"], "passed")
                self.assertEqual(
                    len(self.client.notifications), int(phase == "/notification")
                )
                self.libraries[0]["folders"][0]["id"] = "audio-id"

    def test_create_does_not_verify_a_replacement_notification(self):
        self.roots()
        post = self.client.post

        def replaced(path, **kwargs):
            result = post(path, **kwargs)
            if path == "/notification":
                self.client.notifications[0]["id"] += 1
            return result

        with patch.object(self.client, "post", side_effect=replaced):
            self.assertEqual(self.connect()["verification"], "failed")
        self.assertEqual(self.client.posts.count("/notification"), 1)

    def test_existing_connection_recheck_cannot_pass_with_a_stale_root(self):
        self.roots()
        self.assertEqual(self.connect()["execution"], "applied")
        get = self.client.get
        self.client.posts.clear()

        def changed(path):
            result = get(path)
            if path == "/notification":
                self.client.roots[0]["id"] = 62
            return result

        with patch.object(self.client, "get", side_effect=changed):
            self.assertNotEqual(self.connect(read_only=True)["verification"], "passed")
        self.assertEqual(self.client.posts, [])

    def test_only_duplicate_key_is_cleared_on_apply(self):
        self.roots()
        self.values["chaptarr::audiobookshelf_api_key"] = self.values.pop(
            "audiobookshelf::api_key"
        )
        self.assertEqual(self.connect()["_clear_inputs"], [])
        self.values["audiobookshelf::api_key"] = "fixture-authorization"
        self.assertEqual(self.connect(read_only=True)["_clear_inputs"], [])
        self.assertEqual(
            self.connect()["_clear_inputs"], ["chaptarr::audiobookshelf_api_key"]
        )
