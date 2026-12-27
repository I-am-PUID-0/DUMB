"""Authenticated administration, real private files and disposable probes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tests.test_notice_preferences_api import AsgiClient

BASE = "/process/external-connections/admin"


class ExternalAdministrationTests(unittest.TestCase):
    def test_real_asgi_and_workers(self):
        # Some discovery tests replace FastAPI with a partial stub.
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_external_admin"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=50,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    from fastapi import FastAPI
    from api.routers.external_admin import external_admin_router
    from api.routers.external_connections import external_connections_router
    from api.routers.external_mappings import external_mappings_router
    from utils.external_credentials import CredentialStore, ExternalAccess
    from utils import external_connection_policy as policy
    from utils import external_admin as admin
    from utils import external_storage_probe as probe
    from utils import infinidysk_migration_admission as admission
    from utils.auth import create_access_token
    from utils.auth_config import AuthConfigManager, User
    from utils.external_registry import ExternalRegistry

    class Cases(unittest.TestCase):
        def setUp(self):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.base = Path(tmp.name)
            self.root = self.base / "private"
            self.root.mkdir(mode=0o700)
            for name in ("registry", "credentials"):
                (self.root / name).mkdir(mode=0o700)
            self.enterContext(
                patch.dict(
                    os.environ, {"DUMB_AUTH_CONFIG_PATH": str(self.base / "users.json")}
                )
            )
            self.enterContext(patch.object(policy, "ROOT", self.root))
            self.enterContext(patch.object(policy, "check_storage"))
            for blocker in (
                "_installation_blocked",
                "infinidysk_namespace_migration_active",
                "infinidysk_v2_jobs_active",
            ):
                self.enterContext(patch.object(admission, blocker, return_value=False))
            self.enterContext(patch.dict(admin._REVIEWS, {}, clear=True))
            self.auth = AuthConfigManager()
            self.auth.config.enabled = True
            self.auth.config.mode = "local"
            self.auth.config.users = [
                User(username=name, password="unused-fixture-hash")
                for name in ("operator", "second", "manager", "reader")
            ]
            self.auth.save_config()
            app = FastAPI()
            app.include_router(
                external_connections_router, prefix="/process/external-connections"
            )
            app.include_router(external_admin_router, prefix=BASE)
            app.include_router(
                external_mappings_router, prefix="/process/external-connections"
            )
            self.client = AsgiClient(app)
            self.grants = {
                "version": 1,
                "inspect": ["local:reader"],
                "manage": ["local:operator", "local:second", "local:manager"],
            }
            self.src = self.base / "incoming"
            self.dst = self.base / "library"
            self.src.mkdir()
            self.dst.mkdir()
            self.rules = {
                "version": 1,
                "admins": ["local:operator", "local:second"],
                "roots": [str(self.src), str(self.dst), "/incoming", "/client/done"],
            }
            self.inventory = {
                "version": 1,
                "locations": [
                    {
                        "id": "downloads",
                        "label": "Incoming",
                        "kind": "downloads",
                        "controller_path": str(self.src),
                        "views": [],
                    },
                    {
                        "id": "library",
                        "label": "Final",
                        "kind": "library",
                        "controller_path": str(self.dst),
                        "views": [],
                    },
                ],
            }
            self.write("access", self.grants)
            self.write("admin", self.rules)
            self.registry = ExternalRegistry(self.root / "registry")

        def write(self, name, data):
            path = self.root / (name + ".json")
            path.write_text(json.dumps(data))
            path.chmod(0o600)
            return path

        def call(
            self,
            path="",
            *,
            body=None,
            raw=None,
            principal="operator",
            tag=None,
            expected=200,
        ):
            headers = {}
            if principal:
                headers["Authorization"] = "Bearer " + create_access_token(principal)
            if tag is not None:
                headers["If-Match"] = '"' + tag + '"'
            if raw is not None:
                headers["Content-Type"] = "application/json"
            response = self.client.request(
                "POST" if path else "GET",
                BASE + path,
                headers=headers,
                json=body,
                content=raw,
            )
            self.assertEqual(response.status_code, expected, response.text)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            for hidden in (
                "private-marker",
                "media.example.org",
                "probe_uid",
                "probe_gid",
            ):
                self.assertNotIn(hidden, response.text)
            return response.json()

        def preview(self, kind, document, tag, **options):
            return self.call(
                "/" + kind + "/preview", tag=tag, body={"document": document}, **options
            )

        def save(self, kind, document):
            tag = self.call()["revision"]
            review = self.preview(kind, document, tag)
            return self.call("/" + kind, tag=tag, body={**review, "consent": True})

        def test_authorization_and_host_policy_precede_inventory(self):
            with patch.object(policy, "policy_directory", side_effect=AssertionError):
                self.call(principal=None, expected=401)
                self.auth.config.enabled = False
                self.auth.save_config()
                self.call(expected=403)
                self.auth.config.enabled = True
                self.auth.save_config()
            with patch.object(ExternalRegistry, "list", side_effect=AssertionError):
                for actor in ("reader", "manager"):
                    self.call(principal=actor, expected=403)
                    self.preview(
                        "access", self.grants, "wrong", principal=actor, expected=403
                    )
                bootstrap = self.root / "admin.json"
                bootstrap.chmod(0o644)
                self.call(expected=503)
                bootstrap.unlink()
                self.call(expected=403)
                bootstrap.symlink_to(self.root / "access.json")
                self.call(expected=503)
            self.assertEqual(
                json.loads((self.root / "access.json").read_text()), self.grants
            )

        def test_preview_only_exact_consent_and_reload(self):
            before = self.call()
            self.assertEqual(before["access"]["mappings"], [])
            self.assertEqual(before["storage"], {"version": 1, "locations": []})
            self.assertFalse(before["allow_probes"])
            tag = before["revision"]
            proposed = {**self.grants, "activity": ["local:manager"]}
            self.preview("access", proposed, None, expected=428)
            self.preview("access", proposed, "stale", expected=412)
            review = self.preview("access", proposed, tag)
            self.assertEqual(self.call(), before)
            body = {**review, "consent": True}
            self.call("/access", body={**body, "consent": 1}, tag=tag, expected=422)
            self.call("/access", body=body, principal="second", tag=tag, expected=409)
            self.call(
                "/access", body={**body, "document": self.grants}, tag=tag, expected=409
            )
            after = self.call("/access", body=body, tag=tag)
            self.assertNotEqual(after["revision"], tag)
            self.assertEqual(self.call(), after)
            self.assertEqual(after["access"], review["document"])
            self.call("/access", body=body, tag=tag, expected=412)
            self.call("/access", body=body, tag=after["revision"], expected=409)
            self.assertEqual(
                json.loads((self.root / "access.previous.json").read_text()),
                self.grants,
            )
            for filename in ("access", "access.previous"):
                self.assertEqual(
                    stat.S_IMODE((self.root / (filename + ".json")).stat().st_mode),
                    0o600,
                )
            self.assertEqual(
                json.loads((self.root / "admin.json").read_text()), self.rules
            )

        def test_no_browser_self_grant_lockout_or_bootstrap_replacement(self):
            tag = self.call()["revision"]
            for document in (
                {**self.grants, "manage": []},
                {**self.grants, "manage": ["local:operator"]},
                {**self.grants, "mappings": ["local:operator"]},
                {**self.grants, "activity": ["local:second"]},
                {**self.grants, "inspect": ["local:operator"]},
            ):
                self.preview("access", document, tag, expected=403)
            for document in (
                {**self.grants, "inspect": ["local:*"]},
                {**self.grants, "manage": ["local:manager"] * 2},
                {**self.grants, "admin": ["local:manager"]},
                {**self.grants, "inspect": ["oidc:" + "a" * 16384]},
            ):
                self.preview("access", document, tag, expected=422)
            self.preview("admin", self.rules, tag, expected=422)
            self.assertEqual(tag, self.call()["revision"])

        def test_expiration_policy_change_and_exclusive_lock(self):
            tag = self.call()["revision"]
            with patch.object(admin, "time", monotonic=Mock(return_value=1)):
                result = self.preview("access", self.grants, tag)
            with patch.object(admin, "time", monotonic=Mock(return_value=301)):
                self.call(
                    "/access", body={**result, "consent": True}, tag=tag, expected=409
                )
            with policy.policy_directory() as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                self.call(expected=409)
            self.write("admin", {**self.rules, "roots": []})
            self.preview("access", self.grants, tag, expected=412)
            self.write("admin", {**self.rules, "admins": ["local:second"]})
            self.call(expected=403)

        def test_storage_roots_and_external_identity_checked_at_review_and_apply(self):
            row = self.registry.register(
                "radarr", "Library", "https://media.example.org"
            )
            tag = self.call()["revision"]
            target = {
                "provider": "external_api",
                "service_key": "radarr",
                "key": row.id,
                "revision": row.revision,
                "path": "/incoming",
            }
            local = {
                "provider": "local",
                "service_key": "sabnzbd",
                "key": "Primary",
                "path": "/client/done",
            }
            self.inventory["locations"][0]["views"] = [target, local]
            for edit in (
                {"revision": uuid4().hex},
                {"service_key": "sonarr"},
                {"path": "/incoming/child"},
                {"key": uuid4().hex},
            ):
                document = deepcopy(self.inventory)
                document["locations"][0]["views"][0].update(edit)
                self.preview("storage", document, tag, expected=422)
            for path in (str(self.src) + "/child", "/config", "/incoming/../other"):
                document = deepcopy(self.inventory)
                document["locations"][0]["controller_path"] = path
                self.preview("storage", document, tag, expected=422)
            preview = self.preview("storage", self.inventory, tag)
            self.assertFalse((self.root / "storage.json").exists())
            self.registry.rename(row.id, row.revision, "Changed")
            self.call(
                "/storage", tag=tag, body={**preview, "consent": True}, expected=412
            )
            self.assertFalse((self.root / "storage.json").exists())

        def test_concurrent_replacements_have_one_winner(self):
            tag = self.call()["revision"]
            reviews = [
                self.preview("storage", doc, tag)
                for doc in (self.inventory, {"version": 1, "locations": []})
            ]

            def commit(review):
                response = self.client.request(
                    "POST",
                    BASE + "/storage",
                    headers={
                        "Authorization": "Bearer " + create_access_token("operator"),
                        "If-Match": '"' + tag + '"',
                    },
                    json={**review, "consent": True},
                )
                return response.status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = sorted(pool.map(commit, reviews))
            self.assertIn(results, ([200, 409], [200, 412]))
            self.assertEqual(
                json.loads((self.root / "storage.previous.json").read_text()),
                {"version": 1, "locations": []},
            )
            self.assertEqual(
                self.call()["storage"],
                json.loads((self.root / "storage.json").read_text()),
            )

        def test_failed_publication_preserves_previous_and_reports_uncertainty(self):
            current = self.root / "access.json"
            previous = self.write(
                "access.previous", {**self.grants, "mappings": ["local:manager"]}
            )
            predecessor = previous.read_bytes()
            pending = self.root / "access.pending.json"
            old = current.read_bytes()
            replace = os.replace

            def interrupt(src, dst, **kwargs):
                if dst == "access.json":
                    raise OSError("private-marker")
                replace(src, dst, **kwargs)

            proposal = {**self.grants, "activity": ["local:manager"]}
            tag = self.call()["revision"]
            review = self.preview("access", proposal, tag)
            with patch("os.replace", side_effect=interrupt):
                self.call(
                    "/access", tag=tag, body={**review, "consent": True}, expected=503
                )
            self.assertEqual(current.read_bytes(), old)
            self.assertEqual(previous.read_bytes(), predecessor)
            self.assertFalse(pending.exists())
            self.assertFalse(list(self.root.glob(".admin-*")))
            tag = self.call()["revision"]
            review = self.preview("access", proposal, tag)
            sync = os.fsync

            def fail_after_publish(fd):
                if current.read_bytes() != old:
                    raise OSError("private-marker")
                sync(fd)

            with patch("os.fsync", side_effect=fail_after_publish):
                result = self.call(
                    "/access", tag=tag, body={**review, "consent": True}, expected=503
                )
                self.assertIn("uncertain", result["detail"])
                self.call(expected=503)
            self.assertEqual(self.call()["access"], review["document"])
            self.assertEqual(previous.read_bytes(), predecessor)
            self.assertEqual(pending.read_bytes(), old)

        def test_promotion_failure_preserves_both_recovery_generations(self):
            initial = (self.root / "access.json").read_bytes()
            second = self.save("access", {**self.grants, "activity": ["local:manager"]})
            second_bytes = (self.root / "access.json").read_bytes()
            preview = self.preview("access", self.grants, second["revision"])
            replace = os.replace

            def fail_promotion(src, dst, **options):
                if dst == "access.previous.json":
                    raise OSError("private-marker")
                replace(src, dst, **options)

            with patch("os.replace", side_effect=fail_promotion):
                result = self.call(
                    "/access",
                    body={**preview, "consent": True},
                    tag=second["revision"],
                    expected=503,
                )
                self.assertIn("uncertain", result["detail"])
            active = self.call()
            self.assertEqual(active["access"], preview["document"])
            self.assertEqual((self.root / "access.previous.json").read_bytes(), initial)
            pending = self.root / "access.pending.json"
            self.assertEqual(pending.read_bytes(), second_bytes)
            next_review = self.preview("access", self.grants, active["revision"])
            self.call(
                "/access",
                body={**next_review, "consent": True},
                tag=active["revision"],
                expected=503,
            )
            self.assertEqual(pending.read_bytes(), second_bytes)

        def test_backup_sync_failure_fences_later_publication(self):
            active = self.root / "access.json"
            backup = self.root / "access.previous.json"
            pending = self.root / "access.pending.json"
            predecessor = active.read_bytes()
            proposal = {**self.grants, "activity": ["local:manager"]}
            tag = self.call()["revision"]
            review = self.preview("access", proposal, tag)
            sync = os.fsync

            def fail_after_backup(fd):
                if backup.exists() and os.path.samestat(os.fstat(fd), self.root.stat()):
                    raise OSError("private-marker")
                sync(fd)

            with patch("os.fsync", side_effect=fail_after_backup):
                result = self.call(
                    "/access", tag=tag, body={**review, "consent": True}, expected=503
                )
                self.assertIn("uncertain", result["detail"])
            self.assertEqual(backup.read_bytes(), predecessor)
            revision = self.call()["revision"]
            retry = self.preview("access", self.grants, revision)
            self.call(
                "/access",
                tag=revision,
                body={**retry, "consent": True},
                expected=503,
            )
            self.assertEqual(pending.read_bytes(), predecessor)
            self.assertEqual(backup.read_bytes(), predecessor)
            self.assertEqual(json.loads(active.read_bytes()), review["document"])

        def test_interrupted_detach_preserves_the_referenced_enrollment(self):
            row = self.registry.register(
                "radarr", "Library", "https://media.example.org"
            )
            access = ExternalAccess(auth_enabled=True, session_valid=True, manage=True)
            store = CredentialStore(self.root / "credentials")
            store.create(access, row.id, row.revision, "private-marker")
            self.write("access", {**self.grants, "mappings": ["local:operator"]})
            self.inventory["locations"][0]["views"].append(
                {
                    "provider": "external_api",
                    "service_key": row.service_key,
                    "key": row.id,
                    "revision": row.revision,
                    "path": "/incoming",
                }
            )
            self.write("storage", self.inventory)
            tag = self.call()["revision"]
            review = self.preview("storage", {"version": 1, "locations": []}, tag)
            replace = os.replace

            def interrupt(src, dst, **kwargs):
                if dst == "storage.previous.json":
                    raise OSError("private-marker")
                replace(src, dst, **kwargs)

            with patch("os.replace", side_effect=interrupt):
                self.call(
                    "/storage", tag=tag, body={**review, "consent": True}, expected=503
                )
            self.assertEqual(self.call()["storage"]["locations"], [])
            pending = self.root / "storage.pending.json"
            self.assertEqual(json.loads(pending.read_bytes()), self.inventory)
            target = "/process/external-connections/" + row.id
            headers = {
                "Authorization": "Bearer " + create_access_token("operator"),
                "If-Match": '"' + row.revision + '"',
                "X-DUMB-Confirm": "disconnect",
            }
            options = self.client.request("GET", target + "/mappings", headers=headers)
            self.assertEqual(options.status_code, 200)
            self.assertEqual(options.json(), {"options": []})
            with patch(
                "api.routers.external_mappings._reviews", side_effect=AssertionError
            ):
                for action in ("preview", "apply"):
                    body = dict(
                        storage_id="downloads",
                        producer_key="Primary",
                        producer_family="sabnzbd",
                        client_id=1,
                    )
                    if action == "apply":
                        body.update(confirmation="unused", consent=True)
                    response = self.client.request(
                        "POST",
                        target + "/mappings/" + action,
                        headers=headers,
                        json=body,
                    )
                    self.assertEqual(response.status_code, 409)
            response = self.client.request("DELETE", target, headers=headers)
            self.assertEqual(response.status_code, 503)
            self.assertTrue(store.is_current(access, row.id, row.revision))
            self.assertEqual(self.registry.list(), (row,))
            pending.unlink()
            response = self.client.request("DELETE", target, headers=headers)
            self.assertEqual(response.status_code, 204)
            self.assertFalse(store.is_current(access, row.id, row.revision))

        def test_lost_fence_retirement_cannot_undo_a_committed_pair(self):
            pending = self.root / "access.pending.json"
            backup = self.root / "access.previous.json"
            original = (self.root / "access.json").read_bytes()
            sync = os.fsync
            barriers = []

            def fail_retirement(fd):
                if backup.exists() and os.path.samestat(os.fstat(fd), self.root.stat()):
                    barriers.append(pending.exists())
                    if not pending.exists():
                        raise OSError("private-marker")
                sync(fd)

            with patch("os.fsync", side_effect=fail_retirement):
                saved = self.save(
                    "access", {**self.grants, "activity": ["local:manager"]}
                )
            self.assertEqual(barriers, [True, False])
            self.assertEqual(self.call(), saved)
            self.assertEqual(backup.read_bytes(), original)
            # Simulate a restart where only the pending unlink was lost.
            self.write("access.pending", self.grants)
            tag = saved["revision"]
            review = self.preview("access", self.grants, tag)
            self.call(
                "/access", tag=tag, body={**review, "consent": True}, expected=503
            )
            self.assertEqual(self.call(), saved)
            self.assertEqual(backup.read_bytes(), original)

        def test_success_uses_reviewed_response_without_another_inventory_read(self):
            tag = self.call()["revision"]
            preview = self.preview("storage", self.inventory, tag)
            with patch.object(
                ExternalRegistry,
                "list",
                side_effect=[(), AssertionError("second lookup")],
            ) as read:
                saved = self.call(
                    "/storage", body={**preview, "consent": True}, tag=tag
                )
                read.assert_called_once()
            self.assertEqual(saved, self.call())

        def test_near_limit_storage_document_fits_confirmation_envelope(self):
            path = "/" + "/".join(["x" * 248] * 16)
            self.write(
                "admin", {**self.rules, "roots": [str(self.src), str(self.dst), path]}
            )
            data = self.inventory
            location = data["locations"][0]
            location["views"] = [
                {
                    "provider": "local",
                    "service_key": "sabnzbd",
                    "key": str(i),
                    "path": path,
                }
                for i in range(64)
            ]
            padding = 262100 - len(admin._encode(data))
            self.assertGreater(padding, 0)
            for view in location["views"]:
                n = min(110, padding)
                view["key"] += "x" * n
                padding -= n
            self.assertEqual(len(admin._encode(data)), 262100)
            tag = self.call()["revision"]
            preview = self.call(
                "/storage/preview", raw=admin._encode({"document": data}), tag=tag
            )
            payload = admin._encode({**preview, "consent": True})
            self.assertGreater(len(payload), 262144)
            saved = self.call("/storage", raw=payload, tag=tag)
            self.assertEqual(saved, self.call())
            location["label"] = "X" * 120
            self.call(
                "/storage/preview",
                raw=admin._encode({"document": data}),
                tag=saved["revision"],
                expected=422,
            )

        def test_probe_wait_does_not_hold_policy_lock_or_publish_stale_results(self):
            self.write(
                "admin",
                {
                    **self.rules,
                    "allow_probes": True,
                    "probe_uid": 1001,
                    "probe_gid": 1001,
                },
            )
            tag = self.save("storage", self.inventory)["revision"]
            body = {
                "source": "downloads",
                "destination": "library",
                "consent": True,
                "allow_write": False,
            }

            def concurrent_change(*args, **kwargs):
                with policy.policy_directory() as directory:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.write("admin", self.rules)
                return {"old": "private-marker"}

            with patch(
                "api.routers.external_admin.diagnose", side_effect=concurrent_change
            ):
                self.call("/diagnostics", tag=tag, body=body, expected=412)

        def test_incomplete_write_cleanup_survives_post_probe_denial(self):
            rules = {
                **self.rules,
                "allow_probes": True,
                "allow_write_probes": True,
                "probe_uid": os.geteuid() or 1001,
                "probe_gid": os.getegid() or 1001,
            }
            body = {
                "source": "downloads",
                "destination": "library",
                "consent": True,
                "allow_write": True,
            }
            self.save("storage", self.inventory)
            for revoke in (False, True):
                self.write("admin", rules)
                tag = self.call()["revision"]

                def change(*args, **kwargs):
                    current = dict(rules)
                    if revoke:
                        current["admins"] = ["local:second"]
                    self.write("admin", current)
                    return {"cleanup_complete": False, "result": "private-marker"}

                with patch("api.routers.external_admin.diagnose", side_effect=change):
                    result = self.call("/diagnostics", tag=tag, body=body, expected=503)
                    self.assertIn("cleanup", result["detail"])

        def test_probe_revalidation_preserves_cleanup_status_on_storage_errors(self):
            self.write(
                "admin",
                {
                    **self.rules,
                    "allow_probes": True,
                    "allow_write_probes": True,
                    "probe_uid": os.geteuid() or 1001,
                    "probe_gid": os.getegid() or 1001,
                },
            )
            body = dict(
                source="downloads",
                destination="library",
                consent=True,
                allow_write=True,
            )
            for document in ("storage", "registry", "access", "nested-access"):
                for complete in (True, False):
                    with self.subTest(document=document, complete=complete):
                        self.write("storage", self.inventory)
                        self.write("access", self.grants)
                        self.write(
                            "registry/external-instances",
                            {"version": 1, "services": []},
                        )
                        tag = self.call()["revision"]

                        def invalidate(*args, **kwargs):
                            path = (
                                "registry/external-instances"
                                if document == "registry"
                                else document
                            )
                            if document == "nested-access":
                                # The C decoder's nesting limit varies by interpreter.
                                decoder.loads.side_effect = RecursionError(
                                    "private-marker"
                                )
                            else:
                                self.write(path, {"bad": "private-marker"})
                            return {
                                "cleanup_complete": complete,
                                "result": "private-marker",
                            }

                        with (
                            patch.object(policy, "json", wraps=json) as decoder,
                            patch(
                                "api.routers.external_admin.diagnose",
                                side_effect=invalidate,
                            ),
                        ):
                            status = (
                                422 if complete and document == "nested-access" else 503
                            )
                            result = self.call(
                                "/diagnostics", tag=tag, body=body, expected=status
                            )
                        self.assertEqual("cleanup" in result["detail"], not complete)

        def test_only_the_two_fixed_document_pairs_can_be_published(self):
            with (
                patch.object(admin, "_replace") as replace,
                patch.object(admin.os, "unlink") as retire,
                patch.object(admin.os, "fsync"),
                patch.object(admin.os, "stat", side_effect=FileNotFoundError),
                patch.object(
                    policy, "read_private", side_effect=FileNotFoundError
                ) as read,
            ):
                for name in ("admin", "credentials", "access.previous", "storage.json"):
                    with self.assertRaises(admin.InvalidEdit):
                        admin._publish(0, name, b"previous", b"new")
                replace.assert_not_called()
                read.assert_not_called()
                for name in ("access", "storage"):
                    admin._publish(0, name, b"previous", b"new")
                    self.assertEqual(
                        [item.args[1:] for item in replace.call_args_list],
                        [
                            (name + ".pending.json", b"previous"),
                            (name + ".json", b"new"),
                            (name + ".previous.json", b"previous"),
                        ],
                    )
                    retire.assert_called_once_with(name + ".pending.json", dir_fd=0)
                    replace.reset_mock()
                    retire.reset_mock()

        def test_invalid_or_aliased_state_is_not_clobbered(self):
            prior = self.root / "storage.previous.json"
            prior.symlink_to(self.root / "admin.json")
            tag = self.call()["revision"]
            review = self.preview("storage", self.inventory, tag)
            self.call(
                "/storage", tag=tag, body={**review, "consent": True}, expected=503
            )
            self.assertFalse((self.root / "storage.json").exists())
            self.write("storage", {"other": "private-marker"})
            self.call(expected=503)

        def test_body_bounds_and_duplicate_fields(self):
            tag = self.call()["revision"]
            self.call(
                "/storage/preview",
                raw='{"document":{},"document":{}}',
                tag=tag,
                expected=422,
            )
            large = " " * 40000 + json.dumps({"document": self.inventory})
            self.call("/storage/preview", raw=large, tag=tag)
            self.call(
                "/storage/preview", raw=" " * (256 * 1024 + 513), tag=tag, expected=413
            )
            reply = self.client.request(
                "POST",
                "/process/external-connections/preview",
                content=large,
                headers={"content-type": "application/json"},
            )
            self.assertEqual(reply.status_code, 413)

        def test_diagnostic_authority_and_no_arbitrary_paths(self):
            result = self.save("storage", self.inventory)
            body = {
                "source": "downloads",
                "destination": "library",
                "allow_write": False,
                "consent": True,
            }
            with patch.object(probe, "_run", side_effect=AssertionError):
                self.call(
                    "/diagnostics", tag=result["revision"], body=body, expected=403
                )
                rules = {
                    **self.rules,
                    "allow_probes": True,
                    "probe_uid": 1001,
                    "probe_gid": 1001,
                }
                self.write("admin", rules)
                tag = self.call()["revision"]
                for edit, status in (
                    ({"source": "/not-selected"}, 422),
                    ({"allow_write": True}, 403),
                    ({"consent": False}, 422),
                    ({"probe_uid": 0}, 422),
                    ({"destination": "downloads"}, 422),
                ):
                    self.call(
                        "/diagnostics", tag=tag, body={**body, **edit}, expected=status
                    )
                self.write("admin", {**rules, "probe_uid": 0})
                self.call(expected=503)
                self.write("admin", {**rules, "roots": []})
                self.call(
                    "/diagnostics", tag=self.call()["revision"], body=body, expected=422
                )

        def test_real_isolated_readonly_and_active_probes(self):
            uid, gid = os.geteuid() or 1001, os.getegid() or 1001
            if os.geteuid() == 0:
                self.base.chmod(0o755)
                for path in (self.src, self.dst):
                    os.chown(path, uid, gid)
            elif set(os.getgroups()) - {gid}:
                self.skipTest(
                    "An unprivileged caller cannot remove supplemental groups."
                )
            self.write(
                "admin",
                {
                    **self.rules,
                    "allow_probes": True,
                    "allow_write_probes": True,
                    "probe_uid": uid,
                    "probe_gid": gid,
                },
            )
            tag = self.save("storage", self.inventory)["revision"]
            prior = self.src / "existing.txt"
            prior.write_text("untouched")
            for active in (False, True):
                body = {
                    "source": "downloads",
                    "destination": "library",
                    "allow_write": active,
                    "consent": True,
                }
                result = self.call("/diagnostics", tag=tag, body=body)
                self.assertEqual(result["scope"], "controller_namespace")
                self.assertTrue(result["cleanup_complete"])
                self.assertEqual(result["source"]["directory"], "verified")
                for field in ("hardlink", "symlink"):
                    self.assertEqual(result[field], "verified" if active else "unknown")
                self.assertEqual(list(self.src.iterdir()), [prior])
                self.assertEqual(list(self.dst.iterdir()), [])
                self.assertEqual(prior.read_text(), "untouched")

        def test_probe_timeout_does_not_start_another_until_reaped(self):
            child = Mock()
            child.communicate.side_effect = subprocess.TimeoutExpired("worker", 6)
            child.poll.return_value = None
            reaping, exited = Event(), Event()

            def wait(timeout=None):
                if timeout is not None:
                    self.assertEqual(timeout, 0.25)
                    raise subprocess.TimeoutExpired("worker", timeout)
                reaping.set()
                if not exited.wait(5):
                    raise AssertionError("Child exit was never signaled")

            child.wait.side_effect = wait
            with patch.object(probe, "_start", return_value=child) as launch:
                try:
                    with self.assertRaises(probe.ProbeUnavailable):
                        probe._run(1001, 1001, b"[]")
                    self.assertTrue(reaping.wait(2))
                    self.assertTrue(admission.infinidysk_external_mutation_active())
                    with self.assertRaises(probe.ProbeUnavailable):
                        probe._run(1001, 1001, b"[]")
                    child.kill.assert_called_once()
                    launch.assert_called_once()
                    child.stdout.close.assert_called_once()
                finally:
                    exited.set()
                self.assertTrue(probe._BUSY.acquire(timeout=2))
                probe._BUSY.release()
            self.assertFalse(admission.infinidysk_external_mutation_active())
            with self.assertRaises(probe.ProbeUnavailable):
                probe._checked({"unexpected": "private-marker"})

        def test_reaper_start_failure_recovers_after_child_exit(self):
            stalled, retry = Mock(), Mock()
            stalled.poll.return_value = None
            stalled.communicate.side_effect = subprocess.TimeoutExpired("worker", 6)
            stalled.wait.side_effect = subprocess.TimeoutExpired("worker", 0.25)
            retry.communicate.return_value = (b"{}", None)
            retry.poll.return_value = retry.returncode = 0
            with (
                patch.object(probe, "_start", side_effect=[stalled, retry]) as launch,
                patch.object(probe.threading.Thread, "start", side_effect=RuntimeError),
            ):
                for _ in range(2):
                    with self.assertRaises(probe.ProbeUnavailable):
                        probe._run(1001, 1001, b"[]")
                    self.assertTrue(admission.infinidysk_external_mutation_active())
                launch.assert_called_once()
                stalled.poll.return_value = -9
                self.assertEqual(probe._run(1001, 1001, b"[]"), {})
                self.assertEqual(launch.call_count, 2)
            self.assertFalse(admission.infinidysk_external_mutation_active())

        def test_probe_admission_denial_and_launch_failure_leave_no_reservation(self):
            with patch.object(probe, "_start", side_effect=OSError) as launch:
                with patch.object(
                    admission,
                    "infinidysk_namespace_migration_active",
                    return_value=True,
                ):
                    with self.assertRaises(probe.ProbeUnavailable):
                        probe._run(1001, 1001, b"[]")
                    launch.assert_not_called()
                with self.assertRaises(probe.ProbeUnavailable):
                    probe._run(1001, 1001, b"[]")
                launch.assert_called_once()
            self.assertFalse(admission.infinidysk_external_mutation_active())

    unittest.main(defaultTest="Cases")
