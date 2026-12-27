import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.agent_fixture import pair, running, write
from utils import remote_docker as docker
from utils.agent_protocol import AgentError, encode
from utils.remote_agent import RemoteAgent, _validate


def release(marker):
    return {
        "image": "registry.example.org/media@sha256:" + marker * 64,
        "user": "1000:1000",
    }


class Engine:
    def __init__(self):
        self.item = {
            "id": "1" * 64,
            "name": "/app",
            "state": "running",
            "image": "media",
            "health": "unknown",
            "started": "initial",
            "project": "",
            "service": "",
            "operation": "",
            "release": "",
        }
        self.calls = []
        self.up = []
        self.extra = False
        self.failed = False
        self.substituted = False

    def __call__(self, *args, manifest=None, timeout=4, logs=False, directory=None):
        self.calls.append(args)
        if args[:2] == ("container", "ls"):
            found = [self.item["id"]] if self.item else []
            if self.extra and args[-1].startswith("label="):
                found.append("9" * 64)
            return "\n".join(found).encode()
        if args[:2] == ("container", "inspect"):
            assert args[-1] == self.item["id"]
            return encode(self.item)
        if args[0] == "logs":
            assert logs and args[-1] == self.item["id"]
            return b"private-marker\n" * 99 + b"Warning secret\nerror token\n"
        if args[0] == "stats":
            assert args[-1] == self.item["id"]
            return encode({"MemUsage": "1.5MiB / 2GiB", "CPUPerc": "1.55%"})
        if args[0] == "compose":
            spec = json.loads(manifest)
            self.up.append(spec)
            service = spec["services"]["app"]
            labels = service["labels"]
            self.item = {
                "id": str(len(self.up)) * 64,
                "name": "/app",
                "state": "running",
                "image": service["image"],
                "health": "healthy",
                "started": "now",
                "project": "media",
                "service": "app",
                "release": labels["io.dumb.agent.release"],
                "operation": labels["io.dumb.agent.operation"],
            }
            if self.failed:
                self.failed = False
                if self.substituted:
                    self.item["operation"] = "different-operation"
                self.item["state"] = "exited"
                raise AgentError("unavailable")
            return b""
        assert args[0] == "container" and args[-1] == self.item["id"]
        assert args[1] in ("start", "stop", "restart")
        self.item["state"] = "exited" if args[1] == "stop" else "running"
        self.item["started"] = args[1]
        return b""


class DockerProviderTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.host, self.controller = pair(self.root)
        self.policy = self.host / "docker-media.json"
        self.base = {"version": 1, "container": "app"}
        write(self.policy, self.base)
        self.grant(
            "status",
            "metrics",
            "logs",
            "adopt",
            "start",
            "stop",
            "restart",
            "deploy",
            "update",
            "rollback",
        )
        self.engine = Engine()
        self.enterContext(patch.object(docker, "_run", side_effect=self.engine))
        self.enterContext(running(self.host, docker=docker.DockerProvider))
        self.client = RemoteAgent(self.controller)

    def grant(self, *actions):
        write(
            self.host / "grants.json",
            {
                "version": 1,
                "targets": [
                    {"kind": "docker", "id": "media", "actions": list(actions)}
                ],
            },
        )

    def preview(self, action, *, rollback=False):
        return self.client.preview("media", action, "operator", allow_rollback=rollback)

    def apply(self, action, review=None, *, rollback=False):
        approval = review or self.preview(action, rollback=rollback)
        return self.client.apply(
            "media",
            action,
            "operator",
            approval["revision"],
            approval["confirmation"],
            consent=True,
            allow_rollback=rollback,
        )

    def managed(self, current, previous=None):
        manifest = {"project": "media", "service": "app", "current": current}
        if previous:
            manifest["previous"] = previous
        write(self.policy, dict(self.base, compose=manifest))

    def test_only_named_targets_exposed_and_logs_are_bounded_aggregates(self):
        self.assertEqual(
            [r["id"] for r in self.client.inventory()["targets"]], ["media"]
        )
        with self.assertRaises(AgentError):
            self.client.read("unlisted", "status")
        self.assertFalse(self.engine.calls)
        row = self.client.read("media", "status")
        self.assertFalse(row["adopted"])
        self.assertNotIn(self.engine.item["id"], repr(row))
        for action in ("metrics", "logs"):
            with self.assertRaises(AgentError):
                self.client.read("media", action)
        self.apply("adopt")
        self.assertEqual(
            self.client.read("media", "logs"),
            {"lines": 100, "errors": 1, "warnings": 1, "truncated": True},
        )
        self.assertEqual(
            self.client.read("media", "metrics"),
            {"cpu_percent": 1.55, "memory_bytes": 1572864},
        )
        self.assertTrue(
            all(
                call[-1] == "name=^/app$"
                for call in self.engine.calls
                if call[:2] == ("container", "ls")
            )
        )

    def test_explicit_adoption_grants_and_immutable_lifecycle(self):
        with self.assertRaises(AgentError):
            self.apply("stop")
        review = self.preview("adopt")
        self.engine.item["id"] = "f" * 64
        with self.assertRaises(AgentError):
            self.apply("adopt", review)
        self.assertTrue(self.apply("adopt")["adopted"])
        self.grant("status", "stop")
        with self.assertRaises(AgentError):
            self.apply("restart")
        self.assertEqual(self.apply("stop")["state"], "exited")
        self.grant("status", "start", "restart")
        self.assertEqual(self.apply("start")["state"], "running")
        self.assertEqual(self.apply("restart")["state"], "running")
        self.assertIn(("container", "restart", "f" * 64), self.engine.calls)
        self.engine.item["id"] = "c" * 64
        for action in ("adopt", "restart"):
            with self.assertRaises(AgentError):
                self.apply(action)

    def test_changed_state_or_policy_invalidates_the_review(self):
        self.apply("adopt")
        review = self.preview("stop")
        self.engine.item["started"] = "again"
        with self.assertRaises(AgentError):
            self.apply("stop", review)
        review = self.preview("stop")
        write(self.policy, self.base)
        with self.assertRaises(AgentError):
            self.apply("stop", review)
        self.assertEqual(self.engine.item["state"], "running")

    def test_preexisting_compose_owner_is_never_redeployed(self):
        self.engine.item.update(project="media", service="app")
        with self.assertRaises(AgentError):
            self.apply("adopt")
        write(
            self.policy, dict(self.base, compose={"project": "media", "service": "app"})
        )
        self.assertTrue(self.apply("adopt")["compose"])
        self.managed(release("b"), release("a"))
        for operation in ("deploy", "update", "rollback"):
            with self.assertRaises(AgentError):
                self.apply(operation)
        self.assertFalse(self.engine.up)

    def test_isolated_compose_release_update_and_rollback(self):
        self.engine.item = None
        old = dict(
            release("a"),
            network="bridge",
            port=8000,
            target_port=8080,
            config_volume="settings",
            media_volume="library",
            cache_name="service",
        )
        current = release("b")
        self.managed(old)
        self.engine.extra = True
        with self.assertRaises(AgentError):
            self.apply("deploy")
        self.engine.extra = False
        self.assertEqual(self.apply("deploy")["outcome"], "applied")
        service = self.engine.up[0]["services"]["app"]
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual([v["read_only"] for v in service["volumes"]], [False, True])
        self.assertNotIn("command", service)
        self.managed(current, old)
        self.apply("update")
        self.assertEqual(self.engine.item["image"], current["image"])
        self.apply("rollback")
        self.assertEqual(self.engine.item["image"], old["image"])
        self.engine.failed = True
        self.assertEqual(self.apply("update", rollback=True)["outcome"], "rolled_back")
        self.assertEqual(self.engine.item["image"], old["image"])
        self.assertTrue(
            all(
                "never" in args and "--no-deps" in args and "--no-build" in args
                for args in self.engine.calls
                if args[0] == "compose"
            )
        )

    def test_failed_update_never_replaces_foreign_container_or_assumes_grant(self):
        self.engine.item = None
        self.managed(release("a"))
        self.apply("deploy")
        self.managed(release("b"), release("a"))
        self.engine.failed = True
        self.engine.substituted = True
        with self.assertRaises(AgentError) as caught:
            self.apply("update", rollback=True)
        self.assertEqual(caught.exception.code, "uncertain")
        self.assertEqual(len(self.engine.up), 2)

    def test_unapproved_manifest_features_and_invalid_paths_are_rejected(self):
        for patch_value in (
            {"command": "not-allowed"},
            {"image": "image:latest"},
            {"network": "host"},
            {"user": "0:0"},
            {"config_volume": "../escape"},
            {"privileged": True},
            {"port": 5000},
            {"cache_name": "../unsafe"},
        ):
            self.managed(dict(release("a"), **patch_value))
            with self.assertRaises(AgentError):
                self.preview("deploy")
        write(self.policy, dict(self.base, container="--all"))
        with self.assertRaises(AgentError):
            self.client.read("media", "status")
        self.assertFalse(self.engine.calls)

    def test_adoption_state_must_be_private_and_durable(self):
        with patch.object(docker.os, "replace", side_effect=OSError("private-marker")):
            with self.assertRaises(AgentError) as caught:
                self.apply("adopt")
        self.assertEqual(caught.exception.code, "uncertain")
        self.assertFalse(self.client.read("media", "status")["adopted"])
        self.assertFalse(list(self.host.glob(".adopt-*")))
        self.apply("adopt")
        state = self.host / "adopted-media.json"
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        state.chmod(0o644)
        with self.assertRaises(AgentError):
            self.apply("stop")
        self.assertEqual(self.engine.item["state"], "running")

    def test_revoke_while_inspecting_prevents_lifecycle(self):
        self.apply("adopt")
        preview = self.preview("stop")
        original = self.engine
        seen = 0

        def revoke(*args, **kwargs):
            nonlocal seen
            if args[:2] == ("container", "inspect"):
                seen += 1
                if seen == 2:
                    self.grant("status")
            return original(*args, **kwargs)

        with patch.object(docker, "_run", side_effect=revoke):
            with self.assertRaises(AgentError) as caught:
                self.apply("stop", preview)
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(self.engine.item["state"], "running")
        self.assertNotIn(
            ("container", "stop", self.engine.item["id"]), self.engine.calls
        )

    def test_revoked_rollback_grant_during_update_is_honored(self):
        self.engine.item = None
        self.managed(release("a"))
        self.apply("deploy")
        self.managed(release("b"), release("a"))
        self.engine.failed = True
        original = self.engine

        def revoke(*args, **kwargs):
            if args[0] == "compose":
                self.grant("status", "update")
            return original(*args, **kwargs)

        with patch.object(docker, "_run", side_effect=revoke):
            with self.assertRaises(AgentError) as caught:
                self.apply("update", rollback=True)
        self.assertEqual(caught.exception.code, "uncertain")
        self.assertEqual(len(self.engine.up), 2)

    def test_healthy_update_with_unreadable_post_check_is_not_rolled_back(self):
        self.engine.item = None
        self.managed(release("a"))
        self.apply("deploy")
        self.managed(release("b"), release("a"))
        failed = False

        def transient(*args, **kwargs):
            nonlocal failed
            if (
                args[:2] == ("container", "inspect")
                and len(self.engine.up) == 2
                and not failed
            ):
                failed = True
                raise AgentError("unavailable")
            return self.engine(*args, **kwargs)

        with (
            patch.object(docker, "_run", side_effect=transient),
            self.assertRaises(AgentError) as error,
        ):
            self.apply("update", rollback=True)
        self.assertEqual(error.exception.code, "uncertain")
        self.assertTrue(failed)
        self.assertEqual(len(self.engine.up), 2)
        self.assertEqual(self.engine.item["image"], release("b")["image"])

    def test_host_grant_alone_never_authorizes_rollback(self):
        self.engine.item = None
        self.managed(release("a"))
        self.apply("deploy")
        self.managed(release("b"), release("a"))
        self.engine.failed = True
        with self.assertRaises(AgentError) as error:
            self.apply("update")
        self.assertEqual(error.exception.code, "uncertain")
        self.assertEqual(len(self.engine.up), 2)

    def test_stale_metrics_and_logs_withheld_after_revocation_or_replacement(self):
        self.apply("adopt")
        for event in ("grant", "replacement", "peer", "policy"):
            for action in ("metrics", "logs"):
                with self.subTest(action=action, event=event):
                    self.engine.item["id"] = "1" * 64
                    self.grant("status", "metrics", "logs")

                    def stale(*args, **kwargs):
                        result = self.engine(*args, **kwargs)
                        if args[0] in ("logs", "stats"):
                            if event == "grant":
                                self.grant("status")
                            elif event == "peer":
                                peer = self.host / "peer.json"
                                write(peer, json.loads(peer.read_text()))
                            elif event == "policy":
                                write(self.policy, self.base)
                            else:
                                self.engine.item["id"] = "e" * 64
                        return result

                    with (
                        patch.object(docker, "_run", side_effect=stale),
                        self.assertRaises(AgentError),
                    ):
                        self.client.read("media", action)

    def test_both_grants_required_and_approval_cannot_be_upgraded_or_downgraded(self):
        self.engine.item = None
        self.managed(release("a"))
        self.apply("deploy")
        self.managed(release("b"), release("a"))
        for enabled in (False, True):
            review = self.preview("update", rollback=enabled)
            with self.assertRaises(AgentError) as caught:
                self.apply("update", review, rollback=not enabled)
            self.assertEqual(caught.exception.code, "conflict")
            self.assertEqual(len(self.engine.up), 1)
        self.grant("status", "update")
        self.engine.failed = True
        with self.assertRaises(AgentError) as caught:
            self.apply("update", rollback=True)
        self.assertEqual(caught.exception.code, "uncertain")
        self.assertEqual(len(self.engine.up), 2)

    def test_only_strict_true_on_update_is_allowed_on_the_wire(self):
        payload = {
            "version": 1,
            "node": "test",
            "op": "preview",
            "target": "media",
            "action": "update",
            "actor": "a" * 64,
        }
        _validate(payload)
        _validate(dict(payload, allow_rollback=True))
        for value in ([], False, 1, "yes", None):
            with self.assertRaises(AgentError):
                _validate(dict(payload, allow_rollback=value))
        with self.assertRaises(AgentError):
            _validate(dict(payload, action="start", allow_rollback=True))
        with patch.object(self.client, "_exchange") as call:
            self.preview("update")
            self.assertNotIn("allow_rollback", call.call_args.kwargs)
            self.preview("update", rollback=True)
            self.assertIs(call.call_args.kwargs["allow_rollback"], True)
            with self.assertRaises(AgentError):
                self.preview("stop", rollback=True)
            with self.assertRaises(AgentError):
                self.preview("update", rollback=1)

    def test_nonzero_cli_without_positive_failure_evidence_never_rolls_back(self):
        self.engine.item = None
        self.managed(release("a"))
        self.apply("deploy")
        self.managed(release("b"), release("a"))
        old = self.engine.item.copy()
        for fault in (
            {"state": "running"},
            {"state": "restarting"},
            {"image": "different"},
        ):
            self.engine.item = old.copy()
            self.engine.failed = True
            before = len(self.engine.up)

            def failed(*args, **kwargs):
                try:
                    return self.engine(*args, **kwargs)
                except AgentError:
                    self.engine.item.update(fault)
                    raise

            with (
                patch.object(docker, "_run", side_effect=failed),
                self.assertRaises(AgentError) as error,
            ):
                self.apply("update", rollback=True)
            self.assertEqual(error.exception.code, "uncertain")
            self.assertEqual(len(self.engine.up), before + 1)


