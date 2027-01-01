"""Low-space migration runs real manager/executor/archive recovery callbacks."""

import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from utils.backup_storage import BackupStorage
from utils.infinidysk_v2_execution import InfiniDyskV2Executor
from utils.infinidysk_v2_inventory import tree_fingerprint
from utils.infinidysk_v2_migration import InfiniDyskV2MigrationError
from utils.infinidysk_v2_runtime import (
    COMMIT,
    MARKER,
    RELEASE,
    native_auth,
    runtime_dir,
)


class LowSpacePipelineTests(unittest.TestCase):
    def setUp(self):
        # Compose the established supported-schema fixture without inheriting
        # its tests or replacing the manager/executor orchestration under test.
        from tests import test_infinidysk_v2_migration as fixtures

        self.fixture = fixtures.InfiniDyskV2MigrationTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.source = self.fixture.source
        self.config = self.fixture.config
        self.config.config.update(puid=os.geteuid() or 1000, pgid=os.getegid() or 1000)
        self.config.config["infinidysk"]["enabled"] = True
        self.config.config["backup_storage"] = {
            "profiles": {},
            "default_destination_id": "",
        }
        self.file_id = "11111111-1111-4111-8111-111111111111"
        self.history_id = "22222222-2222-4222-8222-222222222222"
        with sqlite3.connect(self.source / "db.sqlite") as database:
            database.executescript(
                "CREATE TABLE DavItems(Id TEXT,Name TEXT,Type INTEGER,Path TEXT);"
                "CREATE TABLE HistoryItems(Id TEXT, DownloadStatus INTEGER);"
            )
            database.execute(
                "INSERT INTO DavItems VALUES(?,?,2,?)",
                (self.file_id, "movie.mkv", "/content/example/movie.mkv"),
            )
            database.execute("INSERT INTO HistoryItems VALUES(?,1)", (self.history_id,))
        self.archive = self.fixture.root / "mounted-archives"
        self.archive.mkdir(mode=0o700)
        self.storage = BackupStorage(
            self.config, state_root=self.fixture.root / "archive-control"
        )
        self.storage.save_profile(
            {
                "id": "nas",
                "name": "Migration archive",
                "path": str(self.archive),
                "enabled": True,
            }
        )
        self.handler = self.Handler()
        self.handler.start_process("InfiniDysk")
        self.handler.start_process("rclone InfiniDysk")
        self.fixture.handler = self.handler
        self.executor = InfiniDyskV2Executor(self.handler, self.config)
        self.executor.gate = None  # Existing fixture cleanup only joins owned workers.
        self.fixture.executor = self.executor
        self.fixture.manager = self.fixture.new_manager()
        self.fixture.managers.append(self.fixture.manager)
        self.manager = self.fixture.manager
        runtime = runtime_dir(self.config.config["infinidysk"])
        runtime.mkdir()
        binary = runtime / "infinidysk"
        binary.write_bytes(b"reserved pinned low-space runtime fixture")
        binary.chmod(0o755)
        (runtime / "version.txt").write_text(RELEASE)
        (runtime / "commit.txt").write_text(COMMIT)
        (runtime / MARKER).write_text(
            json.dumps(
                {
                    "commit": COMMIT,
                    "release": RELEASE,
                    "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                }
            )
        )
        self.bad_report = False
        self.native_candidates = []
        self.patches = []
        # The real runtime-state writer uses the global accessor. Keep it in
        # the same temporary scope as the manager/executor, including on CI
        # hosts where the ordinary controller configuration is not writable.
        # Load the dependency graph before replacing the real configuration.
        # Otherwise isolated discovery initializes its logger from a partial
        # migration fixture inside the worker.
        importlib.import_module("utils.dependency_map")
        self.start_patch(patch("utils.config_loader.CONFIG_MANAGER", self.config))
        for target, value in (
            ("utils.backup_storage.get_backup_storage", self.storage),
            ("utils.infinidysk_v2_space_control.get_backup_storage", self.storage),
            ("utils.infinidysk_v2_space_control.preflight_reuse", None),
            ("utils.infinidysk_v2_execution.install_v2_runtime", (True, None)),
            ("utils.infinidysk_v2_execution.prepare_import_history", {"version": 1}),
            (
                "utils.infinidysk_v2_execution.remove_history_guard",
                {"history_guard_removed": True},
            ),
            ("utils.infinidysk_v2_execution.mount_records", []),
        ):
            self.start_patch(patch(target, return_value=value))
        self.start_patch(
            patch(
                "utils.infinidysk_v2_execution.configure_v2_runtime",
                side_effect=self.configure_native,
            )
        )
        for target in (
            "utils.infinidysk_v2_execution.native_api_request",
            "utils.infinidysk_v2_consumer_recovery.native_api_request",
        ):
            self.start_patch(patch(target, side_effect=self.health))
        for target in (
            "utils.infinidysk_v2_execution.delivery_mount_ready",
            "utils.infinidysk_v2_consumer_recovery.delivery_mount_ready",
        ):
            self.start_patch(patch(target, side_effect=self.delivery))
        self.start_patch(
            patch.object(self.executor, "preflight", return_value={"blockers": []})
        )
        self.start_patch(
            patch(
                "utils.infinidysk_v2_execution.NativeCandidate", side_effect=self.native
            )
        )
        self.config.save_config()

    def start_patch(self, item):
        result = item.start()
        self.patches.append(item)
        self.addCleanup(item.stop)
        return result

    class Handler:
        def __init__(self):
            self.process_names, self.processes = {}, {}
            self.shutting_down = False
            self.calls = []
            self.next_pid = 500000

        def _prefixed_name(self, name):
            return name

        def start_process(self, name):
            self.next_pid += 1
            process = SimpleNamespace(pid=self.next_pid, poll=lambda: None)
            self.process_names[name] = process
            self.processes[name] = {"name": name, "process_obj": process}
            self.calls.append(("start", name))
            return True, None

        start_prepared_process = start_process

        def stop_process(self, name):
            self.process_names.pop(name, None)
            self.processes.pop(name, None)
            self.calls.append(("stop", name))

    def configure_native(self, _handler, _name, service):
        # The fake importer never executes a native binary, but activation still
        # verifies the real owned runtime marker and staged private credentials.
        native_auth(service)
        service["command"] = [str(runtime_dir(service) / "infinidysk")]
        return True, None

    def health(self, *_args, **_kwargs):
        if not self.executor._running("InfiniDysk"):
            raise ConnectionError("The fixture native owner is not registered")
        return {"status": 200}

    def delivery(self, *_args, **_kwargs):
        return self.executor._running("InfiniDysk") and self.executor._running(
            "rclone InfiniDysk"
        )

    def native(
        self, service, candidate, private, uid, gid, timezone, legacy_env, **options
    ):
        owner = self

        class Native:
            stopped = False

            def __enter__(self):
                self.path = Path(candidate)
                owner.native_candidates.append(self.path)
                return self

            def wait_import(self, migrate, progress):
                if getattr(owner, "native_started", None) is not None:
                    (self.path / "partial-native-output").write_text(
                        "disposable v2 output"
                    )
                    owner.native_started.set()
                    if not owner.native_release.wait(timeout=5):
                        raise TimeoutError(
                            "native fixture cancellation was not released"
                        )
                    options["check_cancel"]()
                with sqlite3.connect(self.path / "infinidysk.sqlite") as database:
                    database.executescript(
                        "CREATE TABLE items(id BLOB,name TEXT,kind INTEGER);"
                        "CREATE TABLE history(id BLOB);"
                        "CREATE TABLE config(key TEXT,value TEXT);"
                    )
                    database.execute(
                        "INSERT INTO config VALUES('sab',?)",
                        (
                            json.dumps(
                                {"api_key": legacy_env["FRONTEND_BACKEND_API_KEY"]}
                            ),
                        ),
                    )
                    if not owner.bad_report:
                        database.execute(
                            "INSERT INTO items VALUES(?,?,2)",
                            (uuid.UUID(owner.file_id).bytes, "movie.mkv"),
                        )
                    database.execute(
                        "INSERT INTO history VALUES(?)",
                        (uuid.UUID(owner.history_id).bytes,),
                    )
                if owner.bad_report:
                    return (
                        "Imported 0 directories, 0 files, 0 NZBs, 1 history rows, 0 queued jobs\n"
                        "  fetched 0 articles to learn segment sizes\n"
                        "Files not carried over: 1\n"
                        "  1: segment sizes unknown: connection refused\n"
                        "    /content/example/movie.mkv\n"
                    )
                return "Imported 0 directories, 1 files, 0 NZBs, 1 history rows, 0 queued jobs"

            def __exit__(self, *unused):
                self.stopped = True

        return Native()

    def preview(self):
        preview = self.manager.preview(
            {
                "mode": "migrate",
                "mount_backend": "rclone",
                "import_strategy": "preserve",
                "backup_destination_id": "nas",
                "reclaim_source_space": True,
            }
        )
        self.assertTrue(preview["ready"], preview["blockers"])
        self.assertIn("archive_recovery", preview["required_acknowledgements"])
        return preview, {
            "preview_token": preview["preview_token"],
            "confirmation": preview["confirmation_text"],
            "acknowledgements": dict.fromkeys(
                preview["required_acknowledgements"], True
            ),
        }

    def wait(self, response):
        self.manager._thread.join(timeout=10)
        self.assertFalse(
            self.manager._thread.is_alive(), "owned migration worker did not finish"
        )
        return self.manager.get_job(response["job"]["job_id"])["job"]

    def assert_installed_release_record(self):
        state = Path(self.config.file_path).parent / "updates" / "infinidysk-v2"
        records = list(state.glob("installed-release-*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text())
        service = self.config.config["infinidysk"]
        self.assertEqual(record["runtime"], str(runtime_dir(service)))
        self.assertEqual(record["data_dir"], service["v2_data_dir"])
        self.assertEqual(record["release_metadata"]["release"], RELEASE)

    def test_rehearsal_rebinds_preview_then_cutover_and_rollback_restore_real_archive(
        self,
    ):
        original = tree_fingerprint(self.source, scratch_root=self.fixture.root)
        preview, request = self.preview()
        rehearsal = self.wait(self.manager.rehearse(request))
        self.assertEqual("rehearsed", rehearsal["status"], rehearsal)
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )
        self.assertFalse(self.native_candidates[-1].exists())
        completed = self.wait(
            self.manager.start({**request, "rehearsal_job_id": rehearsal["job_id"]})
        )
        self.assertEqual("completed", completed["status"], completed)
        self.assert_installed_release_record()
        self.assertFalse(self.source.exists())
        self.assertEqual("2", self.config.config["infinidysk"]["runtime_generation"])
        self.assertTrue(
            Path(self.config.config["infinidysk"]["v2_data_dir"])
            .joinpath("infinidysk.sqlite")
            .exists()
        )
        private = self.manager._read(self.manager._job_path(completed["job_id"]))
        self.assertTrue(
            private["snapshot"]["space_recovery"]["native_mutations_authorized"]
        )
        self.assertTrue(private["accepted_import"]["validated"])
        result = self.manager.rollback(
            {
                "job_id": completed["job_id"],
                "confirmation": completed["rollback_confirmation_text"],
                "acknowledge_discard_v2_writes": True,
            }
        )["job"]
        self.assertEqual("rolled_back", result["status"], result)
        self.assertEqual("1", self.config.config["infinidysk"]["runtime_generation"])
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )
        self.assertTrue(list(self.archive.rglob("*.tar")))

    def test_cancel_at_restore_checkpoint_never_stops_restored_owners_again(self):
        original = tree_fingerprint(self.source, scratch_root=self.fixture.root)
        _, request = self.preview()
        restored, resume = threading.Event(), threading.Event()
        restore = self.executor._restore_original

        def pause_after_restore(*args):
            restore(*args)
            restored.set()
            if not resume.wait(5):
                raise TimeoutError("restore handoff")

        self.handler.calls.clear()
        with (
            patch.object(
                self.executor, "_restore_original", side_effect=pause_after_restore
            ),
            patch.object(
                self.executor, "rollback", wraps=self.executor.rollback
            ) as rollback,
        ):
            response = self.manager.rehearse(request)
            try:
                self.assertTrue(restored.wait(5))
                job = self.manager.get_job(response["job"]["job_id"])["job"]
                self.manager.cancel(
                    {
                        "job_id": job["job_id"],
                        "confirmation": job["cancel_confirmation_text"],
                    }
                )
            finally:
                resume.set()
            result = self.wait(response)
        self.assertEqual(result["status"], "cancelled", result)
        self.assertTrue(result["result"]["source_restored"])
        rollback.assert_not_called()
        for view in (result, self.manager._read(self.manager._job_path(job["job_id"]))):
            self.assertTrue(view["cancel_requested"])
            stages = {row["id"]: row for row in view["stage_progress"]["steps"]}
            for step in ("restore_v1", "cleanup_test"):
                self.assertEqual(stages[step]["state"], "completed", stages)
                self.assertIsInstance(stages[step]["completed_at"], int)
        self.assertEqual(
            self.handler.calls,
            [
                ("stop", "rclone InfiniDysk"),
                ("stop", "InfiniDysk"),
                ("start", "InfiniDysk"),
                ("start", "rclone InfiniDysk"),
            ],
        )
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )
        self.assertFalse(self.native_candidates[-1].exists())
        self.assertFalse(self.manager.has_blocking_job())

    def test_cancelled_native_import_restores_reclaimed_v1_from_verified_archive(self):
        self.native_started = threading.Event()
        self.native_release = threading.Event()
        self.addCleanup(self.native_release.set)
        original = tree_fingerprint(self.source, scratch_root=self.fixture.root)
        _, request = self.preview()
        response = self.manager.rehearse(request)
        self.assertTrue(self.native_started.wait(timeout=5))
        self.assertFalse(self.source.exists())
        job = self.manager.get_job(response["job"]["job_id"])["job"]
        self.manager.cancel(
            {"job_id": job["job_id"], "confirmation": job["cancel_confirmation_text"]}
        )
        self.native_release.set()
        restored = self.wait(response)
        self.assertEqual("cancelled", restored["status"], restored)
        self.assertTrue(restored["result"]["source_restored"])
        self.assertFalse(self.manager.has_blocking_job())
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )
        self.assertFalse(self.native_candidates[-1].exists())
        self.assertTrue(list(self.archive.rglob("*.tar")))
        self.assertEqual("1", self.config.config["infinidysk"]["runtime_generation"])

    def test_provider_skip_requires_review_and_rehearsal_restores_v1_archive(self):
        self.bad_report = True
        original = tree_fingerprint(self.source, scratch_root=self.fixture.root)
        _, request = self.preview()
        result = self.wait(self.manager.rehearse(request))
        self.assertEqual("rehearsed", result["status"], result)
        self.assertTrue(result["result"]["validated"])
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )
        self.assertEqual(1, result["import_report"]["skipped_files"])
        self.assertEqual("review_required", result["import_report"]["status"])
        self.assertTrue(result["import_report"]["review_required"])
        self.assertEqual([], result["import_report"]["blocking_reasons"])
        private = self.manager._read(self.manager._job_path(result["job_id"]))
        self.assertEqual("restored", private["snapshot"]["space_recovery"]["state"])
        self.assertTrue(self.executor._running("InfiniDysk"))
        self.assertTrue(self.executor._running("rclone InfiniDysk"))
        proof = self.manager._read_omission_proof(private)
        self.assertEqual(
            proof["review_digest"], result["import_report"]["review_digest"]
        )
        self.assertEqual(1, len(proof["omitted"]))
        self.assertEqual(
            "segment sizes unknown: connection refused", proof["omitted"][0]["reason"]
        )
        raw = self.manager.get_report(result["job_id"])
        self.assertIn("segment sizes unknown", str(raw))
        self.assertFalse(self.native_candidates[-1].exists())
        self.assertTrue(list(self.archive.rglob("*.tar")))
        self.assertFalse(self.manager.has_blocking_job())
        self.assertEqual("1", self.config.config["infinidysk"]["runtime_generation"])

    def test_prepared_provider_skip_keeps_candidate_until_exact_consent_then_activates(
        self,
    ):
        self.bad_report = True
        original = tree_fingerprint(self.source, scratch_root=self.fixture.root)
        _, request = self.preview()
        prepared = self.wait(self.manager.prepare(request))
        self.assertEqual("prepared", prepared["status"], prepared)
        self.assertTrue(prepared["can_activate"])
        self.assertTrue(prepared["can_rollback"])
        self.assertTrue(self.manager.has_blocking_job())
        self.assertFalse(self.source.exists())
        self.assertTrue(self.native_candidates[-1].is_dir())
        self.assertEqual(1, len(self.native_candidates))
        self.assertFalse(self.executor._running("InfiniDysk"))
        self.assertFalse(self.executor._running("rclone InfiniDysk"))
        self.assertTrue(list(self.archive.rglob("*.tar")))
        self.assertEqual("1", self.config.config["infinidysk"]["runtime_generation"])
        report = prepared["import_report"]
        self.assertEqual("review_required", report["status"])
        self.assertTrue(report["review_required"])
        self.assertEqual([], report["blocking_reasons"])
        private = self.manager._read(self.manager._job_path(prepared["job_id"]))
        proof = self.manager._read_omission_proof(private)
        self.assertEqual(proof["review_digest"], report["review_digest"])
        self.assertEqual(1, len(proof["omitted"]))
        activation = {
            "job_id": prepared["job_id"],
            "confirmation": prepared["activate_confirmation"],
        }
        for payload in (
            activation,
            {
                **activation,
                "acknowledgements": {"skipped_media": True},
                "skip_review_digest": "0" * 64,
            },
        ):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(
                    InfiniDyskV2MigrationError, "acknowledge the skipped items"
                ):
                    self.manager.activate(payload)
                self.assertEqual(
                    "prepared",
                    self.manager.get_job(prepared["job_id"])["job"]["status"],
                )
                self.assertTrue(self.native_candidates[-1].is_dir())
                self.assertEqual(1, len(self.native_candidates))
        completed = self.wait(
            self.manager.activate(
                {
                    **activation,
                    "acknowledgements": {"skipped_media": True},
                    "skip_review_digest": report["review_digest"],
                }
            )
        )
        self.assertEqual("completed", completed["status"], completed)
        self.assert_installed_release_record()
        self.assertEqual(
            1,
            len(self.native_candidates),
            "activation must reuse the prepared conversion",
        )
        self.assertFalse(self.source.exists())
        self.assertEqual("2", self.config.config["infinidysk"]["runtime_generation"])
        restored = self.wait(
            self.manager.rollback(
                {
                    "job_id": completed["job_id"],
                    "confirmation": completed["rollback_confirmation_text"],
                    "acknowledge_discard_v2_writes": True,
                }
            )
        )
        self.assertEqual("rolled_back", restored["status"], restored)
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )

    def test_failure_after_target_promotion_restores_original_data_and_configuration(
        self,
    ):
        original = tree_fingerprint(self.source, scratch_root=self.fixture.root)
        preview, request = self.preview()
        rehearsal = self.wait(self.manager.rehearse(request))
        self.assertEqual("rehearsed", rehearsal["status"], rehearsal)
        with patch(
            "utils.infinidysk_v2_execution.configure_v2_runtime",
            return_value=(False, "fixture failure"),
        ):
            result = self.wait(
                self.manager.start({**request, "rehearsal_job_id": rehearsal["job_id"]})
            )
        self.assertEqual("failed_restored", result["status"], result)
        self.assertEqual(
            original, tree_fingerprint(self.source, scratch_root=self.fixture.root)
        )
        self.assertEqual("1", self.config.config["infinidysk"]["runtime_generation"])
        self.assertFalse(Path(self.config.config["infinidysk"]["v2_data_dir"]).exists())


class LowSpaceRuntimeStateScopeTests(unittest.TestCase):
    def test_real_activation_ignores_unwritable_unrelated_global_configuration(self):
        unrelated = SimpleNamespace(
            file_path="/proc/dumb-test-config/dumb_config.json",
            get=lambda key: None,
        )
        with patch("utils.config_loader.CONFIG_MANAGER", unrelated):
            fixture = LowSpacePipelineTests(methodName="runTest")
            try:
                fixture.setUp()
                _, request = fixture.preview()
                prepared = fixture.wait(fixture.manager.prepare(request))
                self.assertEqual("prepared", prepared["status"], prepared)
                completed = fixture.wait(
                    fixture.manager.activate(
                        {
                            "job_id": prepared["job_id"],
                            "confirmation": prepared["activate_confirmation"],
                        }
                    )
                )
                self.assertEqual("completed", completed["status"], completed)
                fixture.assert_installed_release_record()
            finally:
                self.assertTrue(fixture.doCleanups())


if __name__ == "__main__":
    unittest.main()
