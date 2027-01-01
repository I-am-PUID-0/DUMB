"""Use real verified archives with only the container mount topology simulated."""

import os
import unittest
from unittest.mock import patch

from tests import test_installation_backup as fixtures
from utils import installation_backup_aliases as aliases
from utils import installation_backup_archive as archive
from utils.installation_backup import InstallationBackupError


class OverlayProgramRestoreTests(unittest.TestCase):
    join_worker = fixtures.ManagerTests.join_worker
    start_backup = fixtures.ManagerTests.start_backup
    restore_request = fixtures.ManagerTests.restore_request

    def setUp(self):
        fixtures.ManagerTests.setUp(self)
        self.cli = self.root / "cli_debrid"
        self.zilean = self.root / "zilean"
        self.programs = [self.cli, self.zilean]
        self.marker = self.application / "state"
        self.marker.write_bytes(b"archived")
        for program in self.programs:
            (program / "venv" / "bin").mkdir(parents=True)
            (program / "venv" / "bin" / "app").write_bytes(b"program")
            (program / ".env").write_bytes(b"setting")
            (program / "data").symlink_to(self.application)
        paths = frozenset(str(program) for program in self.programs)
        self.config.config["fixture"].update(
            runtime_dir=str(self.cli), install_dir=str(self.zilean)
        )
        self.config.save_config()
        self.stack.enter_context(patch.object(archive, "IMAGE_PROGRAMS", paths))
        self.stack.enter_context(patch.object(aliases, "_IMAGE_PROGRAMS", paths))
        self.stack.enter_context(
            patch.dict(archive.RUNTIME_PATHS, zilean=str(self.zilean))
        )
        self.stack.enter_context(
            patch.object(archive, "ZILEAN_DATA", str(self.application))
        )
        self.app = self.zilean / "app"
        self.app.mkdir()
        self.data_link = self.app / "data"
        self.data_link.symlink_to(self.application)
        self.mount = {"path": "/", "filesystem": "overlay"}
        self.stack.enter_context(
            patch.object(aliases, "require_local_path", return_value=self.mount)
        )
        backup = self.start_backup()
        self.assertEqual(backup["status"], "completed", backup)
        self.reference = backup["result"]["archive"]["reference"]
        self.marker.write_bytes(b"current")
        self.handler.events.clear()

    def restore(self, request):
        identifier = self.manager.restore_start(request)["job"]["job_id"]
        self.join_worker()
        return self.manager._job(identifier)

    def rollback(self, job):
        result = self.manager.rollback(
            job["job_id"], {"confirmation": job["rollback_confirmation_text"]}
        )
        self.assertEqual(result["job"]["status"], "rolled_back")
        self.assertEqual(self.marker.read_bytes(), b"current")

    def test_identical_overlay_programs_stay_in_place_through_restore_and_rollback(
        self,
    ):
        stamps = [program.stat().st_ctime_ns for program in self.programs]
        job = self.restore(self.restore_request(self.reference))
        self.assertEqual(job["status"], "completed", job.get("message"))
        plan = job["plan"]
        ids = {
            root["id"]
            for root in plan["roots"]
            if root["path"] in aliases._IMAGE_PROGRAMS
        }
        self.assertEqual(len(ids), 2)
        self.assertEqual(set(plan["runtimes"]), ids)
        self.assertEqual(set(plan["proof"]["runtime_sha256"]), ids)
        self.assertFalse(
            ids.intersection(row["root"]["id"] for row in job["rollback_journal"])
        )
        self.assertEqual(self.marker.read_bytes(), b"archived")
        self.rollback(job)
        self.assertEqual(
            stamps, [program.stat().st_ctime_ns for program in self.programs]
        )

    def test_same_size_and_timestamp_changes_cannot_hide_modified_settings_or_code(
        self,
    ):
        for program in self.programs:
            for relative in (".env", "venv/bin/app"):
                with self.subTest(program=program.name, entry=relative):
                    path = program / relative
                    original = path.read_bytes()
                    times = (path.stat().st_atime_ns, path.stat().st_mtime_ns)
                    path.write_bytes(b"changed")
                    os.utime(path, ns=times)
                    preview = self.manager.restore_preview(
                        {"reference": self.reference}
                    )
                    self.assertFalse(preview["ready"])
                    self.assertEqual(path.read_bytes(), b"changed")
                    self.assertEqual(self.marker.read_bytes(), b"current")
                    self.assertEqual(self.handler.events, [])
                    path.write_bytes(original)
                    os.utime(path, ns=times)

    def test_post_preview_drift_aborts_before_stopping_writers_or_moving_roots(self):
        request = self.restore_request(self.reference)
        added = self.zilean / "new-setting"
        added.write_bytes(b"newer state")
        job = self.restore(request)
        self.assertEqual(job["status"], "failed", job.get("message"))
        self.assertFalse(job.get("mutated"))
        self.assertFalse(job.get("rollback_journal"))
        self.assertEqual(self.handler.events, [])
        self.assertEqual(added.read_bytes(), b"newer state")
        self.assertEqual(self.marker.read_bytes(), b"current")

    def test_missing_evidence_missing_root_and_link_substitution_are_refused(self):
        request = self.restore_request(self.reference)
        plan = self.manager._previews[request["preview_token"]]["plan"]
        scratch = self.manager._workspace("restore-preview")
        with self.assertRaises(archive.InstallationArchiveError):
            aliases.runtime_bindings(plan["roots"], {}, scratch)
        saved = self.root / "retained"
        self.cli.rename(saved)
        with self.assertRaises(archive.InstallationArchiveError):
            aliases.runtime_bindings(plan["roots"], plan["proof"], scratch)
        self.cli.symlink_to(saved)
        with self.assertRaises(archive.InstallationArchiveError):
            aliases.runtime_bindings(plan["roots"], plan["proof"], scratch)
        self.assertEqual(self.handler.events, [])
        self.assertEqual((saved / ".env").read_bytes(), b"setting")

    def test_runtime_drift_blocks_rollback_before_moving_originals(self):
        job = self.restore(self.restore_request(self.reference))
        self.assertEqual(job["status"], "completed", job.get("message"))
        changed = self.cli / ".env"
        changed.write_bytes(b"changed")
        with self.assertRaises(InstallationBackupError):
            self.manager.rollback(
                job["job_id"], {"confirmation": job["rollback_confirmation_text"]}
            )
        recovery = self.manager.get_job(job["job_id"])["job"]
        self.assertEqual(recovery["status"], "recovery_required")
        self.assertTrue(recovery["can_rollback"])
        self.assertEqual(changed.read_bytes(), b"changed")
        self.assertEqual(self.marker.read_bytes(), b"archived")

    def test_ordinary_filesystems_restore_and_roll_back_changed_program_state(self):
        self.mount["filesystem"] = "ext4"
        source = self.cli / ".env"
        source.write_bytes(b"changed")
        job = self.restore(self.restore_request(self.reference))
        self.assertEqual(job["status"], "completed", job.get("message"))
        self.assertEqual(job["plan"]["runtimes"], {})
        self.assertEqual(source.read_bytes(), b"setting")
        self.rollback(job)
        self.assertEqual(source.read_bytes(), b"changed")

    def test_recreated_data_link_boot_times_are_local_but_bound_after_preview(self):
        self.data_link.unlink()
        self.data_link.symlink_to(self.application)
        for path in (self.app, self.data_link):
            os.utime(path, ns=(1000, 2000), follow_symlinks=False)
        request = self.restore_request(self.reference)
        job = self.restore(request)
        self.assertEqual(job["status"], "completed", job.get("message"))
        self.assertEqual(self.data_link.lstat().st_mtime_ns, 2000)
        self.assertEqual(self.app.lstat().st_mtime_ns, 2000)
        self.rollback(job)

    def test_link_timestamp_drift_after_preview_stops_before_quiescence(self):
        request = self.restore_request(self.reference)
        os.utime(self.data_link, ns=(1000, 2000), follow_symlinks=False)
        job = self.restore(request)
        self.assertEqual(job["status"], "failed")
        self.assertFalse(job.get("mutated"))
        self.assertEqual(self.handler.events, [])

    def test_recreated_link_comparison_does_not_ignore_other_metadata_or_targets(self):
        for path in (self.cli / ".env", self.zilean / "venv", self.zilean / "data"):
            with self.subTest(path=path):
                stamp = path.lstat()
                os.utime(path, ns=(1000, 2000), follow_symlinks=False)
                preview = self.manager.restore_preview({"reference": self.reference})
                self.assertFalse(preview["ready"])
                os.utime(
                    path,
                    ns=(stamp.st_atime_ns, stamp.st_mtime_ns),
                    follow_symlinks=False,
                )
        self.data_link.unlink()
        self.data_link.symlink_to(self.cli)
        preview = self.manager.restore_preview({"reference": self.reference})
        self.assertFalse(preview["ready"])
        self.assertEqual(self.handler.events, [])

    def test_preview_charges_only_full_scratch_for_retained_programs(self):
        preview = self.manager.restore_preview({"reference": self.reference})
        self.assertTrue(preview["ready"], preview["blockers"])
        plan = self.manager._previews[preview["preview_token"]]["plan"]
        proof = plan["proof"]
        for program in self.programs:
            self.assertIn(str(program), " ".join(preview["warnings"]))
        scratch = self.manager._workspace("restore-preview")
        whole = self.manager._restore_capacity(proof, plan["roots"], scratch)
        saved = sum(proof["root_sizes"][key] for key in plan["runtimes"])
        self.assertGreater(saved, 0)

        def size(report):
            return sum(fs["base_required_bytes"] for fs in report["filesystems"])

        self.assertEqual(size(whole) - size(preview["capacity"]), saved)
        self.assertGreaterEqual(size(preview["capacity"]), proof["logical_bytes"])
        self.assertEqual(whole["source"], preview["capacity"]["source"])

    def test_drift_during_quiescence_never_resumes_or_releases_the_hold(self):
        request = self.restore_request(self.reference)
        quiesce = self.manager._quiesce
        extra = self.cli / "new-setting"

        def change_after_stop(identifier):
            quiesce(identifier)
            extra.write_bytes(b"unexpected")

        with patch.object(self.manager, "_quiesce", side_effect=change_after_stop):
            job = self.restore(request)
        self.assertFalse(job.get("mutated"))
        self.assertEqual(job["status"], "recovery_required")
        self.assertTrue(job["can_rollback"])
        self.assertEqual(self.handler.events, [("stop", "App")])
        self.assertEqual(self.marker.read_bytes(), b"current")
        with self.assertRaises(InstallationBackupError):
            self.manager.rollback(
                job["job_id"], {"confirmation": job["rollback_confirmation_text"]}
            )
        self.assertEqual(
            self.manager._job(job["job_id"])["status"], "recovery_required"
        )
        self.assertTrue(self.manager.has_blocking_job())
        self.assertEqual(self.handler.events, [("stop", "App")])

    def test_drift_during_rollback_prevents_success(self):
        from utils import installation_backup_restore as transactions

        job = self.restore(self.restore_request(self.reference))
        self.assertEqual(job["status"], "completed")
        rollback = transactions.rollback

        def change_while_moving(row, persist):
            rollback(row, persist)
            (self.cli / "new-setting").write_bytes(b"unexpected")

        with patch.object(transactions, "rollback", side_effect=change_while_moving):
            with self.assertRaises(InstallationBackupError):
                self.manager.rollback(
                    job["job_id"], {"confirmation": job["rollback_confirmation_text"]}
                )
        self.assertEqual(
            self.manager._job(job["job_id"])["status"], "recovery_required"
        )
        self.assertTrue(self.manager.has_blocking_job())

    def test_lost_program_mount_during_shutdown_cannot_resume_image_writers(self):
        self.mount["path"] = str(self.root)
        request = self.restore_request(self.reference)
        plan = self.manager._previews[request["preview_token"]]["plan"]
        self.assertEqual(plan["runtimes"], {})
        quiesce = self.manager._quiesce

        def lose_mount(identifier):
            quiesce(identifier)
            self.mount["path"] = "/"

        with patch.object(self.manager, "_quiesce", side_effect=lose_mount):
            job = self.restore(request)
        self.assertFalse(job.get("mutated"))
        self.assertEqual(job["status"], "recovery_required")
        self.assertEqual(self.handler.events, [("stop", "App")])
        with self.assertRaises(InstallationBackupError):
            self.manager.rollback(
                job["job_id"], {"confirmation": job["rollback_confirmation_text"]}
            )
        self.assertTrue(self.manager.has_blocking_job())
        self.assertEqual(self.marker.read_bytes(), b"current")
        self.mount["path"] = str(self.root)
        self.rollback(job)
        self.assertEqual(self.handler.events, [("stop", "App")])

    def test_overlay_bind_override_is_not_an_image_root(self):
        self.mount["path"] = str(self.root)
        request = self.restore_request(self.reference)
        plan = self.manager._previews[request["preview_token"]]["plan"]
        self.assertEqual(plan["runtimes"], {})
