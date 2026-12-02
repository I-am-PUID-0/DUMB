import ast
import itertools
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

import psycopg2
from utils import aiostreams_database as database


class AIOStreamsStartupTests(unittest.TestCase):
    def _startup(self, gate, *, postgres_success=True, startup_timeout=300):
        tree = ast.parse(Path("main.py").read_text())
        namespace = {
            "ThreadPoolExecutor": ThreadPoolExecutor,
            "wait": wait,
            "FIRST_COMPLETED": FIRST_COMPLETED,
            "logger": Mock(),
            "wait_for_managed_aiostreams_database": gate,
        }
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in {
                "_service_has_enabled_instance",
                "_start_processes_with_dependencies",
            }:
                exec(  # noqa: S102 - execute only selected checked-in startup functions.
                    compile(
                        ast.Module(body=[node], type_ignores=[]), "main.py", "exec"
                    ),
                    namespace,
                )
        config = {
            "dumb": {"startup": {"readiness_timeout_seconds": startup_timeout}},
            "postgres": {"enabled": True},
            "aiostreams": {
                "enabled": True,
                "database_uri": "postgresql://reserved:reserved@127.0.0.1/streams",
            },
        }
        launched = []
        namespace["start_configured_process"] = (
            lambda cfg, updater, key: launched.append(key)
            or (postgres_success if key == "postgres" else True)
        )
        handler = self.handler = Mock(shutting_down=False)
        failures = namespace["_start_processes_with_dependencies"](
            handler,
            None,
            Mock(get=lambda key, default=None: config.get(key, default)),
            ["postgres", "aiostreams"],
            {"aiostreams": {"postgres"}},
        )
        return launched, failures

    def test_startup_waits_for_protocol_readiness_after_postgres_launch(self):
        gate = Mock(return_value=(True, None))
        launched, failures = self._startup(gate)
        gate.assert_called_once()
        self.assertEqual(300, gate.call_args.kwargs["timeout_seconds"])
        self.assertEqual(["postgres", "aiostreams"], launched)
        self.assertEqual({}, failures)

    def test_configured_startup_timeout_is_forwarded(self):
        gate = Mock(return_value=(True, None))
        self._startup(gate, startup_timeout=42)
        self.assertEqual(42, gate.call_args.kwargs["timeout_seconds"])

    def test_failed_postgres_launch_does_not_wait_another_database_deadline(self):
        gate = Mock()
        launched, failures = self._startup(gate, postgres_success=False)
        self.assertEqual(["postgres"], launched)
        self.assertEqual({"postgres", "aiostreams"}, set(failures))
        gate.assert_not_called()
        reason = self.handler.record_startup_failure.call_args.args[1]
        self.assertIn("PostgreSQL failed to start", reason)

    def test_failed_readiness_prevents_aiostreams_launch(self):
        gate = Mock(return_value=(False, "Managed PostgreSQL is not ready."))
        launched, failures = self._startup(gate)
        self.assertEqual(["postgres"], launched)
        self.assertIn("aiostreams", failures)
        self.handler.record_startup_failure.assert_called_once_with(
            "AIOStreams", "Managed PostgreSQL is not ready."
        )

    def test_shutdown_during_gate_does_not_record_permanent_failure(self):
        def shutdown(*_args):
            self.handler.shutting_down = True
            return False, "Shutdown requested"

        launched, _ = self._startup(shutdown)
        self.assertEqual(["postgres"], launched)
        self.handler.record_startup_failure.assert_not_called()


URI = "postgresql://reserved:reserved-secret@127.0.0.1:5432/streams"
POSTGRES = {"enabled": True, "host": "127.0.0.1", "port": 5432}


