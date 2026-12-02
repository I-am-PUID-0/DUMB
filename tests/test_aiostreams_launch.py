from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import psycopg2

from utils.aiostreams_database import check_managed_aiostreams_database
from utils.processes import ProcessHandler

_MANAGED_URI = "postgresql://service:reserved-password@127.0.0.1:5432/aiostreams"
_EXTERNAL_URI = (
    "postgresql://service:reserved-password@database.example:5432/aiostreams"
)


class AIOStreamsLaunchTests(unittest.TestCase):
    @contextmanager
    def launch_context(self, *, key="aiostreams", saved_uri=_MANAGED_URI, tracked=True):
        name = "AIOStreams" if key == "aiostreams" else "Example Service"
        config = {
            "enabled": True,
            "process_name": name,
            "config_dir": "/tmp",
            "command": ["fixture-service-never-executed"],
            "database_uri": saved_uri,
            "env": {"DATABASE_URI": saved_uri, "CUSTOM_SETTING": "preserved"},
            "suppress_logging": True,
        }
        postgres = {"enabled": True, "host": "127.0.0.1", "port": 5432}
        settings = {key: config, "postgres": postgres, "puid": 1000, "pgid": 1000}

        def config_get(setting, default=None):
            return settings.get(setting, default if default is not None else {})

        handler = object.__new__(ProcessHandler)
        with patch.object(ProcessHandler, "_write_startup_state"):
            handler.init_attributes(Mock())
        if tracked:
            handler.setup_tracker.add(name)
        handler._check_immediate_exit_and_log = Mock(return_value=(True, None))
        handler._update_running_processes_file = Mock()
        process = Mock(pid=12345)
        process.poll.return_value = None

        with (
            patch("utils.processes.CONFIG_MANAGER.get", side_effect=config_get),
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(key, None),
            ),
            patch("utils.processes.CONFIG_MANAGER.get_instance", return_value=config),
            patch(
                "utils.infinidysk_migration_admission.infinidysk_recovery_blocks_service",
                return_value=None,
            ),
            patch(
                "utils.setup.setup_project",
                side_effect=AssertionError("launch must not rerun setup"),
            ) as setup,
            patch(
                "utils.setup.configure_project",
                create=True,
                side_effect=AssertionError("launch must not reconfigure the service"),
            ) as configure,
            patch("utils.processes._process_identity", return_value={}),
            patch("utils.processes.notify_event"),
            patch("utils.processes.SubprocessLogger"),
            patch("utils.infinidysk_v2_arr_sync.schedule_arr_sync"),
            patch("utils.infinidysk_v2_fuse_tuning.schedule_fuse_tuning"),
            patch(
                "utils.processes.check_managed_aiostreams_database",
                wraps=check_managed_aiostreams_database,
            ) as guard,
            patch(
                "utils.aiostreams_database.psycopg2.connect",
                side_effect=AssertionError("unexpected PostgreSQL probe"),
            ) as connect,
            patch("utils.processes.subprocess.Popen", return_value=process) as popen,
        ):
            yield SimpleNamespace(
                handler=handler,
                name=name,
                config=config,
                postgres=postgres,
                process=process,
                guard=guard,
                connect=connect,
                popen=popen,
            )
            setup.assert_not_called()
            configure.assert_not_called()

    def test_tracked_service_refuses_unavailable_managed_database_before_spawn(self):
        with self.launch_context() as launch:
            launch.connect.side_effect = psycopg2.OperationalError(
                "reserved-password must not appear in a launch error"
            )
            success, error = launch.handler.start_process(launch.name)

            self.assertFalse(success)
            self.assertIn("authenticated queries", error)
            self.assertNotIn("reserved-password", error)
            self.assertIn(launch.name, launch.handler.setup_tracker)
            launch.guard.assert_called_once()
            self.assertEqual(_MANAGED_URI, launch.connect.call_args.args[0])
            launch.popen.assert_not_called()
            self.assertNotIn(launch.name, launch.handler.process_names)

    def test_prepared_start_still_refuses_managed_database_in_recovery(self):
        with self.launch_context(tracked=False) as launch:
            connection = MagicMock()
            connection.poll.return_value = psycopg2.extensions.POLL_OK
            connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (
                False,
            )
            launch.connect.side_effect = None
            launch.connect.return_value = connection
            success, error = launch.handler.start_process(
                launch.name, prepared_only=True
            )

            self.assertFalse(success)
            self.assertIn("finish recovery", error)
            launch.guard.assert_called_once()
            launch.popen.assert_not_called()
            connection.close.assert_called_once_with()
            self.assertNotIn(launch.name, launch.handler.process_names)

    def test_ready_managed_database_is_queried_before_registered_process_spawn(self):
        with self.launch_context() as launch:
            events = []
            connection = MagicMock()
            connection.poll.return_value = psycopg2.extensions.POLL_OK
            cursor = connection.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (True,)
            cursor.execute.side_effect = lambda query: events.append(("query", query))
            launch.connect.side_effect = None
            launch.connect.return_value = connection

            def spawn(*args, **kwargs):
                events.append(("spawn", kwargs["env"]["DATABASE_URI"]))
                return launch.process

            launch.popen.side_effect = spawn
            success, error = launch.handler.start_process(launch.name)

            self.assertTrue(success, error)
            self.assertEqual(
                [
                    ("query", "SELECT NOT pg_catalog.pg_is_in_recovery()"),
                    ("spawn", _MANAGED_URI),
                ],
                events,
            )
            self.assertIs(True, launch.connect.call_args.kwargs["async_"])
            self.assertEqual(
                "-c statement_timeout=2000 -c default_transaction_read_only=on",
                launch.connect.call_args.kwargs["options"],
            )
            connection.set_session.assert_not_called()
            connection.close.assert_called_once_with()
            self.assertIs(launch.process, launch.handler.process_names[launch.name])
            launch.popen.assert_called_once()
            self.assertEqual(
                "preserved", launch.popen.call_args.kwargs["env"]["CUSTOM_SETTING"]
            )

    def test_external_or_sqlite_caller_environment_overrides_saved_managed_uri(self):
        for uri in (_EXTERNAL_URI, "sqlite://./data/db.sqlite"):
            with self.subTest(uri=uri), self.launch_context() as launch:
                success, error = launch.handler.start_process(
                    launch.name, env={"DATABASE_URI": uri}
                )

                self.assertTrue(success, error)
                self.assertEqual(uri, launch.guard.call_args.args[0])
                self.assertEqual(
                    uri, launch.popen.call_args.kwargs["env"]["DATABASE_URI"]
                )
                launch.connect.assert_not_called()
                self.assertEqual(_MANAGED_URI, launch.config["env"]["DATABASE_URI"])

    def test_managed_caller_environment_overrides_saved_external_uri_and_is_gated(self):
        with self.launch_context(saved_uri=_EXTERNAL_URI) as launch:
            launch.connect.side_effect = psycopg2.OperationalError(
                "fixture unavailable"
            )
            success, error = launch.handler.start_process(
                launch.name, env={"DATABASE_URI": _MANAGED_URI}
            )

            self.assertFalse(success)
            self.assertIn("authenticated queries", error)
            self.assertEqual(_MANAGED_URI, launch.guard.call_args.args[0])
            self.assertEqual(_MANAGED_URI, launch.connect.call_args.args[0])
            launch.popen.assert_not_called()
            self.assertEqual(_EXTERNAL_URI, launch.config["env"]["DATABASE_URI"])

    def test_other_service_does_not_invoke_aiostreams_database_guard(self):
        with self.launch_context(key="example") as launch:
            success, error = launch.handler.start_process(launch.name)

            self.assertTrue(success, error)
            launch.guard.assert_not_called()
            launch.connect.assert_not_called()
            launch.popen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
