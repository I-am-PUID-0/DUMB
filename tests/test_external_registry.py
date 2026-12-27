import json
import os
import stat
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from utils.external_registry import (
    ExternalRegistry,
    InvalidRegistration,
    RegistryCommitUncertain,
    RegistryConflict,
    RegistryUnavailable,
    validate_registration,
)


class ExternalRegistryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.registry = ExternalRegistry(self.directory)
        self.path = self.directory / "external-instances.json"
        self.url = "https://media.example.org/Movies"

    def add(self, **overrides):
        return self.registry.register(
            **{
                "service_key": "radarr",
                "label": "Library",
                "url": self.url,
                **overrides,
            }
        )

    def test_reads_are_inert_and_material_identity_survives_restart(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError):
            self.assertEqual(self.registry.list(), ())
            self.assertFalse(list(self.directory.iterdir()))
            first = self.add(allow_private=True)
            second = self.add(service_key="sonarr", url=self.url + "/Series")
            self.assertNotEqual(first.id, second.id)
            self.assertNotIn(first.url, repr(first))
            for token in (first.id, first.revision):
                self.assertEqual(uuid.UUID(hex=token).version, 4)
                self.assertEqual(uuid.UUID(hex=token).hex, token)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(ExternalRegistry(self.directory).list(), (first, second))
            self.assertEqual(
                set(json.loads(self.path.read_text())["services"][0]),
                {
                    "id",
                    "revision",
                    "service_key",
                    "label",
                    "url",
                    "allow_private",
                    "verify_tls",
                },
            )

    def test_compare_and_swap_and_removal(self):
        first = self.add()
        prepare = Mock(return_value=None)
        renamed = self.registry.rename(
            first.id, first.revision, "Updated", on_change=prepare
        )
        prepare.assert_called_once_with(renamed)
        self.assertEqual(renamed.id, first.id)
        self.assertNotEqual(renamed.revision, first.revision)
        self.assertEqual(renamed.url, first.url)
        reopened = ExternalRegistry(self.directory)
        with self.assertRaises(RegistryConflict):
            reopened.rename(first.id, first.revision, "Stale")
        with self.assertRaises(RegistryConflict):
            reopened.remove(first.id, first.revision)
        self.assertEqual(reopened.remove(first.id, renamed.revision), renamed)
        self.assertEqual(self.registry.list(), ())
        self.assertNotEqual(self.add().id, first.id)

    def test_duplicate_destinations_across_registrations_not_paths(self):
        original = "HTTPS://MEDIA.EXAMPLE.ORG.:443/%4dovies/"
        self.assertEqual(self.add(url=original).url, original)
        restart = ExternalRegistry(self.directory)
        prepare = Mock()
        with self.assertRaises(RegistryConflict):
            restart.register("sonarr", "Another", self.url, on_register=prepare)
        prepare.assert_not_called()
        self.add(url="https://media.example.org/movies")
        self.add(url="https://media.example.org:8443/Movies")
        self.add(url="http://[2001:db8::1]/")
        with self.assertRaises(RegistryConflict):
            self.add(url="http://[2001:db8:0::1]:80")
        self.assertEqual(len(restart.list()), 4)

    def test_unknown_fields_invalid_inputs_and_addresses_do_not_leak(self):
        for values in (
            {"service_key": "unsupported"},
            {"allow_private": 1},
            {"verify_tls": None},
            {"label": "\n"},
            {"label": " "},
            {"label": "x" * 121},
            {"url": "https://user@media.example.org"},
            {"url": "https://media.example.org:0"},
            {"url": "https://media.example.org:99999"},
            {"url": "https://media.example.org/path?query=1"},
            {"url": "https://media.example.org/#fragment"},
            {"url": "https://media.example.org/%2e./"},
            {"url": "https://media.example.org/%2F"},
            {"url": "https://[::1]invalid/"},
            {"url": "file:///invalid"},
            {"url": None},
        ):
            with (
                self.subTest(fields=tuple(values)),
                self.assertRaises(InvalidRegistration) as caught,
            ):
                self.add(**values)
            self.assertNotIn("example.org", str(caught.exception))
        with self.assertRaises(TypeError):
            self.add(id="supplied")
        self.assertEqual(self.registry.list(), ())

    def test_inconsistent_registry_is_not_reset_by_next_write(self):
        self.add()
        item = json.loads(self.path.read_text())["services"][0]
        for invalid in (
            b"{",
            b'{"version":1,"version":1,"services":[]}',
            b'{"version":true,"services":[]}',
            b'{"version":2,"services":[]}',
            b"x" * (256 * 1024 + 1),
            *(
                json.dumps({"version": 1, "services": items}).encode()
                for items in (
                    [dict(item, secret="unknown")],
                    [dict(item, revision="bad")],
                    [item, dict(item, url=self.url + "/another")],
                    [item, dict(item, id=uuid.uuid4().hex, url=self.url + "/")],
                )
            ),
        ):
            self.path.write_bytes(invalid)
            with self.assertRaises(RegistryUnavailable):
                self.registry.list()
            with self.assertRaises(RegistryUnavailable):
                self.add(url=self.url + "/other")
            self.assertEqual(self.path.read_bytes(), invalid)

    def test_private_permissions_and_links_are_required(self):
        self.add()
        self.directory.chmod(0o750)
        with self.assertRaises(RegistryUnavailable):
            self.registry.list()
        self.directory.chmod(0o700)
        self.path.chmod(0o644)
        with self.assertRaises(RegistryUnavailable):
            self.registry.list()
        self.path.chmod(0o600)
        other = self.directory / "other"
        os.link(self.path, other)
        with self.assertRaises(RegistryUnavailable):
            self.registry.list()
        self.path.unlink()
        self.path.symlink_to(other)
        with self.assertRaises(RegistryUnavailable):
            self.add()
        alias = self.directory / "alias"
        alias.symlink_to(self.directory, target_is_directory=True)
        self.path.unlink()
        with self.assertRaises(RegistryUnavailable):
            ExternalRegistry(alias).list()

    def test_contention_between_separate_registry_clients(self):
        barrier = Barrier(6)

        def insert(index):
            client = ExternalRegistry(self.directory)
            barrier.wait(timeout=10)
            try:
                return client.register("radarr", "Library", self.url + str(index % 3))
            except RegistryConflict:
                return None

        with ThreadPoolExecutor(max_workers=6) as workers:
            successes = [row for row in workers.map(insert, range(6)) if row]
        self.assertEqual(len(successes), 3)
        self.assertCountEqual(self.registry.list(), successes)

    def test_failure_before_publication_preserves_prior_state(self):
        first = self.add()
        with self.assertRaises(RegistryUnavailable):
            self.add(url=self.url + "/other", on_register=Mock(side_effect=OSError))
        rollback = Mock()
        with patch("utils.external_registry.os.replace", side_effect=OSError):
            with self.assertRaises(RegistryUnavailable):
                self.add(url=self.url + "/other", on_register=lambda row: rollback)
            rollback.assert_called_once_with()
            with self.assertRaises(RegistryCommitUncertain):
                self.add(
                    url=self.url + "/other",
                    on_register=lambda row: Mock(side_effect=OSError),
                )
        self.assertEqual(self.registry.list(), (first,))
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_after_replace_sync_failure_does_not_undo_published_credentials(self):
        rollback = Mock()
        sync = os.fsync

        def fail_after_replace(fd):
            if self.path.exists() and os.path.samestat(
                os.fstat(fd), self.directory.stat()
            ):
                raise OSError
            sync(fd)

        with patch("utils.external_registry.os.fsync", side_effect=fail_after_replace):
            with self.assertRaises(RegistryCommitUncertain):
                self.add(on_register=lambda row: rollback)
            with self.assertRaises(RegistryUnavailable):
                ExternalRegistry(self.directory).list()
        rollback.assert_not_called()
        self.assertEqual(len(self.registry.list()), 1)

    def test_limits_and_id_collisions_do_not_replace_another_instance(self):
        first = self.add()
        with (
            patch(
                "utils.external_registry.uuid.uuid4",
                side_effect=[uuid.UUID(first.id), uuid.uuid4()],
            ),
            self.assertRaises(RegistryConflict),
        ):
            self.add(url=self.url + "/different")
        self.assertEqual(self.registry.list(), (first,))
        for index in range(31):
            self.add(url=f"{self.url}/{index}")
        with self.assertRaises(RegistryConflict):
            self.add(url=self.url + "/overflow")
        self.assertEqual(len(self.registry.list()), 32)

    def test_pure_preflight_and_rejection_do_not_chain_private_values(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError),
            patch("utils.external_registry.uuid.uuid4", side_effect=AssertionError),
            patch("utils.external_registry.os.open", side_effect=AssertionError),
        ):
            validate_registration("radarr", "Library", self.url)
            for url in (
                "https://user@media.example.org",
                self.url + "/%0D%0A",
                self.url + "/%7f",
                self.url + "/%2500",
                self.url + "//other",
                "https://media.example.org//other",
            ):
                with self.assertRaises(InvalidRegistration) as caught:
                    validate_registration("radarr", "Library", url)
                self.assertIsNone(caught.exception.__context__)
        self.path.write_bytes(b'{"private":')
        self.path.chmod(0o600)
        with self.assertRaises(RegistryUnavailable) as caught:
            self.registry.list()
        self.assertIsNone(caught.exception.__context__)

    def test_writable_ancestor_requires_sticky_protection(self):
        parent = self.directory / "parent"
        child = parent / "child"
        parent.mkdir()
        child.mkdir(mode=0o700)
        registry = ExternalRegistry(child)
        parent.chmod(0o777)
        with self.assertRaises(RegistryUnavailable):
            registry.list()
        parent.chmod(0o1777)
        self.assertEqual(registry.list(), ())

    def test_serialization_limit_checked_before_staging(self):
        first = self.add()
        stage = Mock()
        with patch("utils.external_registry._MAX_BYTES", self.path.stat().st_size):
            with self.assertRaises(RegistryConflict):
                self.add(
                    url=self.url + "/other", label="\U0001f4fa" * 120, on_register=stage
                )
        stage.assert_not_called()
        self.assertEqual(self.registry.list(), (first,))

    def test_foreign_owned_ancestor_rejected_even_when_sticky(self):
        child = self.directory / "child"
        child.mkdir(mode=0o700)
        self.directory.chmod(0o1777)
        inode = self.directory.stat().st_ino
        actual = os.fstat

        def foreign_owner(descriptor):
            info = actual(descriptor)
            if info.st_ino == inode:
                values = list(info)
                values[stat.ST_UID] = os.geteuid() + 1
                return os.stat_result(values)
            return info

        with patch("utils.external_registry.os.fstat", side_effect=foreign_owner):
            with self.assertRaises(RegistryUnavailable):
                ExternalRegistry(child).list()

    def test_cleanup_error_does_not_hide_failed_credential_rollback(self):
        first = self.add()
        original = self.path.read_bytes()
        rollback = Mock(side_effect=RuntimeError("private callback details"))
        with (
            patch("utils.external_registry.os.replace", side_effect=OSError),
            patch(
                "utils.external_registry.os.unlink", side_effect=PermissionError
            ) as unlink,
            self.assertRaises(RegistryCommitUncertain) as caught,
        ):
            self.add(url=self.url + "/other", on_register=lambda row: rollback)
        rollback.assert_called_once_with()
        unlink.assert_called_once()
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn("private callback details", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(ExternalRegistry(self.directory).list(), (first,))

    def test_cleanup_error_preserves_uncertain_prepare_failure(self):
        first = self.add()
        failure = RegistryCommitUncertain("Reconcile staged credentials.")
        with (
            patch(
                "utils.external_registry.os.unlink", side_effect=PermissionError
            ) as unlink,
            patch("utils.external_registry.os.replace") as publish,
            self.assertRaises(RegistryCommitUncertain) as caught,
        ):
            self.add(url=self.url + "/other", on_register=Mock(side_effect=failure))
        unlink.assert_called_once()
        publish.assert_not_called()
        self.assertIs(caught.exception, failure)
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual(ExternalRegistry(self.directory).list(), (first,))

    def test_extended_families_are_not_written_to_legacy_registry(self):
        legacy = self.add()
        before = self.path.read_bytes()
        extra = self.add(service_key="plex", url="https://stream.example.org")
        self.assertEqual(self.path.read_bytes(), before)
        extended = self.directory / "external-applications.json"
        self.assertEqual(
            [r["service_key"] for r in json.loads(extended.read_bytes())["services"]],
            ["plex"],
        )
        with self.assertRaises(RegistryConflict):
            self.add(url=extra.url + "/")
        updated = self.registry.rename(extra.id, extra.revision, "Media")
        self.assertEqual(self.path.read_bytes(), before)
        self.registry.remove(updated.id, updated.revision)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.registry.list(), (legacy,))

    def test_both_groups_share_identity_validation_and_image_rollback_safety(self):
        self.add(service_key="jellyfin")
        self.assertFalse(self.path.exists())
        extended = self.directory / "external-applications.json"
        self.path.write_bytes(extended.read_bytes())
        self.path.chmod(0o600)
        with self.assertRaises(RegistryUnavailable):
            self.registry.list()