class AIOStreamsDatabaseTests(unittest.TestCase):
    def _connection(self, ready=True):
        connection = MagicMock()
        connection.poll.return_value = psycopg2.extensions.POLL_OK
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (ready,)
        return connection, cursor

    def test_managed_classifier_uses_effective_route_and_custom_port(self):
        for uri, postgres in (
            (URI, POSTGRES),
            (URI.replace("postgresql", "postgres"), POSTGRES),
            (URI.replace("127.0.0.1", "localhost"), POSTGRES),
            (URI.replace("127.0.0.1", "[::1]"), POSTGRES),
            (URI.replace("5432", "5433"), {**POSTGRES, "port": 5433}),
            (
                "postgresql://reserved@external.invalid/streams?host=127.0.0.1&port=5432",
                POSTGRES,
            ),
            (URI + "?sslmode=disable", POSTGRES),
        ):
            with self.subTest(uri_index=len(uri)):
                self.assertEqual(
                    uri, database.managed_aiostreams_database_uri(uri, postgres)
                )

    def test_external_sqlite_disabled_ambiguous_and_malformed_routes_are_unchanged(
        self,
    ):
        for uri, postgres in (
            ("sqlite://./data/db.sqlite", POSTGRES),
            (None, POSTGRES),
            (URI, {**POSTGRES, "enabled": False}),
            (URI, {**POSTGRES, "host": "external.invalid"}),
            (URI, {**POSTGRES, "port": "not-a-port"}),
            (URI, {**POSTGRES, "port": 65536}),
            (URI.replace("127.0.0.1", "external.invalid"), POSTGRES),
            (URI.replace("5432", "5433"), POSTGRES),
            (URI + "?host=external.invalid", POSTGRES),
            (URI + "?hostaddr=192.0.2.10", POSTGRES),
            (URI + "?host=127.0.0.1,external.invalid", POSTGRES),
            (URI + "?port=5432,5433", POSTGRES),
            (URI + "?service=external", POSTGRES),
            (URI + "?host=/tmp/private-pg", POSTGRES),
            ("postgresql://[invalid/streams", POSTGRES),
            ("postgresql://127.0.0.1", POSTGRES),
        ):
            with self.subTest(uri_index=len(str(uri))):
                self.assertIsNone(
                    database.managed_aiostreams_database_uri(uri, postgres)
                )
                with patch.object(database.psycopg2, "connect") as connect:
                    self.assertEqual(
                        (True, None),
                        database.check_managed_aiostreams_database(
                            uri, postgres, lambda: False
                        ),
                    )
                connect.assert_not_called()

    def test_protocol_query_is_readonly_bounded_and_connections_are_closed(self):
        connection, cursor = self._connection()
        with patch.object(
            database.psycopg2, "connect", return_value=connection
        ) as connect:
            result = database.check_managed_aiostreams_database(
                URI, POSTGRES, lambda: False
            )
        self.assertEqual((True, None), result)
        self.assertEqual(URI, connect.call_args.args[0])
        self.assertEqual(2, connect.call_args.kwargs["connect_timeout"])
        self.assertEqual(
            "-c statement_timeout=2000 -c default_transaction_read_only=on",
            connect.call_args.kwargs["options"],
        )
        self.assertEqual("127.0.0.1", connect.call_args.kwargs["hostaddr"])
        self.assertTrue(connect.call_args.kwargs["async_"])
        self.assertEqual(
            [
                unittest.mock.call("SELECT NOT pg_catalog.pg_is_in_recovery()"),
            ],
            cursor.execute.call_args_list,
        )
        connection.close.assert_called_once()

    def test_open_postgres_in_recovery_is_not_ready(self):
        for row in ((False,), (), None, (1,)):
            connection, cursor = self._connection()
            cursor.fetchone.return_value = row
            with patch.object(database.psycopg2, "connect", return_value=connection):
                success, error = database.check_managed_aiostreams_database(
                    URI, POSTGRES, lambda: False
                )
            self.assertFalse(success)
            self.assertIn("finish recovery", error)
            connection.close.assert_called_once()

    def test_connection_and_query_errors_are_sanitized(self):
        connection, cursor = self._connection()
        for stage in ("connect", "query"):
            error = psycopg2.OperationalError("reserved-secret " + URI)
            with self.subTest(stage=stage):
                cursor.execute.side_effect = error if stage == "query" else None
                with patch.object(
                    database.psycopg2,
                    "connect",
                    side_effect=error if stage == "connect" else None,
                    return_value=connection,
                ):
                    success, reason = database.check_managed_aiostreams_database(
                        URI, POSTGRES, lambda: False
                    )
                self.assertFalse(success)
                self.assertNotIn("reserved-secret", reason)
                self.assertNotIn(URI, reason)
        connection.close.assert_called_once()

    def test_shutdown_before_or_during_probe_prevents_launch(self):
        with patch.object(database.psycopg2, "connect") as connect:
            success, error = database.check_managed_aiostreams_database(
                URI, POSTGRES, lambda: True
            )
        self.assertFalse(success)
        self.assertIn("Shutdown", error)
        connect.assert_not_called()
        connection, _ = self._connection()
        with patch.object(database.psycopg2, "connect", return_value=connection):
            success, error = database.check_managed_aiostreams_database(
                URI,
                POSTGRES,
                Mock(side_effect=itertools.chain([False], itertools.repeat(True))),
            )
        self.assertFalse(success)
        self.assertIn("Shutdown", error)
        connection.close.assert_called_once()

    def test_startup_rechecks_recovery_until_ready_without_holding_admission(self):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
        )

        connection, cursor = self._connection()
        cursor.fetchone.side_effect = [(False,), (True,)]
        contenders = []

        def check_other_thread_can_enter(*_args):
            def contend():
                acquired = INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(timeout=0.2)
                contenders.append(acquired)
                if acquired:
                    INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()

            thread = threading.Thread(target=contend)
            thread.start()
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())

        cursor.fetchone.side_effect = None
        outcomes = iter([(False,), (True,)])

        def checked_row():
            check_other_thread_can_enter()
            return next(outcomes)

        cursor.fetchone.side_effect = checked_row
        with patch.object(
            database.psycopg2, "connect", return_value=connection
        ) as connect:
            success, error = database.wait_for_managed_aiostreams_database(
                {"database_uri": URI}, POSTGRES, lambda: False, timeout_seconds=2
            )
        self.assertTrue(success, error)
        self.assertEqual([True, True], contenders)
        self.assertEqual(2, connect.call_count)
        self.assertEqual(2, connection.close.call_count)

    def test_startup_timeout_does_not_retry_application_or_wait_forever(self):
        with patch.object(
            database.psycopg2,
            "connect",
            side_effect=psycopg2.OperationalError("starting"),
        ) as connect:
            success, error = database.wait_for_managed_aiostreams_database(
                {"database_uri": URI}, POSTGRES, lambda: False, timeout_seconds=0
            )
        self.assertFalse(success)
        self.assertIn("Timed out", error)
        connect.assert_called_once()

    def test_shutdown_interrupts_between_startup_probes(self):
        shutting_down = False

        def request_shutdown(_delay):
            nonlocal shutting_down
            shutting_down = True

        wake = Mock()
        wake.wait.side_effect = request_shutdown
        connection, _ = self._connection(False)
        with (
            patch.object(database.threading, "Event", return_value=wake),
            patch.object(
                database.psycopg2, "connect", return_value=connection
            ) as connect,
        ):
            success, error = database.wait_for_managed_aiostreams_database(
                {"database_uri": URI}, POSTGRES, lambda: shutting_down
            )
        self.assertFalse(success)
        self.assertIn("Shutdown", error)
        connect.assert_called_once()


