import asyncio
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api.routers import health, metrics, seerr_sync, websocket_metrics, websocket_status
from utils.metrics import MetricsCollector


class ApiResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_history_reads_share_only_identical_inflight_work(self):
        manager = Mock()
        gate = asyncio.Event()

        async def read(*args, **kwargs):
            await gate.wait()
            return [], False

        with patch.object(metrics, "_history_request", side_effect=read) as request:
            tasks = [
                asyncio.create_task(
                    metrics._shared_history_read(manager, None, False, n)
                )
                for n in (10, 10, 20)
            ]
            await asyncio.sleep(0)
            tasks[0].cancel()
            gate.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertIsInstance(results[0], asyncio.CancelledError)
            self.assertEqual(results[1:], [([], False), ([], False)])
            self.assertEqual(request.await_count, 2)
            await metrics._shared_history_read(manager, None, False, 10)
            self.assertEqual(request.await_count, 3)

    async def test_dashboard_burst_shares_one_sample_until_expiry_or_backup(self):
        collector = MetricsCollector(Mock(), Mock())
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ) as hold,
            patch("utils.metrics.time", Mock(monotonic=Mock(return_value=10))) as clock,
            patch.object(
                collector,
                "_collect_snapshot",
                side_effect=lambda *args: {"paused": args[-1]},
            ) as scan,
        ):
            results = await asyncio.gather(
                *(metrics.get_metrics_snapshot(collector) for _ in range(4))
            )
            scan.assert_called_once()
            self.assertTrue(all(item is results[0] for item in results))
            collector.snapshot(database_details=False, database_refresh=True)
            collector.snapshot(external_limit=0, database_refresh=True)
            self.assertEqual(scan.call_count, 3)
            self.assertIs(collector.snapshot(), results[0])
            clock.monotonic.return_value = 10.5
            fresh = collector.snapshot()
            self.assertIsNot(fresh, results[0])
            hold.return_value = "backup"
            self.assertTrue(collector.snapshot()["paused"])
            hold.return_value = None
            self.assertIsNot(collector.snapshot(), fresh)
            self.assertEqual(scan.call_count, 6)

    async def test_snapshot_failure_releases_collection_lock(self):
        collector = MetricsCollector(Mock(), Mock())
        with (
            patch(
                "utils.installation_backup.installation_backup_blocker",
                return_value=None,
            ),
            patch.object(
                collector,
                "_collect_snapshot",
                side_effect=[RuntimeError(), {"ok": True}],
            ),
        ):
            with self.assertRaises(RuntimeError):
                collector.snapshot()
            self.assertFalse(collector._snapshot_lock.locked())
            self.assertEqual(collector.snapshot(), {"ok": True})

    async def test_publisher_tracks_active_intervals_and_stops_when_empty(self):
        ws = websocket_metrics
        slow, fast = object(), object()
        manager = Mock()
        collector = Mock()
        collector.snapshot.return_value = {}
        with (
            patch.object(ws, "_intervals", {}),
            patch.object(ws, "_publisher_task", None),
            patch.object(ws, "_publisher_wake", None),
        ):
            ws._subscribe(collector, manager, slow, 10)
            ws._subscribe(collector, manager, fast, 0.5)
            self.assertEqual(min(ws._intervals.values()), 0.5)
            ws._unsubscribe(fast)
            self.assertEqual(min(ws._intervals.values()), 10)
            try:
                async with asyncio.timeout(3):
                    while not manager.schedule_broadcast.called:
                        await asyncio.sleep(0.01)
                manager.schedule_broadcast.assert_called_once_with(
                    '{"type": "snapshot", "data": {}}', latest_only=True
                )
            finally:
                ws._unsubscribe(slow)
                await asyncio.wait_for(ws._publisher_task, 2)
            self.assertFalse(ws._intervals)

    async def test_clear_cannot_mutate_state_during_backup(self):
        from contextlib import nullcontext

        with (
            patch(
                "utils.installation_backup.installation_persistence_work",
                return_value=nullcontext(False),
            ),
            patch.object(seerr_sync, "clear_failed_sync_requests") as clear,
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

    async def test_status_shares_only_the_theme_from_ui_config(self):
        manager = AsyncMock()
        manager.send.return_value = False
        state = SimpleNamespace(get_running_processes=lambda: [])
        config = {
            "dumb": {
                "ui": {
                    "appearance_theme": "forest",
                    "sidebar": {"service_search": "private"},
                }
            }
        }
        with patch.object(
            websocket_status, "CONFIG_MANAGER", SimpleNamespace(config=config)
        ):
            await websocket_status.websocket_status(
                SimpleNamespace(query_params={}), state, manager
            )
        self.assertEqual(
            json.loads(manager.send.await_args.args[1]),
            {"type": "status", "running": [], "appearance_theme": "forest"},
        )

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