class DockerRunnerTests(unittest.TestCase):
    def test_unreaped_cli_is_bounded_and_holds_only_docker_lease(self):
        with tempfile.TemporaryDirectory() as base:
            directory = os.open(base, os.O_DIRECTORY | os.O_RDONLY)
            self.addCleanup(os.close, directory)
            read, write_fd = os.pipe()
            self.addCleanup(os.close, write_fd)
            entered, release = threading.Event(), threading.Event()
            child = Mock(
                pid=12345, stdin=None, stdout=os.fdopen(read, "rb"), returncode=None
            )

            def stalled():
                entered.set()
                release.wait(5)
                return -9

            child.wait.side_effect = stalled

            def kill_group(pid, sig):
                self.assertEqual(pid, child.pid)
                if sig == 0:
                    raise ProcessLookupError
                self.assertEqual(sig, docker.signal.SIGKILL)

            with (
                patch.object(docker.subprocess, "Popen", return_value=child) as popen,
                patch.object(docker.os, "killpg", side_effect=kill_group),
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                future = pool.submit(
                    docker._run, "stats", directory=directory, timeout=0.05
                )
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertIsInstance(future.exception(timeout=1), TimeoutError)
                    with self.assertRaises(BlockingIOError):
                        docker._run("stats", directory=directory)
                    popen.assert_called_once()
                    self.assertEqual(len(popen.call_args.kwargs["pass_fds"]), 1)
                finally:
                    release.set()
                deadline = time.monotonic() + 3
                while True:
                    try:
                        os.close(docker._lease(directory))
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail("Completed CLI did not release its lease.")
                        time.sleep(0.01)
            self.assertTrue(child.stdout.closed)

    def test_fixed_binary_timeout_and_bounded_output(self):
        with patch.object(docker, "_DOCKER", ("/usr/bin/printf",)):
            self.assertEqual(docker._run("hello"), b"hello")
            with self.assertRaises(AgentError):
                docker._run("%70000d", "1")
        with patch.object(docker, "_DOCKER", ("/bin/sleep",)):
            with self.assertRaises(TimeoutError):
                docker._run("3", timeout=0.05)
