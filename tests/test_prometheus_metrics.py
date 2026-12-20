import unittest

from prometheus_client.parser import text_string_to_metric_families

from utils.prometheus_metrics import render_prometheus_system_metrics


class PrometheusSystemMetricsTests(unittest.TestCase):
    def test_exports_aggregate_metrics_without_sensitive_details(self):
        system = {
            "scope": "host",
            "cpu_percent": 12.5,
            "cpu_count": 4,
            "load_avg": [0.1, 0.2, 0.3],
            "mem": {"total": 1000, "used": 400, "percent": 40.0},
            "swap": {"total": 500, "used": 50, "percent": 10.0},
            "disk": {
                "total": 2000,
                "used": 1000,
                "free": 1000,
                "percent": 50.0,
                "path": "/private/volume",
                "mount_point": "/mnt/private-media",
                "fs_type": "private-fs-type",
            },
            "inode": {"percent": 25.0, "path": "/private/inodes"},
            "disk_io": {
                "read_bytes": 1234,
                "write_bytes": 5678,
                "read_count": 8,
                "write_count": 0,
            },
            "net_io": {
                "sent_bytes": 100,
                "recv_bytes": 200,
                "sent_packets": 3,
                "recv_packets": 4,
                "errors_in": 1,
            },
            "network_interfaces": [{"name": "private-interface-name"}],
            "boot_time": 1,
            "container_start_time": 2,
            "dumb_managed": [{"pid": 998877, "name": "private-process-name"}],
            "database_health": {"services": ["private-database-name"]},
            "plex_status": {"sessions": ["private-plex-session"]},
        }

        output = render_prometheus_system_metrics(system).decode("utf-8")
        families = list(text_string_to_metric_families(output))

        self.assertTrue(families)
        self.assertNotIn("_created", output)
        self.assertIn("dumb_system_cpu_usage_percent 12.5", output)
        self.assertIn('dumb_system_scope{scope="host"} 1.0', output)
        self.assertIn('dumb_system_memory_bytes{state="total"} 1000.0', output)
        self.assertIn(
            'dumb_system_disk_io_bytes_total{direction="read"} 1234.0', output
        )
        self.assertIn(
            'dumb_system_disk_io_operations_total{direction="write"} 0.0', output
        )
        self.assertIn(
            'dumb_system_network_io_bytes_total{direction="received"} 200.0', output
        )
        self.assertIn('dumb_system_network_errors_total{direction="in"} 1.0', output)
        self.assertIn('dumb_system_load_average{period="15m"} 0.3', output)
        for private_detail in (
            "/private/volume",
            "/mnt/private-media",
            "private-fs-type",
            "private-interface-name",
            "998877",
            "private-process-name",
            "private-database-name",
            "private-plex-session",
        ):
            self.assertNotIn(private_detail, output)
        self.assertNotIn("process_", output)
        self.assertNotIn("python_info", output)

    def test_skips_missing_or_non_finite_samples(self):
        output = render_prometheus_system_metrics(
            {
                "cpu_percent": None,
                "cpu_count": float("inf"),
                "mem": {"total": 100, "used": float("nan")},
                "net_io": {"sent_bytes": -1},
            }
        ).decode("utf-8")

        self.assertNotIn("dumb_system_cpu_usage_percent", output)
        self.assertNotIn("dumb_system_cpu_cores", output)
        self.assertNotIn('state="used"', output)
        self.assertNotIn('direction="sent"', output)


if __name__ == "__main__":
    unittest.main()
