"""Major upgrade review is independent of release selection and media protection."""

import asyncio
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api.api_state import APIState
from api.routers import process
from utils import auto_update, setup
from utils.auto_update import Update
from utils.major_updates import (
    MajorUpdateRequired,
    check_major_update,
    hold_automatic_major,
    major_update_scope,
    major_update_status,
    major_update_version,
    reviewed_release,
)


class MajorPolicyTests(unittest.TestCase):
    def test_only_higher_semver_majors(self):
        for current, candidate in [
            ("v1.20.0", "v2.0.0"),
            ("0.9.1", "1.0.0-rc.2+linux-x86"),
            ("v1.10.2+build.9", "10.0.0"),
            ("2.0.0-alpha.1", "V3.1.0"),
        ]:
            with self.subTest(current=current, candidate=candidate):
                self.assertEqual(major_update_version(current, candidate), candidate)

        for current, candidate in [
            ("1.0.0", "1.99.1"),
            ("2.0.0", "1.0.0"),
            ("0.0.0", "1.0.0"),
            ("0.1.0", "0.2.0"),
            ("2025.9.1", "2026.1.1"),
            ("1.1.2", "2026.1.3"),
            ("1.2", "2.0.0"),
            ("v1.0.0", "2.0.0.1"),
            ("1.0.0", "v02.0.0"),
            ("1.2.3", "2.0.0-01"),
            ("1.2.3", "2.0.0-"),
            ("1.2.3", "2.0.0+"),
            ("1.0.0", "latest@aabbcc"),
            ("main-abcdef12", "2.0.0"),
            ("unknown", "2.0.0"),
            ("1.2.3", None),
            (None, "2.0.0"),
        ]:
            with self.subTest(current=current, candidate=candidate):
                self.assertIsNone(major_update_version(current, candidate))

    def test_opaque_selections_and_failed_checks_are_not_release_offers(self):
        for details in [
            {"configured_target_kind": "branch"},
            {"configured_target_kind": "commit"},
            {"status": "error"},
            {"status": "no_update"},
        ]:
            row = dict(
                status="blocked", current_version="1.2.3", available_version="2.0.0"
            )
            row.update(details)
            self.assertIs(major_update_status(row), row)

    def test_confirmation_is_exact_scoped_and_not_a_sibling_setup_override(self):
        with major_update_scope("v2.0.0", process_name="One"):
            check_major_update("1.0.0", "2.0.0")
            self.assertFalse(hold_automatic_major("One", "1.0.0", "2.0.0"))
            self.assertTrue(hold_automatic_major("Two", "1.0.0", "2.0.0"))
            for changed in ("2.0.1", "2.0.0-rc.1", "1.1.0", "latest"):
                with (
                    self.subTest(changed=changed),
                    self.assertRaises(MajorUpdateRequired),
                ):
                    check_major_update("1.0.0", changed)
            with major_update_scope(), self.assertRaises(MajorUpdateRequired):
                check_major_update("1.0.0", "2.0.0")
            check_major_update("1.0.0", "2.0.0")
        self.assertTrue(hold_automatic_major("One", "1.0.0", "2.0.0"))


