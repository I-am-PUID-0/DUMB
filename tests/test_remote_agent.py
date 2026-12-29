import errno
import json
import socket
import subprocess
import threading
import time
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from tests.agent_fixture import pair, restarted, running, write
from utils import agent_protocol as protocol
from utils import agent_probes
from utils.remote_agent import AgentError, AgentServer, RemoteAgent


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
        with patch(
            "utils.agent_probes.subprocess.Popen", side_effect=AssertionError
        ) as started:
            self.error("conflict", self.apply, review)
            started.assert_not_called()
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
            "utils.agent_probes.subprocess.Popen", side_effect=AssertionError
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
            (b'{"version":1,"node":"test","op":"inventory","path":"/etc"}', "invalid"),
            (
                b'{"version":1,"node":"test","op":"inventory","op":"inventory"}',
                "invalid",
            ),
            (
                b'{"version":1,"node":"test","op":"read","action":"exec","target":"storage"}',
                "invalid",
            ),
            (
                b'{"version":1,"node":"test","op":"read","action":"visibility","target":"../"}',
                "invalid",
            ),
            (b'{"version":1,"node":"test","op":"inventory","x":NaN}', "invalid"),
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

    def test_failed_apply_validation_is_uncertain_and_not_retried(self):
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

    def test_bad_json_cannot_hide_behind_request_validation(self):
        for raw in (b'{"a":1,"a":1}', b'{"a":NaN}', b'{"a":Infinity}'):
            self.error("invalid", protocol.decode, raw)

    def test_lost_response_after_apply_never_retries(self):
        review = self.preview()
        original = protocol.receive

        def drop(channel, timeout):
            reply = original(channel, timeout)
            if timeout == 90:
                raise ConnectionError
            return reply

        with patch("utils.remote_agent.receive", side_effect=drop):
            self.error("uncertain", self.apply, review)
        self.error("conflict", self.apply, review)

    def test_storage_change_after_snapshot_rejected_before_dispatch(self):
        review = self.preview()
        original = protocol.load

        def replace(directory, name, limit):
            previous = original(directory, name, limit)
            if name == "storage.json":
                self.storage["locations"][0]["label"] = "Different"
                write(self.host / "storage.json", self.storage)
            return previous

        with (
            patch("utils.agent_probes.load", side_effect=replace),
            patch(
                "utils.agent_probes.subprocess.Popen", side_effect=AssertionError
            ) as started,
        ):
            self.error("conflict", self.apply, review)
            started.assert_not_called()
        self.assertFalse(list(self.host.glob("probe-*.json")))

    def test_pending_uninterruptible_child_fences_only_affected_storage(self):
        # Simulate kernel-side I/O that does not finish when SIGKILL is sent.
        for name in ("other", "scratch"):
            (self.path / name).mkdir()
            self.storage["locations"].append(
                {
                    "id": name,
                    "label": name,
                    "kind": "library",
                    "controller_path": str(self.path / name),
                    "views": [],
                }
            )
        another = dict(self.grant, id="second", source="other", destination="scratch")
        shared = dict(self.grant, id="overlap", source="other")
        write(
            self.host / "grants.json",
            {"version": 1, "targets": [self.grant, another, shared]},
        )
        write(self.host / "storage.json", self.storage)
        approval = self.client.preview("second", "probe", "operator")
        worker = Mock()
        worker.communicate.side_effect = subprocess.TimeoutExpired("fixture", 7)
        finish = threading.Event()
        worker.wait.side_effect = lambda: finish.wait(10)
        try:
            with patch("utils.agent_probes.subprocess.Popen", return_value=worker):
                self.error("unavailable", self.client.read, "storage", "visibility")
            worker.kill.assert_called_once()
            self.error("conflict", self.client.read, "overlap", "visibility")
            self.error("conflict", self.client.preview, "second", "probe", "operator")
            with self.assertRaises(AgentError) as denied:
                self.client.apply(
                    "second",
                    "probe",
                    "operator",
                    approval["revision"],
                    approval["confirmation"],
                    consent=True,
                )
            self.assertEqual(denied.exception.code, "conflict")
            with patch("utils.agent_probes._mount_witness", return_value=None):
                self.error("conflict", self.client.read, "second", "visibility")
            self.assertEqual(
                self.client.read("second", "visibility")["source"]["directory"],
                "verified",
            )
        finally:
            finish.set()
        deadline = time.monotonic() + 3
        while self.server.dispatcher.workers.pending and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.server.dispatcher.workers.pending)
        self.assertEqual(
            self.client.read("storage", "visibility")["source"]["directory"], "verified"
        )

    def test_interrupted_probe_leaves_durable_operator_handoff(self):
        review = self.preview()
        with patch("utils.agent_probes.ProbeWorkers.run", side_effect=TimeoutError):
            self.error("uncertain", self.apply, review)
        (receipt,) = self.host.glob("probe-*.json")
        handoff = json.loads(receipt.read_text())
        self.assertEqual(handoff["locations"], ["incoming", "library"])
        self.assertEqual(handoff["roots"], [str(self.source), str(self.dest)])
        self.assertEqual(
            handoff["scratch"],
            [".dumb-check-" + receipt.stem[6:] + str(i) for i in (0, 1)],
        )
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.error("conflict", self.client.read, "storage", "visibility")
        self.assertTrue(receipt.exists())
        receipt.unlink()
        self.assertTrue(self.apply(self.preview())["cleanup_complete"])
        self.assertFalse(list(self.host.glob("probe-*.json")))

    def test_immediate_restart_keeps_the_paired_endpoint_exclusive(self):
        files = (self.host / "peer.json", self.controller / "peer.json")
        before = [path.read_bytes() for path in files]
        self.assertEqual(self.client.inventory()["node"], "test")
        self.server.shutdown()
        self.server.server_close()
        for _ in range(2):
            with restarted(self.host):
                self.assertEqual([path.read_bytes() for path in files], before)
                self.assertEqual(self.client.inventory()["node"], "test")
                with self.assertRaises(OSError) as busy:
                    with AgentServer(self.host):
                        self.fail("A second listener acquired the paired endpoint")
                self.assertEqual(busy.exception.errno, errno.EADDRINUSE)
                self.assertEqual(self.client.inventory()["node"], "test")

    def test_retry_fixture_bind_if_another_listener_acquires_port(self):
        path = self.path / "collision"
        path.mkdir(mode=0o700)
        other, controller = pair(path)
        endpoint = json.loads((other / "peer.json").read_text())
        write(other / "grants.json", {"version": 1, "targets": []})
        with socket.socket() as reserved:
            reserved.bind((endpoint["address"], endpoint["port"]))
            reserved.listen()
            with running(other):
                self.assertEqual(RemoteAgent(controller).inventory()["node"], "test")

    def test_bind_mount_aliases_and_unknown_mounts_remain_fenced(self):
        from io import BytesIO

        ordinary = b"10 1 8:1 / / rw - ext4 /dev/test rw\n"
        bind = b"11 10 8:1 /incoming /alias rw - ext4 /dev/test rw\n"
        busy = {"locations": ["first", "second"], "roots": ["/incoming", "/library"]}
        alias = {"locations": ["third", "fourth"], "roots": ["/alias", "/other"]}

        def table(contents):
            return patch("builtins.open", side_effect=lambda *args: BytesIO(contents))

        with table(ordinary):
            for scope in (busy, alias):
                scope["witness"] = agent_probes._mount_witness(scope["roots"])
            self.assertFalse(agent_probes._overlap(busy, alias))
        for raw in (ordinary + bind, b"invalid", b""):
            with table(raw):
                # Detect newly mounted aliases as well as a competing scope
                # observed after the bind was installed.
                self.assertTrue(agent_probes._overlap(busy, alias))
                current = dict(
                    alias, witness=agent_probes._mount_witness(alias["roots"])
                )
                self.assertTrue(agent_probes._overlap(busy, current))
        with patch("builtins.open", side_effect=OSError):
            self.assertTrue(agent_probes._overlap(busy, alias))

    def test_incomplete_cleanup_blocks_new_writes_after_same_mount_rename(self):
        observation = self.client.read("storage", "visibility")
        observation["cleanup_complete"] = False
        with patch("utils.agent_probes.ProbeWorkers.run", return_value=observation):
            self.assertFalse(self.apply(self.preview())["cleanup_complete"])
        (receipt,) = self.host.glob("probe-*.json")
        old = self.source.stat()
        self.source.rename(self.path / "renamed")
        self.dest.rename(self.path / "moved")
        self.assertEqual(old.st_ino, (self.path / "renamed").stat().st_ino)
        for row, name in zip(self.storage["locations"], ("renamed", "moved")):
            row.update(id=name, controller_path=str(self.path / name))
        write(self.host / "storage.json", self.storage)
        write(
            self.host / "grants.json",
            {
                "version": 1,
                "targets": [dict(self.grant, source="renamed", destination="moved")],
            },
        )
        with patch(
            "utils.agent_probes.subprocess.Popen", side_effect=AssertionError
        ) as started:
            self.error("conflict", self.preview)
            started.assert_not_called()
        self.assertTrue(receipt.exists())
        self.assertEqual(self.client.inventory()["node"], "test")
        self.error("conflict", self.client.read, "storage", "visibility")
        for name in ("separate", "third"):
            (self.path / name).mkdir()
            self.storage["locations"].append(
                {
                    "id": name,
                    "kind": "library",
                    "label": name,
                    "views": [],
                    "controller_path": str(self.path / name),
                }
            )
        independent = dict(
            self.grant, id="other", source="separate", destination="third"
        )
        moved = dict(self.grant, source="renamed", destination="moved")
        write(self.host / "storage.json", self.storage)
        write(
            self.host / "grants.json", {"version": 1, "targets": [moved, independent]}
        )
        self.server.shutdown()
        self.server.server_close()
        with restarted(self.host):
            self.error("conflict", self.client.read, "storage", "visibility")
            self.assertEqual(
                self.client.read("other", "visibility")["source"]["directory"],
                "verified",
            )
            self.error("conflict", self.client.preview, "other", "probe", "operator")
        self.assertTrue(receipt.exists())

    def test_replaced_roots_invalidate_approval_even_with_unchanged_declaration(self):
        review = self.preview()
        self.dest.rename(self.path / "old")
        self.dest.mkdir()
        self.error("conflict", self.apply, review)
        self.assertFalse(list(self.host.glob("probe-*.json")))
        self.assertFalse(list(self.dest.iterdir()))

    def test_slot_inheritance_survives_listener_loss_and_bounds_distinct_readers(self):
        from contextlib import ExitStack

        with protocol.private_directory(self.host) as directory:
            with agent_probes._slot(directory, False) as slot:
                child = subprocess.Popen(
                    ["/bin/cat"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    pass_fds=(slot,),
                )
            try:
                self.server.shutdown()
                self.server.server_close()
                with restarted(self.host):
                    self.error("conflict", self.preview)
                    self.assertEqual(
                        self.client.read("storage", "visibility")["source"][
                            "directory"
                        ],
                        "verified",
                    )
                    with ExitStack() as leases:
                        for _ in range(3):
                            leases.enter_context(agent_probes._slot(directory, False))
                        self.error(
                            "conflict", self.client.read, "storage", "visibility"
                        )
                        self.assertEqual(self.client.inventory()["node"], "test")
                    child.communicate(timeout=3)
                    self.assertTrue(self.apply(self.preview())["cleanup_complete"])
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=3)

    def test_unreadable_receipt_blocks_all_writes_but_not_read_only_checks(self):
        receipt = self.host / ("probe-" + "1" * 32 + ".json")
        for raw in ("", '{"locations":', "{}"):
            write(receipt, raw)
            self.assertEqual(
                self.client.read("storage", "visibility")["source"]["directory"],
                "verified",
            )
            self.error("conflict", self.preview)
            self.assertEqual(receipt.read_text(), raw)
            self.assertFalse(list(self.source.iterdir()))

    def test_receipt_is_not_visible_until_staged_and_synced(self):
        review = self.preview()
        with (
            patch("utils.agent_probes.os.replace", side_effect=OSError("fixture")),
            patch(
                "utils.agent_probes.ProbeWorkers.run", side_effect=AssertionError
            ) as worker,
        ):
            self.error("uncertain", self.apply, review)
            worker.assert_not_called()
        self.assertFalse(list(self.host.glob("probe-*.json")))
        self.assertFalse(list(self.host.glob(".stage-*")))
        self.assertFalse(list(self.source.iterdir()))

    def test_known_prewrite_refusal_retires_only_unused_receipt(self):
        review = self.preview()
        original = agent_probes.ProbeWorkers.run

        def replace_root(workers, *args):
            self.dest.rename(self.path / "old")
            self.dest.mkdir()
            return original(workers, *args)

        with patch.object(agent_probes.ProbeWorkers, "run", replace_root):
            self.error("conflict", self.apply, review)
        self.assertFalse(list(self.host.glob("probe-*.json")))
        self.assertFalse(list(self.source.iterdir()))
        self.assertFalse(list(self.dest.iterdir()))
        self.assertTrue(self.apply(self.preview())["cleanup_complete"])

    def test_invalid_worker_result_preserves_fence(self):
        review = self.preview()
        with patch(
            "utils.agent_probes.ProbeWorkers.run",
            return_value={"refused_before_write": 1},
        ):
            self.error("uncertain", self.apply, review)
        self.assertEqual(len(list(self.host.glob("probe-*.json"))), 1)
        self.error("conflict", self.preview)

    def test_uncertain_publication_retains_complete_receipt_without_dispatch(self):
        import os

        review = self.preview()
        sync = os.fsync

        def fail(fd):
            if os.path.samestat(os.fstat(fd), self.host.stat()):
                raise OSError("fixture")
            return sync(fd)

        with (
            patch("utils.agent_probes.os.fsync", side_effect=fail),
            patch(
                "utils.agent_probes.ProbeWorkers.run", side_effect=AssertionError
            ) as run,
        ):
            self.error("uncertain", self.apply, review)
            run.assert_not_called()
        (receipt,) = self.host.glob("probe-*.json")
        self.assertEqual(
            json.loads(receipt.read_text())["locations"], ["incoming", "library"]
        )
        self.assertFalse(list(self.host.glob(".stage-*")))
        self.error("conflict", self.preview)
        self.assertTrue(receipt.exists())

    def test_busy_root_requires_another_review_without_losing_content(self):
        review = self.preview()
        incoming = self.source / "new-file"
        incoming.write_bytes(b"unrelated")
        self.error("conflict", self.apply, review)
        self.assertEqual(incoming.read_bytes(), b"unrelated")
        self.assertFalse(list(self.host.glob("probe-*.json")))
        self.assertTrue(self.apply(self.preview())["cleanup_complete"])
        self.assertEqual(incoming.read_bytes(), b"unrelated")

    def test_agent_directory_cannot_be_an_approved_storage_root(self):
        for index in (0, 1):
            row = self.storage["locations"][index]
            original = row["controller_path"]
            row["controller_path"] = str(self.host)
            write(self.host / "storage.json", self.storage)
            self.error("conflict", self.preview)
            row["controller_path"] = original
        self.assertFalse(list(self.host.glob("probe-*.json")))

    def test_independent_visibility_survives_missing_or_invalid_witness_and_churn(self):
        stale = self.client.read("storage", "visibility")
        stale["cleanup_complete"] = False
        with patch("utils.agent_probes.ProbeWorkers.run", return_value=stale):
            self.apply(self.preview())
        (receipt,) = self.host.glob("probe-*.json")
        pending = json.loads(receipt.read_text())
        for index, row in enumerate(self.storage["locations"]):
            fresh = self.path / f"unrelated{index}"
            fresh.mkdir()
            row.update(id=f"other{index}", controller_path=str(fresh))
        write(self.host / "storage.json", self.storage)
        write(
            self.host / "grants.json",
            {
                "version": 1,
                "targets": [dict(self.grant, source="other0", destination="other1")],
            },
        )
        run = agent_probes.ProbeWorkers.run

        def incoming(workers, *args):
            (self.path / "unrelated0" / "arrival").touch()
            return run(workers, *args)

        with patch.object(agent_probes.ProbeWorkers, "run", incoming):
            for witness in (pending["witness"], None, [], 1, "", "bad"):
                with self.subTest(witness=witness):
                    write(receipt, dict(pending, witness=witness))
                    before = receipt.read_bytes()
                    observed = self.client.read("storage", "visibility")
                    self.assertEqual(observed["source"]["directory"], "verified")
                    self.error("conflict", self.preview)
                    self.assertEqual(receipt.read_bytes(), before)
                    (self.path / "unrelated0" / "arrival").unlink()

    def test_missing_and_malformed_mount_witness_have_distinct_read_semantics(self):
        observation = self.client.read("storage", "visibility")
        observation["cleanup_complete"] = False
        with patch("utils.agent_probes.ProbeWorkers.run", return_value=observation):
            self.apply(self.preview())
        (receipt,) = self.host.glob("probe-*.json")
        pending = json.loads(receipt.read_text())
        # A valid multi-mount receipt retains both per-root identities.
        write(receipt, dict(pending, witness=None))
        self.error("conflict", self.client.read, "storage", "visibility")
        for malformed in ([], True, "x"):
            write(receipt, dict(pending, witness=malformed))
            self.assertEqual(
                self.client.read("storage", "visibility")["source"]["directory"],
                "verified",
            )
            self.error("conflict", self.preview)
        self.assertTrue(receipt.exists())
