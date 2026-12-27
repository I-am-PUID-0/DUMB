import json
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.agent_fixture import pair, running, write
from utils import agent_protocol as protocol
from utils.remote_agent import AgentError, RemoteAgent


class AgentTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name)
        self.host, self.controller = pair(self.path)
        self.client = RemoteAgent(self.controller)
        self.source = self.path / "incoming"
        self.source.mkdir()
        self.dest = self.path / "library"
        self.dest.mkdir()
        self.grant = {
            "id": "storage",
            "kind": "storage",
            "actions": ["visibility", "probe"],
            "source": "incoming",
            "destination": "library",
        }
        write(self.host / "grants.json", {"version": 1, "targets": [self.grant]})
        self.storage = {
            "version": 1,
            "locations": [
                {
                    "id": p.name,
                    "kind": kind,
                    "controller_path": str(p),
                    "views": [],
                    "label": p.name,
                }
                for p, kind in ((self.source, "downloads"), (self.dest, "library"))
            ],
        }
        write(self.host / "storage.json", self.storage)
        self.server = self.enterContext(running(self.host))

    def preview(self):
        return self.client.preview("storage", "probe", "operator")

    def apply(self, review, actor="operator", consent=True):
        return self.client.apply(
            "storage",
            "probe",
            actor,
            review["revision"],
            review["confirmation"],
            consent=consent,
        )

    def error(self, code, method, *args):
        with self.assertRaises(AgentError) as ctx:
            method(*args)
        self.assertEqual(ctx.exception.code, code)

    def test_paired_inventory_and_real_consented_probe(self):
        result = self.client.inventory()
        self.assertEqual(
            result["targets"],
            [{"id": "storage", "kind": "storage", "actions": ["visibility", "probe"]}],
        )
        self.assertEqual(result["node"], "test")
        self.assertIn(result["arch"], ("arm64", "amd64", "other"))
        state = self.client.read("storage", "visibility")
        self.assertEqual(state["source"]["write"], "unknown")
        review = self.preview()
        self.error("unauthorized", self.apply, review, "operator", 1)
        result = self.apply(review)
        self.assertTrue(result["cleanup_complete"])
        self.assertEqual(result["destination"]["readback"], "verified")
        self.assertEqual(result["hardlink"], "verified")
        self.error("conflict", self.apply, review)
        self.assertFalse(list(self.source.iterdir()))
        self.assertFalse(list(self.dest.iterdir()))
        self.assertNotIn(str(self.source), repr((review, state, result)))

    def test_approval_binds_actor_revision_and_declaration(self):
        self.error("conflict", self.apply, self.preview(), "other")
        review = self.preview()
        self.error("conflict", self.apply, dict(review, revision="0" * 64))
        review = self.preview()
        self.storage["locations"][1]["label"] = "Other"
        write(self.host / "storage.json", self.storage)
        self.error("conflict", self.apply, review)
        review = self.preview()
        deadline, binding = self.server.dispatcher.pending[review["confirmation"]]
        self.server.dispatcher.pending[review["confirmation"]] = (
            deadline - 180,
            binding,
        )
        self.error("conflict", self.apply, review)
        self.assertFalse(list(self.source.iterdir()))

    def test_grants_reloaded_and_denied_before_host_work(self):
        review = self.preview()
        self.grant["actions"] = ["visibility"]
        write(self.host / "grants.json", {"version": 1, "targets": [self.grant]})
        with patch(
            "utils.remote_agent.subprocess.run", side_effect=AssertionError
        ) as work:
            self.error("unauthorized", self.apply, review)
            self.error("unauthorized", self.client.read, "other", "visibility")
            self.error("unauthorized", self.client.read, "storage", "logs")
            self.error("invalid", self.client.read, "storage", "probe")
            self.error("invalid", self.client.preview, "storage", "exec", "operator")
            work.assert_not_called()
        self.assertEqual(
            self.client.inventory()["targets"][0]["actions"], ["visibility"]
        )

    def test_both_peers_check_pin_and_revoke_without_restarting(self):
        for side in (self.controller, self.host):
            file = side / "peer.json"
            previous = json.loads(file.read_text())
            write(file, dict(previous, peer_sha256="0" * 64))
            with self.assertRaises(AgentError):
                self.client.inventory()
            file.unlink()
            with self.assertRaises(AgentError):
                self.client.inventory()
            write(file, previous)
            self.assertEqual(self.client.inventory()["node"], "test")

    def test_untrusted_issuer_and_unsafe_certificate_files(self):
        other = self.path / "other"
        other.mkdir(mode=0o700)
        _, outer = pair(other)
        ca = self.controller / "ca.pem"
        original = ca.read_text()
        write(ca, (outer / "ca.pem").read_text())
        self.error("unauthorized", self.client.inventory)
        write(ca, original)
        key = self.controller / "key.pem"
        key.chmod(0o644)
        self.error("unauthorized", self.client.inventory)
        key.rename(self.controller / "alternate")
        key.symlink_to("alternate")
        with self.assertRaises(AgentError):
            self.client.inventory()

    def test_rejects_unknown_frames_before_dispatch(self):
        with protocol.private_directory(self.controller) as directory:
            tls = protocol.tls(directory, server=False)
        for payload, reason in (
            (b'{"version":2,"op":"inventory"}', "incompatible"),
            (b'{"version":1,"op":"inventory","path":"/etc"}', "invalid"),
            (b'{"version":1,"op":"inventory","op":"inventory"}', "invalid"),
            (
                b'{"version":1,"op":"read","action":"exec","target":"storage"}',
                "invalid",
            ),
            (
                b'{"version":1,"op":"read","action":"visibility","target":"../"}',
                "invalid",
            ),
            (b'{"version":1,"op":"inventory","x":NaN}', "invalid"),
            (b"", "invalid"),
        ):
            with socket.create_connection(self.server.server_address, timeout=3) as raw:
                with tls.wrap_socket(raw, server_hostname="127.0.0.1") as channel:
                    channel.sendall(struct.pack("!I", len(payload) or 65536) + payload)
                    self.assertEqual(
                        protocol.receive(channel, 3), {"version": 1, "error": reason}
                    )

    def test_corrupt_and_overbroad_grants_fail_closed(self):
        for raw in (
            {"version": 1, "targets": [self.grant, self.grant]},
            {"version": 1, "targets": [dict(self.grant, actions=["exec"])]},
            {"version": 1, "targets": [dict(self.grant, address="private-marker")]},
            {"version": True, "targets": []},
            "private-marker",
        ):
            write(self.host / "grants.json", raw)
            with self.assertRaises(AgentError) as ctx:
                self.client.inventory()
            self.assertNotIn("private-marker", repr(ctx.exception))

    def test_dropped_apply_result_is_uncertain_and_not_retried(self):
        review = self.preview()
        with patch(
            "utils.remote_agent.result", side_effect=RuntimeError("private-marker")
        ) as observer:
            self.error("uncertain", self.apply, review)
            observer.assert_called_once()
        self.error("conflict", self.apply, review)

    def test_signed_server_input_is_still_validated(self):
        with patch.object(
            self.server.dispatcher,
            "process",
            return_value={
                "version": 1,
                "node": "test",
                "arch": "arm64",
                "targets": [],
                "note": "private-marker",
            },
        ):
            self.error("invalid", self.client.inventory)
        with patch(
            "utils.remote_agent.socket.create_connection", side_effect=TimeoutError()
        ):
            self.error("offline", self.client.inventory)

    def test_wire_limit_and_deadline(self):
        with socket.socket() as channel:
            with self.assertRaises(TimeoutError):
                protocol.receive(channel, -1)
            self.error(
                "invalid", protocol.send, channel, {"data": "x" * protocol.MAX_FRAME}
            )

    def test_wrong_node_is_denied_and_new_pairing_invalidates_reviews(self):
        review = self.preview()
        path = self.controller / "peer.json"
        endpoint = json.loads(path.read_text())
        write(path, dict(endpoint, node="other"))
        self.error("unauthorized", self.client.read, "storage", "visibility")
        write(path, endpoint)
        self.error("conflict", self.apply, review)
