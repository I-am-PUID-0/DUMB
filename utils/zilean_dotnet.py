"""Compatibility helpers for building the unmaintained Zilean source tree."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as safe_xml
from defusedxml.common import DefusedXmlException

ZILEAN_TARGET_FRAMEWORK = "net10.0"
KUBERNETES_CLIENT_MIN_VERSION = "17.0.14"
OPENTELEMETRY_MIN_VERSION = "1.15.3"
WASM_SERVER_MIN_VERSION = "10.0.16"
YAMLDOTNET_MIN_VERSION = "18.1.2"
_PROJECT_FILE_SUFFIXES = {".csproj", ".props", ".targets"}
_TARGET_FRAMEWORK_ELEMENT = re.compile(
    r"(<TargetFrameworks?>)(.*?)(</TargetFrameworks?>)", re.DOTALL
)


def _retarget_framework_list(value: str) -> tuple[str, bool]:
    changed = False
    frameworks = []
    for framework in value.split(";"):
        stripped = framework.strip()
        retargeted = re.sub(r"^net9\.0(?=$|-)", ZILEAN_TARGET_FRAMEWORK, stripped)
        changed = changed or retargeted != stripped
        if retargeted and retargeted not in frameworks:
            frameworks.append(retargeted)
    return ";".join(frameworks), changed


def retarget_zilean_to_net10(source_dir: str | Path) -> list[Path]:
    """Retarget Zilean's .NET 9 projects and require a .NET 10 target.

    Forks already targeting .NET 10 are left untouched. A fork with neither a
    .NET 9 nor .NET 10 target is rejected because DUMB's final image only ships
    the .NET 10 runtime.
    """

    source_path = Path(source_dir)
    if not source_path.is_dir():
        raise ValueError(f"Zilean source directory does not exist: {source_path}")

    project_files = sorted(
        path
        for path in source_path.rglob("*")
        if path.is_file() and path.suffix.lower() in _PROJECT_FILE_SUFFIXES
    )
    if not project_files:
        raise ValueError(f"No Zilean project files found under {source_path}")

    changed_files = []
    discovered_frameworks = set()
    for project_file in project_files:
        content = project_file.read_text(encoding="utf-8")
        file_changed = False

        def replace_frameworks(match: re.Match[str]) -> str:
            nonlocal file_changed
            replacement, changed = _retarget_framework_list(match.group(2))
            file_changed = file_changed or changed
            discovered_frameworks.update(replacement.split(";"))
            return f"{match.group(1)}{replacement}{match.group(3)}"

        updated = _TARGET_FRAMEWORK_ELEMENT.sub(replace_frameworks, content)
        if file_changed:
            project_file.write_text(updated, encoding="utf-8")
            changed_files.append(project_file)

    if ZILEAN_TARGET_FRAMEWORK not in discovered_frameworks:
        frameworks = ", ".join(sorted(filter(None, discovered_frameworks))) or "none"
        raise ValueError(
            "Zilean source does not target net9.0 or net10.0; "
            f"found target frameworks: {frameworks}"
        )
    if any(framework.startswith("net9.0") for framework in discovered_frameworks):
        raise ValueError(
            "Zilean source still contains a net9.0 target after retargeting"
        )

    return changed_files


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _ensure_package_version(project: ET.Element, package: str, minimum: str) -> bool:
    # Attribute order, whitespace and the choice of quotes are immaterial
    # in MSBuild. Never count a commented example as a live declaration.
    entries = [
        entry
        for entry in project.iter("PackageVersion")
        if entry.get("Include", "").casefold() == package.casefold()
    ]
    if not entries:
        group = next(
            (g for g in project.findall("ItemGroup") if "Condition" not in g.attrib),
            None,
        )
        if group is None:
            group = ET.SubElement(project, "ItemGroup")
        ET.SubElement(group, "PackageVersion", Include=package, Version=minimum)
        return True

    changed = False
    for entry in entries:
        child = entry.find("Version")
        current = entry.get("Version") if child is None else child.text
        if not current or not re.fullmatch(r"\d+(?:\.\d+){1,3}", current.strip()):
            raise ValueError(f"Cannot verify the central version of {package}")
        if _version_key(current) < _version_key(minimum):
            if child is None:
                entry.set("Version", minimum)
            else:
                child.text = minimum
            changed = True
    return changed


def prepare_zilean_for_net10(source_dir: str | Path) -> list[Path]:
    """Apply DUMB's framework and minimum-safe dependency compatibility fixes."""

    source_path = Path(source_dir)
    changed_files = retarget_zilean_to_net10(source_path)
    packages_path = source_path / "Directory.Packages.props"
    if not packages_path.is_file():
        raise ValueError(f"Zilean package properties file is missing: {packages_path}")

    parser = safe_xml.DefusedXMLParser(
        target=ET.TreeBuilder(insert_comments=True, insert_pis=True), forbid_dtd=True
    )
    try:
        project = safe_xml.parse(packages_path, parser=parser).getroot()
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ValueError("Invalid Zilean Directory.Packages.props") from exc
    if project.tag != "Project":
        raise ValueError("Zilean Directory.Packages.props has no Project element")
    pin = project.find("PropertyGroup/CentralPackageTransitivePinningEnabled")
    if pin is None:
        properties = ET.Element("PropertyGroup")
        project.insert(0, properties)
        pin = ET.SubElement(properties, "CentralPackageTransitivePinningEnabled")
    changed = pin.text != "true"
    pin.text = "true"

    # Central transitive pinning also lifts the YAML parser pulled in by
    # KubernetesClient without adding an unnecessary direct dependency.
    for package, minimum in (
        ("KubernetesClient", KUBERNETES_CLIENT_MIN_VERSION),
        ("OpenTelemetry.Api", OPENTELEMETRY_MIN_VERSION),
        ("OpenTelemetry.Exporter.OpenTelemetryProtocol", OPENTELEMETRY_MIN_VERSION),
        ("Microsoft.AspNetCore.Components.WebAssembly.Server", WASM_SERVER_MIN_VERSION),
        ("YamlDotNet", YAMLDOTNET_MIN_VERSION),
    ):
        changed |= _ensure_package_version(project, package, minimum)

    if changed:
        ET.indent(project, space="  ")
        packages_path.write_text(
            ET.tostring(project, encoding="unicode") + "\n", encoding="utf-8"
        )
        if packages_path not in changed_files:
            changed_files.append(packages_path)
    return changed_files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", help="Extracted Zilean source directory")
    args = parser.parse_args()
    changed_files = prepare_zilean_for_net10(args.source_dir)
    print(
        f"Zilean targets {ZILEAN_TARGET_FRAMEWORK}; "
        f"prepared {len(changed_files)} source file(s)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
