import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_notice_preferences_api import AsgiClient
from utils.external_credentials import CredentialStore, ExternalAccess, CredentialError
from utils.external_registry import ExternalRegistry


class EditTests(unittest.TestCase):
    def test_edits_in_isolated_interpreter(self):
        run = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_external_edits"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    from fastapi import FastAPI
    from api.routers import external_edits as edits
    from utils import external_connection_policy as policy

    class Cases(unittest.TestCase):
        def setUp(self):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.root = Path(tmp.name)
            for folder in ("credentials", "registry"):
                (self.root / folder).mkdir(mode=0o700)
            access = self.root / "access.json"
            access.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "manage": ["local:manager", "local:other"],
                        "inspect": ["local:reader"],
                    }
                )
            )
            access.chmod(0o600)
            self.enterContext(patch.object(policy, "ROOT", self.root))
            self.enterContext(patch.object(policy, "check_storage"))
            self.manager = ExternalAccess(True, True, True, True)
            self.app = FastAPI()
            self.app.include_router(edits.edit_router)
            self.actor = "local:manager"
            self.app.dependency_overrides[edits._principal] = lambda: self.actor
            self.client = AsgiClient(self.app)
            self.registry = ExternalRegistry(self.root / "registry")
            self.keys = CredentialStore(self.root / "credentials")
            self.row = self.registry.register(
                "radarr", "Movies", "https://old.example.org"
            )
            self.keys.create(self.manager, self.row.id, self.row.revision, "old-marker")
            self.body = {"label": "Renamed", "api_key": "fresh-marker"}
            self.probe = self.enterContext(
                patch.object(edits, "_inspect", return_value=("6.0", 3, b"observation"))
            )

        def call(self, path, body, expected=200, *, revision=True):
            headers = {"If-Match": '"' + self.row.revision + '"'} if revision else {}
            result = self.client.post(
                "/" + self.row.id + path, json=body, headers=headers
            )
            self.assertEqual(result.status_code, expected, result.text)
            self.assertNotIn("marker", result.text)
            self.assertNotIn("example.org", result.text)
            self.assertIn("no-store", result.headers["cache-control"])
            return result.json()

        def preview(self):
            return {
                **self.body,
                "consent": True,
                "confirmation": self.call("/edit/preview", self.body)["confirmation"],
            }

        def test_draining_monitor_keeps_the_current_revision_and_review(self):
            review = self.preview()
            with patch.object(edits, "cancel_refresh", return_value=False) as cancel:
                self.call("/edit/confirm", {**review, "confirmation": "invalid"}, 409)
                cancel.assert_not_called()
                self.call("/edit/confirm", review, 409)
                cancel.assert_called_once_with(self.row.id, self.row.revision)
            self.assertEqual(self.registry.list(), (self.row,))
            self.assertNotEqual(
                self.call("/edit/confirm", review)["revision"], self.row.revision
            )

        def test_label_only_and_key_edits_refuse_pasted_headers_before_probe(self):
            for extra in ({}, {"api_key": "replacement-marker"}):
                self.call(
                    "/edit/preview",
                    {"label": "API key: unrelated-marker", **extra},
                    422,
                )
            self.probe.assert_not_called()
            self.assertEqual(self.registry.list(), (self.row,))

        def test_retest_then_rename_preserves_private_key(self):
            before = next(self.root.rglob("credential.json")).read_bytes()
            self.assertEqual(self.call("/test", {})["version"], "6.0")
            self.assertEqual(
                before, next(self.root.rglob("credential.json")).read_bytes()
            )
            self.body.pop("api_key")
            updated = self.call("/edit/confirm", self.preview())
            self.assertEqual(updated["id"], self.row.id)
            self.assertNotEqual(updated["revision"], self.row.revision)
            self.call("/test", {}, 412)
            self.assertFalse(
                self.keys.is_current(self.manager, self.row.id, self.row.revision)
            )
            self.row = self.registry.list()[0]
            self.call("/test", {})
            self.assertEqual(self.probe.call_args.args[0].api_key, "old-marker")

        def test_new_destination_never_receives_old_secret(self):
            self.call(
                "/edit/preview",
                {"label": "New", "url": "https://other.example.org"},
                422,
            )
            self.call("/edit/preview", {"label": "New", "verify_tls": False}, 422)
            self.probe.assert_not_called()
            self.body.update(
                url="https://other.example.org", allow_private=False, verify_tls=True
            )
            review = self.preview()
            self.call("/edit/confirm", {**review, "label": "altered"}, 409)
            self.call("/edit/confirm", {**review, "consent": False}, 422)
            self.actor = "local:other"
            self.call("/edit/confirm", review, 409)
            self.actor = "local:manager"
            self.call("/edit/confirm", review)
            self.call("/edit/confirm", review, 412)
            for call in self.probe.call_args_list:
                self.assertEqual(call.args[0].api_key, "fresh-marker")
            self.assertEqual(self.registry.list()[0].url, self.body["url"])

        def test_denied_absent_or_referenced_do_not_probe(self):
            self.actor = "local:reader"
            with patch.object(ExternalRegistry, "list", side_effect=AssertionError):
                self.call("/test", {}, 403)
            self.actor = "local:manager"
            self.call("/test", {}, 428, revision=False)
            with patch.object(edits, "references", return_value=True):
                self.call("/edit/preview", self.body, 409)
            self.probe.assert_not_called()

        def test_duplicate_target_refuses_changes(self):
            self.registry.register("radarr", "Other", "https://other.example.org")
            self.body.update(
                url="https://other.example.org/", allow_private=False, verify_tls=True
            )
            self.call("/edit/confirm", self.preview(), 409)
            self.assertTrue(
                self.keys.is_current(self.manager, self.row.id, self.row.revision)
            )

        def test_missing_key_can_be_replaced_but_tombstone_cannot(self):
            next(self.root.rglob("credential.json")).unlink()
            self.call("/test", {}, 502)
            self.call("/edit/confirm", self.preview(), 422)
            self.body.update(url=self.row.url, allow_private=False, verify_tls=True)
            result = self.call("/edit/confirm", self.preview())
            self.row = self.registry.list()[0]
            self.assertTrue(
                self.keys.is_current(self.manager, self.row.id, result["revision"])
            )
            self.keys.revoke(self.manager, self.row.id, self.row.revision)
            self.call("/edit/confirm", self.preview(), 503)
            self.assertFalse(
                self.keys.is_current(self.manager, self.row.id, self.row.revision)
            )

        def export(self):
            from utils.external_transfer import export_definitions

            return export_definitions(
                self.manager,
                ExternalRegistry(self.root / "registry"),
                "fixture-only-phrase",
                credentials=self.keys,
            )

        def test_missing_credential_keeps_unreviewed_peers_out_of_export(self):
            from utils.external_transfer import TransferError

            other = self.registry.register(
                "sonarr", "Shows", "https://shows.example.org/old-marker"
            )
            self.keys.create(self.manager, other.id, other.revision, "other-key")
            (self.root / "credentials" / self.row.id / "credential.json").unlink()
            self.body.update(url=self.row.url, allow_private=False, verify_tls=True)
            self.call("/edit/confirm", self.preview())
            with self.assertRaises(TransferError):
                self.export()
            self.row = other
            self.body = {"label": "New name"}
            self.call("/edit/confirm", self.preview())
            with self.assertRaises(TransferError):
                self.export()
            self.row = next(row for row in self.registry.list() if row.id == other.id)
            self.body.update(
                url="https://shows.example.org",
                allow_private=False,
                verify_tls=True,
                api_key="replacement-key",
            )
            self.call("/edit/confirm", self.preview())
            self.assertTrue(self.export())

        def test_failed_review_publication_keeps_the_export_hold(self):
            from utils.external_transfer import TransferError

            other = self.registry.register(
                "radarr", "Other", "https://other.example.org"
            )
            self.keys.create(self.manager, other.id, other.revision, "other-marker")
            (self.root / "credentials" / self.row.id / "credential.json").unlink()
            self.body.update(url=self.row.url, allow_private=False, verify_tls=True)
            self.call("/edit/confirm", self.preview())
            self.row = other
            self.body.update(url=other.url, api_key="clean-key")
            replace = os.replace

            def interrupt(source, target, **kwargs):
                if target == "external-instances.json":
                    raise OSError
                return replace(source, target, **kwargs)

            token = self.preview()
            with patch("os.replace", interrupt):
                self.call("/edit/confirm", token, 503)
            self.assertTrue(
                self.keys.is_current(self.manager, other.id, other.revision)
            )
            with self.assertRaises(TransferError):
                self.export()
            self.call("/edit/confirm", self.preview())
            self.assertTrue(self.export())

        def test_crossed_old_keys_can_be_cleaned_without_an_export_window(self):
            from utils.external_transfer import TransferError

            for family, path, key in (
                ("radarr", "second-key", "first-key"),
                ("sonarr", "first-key", "second-key"),
            ):
                row = self.registry.register(
                    family, "Existing", "https://media.example.org/" + path
                )
                self.keys.create(self.manager, row.id, row.revision, key)
            first, second = self.registry.list()[1:]
            self.row = first
            self.body.update(
                url="https://films.example.org", allow_private=False, verify_tls=True
            )
            self.call("/edit/confirm", self.preview())
            with self.assertRaises(TransferError):
                self.export()
            from utils.external_registry import InvalidRegistration

            with self.assertRaises(InvalidRegistration):
                self.registry.register(
                    "sonarr", "new FIRST-key", "https://third.example.org"
                )
            existing = self.registry.list()[0]
            with self.assertRaises(InvalidRegistration):
                self.registry.rename(existing.id, existing.revision, "Moved first-key")
            self.row = second
            self.body.update(url=second.url, api_key="clean-key")
            self.call("/edit/confirm", self.preview(), 422)
            for url, label in (
                (second.url + "/changed", "Series"),
                ("https://shows.example.org/new/FIRST%2Dkey", "Series"),
                ("https://shows.example.org", "Moved first-key"),
            ):
                self.body.update(url=url, label=label)
                self.call("/edit/confirm", self.preview(), 422)
                with self.assertRaises(TransferError):
                    self.export()
            self.body.update(url="https://shows.example.org", label="Series")
            self.call("/edit/confirm", self.preview())
            self.assertTrue(self.export())

        def _interrupt_hold_release(self, *, fail_unlink):
            from utils.external_transfer import TransferError

            other = self.registry.register(
                "sonarr", "Shows old-marker", "https://shows.example.org/old-marker"
            )
            self.keys.create(self.manager, other.id, other.revision, "other-secret")
            self.body.update(url=self.row.url, allow_private=False, verify_tls=True)
            self.call("/edit/confirm", self.preview())
            self.row = other
            self.body.update(
                url="https://shows.example.org", label="Shows", api_key="clean-key"
            )
            token = self.preview()
            original_replace, original_sync, original_unlink = (
                os.replace,
                os.fsync,
                os.unlink,
            )
            published = False
            removals = []

            def replace(source, target, **kwargs):
                nonlocal published
                original_replace(source, target, **kwargs)
                if target == "external-instances.json":
                    published = True

            def sync(fd):
                if published and not fail_unlink:
                    raise OSError
                original_sync(fd)

            def unlink(name, **kwargs):
                if published and name.startswith(".export-review-"):
                    removals.append(name)
                    if fail_unlink and len(removals) == 2:
                        raise OSError
                original_unlink(name, **kwargs)

            with (
                patch("os.replace", replace),
                patch("os.fsync", sync),
                patch("os.unlink", unlink),
            ):
                self.call("/edit/confirm", token, 503)
            self.assertTrue(published)
            self.registry = ExternalRegistry(self.root / "registry")
            self.row = next(row for row in self.registry.list() if row.id == other.id)
            self.assertNotEqual(self.row.revision, other.revision)
            self.assertTrue(
                self.keys.is_current(self.manager, self.row.id, self.row.revision)
            )
            with self.assertRaises(TransferError):
                self.export()
            if fail_unlink:
                self.assertEqual(len(removals), 2)
                self.call("/edit/confirm", self.preview())
            else:
                self.row = self.registry.list()[0]
                self.body = {"label": "Films"}
                self.call("/edit/confirm", self.preview())
            self.assertTrue(self.export())
            self.assertFalse(list((self.root / "registry").glob(".export-*")))

        def test_full_review_recovers_partial_hold_unlink(self):
            self._interrupt_hold_release(fail_unlink=True)

        def test_unrelated_edit_recovers_hold_after_publication_sync_failure(self):
            self._interrupt_hold_release(fail_unlink=False)

        def test_label_hold_survives_renames_until_the_exposed_value_is_gone(self):
            from utils.external_transfer import TransferError

            other = self.registry.register(
                "sonarr", "Shows OLD%2Dmarker", "https://shows.example.org"
            )
            self.keys.create(self.manager, other.id, other.revision, "other-key")
            self.body.update(url=self.row.url, allow_private=False, verify_tls=True)
            self.call("/edit/confirm", self.preview())
            self.row = other
            self.body = {"label": "Shows renamed"}
            self.call("/edit/confirm", self.preview(), 422)
            self.body.update(
                url=other.url,
                label="new old-marker",
                allow_private=False,
                verify_tls=True,
                api_key="other-fresh",
            )
            self.call("/edit/confirm", self.preview(), 422)
            with self.assertRaises(TransferError):
                self.export()
            for path in (self.root / "registry").glob(".export-review-*"):
                self.assertNotIn("old-marker", path.read_text().lower())
            self.body.update(label="Shows")
            self.call("/edit/confirm", self.preview())
            self.assertTrue(self.export())

        def test_repair_cannot_silently_reuse_an_unverified_address(self):
            from utils.external_transfer import export_definitions, TransferError

            other = self.row
            self.row = self.registry.register(
                "radarr", "Legacy", "https://library.example.org/retired-key"
            )
            self.keys.create(
                self.manager, self.row.id, self.row.revision, "retired-key"
            )
            (self.root / "credentials" / self.row.id / "credential.json").unlink()
            token = self.preview()
            self.call("/edit/confirm", token, 422)
            with self.assertRaises(TransferError):
                export_definitions(
                    self.manager,
                    self.registry,
                    "fixture-only-phrase",
                    credentials=self.keys,
                )
            self.body.update(
                url="https://library.example.org", allow_private=False, verify_tls=True
            )
            self.call("/edit/confirm", self.preview())
            with self.assertRaises(TransferError):
                self.export()
            self.row = other
            self.body.update(url=other.url, api_key="checked-key")
            self.call("/edit/confirm", self.preview())
            self.assertTrue(
                export_definitions(
                    self.manager,
                    self.registry,
                    "fixture-only-phrase",
                    credentials=self.keys,
                )
            )

        def test_downloader_password_matching_only_url_syntax_allows_rotation(self):
            from utils.external_families import form_secret
            from utils.external_transfer import export_definitions
            from utils.external_metadata import credential_in_metadata

            old = form_secret(
                "qbittorrent",
                json.dumps({"username": "example-user", "password": "https"}),
                "Queue",
            )
            self.row = self.registry.register(
                "qbittorrent", "Queue", "https://client.example.org"
            )
            self.keys.create(self.manager, self.row.id, self.row.revision, old)
            for value in (
                "Name HTTPS",
                "https://https.example.org",
                "https://client.example.org/h%74tps",
            ):
                self.assertTrue(credential_in_metadata("qbittorrent", old, (value,)))
            self.assertTrue(
                export_definitions(
                    self.manager,
                    self.registry,
                    "fixture-only-phrase",
                    credentials=self.keys,
                )
            )
            self.body.update(
                api_key=json.dumps(
                    {"username": "example-user", "password": "fresh-marker"}
                )
            )
            updated = self.call("/edit/confirm", self.preview())
            self.assertTrue(
                self.keys.is_current(self.manager, self.row.id, updated["revision"])
            )

        def test_rotation_rechecks_the_retained_inventory_under_the_revision_lock(self):
            review = self.preview()
            revise = ExternalRegistry.revise

            def insert_before_lock(registry, *args, **kwargs):
                registry.register(
                    "sonarr", "Shows", "https://tv.example.org/old%2Dmarker"
                )
                return revise(registry, *args, **kwargs)

            with patch.object(ExternalRegistry, "revise", insert_before_lock):
                self.call("/edit/confirm", review, 422)
            self.assertTrue(
                self.keys.is_current(self.manager, self.row.id, self.row.revision)
            )

        def test_rotation_cannot_publish_old_or_new_credentials_as_metadata(self):
            old = self.row
            self.body.update(
                url="https://other.example.org/OLD%2Dmarker",
                allow_private=False,
                verify_tls=True,
            )
            self.call("/edit/confirm", self.preview(), 422)
            self.assertEqual(self.registry.list(), (old,))
            self.assertTrue(self.keys.is_current(self.manager, old.id, old.revision))
            self.body.update(url="https://other.example.org/fresh%2Dmarker")
            self.probe.reset_mock()
            self.call("/edit/preview", self.body, 422)
            self.probe.assert_not_called()

        def test_failed_publication_restores_previous_key_and_record(self):
            review = self.preview()
            original = os.replace

            def replace(src, dst, **kwargs):
                if dst == "external-instances.json":
                    raise OSError("private-marker")
                return original(src, dst, **kwargs)

            with patch("os.replace", side_effect=replace):
                self.call("/edit/confirm", review, 503)
            self.assertEqual(self.registry.list(), (self.row,))
            seen = []
            self.keys.use(self.manager, self.row.id, self.row.revision, seen.append)
            self.assertEqual(seen, ["old-marker"])

        def test_directory_sync_failure_requires_full_review_and_checks_staged_key(
            self,
        ):
            from utils.external_transfer import export_definitions, TransferError

            other = self.row
            self.row = self.registry.register(
                "radarr", "Legacy", "https://legacy.example.org/retired-key"
            )
            self.keys.create(
                self.manager, self.row.id, self.row.revision, "retired-key"
            )
            self.body.update(
                url="https://new.example.org",
                allow_private=False,
                verify_tls=True,
                api_key="staged-key",
            )
            review = self.preview()
            original = os.fsync
            replaced = False
            replace = os.replace

            def record(source, target, **kwargs):
                nonlocal replaced
                replace(source, target, **kwargs)
                if target == "credential.json":
                    replaced = True

            def fail_sync(fd):
                if replaced:
                    raise OSError
                original(fd)

            with patch("os.replace", record), patch("os.fsync", fail_sync):
                self.call("/edit/confirm", review, 503)
            self.assertTrue(replaced)
            self.body = {"label": "Recovered", "api_key": "new-key"}
            self.call("/edit/confirm", self.preview(), 422)
            with self.assertRaises(TransferError):
                export_definitions(
                    self.manager,
                    self.registry,
                    "fixture-only-phrase",
                    credentials=self.keys,
                )
            self.body.update(
                url="https://new.example.org/staged%2Dkey",
                allow_private=False,
                verify_tls=True,
            )
            self.call("/edit/confirm", self.preview(), 422)
            self.body.update(url="https://new.example.org")
            self.call("/edit/confirm", self.preview())
            with self.assertRaises(TransferError):
                self.export()
            self.row = other
            self.body.update(url=other.url, api_key="checked-key")
            self.call("/edit/confirm", self.preview())
            self.assertTrue(
                export_definitions(
                    self.manager,
                    self.registry,
                    "fixture-only-phrase",
                    credentials=self.keys,
                )
            )

        def test_crash_after_staging_requires_fresh_verification(self):
            self.keys.stage_edit(
                self.manager, self.row.id, self.row.revision, "b" * 32, "unpublished"
            )
            with self.assertRaises(CredentialError):
                self.keys.use(self.manager, self.row.id, self.row.revision, self.fail)
            self.call("/test", {}, 502)
            self.call("/edit/confirm", self.preview(), 422)
            self.body.update(url=self.row.url, allow_private=False, verify_tls=True)
            self.call("/edit/confirm", self.preview())
            updated = self.registry.list()[0]
            seen = []
            self.keys.use(self.manager, updated.id, updated.revision, seen.append)
            self.assertEqual(seen, ["fresh-marker"])

    result = unittest.TextTestRunner().run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
    )
    sys.exit(not result.wasSuccessful())
