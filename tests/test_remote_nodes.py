"""End-to-end ASGI to a real, pinned test agent using disposable credentials."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class NodeApiTests(unittest.TestCase):
    def test_private_router(self):
        run = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_remote_nodes"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    from fastapi import FastAPI
    from api.routers import remote_nodes as nodes
    from tests.agent_fixture import pair, running, write
    from tests.test_notice_preferences_api import AsgiClient
    from utils import external_connection_policy as policy

    class Cases(unittest.TestCase):
        def setUp(self):
            scratch = tempfile.TemporaryDirectory()
            self.addCleanup(scratch.cleanup)
            self.base = Path(scratch.name)
            self.host, controller = pair(self.base)
            self.root = self.base / "policy"
            self.root.mkdir(mode=0o700)
            for name in ("registry", "credentials", "nodes"):
                (self.root / name).mkdir(mode=0o700)
            self.peer = self.root / "nodes" / "test"

            self.enterContext(patch.object(policy, "ROOT", self.root))
            self.enterContext(patch.object(policy, "check_storage"))
            write(
                self.root / "access.json",
                {
                    "version": 1,
                    "inspect": ["local:reader", "local:other"],
                    "manage": ["local:manager"],
                },
            )
            self.target = {
                "id": "shared",
                "kind": "storage",
                "actions": ["visibility", "probe"],
            }
            self.node = {
                "id": "test",
                "inspect": ["local:reader"],
                "manage": ["local:manager"],
                "targets": [self.target],
            }
            self.save()
            write(
                self.host / "grants.json",
                {
                    "version": 1,
                    "targets": [
                        dict(self.target, source="source", destination="library")
                    ],
                },
            )
            for name in ("source", "library"):
                (self.base / name).mkdir()
            write(
                self.host / "storage.json",
                {
                    "version": 1,
                    "locations": [
                        dict(
                            id=name,
                            label=name,
                            kind="library",
                            controller_path=str(self.base / name),
                            views=[],
                        )
                        for name in ("source", "library")
                    ],
                },
            )
            self.server = self.enterContext(running(self.host))
            controller.rename(self.peer)
            self.actor = "local:manager"
            self.app = FastAPI()
            self.app.include_router(nodes.node_router, prefix="/nodes")
            self.app.dependency_overrides[nodes._principal] = lambda: self.actor
            self.client = AsgiClient(self.app)
            self.probe = {"target": "shared", "action": "probe"}

        def save(self):
            write(self.root / "nodes.json", {"version": 1, "nodes": [self.node]})

        def call(self, suffix="", body=None, status=200):
            response = self.client.request(
                "GET" if body is None else "POST", "/nodes" + suffix, json=body
            )
            self.assertEqual(response.status_code, status, response.text)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertNotIn(str(self.base), response.text)
            self.assertNotIn("127.0.0.1", response.text)
            return response.json()

        def review(self):
            result = self.call("/test/preview", self.probe)
            self.assertEqual(result.pop("expires_in"), 120)
            return dict(result, consent=True)

        def test_real_preview_and_consent_under_combined_grants(self):
            self.assertEqual(
                self.call(), {"nodes": [{"id": "test", "can_manage": True}]}
            )
            self.assertEqual(self.call("/test")["targets"], [self.target])
            observed = self.call(
                "/test/read", {"target": "shared", "action": "visibility"}
            )
            self.assertEqual(observed["source"]["write"], "unknown")
            review = self.review()
            self.call("/test/apply", dict(review, consent=False), 422)
            result = self.call("/test/apply", review)
            self.assertTrue(result["cleanup_complete"])
            self.assertEqual(result["source"]["readback"], "verified")
            self.call("/test/apply", review, 409)
            self.assertFalse(list((self.base / "source").iterdir()))

        def test_revoke_between_preview_and_apply(self):
            review = self.review()
            self.node["manage"] = []
            self.save()
            self.call("/test/apply", review, 403)
            self.node["manage"] = ["local:manager"]
            self.save()
            self.call("/test/apply", review, 409)
            (self.peer / "peer.json").unlink()
            self.call("/test", status=403)

        def test_no_user_selected_destinations_or_mutations_for_readers(self):
            self.actor = "local:reader"
            self.assertFalse(self.call()["nodes"][0]["can_manage"])
            self.assertEqual(
                self.call("/test")["targets"][0]["actions"], ["visibility"]
            )
            with patch.object(nodes, "RemoteAgent", side_effect=AssertionError):
                self.call("/test/preview", self.probe, 403)
                self.call(
                    "/test/read", dict(self.probe, url="https://example.org"), 422
                )
                self.call(
                    "/test/read",
                    dict(self.probe, target="unknown", action="visibility"),
                    403,
                )
                self.call("/unknown", status=403)
                self.actor = "local:other"
                self.assertEqual(self.call()["nodes"], [])
                self.call("/test", status=403)

        def test_revocation_during_request_withholds_data_and_warns_after_apply(self):
            def revoke(*args, **kwargs):
                self.node["manage"] = []
                self.save()
                return {"targets": [], "should_not_escape": True}

            with patch.object(nodes.RemoteAgent, "inventory", side_effect=revoke):
                self.call("/test", status=403)
            self.node["manage"] = ["local:manager"]
            self.save()
            review = self.review()
            with patch.object(nodes.RemoteAgent, "apply", side_effect=revoke):
                response = self.call("/test/apply", review, 503)
                self.assertIn("uncertain", response["detail"])
                self.assertNotIn("should_not_escape", response)

        def test_node_mismatch_and_host_grant_narrowing(self):
            self.node["id"] = "renamed"
            self.save()
            self.peer.rename(self.peer.parent / "renamed")
            self.call("/renamed", status=403)
            self.peer.with_name("renamed").rename(self.peer)
            self.node["id"] = "test"
            self.save()
            write(
                self.host / "grants.json",
                {
                    "version": 1,
                    "targets": [
                        dict(
                            self.target,
                            actions=["visibility"],
                            source="source",
                            destination="library",
                        )
                    ],
                },
            )
            self.assertEqual(
                self.call("/test")["targets"][0]["actions"], ["visibility"]
            )
            self.call("/test/preview", self.probe, 403)

        def test_real_router_prioritizes_static_nodes_over_dynamic_service_ids(self):
            from api.api_service import create_app

            with patch("api.api_service.get_logger"):
                app = create_app()
            app.user_middleware.clear()
            app.dependency_overrides[nodes._principal] = lambda: self.actor
            client = AsgiClient(app)
            prefix = "/process/external-connections/nodes/"
            with patch.object(nodes, "RemoteAgent") as factory:
                agent = factory.return_value
                for name in ("activity", "mappings"):
                    self.node["id"] = name
                    self.save()
                    agent.inventory.return_value = {
                        "node": name,
                        "targets": [self.target],
                    }
                    self.assertEqual(client.get(prefix + name).json()["node"], name)
                agent.preview.return_value = {"review": True}
                self.assertEqual(
                    client.post(prefix + "mappings/preview", json=self.probe).json(),
                    {"review": True},
                )
                agent.apply.return_value = {"applied": True}
                confirm = dict(
                    self.probe, consent=True, confirmation="a" * 64, revision="b" * 64
                )
                self.assertEqual(
                    client.post(prefix + "mappings/apply", json=confirm).json(),
                    {"applied": True},
                )

        def test_peer_withdrawn_before_reply(self):
            from utils import remote_agent

            receive = remote_agent.receive

            def withdraw(channel, timeout):
                result = receive(channel, timeout)
                if "result" in result:
                    (self.peer / "peer.json").unlink()
                return result

            raw = (self.peer / "peer.json").read_text()
            with patch.object(remote_agent, "receive", side_effect=withdraw):
                self.call("/test", status=403)
            write(self.peer / "peer.json", raw)
            review = self.review()
            with patch.object(remote_agent, "receive", side_effect=withdraw):
                response = self.call("/test/apply", review, 503)
                self.assertIn("uncertain", response["detail"])

        def test_unpaired_and_corrupt_config_do_not_connect(self):
            file = self.root / "nodes.json"
            file.unlink()
            self.assertEqual(self.call(), {"nodes": []})
            self.save()
            file.chmod(0o644)
            self.call(status=403)
            self.assertFalse(list((self.base / "library").iterdir()))

    result = unittest.TextTestRunner().run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
    )
    sys.exit(not result.wasSuccessful())