class AIOStreamsStartupFailureStatusTests(unittest.TestCase):
    def _handler(self):
        from utils.processes import ProcessHandler

        handler = object.__new__(ProcessHandler)
        handler.init_attributes(Mock())
        handler._write_startup_state = Mock()
        handler.set_startup_expected_services(["Custom AIOStreams"])
        return handler

    def test_recorded_failure_is_visible_and_does_not_wait_another_deadline(self):
        handler = self._handler()
        handler.record_startup_failure(
            "Custom AIOStreams", "Managed database not ready."
        )
        status = handler.get_startup_status()
        self.assertEqual(
            {"state": "failed", "reason": "Managed database not ready."},
            status["services"]["Custom AIOStreams"],
        )
        with patch("utils.processes.time.sleep") as sleep:
            failures = handler.wait_for_startup_readiness(
                timeout_seconds=300, stabilization_seconds=0
            )
        sleep.assert_not_called()
        self.assertEqual({"Custom AIOStreams": "Managed database not ready."}, failures)
        handler.complete_startup(failures)
        self.assertEqual("degraded", handler.get_startup_status()["phase"])

    def test_other_unready_services_still_wait_and_ready_services_still_stabilize(self):
        handler = self._handler()
        failed = {"state": "failed", "reason": "Managed database not ready."}
        handler.get_startup_status = Mock(
            side_effect=[
                {
                    "failures": {"Custom AIOStreams": failed["reason"]},
                    "services": {
                        "Custom AIOStreams": failed,
                        "Other": {"state": "pending"},
                    },
                },
                {
                    "failures": {"Custom AIOStreams": failed["reason"]},
                    "services": {
                        "Custom AIOStreams": failed,
                        "Other": {"state": "ready"},
                    },
                },
                {
                    "failures": {"Custom AIOStreams": failed["reason"]},
                    "services": {
                        "Custom AIOStreams": failed,
                        "Other": {"state": "ready"},
                    },
                },
            ]
        )
        with (
            patch("utils.processes.time.sleep") as sleep,
            patch("utils.processes.time.monotonic", side_effect=[1, 2, 3, 3, 4, 5]),
        ):
            failures = handler.wait_for_startup_readiness(
                timeout_seconds=300, poll_interval_seconds=1, stabilization_seconds=1
            )
        self.assertEqual(2, sleep.call_count)
        self.assertEqual({"Custom AIOStreams": failed["reason"]}, failures)

    def test_live_ready_service_wins_over_old_launch_failure(self):
        handler = self._handler()
        handler.record_startup_failure("Custom AIOStreams", "Old startup failure.")
        process = Mock()
        process.poll.return_value = None
        handler.processes[1234] = {"name": "Custom AIOStreams", "process_obj": process}
        handler.get_process_health = Mock(
            return_value={"status": "healthy", "reason": "Ready"}
        )
        handler._get_silo_context = Mock(return_value=("aiostreams", {}))
        self.assertEqual(
            "ready", handler.get_service_readiness("Custom AIOStreams")["state"]
        )
        self.assertEqual(
            {}, handler.wait_for_startup_readiness(stabilization_seconds=0)
        )
        handler.complete_startup({})
        self.assertEqual({}, handler.get_startup_status()["failures"])


