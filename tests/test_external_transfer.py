import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from utils import external_transfer as transfer
from utils.external_credentials import ExternalAccess, AccessDenied
from utils.external_registry import ExternalRegistry


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.store = ExternalRegistry(self.base)
        self.manager = ExternalAccess(True, True, manage=True)
        self.password = "example transfer passphrase"

    def test_authenticated_archive_has_only_reviewable_definitions(self):
        row = self.store.register(
            "sonarr", "Series", "https://media.example.org/tv", allow_private=True
        )
        first = transfer.export_definitions(self.manager, self.store, self.password)
        second = transfer.export_definitions(self.manager, self.store, self.password)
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

    def test_denial_before_store_and_passphrase_processing(self):
        user = ExternalAccess(True, True, inspect=True)
        with (
            patch.object(self.store, "list", side_effect=AssertionError),
            patch.object(transfer, "_cipher", side_effect=AssertionError),
        ):
            with self.assertRaises(AccessDenied):
                transfer.export_definitions(user, self.store, self.password)
            with self.assertRaises(AccessDenied):
                transfer.restore_definitions(user, "abc", self.password)
            with self.assertRaises(AccessDenied):
                transfer.setup_definitions(user, "a" * 32)

    def test_setup_read_has_no_initialization_or_credential_transfer(self):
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
            before = path.read_bytes()
            # Setup publishes private inputs before its public plan. A crash
            # between the two writes must not make orphan inputs adoptable.
            with self.assertRaises(FileNotFoundError):
                transfer.setup_definitions(self.manager, plan)
            manifest = directory / f"plan-{plan}.json"
            manifest.write_text(json.dumps({"plan_id": "b" * 32}))
            manifest.chmod(0o600)
            with self.assertRaises(transfer.TransferError):
                transfer.setup_definitions(self.manager, plan)
            manifest.write_text(json.dumps({"plan_id": plan}))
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
            path.write_text(json.dumps({"payload": payload}))
            with self.assertRaises(transfer.TransferError):
                transfer.setup_definitions(self.manager, plan)
            directory.chmod(0o750)
            with self.assertRaises(PermissionError):
                transfer.setup_definitions(self.manager, plan)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o750)

    def test_mixed_setup_normalizes_labels_and_checks_every_secret(self):
        folder = self.base / ".dumb-setup"
        folder.mkdir(mode=0o700)
        plan = "c" * 32
        path = folder / f"inputs-{plan}.json"
        manifest = folder / f"plan-{plan}.json"
        manifest.write_text(json.dumps({"plan_id": plan}))
        manifest.chmod(0o600)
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
            path.write_text(json.dumps({"payload": payload}))
            path.chmod(0o600)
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
            for field in ("url", "label"):
                previous = first[field]
                first[field] += "third-key"
                with self.assertRaises(transfer.TransferError):
                    review()
                first[field] = previous
            second["url"] = first["url"] + "/"
            with self.assertRaises(transfer.TransferError):
                review()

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
        app.dependency_overrides[routes._principal] = lambda: "local:reader"
        body = {"passphrase": "synthetic test passphrase"}
        assert client.post("/export", json=body).status_code == 403
        app.dependency_overrides[routes._principal] = lambda: "local:manager"
        assert client.post("/setup", json={"plan_id": "a" * 32}).status_code == 404
        result = client.post("/export", json=body)
        assert (
            result.status_code == 200 and "no-store" in result.headers["cache-control"]
        )
        restored = client.post("/restore", json={**body, **result.json()})
        assert restored.json() == {"connections": []}
        assert (
            client.post(
                "/restore", json={**body, "archive": "not-an-archive"}
            ).status_code
            == 422
        )
        assert (
            client.post("/export", json={"passphrase": "too short"}).status_code == 422
        )
        assert not any((root / "registry").iterdir())

        # A real, valid archive can exceed the generic connection request cap.
        registry = ExternalRegistry(root / "registry")
        for index in range(32):
            registry.register(
                "sonarr",
                f"Series {index}",
                f"https://archive{index}.example.org/" + "x" * 1980,
            )
        archive = client.post("/export", json=body).json()["archive"]
        assert 32768 < len(archive) < transfer.MAX_ARCHIVE
        restored = client.post("/restore", json={**body, "archive": archive})
        assert restored.status_code == 200
        assert len(restored.json()["connections"]) == 32
        assert (
            client.post(
                "/restore",
                json={**body, "archive": "x" * (transfer.MAX_ARCHIVE + 8192)},
            ).status_code
            == 413
        )

        # Exercise exclusive access during derivation, not just a mocked flag.
        def change_policy(*args):
            with routes._authorized("local:manager"):
                settings.write_text(
                    '{"version":1,"inspect":["local:manager"],"manage":[]}'
                )
            return []

        with patch.object(routes, "restore_definitions", side_effect=change_policy):
            denied = client.post("/restore", json={**body, "archive": archive})
        assert denied.status_code == 403
        assert "connections" not in denied.json()
