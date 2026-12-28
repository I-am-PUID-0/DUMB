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
            self.enterContext(
                patch.object(
                    nodes, "_principal", side_effect=lambda credentials: self.actor
                )
            )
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

        def test_a_stalled_node_cannot_consume_unrelated_exchange_capacity(self):
            from contextlib import ExitStack

            write(
                self.root / "nodes.json",
                {
                    "version": 1,
                    "nodes": [self.node]
                    + [
                        dict(self.node, id=name) for name in ("slow", "second", "third")
                    ],
                },
            )
            manager = self.actor
            with ExitStack() as pending:
                # Hold real, authorized exchanges open at the network boundary.
                for _ in range(2):
                    pending.enter_context(nodes._session("slow", (manager, None)))
                self.call("/slow", status=429)
                self.assertEqual(self.call("/test")["targets"], [self.target])
                for _ in range(2):
                    pending.enter_context(nodes._session("second", (manager, None)))
                self.call("/test", status=429)
                self.actor = "local:reader"
                self.call("/slow", status=429)
                self.call("/test")
                with ExitStack() as other:
                    for _ in range(2):
                        other.enter_context(nodes._session("third", (self.actor, None)))
                    self.call("/test", status=429)
                    self.assertEqual(len(self.call()["nodes"]), 4)
                self.call("/test")
                self.actor = manager

            # A failed exchange must also release its reservation.
            for _ in range(3):
                self.call("/slow", status=403)
            self.call("/test")

        def test_concurrent_admission_caps_overlapping_exchanges(self):
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier

            names = ("test", "second", "third", "fourth")
            write(
                self.root / "nodes.json",
                {
                    "version": 1,
                    "nodes": [dict(self.node, id=name) for name in names],
                },
            )
            start = Barrier(8, timeout=10)
            admitted = Barrier(8, timeout=10)

            def exchange(pair):
                name, actor = pair
                start.wait()
                try:
                    with nodes._session(name, (actor, actor)):
                        admitted.wait()
                        return True
                except nodes.HTTPException as error:
                    self.assertEqual(error.status_code, 429)
                    admitted.wait()
                    return False

            callers = [
                (name, actor)
                for name in names
                for actor in (self.actor, "local:reader")
            ]
            with (
                patch.object(nodes, "_principal", side_effect=lambda actor: actor),
                ThreadPoolExecutor(max_workers=8) as pool,
            ):
                self.assertEqual(sum(pool.map(exchange, callers)), 6)
            self.call("/test")

        def test_local_revocation_during_handshake_prevents_apply_dispatch(self):
            from utils import remote_agent

            authenticate = remote_agent.authenticate

            def withdraw(channel, record):
                authenticate(channel, record)
                if not channel.server_side:
                    self.node["manage"] = []
                    self.save()

            review = self.review()
            with (
                patch.object(remote_agent, "authenticate", withdraw),
                patch.object(remote_agent, "send", wraps=remote_agent.send) as send,
            ):
                self.call("/test/apply", review, 403)
                self.assertFalse(
                    any(
                        call.args[1].get("op") == "apply"
                        for call in send.call_args_list
                    )
                )

            self.node["manage"] = [self.actor]
            self.save()
            review = self.review()
            with (
                patch.object(
                    nodes,
                    "_principal",
                    side_effect=[
                        self.actor,
                        nodes.HTTPException(401, "Session expired."),
                    ],
                ),
                patch.object(remote_agent, "send", wraps=remote_agent.send) as send,
            ):
                self.call("/test/apply", review, 401)
                self.assertFalse(
                    any(
                        call.args[1].get("op") == "apply"
                        for call in send.call_args_list
                    )
                )

        def test_no_dispatch_when_pairing_disappears_during_final_login_check(self):
            from utils import remote_agent

            review = self.review()
            checks = 0

            def login(credentials):
                nonlocal checks
                checks += 1
                if checks == 2:
                    (self.peer / "peer.json").unlink()
                return self.actor

            with (
                patch.object(nodes, "_principal", login),
                patch.object(remote_agent, "send", wraps=remote_agent.send) as send,
            ):
                self.call("/test/apply", review, 403)
                self.assertFalse(
                    any(
                        call.args[1].get("op") == "apply"
                        for call in send.call_args_list
                    )
                )

        def test_policy_writer_during_handshake_is_a_local_conflict(self):
            import fcntl
            import os
            from utils import remote_agent

            review = self.review()
            authenticate = remote_agent.authenticate
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, fd)

            def busy(channel, record):
                authenticate(channel, record)
                if not channel.server_side:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            with (
                patch.object(remote_agent, "authenticate", busy),
                patch.object(remote_agent, "send", wraps=remote_agent.send) as send,
            ):
                self.call("/test/apply", review, 409)
                self.assertFalse(
                    any(
                        call.args[1].get("op") == "apply"
                        for call in send.call_args_list
                    )
                )

        def test_send_holds_policy_lease_but_waiting_for_reply_does_not(self):
            import fcntl
            import os
            from utils import remote_agent

            review = self.review()
            send, receive = remote_agent.send, remote_agent.receive
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, fd)
            exclusive = fcntl.LOCK_EX | fcntl.LOCK_NB
            events = []

            def transmit(channel, payload):
                if payload.get("op") == "apply":
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, exclusive)
                    events.append("sent")
                send(channel, payload)

            def wait(channel, timeout):
                if not channel.server_side:
                    fcntl.flock(fd, exclusive)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    events.append("waiting")
                return receive(channel, timeout)

            with (
                patch.object(remote_agent, "send", transmit),
                patch.object(remote_agent, "receive", wait),
            ):
                self.call("/test/apply", review)
            self.assertEqual(events, ["sent", "waiting"])

        def test_invalid_local_auth_data_after_apply_is_uncertain(self):
            review = self.review()
            with patch.object(
                nodes,
                "_principal",
                side_effect=[self.actor, self.actor, TypeError("private")],
            ):
                result = self.call("/test/apply", review, 503)
            self.assertIn("uncertain", result["detail"])
            self.assertNotIn("private", result["detail"])

        def test_session_revocation_during_a_remote_call(self):
            for path, body, status in [
                ("/test/read", {"target": "shared", "action": "visibility"}, 401),
                ("/test/apply", self.review(), 503),
            ]:
                with patch.object(
                    nodes,
                    "_principal",
                    side_effect=[
                        self.actor,
                        self.actor,
                        nodes.HTTPException(401, "Session expired."),
                    ],
                ):
                    result = self.call(path, body, status)
                    self.assertNotIn("source", result)
                    if status == 503:
                        self.assertIn("uncertain", result["detail"])

        def test_update_rollback_consent_is_per_target_and_never_from_browser(self):
            body = {"target": "media", "action": "update"}
            confirm = dict(body, revision="a" * 64, confirmation="b" * 64, consent=True)
            self.call("/test/preview", dict(body, allow_rollback=True), 422)
            self.call("/test/apply", dict(confirm, allow_rollback=True), 422)
            with patch.object(nodes, "RemoteAgent") as factory:
                agent = factory.return_value
                agent.preview.return_value = {"review": True}
                agent.apply.return_value = {"applied": True}
                for support, grant in ((False, True), (True, False), (True, True)):
                    self.node["targets"] = [
                        {
                            "id": "media",
                            "kind": "docker",
                            "actions": ["update", "rollback"] if grant else ["update"],
                        },
                        {"id": "other", "kind": "docker", "actions": ["rollback"]},
                    ]
                    self.save()
                    with patch.object(
                        nodes.protocol,
                        "SUPPORTS_CONDITIONAL_ROLLBACK",
                        support,
                        create=True,
                    ):
                        self.call("/test/preview", body)
                        self.call("/test/apply", confirm)
                    for operation in (agent.preview, agent.apply):
                        self.assertIs(
                            operation.call_args.kwargs.get("allow_rollback", False),
                            support and grant,
                        )

        def test_long_authorized_names_keep_bounded_distinct_review_bindings(self):
            actors = ["local:" + "a" * 510 + suffix for suffix in ("x", "y")]
            write(
                self.root / "access.json",
                {"version": 1, "inspect": [], "manage": actors},
            )
            self.node["manage"] = actors
            self.save()
            self.actor = actors[0]
            review = self.review()
            self.actor = actors[1]
            self.call("/test/apply", review, 409)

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

        def test_replaced_peer_directory_invalidates_inflight_response(self):
            from utils import remote_agent

            receive = remote_agent.receive
            old = self.peer.with_name("withdrawn")

            def withdraw(channel, timeout):
                result = receive(channel, timeout)
                if "result" in result:
                    self.peer.rename(old)
                    self.peer.mkdir(mode=0o700)
                return result

            with patch.object(remote_agent, "receive", side_effect=withdraw):
                self.call("/test", status=403)
            self.peer.rmdir()
            old.rename(self.peer)
            review = self.review()
            with patch.object(remote_agent, "receive", side_effect=withdraw):
                response = self.call("/test/apply", review, 503)
                self.assertIn("uncertain", response["detail"])

        def test_symlinked_peer_is_denied_but_sent_apply_is_uncertain(self):
            from utils import remote_agent

            old = self.peer.with_name("withdrawn")

            def replace():
                self.peer.rename(old)
                self.peer.symlink_to(old, target_is_directory=True)

            authenticate = remote_agent.authenticate

            def withdraw_before_send(channel, record):
                authenticate(channel, record)
                if not channel.server_side:
                    replace()

            with patch.object(remote_agent, "authenticate", withdraw_before_send):
                self.call("/test", status=403)
            self.call("/test", status=403)
            self.peer.unlink()
            old.rename(self.peer)
            with patch.object(
                remote_agent.socket,
                "create_connection",
                side_effect=ConnectionRefusedError,
            ):
                self.call("/test", status=502)

            review = self.review()
            receive = remote_agent.receive

            def withdraw_after_send(channel, timeout):
                reply = receive(channel, timeout)
                if "result" in reply:
                    replace()
                return reply

            with patch.object(remote_agent, "receive", withdraw_after_send):
                response = self.call("/test/apply", review, 503)
                self.assertIn("uncertain", response["detail"])

        def test_actor_capacity_spans_targets_and_recovers_on_failure_and_expiry(self):
            from utils import remote_agent

            targets = [dict(self.target, id=f"disk{i}") for i in range(9)]
            self.node["targets"] = targets
            self.save()
            write(
                self.host / "grants.json",
                {
                    "version": 1,
                    "targets": [
                        dict(target, source="source", destination="library")
                        for target in targets
                    ],
                },
            )
            with (
                patch.object(remote_agent, "time") as clock,
                patch.object(
                    remote_agent.StorageProbe, "snapshot", return_value={}
                ) as snapshot,
            ):
                clock.monotonic.return_value = 10
                reviews = []
                for target in targets[:8]:
                    self.probe["target"] = target["id"]
                    reviews.append(self.review())
                self.probe["target"] = targets[8]["id"]
                self.call("/test/preview", self.probe, 409)

                snapshot.side_effect = remote_agent.AgentError("conflict")
                self.call("/test/apply", reviews[0], 409)
                snapshot.side_effect = None
                self.review()
                self.call("/test/preview", self.probe, 409)
                clock.monotonic.return_value += 120
                for _ in range(8):
                    self.review()
                self.call("/test/preview", self.probe, 409)

        def test_preview_capacity_is_shared_fairly(self):
            actors = ["local:manager", "local:second", "local:third"]
            self.node["manage"] = actors
            self.save()
            write(
                self.root / "access.json",
                {"version": 1, "inspect": [], "manage": actors},
            )
            reviews = [self.review() for _ in range(8)]
            self.call("/test/preview", self.probe, 409)
            self.actor = actors[1]
            for _ in range(8):
                self.review()
            self.actor = actors[2]
            self.call("/test/preview", self.probe, 409)
            # A saturated admission limit must not invalidate an existing ticket.
            self.actor = actors[0]
            self.assertTrue(self.call("/test/apply", reviews[0])["cleanup_complete"])
            self.actor = actors[2]
            self.review()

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
