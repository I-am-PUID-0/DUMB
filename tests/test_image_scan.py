"""The scan must not turn real package findings or scanner errors green."""

import copy
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import textwrap
import unittest

from scripts.verify_pip_inventory import ENVIRONMENTS, PIP, VENDOR, verified_boms

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/example/image@sha256:" + "f" * 64


def report():
    packages = []
    for i, env in enumerate(ENVIRONMENTS):
        layer = {"DiffID": f"sha256:{i:064x}"}
        packages.append(
            {
                "Name": "setuptools",
                "Version": VENDOR,
                "AnalyzedBy": "sbom",
                "Layer": layer,
                "Identifier": {"UID": str(i)},
            }
        )
        for name, version in (("pip", PIP), ("setuptools", "84.2.1")):
            packages.append(
                {
                    "Name": name,
                    "Version": version,
                    "AnalyzedBy": "python-pkg",
                    "Layer": layer,
                    "FilePath": (
                        f"{env}/lib/python3.11/site-packages/"
                        f"{name}-{version}.dist-info/METADATA"
                    ),
                }
            )
    finding = {
        "InstalledVersion": VENDOR,
        "PkgName": "setuptools",
        "PkgIdentifier": packages[0]["Identifier"],
        "Layer": packages[0]["Layer"],
        "VulnerabilityID": "CVE-2025-47273",
    }
    return {
        "ArtifactName": IMAGE,
        "ArtifactType": "container_image",
        "SchemaVersion": 2,
        "Results": [
            {"Type": "python-pkg", "Packages": packages, "Vulnerabilities": [finding]}
        ],
    }


class ImageScanTests(unittest.TestCase):
    def test_exact_inventory_only_allows_independent_rescan(self):
        data = report()
        self.assertEqual(
            set(verified_boms(data, IMAGE)),
            {
                f"{env}/lib/python3.11/site-packages/pip/_vendor/bom.cdx.json"
                for env in ENVIRONMENTS
            },
        )
        self.assertFalse(verified_boms(data, "unrelated"))
        for change in (
            {"PkgPath": "real/installed/package"},
            {"VulnerabilityID": "another-finding"},
            {"InstalledVersion": "70.3.1"},
            {"PkgIdentifier": {"UID": "other"}},
        ):
            candidate = copy.deepcopy(data)
            candidate["Results"][0]["Vulnerabilities"][0].update(change)
            self.assertFalse(verified_boms(candidate, IMAGE))
        data["Results"].append({"Type": "ubuntu", "Vulnerabilities": [{}]})
        self.assertFalse(verified_boms(data, IMAGE))

    def test_real_or_unfamiliar_distributions_are_not_exempt(self):
        for index, change in (
            (0, {"AnalyzedBy": "python-pkg"}),
            (0, {"FilePath": "other/METADATA"}),
            (1, {"Version": "26.3.2"}),
            (2, {"Version": "70.3.0"}),
            (2, {"Layer": {"DiffID": "sha256:" + "b" * 64}}),
        ):
            sample = report()
            sample["Results"][0]["Packages"][index].update(change)
            self.assertFalse(verified_boms(sample, IMAGE))
        sample = report()
        sample["Results"][0]["Packages"].pop()
        self.assertFalse(verified_boms(sample, IMAGE))

    def test_workflow_requires_successful_confirmation_and_never_logs_raw_data(self):
        workflow = (ROOT / ".github/workflows/image-scan.yml").read_text()
        start = workflow.index("          scan=(")
        body = textwrap.dedent(workflow[start:])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            scanner = root / "trivy"
            scanner.write_text(
                "#!/bin/bash\n"
                'echo "$*" >> calls\n'
                'echo "private diagnostic" >&2\n'
                'if [[ -f initial ]]; then exit "$CONFIRM"; fi\n'
                'touch initial; exit "$FIRST"\n'
            )
            scanner.chmod(0o700)
            for first, confirm, valid, expected in (
                (0, 1, False, 0),
                (1, 0, True, 1),
                (3, 0, False, 3),
                (3, 0, True, 0),
                (3, 3, True, 3),
                (3, 1, True, 1),
            ):
                with self.subTest(first=first, confirm=confirm, valid=valid):
                    (root / "initial").unlink(missing_ok=True)
                    (root / "calls").unlink(missing_ok=True)
                    (root / "full.json").write_text(
                        json.dumps(report()) if valid else "{"
                    )
                    result = subprocess.run(
                        ["/bin/bash", "-euc", body],
                        cwd=root,
                        env={
                            "PATH": os.environ["PATH"],
                            "GITHUB_WORKSPACE": str(ROOT),
                            "tmp": str(root),
                            "image": IMAGE,
                            "ARCH": "amd64",
                            "FIRST": str(first),
                            "CONFIRM": str(confirm),
                        },
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertNotIn(
                        "private diagnostic", result.stdout + result.stderr
                    )
                    calls = (root / "calls").read_text().splitlines()
                    self.assertNotIn("--skip-files", calls[0])
                    self.assertEqual(len(calls), 2 if first == 3 and valid else 1)
                    for command in calls:
                        self.assertIn("--severity HIGH,CRITICAL", command)
                        self.assertTrue(command.endswith(IMAGE))
                    if len(calls) == 2:
                        self.assertEqual(calls[1].count("--skip-files"), 4)
                        self.assertEqual(calls[1].count("/pip/_vendor/bom.cdx.json"), 4)
