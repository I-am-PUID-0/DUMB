import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_setup_transfer_guard import require_setup_witness
from utils import external_transfer as transfer
from utils.external_credentials import ExternalAccess, AccessDenied, CredentialStore
from utils.external_registry import ExternalRegistry


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.store = ExternalRegistry(self.base)
        self.manager = ExternalAccess(True, True, manage=True)
        self.password = "example transfer passphrase"
        private = self.base / "keys"
        private.mkdir(mode=0o700)
        self.credentials = CredentialStore(private)

    def test_authenticated_archive_has_only_reviewable_definitions(self):
        row = self.store.register(
            "sonarr", "Series", "https://media.example.org/tv", allow_private=True
        )
        self.credentials.create(
            self.manager, row.id, row.revision, "fixture-access-value"
        )
        first = transfer.export_definitions(
            self.manager, self.store, self.password, credentials=self.credentials
        )
        second = transfer.export_definitions(
            self.manager, self.store, self.password, credentials=self.credentials
        )
        self.assertNotEqual(first, second)
        self.assertNotIn("example.org", first)
        with patch("socket.getaddrinfo", side_effect=AssertionError):
            output = transfer.restore_definitions(self.manager, first, self.password)
        self.assertEqual(
            output,
            [
                dict(
                    service_key="sonarr",
                    label="Series",
                    url=row.url,
                    allow_private=True,
                    verify_tls=True,
                )
            ],
        )
        self.assertEqual((row,), self.store.list())
        for archive, passphrase in (
            (first, self.password + "1"),
            (first[:-4] + "AAAA", self.password),
            ("bad", self.password),
        ):
            with self.assertRaises(transfer.TransferError) as failure:
                transfer.restore_definitions(self.manager, archive, passphrase)
            self.assertIsNone(failure.exception.__context__)

    def test_legacy_credential_shaped_labels_require_review_before_export(self):
        row = self.store.register(
            "radarr", "api_key=unrelated-marker", "https://media.example.org"
        )
        self.credentials.create(
            self.manager, row.id, row.revision, "fixture-access-value"
        )
        with self.assertRaises(transfer.TransferError) as failure:
            transfer.export_definitions(
                self.manager, self.store, self.password, credentials=self.credentials
            )
        self.assertNotIn("unrelated-marker", str(failure.exception))
        self.assertEqual(self.store.list(), (row,))

    def test_restore_redacts_legacy_label_without_losing_other_definitions(self):
        for name, label in (
            ("one", "RADARR_API_KEY=unrelated-marker"),
            ("two", "Movies"),
        ):
            row = self.store.register(
                "radarr", label, f"https://media.example.org/{name}"
            )
            self.credentials.create(
                self.manager, row.id, row.revision, "fixture-access-value"
            )
        # Simulate a genuine older export before inspecting the restore path.
        with patch.object(transfer, "unsafe_connection_label", return_value=False):
            archive = transfer.export_definitions(
                self.manager, self.store, self.password, credentials=self.credentials
            )
        restored = transfer.restore_definitions(self.manager, archive, self.password)
        self.assertEqual(len(restored), 2)
        self.assertNotIn("unrelated-marker", repr(restored))
        by_url = {item["url"]: item["label"] for item in restored}
        self.assertEqual(by_url["https://media.example.org/two"], "Movies")
        self.assertRegex(
            by_url["https://media.example.org/one"], r"^External service [12]$"
        )

    def test_export_refuses_unverifiable_or_credential_bearing_destinations(self):
        from utils.external_families import form_secret

        first = self.store.register(
            "radarr", "Films", "https://movies.example.org/Ex%50osed-key"
        )
        other = self.store.register(
            "qbittorrent", "Downloads", "https://downloader.example.org"
        )
        self.credentials.create(self.manager, first.id, first.revision, "separate-key")
        with patch.object(transfer, "_cipher", side_effect=AssertionError):
            with self.assertRaises(transfer.TransferError):
                transfer.export_definitions(
                    self.manager,
                    self.store,
                    self.password,
                    credentials=self.credentials,
                )
            key = form_secret(
                "qbittorrent",
                json.dumps({"username": "reader", "password": "exposed-key"}),
                "Downloads",
            )
            self.credentials.create(self.manager, other.id, other.revision, key)
            with self.assertRaises(transfer.TransferError) as refused:
                transfer.export_definitions(
                    self.manager,
                    self.store,
                    self.password,
                    credentials=self.credentials,
                )
            self.assertNotIn("exposed-key", str(refused.exception))
            self.assertIsNone(refused.exception.__context__)

    def test_qbittorrent_never_exports_a_username_in_metadata(self):
        from utils.external_families import form_secret

        key = form_secret(
            "qbittorrent",
            json.dumps({"username": "sample-user", "password": "unrelated-password"}),
            "Downloads",
        )
        row = self.store.register(
            "qbittorrent", "Client SAMPLE-user", "https://client.example.org"
        )
        self.credentials.create(self.manager, row.id, row.revision, key)
        with self.assertRaises(transfer.TransferError):
            transfer.export_definitions(
                self.manager, self.store, self.password, credentials=self.credentials
            )
        fixed = self.store.rename(
            row.id,
            row.revision,
            "Downloads",
            on_change=lambda updated: self.credentials.stage_edit(
                self.manager, row.id, row.revision, updated.revision
            ),
        )
        archived = transfer.export_definitions(
            self.manager, self.store, self.password, credentials=self.credentials
        )
        self.assertEqual(
            transfer.restore_definitions(self.manager, archived, self.password)[0][
                "label"
            ],
            fixed.label,
        )

    def test_one_character_login_is_not_an_incidental_url_or_word_match(self):
        from utils.external_families import form_secret
        from utils.external_metadata import credential_in_metadata

        key = form_secret(
            "qbittorrent",
            json.dumps({"username": "h", "password": "fixture-password"}),
            "Films",
        )
        self.assertFalse(
            credential_in_metadata(
                "qbittorrent", key, ("Archive", "https://host.example.org/path")
            )
        )
        for text in ("h", "Client H", "https://host.example.org/%68"):
            self.assertTrue(credential_in_metadata("qbittorrent", key, (text,)))

    def test_denial_before_store_and_passphrase_processing(self):
        user = ExternalAccess(True, True, inspect=True)
        with (
            patch.object(self.store, "list", side_effect=AssertionError),
            patch.object(transfer, "_cipher", side_effect=AssertionError),
        ):
            with self.assertRaises(AccessDenied):
                transfer.export_definitions(
                    user, self.store, self.password, credentials=self.credentials
                )
            with self.assertRaises(AccessDenied):
                transfer.restore_definitions(user, "abc", self.password)
            with self.assertRaises(AccessDenied):
                transfer.setup_definitions(user, "a" * 32)

    @staticmethod
    def publish(folder, plan, payload):
        from utils.arrangement_state import SetupStore
        from utils.arrangement_external import global_fields
        from utils.arrangement_plan import public_values

        store = SetupStore(folder)
        try:
            with store.state_lock():
                values = public_values(
                    payload["arrangement"]["values"], global_fields({}, payload)
                )
                store.write(
                    "inputs",
                    plan,
                    {"payload": payload, "external_metadata_unsafe": False},
                )
                store.write("plan", plan, {"plan_id": plan, "values": values})
        finally:
            store.close()

    def test_review_requires_the_selected_published_metadata(self):
        require_setup_witness(self.base)
        from utils.arrangement_state import SetupCoordinator
        from tests.test_arrangement_extended_contract import DEFAULTS

        folder = self.base / ".dumb-setup"
        coordinator = SetupCoordinator(
            folder,
            configuration=lambda: DEFAULTS,
            defaults=lambda: DEFAULTS,
            start_services=lambda *_: None,
            inspect_action=lambda *_: None,
            autostart=False,
        )
        self.addCleanup(coordinator.shutdown)
        entry = dict(
            id="one",
            service_key="radarr",
            url="https://movies.example.org",
            api_key="secret-example",
        )
        incomplete = dict(id="other", service_key="lidarr", api_key="never-forward")
        payload = {
            "core_services": [{"name": "radarr", "instance_name": "Local"}],
            "arrangement": {"values": {"setup::external_arrs": [entry, incomplete]}},
        }
        plan = coordinator.plan(payload)["plan_id"]
        with patch.object(transfer, "SETUP_DIRECTORY", folder):
            selected, unavailable = transfer.setup_definitions(self.manager, plan)
            self.assertEqual(unavailable, 1)
            self.assertEqual([row["url"] for row in selected], [entry["url"]])
            with coordinator.store.state_lock(), self.assertRaises(BlockingIOError):
                transfer.setup_definitions(self.manager, plan)
            original = coordinator.store.read("inputs", plan)
            for changed in (
                {"url": "https://new.example.org"},
                {"allow_private": True},
                {"verify_tls": False},
            ):
                staged = json.loads(json.dumps(original))
                staged["payload"]["arrangement"]["values"]["setup::external_arrs"][
                    0
                ].update(changed)
                with coordinator.store.state_lock():
                    coordinator.store.write("inputs", plan, staged)
                with self.assertRaises(transfer.TransferError):
                    transfer.setup_definitions(self.manager, plan)
            with coordinator.store.state_lock():
                coordinator.store.write("inputs", plan, original)
            self.assertEqual(
                transfer.setup_definitions(self.manager, plan), (selected, 1)
            )

    def test_setup_read_has_no_initialization_or_credential_transfer(self):
        require_setup_witness(self.base)
        directory = self.base / ".dumb-setup"
        plan = "a" * 32
        with patch.object(transfer, "SETUP_DIRECTORY", directory):
            with self.assertRaises(FileNotFoundError):
                transfer.setup_definitions(self.manager, plan)
            self.assertFalse(directory.exists())
            directory.mkdir(mode=0o700)
            path = directory / f"inputs-{plan}.json"
            source = {
                "id": "example",
                "url": "https://media.example.org",
                "service_key": "radarr",
                "api_key": "fixture-secret",
                "authorize_changes": True,
            }
            payload = {"arrangement": {"values": {"setup::external_arrs": [source]}}}
            path.write_text(json.dumps({"payload": payload}))
            path.chmod(0o600)
            (directory / ".state-lock").touch(mode=0o600)
            # Setup publishes private inputs before its public plan. A crash
            # between the two writes must not make orphan inputs adoptable.
            with self.assertRaises(FileNotFoundError):
                transfer.setup_definitions(self.manager, plan)
            manifest = directory / f"plan-{plan}.json"
            manifest.write_text(json.dumps({"plan_id": "b" * 32}))
            manifest.chmod(0o600)
            with self.assertRaises(transfer.TransferError):
                transfer.setup_definitions(self.manager, plan)
            self.publish(directory, plan, payload)
            before = path.read_bytes()
            rows, unavailable = transfer.setup_definitions(self.manager, plan)
            self.assertEqual(unavailable, 0)
            self.assertEqual(
                rows,
                [
                    {
                        "service_key": "radarr",
                        "label": "example",
                        "url": source["url"],
                        "allow_private": False,
                        "verify_tls": True,
                    }
                ],
            )
            self.assertEqual(before, path.read_bytes())
            source["label"] = source["api_key"]
            self.publish(directory, plan, payload)
            with self.assertRaises(transfer.TransferError):
                transfer.setup_definitions(self.manager, plan)
            directory.chmod(0o750)
            with self.assertRaises(PermissionError):
                transfer.setup_definitions(self.manager, plan)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o750)

    def test_mixed_setup_normalizes_labels_and_checks_every_secret(self):
        require_setup_witness(self.base)
        folder = self.base / ".dumb-setup"
        folder.mkdir(mode=0o700)
        plan = "c" * 32
        # The setup manifest and its private inputs must represent one snapshot.
        first = dict(
            id="one",
            label="   ",
            service_key="radarr",
            url="https://movies.example.org",
        )
        second = dict(
            id="two",
            label="  " + "X" * 130,
            service_key="sonarr",
            url="https://series.example.org",
        )
        third = dict(
            id="three",
            service_key="lidarr",
            url="https://audio.example.org",
            api_key="third-key",
        )
        payload = {
            "arrangement": {"values": {"setup::external_arrs": [first, second, third]}}
        }

        def review():
            self.publish(folder, plan, payload)
            with patch.object(transfer, "SETUP_DIRECTORY", folder):
                return transfer.setup_definitions(self.manager, plan)

        original = transfer.validate_registration

        def limited(**item):
            if item["service_key"] == "lidarr":
                raise transfer.InvalidRegistration
            return original(**item)

        with patch.object(transfer, "validate_registration", side_effect=limited):
            definitions, unavailable = review()
            self.assertEqual(unavailable, 1)
            self.assertEqual(
                [item["label"] for item in definitions], ["one", "X" * 120]
            )
            first["label"] = "Bearer unrelated-marker"
            self.assertEqual(review()[0][0]["label"], "one")
            first["label"] = "   "
            for field in ("url", "label"):
                previous = first[field]
                first[field] += "third-key"
                with self.assertRaises(transfer.TransferError):
                    review()
                first[field] = previous
            first["url"] = "https://THIRD-KEY.example.org"
            with self.assertRaises(transfer.TransferError):
                review()
            for hidden in ("th%69rd-key", "%74%68%69%72%64%2d%6b%65%79", "ThiRd%2DKey"):
                first["url"] = "https://movies.example.org/" + hidden
                with self.assertRaises(transfer.TransferError):
                    review()
            first["url"] = "https://movies.example.org/@public"
            del third["url"]
            self.assertEqual(review()[1], 1)
            third["url"] = 42
            self.assertEqual(review()[1], 1)
            third["label"] = 42
            self.assertEqual(review()[1], 1)
            second["url"] = first["url"] + "/"
            payload["arrangement"]["values"]["setup::external_arrs"].append(
                dict(
                    id="four", service_key="sonarr", url="https://unrelated.example.org"
                )
            )
            definitions, unavailable = review()
            self.assertEqual([item["label"] for item in definitions], ["four"])
            self.assertEqual(unavailable, 3)

    def test_setup_refuses_padded_or_blank_nonempty_keys(self):
        require_setup_witness(self.base)
        folder = self.base / ".dumb-setup"
        plan = "b" * 32
        movie = dict(
            id="movies",
            service_key="radarr",
            url="https://movies.example.org/KEY123",
            label="Movies KEY123",
        )
        for key in (" KEY123 ", " leading", "trailing\t", "   ", "\u2003"):
            with self.subTest(key=key):
                other = dict(id="other", service_key="sonarr", api_key=key)
                payload = {
                    "arrangement": {"values": {"setup::external_arrs": [movie, other]}}
                }
                self.publish(folder, plan, payload)
                with (
                    patch.object(transfer, "SETUP_DIRECTORY", folder),
                    self.assertRaises(transfer.TransferError),
                ):
                    transfer.setup_definitions(self.manager, plan)

    def test_setup_matches_packaged_credentials_across_rows_and_fallback_ids(self):
        from utils import arrangement_external
        from utils.external_families import form_secret

        require_setup_witness(self.base)
        folder = self.base / ".dumb-setup"
        plan = "d" * 32
        login = json.dumps({"username": "queue-user", "password": "queue-token"})
        key = form_secret("qbittorrent", login, "")
        client = dict(
            id="client",
            service_key="qbittorrent",
            url="https://queue.example.org",
            api_key=key,
        )
        movie = dict(
            id="movies", service_key="radarr", url="https://movies.example.org"
        )

        def review(*entries):
            self.publish(
                folder,
                plan,
                {"arrangement": {"values": {"setup::external_arrs": list(entries)}}},
            )
            with patch.object(transfer, "SETUP_DIRECTORY", folder):
                return transfer.setup_definitions(self.manager, plan)

        # Current setup is Arr-only. Exercise a possible future family through
        # the same reader, without extending the production setup allowlist.
        with self.assertRaises(transfer.TransferError):
            review(client, movie)
        with patch.object(
            arrangement_external,
            "FAMILIES",
            (*arrangement_external.FAMILIES, "qbittorrent"),
        ):
            offered, unavailable = review(client, movie)
            self.assertEqual([row["label"] for row in offered], ["client", "movies"])
            self.assertEqual(unavailable, 0)
            # Spaces inside the packaged password are part of the login.
            spaced = form_secret(
                "qbittorrent",
                json.dumps({"username": "queue-user", "password": " queue-token "}),
                "",
            )
            _, unavailable = review(
                dict(client, api_key=spaced), dict(movie, label="queue-token")
            )
            self.assertEqual(unavailable, 0)
            for change in (
                {"url": movie["url"] + "/%51ueue-ToKeN"},
                {"label": "Movies QUEUE-token"},
                {"label": "Queue-user"},
                {"label": "movies.example.org", "id": "queue-token"},
                {"id": "queue-user"},
                {"label": key},
            ):
                with (
                    self.subTest(field=next(iter(change))),
                    self.assertRaises(transfer.TransferError),
                ):
                    review(dict(movie, **change), client)
            for invalid in (login, "plain-text", "e30=", "", 42):
                with self.assertRaises(transfer.TransferError):
                    review(movie, dict(client, api_key=invalid))

    def test_omitted_rows_still_exclude_every_duplicate_destination(self):
        require_setup_witness(self.base)
        folder = self.base / ".dumb-setup"
        plan = "d" * 32
        movie = dict(
            id="movies", service_key="radarr", url="https://movies.example.org/base"
        )
        other = dict(
            id="other",
            service_key="sonarr",
            url="https://MOVIES.example.org:443/b%61se/",
            allow_private=True,
            verify_tls=False,
        )
        unique = dict(
            id="unique", service_key="sonarr", url="https://unique.example.org"
        )
        for label in ("See https://other.example.org/?token=private", 42, "bad\nlabel"):
            for reverse in (False, True):
                with self.subTest(label=label, reverse=reverse):
                    rows = [movie, dict(other, label=label), unique]
                    if reverse:
                        rows.reverse()
                    payload = {
                        "arrangement": {"values": {"setup::external_arrs": rows}}
                    }
                    self.publish(folder, plan, payload)
                    with patch.object(transfer, "SETUP_DIRECTORY", folder):
                        offered, unavailable = transfer.setup_definitions(
                            self.manager, plan
                        )
                    self.assertEqual([item["url"] for item in offered], [unique["url"]])
                    self.assertEqual(unavailable, 2)

    def test_redacted_entries_do_not_hide_other_connections(self):
        require_setup_witness(self.base)
        directory = self.base / ".dumb-setup"
        plan = "d" * 32
        movie = dict(
            id="movies",
            url="https://media.example.org",
            service_key="radarr",
            label="media.example.org",
        )
        for invalid in (
            {"url": "https://series.example.org/#/queue"},
            {"url": "https://series.example.org/?query=private"},
            {"label": "See https://series.example.org/?token=private"},
        ):
            other = {
                "id": "two",
                "url": "https://series.example.org",
                "service_key": "sonarr",
                **invalid,
            }
            payload = {
                "arrangement": {"values": {"setup::external_arrs": [movie, other]}}
            }
            self.publish(directory, plan, payload)
            with patch.object(transfer, "SETUP_DIRECTORY", directory):
                offered, unavailable = transfer.setup_definitions(self.manager, plan)
            self.assertEqual(unavailable, 1)
            self.assertEqual([item["label"] for item in offered], ["movies"])

    def test_redacted_row_must_still_match_its_unredacted_flags(self):
        require_setup_witness(self.base)
        folder = self.base / ".dumb-setup"
        plan = "d" * 32
        rows = [
            dict(id="movies", url="https://movies.example.org", service_key="radarr"),
            dict(
                id="other",
                url="https://series.example.org/#/list",
                service_key="sonarr",
                allow_private=False,
            ),
        ]
        payload = {"arrangement": {"values": {"setup::external_arrs": rows}}}
        self.publish(folder, plan, payload)
        from utils.arrangement_state import SetupStore

        store = SetupStore(folder)
        self.addCleanup(store.close)
        with store.state_lock():
            record = store.read("inputs", plan)
            record["payload"]["arrangement"]["values"]["setup::external_arrs"][1][
                "allow_private"
            ] = True
            store.write("inputs", plan, record)
        with (
            patch.object(transfer, "SETUP_DIRECTORY", folder),
            self.assertRaises(transfer.TransferError),
        ):
            transfer.setup_definitions(self.manager, plan)

    def test_asgi_contract(self):
        run = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_external_transfer"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    from fastapi import FastAPI
    from tests.test_notice_preferences_api import AsgiClient
    from api.routers import external_transfer as routes
    from utils.auth import create_access_token
    from utils.auth_config import AuthConfigManager, User
    from utils import external_connection_policy as policy

    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        for name in ("registry", "credentials"):
            (root / name).mkdir(mode=0o700)
        policy.ROOT = root
        policy.check_storage = lambda: None
        settings = root / "access.json"
        settings.write_text(
            '{"version":1,"inspect":["local:reader"],"manage":["local:manager"]}'
        )
        settings.chmod(0o600)
        transfer.SETUP_DIRECTORY = root / ".dumb-setup"
        app = FastAPI()
        app.include_router(routes.transfer_router)
        client = AsgiClient(app)
        os.environ["DUMB_AUTH_CONFIG_PATH"] = str(root / "users.json")
        auth = AuthConfigManager()
        auth.config.enabled = True
        auth.config.mode = "local"
        auth.config.users = [
            User(username=name, password="fixture") for name in ("reader", "manager")
        ]
        auth.save_config()

        def post(path, *, json, user="manager"):
            return client.post(
                path,
                json=json,
                headers={"Authorization": "Bearer " + create_access_token(user)},
            )

        body = {"passphrase": "synthetic test passphrase"}
        assert client.post("/export", json=body).status_code == 401
        assert post("/export", json=body, user="reader").status_code == 403
        assert post("/setup", json={"plan_id": "a" * 32}).status_code == 404
        from utils.arrangement_state import SetupStore

        plan = "a" * 32
        source = dict(
            id="movies", service_key="radarr", url="https://movies.example.org"
        )
        unavailable = dict(id="later", service_key="sonarr", api_key="sealed-key")
        items = [source, unavailable]
        payload = {"arrangement": {"values": {"setup::external_arrs": items}}}
        TransferTests.publish(transfer.SETUP_DIRECTORY, plan, payload)
        selected = post("/setup", json={"plan_id": plan})
        try:
            require_setup_witness(transfer.SETUP_DIRECTORY)
        except unittest.SkipTest:
            assert selected.status_code == 422 and "connections" not in selected.json()
        else:
            assert selected.status_code == 200 and selected.json()["unavailable"] == 1
            assert len(selected.json()["connections"]) == 1
        assert "sealed-key" not in selected.text
        store = SetupStore(transfer.SETUP_DIRECTORY, existing_only=True)
        try:
            with store.state_lock():
                busy = post("/setup", json={"plan_id": plan})
                assert busy.status_code == 409 and "busy" in busy.json()["detail"]
                assert "no-store" in busy.headers["cache-control"]
        finally:
            store.close()
        source["url"] += "/%73ealed-key"
        TransferTests.publish(transfer.SETUP_DIRECTORY, plan, payload)
        refused = post("/setup", json={"plan_id": plan})
        assert refused.status_code == 422 and "ealed-key" not in refused.text
        result = post("/export", json=body)
        assert (
            result.status_code == 200 and "no-store" in result.headers["cache-control"]
        )
        restored = post("/restore", json={**body, **result.json()})
        assert restored.json() == {"connections": []}
        assert (
            post("/restore", json={**body, "archive": "not-an-archive"}).status_code
            == 422
        )
        assert post("/export", json={"passphrase": "too short"}).status_code == 422
        assert not any((root / "registry").iterdir())

        # A real, valid archive can exceed the generic connection request cap.
        registry = ExternalRegistry(root / "registry")
        for index in range(32):
            row = registry.register(
                "sonarr",
                f"Series {index}",
                f"https://archive{index}.example.org/" + "x" * 1980,
            )
            manager = ExternalAccess(True, True, manage=True)
            CredentialStore(root / "credentials").create(
                manager, row.id, row.revision, "unique-fixture-key"
            )
        archive = post("/export", json=body).json()["archive"]
        CredentialStore(root / "credentials").ensure_revoked(
            manager, row.id, row.revision
        )
        blocked = post("/export", json=body)
        assert blocked.status_code == 409 and "archive" not in blocked.json()
        assert "unique-fixture-key" not in blocked.text
        assert 32768 < len(archive) < transfer.MAX_ARCHIVE
        restored = post("/restore", json={**body, "archive": archive})
        assert restored.status_code == 200
        assert len(restored.json()["connections"]) == 32
        assert (
            post(
                "/restore",
                json={**body, "archive": "x" * (transfer.MAX_ARCHIVE + 8192)},
            ).status_code
            == 413
        )

        def disable_account(*args):
            auth.config.users[1].disabled = True
            auth.save_config()
            return [{"label": "private-marker"}]

        with patch.object(routes, "restore_definitions", side_effect=disable_account):
            denied = post("/restore", json={**body, "archive": archive})
        assert denied.status_code == 401 and "private-marker" not in denied.text
        auth.config.users[1].disabled = False
        auth.save_config()

        # Exercise exclusive access during derivation, not just a mocked flag.
        def change_policy(*args):
            with routes._authorized("local:manager"):
                settings.write_text(
                    '{"version":1,"inspect":["local:manager"],"manage":[]}'
                )
            return []

        with patch.object(routes, "restore_definitions", side_effect=change_policy):
            denied = post("/restore", json={**body, "archive": archive})
        assert denied.status_code == 403
        assert "connections" not in denied.json()
