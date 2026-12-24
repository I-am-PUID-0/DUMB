import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from utils.startup import (
    frontend_start_readiness,
    run_grouped_preinstall,
    run_migration_aware_preinstall,
    run_parallel_preinstall,
    start_control_plane_before_preinstall,
    sync_frontend_source_from_image,
)
from utils import image_runtime_overrides, runtime_origins, startup


class FrontendStartupTests(unittest.TestCase):
    def setUp(self):
        # These contracts model legacy images without protected origin metadata.
        # Do not inspect the host's /usr hierarchy to choose that fixture mode.
        self.enterContext(
            patch.object(
                image_runtime_overrides, "read_runtime_origin", return_value=None
            )
        )
        self.enterContext(
            patch.object(runtime_origins, "read_runtime_origin", return_value=None)
        )

    def _frontend_config(self, root: Path, version: str = "1.2.0") -> dict:
        entrypoint = root / ".output" / "server" / "index.mjs"
        entrypoint.parent.mkdir(parents=True)
        entrypoint.write_text("// built frontend\n", encoding="utf-8")
        (root / "package.json").write_text(
            json.dumps({"name": "dmbdb", "version": version}),
            encoding="utf-8",
        )
        return {
            "enabled": True,
            "config_dir": str(root),
            "command": ["node", ".output/server/index.mjs"],
            "commit_sha": "",
            "branch_enabled": False,
            "release_version_enabled": False,
        }

    def test_transferred_native_pin_keeps_installed_commit(self):
        from utils import setup

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._frontend_config(root)
            sha = "a" * 40
            config.update(repo_owner="I-am-PUID-0", repo_name="dmbdb", commit_sha=sha)
            (root / "version.txt").write_text("commit-" + sha[:12])
            (root / ".dumb_branch_state.json").write_text(
                json.dumps(
                    dict(
                        repo_owner="nicocapalbo",
                        repo_name="dmbdb",
                        source_kind="commit",
                        source_ref=sha,
                        commit_sha=sha,
                    )
                )
            )
            with (
                patch.object(setup, "_BRANCH_STATE_DIR", directory),
                patch.object(
                    setup.downloader, "get_commit", return_value=("archive", "folder")
                ) as get_commit,
                patch.object(setup.downloader, "download_and_extract") as download,
            ):
                for owner in ("I-am-PUID-0", "nicocapalbo"):
                    config["repo_owner"] = owner
                    with self.subTest(configured_owner=owner):
                        self.assertEqual(
                            (True, None),
                            setup.setup_branch_version(
                                Mock(), config, "Dashboard", "dumb_frontend"
                            ),
                        )
                        get_commit.assert_called_with("I-am-PUID-0", "dmbdb", sha)
                        self.assertEqual(config["repo_owner"], owner)
                download.assert_not_called()

    def test_image_frontend_sync_is_opt_in(self):
        manager = Mock()
        logger = Mock()

        self.assertFalse(
            sync_frontend_source_from_image(manager, logger=logger, enabled=False)
        )

        manager.get.assert_not_called()
        manager.save_config.assert_not_called()

    def test_image_frontend_sync_defaults_to_disabled_without_environment_opt_in(self):
        manager = Mock()
        logger = Mock()

        with patch.dict("os.environ", {"DUMB_FRONTEND_SYNC_SOURCE": ""}):
            self.assertFalse(sync_frontend_source_from_image(manager, logger=logger))

        manager.get.assert_not_called()
        manager.set.assert_not_called()
        manager.save_config.assert_not_called()

    def test_image_frontend_sync_updates_only_source_selectors(self):
        managed_runtime_dir = str(Path("/dumb/frontend").resolve())
        current = {
            "enabled": True,
            "config_dir": managed_runtime_dir,
            "repo_owner": "I-am-PUID-0",
            "repo_name": "dmbdb",
            "commit_sha": "8d647ca5b57c22ce6a95862f51882063f55f9c2c",
            "branch_enabled": False,
            "branch": "main",
            "release_version_enabled": False,
            "release_version": "v1.94.0",
            "port": 3005,
            "host": "0.0.0.0",
            "env": {"EXAMPLE": "preserved"},
        }
        manager = Mock()
        manager.get.return_value = {"frontend": current}
        logger = Mock()
        origin = {
            "runtime_dir": managed_runtime_dir,
            "identity": {
                "repository": "I-am-PUID-0/dmbdb",
                "source_kind": "branch",
                "requested_ref": "dev",
                "source_commit": "8686cdb6c027fc932396c4609da17c27f277bc8f",
            },
        }
        with patch("utils.runtime_origins.read_runtime_origin", return_value=origin):
            self.assertTrue(
                sync_frontend_source_from_image(manager, logger=logger, enabled=True)
            )

        expected = {
            **current,
            "commit_sha": "8686cdb6c027fc932396c4609da17c27f277bc8f",
            "branch": "dev",
        }
        manager.set.assert_called_once_with("dumb", "frontend", expected)
        manager.save_config.assert_called_once_with()
        logger.info.assert_called_once()

    def test_image_frontend_sync_leaves_custom_runtime_source_untouched(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend = self._frontend_config(Path(temp_dir))
            frontend["commit_sha"] = ""
            manager = Mock()
            manager.get.return_value = {"frontend": frontend}
            logger = Mock()
            origin = {
                "runtime_dir": "/dumb/frontend",
                "identity": {
                    "repository": "I-am-PUID-0/dmbdb",
                    "source_kind": "commit",
                    "requested_ref": "dev",
                    "source_commit": "a" * 40,
                },
            }
            with patch(
                "utils.runtime_origins.read_runtime_origin", return_value=origin
            ):
                self.assertFalse(
                    sync_frontend_source_from_image(
                        manager, logger=logger, enabled=True
                    )
                )

        manager.set.assert_not_called()
        manager.save_config.assert_not_called()
        logger.info.assert_called_once()

    def test_image_frontend_sync_leaves_disabled_frontend_untouched(self):
        manager = Mock()
        manager.get.return_value = {"frontend": {"enabled": False}}
        logger = Mock()

        self.assertFalse(
            sync_frontend_source_from_image(manager, logger=logger, enabled=True)
        )

        manager.set.assert_not_called()
        manager.save_config.assert_not_called()

    def test_invalid_image_frontend_identity_never_rewrites_saved_config(self):
        manager = Mock()
        manager.get.return_value = {"frontend": {"enabled": True, "branch": "main"}}
        logger = Mock()
        origin = {
            "identity": {"repository": "I-am-PUID-0/dmbdb", "source_commit": "bad"}
        }
        with patch("utils.runtime_origins.read_runtime_origin", return_value=origin):
            self.assertFalse(
                sync_frontend_source_from_image(manager, logger=logger, enabled=True)
            )

        manager.set.assert_not_called()
        manager.save_config.assert_not_called()
        logger.error.assert_called_once()

    def test_unsafe_image_origin_metadata_does_not_abort_startup_sync(self):
        from utils.runtime_origins import RuntimeOriginError

        manager = Mock()
        manager.get.return_value = {"frontend": {"enabled": True}}
        logger = Mock()
        with patch(
            "utils.runtime_origins.read_runtime_origin",
            side_effect=RuntimeOriginError("unsafe origin metadata"),
        ):
            self.assertFalse(
                sync_frontend_source_from_image(manager, logger=logger, enabled=True)
            )

        manager.set.assert_not_called()
        manager.save_config.assert_not_called()
        logger.error.assert_called_once()

    def test_major_recovery_skips_preinstall_before_any_installer(self):
        installer = Mock()
        with patch(
            "utils.infinidysk_migration_admission.infinidysk_major_recovery_pending",
            return_value=True,
        ):
            failures, reason = run_migration_aware_preinstall(
                [("infinidysk", "InfiniDysk"), ("sonarr", "Sonarr")], installer
            )
        self.assertEqual(failures, {})
        self.assertIn("major migration", reason)
        installer.assert_not_called()

    def test_installed_frontend_can_start_before_service_preinstall(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir))

            self.assertTrue(frontend_start_readiness(config)[0])

    def test_missing_runtime_is_deferred(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir))
            (Path(temp_dir) / ".output" / "server" / "index.mjs").unlink()

            self.assertFalse(frontend_start_readiness(config)[0])

    def test_branch_install_is_deferred(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir))
            config["branch_enabled"] = True

            self.assertFalse(frontend_start_readiness(config)[0])

    def test_commit_install_is_deferred(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir))
            config["commit_sha"] = "a" * 40

            ready, reason = frontend_start_readiness(config)

            self.assertFalse(ready)
            self.assertIn("commit installation", reason)

    def test_matching_hash_verified_baked_commit_can_start_early(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir))
            config["commit_sha"] = "a" * 40
            origin = {
                "runtime_dir": str(Path(temp_dir).resolve()),
                "identity": {
                    "repository": "I-am-PUID-0/dmbdb",
                    "source_commit": "a" * 40,
                },
            }
            with (
                patch.object(
                    image_runtime_overrides,
                    "image_runtime_override_preinstall_required",
                    return_value=False,
                ),
                patch.object(
                    image_runtime_overrides, "read_runtime_origin", return_value=origin
                ),
                patch.object(
                    image_runtime_overrides, "baked_payload_matches", return_value=True
                ) as verify_baked,
            ):
                self.assertEqual(frontend_start_readiness(config), (True, None))

            verify_baked.assert_called_once_with(
                "dumb_frontend", Path(temp_dir).resolve(), origin
            )

    def test_baked_commit_must_match_repository_commit_and_payload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir))
            config["commit_sha"] = "a" * 40
            origin = {
                "runtime_dir": str(Path(temp_dir).resolve()),
                "identity": {
                    "repository": "other-owner/dmbdb",
                    "source_commit": "b" * 40,
                },
            }
            with (
                patch.object(
                    image_runtime_overrides,
                    "image_runtime_override_preinstall_required",
                    return_value=False,
                ),
                patch.object(
                    image_runtime_overrides, "read_runtime_origin", return_value=origin
                ),
                patch.object(
                    image_runtime_overrides, "baked_payload_matches", return_value=True
                ) as verify_baked,
            ):
                ready, reason = frontend_start_readiness(config)

            self.assertFalse(ready)
            self.assertIn("commit installation", reason)
            verify_baked.assert_not_called()

    def test_matching_pinned_release_can_start_early(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir), version="1.2.0")
            config.update(
                {"release_version_enabled": True, "release_version": "v1.2.0"}
            )

            self.assertTrue(frontend_start_readiness(config)[0])

    def test_different_or_floating_release_is_deferred(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = self._frontend_config(Path(temp_dir), version="1.2.0")
            config.update(
                {"release_version_enabled": True, "release_version": "v1.3.0"}
            )
            self.assertFalse(frontend_start_readiness(config)[0])

            config["release_version"] = "latest"
            self.assertFalse(frontend_start_readiness(config)[0])

    def test_installed_frontend_starts_before_service_preinstall(self):
        events = []
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_config = self._frontend_config(Path(temp_dir))
            start_control_plane_before_preinstall(
                api_enabled=True,
                start_api=lambda: events.append("api"),
                frontend_config=frontend_config,
                start_frontend=lambda: events.append("frontend") or True,
                preinstall_services=lambda: events.append("preinstall"),
            )

        self.assertEqual(events, ["api", "frontend", "preinstall"])

    def test_frontend_needing_install_starts_after_service_preinstall(self):
        events = []
        with tempfile.TemporaryDirectory() as temp_dir:
            frontend_config = self._frontend_config(Path(temp_dir))
            (Path(temp_dir) / ".output" / "server" / "index.mjs").unlink()
            start_control_plane_before_preinstall(
                api_enabled=True,
                start_api=lambda: events.append("api"),
                frontend_config=frontend_config,
                start_frontend=lambda: events.append("frontend") or True,
                preinstall_services=lambda: events.append("preinstall"),
            )

        self.assertEqual(events, ["api", "preinstall", "frontend"])

    def test_parallel_preinstall_reports_failure_without_raising(self):
        attempted = []

        def install_target(_key, name):
            attempted.append(name)
            if name == "Prowlarr":
                raise RuntimeError("archive validation failed")

        failures = run_parallel_preinstall(
            [("prowlarr", "Prowlarr"), ("sonarr", "Sonarr")],
            install_target,
        )

        self.assertCountEqual(attempted, ["Prowlarr", "Sonarr"])
        self.assertEqual(failures, {"Prowlarr": "archive validation failed"})

    def test_grouped_preinstall_serializes_instances_of_same_service(self):
        active_keys = set()
        overlap = []
        lock = threading.Lock()

        def install_target(key, _name):
            with lock:
                if key in active_keys:
                    overlap.append(key)
                active_keys.add(key)
            time.sleep(0.01)
            with lock:
                active_keys.remove(key)

        failures = run_grouped_preinstall(
            [
                ("seerr", "Seerr Main"),
                ("seerr", "Seerr InfiniDysk"),
                ("sonarr", "Sonarr Main"),
            ],
            install_target,
        )

        self.assertEqual(failures, {})
        self.assertEqual(overlap, [])

    def test_grouped_preinstall_uses_dynamic_resource_limit(self):
        targets = [(f"service-{index}", f"Service {index}") for index in range(10)]
        with patch.object(
            startup, "preinstall_worker_count", return_value=6
        ) as worker_count:
            failures = run_grouped_preinstall(targets, lambda _key, _name: None)

        self.assertEqual(failures, {})
        worker_count.assert_called_once_with(10)

    def test_pre_mutation_namespace_recovery_skips_runtime_preinstall(self):
        attempted = []
        with patch(
            "utils.infinidysk_migration_admission."
            "infinidysk_namespace_pre_mutation_interrupted",
            return_value=True,
        ):
            failures, skipped_reason = run_migration_aware_preinstall(
                [("infinidysk", "InfiniDysk"), ("sonarr", "Sonarr")],
                lambda key, name: attempted.append((key, name)),
            )

        self.assertEqual(failures, {})
        self.assertEqual(attempted, [])
        self.assertIn("already-installed legacy topology", skipped_reason)

    def test_normal_boot_still_runs_grouped_preinstall(self):
        attempted = []
        with patch(
            "utils.infinidysk_migration_admission."
            "infinidysk_namespace_pre_mutation_interrupted",
            return_value=False,
        ):
            failures, skipped_reason = run_migration_aware_preinstall(
                [("infinidysk", "InfiniDysk")],
                lambda key, name: attempted.append((key, name)),
            )

        self.assertEqual(failures, {})
        self.assertIsNone(skipped_reason)
        self.assertEqual(attempted, [("infinidysk", "InfiniDysk")])


class FrontendComposeContractTests(unittest.TestCase):
    def test_shipped_compose_leaves_image_frontend_source_sync_opt_in(self):
        compose_path = Path(__file__).resolve().parents[1] / "docker-compose.yml"
        compose = compose_path.read_text(encoding="utf-8")

        self.assertNotRegex(
            compose,
            r"(?m)^\s*-\s*DUMB_FRONTEND_SYNC_SOURCE=1\s*$",
        )
        self.assertRegex(
            compose,
            r"(?m)^\s*#\s*-\s*DUMB_FRONTEND_SYNC_SOURCE=1\s*$",
        )

        self.assertRegex(
            compose,
            r"(?m)^\s*-\s*/home/username/docker/DUMB/mnt/debrid:/mnt/debrid:rshared\s*$",
        )


if __name__ == "__main__":
    unittest.main()
