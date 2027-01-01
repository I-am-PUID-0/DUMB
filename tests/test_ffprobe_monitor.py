import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from utils import ffprobe_monitor


class FfprobeMonitorAttemptBudgetTests(unittest.TestCase):
    def run_worker(
        self,
        candidates_by_cycle,
        times,
        max_pokes=2,
        min_poke=60,
        poke_side_effect=None,
        poke_durations=None,
    ):
        handler = SimpleNamespace(
            shutting_down=False,
            process_names={"Sonarr": SimpleNamespace(pid=1, poll=lambda: None)},
        )
        processes = [
            [SimpleNamespace(info=info) for info in cycle]
            for cycle in candidates_by_cycle
        ]
        cycle_count = len(processes)
        sleep_count = 0
        elapsed = 0
        attempt_times = []

        def clock():
            return times[sleep_count] + elapsed

        def timed_poke(cmd, **kwargs):
            nonlocal elapsed
            attempt_times.append(clock())
            elapsed += poke_durations.get(cmd[-1], 0)
            return SimpleNamespace(returncode=0)

        def finish_cycle(_interval):
            nonlocal sleep_count, elapsed
            sleep_count += 1
            elapsed = 0
            if sleep_count >= cycle_count:
                handler.shutting_down = True

        logger = Mock()
        config = {
            "sonarr": {"enabled": True},
            "dumb": {
                "ffprobe_monitor": {
                    "enabled": True,
                    "interval_sec": 1,
                    "min_process_age_sec": 30,
                    "min_poke_interval_sec": min_poke,
                    "poke_timeout_sec": 1,
                    "max_pokes_per_cycle": max_pokes,
                }
            },
        }
        with (
            patch.object(
                ffprobe_monitor, "CONFIG_MANAGER", SimpleNamespace(config=config)
            ),
            patch.object(
                ffprobe_monitor,
                "_collect_descendant_pids",
                return_value={
                    info["pid"] for cycle in candidates_by_cycle for info in cycle
                },
            ),
            patch.object(ffprobe_monitor, "_get_proc_state", return_value="D"),
            patch.object(
                ffprobe_monitor.psutil,
                "process_iter",
                side_effect=processes,
            ),
            patch.object(ffprobe_monitor.time, "time", side_effect=clock),
            patch.object(ffprobe_monitor.time, "sleep", side_effect=finish_cycle),
            patch.object(
                ffprobe_monitor.subprocess,
                "run",
                side_effect=(
                    timed_poke if poke_durations is not None else poke_side_effect
                ),
                return_value=SimpleNamespace(returncode=0),
            ) as run,
        ):
            ffprobe_monitor.ffprobe_monitor_worker(handler, logger)
        run.attempt_times = attempt_times
        return run, logger

    @staticmethod
    def candidate(pid, path, *, create_time=0, name="ffprobe", cmdline=None):
        return {
            "pid": pid,
            "name": name,
            "cmdline": cmdline or ["ffprobe", "-i", path],
            "create_time": create_time,
        }

    def test_timeout_and_launch_error_consume_cap_and_cooldown(self):
        cycle = [
            self.candidate(10, "A"),
            self.candidate(11, "A"),
            self.candidate(12, "B"),
            self.candidate(13, "C"),
        ]
        for error in (subprocess.TimeoutExpired("ffprobe", 1), OSError("launch")):
            with self.subTest(error=type(error).__name__):
                failed_run, logger = self.run_worker(
                    [cycle, cycle], [100, 110], poke_side_effect=error
                )
                self.assertEqual(
                    [call.args[0][-1] for call in failed_run.call_args_list],
                    ["A", "B", "C"],
                )
                self.assertEqual(logger.info.call_count, 1)  # monitor activation only
                self.assertEqual(logger.warning.call_count, 3)

    def test_nonzero_consumes_budget_and_logs_failure(self):
        cycle = [
            self.candidate(pid, path)
            for pid, path in enumerate(["A", "A", "B", "C"], 10)
        ]
        run, logger = self.run_worker(
            [cycle, cycle, cycle],
            [100, 110, 160],
            poke_side_effect=[
                SimpleNamespace(returncode=7),
                SimpleNamespace(returncode=0),
                SimpleNamespace(returncode=0),
                SimpleNamespace(returncode=0),
                SimpleNamespace(returncode=0),
            ],
        )
        self.assertEqual(
            [call.args[0][-1] for call in run.call_args_list], ["A", "B", "C", "A", "B"]
        )
        self.assertEqual(logger.warning.call_count, 1)
        self.assertEqual(logger.warning.call_args.args[-1], 7)
        self.assertEqual(logger.info.call_count, 5)

    def test_timestamp_zero_and_cycle_deduplication(self):
        cycle = [
            self.candidate(pid, path, create_time=-100)
            for pid, path in enumerate(["A", "A", "B", "C"], 10)
        ]
        run, _ = self.run_worker([cycle, cycle], [0, 10])
        self.assertEqual(
            [call.args[0][-1] for call in run.call_args_list], ["A", "B", "C"]
        )
        run, _ = self.run_worker([cycle], [100], min_poke=0)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["A", "B"])

    def test_cooldown_starts_at_each_attempt_not_at_cycle_start(self):
        a, b = self.candidate(10, "A"), self.candidate(11, "B")
        # A starts at t=100 and takes 30s; B starts at t=130, so
        # retrying B at t=160 or t=189 is still too early.
        run, logger = self.run_worker(
            [[a, b], [b], [b], [b]],
            [100, 160, 189, 190],
            poke_durations={"A": 30},
        )
        self.assertEqual(
            [call.args[0][-1] for call in run.call_args_list], ["A", "B", "B"]
        )
        self.assertEqual(run.attempt_times, [100, 130, 190])
        self.assertEqual(logger.info.call_count, 4)

    def test_skipped_candidates_do_not_consume_budget(self):
        cycle = [
            self.candidate(10, "young", create_time=100),
            self.candidate(11, "not-blocked"),
            self.candidate(12, "A"),
            self.candidate(13, "B"),
        ]
        # State varies by pid; only the first two are skipped before A and B.
        handler = SimpleNamespace(
            shutting_down=False,
            process_names={"Sonarr": SimpleNamespace(pid=1, poll=lambda: None)},
        )
        logger = Mock()
        cfg = {
            "sonarr": {"enabled": True},
            "dumb": {
                "ffprobe_monitor": {
                    "enabled": True,
                    "interval_sec": 1,
                    "min_process_age_sec": 30,
                    "min_poke_interval_sec": 60,
                    "max_pokes_per_cycle": 2,
                }
            },
        }
        processes = [SimpleNamespace(info=i) for i in cycle]

        def proc_state(pid):
            return "R" if pid == 11 else "D"

        with (
            patch.object(
                ffprobe_monitor, "CONFIG_MANAGER", SimpleNamespace(config=cfg)
            ),
            patch.object(
                ffprobe_monitor,
                "_collect_descendant_pids",
                return_value={10, 11, 12, 13},
            ),
            patch.object(ffprobe_monitor, "_get_proc_state", side_effect=proc_state),
            patch.object(
                ffprobe_monitor.psutil, "process_iter", return_value=processes
            ),
            patch.object(ffprobe_monitor.time, "time", return_value=100),
            patch.object(
                ffprobe_monitor.time,
                "sleep",
                side_effect=lambda _: setattr(handler, "shutting_down", True),
            ),
            patch.object(ffprobe_monitor.subprocess, "run") as run,
        ):
            ffprobe_monitor.ffprobe_monitor_worker(handler, logger)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["A", "B"])

    def test_path_can_be_retried_after_cooldown_and_success_logs_remain(self):
        cycle = [self.candidate(10, "A")]
        run, logger = self.run_worker([cycle, cycle], [100, 160], max_pokes=1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(logger.info.call_count, 3)  # activation and success per cycle


if __name__ == "__main__":
    unittest.main()
