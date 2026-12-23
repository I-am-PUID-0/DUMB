"""Configuration updates serialize with onboarding's publication transaction."""

import asyncio
import copy
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api.routers import config, process


class ConfigurationWriteLockTests(unittest.TestCase):
    def test_short_writes_take_migration_admission_before_config_like_reset(self):
        for router, decorator in (
            (config, config._serialized_write),
            (process, process._configuration_write),
        ):
            with self.subTest(router=router.__name__):
                order = []
                migration = unittest.mock.MagicMock()
                migration.__enter__.side_effect = lambda: order.append("admission")
                write = unittest.mock.MagicMock()
                write.__enter__.side_effect = lambda: order.append("config")
                with (
                    patch.object(
                        router, "INFINIDYSK_MIGRATION_ADMISSION_LOCK", migration
                    ),
                    patch.object(router, "CONFIGURATION_WRITE_LOCK", write),
                ):
                    wrapped = decorator(lambda: order.append("write"))
                    if router is config:
                        wrapped = wrapped.__wrapped__
                    wrapped()
                self.assertEqual(order, ["admission", "config", "write"])

    def _startup_patches(self, admitted):
        patchers = (
            patch.object(
                process,
                "_startup_requires_migration_admission",
                return_value=False,
            ),
            patch.object(
                process,
                "reserve_infinidysk_external_mutation",
                side_effect=("startup-token-1", "startup-token-2"),
            ),
            patch.object(process, "release_infinidysk_external_mutation"),
            patch.object(
                process,
                "infinidysk_namespace_migration_active",
                return_value=False,
            ),
            patch.object(
                process,
                "infinidysk_postgres_migration_active",
                return_value=False,
            ),
            patch.object(process, "infinidysk_v2_jobs_active", return_value=False),
            patch.object(process, "_run_startup_admitted", side_effect=admitted),
        )
        stack = ExitStack()
        for patcher in patchers:
            stack.enter_context(patcher)
        return stack

    @staticmethod
    def _request(changes=None):
        return SimpleNamespace(
            core_services=[],
            optional_services=[],
            optional_service_options={},
            changes=changes or {},
        )

    def test_real_onboarding_serializes_short_config_writes_not_service_startup(self):
        defaults_path = (
            Path(__file__).resolve().parents[1] / "utils" / "dumb_config.json"
        )
        schema_path = defaults_path.with_name("dumb_config_schema.json")
        defaults = json.loads(defaults_path.read_text(encoding="utf-8"))
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        config_data = copy.deepcopy(defaults)
        config_data["jellyfin"]["enabled"] = False
        install_entered = threading.Event()
        release_install = threading.Event()
        install_finished = threading.Event()
        final_save_entered = threading.Event()
        release_final_save = threading.Event()
        api_during_install_done = threading.Event()
        api_during_final_save_wrapper_entered = threading.Event()
        api_lock_attempted_during_final_save = threading.Event()
        api_during_final_save_done = threading.Event()
        errors = []

        class ObservedConfigurationLock:
            """Expose the API write's actual attempt to acquire the lock."""

            def __init__(self):
                self._lock = threading.RLock()

            def __enter__(self):
                if (
                    final_save_entered.is_set()
                    and threading.current_thread().name != "onboarding-startup"
                ):
                    api_lock_attempted_during_final_save.set()
                self._lock.acquire()
                return self

            def __exit__(self, _exc_type, _exc, _traceback):
                self._lock.release()

        observed_lock = ObservedConfigurationLock()

        class FakeConfigManager:
            def __init__(self):
                self.config = config_data
                self.schema = schema
                self.default_config_path = str(defaults_path)
                self.persisted_config = copy.deepcopy(config_data)
                self.final_save_blocked = False

            def find_key_for_process(self, process_name):
                for key, value in self.config.items():
                    if not isinstance(value, dict):
                        continue
                    if value.get("process_name") == process_name:
                        return key, None
                    for instance_name, instance in (
                        value.get("instances") or {}
                    ).items():
                        if (
                            isinstance(instance, dict)
                            and instance.get("process_name") == process_name
                        ):
                            return key, instance_name
                return None, None

            def get(self, key, default=None):
                return self.config.get(key, default)

            def save_config(self, process_name=None):
                snapshot = copy.deepcopy(self.config)
                if (
                    threading.current_thread().name == "onboarding-startup"
                    and install_finished.is_set()
                    and not self.final_save_blocked
                ):
                    self.final_save_blocked = True
                    final_save_entered.set()
                    if not release_final_save.wait():
                        raise AssertionError("final onboarding save was not released")
                self.persisted_config = snapshot

            def reload(self):
                self.config.clear()
                self.config.update(copy.deepcopy(self.persisted_config))

        manager = FakeConfigManager()
        request = process.UnifiedStartRequest(
            core_services=[
                process.CoreServiceConfig(name="jellyfin", service_options={})
            ],
            optional_services=[],
        )
        started = threading.Event()
        updater = Mock()

        def start_service(process_name, **_kwargs):
            self.assertEqual("Jellyfin Media Server", process_name)
            install_entered.set()
            if not release_install.wait(timeout=5):
                raise AssertionError("service install was not released")
            install_finished.set()
            started.set()
            return object(), None

        updater.auto_update.side_effect = start_service
        api_state = Mock()
        api_state.get_status.side_effect = lambda _name: (
            "running" if started.is_set() else "stopped"
        )

        def run_api_update(value, completed, wrapper_entered=None):
            try:
                updates = copy.deepcopy(manager.config["jellyfin"])
                updates["suppress_logging"] = value
                # The endpoint only reads these attributes. Use a lightweight
                # request object so this concurrency test is independent of
                # discovery-order Pydantic stubs installed by helper tests.
                body = SimpleNamespace(
                    process_name="Jellyfin Media Server",
                    updates=updates,
                    persist=True,
                )
                # Exercise the serialized synchronous API implementation directly.
                # The async wrapper delegates it to an AnyIO worker whose thread
                # name/scheduling can vary across the full suite.
                serialized_update = config.update_config.__wrapped__
                if wrapper_entered is not None:
                    # The next statement enters _serialized_write's lock wrapper.
                    wrapper_entered.set()
                serialized_update(body, logger=Mock(), current_user="test")
            except BaseException as error:
                errors.append(error)
            finally:
                completed.set()

        patchers = (
            patch.object(process, "CONFIG_MANAGER", manager),
            patch.object(config, "CONFIG_MANAGER", manager),
            patch.object(process, "CONFIGURATION_WRITE_LOCK", observed_lock),
            patch.object(config, "CONFIGURATION_WRITE_LOCK", observed_lock),
            patch.object(
                process, "_startup_requires_migration_admission", return_value=False
            ),
            patch.object(
                process, "reserve_infinidysk_external_mutation", return_value="token"
            ),
            patch.object(process, "release_infinidysk_external_mutation"),
            patch.object(
                process, "infinidysk_namespace_migration_active", return_value=False
            ),
            patch.object(
                process, "infinidysk_postgres_migration_active", return_value=False
            ),
            patch.object(process, "infinidysk_v2_jobs_active", return_value=False),
            patch.object(process, "ensure_arr_postgres_dependency_running"),
            patch.object(
                process,
                "wait_for_process_running",
                side_effect=lambda *_args, **_kwargs: started.is_set(),
            ),
            patch.object(process, "_is_port_available", return_value=True),
            patch.object(config, "record_config_change"),
        )
        with ExitStack() as stack:
            for patcher in patchers:
                stack.enter_context(patcher)
            serialized_update = config.update_config.__wrapped__
            self.assertIs(
                serialized_update.__globals__.get("CONFIGURATION_WRITE_LOCK"),
                observed_lock,
                "the captured API write wrapper must use the lock under test",
            )
            startup_worker = threading.Thread(
                target=lambda: self._run_real_startup(
                    request, updater, api_state, errors
                ),
                name="onboarding-startup",
            )
            startup_worker.start()
            try:
                self.assertTrue(install_entered.wait(timeout=3))

                first_api_worker = threading.Thread(
                    target=run_api_update,
                    args=(True, api_during_install_done),
                    name="config-during-install",
                )
                first_api_worker.start()
                self.assertTrue(api_during_install_done.wait(timeout=3))
                self.assertFalse(release_install.is_set())

                release_install.set()
                self.assertTrue(final_save_entered.wait(timeout=3))
                second_api_worker = threading.Thread(
                    target=run_api_update,
                    args=(
                        False,
                        api_during_final_save_done,
                        api_during_final_save_wrapper_entered,
                    ),
                    name="config-during-final-save",
                )
                second_api_worker.start()
                self.assertTrue(
                    api_during_final_save_wrapper_entered.wait(timeout=5),
                    "API worker did not reach the serialized write wrapper; "
                    f"completed={api_during_final_save_done.is_set()}, "
                    f"errors={[repr(error) for error in errors]}",
                )
                self.assertTrue(
                    api_lock_attempted_during_final_save.wait(timeout=5),
                    "API worker reached the wrapper but did not attempt the config "
                    f"lock; completed={api_during_final_save_done.is_set()}, "
                    f"errors={[repr(error) for error in errors]}",
                )
                self.assertFalse(api_during_final_save_done.is_set())
            finally:
                release_install.set()
                release_final_save.set()
                startup_worker.join(timeout=5)
                for worker in threading.enumerate():
                    if worker.name in {
                        "config-during-install",
                        "config-during-final-save",
                    }:
                        worker.join(timeout=5)

        self.assertFalse(startup_worker.is_alive())
        self.assertTrue(api_during_install_done.is_set())
        self.assertTrue(api_during_final_save_done.is_set())
        self.assertEqual([], errors)
        self.assertFalse(manager.config["jellyfin"]["suppress_logging"])
        self.assertFalse(manager.persisted_config["jellyfin"]["suppress_logging"])
        self.assertTrue(api_lock_attempted_during_final_save.is_set())

    @staticmethod
    def _run_real_startup(request, updater, api_state, errors):
        try:
            process._run_startup(request, updater, api_state, Mock())
        except BaseException as error:
            errors.append(error)

    def test_api_write_waits_until_onboarding_publishes_its_projection(self):
        projection_entered = threading.Event()
        finish_projection = threading.Event()
        api_write_entered = threading.Event()
        api_write_finished = threading.Event()
        errors = []

        with tempfile.TemporaryDirectory(prefix="dumb-config-write-lock-") as temporary:
            defaults = Path(temporary) / "defaults.json"
            defaults.write_text("{}", encoding="utf-8")
            manager = SimpleNamespace(
                config={"unrelated": {"before": True}},
                default_config_path=str(defaults),
                save_config=Mock(),
            )
            request = SimpleNamespace(
                model_dump=lambda: {
                    "core_services": [],
                    "optional_services": [],
                    "optional_service_options": {},
                }
            )

            def project(_payload, live_config, _defaults):
                self.assertIs(live_config, manager.config)
                projection_entered.set()
                if not finish_projection.wait(timeout=5):
                    raise AssertionError("projection test did not release its worker")
                return copy.deepcopy(live_config), []

            def run_projection():
                try:
                    process._materialize_onboarding_resources(request, Mock())
                except BaseException as error:
                    errors.append(error)

            async def run_api_write():
                try:
                    await config._serialized_write(api_write_entered.set)()
                except BaseException as error:
                    errors.append(error)
                finally:
                    api_write_finished.set()

            with (
                patch.object(process, "CONFIG_MANAGER", manager),
                patch(
                    "utils.arrangement_plan.project_configuration", side_effect=project
                ),
            ):
                projection_worker = threading.Thread(target=run_projection)
                api_worker = threading.Thread(
                    target=lambda: asyncio.run(run_api_write())
                )
                projection_worker.start()
                try:
                    self.assertTrue(projection_entered.wait(timeout=2))
                    api_worker.start()
                    self.assertFalse(api_write_entered.wait(timeout=0.1))
                finally:
                    finish_projection.set()
                    projection_worker.join(timeout=5)
                    if api_worker.ident is not None:
                        api_worker.join(timeout=5)

        self.assertFalse(projection_worker.is_alive())
        self.assertFalse(api_worker.is_alive())
        self.assertTrue(api_write_finished.is_set())
        self.assertTrue(api_write_entered.is_set())
        self.assertEqual(errors, [])
        manager.save_config.assert_called_once_with()

    def test_concurrent_onboarding_publications_preserve_both_requests(self):
        first_entered = threading.Event()
        finish_first = threading.Event()
        second_entered = threading.Event()
        published = {}
        errors = []

        def admitted(request, *_args, **_kwargs):
            snapshot = dict(published)
            if request.changes.get("first"):
                first_entered.set()
                if not finish_first.wait(timeout=5):
                    raise AssertionError("first onboarding test was not released")
            else:
                second_entered.set()
            snapshot.update(request.changes)
            published.clear()
            published.update(snapshot)
            return {"status": "complete"}

        def run_startup(request):
            try:
                process._run_startup(request, Mock(), Mock(), Mock())
            except BaseException as error:
                errors.append(error)

        with self._startup_patches(admitted):
            first = threading.Thread(
                target=run_startup, args=(self._request({"first": True}),)
            )
            second = threading.Thread(
                target=run_startup, args=(self._request({"second": True}),)
            )
            first.start()
            try:
                self.assertTrue(first_entered.wait(timeout=2))
                second.start()
                self.assertFalse(second_entered.wait(timeout=0.1))
            finally:
                finish_first.set()
                first.join(timeout=5)
                if second.ident is not None:
                    second.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertTrue(second_entered.is_set())
        self.assertEqual(published, {"first": True, "second": True})
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
