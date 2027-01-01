"""Watchdog decisions against a fake clock and controlled local probes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from utils import resource_pressure as pressure
from utils.processes import ProcessHandler
from utils.restart_queue import RestartQueue


class PressureTests(TestCase):
    def test_scope_and_malformed_data(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            membership = base / "self/cgroup"
            membership.parent.mkdir()
            membership.write_text("0::/slice/service\n")
            local = base / "slice/service"
            local.mkdir(parents=True)
            host = base / "pressure"
            host.mkdir()
            for key in pressure.RESOURCES:
                (local / f"{key}.pressure").write_text("some avg10=22.5 total=1\n")
                (host / key).write_text("some avg10=3 total=2\n")
            self.assertEqual(
                pressure.read_pressure(base, base),
                ("cgroup", dict.fromkeys(pressure.RESOURCES, 22.5)),
            )
            for bad in (
                "",
                "some avg10=nan",
                "full avg10=23",
                "some avg10=101",
                "some avg10=-1",
            ):
                (local / "memory.pressure").write_text(bad)
                self.assertEqual(
                    pressure.read_pressure(base, base),
                    ("host", dict.fromkeys(pressure.RESOURCES, 3)),
                )
            with patch.object(Path, "open", side_effect=PermissionError):
                self.assertEqual(
                    pressure.read_pressure(base, base), ("unavailable", {})
                )

    def test_hysteresis_stale_and_disabled(self):
        monitor = pressure.PressureMonitor()
        clock = self.enterContext(patch.object(pressure.time, "monotonic"))
        read = self.enterContext(patch.object(pressure, "read_pressure"))

        def sample(now, value):
            clock.return_value = now
            read.return_value = ("cgroup", {"io": value, "memory": 0, "cpu": 1})
            monitor.sample({})
            return monitor.snapshot()["active"]

        self.assertFalse(sample(0, 22))
        self.assertFalse(sample(10, 12))
        self.assertFalse(sample(15, 22))
        self.assertTrue(sample(30, 22))
        self.assertTrue(sample(35, 3))
        self.assertTrue(sample(50, 4))
        self.assertFalse(sample(65, 5))
        self.assertFalse(sample(70, 16))
        self.assertTrue(sample(85, 16))
        clock.return_value = 101
        self.assertEqual(monitor.snapshot()["source"], "unavailable")
        self.assertIsNone(monitor.snapshot()["io"])
        self.assertFalse(monitor.snapshot()["active"])
        self.assertFalse(sample(102, 16))
        monitor.sample({"enabled": False})
        self.assertEqual(monitor.snapshot()["source"], "unavailable")

    def test_provider_precedes_waiting_consumer_and_cycles_do_not_deadlock(self):
        queue = RestartQueue()
        queue._waiting = {"client": ("client", {"db"}), "store": ("db", set())}
        self.assertEqual(queue._first(), "store")
        queue._preparing.add("store")
        self.assertIsNone(queue._first())
        queue._preparing.clear()
        queue._waiting["store"][1].add("client")
        self.assertEqual(queue._first(), "client")
        queue._waiting.clear()
        with patch("utils.restart_queue.time.monotonic", return_value=100):
            queue.run("store", "db", set(), lambda: True, lambda _: queue._busy)
            self.assertEqual(queue._next, 105)
            self.assertFalse(queue._busy)

    def test_late_provider_wins_unless_it_creates_a_cycle(self):
        for cycle in (False, True):
            with (
                self.subTest(cycle=cycle),
                ThreadPoolExecutor(max_workers=2) as workers,
            ):
                queue = RestartQueue()
                entered, release = Event(), Event()
                order = []

                def consumer_probe():
                    entered.set()
                    if not release.wait(3):
                        raise AssertionError("consumer probe never released")
                    return "client"

                consumer = workers.submit(
                    queue.run, "client", "client", {"db"}, consumer_probe, order.append
                )
                self.assertTrue(entered.wait(3))

                def provider_probe():
                    with queue._changed:
                        self.assertTrue(
                            queue._changed.wait_for(
                                lambda: "client" not in queue._preparing, timeout=3
                            )
                        )
                    return "store"

                provider = workers.submit(
                    queue.run,
                    "store",
                    "db",
                    {"client"} if cycle else set(),
                    provider_probe,
                    order.append,
                )
                with queue._changed:
                    self.assertTrue(
                        queue._changed.wait_for(
                            lambda: "store" in queue._waiting, timeout=3
                        )
                    )
                release.set()
                consumer.result(timeout=5)
                provider.result(timeout=5)
                self.assertEqual(
                    order, ["client", "store"] if cycle else ["store", "client"]
                )
                self.assertFalse(queue._waiting)
                self.assertFalse(queue._preparing)

    def test_crash_can_recover_during_probe_and_invalidate_its_failure(self):
        queue = RestartQueue()
        observed = []
        with patch("utils.restart_queue.time.monotonic", return_value=100) as clock:

            def prepare():
                self.assertFalse(queue._busy)
                if not observed:
                    queue.run("exited", "db", set(), lambda: True, lambda _: True)
                    observed.append("crash recovered")
                    clock.return_value = 106
                    return "failed"
                return "ready"

            queue.run("live", "consumer", {"db"}, prepare, observed.append)
            self.assertEqual(observed, ["crash recovered", "ready"])
            self.assertEqual(queue._next, 105)


class WatchdogTests(TestCase):
    def setUp(self):
        self.handler = object.__new__(ProcessHandler)
        self.enterContext(patch.object(self.handler, "_write_startup_state"))
        self.handler.init_attributes(Mock())
        self.handler.startup_complete_event.set()
        self.child = Mock(pid=42, returncode=None)
        self.child.poll.return_value = None
        self.handler.process_names["Example"] = self.child
        self.handler.processes[42] = dict(
            name="Example", process_obj=self.child, managed_service=True
        )
        self.state = self.handler._get_restart_state("Example")
        self.state.update(ready_at=1, started_monotonic=10)
        self.policy = {
            "enabled": True,
            "backoff_seconds": [5],
            "unhealthy_threshold": 2,
            "pressure": {"max_defer_seconds": 60},
        }
        self.handler._get_service_restart_policy = Mock(return_value=self.policy)
        self.handler._migration_blocks_auto_restart = Mock(return_value=False)
        self.handler._blocked_in_io = Mock(return_value=False)
        self.handler.stop_process = Mock(
            side_effect=lambda name, **kw: bool(self.handler.process_names.pop(name))
        )
        self.handler.start_process = Mock(return_value=(True, None))
        self.fail = {
            "status": "unhealthy",
            "reason": "Unavailable",
            "details": {"probe": "port"},
        }
        self.ok = {"status": "healthy", "reason": None}
        self.handler.get_process_health = Mock(return_value=self.fail)
        self.enterContext(
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            )
        )
        self.enterContext(
            patch(
                "utils.processes.CONFIG_MANAGER.find_key_for_process",
                return_value=(None, None),
            )
        )
        self.clock = self.enterContext(
            patch.object(pressure.time, "monotonic", return_value=100)
        )
        self.pressure = self.enterContext(
            patch.object(pressure, "pressure_snapshot", return_value={"active": False})
        )
        self.notify = self.enterContext(patch("utils.processes.notify_event"))

    def schedule(self):
        with patch("utils.processes.threading.Thread") as thread:
            self.handler._maybe_schedule_restart(
                "Example", "failed", expected=self.child
            )
            self.assertTrue(self.state["pending"])
            return thread.call_args.kwargs["target"]

    def observe(self, health=None, **kwargs):
        return self.handler._evaluate_observation(
            "Example", self.child, self.policy, health or self.fail, **kwargs
        )

    def test_exit_during_shutdown_policy_requeues_once_without_signal(self):
        self.handler.stop_process = ProcessHandler.stop_process.__get__(self.handler)
        self.handler._signal_process_group = Mock()

        def retire(_):
            self.assertNotIn(self.child.pid, self.handler._intentional_stop_pids)
            self.child.returncode = 1
            self.handler._retire_child(self.child.pid)
            return {}

        self.handler._get_shutdown_policy = Mock(side_effect=retire)
        worker = self.schedule()
        with (
            patch("utils.processes.time.sleep"),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
            ),
            patch("utils.processes.threading.Thread") as thread,
        ):
            worker()
            self.assertEqual(self.state["restart_attempts"], 0)
            self.assertTrue(self.state["pending"])
            thread.assert_called_once()
            thread.call_args.kwargs["target"]()
            thread.assert_called_once()
        self.handler._signal_process_group.assert_not_called()
        self.handler.start_process.assert_called_once_with("Example")
        self.assertFalse(self.state["pending"])
        self.assertTrue(self.state["awaiting_recovery"])
        self.assertEqual(self.state["restart_attempts"], 1)
        self.assertEqual(self.state["restart_failures"], 0)

    def test_io_block_immediately_before_signal_never_charges_budget(self):
        self.handler._blocked_in_io.side_effect = [False, True]
        self.handler.stop_process = ProcessHandler.stop_process.__get__(self.handler)
        self.handler._signal_process_group = Mock()
        self.state["awaiting_recovery"] = True
        with (
            patch("utils.processes.time.sleep"),
            patch(
                "utils.infinidysk_v2_fuse_tuning.cancel_fuse_tuning", return_value=True
            ),
        ):
            self.schedule()()
        self.assertEqual(self.handler._blocked_in_io.call_count, 2)
        self.handler._signal_process_group.assert_not_called()
        self.handler.start_process.assert_not_called()
        self.assertTrue(self.state["awaiting_recovery"])
        self.assertFalse(self.state["pending"])
        self.assertEqual(self.state["recent_attempts"], [])
        self.assertEqual(self.state["restart_attempts"], 0)
        self.assertEqual(self.state["restart_failures"], 0)
        self.assertIsNone(self.state["last_failure_reason"])
        self.notify.assert_not_called()

    def test_recovered_same_child_skips_stop_and_budget(self):
        self.state.update(unhealthy_count=1, awaiting_recovery=True)
        worker = self.schedule()
        self.handler.get_process_health.return_value = self.ok
        with patch("utils.processes.time.sleep") as delay:
            worker()
        delay.assert_called_once_with(5)
        self.handler.get_process_health.assert_called_once_with(
            "Example", 42, fresh=True
        )
        self.handler.stop_process.assert_not_called()
        self.handler.start_process.assert_not_called()
        self.assertFalse(self.state["pending"])
        self.assertIsNone(self.state["next_restart_time"])
        self.assertEqual(self.state["restart_attempts"], 0)
        self.assertEqual(self.state["restart_failures"], 0)
        self.assertEqual(self.state["restart_successes"], 1)
        self.assertEqual(self.state["unhealthy_count"], 0)

    def test_pending_or_inconclusive_never_counts(self):
        self.state["unhealthy_count"] = 1
        for details in (
            {"pending": True},
            {"probe": "application", "error_type": "Timeout"},
        ):
            self.assertFalse(self.observe({"status": "starting", "details": details}))
            self.assertEqual(self.state["unhealthy_count"], 1)
        self.assertIsNotNone(self.state["ready_at"])

    def test_replacement_same_pid_during_probe_cannot_be_stopped(self):
        def replace(*args, **kwargs):
            self.handler.process_names["Example"] = Mock(pid=42)
            return self.fail

        self.handler.get_process_health.side_effect = replace
        with patch("utils.processes.time.sleep"):
            self.schedule()()
        self.handler.stop_process.assert_not_called()
        self.handler.start_process.assert_not_called()
        self.assertFalse(self.state["pending"])

    def test_manual_stop_then_reenable_invalidates_work(self):
        worker = self.schedule()
        self.handler._set_restart_disabled("Example", True)
        self.handler._set_restart_disabled("Example", False)
        with patch("utils.processes.time.sleep"):
            worker()
        self.handler.stop_process.assert_not_called()
        self.handler.start_process.assert_not_called()

    def test_exhausted_budget_settles_failed_replacement_only_once(self):
        self.policy.update(max_restarts=1)
        self.state.update(
            awaiting_recovery=True, restart_attempts=1, recent_attempts=[100]
        )
        with (
            patch("utils.processes.time.time", return_value=120),
            patch("utils.processes.threading.Thread") as thread,
        ):
            for _ in range(2):
                self.assertFalse(self.observe())
                self.assertTrue(self.observe())
                self.handler._maybe_schedule_restart(
                    "Example", "not ready", expected=self.child
                )
            thread.assert_not_called()
        self.assertFalse(self.state["awaiting_recovery"])
        self.assertEqual(self.state["restart_failures"], 1)
        self.assertEqual(self.state["restart_attempts"], 1)
        self.assertEqual(self.state["recent_attempts"], [100])
        self.assertEqual(self.state["last_failure_reason"], "not ready")
        self.observe(self.ok)
        self.assertEqual(self.state["restart_successes"], 0)

    def test_recovery_after_pressure_clears_with_intermediate_failure(self):
        self.policy["unhealthy_threshold"] = 3
        self.pressure.return_value["active"] = True
        self.assertFalse(self.observe())
        self.pressure.return_value["active"] = False
        self.assertFalse(self.observe())
        self.assertFalse(self.observe(self.ok))
        self.assertFalse(self.observe(self.ok))
        self.assertEqual(self.state["recovery"]["state"], "recovered")
        self.assertEqual(
            [call.args[0] for call in self.notify.call_args_list],
            ["service.auto_restart.suppressed", "recovery"],
        )

    def test_deferral_rechecks_and_notifies_once(self):
        self.pressure.return_value["active"] = True
        self.assertFalse(self.observe())
        self.assertFalse(self.observe())
        stats = self.handler.get_restart_stats("Example")
        self.assertEqual(stats["recovery"]["state"], "deferred")
        self.assertIsNotNone(stats["recovery"]["deadline_at"])
        self.assertEqual(self.notify.call_count, 1)
        self.assertFalse(self.observe(self.ok))
        self.assertFalse(self.observe(self.ok))
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.state["recovery"]["state"], "recovered")
        self.assertNotIn("defer_until", self.state)
        self.assertEqual(self.state["restart_attempts"], 0)

    def test_oscillation_does_not_extend_deadline_or_ignore_threshold(self):
        self.pressure.return_value["active"] = True
        self.assertFalse(self.observe())
        self.assertEqual(self.state["defer_until"], 160)
        self.clock.return_value = 125
        self.pressure.return_value["active"] = False
        self.assertTrue(self.observe())
        self.pressure.return_value["active"] = True
        with patch("utils.processes.time.sleep"):
            self.schedule()()
        self.handler.stop_process.assert_not_called()
        self.assertEqual(self.state["defer_until"], 160)
        self.assertEqual(
            sum(
                call.args[0] == "service.auto_restart.suppressed"
                for call in self.notify.call_args_list
            ),
            1,
        )
        self.clock.return_value = 161
        self.assertFalse(self.observe())
        self.assertTrue(self.observe())
        self.assertEqual(self.state["recovery"]["state"], "escalated")

    def test_blocked_task_at_deadline_does_not_receive_signals(self):
        self.handler._blocked_in_io.return_value = True
        self.assertFalse(self.observe())
        self.clock.return_value = 200
        for _ in range(3):
            self.assertFalse(self.observe())
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.state["recovery"]["state"], "blocked")
        self.handler._blocked_in_io.return_value = False
        self.assertTrue(self.observe())

    def test_slow_start_then_recovery_or_timeout(self):
        self.state["ready_at"] = None
        self.policy["startup_budget_seconds"] = 120
        progress = {"status": "starting", "reason": "initializing"}
        self.assertFalse(self.observe(in_grace=True))
        self.assertFalse(self.observe(progress))
        self.assertEqual(self.state["defer_until"], 130)
        self.clock.return_value = 125
        self.assertFalse(self.observe())
        self.assertFalse(self.observe(self.ok))
        self.assertEqual(self.state["readiness_state"], "ready")
        self.state["ready_at"] = None
        self.clock.return_value = 131
        self.assertFalse(self.observe(progress))
        self.assertTrue(self.observe(progress))

    def test_confirmed_exit_during_deferral_skips_pressure(self):
        self.pressure.return_value["active"] = True
        self.assertFalse(self.observe())
        self.child.returncode = 1
        with patch("utils.processes.threading.Thread") as thread:
            self.handler._retire_child(42)
            worker = thread.call_args.kwargs["target"]
        with patch("utils.processes.time.sleep"):
            worker()
        self.handler.get_process_health.assert_not_called()
        self.handler.stop_process.assert_not_called()
        self.handler.start_process.assert_called_once_with("Example")

    def test_no_pressure_hung_child_restarts_once(self):
        self.assertFalse(self.observe())
        self.assertTrue(self.observe())
        with patch("utils.processes.time.sleep"):
            self.schedule()()
        self.handler.stop_process.assert_called_once_with(
            "Example", disable_restart=False, expected_process=self.child
        )
        self.handler.start_process.assert_called_once_with("Example")
        self.assertTrue(self.state["awaiting_recovery"])
        self.assertEqual(self.state["restart_attempts"], 1)
        self.assertFalse(self.state["pending"])
