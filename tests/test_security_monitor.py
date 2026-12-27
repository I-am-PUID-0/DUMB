"""Run the monitoring suite with real FastAPI and Pydantic, not discovery stubs."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class SecurityIntegrationTests(unittest.TestCase):
    def test_monitoring_contracts(self):
        # Earlier tests replace sys.modules entries. Isolate the whole module,
        # including policy model construction, and never touch runtime auth.
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "unittest",
                    "-v",
                    "tests.support.security_monitor_cases",
                    "tests.support.security_storage_cases",
                ],
                cwd=Path(__file__).resolve().parents[1],
                env={
                    **os.environ,
                    "DUMB_AUTH_CONFIG_PATH": str(Path(tmp) / "users.json"),
                },
                text=True,
                capture_output=True,
                timeout=90,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test_api_privacy", result.stderr)
