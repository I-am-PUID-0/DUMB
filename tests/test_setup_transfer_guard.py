"""Setup may rotate external keys without making unsafe definitions portable."""

from copy import deepcopy
import errno
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_arrangement_extended_contract import DEFAULTS
from utils import external_transfer as transfer
from utils.arrangement_state import SetupCoordinator
from utils.external_credentials import ExternalAccess

EXTERNAL = "setup::external_arrs"
FLAG = "external_metadata_unsafe"
OLD_KEY = "Original-Fixture-Token"


def require_setup_witness(directory):
    """Skip only tests needing a successful witness on this filesystem."""
    name = "user.dumb.test-witness"
    with tempfile.TemporaryFile(dir=directory) as probe:
        try:
            os.setxattr(probe.fileno(), name, b"probe")
            observed = os.getxattr(probe.fileno(), name)
        except OSError as error:
            if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                raise unittest.SkipTest("Setup storage lacks user xattrs") from None
            raise
    if observed != b"probe":
        raise AssertionError("Setup witness did not round-trip")


class SetupTransferGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name) / ".dumb-setup"
        self.enterContext(patch.object(transfer, "SETUP_DIRECTORY", folder))
        self.manager = ExternalAccess(
            auth_enabled=True, session_valid=True, manage=True
        )
        self.setup = SetupCoordinator(
            folder,
            configuration=lambda: DEFAULTS,
            defaults=lambda: DEFAULTS,
            start_services=lambda *_: None,
            inspect_action=lambda *_: {
                "execution": "already_present",
                "verification": "passed",
            },
            autostart=False,
        )
        self.addCleanup(self.setup.shutdown)
        self.store = self.setup.store
        self.entries = [
            dict(
                id="movies",
                service_key="radarr",
                url="https://movies.example.org",
                api_key="another-fixture-key",
            ),
            dict(
                id="shows",
                service_key="sonarr",
                url="https://shows.example.org",
                api_key=OLD_KEY,
            ),
        ]

    def start(self):
        plan = self.setup.plan(
            {
                "core_services": [{"name": "radarr", "instance_name": "Local"}],
                "arrangement": {"values": {EXTERNAL: deepcopy(self.entries)}},
            }
        )
        self.plan = plan["plan_id"]
        self.run = self.setup.start(self.plan, "fixture-request")["run_id"]
        self.setup.run_pending(self.run)

    def edit(self, key):
        self.entries[1]["api_key"] = key
        self.setup.operate(
            self.run, "recheck", values={EXTERNAL: deepcopy(self.entries)}
        )
        self.setup.run_pending(self.run)

    def assert_blocked(self, key):
        private = self.store.read("inputs", self.plan)
        self.assertEqual(set(private), {"payload", FLAG})
        self.assertIs(private[FLAG], True)
        self.assertEqual(
            private["payload"]["arrangement"]["values"][EXTERNAL][1]["api_key"], key
        )
        self.assertNotIn(FLAG, repr(self.setup.get_run(self.run)))
        self.assertNotIn(FLAG, repr(self.setup.get_plan(self.plan)))
        with self.assertRaises(transfer.TransferError):
            transfer.setup_definitions(self.manager, self.plan)

    def test_padded_key_is_preserved_for_setup_but_blocks_adoption_after_rotation(self):
        require_setup_witness(self.store.path)
        self.entries[0]["label"] = "Movies KEY123"
        self.entries[1]["api_key"] = " KEY123 "
        self.start()
        self.assert_blocked(" KEY123 ")
        self.edit("replacement")
        self.assert_blocked("replacement")

    def test_prior_key_keeps_an_encoded_cross_entry_url_ineligible(self):
        self.entries[0]["url"] += "/%4FrIgInAl-FiXtUrE-token"
        self.start()
        self.assertIs(self.store.read("inputs", self.plan)[FLAG], True)
        with self.assertRaises(transfer.TransferError):
            transfer.setup_definitions(self.manager, self.plan)
        self.edit("first-replacement")
        self.assert_blocked("first-replacement")
        self.edit("second-replacement")
        self.assert_blocked("second-replacement")

    def test_removed_packaged_login_still_guards_the_original_plan(self):
        from utils import arrangement_external
        from utils.external_families import form_secret

        require_setup_witness(self.store.path)
        self.entries[0]["url"] += "/%51UEUE-ToKeN"
        clean = form_secret(
            "qbittorrent",
            json.dumps({"username": "client-account", "password": "clean-marker"}),
            "",
        )
        compromised = form_secret(
            "qbittorrent",
            json.dumps({"username": "client-account", "password": "queue-token"}),
            "",
        )
        self.entries[1].update(service_key="qbittorrent", api_key=clean)
        # Keep the supported Setup families unchanged. Simulate a reader
        # supporting packaged logins, including an older, unchecked snapshot.
        with patch.object(
            arrangement_external,
            "FAMILIES",
            (*arrangement_external.FAMILIES, "qbittorrent"),
        ):
            self.start()
            self.assertIs(self.store.read("inputs", self.plan)[FLAG], False)
            with self.store.state_lock():
                previous = self.store.read("inputs", self.plan)
                previous["payload"]["arrangement"]["values"][EXTERNAL][1][
                    "api_key"
                ] = compromised
                self.store.write("inputs", self.plan, previous)
            self.setup.operate(
                self.run, "recheck", values={EXTERNAL: deepcopy(self.entries[:1])}
            )
            self.setup.run_pending(self.run)
            self.assertIs(self.store.read("inputs", self.plan)[FLAG], True)
            self.edit(clean)
            self.assert_blocked(clean)

    def test_changed_login_cannot_reenable_a_credential_bearing_fallback_id(self):
        from utils import arrangement_external
        from utils.external_families import form_secret

        require_setup_witness(self.store.path)
        self.entries[0].update(id="Queue-Login", label="movies.example.org")

        def package(username):
            return form_secret(
                "qbittorrent",
                json.dumps({"username": username, "password": "clean-marker"}),
                "",
            )

        clean = package("client-account")
        self.entries[1].update(service_key="qbittorrent", api_key=clean)
        with patch.object(
            arrangement_external,
            "FAMILIES",
            (*arrangement_external.FAMILIES, "qbittorrent"),
        ):
            self.start()
            self.assertIs(self.store.read("inputs", self.plan)[FLAG], False)
            self.edit(package("queue-login"))
            self.edit(clean)
            self.assert_blocked(clean)

    def test_temporarily_edited_metadata_cannot_hide_a_later_key(self):
        self.entries[0]["label"] = "Movies intermediate-key"
        self.start()
        self.entries[0]["label"] = "Renamed"
        self.edit(OLD_KEY)
        self.edit("intermediate-key")
        self.edit("final-replacement")
        self.entries[0]["label"] = "Movies intermediate-key"
        self.edit("final-replacement")
        self.assert_blocked("final-replacement")

    def test_unrelated_metadata_remains_adoptable_after_rotation(self):
        require_setup_witness(self.store.path)
        self.start()
        self.assertIs(self.store.read("inputs", self.plan)[FLAG], False)
        self.assertNotIn(FLAG, repr(self.setup.get_plan(self.plan)))
        self.assertNotIn(FLAG, repr(self.setup.get_run(self.run)))
        original = transfer.setup_definitions(self.manager, self.plan)
        self.assertEqual(len(original[0]), 2)
        self.edit("first-replacement")
        private = self.store.read("inputs", self.plan)
        self.assertNotIn(OLD_KEY, repr(private))
        self.assertIs(private[FLAG], False)
        self.assertEqual(transfer.setup_definitions(self.manager, self.plan), original)

    def test_pre_upgrade_key_loss_cannot_be_certified_by_a_later_edit(self):
        self.entries[0]["url"] += "/%4FrIgInAl-FiXtUrE-token"
        self.start()
        # A previous controller discarded the old key without recording that
        # the matching published URL contained it. Neither file proves safety.
        self.entries[1]["api_key"] = "before-upgrade"
        with self.store.state_lock():
            payload = self.store.read("inputs", self.plan)["payload"]
            payload["arrangement"]["values"][EXTERNAL] = deepcopy(self.entries)
            self.store.write("inputs", self.plan, {"payload": payload})
        with self.assertRaises(transfer.TransferError):
            transfer.setup_definitions(self.manager, self.plan)
        self.edit("after-upgrade")
        self.assert_blocked("after-upgrade")

    def test_legacy_atomic_rotations_invalidate_even_identical_final_json(self):
        require_setup_witness(self.store.path)
        self.entries[0]["url"] += "/intermediate-key"
        self.start()
        path = self.store.path / f"inputs-{self.plan}.json"
        original = path.read_bytes()
        self.assertEqual(len(transfer.setup_definitions(self.manager, self.plan)[0]), 2)
        # The previous writer retained unknown JSON fields, but published each
        # revision through a fresh, private file. The final JSON can be identical.
        for key in ("intermediate-key", OLD_KEY):
            with self.store.state_lock():
                data = json.loads(path.read_bytes())
                self.assertIs(data[FLAG], False)
                data["payload"]["arrangement"]["values"][EXTERNAL][1]["api_key"] = key
                with tempfile.NamedTemporaryFile(
                    mode="w", dir=self.store.path, delete=False
                ) as replacement:
                    json.dump(data, replacement, sort_keys=True, ensure_ascii=False)
                    replacement.flush()
                    os.fsync(replacement.fileno())
                os.replace(replacement.name, path)
                os.fsync(self.store.fd)
        self.assertEqual(path.read_bytes(), original)
        self.assert_blocked(OLD_KEY)
        self.edit("after-upgrade")
        self.assert_blocked("after-upgrade")

    def test_witness_is_private_and_bound_to_the_selected_plan(self):
        require_setup_witness(self.store.path)
        self.start()
        name = "user.dumb.external-metadata-v1"
        path = self.store.path / f"inputs-{self.plan}.json"
        self.assertEqual(os.getxattr(path, name), self.plan.encode("ascii"))
        for kind, identifier in (("plan", self.plan), ("run", self.run)):
            self.assertNotIn(
                name, os.listxattr(self.store.path / f"{kind}-{identifier}.json")
            )
        with self.store.state_lock():
            os.setxattr(path, name, b"0" * 32)
        self.assert_blocked(OLD_KEY)

    def test_witness_probe_skips_only_unsupported_filesystems(self):
        for code in (errno.ENOTSUP, errno.EOPNOTSUPP):
            with (
                patch("os.setxattr", side_effect=OSError(code, "unsupported")),
                self.assertRaises(unittest.SkipTest),
            ):
                require_setup_witness(self.store.path)
        with (
            patch("os.setxattr", side_effect=PermissionError(errno.EACCES, "denied")),
            self.assertRaises(PermissionError),
        ):
            require_setup_witness(self.store.path)

    def test_unsupported_attributes_disable_only_adoption(self):
        with patch("os.setxattr", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            self.start()
            self.assert_blocked(OLD_KEY)
            self.edit("replacement")
            self.assert_blocked("replacement")
        self.assertEqual(self.setup.get_run(self.run)["revision"], 2)

    def test_unreadable_witness_does_not_mutate_private_inputs(self):
        require_setup_witness(self.store.path)
        self.start()
        before = self.store.read("inputs", self.plan)
        with patch("os.getxattr", side_effect=PermissionError):
            self.assert_blocked(OLD_KEY)
        self.assertEqual(self.store.read("inputs", self.plan), before)
        self.assertEqual(len(transfer.setup_definitions(self.manager, self.plan)[0]), 2)

    def test_empty_inventory_needs_no_history_marker(self):
        self.entries.clear()
        self.start()
        self.assertNotIn(FLAG, self.store.read("inputs", self.plan))
        self.assertEqual(transfer.setup_definitions(self.manager, self.plan), ([], 0))

    def test_falsy_non_boolean_is_not_a_clean_history(self):
        self.start()
        with self.store.state_lock():
            private = self.store.read("inputs", self.plan)
            private[FLAG] = 0
            self.store.write("inputs", self.plan, private)
        with self.assertRaises(transfer.TransferError):
            transfer.setup_definitions(self.manager, self.plan)
        self.edit("replacement")
        self.assert_blocked("replacement")

    def test_redacted_entry_is_not_offered_and_its_key_still_guards_other_rows(self):
        require_setup_witness(self.store.path)
        self.entries[1]["url"] += "/?token=" + OLD_KEY
        self.start()
        self.assertIs(self.store.read("inputs", self.plan)[FLAG], False)
        offered, unavailable = transfer.setup_definitions(self.manager, self.plan)
        self.assertEqual([item["url"] for item in offered], [self.entries[0]["url"]])
        self.assertEqual(unavailable, 1)
        self.edit("replacement")
        self.assertEqual(
            transfer.setup_definitions(self.manager, self.plan), (offered, 1)
        )
        self.edit("movies.example.org")
        self.assert_blocked("movies.example.org")

    def test_legacy_inputs_and_interrupted_publication_keep_the_guard(self):
        self.entries[0]["label"] = "Movies " + OLD_KEY.upper()
        self.start()
        with self.store.state_lock():
            private = self.store.read("inputs", self.plan)
            self.store.write("inputs", self.plan, {"payload": private["payload"]})
        write = self.store.write

        def interrupt(kind, identifier, value):
            if kind == "run":
                raise OSError("simulated interruption")
            write(kind, identifier, value)

        with (
            patch.object(self.store, "write", side_effect=interrupt),
            self.assertRaises(OSError),
        ):
            self.edit("replacement")
        self.assert_blocked("replacement")

    def test_callback_rotation_does_not_forget_the_published_definition(self):
        self.entries[0]["label"] = "Movies " + OLD_KEY
        self.start()
        private = self.store.read("inputs", self.plan)
        self.entries[1]["api_key"] = "minted-replacement"
        self.setup._consume_private(
            self.run,
            {"_private_values": {EXTERNAL: self.entries}},
            private["payload"],
        )
        self.assert_blocked("minted-replacement")

    def test_unreadable_prior_metadata_does_not_block_setup(self):
        self.start()
        with self.store.state_lock():
            self.store.write(
                "plan", self.plan, {"plan_id": self.plan, "values": {EXTERNAL: [None]}}
            )
        self.edit("replacement")
        self.assert_blocked("replacement")
