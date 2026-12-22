import contextlib
import copy
import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import utils.service_reset as service_reset_module
from utils.service_lifecycle import ServiceLifecycleBusy
from utils.config_write_lock import CONFIGURATION_WRITE_LOCK
from utils.service_reset import (
    ServiceResetError,
    build_service_reset_preview,
    execute_service_reset,
    service_reset_preview_token_matches,
)


def _execute_service_reset(
    config_manager, process_handler, process_name, action, confirmation
):
    preview = build_service_reset_preview(config_manager, process_name, action)
    return execute_service_reset(
        config_manager,
        process_handler,
        process_name,
        action,
        confirmation,
        preview_token=preview["preview_token"],
    )


class FakeConfigManager:
    def __init__(self, root: Path, defaults: dict, config: dict):
        self.default_config_path = str(root / "defaults.json")
        self.file_path = str(root / "dumb_config.json")
        self.config = copy.deepcopy(config)
        Path(self.default_config_path).write_text(json.dumps(defaults))
        self.save_config()

    def find_key_for_process(self, process_name):
        for key, section in self.config.items():
            if not isinstance(section, dict):
                continue
            if section.get("process_name") == process_name:
                return key, None
            instances = section.get("instances")
            if isinstance(instances, dict):
                for instance_name, instance in instances.items():
                    if instance.get("process_name") == process_name:
                        return key, instance_name
        return None, None

    def save_config(self):
        Path(self.file_path).write_text(json.dumps(self.config))


class FakeProcessHandler:
    def __init__(self):
        self.stopped = []

    def stop_process(self, process_name):
        self.stopped.append(process_name)


class RunningProcess:
    pid = 4242

    @staticmethod
    def poll():
        return None


class FailedStopProcessHandler(FakeProcessHandler):
    def __init__(self, process_name):
        super().__init__()
        self.process_names = {process_name: RunningProcess()}

    @staticmethod
    def _prefixed_name(process_name):
        return process_name

    @staticmethod
    def _process_group_alive(process_group):
        return True


class ServiceResetTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.data_root = self.root / "data"
        self.data_root.mkdir()

    def tearDown(self):
        self.tempdir.cleanup()

    def _arr_defaults(self):
        config_dir = self.root / "sonarr" / "default"
        return {
            "data_root": str(self.data_root),
            "sonarr": {
                "instances": {
                    "Default": {
                        "enabled": False,
                        "process_name": "Sonarr",
                        "port": 8989,
                        "config_dir": str(config_dir),
                        "config_file": str(config_dir / "config.xml"),
                        "log_file": str(config_dir / "logs" / "sonarr.txt"),
                        "command": ["Sonarr", "-data", str(config_dir)],
                        "api_key": "",
                        "env": {},
                    }
                }
            },
        }

    def test_preview_token_is_bound_to_the_server_secret(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)

        preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _token_secret="a" * 32,
        )
        other_preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _token_secret="b" * 32,
        )

        self.assertTrue(
            service_reset_preview_token_matches(preview, preview["preview_token"])
        )
        self.assertFalse(
            service_reset_preview_token_matches(preview, other_preview["preview_token"])
        )

    def test_replaced_target_refused_before_stop_and_again_after_stop(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)
        target = self.root / "sonarr" / "default"
        target.mkdir(parents=True)

        def replace(label):
            target.rename(self.root / label)
            target.mkdir()
            (target / "retained").write_text("keep")

        for after_stop in (False, True):
            preview = build_service_reset_preview(manager, "Sonarr", "remove")
            handler = FakeProcessHandler()
            if after_stop:
                handler.stop_process = lambda name: replace("second")
            else:
                replace("first")
            with self.assertRaisesRegex(ServiceResetError, "changed"):
                execute_service_reset(
                    manager,
                    handler,
                    "Sonarr",
                    "remove",
                    "Sonarr",
                    preview_token=preview["preview_token"],
                )
            self.assertEqual((target / "retained").read_text(), "keep")
            self.assertEqual(handler.stopped, [])

    def test_directory_created_after_preview_is_not_ignored(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(manager, "Sonarr", "remove")
        directory = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        target = next(
            item for item in preview["file_targets"] if item["path"] == str(directory)
        )
        directory.mkdir(parents=True)
        (directory / "new-state.txt").write_text("preserve")

        with self.assertRaisesRegex(
            ServiceResetError, "appeared after the removal preview"
        ):
            service_reset_module._delete_target(target, dry_run=True)

        self.assertEqual((directory / "new-state.txt").read_text(), "preserve")

    def test_replaced_file_after_stop_is_preserved(self):
        defaults = self._arr_defaults()
        standalone_config_file = self.root / "sonarr" / "config.xml"
        defaults["sonarr"]["instances"]["Default"]["config_file"] = str(
            standalone_config_file
        )
        config = copy.deepcopy(defaults)
        config_file = Path(config["sonarr"]["instances"]["Default"]["config_file"])
        config_file.parent.mkdir(parents=True)
        config_file.write_text("original")
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "Sonarr", "remove")

        class ReplaceOnStop(FakeProcessHandler):
            def stop_process(self, process_name):
                self.stopped.append(process_name)
                retained = config_file.with_suffix(".retained")
                config_file.rename(retained)
                config_file.write_text("replacement")

        handler = ReplaceOnStop()
        with self.assertRaisesRegex(
            ServiceResetError,
            "changed after the removal preview or is a separate mountpoint",
        ):
            execute_service_reset(
                manager,
                handler,
                "Sonarr",
                "remove",
                "Sonarr",
                preview_token=preview["preview_token"],
            )

        self.assertEqual(handler.stopped, ["Sonarr"])
        self.assertEqual(config_file.read_text(), "replacement")

    def test_refused_stop_preserves_managed_directory(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)
        handler = FakeProcessHandler()
        handler.stop_process = lambda name: (False, "held")
        preview = build_service_reset_preview(manager, "Sonarr", "remove")
        with self.assertRaisesRegex(ServiceResetError, "refused"):
            execute_service_reset(
                manager,
                handler,
                "Sonarr",
                "remove",
                "Sonarr",
                preview_token=preview["preview_token"],
            )

    def test_remove_custom_instance_deletes_only_instance_paths(self):
        defaults = self._arr_defaults()
        movies_dir = self.root / "sonarr" / "movies"
        movies_data = self.data_root / "sonarr" / "movies"
        other_dir = self.root / "sonarr" / "other"
        movies_dir.mkdir(parents=True)
        movies_data.mkdir(parents=True)
        other_dir.mkdir(parents=True)
        (movies_dir / "runtime.txt").write_text("remove")
        (movies_data / "library.db").write_text("remove")
        (other_dir / "keep.txt").write_text("keep")
        config = copy.deepcopy(defaults)
        config["sonarr"]["instances"] = {
            "Movies": {
                **copy.deepcopy(defaults["sonarr"]["instances"]["Default"]),
                "enabled": True,
                "process_name": "Sonarr Movies",
                "port": 8990,
                "config_dir": str(movies_dir),
                "config_file": str(movies_dir / "config.xml"),
                "log_file": str(movies_dir / "logs" / "sonarr.txt"),
                "api_key": "secret",
            },
            "Other": {
                **copy.deepcopy(defaults["sonarr"]["instances"]["Default"]),
                "process_name": "Sonarr Other",
                "config_dir": str(other_dir),
                "config_file": str(other_dir / "config.xml"),
                "log_file": str(other_dir / "logs" / "sonarr.txt"),
            },
        }
        manager = FakeConfigManager(self.root, defaults, config)
        handler = FakeProcessHandler()

        preview = build_service_reset_preview(manager, "Sonarr Movies", "remove")
        self.assertEqual(preview["config_action"], "remove_instance")
        planned = {target["resolved_path"] for target in preview["file_targets"]}
        self.assertIn(str(movies_dir), planned)
        self.assertIn(str(movies_data), planned)
        self.assertNotIn(str(other_dir), planned)

        result = _execute_service_reset(
            manager, handler, "Sonarr Movies", "remove", "Sonarr Movies"
        )

        self.assertEqual(handler.stopped, ["Sonarr Movies"])
        self.assertNotIn("Movies", manager.config["sonarr"]["instances"])
        self.assertTrue((other_dir / "keep.txt").exists())
        self.assertEqual(list(movies_dir.iterdir()), [])
        self.assertEqual(list(movies_data.iterdir()), [])
        backup = Path(result["config_backup_path"])
        self.assertTrue(backup.exists())
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    @unittest.skipIf(
        os.name == "nt",
        "service reset target paths use the Linux container filesystem",
    )
    def test_remove_rejects_a_preview_after_configured_paths_change(self):
        defaults = self._arr_defaults()
        original_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        original_dir.mkdir(parents=True)
        (original_dir / "keep.txt").write_text("keep")
        changed_dir = self.root / "sonarr" / "changed"
        changed_dir.mkdir(parents=True)
        (changed_dir / "keep.txt").write_text("keep")
        manager = FakeConfigManager(self.root, defaults, defaults)
        handler = FakeProcessHandler()

        preview = build_service_reset_preview(manager, "Sonarr", "remove")
        stop_entered = threading.Event()
        finish_stop = threading.Event()
        update_finished = threading.Event()
        errors = []

        def mutate_config_during_stop():
            stop_entered.set()
            if not finish_stop.wait(timeout=5):
                raise AssertionError("reset stop hook was not released")

        def execute_reset():
            try:
                execute_service_reset(
                    manager,
                    handler,
                    "Sonarr",
                    "remove",
                    "Sonarr",
                    preview_token=preview["preview_token"],
                    before_stop=mutate_config_during_stop,
                )
            except BaseException as error:
                errors.append(error)

        reset_worker = threading.Thread(target=execute_reset, name="service-reset")
        reset_worker.start()
        self.assertTrue(stop_entered.wait(timeout=3))

        def update_config_path():
            try:
                with CONFIGURATION_WRITE_LOCK:
                    manager.config["sonarr"]["instances"]["Default"]["config_dir"] = (
                        str(changed_dir)
                    )
                    manager.save_config()
            except BaseException as error:
                errors.append(error)
            finally:
                update_finished.set()

        config_worker = threading.Thread(target=update_config_path, name="config-write")
        config_worker.start()
        try:
            self.assertTrue(update_finished.wait(timeout=3))
        finally:
            finish_stop.set()
            reset_worker.join(timeout=5)
            config_worker.join(timeout=5)

        self.assertFalse(reset_worker.is_alive())
        self.assertFalse(config_worker.is_alive())
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], ServiceResetError)
        self.assertIn("changed after preview", str(errors[0]))

        self.assertEqual(handler.stopped, ["Sonarr"])
        self.assertTrue((original_dir / "keep.txt").exists())
        self.assertTrue((changed_dir / "keep.txt").exists())

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths and symlinks")
    def test_remove_fails_closed_if_managed_config_dir_becomes_symlink(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        (managed_dir / "managed.txt").write_text("managed", encoding="utf-8")
        original_dir = managed_dir.with_name("default-original")
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        outside_marker = outside_dir / "keep.txt"
        outside_marker.write_text("keep", encoding="utf-8")
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(manager, "Sonarr", "remove")
        public_target = next(
            target
            for target in preview["file_targets"]
            if target["source"] == "config_dir"
        )
        self.assertNotIn("device", public_target)
        self.assertNotIn("inode", public_target)
        self.assertNotIn("parent_device", public_target)
        self.assertNotIn("parent_inode", public_target)
        self.assertNotIn("mount_id", public_target)

        def replace_managed_dir_with_symlink():
            managed_dir.rename(original_dir)
            managed_dir.symlink_to(outside_dir, target_is_directory=True)

        with self.assertRaises(ServiceResetError):
            execute_service_reset(
                manager,
                FakeProcessHandler(),
                "Sonarr",
                "remove",
                "Sonarr",
                preview_token=preview["preview_token"],
                before_stop=replace_managed_dir_with_symlink,
            )

        self.assertEqual(outside_marker.read_text(encoding="utf-8"), "keep")
        self.assertEqual(
            (original_dir / "managed.txt").read_text(encoding="utf-8"), "managed"
        )

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_remove_fails_closed_if_managed_config_dir_is_replaced(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        (managed_dir / "managed.txt").write_text("managed", encoding="utf-8")
        original_dir = managed_dir.with_name("default-original")
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(manager, "Sonarr", "remove")

        def replace_managed_dir():
            managed_dir.rename(original_dir)
            managed_dir.mkdir()
            (managed_dir / "keep.txt").write_text("keep", encoding="utf-8")

        with self.assertRaisesRegex(
            ServiceResetError, "changed after the removal preview"
        ):
            execute_service_reset(
                manager,
                FakeProcessHandler(),
                "Sonarr",
                "remove",
                "Sonarr",
                preview_token=preview["preview_token"],
                before_stop=replace_managed_dir,
            )

        self.assertEqual((managed_dir / "keep.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual(
            (original_dir / "managed.txt").read_text(encoding="utf-8"), "managed"
        )

    def test_remove_guard_refusal_keeps_files_config_and_schedules_unchanged(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        marker = managed_dir / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        manager = FakeConfigManager(self.root, defaults, defaults)
        original_config = copy.deepcopy(manager.config)
        stopped = []

        class GuardRefusingProcessHandler(FakeProcessHandler):
            @staticmethod
            def service_reset_guard(_process_name):
                raise ServiceLifecycleBusy(
                    "Stop the other DUMB-managed processes before removing this service."
                )

        handler = GuardRefusingProcessHandler()
        handler.stop_process = lambda process_name: stopped.append(process_name)
        before_stop_calls = []
        preview = build_service_reset_preview(manager, "Sonarr", "remove")

        with self.assertRaisesRegex(ServiceResetError, "Stop the other DUMB-managed"):
            execute_service_reset(
                manager,
                handler,
                "Sonarr",
                "remove",
                "Sonarr",
                preview_token=preview["preview_token"],
                before_stop=lambda: before_stop_calls.append("called"),
            )

        self.assertEqual([], stopped)
        self.assertEqual([], before_stop_calls)
        self.assertEqual(original_config, manager.config)
        self.assertEqual("keep", marker.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "uses Linux directory descriptors")
    def test_clear_directory_closes_parent_fd_if_target_open_fails(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _include_private_target_metadata=True,
        )
        target = next(
            target
            for target in preview["file_targets"]
            if target["source"] == "config_dir"
        )
        real_open = os.open
        real_close = os.close
        opened = set()
        closed = set()

        def tracking_open(path, flags, *args, **kwargs):
            if (
                path == os.path.basename(managed_dir)
                and kwargs.get("dir_fd") is not None
            ):
                raise OSError("simulated target open failure")
            descriptor = real_open(path, flags, *args, **kwargs)
            opened.add(descriptor)
            return descriptor

        def tracking_close(descriptor):
            closed.add(descriptor)
            real_close(descriptor)

        supported_dir_fd = set(os.supports_dir_fd) | {tracking_open}
        with mock.patch.object(service_reset_module.os, "open", tracking_open):
            with mock.patch.object(service_reset_module.os, "close", tracking_close):
                with mock.patch.object(
                    service_reset_module.os,
                    "supports_dir_fd",
                    supported_dir_fd,
                ):
                    with mock.patch.object(
                        service_reset_module,
                        "_supports_safe_directory_cleanup",
                        return_value=True,
                    ):
                        with self.assertRaisesRegex(
                            ServiceResetError, "changed or could not"
                        ):
                            service_reset_module._clear_directory(target)

        self.assertEqual(opened, closed)

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths and symlinks")
    def test_remove_unlinks_nested_symlinks_without_clearing_their_targets(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        outside_marker = outside_dir / "keep.txt"
        outside_marker.write_text("keep", encoding="utf-8")
        (managed_dir / "external").symlink_to(outside_dir, target_is_directory=True)
        manager = FakeConfigManager(self.root, defaults, defaults)

        _execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Sonarr",
            "remove",
            "Sonarr",
        )

        self.assertEqual(outside_marker.read_text(encoding="utf-8"), "keep")
        self.assertEqual(list(managed_dir.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "uses Linux directory descriptors")
    def test_remove_rejects_nested_mount_before_clearing_its_contents(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        nested_dir = managed_dir / "nested-mount"
        nested_dir.mkdir(parents=True)
        marker = nested_dir / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        directory_fd = os.open(
            managed_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        root_inode = os.fstat(directory_fd).st_ino
        root_mount_id = 321

        def fake_mount_id(open_fd):
            if os.fstat(open_fd).st_ino == root_inode:
                return root_mount_id
            return root_mount_id + 1

        try:
            with mock.patch.object(
                service_reset_module,
                "_mount_id_for_fd",
                side_effect=fake_mount_id,
            ):
                with self.assertRaisesRegex(ServiceResetError, "nested mountpoint"):
                    service_reset_module._clear_directory_contents(
                        directory_fd, root_mount_id
                    )
        finally:
            os.close(directory_fd)

        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_remove_preflights_file_mounts_before_unlinking_anything(self):
        managed_dir = self.root / "managed"
        managed_dir.mkdir()
        first = managed_dir / "first.txt"
        mounted = managed_dir / "mounted.txt"
        first.write_text("keep", encoding="utf-8")
        mounted.write_text("mounted", encoding="utf-8")
        root_fd = os.open(managed_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        mounted_inode = mounted.stat().st_ino

        def fake_mount_id(open_fd):
            return 322 if os.fstat(open_fd).st_ino == mounted_inode else 321

        try:
            with mock.patch.object(
                service_reset_module,
                "_mount_id_for_fd",
                side_effect=fake_mount_id,
            ):
                with self.assertRaisesRegex(ServiceResetError, "nested mountpoint"):
                    service_reset_module._clear_directory_contents(root_fd, 321)
        finally:
            os.close(root_fd)

        self.assertEqual("keep", first.read_text(encoding="utf-8"))
        self.assertEqual("mounted", mounted.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_remove_rejects_nested_file_mount_before_any_service_path_deletion(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        sibling = managed_dir / "ordinary.txt"
        mounted = managed_dir / "mounted.txt"
        sibling.write_text("keep", encoding="utf-8")
        mounted.write_text("mounted", encoding="utf-8")
        manager = FakeConfigManager(self.root, defaults, defaults)
        handler = FakeProcessHandler()
        original_mount_id = service_reset_module._mount_id_for_fd
        mounted_inode = mounted.stat().st_ino

        def separate_mount(open_fd):
            current_id = original_mount_id(open_fd)
            return (
                current_id + 1
                if os.fstat(open_fd).st_ino == mounted_inode
                else current_id
            )

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=separate_mount
        ):
            preview = build_service_reset_preview(manager, "Sonarr", "remove")
            with self.assertRaisesRegex(ServiceResetError, "nested mountpoint"):
                execute_service_reset(
                    manager,
                    handler,
                    "Sonarr",
                    "remove",
                    "Sonarr",
                    preview_token=preview["preview_token"],
                )

        self.assertEqual([], handler.stopped)
        self.assertEqual("keep", sibling.read_text(encoding="utf-8"))
        self.assertEqual("mounted", mounted.read_text(encoding="utf-8"))
        self.assertFalse((self.root / "service-reset-backups").exists())

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_remove_rejects_standalone_mount_before_deleting_sibling_file(self):
        defaults = self._arr_defaults()
        mounted = self.root / "mounted-config.xml"
        sibling = self.root / "ordinary-sonarr.log"
        mounted.write_text("mounted", encoding="utf-8")
        sibling.write_text("keep", encoding="utf-8")
        defaults["sonarr"]["instances"]["Default"].update(
            config_file=str(mounted), log_file=str(sibling)
        )
        manager = FakeConfigManager(self.root, defaults, defaults)
        handler = FakeProcessHandler()
        original_mount_id = service_reset_module._mount_id_for_fd
        mounted_inode = mounted.stat().st_ino

        def separate_mount(open_fd):
            current_id = original_mount_id(open_fd)
            return (
                current_id + 1
                if os.fstat(open_fd).st_ino == mounted_inode
                else current_id
            )

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=separate_mount
        ):
            preview = build_service_reset_preview(manager, "Sonarr", "remove")
            with self.assertRaisesRegex(ServiceResetError, "separate mountpoint"):
                execute_service_reset(
                    manager,
                    handler,
                    "Sonarr",
                    "remove",
                    "Sonarr",
                    preview_token=preview["preview_token"],
                )

        self.assertEqual([], handler.stopped)
        self.assertEqual("mounted", mounted.read_text(encoding="utf-8"))
        self.assertEqual("keep", sibling.read_text(encoding="utf-8"))
        self.assertFalse((self.root / "service-reset-backups").exists())

    def test_reset_rejects_a_preview_after_reference_warning_changes(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)
        handler = FakeProcessHandler()

        preview = build_service_reset_preview(manager, "Sonarr", "reset")
        manager.config["prowlarr"] = {
            "process_name": "Prowlarr",
            "core_service": "sonarr",
        }
        schedules_cancelled = []

        with self.assertRaisesRegex(ServiceResetError, "changed after preview"):
            execute_service_reset(
                manager,
                handler,
                "Sonarr",
                "reset",
                "Sonarr",
                preview_token=preview["preview_token"],
                before_stop=lambda: schedules_cancelled.append("Sonarr"),
            )

        self.assertEqual(schedules_cancelled, [])
        self.assertEqual(handler.stopped, [])
        self.assertEqual(
            manager.config["prowlarr"]["core_service"],
            "sonarr",
        )

    def test_reset_keeps_legacy_calls_without_preview_token_compatible(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)
        handler = FakeProcessHandler()

        result = execute_service_reset(
            manager,
            handler,
            "Sonarr",
            "reset",
            "Sonarr",
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(handler.stopped, ["Sonarr"])

    def test_configuration_reset_holds_start_admission_without_sibling_stop_check(self):
        defaults = self._arr_defaults()
        manager = FakeConfigManager(self.root, defaults, defaults)

        class GuardedResetHandler(FakeProcessHandler):
            def __init__(self):
                super().__init__()
                self.guard_options = None

            @contextlib.contextmanager
            def service_reset_guard(self, process_name, *, require_siblings_stopped):
                self.guard_options = (process_name, require_siblings_stopped)
                yield

        handler = GuardedResetHandler()
        result = _execute_service_reset(manager, handler, "Sonarr", "reset", "Sonarr")

        self.assertEqual("completed", result["status"])
        self.assertEqual(("Sonarr", False), handler.guard_options)
        self.assertEqual(["Sonarr"], handler.stopped)

    def test_detach_keeps_neutarr_files_and_distinguishes_the_provider(self):
        defaults = json.loads(Path("utils/dumb_config.json").read_text())
        instance = copy.deepcopy(defaults["neutarr"]["instances"]["Default"])
        name = "NeutArr InfiniDysk"
        data = self.root / "library.db"
        data.write_text("keep")
        instance.update(
            process_name=name,
            enabled=False,
            config_dir=str(self.root),
            core_service="infinidysk",
        )
        config = {
            "neutarr": {"instances": {"InfiniDysk": instance}},
            "infinidysk": {"process_name": "InfiniDysk"},
            "sonarr": {
                "instances": {
                    "InfiniDysk": {
                        "process_name": "Sonarr InfiniDysk",
                        "core_service": "infinidysk",
                    }
                }
            },
            "other": {"process_name": "Actual dependent", "core_service": "neutarr"},
        }
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, name, "detach")
        self.assertTrue(preview["can_detach"])
        self.assertIn("Actual dependent", str(preview["warnings"]))
        self.assertNotIn("Sonarr", str(preview["warnings"]))
        handler = FakeProcessHandler()
        with self.assertRaises(ServiceResetError):
            execute_service_reset(manager, handler, name, "detach", name)
        self.assertEqual(handler.stopped, [])
        with mock.patch.object(service_reset_module, "_delete_target") as delete:
            result = _execute_service_reset(manager, handler, name, "detach", name)
            delete.assert_not_called()
        self.assertEqual(result["file_targets"], [])
        self.assertEqual(data.read_text(), "keep")
        self.assertEqual(manager.config["sonarr"], config["sonarr"])
        self.assertEqual(list(manager.config["neutarr"]["instances"]), ["Default"])
        with self.assertRaises(ServiceResetError):
            build_service_reset_preview(manager, "NeutArr", "detach")

    def test_remove_unused_rclone_instance_without_quiescing_unrelated_services(self):
        defaults = json.loads(Path("utils/dumb_config.json").read_text())
        instance = copy.deepcopy(defaults["rclone"]["instances"]["RealDebrid"])
        name = "Rclone w/ InfiniDysk"
        instance.update(
            process_name=name,
            enabled=False,
            mount_name="infinidysk",
            log_file="/log/rclone_w_infinidysk.log",
            core_service="infinidysk",
        )
        manager = FakeConfigManager(
            self.root, defaults, {"rclone": {"instances": {"InfiniDysk": instance}}}
        )
        handler = FakeProcessHandler()

        @contextlib.contextmanager
        def guard(process_name, *, require_siblings_stopped=True):
            self.assertEqual(name, process_name)
            self.assertFalse(require_siblings_stopped)
            yield

        handler.service_reset_guard = guard
        with mock.patch.object(service_reset_module, "_delete_target") as delete:
            result = _execute_service_reset(manager, handler, name, "remove", name)
            delete.assert_not_called()
        self.assertEqual(result["file_targets"], [])
        self.assertEqual(handler.stopped, [name])
        self.assertEqual(list(manager.config["rclone"]["instances"]), ["RealDebrid"])
        self.assertFalse(manager.config["rclone"]["instances"]["RealDebrid"]["enabled"])

    def test_reset_custom_instance_keeps_files_and_identity_but_clears_secret(self):
        defaults = self._arr_defaults()
        movies_dir = self.root / "sonarr" / "movies"
        movies_dir.mkdir(parents=True)
        retained = movies_dir / "library.db"
        retained.write_text("keep")
        current = copy.deepcopy(defaults["sonarr"]["instances"]["Default"])
        current.update(
            {
                "enabled": True,
                "process_name": "Sonarr Movies",
                "port": 8990,
                "config_dir": str(movies_dir),
                "config_file": str(movies_dir / "config.xml"),
                "log_file": str(movies_dir / "logs" / "sonarr.txt"),
                "api_key": "secret",
            }
        )
        config = copy.deepcopy(defaults)
        config["sonarr"]["instances"] = {"Movies": current}
        manager = FakeConfigManager(self.root, defaults, config)

        _execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Sonarr Movies",
            "reset",
            "Sonarr Movies",
        )

        reset = manager.config["sonarr"]["instances"]["Movies"]
        self.assertFalse(reset["enabled"])
        self.assertEqual(reset["process_name"], "Sonarr Movies")
        self.assertEqual(reset["port"], 8990)
        self.assertEqual(reset["config_dir"], str(movies_dir))
        self.assertEqual(reset["api_key"], "")
        self.assertTrue(retained.exists())

    def test_remove_last_custom_instance_immediately_restores_disabled_default(self):
        defaults = self._arr_defaults()
        custom_dir = self.root / "sonarr" / "postgresql"
        custom_dir.mkdir(parents=True)
        current = copy.deepcopy(defaults["sonarr"]["instances"]["Default"])
        current.update(
            {
                "enabled": True,
                "process_name": "Sonarr PostgreSQL",
                "config_dir": str(custom_dir),
                "config_file": str(custom_dir / "config.xml"),
                "log_file": str(custom_dir / "logs" / "sonarr.txt"),
            }
        )
        config = copy.deepcopy(defaults)
        config["sonarr"]["instances"] = {"PostgreSQL": current}
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Sonarr PostgreSQL", "remove")
        self.assertEqual(preview["default_instance_after_removal"], "Default")

        _execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Sonarr PostgreSQL",
            "remove",
            "Sonarr PostgreSQL",
        )

        expected = copy.deepcopy(defaults["sonarr"]["instances"]["Default"])
        expected["enabled"] = False
        self.assertEqual(manager.config["sonarr"]["instances"], {"Default": expected})
        persisted = json.loads(Path(manager.file_path).read_text())
        self.assertEqual(persisted["sonarr"]["instances"], {"Default": expected})

    def test_shared_directory_is_retained(self):
        shared = self.root / "cli_debrid"
        data_shared = self.data_root / "cli_debrid"
        shared.mkdir()
        data_shared.mkdir()
        defaults = {
            "data_root": str(self.data_root),
            "cli_debrid": {
                "enabled": False,
                "process_name": "CLI Debrid",
                "config_dir": str(shared),
                "config_file": str(shared / "data" / "config.json"),
                "log_file": str(shared / "data" / "debrid.log"),
            },
            "cli_battery": {
                "enabled": False,
                "process_name": "CLI Battery",
                "config_dir": str(shared),
                "config_file": str(shared / "data" / "battery.json"),
                "log_file": str(shared / "data" / "battery.log"),
            },
        }
        config = copy.deepcopy(defaults)
        config["cli_debrid"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "CLI Debrid", "remove")

        directory_paths = {
            target["path"]
            for target in preview["file_targets"]
            if target["kind"] == "directory"
        }
        self.assertNotIn(str(shared), directory_paths)
        self.assertNotIn(str(data_shared), directory_paths)
        self.assertTrue(
            any("Retained shared path" in item for item in preview["warnings"])
        )

    def test_custom_directory_outside_managed_root_is_not_deleted(self):
        defaults = self._arr_defaults()
        unsafe = self.root / "unrelated"
        unsafe.mkdir()
        config = copy.deepcopy(defaults)
        config["sonarr"]["instances"]["Default"]["enabled"] = True
        config["sonarr"]["instances"]["Default"]["config_dir"] = str(unsafe)
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Sonarr", "remove")

        self.assertNotIn(
            str(unsafe), {target["path"] for target in preview["file_targets"]}
        )
        self.assertTrue(any("outside" in item for item in preview["warnings"]))

    def test_public_preview_hides_directory_identity_metadata(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        manager = FakeConfigManager(self.root, defaults, defaults)

        preview = build_service_reset_preview(manager, "Sonarr", "remove")
        target = next(
            target
            for target in preview["file_targets"]
            if target["source"] == "config_dir"
        )

        for field in ("device", "inode", "parent_device", "parent_inode", "mount_id"):
            self.assertNotIn(field, target)

    @unittest.skipIf(os.name == "nt", "uses Linux directory descriptors")
    def test_removal_fails_closed_when_managed_directory_becomes_symlink(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        (managed_dir / "managed.txt").write_text("managed", encoding="utf-8")
        original_dir = managed_dir.with_name("default-original")
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        outside_marker = outside_dir / "keep.txt"
        outside_marker.write_text("keep", encoding="utf-8")
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _include_private_target_metadata=True,
        )
        target = next(
            target
            for target in preview["file_targets"]
            if target["source"] == "config_dir"
        )

        managed_dir.rename(original_dir)
        managed_dir.symlink_to(outside_dir, target_is_directory=True)

        with self.assertRaises(ServiceResetError):
            service_reset_module._clear_directory(target)

        self.assertEqual("keep", outside_marker.read_text(encoding="utf-8"))
        self.assertEqual(
            "managed",
            (original_dir / "managed.txt").read_text(encoding="utf-8"),
        )

    @unittest.skipIf(os.name == "nt", "uses Linux directory descriptors")
    def test_removal_fails_closed_when_managed_directory_is_replaced(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        (managed_dir / "managed.txt").write_text("managed", encoding="utf-8")
        replaced_dir = managed_dir.with_name("default-replaced")
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _include_private_target_metadata=True,
        )
        target = next(
            target
            for target in preview["file_targets"]
            if target["source"] == "config_dir"
        )

        managed_dir.rename(replaced_dir)
        managed_dir.mkdir()
        marker = managed_dir / "keep.txt"
        marker.write_text("keep", encoding="utf-8")

        with self.assertRaises(ServiceResetError):
            service_reset_module._clear_directory(target)

        self.assertEqual("keep", marker.read_text(encoding="utf-8"))
        self.assertEqual(
            "managed",
            (replaced_dir / "managed.txt").read_text(encoding="utf-8"),
        )

    @unittest.skipIf(os.name == "nt", "uses Linux directory descriptors")
    def test_clear_directory_closes_parent_fd_if_target_open_fails(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _include_private_target_metadata=True,
        )
        target = next(
            target
            for target in preview["file_targets"]
            if target["source"] == "config_dir"
        )
        real_open = os.open
        real_close = os.close
        opened = set()
        closed = set()

        def tracking_open(path, flags, *args, **kwargs):
            if (
                path == os.path.basename(managed_dir)
                and kwargs.get("dir_fd") is not None
            ):
                raise OSError("simulated target open failure")
            descriptor = real_open(path, flags, *args, **kwargs)
            opened.add(descriptor)
            return descriptor

        def tracking_close(descriptor):
            closed.add(descriptor)
            real_close(descriptor)

        supports_dir_fd = set(os.supports_dir_fd)
        supports_dir_fd.add(tracking_open)
        with mock.patch.object(
            service_reset_module.os, "supports_dir_fd", supports_dir_fd
        ):
            with mock.patch.object(
                service_reset_module,
                "_supports_safe_directory_cleanup",
                return_value=True,
            ):
                with mock.patch.object(service_reset_module.os, "open", tracking_open):
                    with mock.patch.object(
                        service_reset_module.os, "close", tracking_close
                    ):
                        with self.assertRaisesRegex(
                            ServiceResetError, "changed or could not"
                        ):
                            service_reset_module._clear_directory(target)

        self.assertEqual(opened, closed)

    @unittest.skipIf(os.name == "nt", "uses Linux directory descriptors")
    def test_removal_rejects_nested_mount_before_clearing_its_contents(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        nested_dir = managed_dir / "nested-mount"
        nested_dir.mkdir(parents=True)
        marker = nested_dir / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        directory_fd = os.open(
            managed_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        root_inode = os.fstat(directory_fd).st_ino
        root_mount_id = 321

        def fake_mount_id(open_fd):
            if os.fstat(open_fd).st_ino == root_inode:
                return root_mount_id
            return root_mount_id + 1

        try:
            with mock.patch.object(
                service_reset_module,
                "_mount_id_for_fd",
                side_effect=fake_mount_id,
            ):
                with self.assertRaisesRegex(ServiceResetError, "nested mountpoint"):
                    service_reset_module._clear_directory_contents(
                        directory_fd, root_mount_id
                    )
        finally:
            os.close(directory_fd)

        self.assertEqual("keep", marker.read_text(encoding="utf-8"))

    def test_remove_guard_refusal_keeps_files_and_config_unchanged(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        marker = managed_dir / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        manager = FakeConfigManager(self.root, defaults, defaults)
        original_config = copy.deepcopy(manager.config)
        stopped = []

        class GuardRefusingProcessHandler(FakeProcessHandler):
            @staticmethod
            def service_reset_guard(_process_name):
                raise ServiceLifecycleBusy(
                    "Stop the other DUMB-managed processes before removing this service."
                )

        handler = GuardRefusingProcessHandler()
        handler.stop_process = lambda process_name: stopped.append(process_name)

        with self.assertRaisesRegex(ServiceResetError, "Stop the other DUMB-managed"):
            _execute_service_reset(manager, handler, "Sonarr", "remove", "Sonarr")

        self.assertEqual([], stopped)
        self.assertEqual(original_config, manager.config)
        self.assertEqual("keep", marker.read_text(encoding="utf-8"))
        self.assertFalse((self.root / "service-reset-backups").exists())

    def test_remove_unlinks_nested_symlinks_without_clearing_their_targets(self):
        defaults = self._arr_defaults()
        managed_dir = Path(defaults["sonarr"]["instances"]["Default"]["config_dir"])
        managed_dir.mkdir(parents=True)
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        outside_marker = outside_dir / "keep.txt"
        outside_marker.write_text("keep", encoding="utf-8")
        (managed_dir / "external").symlink_to(outside_dir, target_is_directory=True)
        manager = FakeConfigManager(self.root, defaults, defaults)

        _execute_service_reset(
            manager, FakeProcessHandler(), "Sonarr", "remove", "Sonarr"
        )

        self.assertEqual("keep", outside_marker.read_text(encoding="utf-8"))
        self.assertEqual([], list(managed_dir.iterdir()))

    def _audiobookshelf_defaults(self, *, recognized_runtime=True):
        persistent = self.data_root / "audiobookshelf"
        config_dir = persistent / "config"
        metadata_dir = persistent / "metadata"
        runtime_dir = self.root / "opt" / "audiobookshelf"
        for directory in (config_dir, metadata_dir, runtime_dir):
            directory.mkdir(parents=True)
        namespace = self.root / "audiobookshelf"
        namespace.symlink_to(persistent, target_is_directory=True)
        (config_dir / "absdatabase.sqlite").write_text("configuration")
        (metadata_dir / "cover.jpg").write_text("metadata")
        (persistent / "unrelated.txt").write_text("keep")
        (runtime_dir / "incomplete-build.txt").write_text("runtime")
        if recognized_runtime:
            marker = runtime_dir / ".dumb-audiobookshelf.json"
            marker.write_text(
                json.dumps(
                    {
                        "version": "2.37.1",
                        "release_tag": "v2.37.1",
                        "install_selector": "latest",
                        "commit_sha": "a" * 40,
                        "node_major": 24,
                    }
                )
            )
            marker.chmod(0o644)
        runtime_dir.chmod(0o755)
        log_file = self.root / "log" / "audiobookshelf.log"
        log_file.parent.mkdir()
        log_file.write_text("log")
        return {
            "data_root": str(self.data_root),
            "audiobookshelf": {
                "enabled": False,
                "process_name": "Audiobookshelf",
                "config_dir": str(namespace / "config"),
                "metadata_dir": str(namespace / "metadata"),
                "runtime_dir": str(runtime_dir),
                "log_file": str(log_file),
                "release_version_enabled": False,
                "release_version": "latest",
                "branch_enabled": False,
                "branch": "master",
                "commit_sha": "",
            },
        }

    def _navidrome_defaults(self, *, env=None):
        service_root = self.root / "navidrome"
        config_dir = service_root / "config"
        data_dir = config_dir / "data"
        music_folder = self.root / "music"
        for directory in (data_dir, music_folder):
            directory.mkdir(parents=True, exist_ok=True)
        return {
            "data_root": str(self.data_root),
            "navidrome": {
                "enabled": False,
                "process_name": "Navidrome",
                "runtime_dir": str(service_root / "runtime"),
                "config_dir": str(config_dir),
                "data_dir": str(data_dir),
                "music_folder": str(music_folder),
                "port": 4533,
                "env": env or {},
            },
        }

    @staticmethod
    def _write_navidrome_private_key(config_dir):
        key_path = Path(config_dir) / ".dumb-secrets" / "PasswordEncryptionKey"
        key_path.parent.mkdir(parents=True)
        key_path.write_text("private-test-key\n", encoding="utf-8")
        return key_path

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_remove_deletes_external_database_and_sidecars_from_preview(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        for path in (
            Path(f"{database_path}-wal"),
            Path(f"{database_path}-shm"),
            Path(f"{database_path}-journal"),
            database_path,
        ):
            path.write_bytes(b"navidrome data")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        service = config["navidrome"]
        service["enabled"] = True
        service["config_dir"] = str(Path(service["config_dir"]))
        key_path = self._write_navidrome_private_key(service["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Navidrome", "remove")
        planned = {target["path"] for target in preview["file_targets"]}
        self.assertTrue(
            {
                str(database_path),
                f"{database_path}-wal",
                f"{database_path}-shm",
                f"{database_path}-journal",
            }.issubset(planned)
        )
        database_target = next(
            target
            for target in preview["file_targets"]
            if target["path"] == str(database_path)
        )
        self.assertNotIn("managed_root", database_target)
        self.assertNotIn("device", database_target)
        self.assertNotIn("inode", database_target)
        paths = [target["path"] for target in preview["file_targets"]]
        self.assertLess(
            paths.index(str(database_path)), paths.index(f"{database_path}-wal")
        )
        self.assertLess(
            paths.index(str(database_path)), paths.index(f"{database_path}-journal")
        )
        self.assertLess(
            paths.index(str(database_path)), paths.index(service["config_dir"])
        )

        result = execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Navidrome",
            "remove",
            "Navidrome",
            preview_token=preview["preview_token"],
        )
        returned_database_target = next(
            target
            for target in result["file_targets"]
            if target["path"] == str(database_path)
        )
        self.assertNotIn("managed_root", returned_database_target)
        self.assertNotIn("device", returned_database_target)
        self.assertNotIn("inode", returned_database_target)

        self.assertFalse(database_path.exists())
        self.assertFalse(Path(f"{database_path}-wal").exists())
        self.assertFalse(Path(f"{database_path}-shm").exists())
        self.assertFalse(Path(f"{database_path}-journal").exists())
        self.assertFalse(key_path.exists())

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_unlink_failure_keeps_database_and_all_recovery_journals(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        paths = [
            database_path,
            Path(f"{database_path}-wal"),
            Path(f"{database_path}-shm"),
            Path(f"{database_path}-journal"),
        ]
        for path in paths:
            path.write_bytes(path.name.encode("utf-8"))
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        key_path = self._write_navidrome_private_key(config["navidrome"]["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "Navidrome", "remove")
        original_unlink = service_reset_module._unlink_navidrome_database_file

        def fail_database_unlink(parent_fd, filename):
            if filename == database_path.name:
                raise PermissionError("database is busy")
            return original_unlink(parent_fd, filename)

        with mock.patch.object(
            service_reset_module,
            "_unlink_navidrome_database_file",
            side_effect=fail_database_unlink,
        ):
            with self.assertRaisesRegex(
                ServiceResetError, "could not be safely removed"
            ):
                execute_service_reset(
                    manager,
                    FakeProcessHandler(),
                    "Navidrome",
                    "remove",
                    "Navidrome",
                    preview_token=preview["preview_token"],
                )

        for path in paths:
            self.assertEqual(path.name.encode("utf-8"), path.read_bytes())
        self.assertTrue(key_path.exists())
        self.assertTrue(manager.config["navidrome"]["enabled"])

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_partial_cleanup_restores_database_and_sidecars_after_each_failure(
        self,
    ):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        shm_path = Path(f"{database_path}-shm")
        wal_path = Path(f"{database_path}-wal")
        journal_path = Path(f"{database_path}-journal")
        paths = (database_path, wal_path, shm_path, journal_path)
        original_contents = {}
        for path in paths:
            path.write_bytes(path.name.encode("utf-8"))
            original_contents[path] = path.read_bytes()
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        key_path = self._write_navidrome_private_key(config["navidrome"]["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)
        original_unlink = service_reset_module._unlink_navidrome_database_file

        for failed_path in paths:
            with self.subTest(failed_path=failed_path.name):
                preview = build_service_reset_preview(manager, "Navidrome", "remove")

                def fail_one_unlink(parent_fd, filename):
                    if filename == failed_path.name:
                        raise PermissionError(f"{filename} is busy")
                    return original_unlink(parent_fd, filename)

                with mock.patch.object(
                    service_reset_module,
                    "_unlink_navidrome_database_file",
                    side_effect=fail_one_unlink,
                ):
                    with self.assertRaisesRegex(
                        ServiceResetError, "could not be safely removed"
                    ):
                        execute_service_reset(
                            manager,
                            FakeProcessHandler(),
                            "Navidrome",
                            "remove",
                            "Navidrome",
                            preview_token=preview["preview_token"],
                        )

                for path, contents in original_contents.items():
                    self.assertEqual(contents, path.read_bytes())
                self.assertTrue(key_path.exists())
                self.assertTrue(manager.config["navidrome"]["enabled"])
                self.assertEqual(
                    [],
                    list(
                        (
                            self.root
                            / service_reset_module._NAVIDROME_RECOVERY_DIRECTORY
                        ).glob("*")
                    ),
                )

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_partial_recovery_copy_cleanup_does_not_restore_incomplete_set(
        self,
    ):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        paths = [
            database_path,
            Path(f"{database_path}-wal"),
            Path(f"{database_path}-shm"),
            Path(f"{database_path}-journal"),
        ]
        for path in paths:
            path.write_bytes(path.name.encode("utf-8"))
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "Navidrome", "remove")
        original_cleanup = service_reset_module._cleanup_navidrome_recovery_journal
        partial_snapshot_dirs = []

        def fail_after_removing_one_snapshot_member(root_fd, journal_name, journal_fd):
            snapshot_dir = (
                self.root
                / service_reset_module._NAVIDROME_RECOVERY_DIRECTORY
                / journal_name
            )
            members = sorted(
                name for name in os.listdir(journal_fd) if name.startswith("database-")
            )
            if members:
                self.assertGreater(len(members), 1)
                os.unlink(members[0], dir_fd=journal_fd)
                partial_snapshot_dirs.append(snapshot_dir)
                raise OSError("simulated partial recovery-copy cleanup")
            return original_cleanup(root_fd, journal_name, journal_fd)

        with mock.patch.object(
            service_reset_module,
            "_cleanup_navidrome_recovery_journal",
            side_effect=fail_after_removing_one_snapshot_member,
        ):
            result = execute_service_reset(
                manager,
                FakeProcessHandler(),
                "Navidrome",
                "remove",
                "Navidrome",
                preview_token=preview["preview_token"],
            )

        self.assertEqual("completed", result["status"])
        self.assertEqual(1, len(result["cleanup_warnings"]))
        self.assertIn(
            "could not be committed or cleaned", result["cleanup_warnings"][0]
        )
        self.assertTrue(partial_snapshot_dirs)
        self.assertFalse(any(path.exists() for path in paths))
        self.assertFalse(manager.config["navidrome"]["enabled"])
        self.assertTrue(partial_snapshot_dirs[0].exists())

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_snapshot_is_retained_until_later_reset_steps_commit(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        paths = [
            database_path,
            Path(f"{database_path}-wal"),
            Path(f"{database_path}-shm"),
            Path(f"{database_path}-journal"),
        ]
        original_contents = {}
        for path in paths:
            path.write_bytes(path.name.encode("utf-8"))
            original_contents[path] = path.read_bytes()
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        key_path = self._write_navidrome_private_key(config["navidrome"]["config_dir"])
        original_key = key_path.read_bytes()
        manager = FakeConfigManager(self.root, defaults, config)
        original_delete_target = service_reset_module._delete_target
        original_validate = service_reset_module._validate_navidrome_database_target_set

        for failure_stage in ("later_target", "final_validation", "config_persist"):
            with self.subTest(failure_stage=failure_stage):
                preview = build_service_reset_preview(manager, "Navidrome", "remove")
                patches = []
                if failure_stage == "later_target":

                    def fail_later_target(target, *, dry_run=False):
                        if not dry_run and not str(target.get("source", "")).startswith(
                            "navidrome_database"
                        ):
                            raise ServiceResetError(
                                "simulated later file-target failure"
                            )
                        return original_delete_target(target, dry_run=dry_run)

                    patches.append(
                        mock.patch.object(
                            service_reset_module,
                            "_delete_target",
                            side_effect=fail_later_target,
                        )
                    )
                elif failure_stage == "final_validation":

                    def fail_final_validation(preview, *, after_cleanup=False):
                        if after_cleanup:
                            raise ServiceResetError(
                                "simulated final Navidrome database validation failure"
                            )
                        return original_validate(preview, after_cleanup=after_cleanup)

                    patches.append(
                        mock.patch.object(
                            service_reset_module,
                            "_validate_navidrome_database_target_set",
                            side_effect=fail_final_validation,
                        )
                    )
                else:
                    patches.append(
                        mock.patch.object(
                            service_reset_module,
                            "_apply_config_reset",
                            side_effect=ServiceResetError(
                                "simulated configuration persistence failure"
                            ),
                        )
                    )

                with contextlib.ExitStack() as stack:
                    for patcher in patches:
                        stack.enter_context(patcher)
                    with self.assertRaises(ServiceResetError):
                        execute_service_reset(
                            manager,
                            FakeProcessHandler(),
                            "Navidrome",
                            "remove",
                            "Navidrome",
                            preview_token=preview["preview_token"],
                        )

                for path, contents in original_contents.items():
                    self.assertEqual(contents, path.read_bytes())
                self.assertEqual(key_path.read_bytes(), original_key)
                self.assertTrue(manager.config["navidrome"]["enabled"])
                self.assertEqual(
                    [],
                    list(database_path.parent.glob(".dumb-navidrome-reset-*")),
                )

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_remove_uses_database_path_captured_before_config_cleanup(self):
        defaults = self._navidrome_defaults()
        config_dir = self.data_root
        data_dir = config_dir / "navidrome"
        database_path = data_dir / "navidrome.db"
        service = defaults["navidrome"]
        service.update(config_dir=str(config_dir), data_dir=str(data_dir))
        config_file = config_dir / "custom.toml"
        config_file.write_text("# Use the default ND_DATAFOLDER database path.\n")
        database_path.parent.mkdir(parents=True, exist_ok=True)
        database_path.write_bytes(b"navidrome data")

        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        config["navidrome"]["env"] = {"ND_CONFIGFILE": "custom.toml"}
        key_path = self._write_navidrome_private_key(config_dir)
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        result = execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Navidrome",
            "remove",
            "Navidrome",
            preview_token=preview["preview_token"],
        )

        self.assertEqual("completed", result["status"])
        self.assertFalse(database_path.exists())
        self.assertFalse(config_file.exists())
        self.assertFalse(key_path.exists())
        self.assertFalse(manager.config["navidrome"]["enabled"])

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_remove_aborts_when_sqlite_sidecar_appears_after_stop(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        database_path.write_bytes(b"navidrome data")
        wal_path = Path(f"{database_path}-wal")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        service = config["navidrome"]
        service["enabled"] = True
        key_path = self._write_navidrome_private_key(service["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        class CreateWalOnStop(FakeProcessHandler):
            def stop_process(self, process_name):
                result = super().stop_process(process_name)
                wal_path.write_bytes(b"late SQLite WAL")
                return result

        handler = CreateWalOnStop()
        with self.assertRaisesRegex(
            ServiceResetError, "appeared after the removal preview"
        ):
            execute_service_reset(
                manager,
                handler,
                "Navidrome",
                "remove",
                "Navidrome",
                preview_token=preview["preview_token"],
            )

        self.assertEqual(handler.stopped, ["Navidrome"])
        self.assertEqual(database_path.read_bytes(), b"navidrome data")
        self.assertEqual(wal_path.read_bytes(), b"late SQLite WAL")
        self.assertTrue(key_path.exists())
        self.assertFalse((self.root / "service-reset-backups").exists())

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_navidrome_config_mount_is_not_accepted_as_database_coverage(self):
        defaults = self._navidrome_defaults()
        config = copy.deepcopy(defaults)
        service = config["navidrome"]
        service["enabled"] = True
        config_dir = Path(service["config_dir"])
        database_path = config_dir / "navidrome.db"
        database_path.write_bytes(b"database")
        service["env"] = {"ND_DBPATH": str(database_path)}
        key_path = self._write_navidrome_private_key(service["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)
        config_inode = config_dir.stat().st_ino

        def fake_mount_id(open_fd):
            return 902 if os.fstat(open_fd).st_ino == config_inode else 901

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=fake_mount_id
        ):
            preview = build_service_reset_preview(manager, "Navidrome", "remove")

        targets = {target["path"] for target in preview["file_targets"]}
        self.assertNotIn(service["config_dir"], targets)
        self.assertNotIn(str(database_path), targets)
        self.assertTrue(
            any(
                "outside DUMB-managed Navidrome storage" in item
                for item in preview["warnings"]
            )
        )
        self.assertTrue(key_path.exists())

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_navidrome_preview_retains_database_on_a_separate_mount(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        database_path.write_bytes(b"database")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)
        original_mount_id = service_reset_module._mount_id_for_fd
        file_inode = database_path.stat().st_ino

        def separate_mount(open_fd):
            current_id = original_mount_id(open_fd)
            return (
                current_id + 1 if os.fstat(open_fd).st_ino == file_inode else current_id
            )

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=separate_mount
        ):
            preview = build_service_reset_preview(manager, "Navidrome", "remove")

        self.assertNotIn(
            str(database_path), {target["path"] for target in preview["file_targets"]}
        )
        self.assertTrue(
            any(
                "mounted separately from its parent" in warning
                for warning in preview["warnings"]
            )
        )

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_navidrome_mountpoint_blocks_removal_before_database_sidecar(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        database_path.write_bytes(b"database")
        wal_path = Path(f"{database_path}-wal")
        wal_path.write_bytes(b"sidecar")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        key_path = self._write_navidrome_private_key(config["navidrome"]["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)
        handler = FakeProcessHandler()
        original_mount_id = service_reset_module._mount_id_for_fd
        database_inode = database_path.stat().st_ino

        def separate_mount(open_fd):
            current_id = original_mount_id(open_fd)
            return (
                current_id + 1
                if os.fstat(open_fd).st_ino == database_inode
                else current_id
            )

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=separate_mount
        ):
            preview = build_service_reset_preview(manager, "Navidrome", "remove")
            with self.assertRaisesRegex(ServiceResetError, "separate mountpoint"):
                execute_service_reset(
                    manager,
                    handler,
                    "Navidrome",
                    "remove",
                    "Navidrome",
                    preview_token=preview["preview_token"],
                )

        self.assertEqual([], handler.stopped)
        self.assertEqual(b"database", database_path.read_bytes())
        self.assertEqual(b"sidecar", wal_path.read_bytes())
        self.assertTrue(key_path.exists())
        self.assertFalse((self.root / "service-reset-backups").exists())

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_remove_rejects_file_that_becomes_a_separate_mount(self):
        defaults = self._arr_defaults()
        file_path = self.root / "sonarr.log"
        file_path.write_text("keep", encoding="utf-8")
        defaults["sonarr"]["instances"]["Default"]["log_file"] = str(file_path)
        config = copy.deepcopy(defaults)
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(
            manager,
            "Sonarr",
            "remove",
            _include_private_target_metadata=True,
        )
        target = next(
            item for item in preview["file_targets"] if item["path"] == str(file_path)
        )
        original_mount_id = service_reset_module._mount_id_for_fd
        file_inode = file_path.stat().st_ino

        def newly_mounted(open_fd):
            current_id = original_mount_id(open_fd)
            return (
                current_id + 1 if os.fstat(open_fd).st_ino == file_inode else current_id
            )

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=newly_mounted
        ):
            with self.assertRaisesRegex(ServiceResetError, "separate mountpoint"):
                service_reset_module._delete_target(target)

        self.assertEqual("keep", file_path.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "uses Linux file descriptor mount identities")
    def test_navidrome_database_unlink_rejects_separate_mount(self):
        database_path = self.data_root / "navidrome" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        database_path.write_bytes(b"database")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(
            manager,
            "Navidrome",
            "remove",
            _include_private_target_metadata=True,
        )
        target = next(
            item
            for item in preview["file_targets"]
            if item["path"] == str(database_path)
        )
        original_mount_id = service_reset_module._mount_id_for_fd
        file_inode = database_path.stat().st_ino

        def newly_mounted(open_fd):
            current_id = original_mount_id(open_fd)
            return (
                current_id + 1 if os.fstat(open_fd).st_ino == file_inode else current_id
            )

        with mock.patch.object(
            service_reset_module, "_mount_id_for_fd", side_effect=newly_mounted
        ):
            with self.assertRaisesRegex(
                ServiceResetError, "changed after the removal preview"
            ):
                service_reset_module._delete_target(target)

        self.assertEqual(b"database", database_path.read_bytes())

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths and symlinks")
    def test_navidrome_remove_fails_closed_if_managed_root_becomes_symlink(self):
        managed_root = self.data_root / "navidrome"
        database_path = managed_root / "navidrome.db"
        managed_root.mkdir(parents=True)
        database_path.write_text("managed", encoding="utf-8")
        outside_root = self.root / "outside"
        outside_root.mkdir()
        outside_database = outside_root / database_path.name
        outside_database.write_text("keep", encoding="utf-8")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        def replace_managed_root_with_symlink():
            managed_root.rename(self.data_root / "navidrome-original")
            managed_root.symlink_to(outside_root, target_is_directory=True)

        with self.assertRaises(ServiceResetError):
            execute_service_reset(
                manager,
                FakeProcessHandler(),
                "Navidrome",
                "remove",
                "Navidrome",
                preview_token=preview["preview_token"],
                before_stop=replace_managed_root_with_symlink,
            )

        self.assertEqual(outside_database.read_text(encoding="utf-8"), "keep")

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_remove_fails_closed_if_database_changes_after_preview(self):
        managed_root = self.data_root / "navidrome"
        database_path = managed_root / "navidrome.db"
        managed_root.mkdir(parents=True)
        database_path.write_text("original", encoding="utf-8")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)
        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        def replace_database():
            database_path.rename(managed_root / "previewed.db")
            database_path.write_text("replacement", encoding="utf-8")

        with self.assertRaisesRegex(
            ServiceResetError, "changed after the removal preview"
        ):
            execute_service_reset(
                manager,
                FakeProcessHandler(),
                "Navidrome",
                "remove",
                "Navidrome",
                preview_token=preview["preview_token"],
                before_stop=replace_database,
            )

        self.assertEqual(database_path.read_text(encoding="utf-8"), "replacement")

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_navidrome_remove_retains_database_outside_dumb_managed_root(self):
        database_path = self.root / "external" / "navidrome.db"
        database_path.parent.mkdir()
        database_path.write_text("keep", encoding="utf-8")
        defaults = self._navidrome_defaults(env={"ND_DBPATH": str(database_path)})
        config = copy.deepcopy(defaults)
        service = config["navidrome"]
        service["enabled"] = True
        key_path = self._write_navidrome_private_key(service["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        self.assertNotIn(
            str(database_path),
            {target["path"] for target in preview["file_targets"]},
        )
        self.assertTrue(
            any(
                "outside DUMB-managed Navidrome storage" in item
                for item in preview["warnings"]
            )
        )

        execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Navidrome",
            "remove",
            "Navidrome",
            preview_token=preview["preview_token"],
        )

        self.assertTrue(database_path.exists())
        self.assertTrue(key_path.exists())

    @unittest.skipIf(os.name == "nt", "uses POSIX service paths")
    def test_other_service_reset_retains_custom_navidrome_database(self):
        defaults = self._arr_defaults()
        defaults["navidrome"] = self._navidrome_defaults()["navidrome"]
        config = copy.deepcopy(defaults)
        database_path = self.data_root / "sonarr" / "default" / "navidrome.db"
        database_path.parent.mkdir(parents=True)
        database_path.write_text("keep", encoding="utf-8")
        config["navidrome"]["env"] = {"ND_DBPATH": str(database_path)}
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Sonarr", "remove")

        self.assertNotIn(
            str(database_path.parent),
            {target["path"] for target in preview["file_targets"]},
        )
        self.assertTrue(any("Navidrome" in item for item in preview["warnings"]))

        execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Sonarr",
            "remove",
            "Sonarr",
            preview_token=preview["preview_token"],
        )

        self.assertTrue(database_path.exists())

    @unittest.skipIf(os.name == "nt", "uses POSIX system paths")
    def test_navidrome_remove_never_targets_system_database_paths(self):
        defaults = self._navidrome_defaults(env={"ND_DBPATH": "/etc/passwd"})
        config = copy.deepcopy(defaults)
        config["navidrome"]["enabled"] = True
        key_path = self._write_navidrome_private_key(config["navidrome"]["config_dir"])
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        self.assertNotIn(
            "/etc/passwd", {target["path"] for target in preview["file_targets"]}
        )
        self.assertTrue(
            any(
                "protected system or shared storage" in item
                for item in preview["warnings"]
            )
        )
        execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Navidrome",
            "remove",
            "Navidrome",
            preview_token=preview["preview_token"],
        )
        self.assertTrue(key_path.exists())

    @unittest.skipIf(
        os.name == "nt", "symlink creation may require Windows developer mode"
    )
    def test_navidrome_remove_retains_key_when_custom_database_is_a_symlink(self):
        defaults = self._navidrome_defaults()
        config = copy.deepcopy(defaults)
        service = config["navidrome"]
        service["enabled"] = True
        key_path = self._write_navidrome_private_key(service["config_dir"])
        external = self.root / "external"
        external.mkdir()
        database_path = external / "navidrome.db"
        database_path.write_text("keep", encoding="utf-8")
        link_path = self.root / "navidrome-link.db"
        link_path.symlink_to(database_path)
        service["env"] = {"ND_DBPATH": str(link_path)}
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        self.assertNotIn(
            service["config_dir"],
            {target["path"] for target in preview["file_targets"]},
        )
        self.assertTrue(any("symbolic link" in item for item in preview["warnings"]))

        execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Navidrome",
            "remove",
            "Navidrome",
            preview_token=preview["preview_token"],
        )

        self.assertTrue(key_path.exists())
        self.assertTrue(database_path.exists())

    def test_navidrome_remove_retains_key_when_custom_database_path_is_unreadable(self):
        defaults = self._navidrome_defaults()
        config = copy.deepcopy(defaults)
        service = config["navidrome"]
        service["enabled"] = True
        key_path = self._write_navidrome_private_key(service["config_dir"])
        config_file = Path(service["config_dir"]) / "broken.toml"
        config_file.write_text("DbPath = [\n", encoding="utf-8")
        service["env"] = {"ND_CONFIGFILE": str(config_file)}
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Navidrome", "remove")

        self.assertNotIn(
            service["config_dir"],
            {target["path"] for target in preview["file_targets"]},
        )
        self.assertTrue(
            any("could not be resolved" in item for item in preview["warnings"])
        )

        execute_service_reset(
            manager,
            FakeProcessHandler(),
            "Navidrome",
            "remove",
            "Navidrome",
            preview_token=preview["preview_token"],
        )

        self.assertTrue(key_path.exists())
        self.assertTrue(config_file.exists())

    def test_audiobookshelf_remove_clears_only_owned_leaves_and_runtime(self):
        defaults = self._audiobookshelf_defaults()
        config = copy.deepcopy(defaults)
        config["audiobookshelf"]["enabled"] = True
        media = self.root / "audiobooks"
        media.mkdir()
        (media / "book.mp3").write_text("keep")
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Audiobookshelf", "remove")
        directories = {
            target["resolved_path"]
            for target in preview["file_targets"]
            if target["kind"] == "directory"
        }
        service = defaults["audiobookshelf"]
        expected = {
            os.path.realpath(service[field])
            for field in ("config_dir", "metadata_dir", "runtime_dir")
        }
        self.assertEqual(directories, expected)
        self.assertNotIn(str(self.data_root / "audiobookshelf"), directories)

        result = _execute_service_reset(
            manager, FakeProcessHandler(), "Audiobookshelf", "remove", "Audiobookshelf"
        )

        for directory in expected:
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertTrue((self.data_root / "audiobookshelf" / "unrelated.txt").exists())
        self.assertTrue((media / "book.mp3").exists())
        self.assertFalse(Path(service["log_file"]).exists())
        self.assertEqual(manager.config["audiobookshelf"], service)
        self.assertTrue(Path(result["config_backup_path"]).exists())

    def test_audiobookshelf_reset_keeps_all_files_and_resets_source_settings(self):
        defaults = self._audiobookshelf_defaults()
        config = copy.deepcopy(defaults)
        config["audiobookshelf"].update(
            enabled=True, branch_enabled=True, branch="development", commit_sha="b" * 40
        )
        manager = FakeConfigManager(self.root, defaults, config)

        result = execute_service_reset(
            manager, FakeProcessHandler(), "Audiobookshelf", "reset", "Audiobookshelf"
        )

        self.assertEqual(result["file_targets"], [])
        self.assertEqual(manager.config["audiobookshelf"], defaults["audiobookshelf"])
        self.assertTrue(
            Path(
                defaults["audiobookshelf"]["config_dir"], "absdatabase.sqlite"
            ).exists()
        )
        self.assertTrue(
            Path(defaults["audiobookshelf"]["metadata_dir"], "cover.jpg").exists()
        )
        self.assertTrue(
            Path(
                defaults["audiobookshelf"]["runtime_dir"], "incomplete-build.txt"
            ).exists()
        )

    def test_audiobookshelf_custom_directories_are_retained(self):
        defaults = self._audiobookshelf_defaults()
        config = copy.deepcopy(defaults)
        custom_paths = set()
        for field in ("config_dir", "metadata_dir", "runtime_dir"):
            custom = self.root / "custom" / field
            custom.mkdir(parents=True)
            (custom / "keep.txt").write_text("keep")
            config["audiobookshelf"][field] = str(custom)
            custom_paths.add(str(custom))
        manager = FakeConfigManager(self.root, defaults, config)

        result = _execute_service_reset(
            manager, FakeProcessHandler(), "Audiobookshelf", "remove", "Audiobookshelf"
        )

        planned = {target["path"] for target in result["file_targets"]}
        self.assertFalse(custom_paths & planned)
        for custom in custom_paths:
            self.assertTrue(Path(custom, "keep.txt").exists())
            self.assertTrue(
                any(
                    custom in warning and "outside" in warning
                    for warning in result["warnings"]
                )
            )

    def test_audiobookshelf_unrecognized_runtime_is_retained(self):
        defaults = self._audiobookshelf_defaults(recognized_runtime=False)
        manager = FakeConfigManager(self.root, defaults, defaults)

        result = _execute_service_reset(
            manager, FakeProcessHandler(), "Audiobookshelf", "remove", "Audiobookshelf"
        )

        runtime = defaults["audiobookshelf"]["runtime_dir"]
        self.assertNotIn(runtime, {target["path"] for target in result["file_targets"]})
        self.assertTrue(Path(runtime, "incomplete-build.txt").exists())
        self.assertTrue(
            any("recognized controller-owned" in item for item in result["warnings"])
        )

    def test_audiobookshelf_namespace_parent_is_never_a_cleanup_target(self):
        defaults = self._audiobookshelf_defaults()
        config = copy.deepcopy(defaults)
        parent = self.data_root / "audiobookshelf"
        config["audiobookshelf"]["metadata_dir"] = str(parent)
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Audiobookshelf", "remove")

        self.assertNotIn(
            str(parent), {target["resolved_path"] for target in preview["file_targets"]}
        )
        self.assertTrue(
            any(
                str(parent) in item and "outside" in item
                for item in preview["warnings"]
            )
        )

    def test_audiobookshelf_aliases_into_unrelated_paths_are_retained(self):
        defaults = self._audiobookshelf_defaults()
        service = defaults["audiobookshelf"]
        external = self.root / "unrelated"
        external.mkdir()
        (external / "keep.txt").write_text("keep")
        runtime = Path(service["runtime_dir"])
        for child in runtime.iterdir():
            child.unlink()
        runtime.rmdir()
        runtime.symlink_to(external, target_is_directory=True)
        config_dir = Path(service["config_dir"])
        for child in config_dir.iterdir():
            child.unlink()
        config_dir.rmdir()
        config_dir.symlink_to(external, target_is_directory=True)
        manager = FakeConfigManager(self.root, defaults, defaults)

        result = _execute_service_reset(
            manager, FakeProcessHandler(), "Audiobookshelf", "remove", "Audiobookshelf"
        )

        self.assertTrue((external / "keep.txt").exists())
        planned = {target["path"] for target in result["file_targets"]}
        self.assertNotIn(service["runtime_dir"], planned)
        self.assertNotIn(service["config_dir"], planned)

    def test_audiobookshelf_shared_ancestor_and_descendant_roots_are_retained(self):
        defaults = self._audiobookshelf_defaults()
        metadata = Path(defaults["audiobookshelf"]["metadata_dir"]).resolve()
        for other_path in (metadata, metadata.parent, metadata / "another-service"):
            with self.subTest(other_path=other_path):
                config = copy.deepcopy(defaults)
                config["other"] = {
                    "process_name": "Other Service",
                    "config_dir": str(other_path),
                }
                manager = FakeConfigManager(self.root, defaults, config)
                preview = build_service_reset_preview(
                    manager, "Audiobookshelf", "remove"
                )
                self.assertNotIn(
                    str(metadata),
                    {target["resolved_path"] for target in preview["file_targets"]},
                )
                self.assertTrue(
                    any("Other Service" in item for item in preview["warnings"])
                )

    def test_audiobookshelf_respects_other_service_extra_directory_ownership(self):
        defaults = self._audiobookshelf_defaults()
        service = defaults["audiobookshelf"]
        config = copy.deepcopy(defaults)
        config["other"] = {
            "process_name": "Other Service",
            "config_dir": str(self.root / "other"),
            "runtime_dir": service["runtime_dir"],
            "metadata_dir": service["metadata_dir"],
        }
        manager = FakeConfigManager(self.root, defaults, config)

        preview = build_service_reset_preview(manager, "Audiobookshelf", "remove")

        planned = {target["path"] for target in preview["file_targets"]}
        self.assertNotIn(service["runtime_dir"], planned)
        self.assertNotIn(service["metadata_dir"], planned)

    def test_other_service_cannot_remove_audiobookshelf_runtime_ancestor(self):
        defaults = self._audiobookshelf_defaults()
        other = {
            "enabled": False,
            "process_name": "Other Service",
            "config_dir": str(self.root / "opt"),
        }
        defaults["other"] = other
        manager = FakeConfigManager(self.root, defaults, defaults)

        preview = build_service_reset_preview(manager, "Other Service", "remove")

        self.assertNotIn(
            other["config_dir"], {target["path"] for target in preview["file_targets"]}
        )
        self.assertTrue(any("Audiobookshelf" in item for item in preview["warnings"]))

    def test_remove_aborts_before_backup_or_deletion_when_process_stays_alive(self):
        defaults = self._arr_defaults()
        config_dir = self.root / "sonarr" / "default"
        config_dir.mkdir(parents=True)
        retained = config_dir / "library.db"
        retained.write_text("keep")
        config = copy.deepcopy(defaults)
        config["sonarr"]["instances"]["Default"]["enabled"] = True
        manager = FakeConfigManager(self.root, defaults, config)
        handler = FailedStopProcessHandler("Sonarr")

        with mock.patch("utils.service_reset.os.getpgid", return_value=4242):
            with self.assertRaises(ServiceResetError):
                _execute_service_reset(manager, handler, "Sonarr", "remove", "Sonarr")

        self.assertTrue(retained.exists())
        self.assertTrue(manager.config["sonarr"]["instances"]["Default"]["enabled"])
        self.assertFalse((self.root / "service-reset-backups").exists())

    def test_explicit_stop_refusal_aborts_service_reset(self):
        handler = FakeProcessHandler()
        handler.stop_process = mock.Mock(return_value=False)

        with self.assertRaisesRegex(ServiceResetError, "refused to stop"):
            service_reset_module._stop_and_verify(handler, "Sonarr")

        handler.stop_process.assert_called_once_with("Sonarr")

    def test_kometa_remove_retains_shared_runtime_and_yaml(self):
        runtime = self.root / "kometa"
        data = self.data_root / "kometa"
        (data / "config").mkdir(parents=True)
        runtime.symlink_to(data, target_is_directory=True)
        yaml = runtime / "config" / "config.yml"
        yaml.write_text("libraries: {}")
        service = {
            "enabled": True,
            "process_name": "Kometa",
            "config_dir": str(runtime),
            "config_file": str(yaml),
            "log_file": str(self.root / "logs" / "kometa.log"),
        }
        defaults = {"data_root": str(self.data_root), "kometa": service}
        manager = FakeConfigManager(self.root, defaults, defaults)
        preview = build_service_reset_preview(manager, "Kometa", "remove")
        self.assertEqual([t["source"] for t in preview["file_targets"]], ["log_file"])
        self.assertTrue(any("library assets" in w for w in preview["warnings"]))
        self.assertEqual(yaml.read_text(), "libraries: {}")

    def test_kavita_config_alias_cannot_bypass_unrecognized_runtime_guard(self):
        if os.name == "nt":
            self.skipTest("Service reset paths use POSIX absolute paths")
        runtime = self.root / "kavita"
        runtime.mkdir()
        retained = runtime / "unrecognized-file"
        retained.write_text("keep")
        service = {
            "enabled": True,
            "process_name": "Kavita",
            "runtime_dir": str(runtime),
            "config_dir": str(runtime),
            "data_dir": str(self.data_root / "kavita"),
            "log_file": str(self.root / "logs" / "kavita.log"),
            "command": [str(runtime / "Kavita")],
        }
        defaults = {"data_root": str(self.data_root), "kavita": service}
        manager = FakeConfigManager(self.root, defaults, defaults)

        with mock.patch.object(
            service_reset_module,
            "_managed_runtime_cleanup_warning",
            return_value="Retained unrecognized controller-owned Kavita runtime.",
        ) as runtime_guard:
            preview = build_service_reset_preview(manager, "Kavita", "remove")

        planned_directories = {
            target["resolved_path"]
            for target in preview["file_targets"]
            if target["kind"] == "directory"
        }
        self.assertNotIn(os.path.realpath(runtime), planned_directories)
        self.assertTrue(
            any(
                "unrecognized controller-owned Kavita runtime" in item
                for item in preview["warnings"]
            )
        )
        self.assertEqual(runtime_guard.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in runtime_guard.call_args_list],
            [str(runtime), str(runtime)],
        )
        self.assertTrue(retained.exists())


if __name__ == "__main__":
    unittest.main()
