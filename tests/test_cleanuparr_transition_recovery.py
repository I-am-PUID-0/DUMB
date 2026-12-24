"""Explicit same-name recreation preserves removed-target history and source."""

import copy
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from tests import test_cleanuparr_transition_creation as creation
from utils import cleanuparr_transition as transition
from utils import cleanuparr_transition_target as targets
from utils import cleanuparr_transition_recovery as recovery
from utils.cleanuparr_settings import CleanuparrSetupError


class RemovedTargetRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = creation.TargetCreationTests(
            "test_preview_proposes_missing_same_named_target_without_writes"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.plan = fixture.preview()
        fixture.fail_start = True
        with self.assertRaises(CleanuparrSetupError):
            fixture.prepare(self.plan)
        fixture.fail_start = False
        self.path = targets._receipt_path(fixture.source_name, fixture.directory)
        self.original_receipt = self.path.read_bytes()
        self.old_id = "a" * 32
        self.job_path = transition._path(
            self.old_id, directory=fixture.directory, create=True
        )
        transition.write_ownership(
            self.job_path,
            {
                **self.plan,
                "prepared_id": self.old_id,
                "status": "prepare_failed",
                "phase": "prepare_failed",
                "background_job": True,
            },
        )
        self.original_job = self.job_path.read_bytes()
        fixture.config["cleanuparr"]["instances"].pop(fixture.source_name)
        fixture.disk.write_text(json.dumps(fixture.config))

    def preview(self):
        f = self.fixture
        return transition.preview_transition(
            f.config,
            f.source_name,
            f.source_name,
            target_mode="create",
            directory=f.directory,
            manager=f.manager,
            handler=f.handler,
            recover_removed_target=True,
        )

    def prepare(self, plan, **overrides):
        f = self.fixture
        options = {
            "target_mode": "create",
            "target_fingerprint": plan["target_fingerprint"],
            "recover_removed_target": True,
            "recovery_fingerprint": plan["recovery"]["fingerprint"],
            "confirm_removed_target_recreation": True,
            "directory": f.directory,
            "client_factory": f.api.factory,
            "updater": f.updater,
        }
        options.update(overrides)
        return transition.prepare_transition(
            f.manager,
            f.handler,
            f.source_name,
            f.source_name,
            plan["source_fingerprint"],
            **options,
        )

    def test_options_and_preview_never_retire_history_or_recreate_target(self):
        f = self.fixture
        before = f.disk.read_bytes()
        options = transition.transition_options(
            f.config,
            f.source_name,
            directory=f.directory,
            manager=f.manager,
            handler=f.handler,
        )
        self.assertTrue(options["target_status"]["recovery"]["eligible"])
        plan = self.preview()
        self.assertEqual(plan["recovery"]["previous_prepared_ids"], [self.old_id])
        self.assertTrue(plan["target_creation"]["recovery_required"])
        self.assertEqual(f.disk.read_bytes(), before)
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        self.assertEqual(self.job_path.read_bytes(), self.original_job)
        self.assertFalse((self.path.parent / "history").exists())
        self.assertNotIn(f.source_name, f.config["cleanuparr"]["instances"])

    def test_explicit_same_name_recreation_preserves_originals_and_prepares_paused(
        self,
    ):
        f = self.fixture
        source = f.native_file.read_bytes()
        plan = self.preview()
        prepared = self.prepare(plan)
        self.assertEqual(prepared["status"], "prepared")
        self.assertTrue(f.handler.running)
        self.assertEqual(f.native_file.read_bytes(), source)
        self.assertEqual(self.job_path.read_bytes(), self.original_job)
        active = targets.read_ownership(self.path)
        archived = self.path.parent / "history" / active["recovery"]["history_id"]
        self.assertEqual(archived.read_bytes(), self.original_receipt)
        self.assertEqual(archived.stat().st_mode & 0o777, 0o600)
        self.assertEqual(archived.parent.stat().st_mode & 0o777, 0o700)
        self.assertTrue(f.api.policy["general"]["dryRun"])
        self.assertFalse(f.api.policy["seeker"]["searchEnabled"])
        starts = len(f.starts)
        again = self.prepare(plan)
        self.assertEqual(again["prepared_id"], prepared["prepared_id"])
        self.assertEqual(len(f.starts), starts)
        self.assertEqual(len(list(archived.parent.glob("*.json"))), 1)

    def test_missing_acknowledgment_and_stale_proof_do_not_archive(self):
        plan = self.preview()
        for overrides in (
            {"confirm_removed_target_recreation": False},
            {"recovery_fingerprint": "b" * 64},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(CleanuparrSetupError):
                    self.prepare(plan, **overrides)
                self.assertEqual(self.path.read_bytes(), self.original_receipt)
                self.assertFalse((self.path.parent / "history").exists())

    def test_ordinary_prepare_still_refuses_removed_retained_target(self):
        with self.assertRaisesRegex(CleanuparrSetupError, "changed or was removed"):
            self.fixture.prepare()
        self.assertEqual(self.path.read_bytes(), self.original_receipt)

    def test_source_drift_after_preview_is_refused_before_archiving(self):
        plan = self.preview()
        self.fixture.native_file.write_text(self.fixture.native_file.read_text() + " ")
        with self.assertRaises(CleanuparrSetupError):
            self.prepare(plan)
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        self.assertFalse((self.path.parent / "history").exists())

    def test_native_or_source_stop_evidence_prevents_recovery(self):
        original = transition.read_ownership(self.job_path)
        for key, value in {
            "source_stop_attempted": True,
            "source_stopped": True,
            "native_connections": [{"id": "native"}],
            "native_prepared": {"general": {}},
            "native_before": {},
            "target_identity": None,
            "failed_phase": "native_connections",
        }.items():
            with self.subTest(key=key):
                transition.write_ownership(self.job_path, {**original, key: value})
                with self.assertRaises(CleanuparrSetupError):
                    self.preview()
        transition.write_ownership(self.job_path, original)
        receipt = targets.read_ownership(self.path)
        targets.write_ownership(
            self.path, {**receipt, "runtime_identity": "native-ready"}
        )
        with self.assertRaises(CleanuparrSetupError):
            self.preview()

    def test_target_configuration_reappearing_in_disk_or_ram_is_not_adopted(self):
        f = self.fixture
        row = copy.deepcopy(targets.read_ownership(self.path)["proposal"])
        for saved in (False, True):
            with self.subTest(saved=saved):
                value = json.loads(f.disk.read_text()) if saved else f.config
                value["cleanuparr"]["instances"][f.source_name] = row
                if saved:
                    f.disk.write_text(json.dumps(value))
                with self.assertRaises(CleanuparrSetupError):
                    self.preview()
                if not saved:
                    f.config["cleanuparr"]["instances"].pop(f.source_name)

    def test_remaining_credential_or_native_path_is_never_removed(self):
        f = self.fixture
        with patch.object(recovery.os.path, "lexists", return_value=True):
            with self.assertRaises(CleanuparrSetupError):
                self.preview()
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        self.assertTrue(f.handler.running)

    def test_history_copy_interruption_leaves_old_active_receipt_blocking_normal_create(
        self,
    ):
        plan = self.preview()
        writer = recovery.write_receipt
        with patch.object(
            recovery,
            "write_receipt",
            side_effect=OSError("fixture before fresh reservation"),
        ):
            with self.assertRaises(OSError):
                self.prepare(plan)
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        self.assertEqual(len(list((self.path.parent / "history").glob("*.json"))), 1)
        with self.assertRaises(CleanuparrSetupError):
            self.fixture.preview()
        self.assertEqual(self.prepare(plan)["status"], "prepared")
        self.assertIs(recovery.write_receipt, writer)

    def test_post_publication_interruption_retains_one_acknowledged_resumable_generation(
        self,
    ):
        plan = self.preview()
        writer = recovery.write_receipt

        def uncertain(path, record):
            writer(path, record)
            raise OSError("fixture after reservation")

        with patch.object(recovery, "write_receipt", side_effect=uncertain):
            with self.assertRaises(OSError):
                self.prepare(plan)
        receipt = targets.read_ownership(self.path)
        self.assertTrue(receipt["recovery"]["confirmed"])
        self.assertFalse(receipt["configuration_written"])
        self.assertEqual(self.prepare(plan)["status"], "prepared")
        self.assertEqual(len(list((self.path.parent / "history").glob("*.json"))), 1)

    def test_live_worker_process_or_listener_prevents_recovery(self):
        from utils import cleanuparr_transition_jobs as jobs

        f = self.fixture
        key = (os.path.abspath(f.directory), f.source_name, f.source_name)
        with patch.dict(
            jobs._JOBS,
            {
                key: {
                    "prepared_id": "b" * 32,
                    "worker": Mock(is_alive=Mock(return_value=True)),
                }
            },
        ):
            with self.assertRaises(CleanuparrSetupError):
                self.preview()
        name = targets.read_ownership(self.path)["proposal"]["process_name"]
        with patch.dict(f.handler.process_names, {name: Mock()}):
            with self.assertRaises(CleanuparrSetupError):
                self.preview()
        with patch.object(recovery.socket, "socket") as connection:
            connection.return_value.__enter__.return_value.connect_ex.return_value = 0
            with self.assertRaises(CleanuparrSetupError):
                self.preview()
        self.assertEqual(self.path.read_bytes(), self.original_receipt)

    def test_another_removed_early_failure_requires_a_new_acknowledged_generation(self):
        f = self.fixture
        plan = self.preview()
        f.fail_start = True
        with self.assertRaises(CleanuparrSetupError):
            self.prepare(plan)
        failed = self.path.read_bytes()
        next_id = "b" * 32
        next_job = transition._path(next_id, directory=f.directory)
        transition.write_ownership(
            next_job, {**plan, "prepared_id": next_id, "status": "prepare_failed"}
        )
        next_bytes = next_job.read_bytes()
        f.config["cleanuparr"]["instances"].pop(f.source_name)
        f.disk.write_text(json.dumps(f.config))
        fresh = self.preview()
        self.assertNotEqual(
            fresh["recovery"]["fingerprint"], plan["recovery"]["fingerprint"]
        )
        self.assertEqual(fresh["recovery"]["previous_prepared_ids"], [next_id])
        with self.assertRaises(CleanuparrSetupError):
            self.prepare(plan)
        f.fail_start = False
        self.assertEqual(self.prepare(fresh)["status"], "prepared")
        archives = [
            path.read_bytes() for path in (self.path.parent / "history").glob("*.json")
        ]
        self.assertCountEqual(archives, [self.original_receipt, failed])
        self.assertEqual(self.job_path.read_bytes(), self.original_job)
        self.assertEqual(next_job.read_bytes(), next_bytes)

    def test_archive_and_fresh_reservation_hold_source_target_admission(self):
        from utils import cleanuparr_transition_jobs as jobs

        plan = self.preview()
        archive = recovery._archive_copy
        admission = []

        def check(*args):
            def contender():
                acquired = jobs._LOCK.acquire(blocking=False)
                admission.append(acquired)
                if acquired:
                    jobs._LOCK.release()

            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            return archive(*args)

        with patch.object(recovery, "_archive_copy", side_effect=check):
            self.prepare(plan)
        self.assertEqual(admission, [False])

    def test_reappearing_target_is_rechecked_before_history_publication(self):
        f = self.fixture
        plan = self.preview()
        inspect = recovery.inspect_recreation
        count = 0
        changed = copy.deepcopy(targets.read_ownership(self.path)["proposal"])

        def concurrent(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                f.config["cleanuparr"]["instances"][f.source_name] = changed
            return inspect(*args, **kwargs)

        with patch.object(recovery, "inspect_recreation", side_effect=concurrent):
            with self.assertRaises(CleanuparrSetupError):
                recovery.reserve_recreation(
                    f.manager,
                    f.handler,
                    f.source_name,
                    f.source_name,
                    f.directory,
                    source_fingerprint=plan["source_fingerprint"],
                    target_fingerprint=plan["target_fingerprint"],
                    recovery_fingerprint=plan["recovery"]["fingerprint"],
                )
        self.assertIs(f.config["cleanuparr"]["instances"][f.source_name], changed)
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        self.assertFalse((self.path.parent / "history").exists())

    def test_real_api_queues_same_name_recreation_only_after_explicit_review(self):
        if os.environ.get("DUMB_CLEANUPARR_RECOVERY_API_CHILD") != "1":
            with tempfile.TemporaryDirectory(
                prefix="dumb-cleanuparr-recovery-auth-"
            ) as auth_root:
                child = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "unittest",
                        "tests.test_cleanuparr_transition_recovery.RemovedTargetRecoveryTests.test_real_api_queues_same_name_recreation_only_after_explicit_review",
                    ],
                    cwd=self.fixture.defaults_path.parents[1],
                    env={
                        **os.environ,
                        "DUMB_CLEANUPARR_RECOVERY_API_CHILD": "1",
                        "DUMB_AUTH_CONFIG_PATH": str(Path(auth_root) / "users.json"),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            return
        from fastapi import FastAPI
        from api.routers import cleanuparr as router
        from utils import cleanuparr_settings as settings
        from utils import cleanuparr_transition_jobs as jobs

        f = self.fixture
        self.enterContext(patch.object(transition, "_DIRECTORY", f.directory))
        self.enterContext(patch.object(router, "CONFIG_MANAGER", f.manager))
        self.enterContext(patch.object(router, "_mutation_guard", nullcontext))
        self.enterContext(patch.object(targets, "_wait_ready", return_value=None))
        original_auth = settings.authenticated_client
        self.enterContext(
            patch.object(
                transition,
                "authenticated_client",
                side_effect=lambda *args, **kwargs: original_auth(
                    *args, **{**kwargs, "client_factory": f.api.factory}
                ),
            )
        )
        app = FastAPI()
        app.include_router(router.cleanuparr_router, prefix="/process")
        app.dependency_overrides[router.get_optional_current_user] = (
            lambda: "fixture-admin"
        )
        app.dependency_overrides[router.get_process_handler] = lambda: f.handler
        app.dependency_overrides[router.get_updater] = lambda: f.updater

        async def request(method, route, body=None, query=None):
            messages, consumed = [], False

            async def receive():
                nonlocal consumed
                if consumed:
                    return {"type": "http.disconnect"}
                consumed = True
                return {
                    "type": "http.request",
                    "body": json.dumps(body).encode() if body is not None else b"",
                    "more_body": False,
                }

            async def send(message):
                messages.append(message)

            path = "/process/cleanuparr-transition/" + route
            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": urlencode(query or {}).encode(),
                    "root_path": "",
                    "headers": [(b"content-type", b"application/json")],
                    "server": ("fixture", 80),
                    "client": ("127.0.0.1", 1234),
                },
                receive,
                send,
            )
            code = next(
                message["status"]
                for message in messages
                if message["type"] == "http.response.start"
            )
            return code, json.loads(
                b"".join(
                    message.get("body", b"")
                    for message in messages
                    if message["type"] == "http.response.body"
                )
            )

        code, options = asyncio.run(
            request("GET", "options", query={"source_instance": f.source_name})
        )
        self.assertEqual(code, 200)
        self.assertTrue(options["target_status"]["recovery"]["eligible"])
        f.config["cleanuparr"]["instances"][f.source_name] = copy.deepcopy(
            targets.read_ownership(self.path)["proposal"]
        )
        try:
            with patch.object(router, "prepare_transition") as legacy:
                for mode in (None, "existing"):
                    invalid = {
                        "source_instance": f.source_name,
                        "recover_removed_target": True,
                        "source_fingerprint": self.plan["source_fingerprint"],
                        "target_fingerprint": self.plan["target_fingerprint"],
                        "recovery_fingerprint": "b" * 64,
                        "confirm_removed_target_recreation": True,
                    }
                    if mode is not None:
                        invalid["target_mode"] = mode
                    code, _error = asyncio.run(request("POST", "prepare", invalid))
                    self.assertEqual(code, 409)
                legacy.assert_not_called()
        finally:
            f.config["cleanuparr"]["instances"].pop(f.source_name)
        selection = {
            "source_instance": f.source_name,
            "target_instance": f.source_name,
            "target_mode": "create",
            "recover_removed_target": True,
        }
        code, plan = asyncio.run(request("POST", "preview", selection))
        self.assertEqual(code, 200)
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        payload = {
            **selection,
            "source_fingerprint": plan["source_fingerprint"],
            "target_fingerprint": plan["target_fingerprint"],
            "recovery_fingerprint": plan["recovery"]["fingerprint"],
        }
        code, _error = asyncio.run(request("POST", "prepare", payload))
        self.assertEqual(code, 409)
        self.assertEqual(self.path.read_bytes(), self.original_receipt)
        code, queued = asyncio.run(
            request(
                "POST",
                "prepare",
                {**payload, "confirm_removed_target_recreation": True},
            )
        )
        self.assertEqual(code, 200)
        with jobs._LOCK:
            worker = jobs._WORKERS.get(queued["prepared_id"])
        if worker is not None:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        code, final = asyncio.run(
            request("GET", "status", query={"prepared_id": queued["prepared_id"]})
        )
        self.assertEqual(code, 200)
        self.assertEqual(final["status"], "prepared")
        self.assertEqual(final["recovery"]["previous_prepared_ids"], [self.old_id])
        self.assertEqual(self.job_path.read_bytes(), self.original_job)
        self.assertTrue(f.handler.running)


class KernelProcessInspectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dumb-cleanuparr-proc-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.process = self.root / "2"
        self.process.mkdir()
        (self.process / "cmdline").write_bytes(b"")
        self.status = self.process / "status"
        self.status.write_text("Name:\tkthreadd\nPid:\t2\nKthread:\t1\n")
        self.proposal = {
            "process_name": "Cleanuparr Example",
            "runtime_dir": "/opt/cleanuparr/example",
            "port": 11012,
        }
        self.handler = SimpleNamespace(process_names={})
        scandir = os.scandir
        readlink = os.readlink
        self.enterContext(
            patch.object(
                recovery.os,
                "scandir",
                side_effect=lambda path: scandir(
                    self.root if path == "/proc" else path
                ),
            )
        )

        def denied_executable(path, *args, **kwargs):
            if os.fspath(path) == str(self.process / "exe"):
                raise PermissionError("fixture unprivileged /proc/2/exe")
            return readlink(path, *args, **kwargs)

        self.enterContext(
            patch.object(recovery.os, "readlink", side_effect=denied_executable)
        )
        connection = self.enterContext(patch.object(recovery.socket, "socket"))
        connection.return_value.__enter__.return_value.connect_ex.return_value = 111

    def test_proven_kernel_thread_does_not_block_native_process_absence(self):
        recovery._runtime_process_absent(self.handler, self.proposal)

    def test_empty_userspace_or_unknown_kernel_metadata_remains_blocked(self):
        for text in (
            "Pid:\t2\nKthread:\t0\n",
            "Name:\tkthreadd\nPid:\t2\n",
            "Pid:\t2\nKthread:\tunknown\n",
            "Pid:\t2\nKthread:\t1\nKthread:\t0\n",
            "Pid:\t3\nKthread:\t1\n",
            "Pid:\t2\nPid:\t3\nKthread:\t1\n",
            "Name:\t\rKthread:\t1\nPid:\t2\n",
        ):
            with self.subTest(status=text):
                self.status.write_text(text)
                with self.assertRaises(CleanuparrSetupError):
                    recovery._runtime_process_absent(self.handler, self.proposal)

    def test_unreadable_classification_remains_blocked(self):
        original = os.open

        def denied(path, *args, **kwargs):
            if os.fspath(path) == str(self.status):
                raise PermissionError("fixture status inaccessible")
            return original(path, *args, **kwargs)

        with patch.object(recovery.os, "open", side_effect=denied):
            with self.assertRaises(CleanuparrSetupError):
                recovery._runtime_process_absent(self.handler, self.proposal)

    def test_verified_native_executable_is_never_ignored_by_kernel_status(self):
        with patch.object(
            recovery.os, "readlink", return_value="/opt/cleanuparr/example/Cleanuparr"
        ):
            with self.assertRaises(CleanuparrSetupError):
                recovery._runtime_process_absent(self.handler, self.proposal)


if __name__ == "__main__":
    unittest.main()
