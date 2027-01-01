"""The scan contract is shared with release and dependency automation."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class CodeQLWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/codeql.yml"
        cls.workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        cls.job = cls.workflow["jobs"]["analyze"]

    def test_scan_coverage_and_fork_boundary(self):
        events = self.workflow["on"]
        self.assertEqual(
            set(events), {"pull_request", "push", "schedule", "workflow_dispatch"}
        )
        for event in ("pull_request", "push"):
            self.assertEqual(set(events[event]["branches"]), {"dev", "master"})
            self.assertNotIn("paths", events[event])
            self.assertNotIn("paths-ignore", events[event])
        self.assertTrue(
            {"opened", "synchronize", "reopened", "ready_for_review", "labeled"}
            <= set(events["pull_request"]["types"])
        )
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(self.job["runs-on"], "ubuntu-latest")
        self.assertEqual(
            self.job["permissions"], {"contents": "read", "security-events": "write"}
        )
        self.assertNotIn("if", self.job)
        self.assertEqual(self.job["strategy"]["fail-fast"], "false")
        self.assertEqual(
            set(self.job["strategy"]["matrix"]["language"]),
            {"python", "actions", "javascript-typescript"},
        )
        self.assertEqual(self.job["name"], "Analyze (${{ matrix.language }})")

    def test_analyze_merge_checkout_without_building_the_project(self):
        checkout, migration, init, analyze = self.job["steps"]
        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertEqual(
            checkout["with"], {"fetch-depth": "2", "persist-credentials": "false"}
        )
        self.assertRegex(init["uses"], r"^github/codeql-action/init@[0-9a-f]{40}$")
        self.assertEqual(analyze["uses"], init["uses"].replace("/init@", "/analyze@"))
        self.assertEqual(
            init["with"], {"languages": "${{ matrix.language }}", "build-mode": "none"}
        )
        self.assertEqual(
            analyze["with"]["category"], "/language:${{ matrix.language }}"
        )
        self.assertEqual(
            analyze["with"]["upload"],
            "${{ steps.migration.outputs.upload || 'always' }}",
        )
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository",
            migration["if"],
        )

    def test_only_initial_migration_previews_and_unverified_base_fails(self):
        step = self.job["steps"][1]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "output"
            for base, entry, status, expected in (
                ("first", "", 0, "upload=never"),
                ("first", "existing", 0, ""),
                ("different", "", 0, None),
                ("first", "", 1, None),
            ):
                with self.subTest(base=base, entry=entry, status=status):
                    path.write_text("")
                    # Model the two read-only git calls without needing a real checkout.
                    fixture = """
git() {
    case "$1" in
        rev-parse) test "$2" = 'HEAD^1' && echo first ;;
        ls-tree) printf '%s' "$ENTRY"; return "$STATUS" ;;
        *) return 2 ;;
    esac
}
"""
                    run = subprocess.run(
                        ["bash", "-c", fixture + step["run"]],
                        cwd=temp,
                        env={
                            "PATH": os.defpath,
                            "BASE_SHA": base,
                            "ENTRY": entry,
                            "STATUS": str(status),
                            "GITHUB_OUTPUT": str(path),
                            "GITHUB_STEP_SUMMARY": str(Path(temp) / "summary"),
                        },
                        capture_output=True,
                        timeout=5,
                    )
                    self.assertEqual(run.returncode == 0, expected is not None)
                    self.assertEqual(path.read_text().strip(), expected or "")
