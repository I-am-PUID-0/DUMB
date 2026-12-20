import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api.routers import health, metrics, seerr_sync, websocket_metrics, websocket_status
from utils.metrics import MetricsCollector


class ApiResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_clear_cannot_mutate_state_during_backup(self):
        from contextlib import nullcontext

        with (
            patch(
                "utils.installation_backup.installation_persistence_work",
                return_value=nullcontext(False),
            ),
            patch.object(seerr_sync, "clear_sync_failures") as clear,
            self.assertRaises(seerr_sync.HTTPException) as caught,
        ):
            await seerr_sync.clear_failed_requests(None)
        self.assertEqual(caught.exception.status_code, 409)
        clear.assert_not_called()

    def test_cgroup_counter_and_baseline_share_one_critical_section(self):
        collector = MetricsCollector(Mock(), Mock())
        samples = iter([1.0, 2.0])

        def read_usage():
            self.assertTrue(collector._cgroup_cpu_lock.locked())
            return next(samples)

        with (
            patch.object(collector, "_read_cgroup_cpu_usage", read_usage),
            patch.object(collector, "_read_cgroup_cpu_limit", return_value=2),
            patch.object(collector, "_read_cgroup_memory", return_value=(1, 10)),
            patch.object(collector, "_read_cgroup_io", return_value={}),
            patch.object(
                collector, "_primary_filesystem_aliases", return_value=({}, {})
            ),
            patch("utils.metrics.time", Mock(time=Mock(side_effect=[10, 12]))),
        ):

            def sample():
                return collector._collect_system_metrics_cgroup(
                    "container",
                    filesystems=[{}],
                    net_io={"sent_bytes": 0},
                    network_interfaces=[{}],
                )["cpu_percent"]

            self.assertIsNone(sample())
            self.assertEqual(sample(), 25.0)
        self.assertFalse(collector._cgroup_cpu_lock.locked())

    async def test_blocking_probes_run_outside_the_event_loop(self):
        owner = threading.get_ident()
        calls = {}

        def probe(name, result):
            def run(*args, **kwargs):
                calls[name] = threading.get_ident()
                return result

            return run

        collector = SimpleNamespace(
            snapshot=probe("metrics", {}),
            database_health=SimpleNamespace(snapshot=probe("database", {})),
        )
        manager = AsyncMock()
        manager.send.return_value = False
        socket = SimpleNamespace(query_params={"health": "true", "bootstrap": "true"})
        state = SimpleNamespace(get_running_status_snapshot=probe("status", []))
        with (
            patch.object(
                health.subprocess, "run", probe("health", SimpleNamespace(returncode=0))
            ),
            patch.object(seerr_sync, "_seerr_req", probe("seerr", {})),
            patch.object(metrics, "CONFIG_MANAGER", SimpleNamespace(config={})),
            patch.object(websocket_metrics, "_latest_snapshot", None),
        ):
            await health.health_check()
            await metrics.get_metrics_snapshot(collector)
            await metrics.get_database_health(False, None, collector)
            await seerr_sync.test_seerr_sync_connection(
                seerr_sync.SeerrSyncTestRequest(
                    url="https://example.invalid", api_key="test"
                )
            )
            await websocket_status.websocket_status(socket, state, manager)
            collector.snapshot = probe("bootstrap", {})
            await websocket_metrics.websocket_metrics(
                socket, collector, Mock(read=Mock(return_value=([], False))), manager
            )
        self.assertEqual(
            set(calls),
            {"health", "metrics", "database", "seerr", "status", "bootstrap"},
        )
        self.assertEqual([key for key, thread in calls.items() if thread == owner], [])

    async def test_slow_health_check_allows_other_tasks_to_progress(self):
        loop = asyncio.get_running_loop()
        release = threading.Event()

        def wait_for_loop(*args, **kwargs):
            loop.call_soon_threadsafe(release.set)
            return SimpleNamespace(
                returncode=0 if release.wait(2) else 1, stderr="blocked"
            )

        with patch.object(health.subprocess, "run", wait_for_loop):
            self.assertEqual(await health.health_check(), {"status": "healthy"})