class AIOStreamsClientDeadlineTests(unittest.TestCase):
    def test_unresponsive_server_query_obeys_client_deadline_and_closes_connection(
        self,
    ):
        connection = MagicMock()
        connection.poll.side_effect = itertools.chain(
            [psycopg2.extensions.POLL_OK],
            itertools.repeat(psycopg2.extensions.POLL_READ),
        )
        connection.fileno.return_value = 12
        clock = [0.0]

        def advance(_read, _write, _errors, duration):
            clock[0] += duration
            return [], [], []

        with (
            patch.object(database.psycopg2, "connect", return_value=connection),
            patch.object(database.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(database.select, "select", side_effect=advance),
        ):
            success, error = database.check_managed_aiostreams_database(
                URI, POSTGRES, lambda: False
            )
        self.assertFalse(success)
        self.assertLessEqual(clock[0], 4.001)
        self.assertIn("authenticated queries", error)
        connection.close.assert_called_once()
        connection.cursor.return_value.__enter__.return_value.fetchone.assert_not_called()

    def test_shutdown_interrupts_socket_poll_and_closes_connection(self):
        connection = MagicMock()
        connection.poll.return_value = psycopg2.extensions.POLL_READ
        connection.fileno.return_value = 12
        stop = [False]

        def cancel(*_args):
            stop[0] = True
            return [], [], []

        with (
            patch.object(database.psycopg2, "connect", return_value=connection),
            patch.object(database.select, "select", side_effect=cancel),
        ):
            success, error = database.check_managed_aiostreams_database(
                URI, POSTGRES, lambda: stop[0]
            )
        self.assertFalse(success)
        self.assertIn("Shutdown", error)
        connection.close.assert_called_once()
        connection.cursor.assert_not_called()

    def test_invalid_startup_budgets_use_existing_default(self):
        for invalid in (None, True, -1, float("nan"), float("inf"), "300"):
            with (
                self.subTest(kind=type(invalid).__name__),
                patch.object(
                    database,
                    "check_managed_aiostreams_database",
                    return_value=(True, None),
                ),
            ):
                self.assertEqual(
                    (True, None),
                    database.wait_for_managed_aiostreams_database(
                        {"database_uri": URI},
                        POSTGRES,
                        lambda: False,
                        timeout_seconds=invalid,
                    ),
                )

    def test_localhost_probe_uses_managed_ipv6_and_explicit_hostaddr_is_honored(self):
        for uri, postgres, address in (
            (URI.replace("127.0.0.1", "localhost"), {**POSTGRES, "host": "::1"}, "::1"),
            (URI + "?hostaddr=::1", POSTGRES, "::1"),
        ):
            connection = MagicMock()
            connection.poll.return_value = psycopg2.extensions.POLL_OK
            connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (
                True,
            )
            with patch.object(
                database.psycopg2, "connect", return_value=connection
            ) as connect:
                self.assertEqual(
                    (True, None),
                    database.check_managed_aiostreams_database(
                        uri, postgres, lambda: False
                    ),
                )
            self.assertEqual(address, connect.call_args.kwargs["hostaddr"])


class AIOStreamsReadWriteSelectorTests(unittest.TestCase):
    def test_pinned_probe_overrides_uri_and_inherited_session_selectors(self):
        for uri, inherited in (
            (URI + "?target_session_attrs=read-write", "any"),
            (URI, "read-write"),
        ):
            connection = MagicMock()
            connection.poll.return_value = psycopg2.extensions.POLL_OK
            connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (
                True,
            )
            with (
                patch.dict(os.environ, {"PGTARGETSESSIONATTRS": inherited}),
                patch.object(
                    database.psycopg2, "connect", return_value=connection
                ) as connect,
            ):
                self.assertEqual(
                    (True, None),
                    database.check_managed_aiostreams_database(
                        uri, POSTGRES, lambda: False
                    ),
                )
            self.assertEqual(uri, connect.call_args.args[0])
            self.assertEqual(
                "any", connect.call_args.kwargs.get("target_session_attrs")
            )
