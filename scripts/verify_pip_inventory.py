"""Verify the provenance of a specific pip SBOM attribution before a second scan.

pip 26.3.1 includes pkg_resources, not setuptools.package_index. Its vendor
BOM nevertheless names setuptools 70.3.0. Never exempt a package installation,
a different advisory, or a report containing any other finding. The caller
must still scan the very same image again without those four BOM files.
"""

import json
from pathlib import Path
import re
import sys

ENVIRONMENTS = ("venv", "cli_debrid/venv", "pgadmin/venv", "zilean/venv")
VENDOR = "70.3.0"
PIP = "26.3.1"


def verified_boms(report, image):
    """Return fixed, image-relative paths only when all evidence matches."""
    if (
        report.get("SchemaVersion") != 2
        or report.get("ArtifactType") != "container_image"
        or report.get("ArtifactName") != image
    ):
        return []
    results = report["Results"]
    python = [r for r in results if r.get("Type") == "python-pkg"]
    if len(python) != 1:
        return []
    findings = [(r, v) for r in results for v in r.get("Vulnerabilities", [])]
    if len(findings) != 1:
        return []
    result, finding = findings[0]
    if (
        result is not python[0]
        or finding.get("VulnerabilityID") != "CVE-2025-47273"
        or finding.get("PkgName") != "setuptools"
        or finding.get("InstalledVersion") != VENDOR
        or finding.get("PkgPath")
    ):
        return []

    # Require one real, patched distribution and one reviewed pip BOM in
    # each known environment. Unknown layouts and new pip releases need review.
    roots = {f"{env}/lib/python3.11/site-packages" for env in ENVIRONMENTS}
    installed = {}
    vendors = {}
    for pkg in result["Packages"]:
        name = pkg.get("Name")
        if name not in ("pip", "setuptools"):
            continue
        layer = pkg["Layer"]["DiffID"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", layer):
            return []
        version = pkg["Version"]
        if pkg.get("AnalyzedBy") == "sbom":
            if (
                name != "setuptools"
                or version != VENDOR
                or pkg.get("FilePath")
                or layer in vendors
            ):
                return []
            vendors[layer] = pkg["Identifier"]["UID"]
            continue
        if pkg.get("AnalyzedBy") != "python-pkg":
            return []
        if name == "pip":
            if version != PIP:
                return []
        elif not re.fullmatch(r"\d+\.\d+\.\d+", version) or tuple(
            map(int, version.split("."))
        ) < (78, 1, 1):
            return []
        suffix = f"/{name}-{version}.dist-info/METADATA"
        path = pkg["FilePath"]
        root = path.removesuffix(suffix)
        if root not in roots or not path.endswith(suffix) or (root, name) in installed:
            return []
        installed[root, name] = layer

    if len(vendors) != len(roots) or len(installed) != 2 * len(roots):
        return []
    for root in roots:
        if installed[root, "pip"] != installed[root, "setuptools"]:
            return []
    if {installed[root, "pip"] for root in roots} != vendors.keys():
        return []
    uid = finding["PkgIdentifier"]["UID"]
    if not uid or vendors.get(finding["Layer"]["DiffID"]) != uid:
        return []
    return [f"{root}/pip/_vendor/bom.cdx.json" for root in sorted(roots)]


if __name__ == "__main__":
    try:
        boms = verified_boms(json.loads(Path(sys.argv[1]).read_bytes()), sys.argv[2])
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        # Parse errors and unrecognised formats are not a clean result.
        sys.exit(1)
    if not boms:
        sys.exit(1)
    print(*boms, sep="\n")
