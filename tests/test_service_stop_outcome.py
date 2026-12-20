import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api.routers import process


class StopOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_refusal_never_completes_or_replaces_service(self):
        for action in ("stop", "restart"):
            for refusal in (False, (False, "held")):
                with self.subTest(action=action, refusal=refusal):
                    handler = Mock()
                    handler.stop_process.return_value = refusal
                    updater = Mock()
                    protection = Mock()
                    protection.begin_planned.return_value = {
                        "status": "ok",
                        "token": "job",
                    }
                    state = SimpleNamespace(
                        shutdown_in_progress=set(), get_status=lambda _: "running"
                    )
                    options = dict(
                        process_handler=handler,
                        logger=Mock(),
                        api_state=state,
                        media_protection=protection,
                        current_user="operator",
                    )
                    if action == "restart":
                        options["updater"] = updater
                    with (
                        patch.object(
                            process,
                            "_run_migration_lifecycle_admitted",
                            side_effect=lambda name, action, callback: callback(),
                        ),
                        patch.object(
                            process.CONFIG_MANAGER,
                            "find_key_for_process",
                            return_value=("example", None),
                        ),
                        patch.object(process, "record_diagnostic_event") as record,
                        patch.object(
                            process,
                            "find_service_config",
                            return_value={"auto_update": False},
                        ),
                        self.assertRaises(process.HTTPException) as error,
                    ):
                        endpoint = getattr(process, action + "_service")
                        await endpoint(
                            process.ServiceRequest(process_name="Example"), **options
                        )
                    self.assertEqual(error.exception.status_code, 409)
                    updater.auto_update.assert_not_called()
                    record.assert_not_called()
                    protection.complete_planned.assert_called_once_with(
                        "job", success=False
                    )
                    self.assertFalse(state.shutdown_in_progress)

    def test_conflicts_and_cleanup_release_on_failure(self):
        from utils.lifecycle_guard import reserve_action, reserve_cleanup, track_start

        @track_start
        def starting(handler, name):
            with self.assertRaises(RuntimeError):
                with reserve_cleanup(name, RuntimeError):
                    self.fail("cleanup while starting")
            return True

        with reserve_action("Example", process.HTTPException):
            with self.assertRaises(process.HTTPException) as busy:
                process._run_migration_lifecycle_admitted(
                    "example", "stop", lambda: self.fail("duplicate")
                )
            self.assertEqual(busy.exception.status_code, 409)
        with reserve_action("Example", process.HTTPException):
            with reserve_cleanup("Example", RuntimeError):
                self.assertFalse(starting(None, "Example")[0])
            self.assertTrue(starting(None, "Example"))

    def test_refused_update_discards_only_new_unused_snapshot(self):
        from utils.auto_update import Update
        from utils.lifecycle_guard import StopRefused

        runner = Mock()
        runner._rollback_snapshots = {}
        runner.process_handler.stop_process.return_value = (False, "held")
        runner.process_handler.transactional_update_snapshots = {"Example"}
        snapshot = Mock()
        runner._capture_rollback_snapshot.side_effect = (
            lambda name: runner._rollback_snapshots.setdefault(name, snapshot)
        )
        with self.assertRaises(StopRefused):
            Update.stop_process(runner, "Example")
        snapshot.commit.assert_called_once()
        snapshot.rollback.assert_not_called()
        self.assertEqual(runner._rollback_snapshots, {})
        self.assertFalse(runner.process_handler.transactional_update_snapshots)
        runner._rollback_snapshots["Example"] = snapshot
        with self.assertRaises(StopRefused):
            Update.stop_process(runner, "Example")
        self.assertIs(runner._rollback_snapshots["Example"], snapshot)
        snapshot.commit.assert_called_once()
