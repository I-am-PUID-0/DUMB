import json
import errno
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from utils import install_cache as install_cache_module
from utils import zilean_runtime_layout
from utils.install_cache import InstallCache
from utils.transactional_install import (
    DeferredClearTransaction,
    DirectoryReleaseTransaction,
    RuntimeRollbackSnapshot,
    TransactionError,
)


class InstallCacheTests(unittest.TestCase):
    def test_changed_cache_root_owner_repairs_complete_tree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir, "cache")
            nested = root / "downloads" / "objects"
            nested.mkdir(parents=True)
            cached_file = nested / "release.bin"
            cached_file.write_bytes(b"cached")
            shared = nested / "pnpm-exec"
            shared.write_bytes(b"runtime")
            os.link(shared, Path(temp_dir, "installed"))
            real_lstat = Path.lstat

            def changed_root_owner(path):
                info = real_lstat(path)
                if Path(path) == root:
                    return type(
                        "ChangedOwnerStat",
                        (),
                        {
                            "st_mode": info.st_mode,
                            "st_uid": info.st_uid + 1,
                            "st_gid": info.st_gid + 1,
                        },
                    )()
                return info

            with (
                patch.object(Path, "lstat", changed_root_owner),
                patch.object(install_cache_module, "_secure_cache_entry") as secure,
            ):
                install_cache_module._repair_cache_tree(
                    root, os.geteuid(), os.getegid()
                )

            secured_paths = {Path(call.args[0]) for call in secure.call_args_list}
            self.assertIn(root, secured_paths)
            self.assertIn(root / "downloads", secured_paths)
            self.assertIn(nested, secured_paths)
            self.assertIn(cached_file, secured_paths)
            self.assertNotIn(shared, secured_paths)

    def test_cache_mode_repair_preserves_executable_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            executable = root / "runtime"
            executable.write_bytes(b"runtime")
            executable.chmod(0o777)
            ordinary = root / "manifest.json"
            ordinary.write_text("{}", encoding="utf-8")
            ordinary.chmod(0o666)
            writable_dir = root / "dependencies"
            writable_dir.mkdir(mode=0o777)
            writable_dir.chmod(0o777)

            for path in (executable, ordinary, writable_dir):
                install_cache_module._secure_cache_entry(
                    path, os.geteuid(), os.getegid()
                )

            self.assertEqual(executable.stat().st_mode & 0o777, 0o755)
            self.assertEqual(ordinary.stat().st_mode & 0o777, 0o644)
            self.assertEqual(writable_dir.stat().st_mode & 0o777, 0o755)

    def test_symlinked_cache_root_uses_isolated_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target"
            target.mkdir()
            sentinel = target / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            configured = root / "cache"
            configured.symlink_to(target, target_is_directory=True)
            fallback = root / "fallback"
            fallback.mkdir()
            cache = InstallCache(configured)

            with patch.object(
                install_cache_module,
                "_isolated_fallback_cache_root",
                return_value=fallback,
            ):
                cache.ensure()

            self.assertEqual(cache.root, fallback)
            self.assertTrue(cache.fallback_reason)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertTrue(cache.telemetry_db.is_file())

    def test_disappearing_sqlite_sidecars_do_not_force_fallback(self):
        for suffix in ("-wal", "-shm"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as temp_dir:
                configured = Path(temp_dir, "cache")
                cache = InstallCache(configured)
                real_initialize = cache._initialize_database
                real_secure = install_cache_module._secure_cache_entry
                sidecar = cache.telemetry_db.with_name(
                    f"{cache.telemetry_db.name}{suffix}"
                )

                def initialize_with_sidecar():
                    real_initialize()
                    sidecar.write_bytes(b"transient SQLite sidecar")

                def disappear_before_secure(path, user_id, group_id):
                    if Path(path) == sidecar:
                        sidecar.unlink(missing_ok=True)
                    return real_secure(Path(path), user_id, group_id)

                with (
                    patch.object(
                        cache,
                        "_initialize_database",
                        side_effect=initialize_with_sidecar,
                    ),
                    patch.object(
                        install_cache_module,
                        "_secure_cache_entry",
                        side_effect=disappear_before_secure,
                    ),
                ):
                    cache.ensure()

                self.assertEqual(cache.root, configured)
                self.assertIsNone(cache.fallback_reason)
                self.assertTrue(cache.telemetry_db.is_file())

    def test_permission_failure_uses_isolated_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            configured = root / "cache"
            configured.mkdir()
            fallback = root / "fallback"
            fallback.mkdir()
            cache = InstallCache(configured)
            real_repair = install_cache_module._repair_cache_tree

            def deny_configured(path, user_id, group_id):
                if Path(path) == configured:
                    raise PermissionError("simulated ownership denial")
                return real_repair(Path(path), user_id, group_id)

            with (
                patch.object(
                    install_cache_module,
                    "_repair_cache_tree",
                    side_effect=deny_configured,
                ),
                patch.object(
                    install_cache_module,
                    "_isolated_fallback_cache_root",
                    return_value=fallback,
                ),
            ):
                cache.ensure()

            status = cache.status()
            self.assertTrue(status["using_fallback"])
            self.assertIn("ownership denial", status["fallback_reason"])
            self.assertEqual(status["path"], str(fallback))
            self.assertEqual(status["configured_path"], str(configured))

    def test_mounted_cache_namespace_uses_isolated_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            configured = root / "cache"
            configured.mkdir()
            fallback = root / "fallback"
            fallback.mkdir()
            cache = InstallCache(configured)
            real_is_mount = Path.is_mount

            def mounted_artifacts(path):
                if Path(path) == configured / "artifacts":
                    return True
                return real_is_mount(path)

            with (
                patch.object(Path, "is_mount", mounted_artifacts),
                patch.object(
                    install_cache_module,
                    "_isolated_fallback_cache_root",
                    return_value=fallback,
                ),
            ):
                cache.ensure()

            self.assertEqual(cache.root, fallback)
            self.assertIn("mounted install-cache namespace", cache.fallback_reason)

    def test_download_cache_verifies_content_and_quarantines_corruption(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = InstallCache(Path(temp_dir, "cache"))
            metadata = cache.store_download(
                "https://example.invalid/release.zip",
                b"verified-content",
                etag='"v1"',
                filename="release.zip",
            )

            content, restored = cache.lookup_download(
                "https://example.invalid/release.zip"
            )
            self.assertEqual(content, b"verified-content")
            self.assertEqual(restored["sha256"], metadata["sha256"])

            object_path = cache._object_path(metadata["sha256"])
            object_path.write_bytes(b"corrupt")
            content, restored = cache.lookup_download(
                "https://example.invalid/release.zip"
            )
            self.assertIsNone(content)
            self.assertEqual(restored, {})
            self.assertFalse(object_path.exists())
            self.assertTrue(any(cache.quarantine.iterdir()))

    def test_artifact_restore_rejects_modified_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "server.js").write_text("working", encoding="utf-8")
            cache = InstallCache(root / "cache")
            cache.store_artifact("example", "a" * 64, source)
            artifact_file = (
                cache.artifacts / "example" / ("a" * 64) / "files" / "server.js"
            )
            artifact_file.write_text("corrupt", encoding="utf-8")

            restored, error = cache.restore_artifact(
                "example", "a" * 64, root / "restore"
            )

            self.assertFalse(restored)
            self.assertIn("manifest", error)
            self.assertFalse((cache.artifacts / "example" / ("a" * 64)).exists())

    def test_artifact_restore_preserves_guarded_riven_python_symlinks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            python_bin = source / "venv/bin"
            python_bin.mkdir(parents=True)
            python_link = python_bin / "python3.13"
            python_link.symlink_to("/opt/python3.13/bin/python3.13")
            cache = InstallCache(root / "cache")

            with patch.object(
                install_cache_module,
                "is_protected_riven_python_link",
                return_value=True,
            ):
                cache.store_artifact("riven_backend", "9" * 64, source)
                destination = root / "restored-riven"
                restored, error = cache.restore_artifact(
                    "riven_backend", "9" * 64, destination
                )

            self.assertTrue(restored, error)
            restored_link = destination / "venv/bin/python3.13"
            self.assertTrue(restored_link.is_symlink())
            self.assertEqual(
                os.readlink(restored_link), "/opt/python3.13/bin/python3.13"
            )

    def test_artifact_cache_rejects_symlink_escaping_the_tree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "escape").symlink_to("../../outside")
            cache = InstallCache(root / "cache")

            with self.assertRaises(ValueError):
                cache.store_artifact("example", "b" * 64, source)

    @staticmethod
    def _zilean_static_artifact(root):
        source = root / "zilean-source"
        webroot = source / "app/wwwroot"
        webroot.mkdir(parents=True)
        (webroot / "index.html").write_text("fixture static frontend")
        (source / "app/zilean-api.dll").write_bytes(b"fixture DLL")
        (source / "wwwroot").symlink_to("app/wwwroot", target_is_directory=True)
        return source

    def test_zilean_artifact_round_trip_preserves_closed_relocatable_static_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            cache = InstallCache(root / "cache")
            manifest = cache.store_artifact("zilean", "c" * 64, source)
            self.assertEqual(manifest["service_key"], "zilean")
            self.assertIn(
                {"path": "wwwroot", "type": "symlink", "target": "app/wwwroot"},
                manifest["entries"],
            )
            self.assertEqual(
                1,
                sum(
                    entry["path"] == "app/wwwroot/index.html"
                    for entry in manifest["entries"]
                ),
            )
            self.assertFalse(
                any(
                    entry["path"].startswith("wwwroot/")
                    for entry in manifest["entries"]
                )
            )
            source.rename(root / "original-source-moved")
            destination = root / "restored-program"
            restored, error = cache.restore_artifact("zilean", "c" * 64, destination)
            self.assertTrue(restored, error)
            self.assertTrue((destination / "wwwroot").is_symlink())
            self.assertEqual(os.readlink(destination / "wwwroot"), "app/wwwroot")
            self.assertEqual(
                (destination / "wwwroot").resolve(), destination / "app/wwwroot"
            )
            self.assertEqual(
                (destination / "wwwroot/index.html").read_text(),
                "fixture static frontend",
            )
            self.assertEqual(
                manifest["entries"],
                cache._manifest_for_tree(destination, service_key="zilean"),
            )

    def test_zilean_static_directory_alias_is_not_a_generic_artifact_exemption(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            cache = InstallCache(root / "cache")
            with self.assertRaisesRegex(ValueError, "directory symlink"):
                cache._manifest_for_tree(source)
            for service in ("example", "silo", "audiobookshelf", "cli_debrid"):
                with (
                    self.subTest(service=service),
                    self.assertRaisesRegex(ValueError, "directory symlink"),
                ):
                    cache.store_artifact(service, "d" * 64, source)
            self.assertTrue((source / "wwwroot").is_symlink())

    def test_zilean_absolute_legacy_alias_is_not_admitted_to_new_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            alias = source / "wwwroot"
            alias.unlink()
            alias.symlink_to(source / "app/wwwroot", target_is_directory=True)
            cache = InstallCache(root / "cache")
            with self.assertRaisesRegex(ValueError, "directory symlink"):
                cache.store_artifact("zilean", "e" * 64, source)
            self.assertTrue(alias.is_symlink())

    def test_zilean_unqualified_source_alias_is_refused_before_copying_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            cache = InstallCache(root / "cache")
            with (
                patch.object(
                    install_cache_module, "is_zilean_webroot_alias", return_value=False
                ) as validate_alias,
                patch.object(install_cache_module.shutil, "copytree") as copy_payload,
                self.assertRaisesRegex(ValueError, "directory symlink"),
            ):
                cache.store_artifact("zilean", "3" * 64, source)
            validate_alias.assert_called_once_with(source)
            copy_payload.assert_not_called()
            self.assertTrue((source / "wwwroot").is_symlink())

    def test_zilean_mounted_static_target_is_rejected_before_copy_or_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            cache = InstallCache(root / "cache")
            for mounted in (
                source,
                source / "app",
                source / "app/wwwroot",
                source / "app/wwwroot/nested-mount",
                source / "wwwroot",
            ):
                with (
                    self.subTest(mounted=mounted),
                    patch.object(
                        zilean_runtime_layout,
                        "_webroot_mounts",
                        return_value=(Path("/"), mounted),
                    ),
                    patch.object(
                        install_cache_module.shutil, "copytree"
                    ) as copy_payload,
                    patch.object(install_cache_module, "sha256_file") as hash_payload,
                ):
                    with self.assertRaises(ValueError):
                        cache.store_artifact("zilean", "5" * 64, source)
                    with self.assertRaises(ValueError):
                        cache._manifest_for_tree(source, service_key="zilean")
                    copy_payload.assert_not_called()
                    hash_payload.assert_not_called()

    def test_zilean_artifact_corruption_is_quarantined_without_restoring_any_bytes(
        self,
    ):
        for mutation in ("asset", "dll", "mode", "alias"):
            with (
                self.subTest(mutation=mutation),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary)
                source = self._zilean_static_artifact(root)
                cache = InstallCache(root / "cache")
                cache.store_artifact("zilean", "f" * 64, source)
                artifact = cache.artifacts / "zilean" / ("f" * 64)
                files = artifact / "files"
                if mutation == "asset":
                    (files / "app/wwwroot/index.html").write_text("changed asset")
                elif mutation == "dll":
                    (files / "app/zilean-api.dll").write_bytes(b"changed DLL")
                elif mutation == "mode":
                    (files / "app/zilean-api.dll").chmod(0o755)
                else:
                    (files / "app/other-wwwroot").mkdir()
                    (files / "wwwroot").unlink()
                    (files / "wwwroot").symlink_to(
                        "app/other-wwwroot", target_is_directory=True
                    )
                destination = root / "restored-program"
                restored, error = cache.restore_artifact(
                    "zilean", "f" * 64, destination
                )
                self.assertFalse(restored)
                self.assertTrue(error)
                self.assertFalse(destination.exists())
                self.assertFalse(artifact.exists())
                self.assertTrue(any(cache.quarantine.iterdir()))

    def test_zilean_artifact_manifest_is_bound_to_requested_service(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            cache = InstallCache(root / "cache")
            cache.store_artifact("zilean", "1" * 64, source)
            artifact = cache.artifacts / "zilean" / ("1" * 64)
            path = artifact / "manifest.json"
            manifest = json.loads(path.read_text())
            manifest["service_key"] = "example"
            path.write_text(json.dumps(manifest))
            destination = root / "restored-program"
            restored, error = cache.restore_artifact("zilean", "1" * 64, destination)
            self.assertFalse(restored)
            self.assertIn("service", error)
            self.assertFalse(destination.exists())
            self.assertFalse(artifact.exists())
            self.assertTrue(any(cache.quarantine.iterdir()))

    def test_zilean_empty_static_target_deletion_quarantines_the_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            (source / "app/wwwroot/index.html").unlink()
            cache = InstallCache(root / "cache")
            cache.store_artifact("zilean", "4" * 64, source)
            artifact = cache.artifacts / "zilean" / ("4" * 64)
            (artifact / "files/app/wwwroot").rmdir()
            self.assertTrue((artifact / "files/wwwroot").is_symlink())
            self.assertFalse((artifact / "files/wwwroot").exists())
            destination = root / "restored-program"
            restored, error = cache.restore_artifact("zilean", "4" * 64, destination)
            self.assertFalse(restored)
            self.assertTrue(error)
            self.assertFalse(destination.exists())
            self.assertFalse(artifact.exists())
            self.assertTrue(any(cache.quarantine.iterdir()))

    def test_zilean_directory_alias_cannot_be_relabelled_as_another_service(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._zilean_static_artifact(root)
            cache = InstallCache(root / "cache")
            cache.store_artifact("zilean", "2" * 64, source)
            original = cache.artifacts / "zilean" / ("2" * 64)
            wrong_service = cache.artifacts / "example" / ("2" * 64)
            shutil.copytree(original, wrong_service, symlinks=True)
            path = wrong_service / "manifest.json"
            manifest = json.loads(path.read_text())
            manifest["service_key"] = "example"
            path.write_text(json.dumps(manifest))
            destination = root / "restored-program"
            restored, error = cache.restore_artifact("example", "2" * 64, destination)
            self.assertFalse(restored)
            self.assertIn("directory symlink", error)
            self.assertFalse(destination.exists())
            self.assertFalse(wrong_service.exists())
            self.assertTrue(original.exists())
            self.assertTrue(any(cache.quarantine.iterdir()))

    def test_operation_status_is_persisted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = InstallCache(Path(temp_dir, "cache"))
            operation_id = cache.begin_operation("Example")
            cache.update_operation(
                operation_id,
                stage="complete",
                status="completed",
                cache_hits=1,
            )

            operation = cache.recent_operations(1)[0]
            self.assertEqual(operation["process_name"], "Example")
            self.assertEqual(operation["stage"], "complete")
            self.assertEqual(operation["cache_hits"], 1)

    def test_status_includes_legacy_cache_in_combined_total(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cache = InstallCache(root / "cache")
            cache.store_download("https://example.invalid/file", b"managed")
            legacy = root / "legacy-pip"
            legacy.mkdir()
            (legacy / "wheel.bin").write_bytes(b"legacy-cache")
            specs = [
                {
                    "path": str(legacy),
                    "resolved_path": str(legacy.resolve()),
                    "manager": "pip",
                    "label": "Legacy per-service pip cache",
                }
            ]

            with patch.object(cache, "_legacy_candidate_specs", return_value=specs):
                status = cache.status()

            self.assertEqual(status["legacy_bytes"], len(b"legacy-cache"))
            self.assertGreater(status["managed_bytes"], 0)
            self.assertEqual(
                status["total_bytes"],
                status["managed_bytes"] + status["legacy_bytes"],
            )
            self.assertEqual(status["legacy_entries"][0]["manager"], "pip")

    def test_legacy_discovery_matches_old_buckets_but_preserves_tpa_runtime(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_root = root / "config"
            pnpm_root = config_root / ".pnpm-store"
            legacy_bucket = pnpm_root / "nzbdav-0123456789ab"
            legacy_bucket.mkdir(parents=True)
            (legacy_bucket / "package.bin").write_bytes(b"old")
            tpa_runtime = pnpm_root / "traefik-proxy-admin-runtime"
            tpa_runtime.mkdir()
            (tpa_runtime / "pnpm-home").mkdir()
            cache = InstallCache(root / "cache", legacy_config_root=config_root)

            entries = cache.legacy_entries()

            self.assertEqual([entry["path"] for entry in entries], [str(legacy_bucket)])
            self.assertTrue(tpa_runtime.exists())

    def test_cleanup_removes_only_allowlisted_legacy_cache(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cache = InstallCache(root / "cache")
            legacy = root / "legacy-nuget"
            legacy.mkdir()
            (legacy / "package.bin").write_bytes(b"reclaimable")
            protected = root / "service-data.db"
            protected.write_bytes(b"keep")
            specs = [
                {
                    "path": str(legacy),
                    "resolved_path": str(legacy.resolve()),
                    "manager": "nuget",
                    "label": "Legacy per-service NuGet packages",
                }
            ]

            with patch.object(cache, "_legacy_candidate_specs", return_value=specs):
                result = cache.cleanup(["legacy"])

            self.assertFalse(legacy.exists())
            self.assertEqual(protected.read_bytes(), b"keep")
            self.assertEqual(result["removed_bytes"], len(b"reclaimable"))
            self.assertEqual(result["errors"], [])

    def test_cleanup_rejects_unknown_scope(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = InstallCache(Path(temp_dir, "cache"))

            with self.assertRaisesRegex(ValueError, "unsupported"):
                cache.cleanup(["arbitrary-path"])


class TransactionalInstallTests(unittest.TestCase):
    def test_activation_rename_failure_restores_previous_runtime(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "service"
            target.mkdir()
            (target / "version.txt").write_text("old", encoding="utf-8")
            transaction = DirectoryReleaseTransaction(str(target), "Example")
            transaction.journal = root / "journals" / "transaction.json"
            candidate = Path(transaction.prepare())
            (candidate / "version.txt").write_text("new", encoding="utf-8")
            real_replace = os.replace

            def fail_candidate_activation(source, destination):
                if Path(source) == candidate and Path(destination) == target:
                    raise OSError(errno.EIO, "simulated rename failure")
                return real_replace(source, destination)

            with patch(
                "utils.transactional_install.os.replace",
                side_effect=fail_candidate_activation,
            ):
                with self.assertRaises(TransactionError):
                    transaction.activate()

            self.assertEqual((target / "version.txt").read_text(), "old")

    def test_overlay_cross_device_rename_uses_copy_activation_and_can_roll_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "service"
            target.mkdir()
            (target / "version.txt").write_text("old", encoding="utf-8")
            transaction = DirectoryReleaseTransaction(str(target), "Example")
            transaction.journal = root / "journals" / "transaction.json"
            candidate = Path(transaction.prepare())
            (candidate / "version.txt").write_text("new", encoding="utf-8")
            real_replace = os.replace

            def reject_lower_directory_rename(source, destination):
                if Path(source) == target and Path(destination) == transaction.previous:
                    raise OSError(errno.EXDEV, "simulated overlay rename")
                return real_replace(source, destination)

            with patch(
                "utils.transactional_install.os.replace",
                side_effect=reject_lower_directory_rename,
            ):
                transaction.activate()

            self.assertTrue(transaction.activated)
            self.assertEqual((target / "version.txt").read_text(), "new")
            self.assertEqual((transaction.previous / "version.txt").read_text(), "old")
            self.assertFalse(transaction.previous_staging.exists())
            self.assertTrue(transaction.rollback())
            self.assertEqual((target / "version.txt").read_text(), "old")

    def test_candidate_activation_can_roll_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "service"
            target.mkdir()
            (target / "version.txt").write_text("old", encoding="utf-8")
            transaction = DirectoryReleaseTransaction(str(target), "Example")
            transaction.journal = root / "journals" / "transaction.json"
            candidate = Path(transaction.prepare())
            (candidate / "version.txt").write_text("new", encoding="utf-8")

            transaction.activate()
            self.assertEqual((target / "version.txt").read_text(), "new")
            self.assertTrue(transaction.rollback())
            self.assertEqual((target / "version.txt").read_text(), "old")

    def test_runtime_snapshot_preserves_persistent_data_during_restore(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "service")
            target.mkdir()
            (target / "runtime.bin").write_text("old", encoding="utf-8")
            data = target / "data"
            data.mkdir()
            (data / "database.db").write_text("original", encoding="utf-8")
            snapshot = RuntimeRollbackSnapshot(
                str(target), "Example", persistent_paths=["data"]
            )
            self.assertTrue(snapshot.capture())
            (target / "runtime.bin").write_text("broken", encoding="utf-8")
            (data / "database.db").write_text("new-data", encoding="utf-8")
            (target / "partial.bin").write_text("partial", encoding="utf-8")

            self.assertTrue(snapshot.rollback())
            self.assertEqual((target / "runtime.bin").read_text(), "old")
            self.assertEqual((data / "database.db").read_text(), "new-data")
            self.assertFalse((target / "partial.bin").exists())

    def test_recovery_restores_previous_after_interrupted_activation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "service"
            previous = root / ".service.previous"
            candidate = root / ".service.candidate"
            previous.mkdir()
            (previous / "version.txt").write_text("old", encoding="utf-8")
            candidate.mkdir()
            transaction_root = root / "transactions"
            transaction_root.mkdir()
            journal = transaction_root / "service-test.json"
            journal.write_text(
                json.dumps(
                    {
                        "target": str(target),
                        "previous": str(previous),
                        "candidate": str(candidate),
                        "state": "activating",
                    }
                ),
                encoding="utf-8",
            )

            from utils import transactional_install

            original_root = transactional_install.install_cache_root
            transactional_install.install_cache_root = lambda: root
            try:
                recovered = DirectoryReleaseTransaction.recover_incomplete(str(target))
            finally:
                transactional_install.install_cache_root = original_root

            self.assertIn("restored_previous", recovered)
            self.assertEqual((target / "version.txt").read_text(), "old")
            self.assertFalse(journal.exists())

    def test_recovery_rolls_back_activated_but_uncommitted_runtime(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "service"
            previous = root / ".service.previous"
            candidate = root / ".service.candidate"
            target.mkdir()
            previous.mkdir()
            candidate.mkdir()
            (target / "version.txt").write_text("new", encoding="utf-8")
            (previous / "version.txt").write_text("old", encoding="utf-8")
            transaction_root = root / "transactions"
            transaction_root.mkdir()
            journal = transaction_root / "service-test.json"
            journal.write_text(
                json.dumps(
                    {
                        "target": str(target),
                        "previous": str(previous),
                        "candidate": str(candidate),
                        "state": "activated",
                    }
                ),
                encoding="utf-8",
            )

            from utils import transactional_install

            with patch.object(
                transactional_install, "install_cache_root", return_value=root
            ):
                recovered = DirectoryReleaseTransaction.recover_incomplete(str(target))

            self.assertIn("rolled_back_uncommitted_activation", recovered)
            self.assertEqual((target / "version.txt").read_text(), "old")
            self.assertFalse(journal.exists())

    def test_recovery_restores_overlay_copy_during_target_replacement(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "service"
            previous = root / ".service.previous"
            candidate = root / ".service.candidate"
            target.mkdir()
            previous.mkdir()
            candidate.mkdir()
            (target / "partial.txt").write_text("partial", encoding="utf-8")
            (previous / "version.txt").write_text("old", encoding="utf-8")
            (candidate / "version.txt").write_text("new", encoding="utf-8")
            transaction_root = root / "transactions"
            transaction_root.mkdir()
            journal = transaction_root / "service-test.json"
            journal.write_text(
                json.dumps(
                    {
                        "target": str(target),
                        "previous": str(previous),
                        "candidate": str(candidate),
                        "state": "replacing_overlay_target",
                    }
                ),
                encoding="utf-8",
            )

            from utils import transactional_install

            with patch.object(
                transactional_install, "install_cache_root", return_value=root
            ):
                recovered = DirectoryReleaseTransaction.recover_incomplete(str(target))

            self.assertIn("restored_overlay_previous", recovered)
            self.assertEqual((target / "version.txt").read_text(), "old")
            self.assertFalse((target / "partial.txt").exists())
            self.assertFalse(candidate.exists())
            self.assertFalse(journal.exists())

    def test_deferred_clear_can_restore_after_partial_enospc_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "service")
            target.mkdir()
            (target / "one.txt").write_text("one", encoding="utf-8")
            (target / "two.txt").write_text("two", encoding="utf-8")
            transaction = DeferredClearTransaction(str(target))
            real_replace = os.replace
            moves = 0

            def fail_second_move(source, destination):
                nonlocal moves
                if Path(source).parent == target:
                    moves += 1
                    if moves == 2:
                        raise OSError(errno.ENOSPC, "simulated full filesystem")
                return real_replace(source, destination)

            with patch(
                "utils.transactional_install.os.replace", side_effect=fail_second_move
            ):
                with self.assertRaises(OSError):
                    transaction.capture()

            self.assertTrue(transaction.rollback())
            self.assertEqual((target / "one.txt").read_text(), "one")
            self.assertEqual((target / "two.txt").read_text(), "two")


if __name__ == "__main__":
    unittest.main()
