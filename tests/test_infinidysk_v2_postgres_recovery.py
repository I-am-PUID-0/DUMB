"""A DUMB-authorized native transfer was switched in the application's UI."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests import test_infinidysk_v2_postgres as fixtures
from tests.test_installation_recovery_boot import definitions
from utils import infinidysk_v2_postgres_recovery as recovery
from utils import infinidysk_v2_postgres_startup as startup
from utils.infinidysk_migration_admission import InfiniDyskMigrationAdmissionError
from utils.infinidysk_v2_postgres import InfiniDyskV2PostgresManager, _fingerprint


class ExternalSwitchTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.NativePostgresTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.config = f.config
        self.manager = f.manager
        self.handler = f.handler
        self.service = f.config.get("infinidysk")
        self.service.update(
            enabled=True,
            mount_backend="fuse",
            command=["/opt/infinidysk-v2/infinidysk"],
        )
        self.pg = {
            "process_name": "PostgreSQL",
            "enabled": True,
            "host": "127.0.0.1",
            "port": 5432,
            "config_dir": str(f.root / "pg"),
        }
        f.config.config["postgres"] = self.pg
        f.config.file_path = str(f.root / "config.json")
        self.source = f.data / "infinidysk.sqlite"
        self.retired = f.data / "infinidysk.sqlite.pre-postgres"
        self.boot = f.data / "database.toml"
        f.begin()
        self.admitted = self.manager._job()
        f.view["migration"]["state"] = "syncing"
        self.assertTrue(self.manager.status()["actions"]["cutover"])
        self.receipt = self.manager._job()
        # Simulate the native UI, without invoking DUMB's cutover method.
        f.native(self.service, "POST", "/api/v1/database/cutover")
        f.started_ms = f.clock * 1000 + 100
        f.view.update(
            target="example@127.0.0.1:5432/example_native",
            rollback={
                "status": "ready",
                "revision": "fixture",
                "size_bytes": self.retired.stat().st_size,
            },
        )
        f.identity["relations"] = [
            ["public", name] for name in ("items", "queue", "history", "config")
        ]
        f.calls.clear()
        self.snapshot = Path(self.receipt["snapshot_private"])
        self.observed = [self.snapshot, self.retired, self.boot]
        self.original = [p.read_bytes() for p in self.observed]

    def legacy(self):
        self.receipt.update(
            status="recovery_required",
            recovery_required=True,
            message=recovery._DISAPPEARED,
            native={"backend": "postgres", "env_managed": False},
        )
        self.manager._save(self.receipt)

    def assert_preserved(self):
        self.assertEqual([p.read_bytes() for p in self.observed], self.original)
        self.assertFalse(self.source.exists())
        self.assertTrue(all(method == "GET" for method, _, _ in self.f.calls))
        self.assertNotIn("fixture-only-secret", json.dumps(self.manager.status()))

    def assert_verified(self):
        result = self.manager.status()
        self.assertEqual("completed", result["job"]["status"])
        self.assertTrue(result["job"]["external_cutover"])
        self.assertFalse(result["job"]["can_rollback"])
        self.assertFalse(any(result["actions"].values()))
        self.assertFalse(self.manager.has_blocking_job())
        self.assertFalse(self.manager.has_recovery_pending_job())
        self.assert_preserved()

    def test_live_switch_releases_only_after_health_and_delivery(self):
        self.f.health = {}
        self.assertEqual("recovery_required", self.manager.status()["job"]["status"])
        self.f.health = {"status": "ok"}
        self.f.delivery_ready = False
        self.assertFalse(any(self.manager.status()["actions"].values()))
        self.assertTrue(self.manager.has_blocking_job())
        self.f.delivery_ready = True
        self.assert_verified()
        self.assertEqual([], self.f.lifecycle)

    def test_previous_controller_record_can_be_reconciled_idempotently(self):
        self.legacy()
        self.assert_verified()
        self.assert_verified()
        self.assertEqual([], self.f.lifecycle)

    def test_ambiguous_or_unrelated_evidence_is_not_adopted(self):
        self.legacy()
        f = self.f
        for source, changes in [
            (self.receipt, {"native_admission_confirmed": False}),
            (self.receipt, {"native_transfer_mismatch": True}),
            (self.receipt, {"message": "Different recovery reason"}),
            (self.receipt, {"stage": "copying"}),
            (self.receipt, {"target_url_private": "different"}),
            (self.receipt, {"protection_token_private": "retained"}),
            (self.receipt, {"source_sqlite_identity_private": {}}),
            (self.service, {"frontend_port": 5555}),
            (f.view, {"target": "different"}),
            (f.view, {"env_managed": True}),
            (f.view, {"rollback": None}),
            (f.view, {"migration": {"state": "syncing"}}),
            (f.identity, {"database_oid": "999"}),
            (f.identity, {"system_identifier": "999"}),
            (f.identity, {"collation": "wrong"}),
            (f.identity, {"relations": []}),
            (f.identity, {"relations": [["public", "other"]]}),
        ]:
            with self.subTest(fields=list(changes)), patch.dict(source, changes):
                self.manager._save(copy.deepcopy(self.receipt))
                for _ in range(2):
                    self.assertEqual(
                        "recovery_required", self.manager.status()["job"]["status"]
                    )
                    self.assertTrue(self.manager.has_blocking_job())
        self.assertFalse(any(method != "GET" for method, _, _ in f.calls))

    def test_conflict_does_not_grant_completion(self):
        self.legacy()
        with patch.object(
            recovery, "admit_v2_job", side_effect=InfiniDyskMigrationAdmissionError()
        ):
            self.assertEqual(
                "recovery_required", self.manager.status()["job"]["status"]
            )
        self.assert_verified()

    def test_stale_generation_missing_snapshot_and_redirected_files_hold(self):
        self.legacy()
        for p in self.observed:
            with self.subTest(file=p.name):
                moved = p.with_suffix(".held")
                p.rename(moved)
                self.assertTrue(self.manager.status()["job"]["recovery_required"])
                p.symlink_to(moved)
                self.assertTrue(self.manager.status()["job"]["recovery_required"])
                p.unlink()
                moved.rename(p)
        self.f.started_ms = 1
        self.assertTrue(self.manager.status()["job"]["recovery_required"])
        self.assert_preserved()

    def test_changed_native_observation_cannot_authorize_completion(self):
        self.legacy()

        def change():
            self.f.view["target"] = "replaced"
            return True

        with patch.object(self.manager, "_delivery_ready", side_effect=change):
            self.assertTrue(self.manager.status()["job"]["recovery_required"])

    def prepare_boot(self):
        self.legacy()
        f = self.f
        f.handler.shutting_down = False
        f.handler.process_names = {}
        self.launched = []

        def launch(name):
            self.assertTrue(self.manager.has_blocking_job())
            self.launched.append(name)
            f.handler.process_names[name] = SimpleNamespace(poll=lambda: None)
            return True, None

        f.handler.start_prepared_process = launch
        f.config.find_key_for_process = lambda name: {
            "PostgreSQL": ("postgres", None),
            "InfiniDysk": ("infinidysk", None),
            "selected": ("rclone", "native"),
        }[name]
        self.manager = InfiniDyskV2PostgresManager(
            state_root=f.root / "state",
            native_request=f.native,
            target_inspector=lambda *a, **kw: copy.deepcopy(f.identity),
            delivery_checker=lambda *args: f.delivery_ready,
            clock=lambda: f.clock,
        )
        self.enterContext(
            patch.object(startup, "installed_active_v2_version", return_value="fixture")
        )
        self.enterContext(patch.object(startup, "_managed_ready", return_value=True))
        self.enterContext(patch.object(startup, "_existing_cluster"))
        self.enterContext(
            patch("utils.postgres.ensure_run_directory", return_value=(True, None))
        )

    def boot_controller(self):
        return startup.resume_external_cutover(
            self.handler, self.config, manager=self.manager
        )

    def test_recreated_container_resumes_only_exact_dependencies_once(self):
        self.prepare_boot()
        self.service["command"] = []
        self.assertEqual({"PostgreSQL", "InfiniDysk"}, self.boot_controller())
        self.assertEqual(["PostgreSQL", "InfiniDysk"], self.launched)
        self.assert_verified()
        self.assertEqual(set(), self.boot_controller())
        self.assertEqual(2, len(self.launched))

    def test_cold_boot_recovers_a_switch_before_the_next_status_poll(self):
        for stage in ("copying", "verifying"):
            for previous_read in (False, True):
                with self.subTest(stage=stage, previous_read=previous_read):
                    self.prepare_boot()
                    job = copy.deepcopy(self.admitted)
                    self.assertEqual(
                        ("copying", "copying"), (job["status"], job["stage"])
                    )
                    if stage == "verifying":
                        job["stage"] = stage
                    self.manager.configure(
                        process_handler=self.handler, config_manager=self.config
                    )
                    self.manager._save(job)
                    if previous_read:
                        # Earlier versions persist the disappeared-transfer
                        # recovery reason but retain the last observed stage.
                        self.assertEqual(
                            "recovery_required", self.manager.status()["job"]["status"]
                        )
                        self.assertEqual(
                            recovery._DISAPPEARED, self.manager._job()["message"]
                        )
                    self.assertEqual(
                        {"PostgreSQL", "InfiniDysk"}, self.boot_controller()
                    )
                    self.assertEqual(["PostgreSQL", "InfiniDysk"], self.launched)
                    self.assert_verified()
                    self.assertFalse(self.boot_controller())
                    self.assertEqual(2, len(self.launched))

    def test_stale_copy_does_not_authorize_unconfirmed_or_unrelated_switches(self):
        self.prepare_boot()
        for changes in (
            {"native_admission_attempted": False},
            {"native_admission_confirmed": False},
            {"native_transfer_mismatch": True},
            {"cancel_requested": True},
            {"rollback_requested": True},
            {"native_started_ms": 1},
            {"native_started_ms": 0},
            {"protocol": True},
            {"native": {"backend": "sqlite", "env_managed": None}},
            {"native": {"backend": "sqlite", "env_managed": True}},
            {"native": {}},
            {"cleanup_required": True},
            {"protection_token_private": "retained"},
            {"status": "syncing"},
            {"recovery_required": True},
            {"source_sqlite_identity_private": {}},
            {"target_url_private": "different"},
            {
                "status": "recovery_required",
                "recovery_required": True,
                "message": "other",
            },
            {
                "status": "recovery_required",
                "recovery_required": True,
                "message": recovery._DISAPPEARED,
                "native": {"backend": "sqlite"},
            },
        ):
            with self.subTest(fields=list(changes)):
                job = {
                    **self.receipt,
                    "status": "copying",
                    "stage": "copying",
                    "native": {"backend": "sqlite", "env_managed": False},
                    "recovery_required": False,
                    **changes,
                }
                self.manager._save(job)
                with self.assertRaises(ValueError):
                    self.boot_controller()
                self.assertEqual(job, self.manager._job())
                self.assertFalse(self.launched)
        self.assert_preserved()

    def test_active_copy_stays_on_the_native_resume_path(self):
        self.prepare_boot()
        self.receipt = {**self.admitted, "stage": "verifying"}
        self.manager._save(self.receipt)
        self.boot.write_text('[migration]\nstate = "copying"\n')
        self.assertFalse(self.boot_controller())
        self.assertEqual(self.receipt, self.manager._job())
        self.assertEqual([], self.launched)
        self.assertTrue(self.manager.has_blocking_job())

    def test_missing_copy_journal_is_not_completion_proof(self):
        self.prepare_boot()
        self.receipt.update(
            status="copying",
            stage="copying",
            recovery_required=False,
            native={"backend": "sqlite", "env_managed": False},
        )
        self.manager._save(self.receipt)
        self.retired.rename(self.source)
        self.boot.unlink()
        with self.assertRaises((OSError, ValueError)):
            self.boot_controller()
        self.assertFalse(self.launched)
        self.assertTrue(self.manager.has_blocking_job())
        self.assertEqual(self.receipt, self.manager._job())
        self.assertTrue(self.source.exists())

    def test_rclone_boot_excludes_unrelated_instances(self):
        self.prepare_boot()
        mount = self.f.root / "mount"
        self.service.update(mount_backend="rclone", mount_path=str(mount))
        remote = self.f.root / "rclone.conf"
        remote.write_text(
            "[mount]\ntype = webdav\nurl = http://127.0.0.1:9999/\nuser = fixture\npass = fixture-obscured\n"
        )
        instance = dict(
            enabled=True,
            key_type="infinidysk",
            process_name="selected",
            mount_dir=str(self.f.root),
            mount_name="mount",
            command=["rclone", "mount", "mount:", str(mount), "--config", str(remote)],
            config_file=str(remote),
        )
        self.config.config["rclone"] = {
            "instances": {
                "native": instance,
                "other": {"enabled": True, "process_name": "other"},
            }
        }
        self.receipt.update(
            service_fingerprint=_fingerprint(self.service),
            rclone_fingerprints={
                "native": _fingerprint(
                    {
                        **instance,
                        "wait_for_url": [{"url": "http://127.0.0.1:3000/healthz"}],
                    }
                )
            },
        )
        self.manager._save(self.receipt)
        self.config.config.update(puid=os.geteuid(), pgid=os.getegid())
        with self.assertRaises(ValueError):
            self.boot_controller()
        self.assertEqual([], self.launched)
        remote.write_text("[mount]\ntype = webdav\nurl = http://127.0.0.1:3000/\n")
        with self.assertRaises(ValueError):
            self.boot_controller()
        self.assertFalse(self.launched)
        remote.write_text(
            "[mount]\ntype = webdav\nurl = http://127.0.0.1:8080/\nuser = fixture\npass = fixture-obscured\n"
        )
        saved_remote = remote.read_bytes()
        self.boot_controller()
        self.assertEqual(["PostgreSQL", "InfiniDysk", "selected"], self.launched)
        self.assertEqual(remote.read_bytes(), saved_remote)
        self.assert_verified()

    def test_wrong_cluster_blocks_native_launch_and_leaves_evidence(self):
        self.prepare_boot()
        self.f.identity["database_oid"] = "999"
        with self.assertRaises(ValueError):
            self.boot_controller()
        self.assertEqual(["PostgreSQL"], self.launched)
        self.assertTrue(self.manager.has_blocking_job())
        self.assert_preserved()

    def test_unverified_boot_does_not_start_any_service(self):
        self.prepare_boot()
        for obj, changes in [
            (self.service, {"enabled": False}),
            (self.pg, {"port": 5433}),
            (self.service, {"env": {"INFINIDYSK_DATABASE_URL": "sqlite:test"}}),
        ]:
            with (
                self.subTest(fields=list(changes)),
                patch.dict(obj, changes),
                self.assertRaises(ValueError),
            ):
                self.boot_controller()
        self.assertEqual([], self.launched)
        self.assertTrue(self.manager.has_blocking_job())

    def test_only_a_direct_managed_data_alias_can_identify_the_cluster(self):
        actual = self.f.root / "postgres"
        (actual / "global").mkdir(parents=True)
        (actual / "PG_VERSION").write_text("16")
        (actual / "global" / "pg_control").touch()
        alias = Path(self.pg["config_dir"])
        alias.symlink_to(actual)
        with (
            patch.object(startup, "service_data_alias", return_value=(alias, actual)),
            patch.object(startup.subprocess, "run") as run,
        ):
            run.return_value.stdout = "Database system identifier: 11"
            startup._existing_cluster(self.config, self.pg, "11")
            with self.assertRaises(ValueError):
                startup._existing_cluster(self.config, self.pg, "22")
            alias.unlink()
            alias.symlink_to(self.f.root / "other")
            with self.assertRaises(ValueError):
                startup._existing_cluster(self.config, self.pg, "11")
            self.assertEqual(run.call_count, 2)

    def test_recovered_dependencies_are_not_reinstalled_or_started_twice(self):
        self.prepare_boot()
        self.handler.recovered_provider_processes = self.boot_controller()
        self.service["auto_update"] = True
        updater = Mock()
        config = {
            "postgres": self.pg,
            "infinidysk": self.service,
            "rclone": {
                "instances": {"other": {"enabled": True, "process_name": "other"}}
            },
            "plex": {"enabled": True, "process_name": "Plex"},
        }
        start = Mock(return_value=True)
        ns = definitions(
            "main.py",
            {
                "_service_has_enabled_instance",
                "_start_processes_with_dependencies",
                "_preinstall_enabled_services",
            },
            {
                "ThreadPoolExecutor": ThreadPoolExecutor,
                "FIRST_COMPLETED": FIRST_COMPLETED,
                "wait": wait,
                "start_configured_process": start,
                "logger": Mock(),
                "_collect_preinstall_targets": lambda cfg: [
                    ("postgres", "PostgreSQL"),
                    ("infinidysk", "InfiniDysk"),
                ],
            },
        )
        self.assertEqual({}, ns["_preinstall_enabled_services"](self.handler, config))
        self.assertEqual(
            {},
            ns["_start_processes_with_dependencies"](
                self.handler,
                updater,
                config,
                list(config),
                {"infinidysk": {"postgres"}, "plex": {"infinidysk", "rclone"}},
            ),
        )
        self.assertEqual(
            ["rclone", "plex"], [entry.args[2] for entry in start.call_args_list]
        )
        updater.reschedule_auto_update.assert_called_once_with("InfiniDysk")

    def test_active_sync_allows_only_an_installed_independent_dashboard(self):
        ns = definitions(
            "main.py",
            {"_start_control_plane_and_preinstall"},
            {
                "start_control_plane_before_preinstall": lambda **kw: kw[
                    "start_frontend"
                ](),
                "frontend_entrypoint_exists": lambda cfg: True,
                "start_configured_process": Mock(),
            },
        )
        frontend = {"enabled": True, "process_name": "Dashboard"}
        self.handler.start_prepared_process = Mock(return_value=(True, None))
        with patch.object(
            startup.INFINIDYSK_V2_POSTGRES_MANAGER,
            "has_blocking_job",
            return_value=True,
        ):
            for changes in ({}, {"enabled": False}, {"wait_for_mounts": ["/fixture"]}):
                ns["_start_control_plane_and_preinstall"](
                    self.handler,
                    Mock(),
                    {"dumb": {"frontend": {**frontend, **changes}}},
                )
        self.handler.start_prepared_process.assert_called_once_with("Dashboard")
        ns["start_configured_process"].assert_not_called()

    def test_boot_requires_accepted_release_for_missing_program(self):
        self.prepare_boot()
        with (
            patch.object(startup, "installed_active_v2_version", return_value=None),
            patch(
                "utils.infinidysk_v2_update.native_runtime_restore_metadata",
                return_value=None,
            ),
            patch.object(startup, "ensure_active_v2_runtime") as install,
        ):
            with self.assertRaises(ValueError):
                self.boot_controller()
            install.assert_not_called()
        self.assertEqual(["PostgreSQL"], self.launched)
        self.assertTrue(self.manager.has_blocking_job())

    def test_ordinary_sync_boot_does_not_enter_external_launch(self):
        self.prepare_boot()
        self.receipt.update(status="syncing", recovery_required=False)
        self.manager._save(self.receipt)
        self.boot.write_text('[migration]\nstate = "syncing"\n')
        self.assertEqual(set(), self.boot_controller())
        self.assertEqual([], self.launched)

    def test_snapshot_content_and_readback_cache_are_bound_to_original_digest(self):
        self.legacy()
        self.f.delivery_ready = False
        with patch.object(
            recovery.hashlib, "file_digest", wraps=recovery.hashlib.file_digest
        ) as digest:
            self.assertTrue(self.manager.status()["job"]["recovery_required"])
            self.assertTrue(self.manager.status()["job"]["recovery_required"])
            self.assertEqual(1, digest.call_count)
            data = self.snapshot.read_bytes()
            self.snapshot.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            self.f.delivery_ready = True
            self.assertTrue(self.manager.status()["job"]["recovery_required"])
            self.assertEqual(2, digest.call_count)
            self.assertTrue(self.manager.has_blocking_job())
            self.snapshot.write_bytes(data)
            self.assert_verified()
            self.assertEqual(3, digest.call_count)

    def test_missing_switch_acknowledgement_never_grants_rollback(self):
        self.receipt.update(status="cutover", stage="cutover")
        self.manager._save(self.receipt)
        result = self.manager.status()
        self.assertFalse(result["actions"]["rollback"])
        self.assertFalse(result["job"]["can_rollback"])
        self.assertIn("ownership", result["job"]["rollback_unavailable_reason"])
