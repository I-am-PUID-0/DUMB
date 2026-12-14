import io
import unittest
from unittest.mock import patch

from utils import resource_limits


class ResourceLimitTests(unittest.TestCase):
    def cgroup_memory(self, files):
        def read(path, **_kwargs):
            if path not in files:
                raise FileNotFoundError(path)
            return io.StringIO(files[path])

        with patch("builtins.open", side_effect=read):
            return resource_limits._cgroup_available_memory_bytes()

    def test_v2_build_cache_does_not_artificially_exhaust_available_memory(self):
        gib = resource_limits.GIB
        self.assertEqual(
            self.cgroup_memory(
                {
                    "/sys/fs/cgroup/memory.max": str(8 * gib),
                    "/sys/fs/cgroup/memory.current": str(7 * gib),
                    "/sys/fs/cgroup/memory.stat": f"anon {gib}\nfile {6 * gib}\ninactive_file {6 * gib}\n",
                }
            ),
            7 * gib,
        )

    def test_v2_shared_and_active_file_pages_are_not_discounted(self):
        gib = resource_limits.GIB
        self.assertEqual(
            self.cgroup_memory(
                {
                    "/sys/fs/cgroup/memory.max": str(8 * gib),
                    "/sys/fs/cgroup/memory.current": str(7 * gib),
                    "/sys/fs/cgroup/memory.stat": f"file {6 * gib}\nshmem {4 * gib}\nactive_file {gib}\ninactive_file {gib}\n",
                }
            ),
            2 * gib,
        )

    def test_v1_uses_hierarchical_inactive_file_counter(self):
        gib = resource_limits.GIB
        self.assertEqual(
            self.cgroup_memory(
                {
                    "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(8 * gib),
                    "/sys/fs/cgroup/memory/memory.usage_in_bytes": str(7 * gib),
                    "/sys/fs/cgroup/memory/memory.stat": f"inactive_file {gib}\ntotal_inactive_file {5 * gib}\n",
                }
            ),
            6 * gib,
        )

    def test_unusable_cache_counters_keep_raw_usage_budget(self):
        gib = resource_limits.GIB
        for counter in (
            None,
            "file 100\n",
            "inactive_file -1\n",
            "inactive_file invalid\n",
            "inactive_file 1 2\n",
            "inactive_file 1\ninactive_file 2\n",
            "x" * 16385,
        ):
            with self.subTest(counter=counter[:40] if counter else counter):
                files = {
                    "/sys/fs/cgroup/memory.max": str(8 * gib),
                    "/sys/fs/cgroup/memory.current": str(7 * gib),
                }
                if counter is not None:
                    files["/sys/fs/cgroup/memory.stat"] = counter
                self.assertEqual(self.cgroup_memory(files), gib)

    def test_racing_cache_counters_cannot_exceed_cgroup_limit(self):
        self.assertEqual(
            self.cgroup_memory(
                {
                    "/sys/fs/cgroup/memory.max": "8192",
                    "/sys/fs/cgroup/memory.current": "4096",
                    "/sys/fs/cgroup/memory.stat": "inactive_file 16384\n",
                }
            ),
            8192,
        )

    def test_available_cpu_count_honors_affinity_and_cgroup(self):
        with (
            patch.object(
                resource_limits.multiprocessing, "cpu_count", return_value=128
            ),
            patch.object(
                resource_limits.os,
                "sched_getaffinity",
                return_value={0, 1, 2, 3},
            ),
            patch.object(resource_limits, "_cgroup_cpu_limit", return_value=2),
        ):
            self.assertEqual(resource_limits.available_cpu_count(), 2)

    def test_available_memory_uses_most_conservative_limit(self):
        with (
            patch.object(
                resource_limits,
                "_host_available_memory_bytes",
                return_value=64 * resource_limits.GIB,
            ),
            patch.object(
                resource_limits,
                "_cgroup_available_memory_bytes",
                return_value=6 * resource_limits.GIB,
            ),
        ):
            self.assertEqual(
                resource_limits.available_memory_bytes(), 6 * resource_limits.GIB
            )

    def test_preinstall_workers_scale_but_retain_safety_ceiling(self):
        self.assertEqual(
            resource_limits.preinstall_worker_count(
                20, cpu_count=128, memory_bytes=128 * resource_limits.GIB
            ),
            8,
        )
        self.assertEqual(
            resource_limits.preinstall_worker_count(
                20, cpu_count=4, memory_bytes=3 * resource_limits.GIB
            ),
            1,
        )

    def test_pnpm_concurrency_scales_with_resources(self):
        self.assertEqual(
            resource_limits.pnpm_concurrency(
                cpu_count=128, memory_bytes=128 * resource_limits.GIB
            ),
            (8, 16),
        )
        self.assertEqual(
            resource_limits.pnpm_concurrency(cpu_count=2, memory_bytes=512 * 1024**2),
            (1, 2),
        )


if __name__ == "__main__":
    unittest.main()