class MajorUpdateTests(unittest.TestCase):
    def setUp(self):
        self.updater = object.__new__(Update)
        self.updater.logger = Mock()
        self.updater.updating = threading.Lock()
        self.updater._write_update_status = Mock()
        self.updater._rollback_snapshots = {}
        self.updater._active_install_operation = None
        self.updater._stop_service_for_update = Mock(return_value=None)
        self.updater.start_process = Mock(return_value=("started", None))
        self.updater.process_handler = Mock(
            setup_tracker=set(), setup_tracker_lock=threading.Lock(), process_names={}
        )
        self.config = {
            "repo_owner": "example",
            "repo_name": "service",
            "auto_update": True,
            "auto_update_mode": "install",
            "release_version_enabled": False,
            "release_version": "latest",
            "pinned_version": "",
            "commit_sha": "",
            "branch_enabled": False,
            "branch": "main",
        }
        self.manager = self.enterContext(patch.object(auto_update, "CONFIG_MANAGER"))
        self.manager.get_instance.return_value = self.config
        self.manager.find_key_for_process.return_value = ("example", None)
        self.versions = self.enterContext(
            patch.object(auto_update, "Versions")
        ).return_value
        self.versions.version_check.return_value = ("1.9.0", None)
        self.compare("v2.0.0")
        self.install = self.enterContext(
            patch.object(
                auto_update, "setup_release_version", return_value=(True, None)
            )
        )
        self.setup = self.enterContext(
            patch.object(auto_update, "setup_project", return_value=(True, None))
        )
        self.configure = self.enterContext(
            patch.object(auto_update, "configure_project", return_value=(True, None))
        )
        self.enterContext(patch.object(auto_update, "INSTALL_CACHE"))

    def compare(self, target):
        self.versions.compare_versions.return_value = (
            True,
            {
                "current_version": "1.9.0",
                "latest_version": target,
                "message": "Update available",
            },
        )

    def test_generic_discovery_and_due_schedule_keep_the_major_visible(self):
        status = self.updater.manual_update_check("Example")
        self.assertEqual(status["major_update_version"], "v2.0.0")
        self.assertTrue(status["major_update_available"])
        self.assertEqual(status["status"], "update_available")
        self.updater.media_protection_manager = Mock()
        self.updater._scheduled_update_check_unprotected = Mock()
        with patch.object(Update, "_next_check_at", {"Example": 1}):
            self.updater._run_scheduled_update_if_due(
                "Example", self.config, "example", None
            )
        final = self.updater._write_update_status.call_args.args[1]
        self.assertEqual(final["major_update_version"], "v2.0.0")
        self.assertEqual(final["status"], "update_available")
        self.assertGreater(final["next_check_at"], 1)
        self.updater.media_protection_manager.begin_planned.assert_not_called()
        self.updater._scheduled_update_check_unprotected.assert_not_called()

    def test_only_reviewed_manual_target_installs_even_with_override(self):
        original = dict(self.config)
        for approval, reason in [
            (None, "major_update_confirmation_required"),
            ("2.0.1", "major_update_target_changed"),
        ]:
            with self.subTest(approval=approval):
                payload = self.updater.manual_update_install(
                    "Example",
                    allow_override=True,
                    protection_override="stop_now",
                    confirm_major_version=approval,
                )
                self.assertEqual(payload["reason"], reason)
                self.assertEqual(payload["major_update_version"], "v2.0.0")
                self.assertEqual(self.config, original)
        self.updater._stop_service_for_update.assert_not_called()
        self.install.assert_not_called()
        result = self.updater.manual_update_install(
            "Example", confirm_major_version="v2.0.0"
        )
        self.assertEqual(result["status"], "updated", result)
        self.install.assert_called_once()
        self.assertEqual(self.config, original)

    def test_configured_pin_and_latest_override_require_separate_review(self):
        self.config.update(release_version_enabled=True, release_version="v3.0.0")
        original = dict(self.config)
        self.updater.media_protection_manager = Mock()
        checked = self.updater.manual_update_check("Example")
        self.assertEqual(checked["configured_target_kind"], "release")
        self.assertEqual(checked["major_update_version"], "v3.0.0")
        for target, expected in [("configured", "v3.0.0"), ("latest", "v2.0.0")]:
            result = self.updater.manual_update_install(
                "Example", allow_override=target == "latest", target=target
            )
            self.assertEqual(result["major_update_version"], expected)
            self.assertEqual(result["reason"], "major_update_confirmation_required")
        self.updater.media_protection_manager.begin_planned.assert_not_called()
        self.updater._stop_service_for_update.assert_not_called()
        self.assertEqual(self.config, original)

    def test_target_can_change_after_review_or_after_scheduled_preflight(self):
        self.updater.media_protection_manager = Mock()
        self.updater.media_protection_manager.begin_planned.return_value = {
            "status": "not_applicable"
        }
        self.versions.compare_versions.side_effect = [
            (True, {"current_version": "1.9.0", "latest_version": target})
            for target in ("2.0.0", "2.0.1", "1.9.1", "2.0.1")
        ]
        rejected = self.updater.manual_update_install(
            "Example", confirm_major_version="2.0.0"
        )
        self.assertEqual(rejected["reason"], "major_update_target_changed")
        held = self.updater.scheduled_update_check(
            "Example", self.config, "example", None
        )
        self.assertEqual(held["status"], "update_available")
        self.assertEqual(held["major_update_version"], "2.0.1")
        self.updater._stop_service_for_update.assert_not_called()
        self.install.assert_not_called()

    def test_latest_stays_a_moving_channel_during_reviewed_install_and_setup(self):
        self.config.update(release_version_enabled=True)
        original = dict(self.config)

        def inspect_download(handler, selection, name, key, *, resolved_release):
            self.assertIs(selection, self.config)
            self.assertEqual(resolved_release, "v2.0.0")
            self.assertEqual(self.config, original)
            return True, None

        self.install.side_effect = inspect_download
        result = self.updater.manual_update_install(
            "Example", confirm_major_version="v2.0.0"
        )
        self.assertEqual(result["status"], "updated")
        self.install.assert_called_once()
        self.assertEqual(self.config, original)
        self.manager.save_config.assert_not_called()

    def test_configured_update_does_not_invent_source_fields(self):
        for field in ("branch", "branch_enabled", "commit_sha", "pinned_version"):
            self.config.pop(field)
        self.config.update(release_version_enabled=True, release_version="v2.0.0")
        original = dict(self.config)
        result = self.updater.manual_update_install("Example", target="configured")
        self.assertEqual(result["reason"], "major_update_confirmation_required")
        self.assertEqual(self.config, original)
        self.manager.save_config.assert_not_called()
        self.install.assert_not_called()

    def test_failed_preview_does_not_begin_media_interruption(self):
        self.updater.media_protection_manager = Mock()
        self.versions.compare_versions.return_value = (False, "Cannot resolve release")
        result = self.updater.manual_update_install(
            "Example", protection_override="stop_now"
        )
        self.assertEqual(result["reason"], "version_check_failed")
        self.updater.media_protection_manager.begin_planned.assert_not_called()
        self.install.assert_not_called()

    def test_same_major_updates_remain_automatic(self):
        self.compare("1.10.0")
        status = self.updater.manual_update_check("Example")
        self.assertNotIn("major_update_version", status)
        result = self.updater.scheduled_update_check(
            "Example", self.config, "example", None
        )
        self.assertEqual(result["status"], "updated", result)
        self.install.assert_called_once()

    def test_initial_auto_update_runs_current_program_without_upgrading(self):
        result = self.updater.initial_update_check(
            "Example", self.config, "example", None
        )
        self.assertEqual(("started", None), result)
        self.configure.assert_called_once()
        self.install.assert_not_called()
        self.updater._stop_service_for_update.assert_not_called()
        self.assertTrue(
            self.updater._write_update_status.call_args.args[1][
                "major_update_available"
            ]
        )

    def test_startup_channel_keeps_installed_major_and_does_not_save_a_pin(self):
        self.config.update(release_version_enabled=True)
        with (
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "versions", self.versions),
            patch.object(
                setup, "setup_release_version", return_value=(True, None)
            ) as install,
            patch("utils.dependencies.get_api_state") as state,
        ):
            self.assertTrue(
                setup._setup_project_inner(
                    self.updater.process_handler, "Example", True, False
                )[0]
            )
            install.assert_not_called()
            self.assertEqual(
                state.return_value.set_update_status.call_args.args[1][
                    "major_update_version"
                ],
                "v2.0.0",
            )
            self.compare("v1.10.0")
            setup._setup_project_inner(
                self.updater.process_handler, "Example", True, False
            )
            self.assertIs(install.call_args.args[1], self.config)
            self.assertEqual(install.call_args.kwargs["resolved_release"], "v1.10.0")
            self.assertEqual(self.config["release_version"], "latest")

    def test_moving_setup_compares_the_release_not_a_saved_branch_marker(self):
        for key in ("decypharr", "maintainerr", "neutarr"):
            config = {
                **self.config,
                "branch_enabled": True,
                "release_version_enabled": True,
            }
            self.manager.find_key_for_process.return_value = (key, None)
            self.manager.get_instance.return_value = config

            def compare(*args, source_config=None, **kwargs):
                self.assertIsNotNone(source_config)
                self.assertFalse(source_config["branch_enabled"])
                return True, {"current_version": "1.0.0", "latest_version": "v1.1.0"}

            self.versions.compare_versions.side_effect = compare
            with (
                self.subTest(key=key),
                patch.object(setup, "CONFIG_MANAGER", self.manager),
                patch.object(setup, "versions", self.versions),
                patch.object(
                    setup,
                    "setup_release_version",
                    return_value=(False, "stop after selection"),
                ) as install,
            ):
                result = setup._setup_project_inner(
                    self.updater.process_handler, "Example", True, False
                )
                self.assertEqual(result, (False, "stop after selection"))
                self.assertEqual(install.call_args.kwargs["resolved_release"], "v1.1.0")
                self.assertIs(install.call_args.args[1], config)
                self.assertTrue(config["branch_enabled"])
                self.assertEqual(config["release_version"], "latest")

    def test_node_install_receives_live_selection_and_reviewed_release(self):
        self.manager.find_key_for_process.return_value = ("riven_frontend", None)
        self.config.update(release_version_enabled=True)

        def inspect(handler, selection, name, key, *, resolved_release):
            self.assertIs(selection, self.config)
            self.assertEqual(resolved_release, "v2.0.0")
            self.assertEqual(selection["release_version"], "latest")
            self.assertEqual(reviewed_release(name), "v2.0.0")
            return True, None

        self.install.side_effect = inspect
        result = self.updater.manual_update_install(
            "Example", confirm_major_version="v2.0.0"
        )
        self.assertEqual(result["status"], "updated", result)
        self.install.assert_called_once()

    def test_reviewed_release_does_not_float_again_in_post_install_setup(self):
        self.config.update(release_version_enabled=True)
        with (
            major_update_scope("v2.0.0", process_name="Example"),
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "versions", self.versions),
            patch.object(setup, "setup_release_version") as install,
        ):
            check_major_update("1.9.0", "v2.0.0")
            self.compare("v2.0.1")
            success, error = setup._setup_project_inner(
                self.updater.process_handler, "Example", True, False
            )
            self.assertTrue(success, error)
        self.versions.compare_versions.assert_not_called()
        install.assert_not_called()
        self.assertEqual(self.config["release_version"], "latest")

    def test_authelia_override_preserves_original_release_and_real_operator_edits(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "_ensure_traefik_enabled", return_value=False),
            patch.object(setup, "_ensure_postgres_enabled", return_value=False),
            patch.object(setup, "_ensure_postgres_database_config", return_value=False),
            patch.object(
                setup,
                "_initialize_postgres_databases_if_running",
                return_value=(True, None),
            ),
            patch.object(
                setup, "install_authelia_release", return_value="v2.0.0"
            ) as install,
            patch("utils.standalone_runtime.write_native_marker") as marker,
            patch.object(setup.os, "makedirs"),
        ):
            self.config.update(
                enabled=True,
                process_name="Authelia",
                config_dir=root,
                install_dir=root,
                release_version_enabled=True,
                release_version="v1.9.0",
                branch_enabled=True,
            )
            self.manager.find_key_for_process.return_value = ("authelia", None)
            self.manager.get.return_value = self.config
            original = dict(self.config)

            def finish(handler, name):
                return setup.setup_authelia(handler, install_only=True)

            self.setup.side_effect = finish
            result = self.updater.manual_update_install(
                "Authelia", allow_override=True, confirm_major_version="v2.0.0"
            )
            self.assertEqual(result["status"], "updated", result)
            self.assertEqual(self.config, original)
            self.assertEqual(install.call_args.args[1], "v2.0.0")
            self.assertEqual(marker.call_args.args[1], "v2.0.0")
            self.manager.save_config.assert_called_once_with("Authelia")

            def edited(*args, **kwargs):
                self.config.update(
                    release_version="v1.10.0", release_version_enabled=True
                )
                return "v2.0.0"

            install.side_effect = edited
            self.updater.manual_update_install(
                "Authelia", allow_override=True, confirm_major_version="v2.0.0"
            )
            self.assertEqual(self.config["release_version"], "v1.10.0")
            self.assertTrue(self.config["release_version_enabled"])

    def test_abs_fallback_is_not_an_install_target_or_an_invisible_no_update(self):
        target = {
            "installed": True,
            "current_version": "2.39.0",
            "available_version": "2.39.0",
            "major_update_version": "v3.0.1",
            "commit_sha": "a" * 40,
        }
        self.manager.find_key_for_process.return_value = ("audiobookshelf", None)
        with patch.object(
            auto_update, "audiobookshelf_target_status", return_value=target
        ):
            status = self.updater.manual_update_check("Audiobookshelf")
            self.assertEqual(status["status"], "blocked")
            self.assertEqual(status["reason"], "major_update_requires_selection")
            self.assertTrue(status["major_update_available"])
            self.assertEqual(status["major_update_version"], "v3.0.1")
            self.assertEqual(status["available_version"], "2.39.0")
            target.update(installed=False, current_version="2.38.0")
            self.updater._scheduled_update_check_unprotected = Mock(
                return_value={"status": "updated"}
            )
            result = self.updater.scheduled_update_check(
                "Audiobookshelf", self.config, "audiobookshelf", None
            )
            self.assertEqual(result["status"], "updated")
            self.updater._scheduled_update_check_unprotected.assert_called_once()

    def test_profilarr_normalizes_moving_selector_before_checking_the_major(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(setup, "CONFIG_MANAGER", self.manager),
            patch.object(setup, "versions", self.versions),
            patch.object(setup, "_chown_recursive_if_needed"),
            patch.object(setup, "_profilarr_sqlite_library_path", return_value=""),
            # Other router suites install import-time stubs. Isolate the
            # layout dependencies; the release decision stays in real setup.
            patch.dict(
                "sys.modules",
                {
                    "utils.profilarr_settings": SimpleNamespace(
                        detect_profilarr_layout=Mock(return_value="v2"),
                        validate_profilarr_layout=Mock(return_value=("v2", None)),
                        profilarr_runtime_ready=Mock(return_value=True),
                        profilarr_v2_runtime_environment=Mock(return_value={}),
                    )
                },
            ),
            patch.object(setup, "downloader") as downloader,
            patch("utils.dependencies.get_api_state") as state,
        ):
            raw = "  LaTeSt  "
            instance = dict(
                enabled=True,
                process_name="Profiles",
                config_dir=root,
                release_version=raw,
            )
            self.manager.get.return_value = {"instances": {"Default": instance}}
            self.versions.read_version_marker.return_value = "v1.5.0"
            self.versions.resolve_profilarr_release_version.return_value = (
                "v2.0.0",
                "v2.0.0",
            )
            downloader.get_ref_commit_sha.return_value = ("a" * 40, None)
            success, error = setup.setup_profilarr(
                self.updater.process_handler, install_only=True
            )
            self.assertTrue(success, error)
            downloader.download_release_version.assert_not_called()
            self.assertEqual(
                state.return_value.set_update_status.call_args.args[1][
                    "major_update_version"
                ],
                "v2.0.0",
            )
            self.assertEqual(instance["release_version"], raw)

    def test_manual_patch_retains_only_the_same_announced_major_through_progress(self):
        for first, protected, expected in (
            ("v3.0.1", False, 1),
            ("v3.0.1", True, 1),
            ("v3.0.2", True, 2),
            (None, False, 1),
        ):
            state = object.__new__(APIState)
            state._update_cache = {}
            state._update_cache_lock = threading.Lock()
            state._record_applied_update_notice = Mock()
            self.updater._write_update_status.side_effect = state.set_update_status
            self.manager.find_key_for_process.return_value = ("audiobookshelf", None)
            self.config.update(repo_owner="audiobookshelf", repo_name="audiobookshelf")
            target = {
                "installed": False,
                "current_version": "2.38.0",
                "available_version": "2.39.0",
                "major_update_version": "v3.0.1",
                "commit_sha": "a" * 40,
            }
            with (
                self.subTest(previous=first, protected=protected),
                patch.object(
                    auto_update, "audiobookshelf_target_status", return_value=target
                ),
                patch.object(auto_update, "_audiobookshelf_launch_configuration"),
                patch.object(
                    auto_update,
                    "install_audiobookshelf_runtime",
                    return_value={"version": "2.39.0"},
                ),
                patch("api.api_state.notify_event") as notify,
            ):
                if first:
                    state.set_update_status(
                        "Audiobookshelf",
                        {
                            "status": "update_available",
                            "current_version": "2.38.0",
                            "available_version": "2.39.0",
                            "major_update_available": True,
                            "major_update_version": first,
                        },
                    )
                if protected:
                    state.set_update_status(
                        "Audiobookshelf", {"status": "protection_required"}
                    )
                result = self.updater.manual_update_install("Audiobookshelf")
                self.assertEqual(result["status"], "updated", result)
                self.assertEqual(
                    state.get_update_status("Audiobookshelf")["major_update_version"],
                    "v3.0.1",
                )
                events = [call.args[0] for call in notify.call_args_list]
                self.assertEqual(events.count("update.available"), expected)
                self.assertEqual(events.count("update.succeeded"), 1)
                self.assertFalse(state._scheduler_previous_update_statuses)

    def test_followup_only_suppresses_the_major_actually_announced(self):
        for first in ("v3.0.1", None):
            state = object.__new__(APIState)
            state._update_cache = {}
            state._update_cache_lock = threading.Lock()
            state._record_applied_update_notice = Mock()
            with (
                self.subTest(preflight=first),
                patch("api.api_state.notify_event") as notify,
            ):
                if first:
                    state.set_update_status(
                        "Audiobookshelf",
                        {
                            "status": "update_available",
                            "major_update_available": True,
                            "current_version": "2.38.0",
                            "available_version": "2.39.0",
                            "major_update_version": first,
                        },
                    )
                state.set_update_status(
                    "Audiobookshelf",
                    {"status": "updated", "timing_completed_at": "now"},
                )
                notify.reset_mock()
                state.set_update_status(
                    "Audiobookshelf",
                    {
                        "status": "blocked",
                        "reason": "major_update_requires_selection",
                        "major_update_available": True,
                        "major_update_version": "v3.0.2",
                        "current_version": "2.39.0",
                        "available_version": "2.39.0",
                        "timing_completed_at": "now",
                    },
                )
                notify.assert_called_once()
                self.assertEqual(notify.call_args.args[0], "update.available")

    def test_scheduled_patch_preserves_applied_notice_and_remaining_major(self):
        state = object.__new__(APIState)
        state._update_cache = {}
        state._update_cache_lock = threading.Lock()
        state._record_applied_update_notice = Mock()
        self.updater._write_update_status.side_effect = state.set_update_status
        target = {
            "installed": False,
            "current_version": "2.38.0",
            "available_version": "2.39.0",
            "major_update_version": "v3.0.1",
            "commit_sha": "a" * 40,
        }
        self.config.update(repo_owner="audiobookshelf", repo_name="audiobookshelf")
        with (
            patch.object(
                auto_update, "audiobookshelf_target_status", return_value=target
            ),
            patch.object(auto_update, "_audiobookshelf_launch_configuration"),
            patch.object(
                auto_update,
                "install_audiobookshelf_runtime",
                return_value={"version": "2.39.0"},
            ),
            patch.object(Update, "_next_check_at", {"Audiobookshelf": 1}),
            patch("api.api_state.notify_event") as notify,
        ):
            self.updater._run_scheduled_update_if_due(
                "Audiobookshelf", self.config, "audiobookshelf", None
            )
            status = state.get_update_status("Audiobookshelf")
            self.assertEqual(status["status"], "blocked")
            self.assertEqual(status["major_update_version"], "v3.0.1")
            self.assertEqual(status["current_version"], "2.39.0")
            self.assertEqual(status["available_version"], "2.39.0")
            self.assertGreater(status["next_check_at"], 1)
            state._record_applied_update_notice.assert_called_once()
            self.assertEqual(
                [c.args[0] for c in notify.call_args_list],
                ["update.available", "update.succeeded"],
            )

    def test_startup_schedule_cannot_erase_an_abs_advisory(self):
        state = object.__new__(APIState)
        state._update_cache = {}
        state._update_cache_lock = threading.Lock()
        target = {
            "installed": True,
            "current_version": "2.39.0",
            "available_version": "2.39.0",
            "major_update_version": "v3.0.1",
            "commit_sha": "a" * 40,
        }
        self.updater._write_update_status.side_effect = state.set_update_status
        with (
            patch.object(
                auto_update, "audiobookshelf_target_status", return_value=target
            ),
            patch.object(auto_update, "_audiobookshelf_launch_configuration"),
            patch("api.api_state.notify_event") as notify,
        ):
            result = self.updater.initial_update_check(
                "Audiobookshelf", self.config, "audiobookshelf", None
            )
            self.assertEqual(result, ("started", None))
            state.set_update_status(
                "Audiobookshelf", {"status": "scheduled", "next_check_at": 123}
            )
            status = state.get_update_status("Audiobookshelf")
            self.assertEqual(status["major_update_version"], "v3.0.1")
            self.assertEqual(status["status"], "blocked")
            self.assertEqual(status["next_check_at"], 123)
            notify.assert_called_once()
            state.set_update_status("Audiobookshelf", {"status": "no_update"})
            self.assertNotIn(
                "major_update_version", state.get_update_status("Audiobookshelf")
            )

    def test_notice_identity_and_notifications_track_the_advertised_major(self):
        state = object.__new__(APIState)
        state._update_cache = {}
        state._update_cache_lock = threading.Lock()
        row = {
            "status": "blocked",
            "process_name": "Audiobookshelf",
            "reason": "major_update_requires_selection",
            "current_version": "2.39.0",
            "available_version": "2.39.0",
            "major_update_available": True,
        }
        notices = []
        with patch("api.api_state.notify_event") as notify:
            for major in ("v3.0.1", "v3.0.1", "v3.0.2"):
                payload = {**row, "major_update_version": major}
                state.set_update_status("Audiobookshelf", payload)
                notice = process._build_update_notice_entry(
                    payload, {"repo_url": "https://github.com/example/service"}
                )
                self.assertTrue(notice["major_update_available"])
                self.assertEqual(notice["major_update_version"], major)
                self.assertTrue(notice["release_url"].endswith("/" + major))
                notices.append(notice["preference_key"])
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(notices[0], notices[1])
        self.assertNotEqual(notices[1], notices[2])

    def test_old_client_gets_structured_conflict_then_confirmed_request_succeeds(self):
        request = SimpleNamespace(
            process_name="Example",
            allow_override=False,
            target=None,
            protection_override=None,
        )
        with (
            patch.object(
                process,
                "_run_migration_lifecycle_admitted",
                side_effect=lambda name, action, fn: fn(),
            ),
            patch.object(process, "record_diagnostic_event"),
        ):
            with self.assertRaises(process.HTTPException) as conflict:
                asyncio.run(process.update_install(request, self.updater, Mock(), None))
            self.assertEqual(conflict.exception.status_code, 409)
            self.assertEqual(
                conflict.exception.detail["major_update_version"], "v2.0.0"
            )
            request.confirm_major_version = "v2.0.0"
            result = asyncio.run(
                process.update_install(request, self.updater, Mock(), None)
            )
            self.assertEqual(result["status"], "updated")
