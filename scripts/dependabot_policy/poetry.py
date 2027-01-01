"""Classify the small subset of Poetry updates the trusted runner can prove."""

import hashlib
import json
import operator
import re
import tomllib


def _name(value):
    if not re.fullmatch(r"[A-Za-z0-9]+(?:[-_.]+[A-Za-z0-9]+)*", value):
        raise ValueError("Invalid distribution name")
    return re.sub(r"[-_.]+", "-", value).lower()


def _lock(text):
    lock = tomllib.loads(text)
    if set(lock) != {"package", "metadata"} or not isinstance(lock["package"], list):
        raise ValueError("Unexpected lock layout")
    packages = {}
    for row in lock["package"]:
        name = _name(row["name"])
        if name in packages or "source" in row:
            raise ValueError("Duplicate or non-index distribution")
        packages[name] = row
    return packages, lock["metadata"]


def _files(package):
    version = package["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version, re.ASCII):
        raise ValueError("Expected a stable three-part release")
    pattern = re.compile(
        rf"([A-Za-z0-9_.-]+)-{re.escape(version)}"
        r"(?:\.tar\.gz|\.zip|-(?:[0-9]\w*-)?[\w.]+-[\w.]+-[\w.]+\.whl)",
        re.ASCII,
    )
    result = {}
    for entry in package["files"]:
        filename, digest = entry["file"], entry["hash"]
        match = pattern.fullmatch(filename)
        if (
            set(entry) != {"file", "hash"}
            or not match
            or ".." in filename
            or _name(match[1]) != _name(package["name"])
            or filename in result
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
        ):
            raise ValueError("Unexpected distribution artifact")
        result[filename] = digest
    if not result:
        raise ValueError("Missing distribution artifacts")
    return result


def artifact_hashes(lock_text: str, name: str, version: str) -> dict[str, str]:
    """Return the locked names and sha256: values for a separate registry check."""
    try:
        package = _lock(lock_text)[0][_name(name)]
        if package["version"] != version:
            raise ValueError("Requested version differs from the lock")
        return _files(package)
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Malformed Poetry artifact data") from exc


def _content_hash(project):
    # Poetry 2.1 lock format, for the PEP 621 projects in these two repos.
    poetry = project.get("tool", {}).get("poetry", {})
    keys = {"dependencies", "source", "extras", "dev-dependencies", "group"}
    relevant = {
        "project": {
            k: v
            for k, v in project["project"].items()
            if k in {"requires-python", "dependencies", "optional-dependencies"}
        },
        "tool": {"poetry": {k: v for k, v in poetry.items() if k in keys}},
    }
    if project.get("dependency-groups"):
        relevant["dependency-groups"] = project["dependency-groups"]
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()


def _roots(project):
    roots = {}
    poetry = project.get("tool", {}).get("poetry", {})
    groups = [poetry.get("dependencies", {})]
    groups.extend(g["dependencies"] for g in poetry.get("group", {}).values())
    for group in groups:
        for name, spec in group.items():
            if name != "python":
                if _name(name) in roots:
                    raise ValueError("Multiple constraints for the same distribution")
                roots[_name(name)] = spec["version"] if isinstance(spec, dict) else spec
    for requirement in project["project"].get("dependencies", []):
        match = re.fullmatch(r"([\w.-]+) \(([^()]+)\)", requirement)
        if not match or _name(match[1]) in roots:
            raise ValueError("Unsupported direct dependency")
        roots[_name(match[1])] = match[2]
    return roots


def _version(text):
    return tuple(int(part) for part in text.split("."))


def _allows(spec, value):
    """Deliberately reject experimental or compound constraint syntax."""
    if spec == "*":
        return True
    version = _version(value)
    if spec.startswith("^"):
        prior = _version(spec[1:])
        prefix = next((i + 1 for i, part in enumerate(prior) if part), len(prior))
        return version >= prior and version[:prefix] == prior[:prefix]
    for clause in spec.split(","):
        match = re.fullmatch(r"(>=|<=|<|>|!=|==|)([0-9]+(?:\.[0-9]+){0,2})", clause)
        if not match:
            return False
        op, bound = match.groups()
        compare = {
            "": operator.eq,
            "==": operator.eq,
            "!=": operator.ne,
            "<=": operator.le,
            ">=": operator.ge,
            "<": operator.lt,
            ">": operator.gt,
        }
        if not compare[op](version, (*_version(bound), 0, 0)[:3]):
            return False
    return True


def _validate_manifest(before, after, spec, name, old, new):
    if before == after:
        if not _allows(spec, new):
            raise ValueError("Locked release conflicts with the manifest")
        return
    revised = spec.replace(old, new, 1)
    if (
        not re.fullmatch(
            r"(?:\^|>=|==|)" + re.escape(old) + r"(?:,<\d+\.\d+(?:\.\d+)?)?", spec
        )
        or before.count(spec) != 1
        or before.replace(spec, revised) != after
        or _roots(tomllib.loads(after))[name] != revised
        or not _allows(revised, new)
        or (spec.startswith("^") and not _allows(spec, new))
    ):
        raise ValueError("Manifest changes beyond the updated requirement")


def _fixed(row, changed):
    exclude = (
        {"version", "files", "dependencies", "python-versions"} if changed else set()
    )
    return json.dumps(
        {k: v for k, v in row.items() if k not in exclude}, sort_keys=True
    )


def _validate_release(prior, row):
    _files(prior)
    _files(row)
    if row.get("python-versions") != prior.get("python-versions"):
        old = re.fullmatch(r">=3\.([0-9]+)", prior["python-versions"])
        new = re.fullmatch(r">=3\.([0-9]+)", row["python-versions"])
        if not old or not new or not (int(old[1]) <= int(new[1]) <= 11):
            raise ValueError("Unsupported Python requirement change")


def _classify(repo, before, after):
    required = {"pyproject.toml", "poetry.lock"}
    if (
        repo not in {"DUMB", "DUMB_docs"}
        or set(before) != required
        or set(after) != required
    ):
        raise ValueError("Unexpected Poetry project or file set")
    old, metadata = _lock(before["poetry.lock"])
    new, updated = _lock(after["poetry.lock"])
    manifest = tomllib.loads(before["pyproject.toml"])
    candidate = tomllib.loads(after["pyproject.toml"])
    if (
        old.keys() != new.keys()
        or metadata["lock-version"] != "2.1"
        or metadata["content-hash"] != _content_hash(manifest)
        or updated != {**metadata, "content-hash": _content_hash(candidate)}
    ):
        raise ValueError("Package set or Poetry lock metadata changed unexpectedly")
    changed = {name for name in old if old[name]["version"] != new[name]["version"]}
    roots = _roots(manifest)
    direct = changed.intersection(roots)
    if len(direct) != 1:
        raise ValueError("Expected one changed direct dependency")
    root = direct.pop()
    _validate_manifest(
        before["pyproject.toml"],
        after["pyproject.toml"],
        roots[root],
        root,
        old[root]["version"],
        new[root]["version"],
    )
    edges = {name: set() for name in changed}
    for name, prior in old.items():
        row = new[name]
        if _fixed(row, name in changed) != _fixed(prior, name in changed):
            raise ValueError("Unrelated Poetry lock metadata changed")
        if name in changed:
            _validate_release(prior, row)
        deps = prior.get("dependencies", {})
        current = row.get("dependencies", {})
        if deps.keys() != current.keys():
            raise ValueError("Dependency graph changed")
        for raw, spec in deps.items():
            child = _name(raw)
            if json.dumps(spec, sort_keys=True) == json.dumps(
                current[raw], sort_keys=True
            ):
                if child in changed and not _allows(spec, new[child]["version"]):
                    raise ValueError("New version violates another locked requirement")
                continue
            if (
                name not in changed
                or child not in changed
                or spec != old[child]["version"]
                or current[raw] != new[child]["version"]
            ):
                raise ValueError("Only corresponding exact dependency pins may change")
            edges[name].add(child)
    # Conservative: no extra version bumps unrelated to the direct update.
    seen = set()
    pending = {root}
    while pending:
        name = pending.pop()
        seen.add(name)
        pending.update(edges[name] - seen)
    if changed != seen:
        raise ValueError("Unrelated transitive release changed")
    return [
        (n, old[n]["version"], new[n]["version"])
        for n in [root, *sorted(changed - {root})]
    ]


def classify(
    repo: str, before: dict[str, str], after: dict[str, str]
) -> list[tuple[str, str, str]]:
    """Compare trusted snapshots as data only. Unknown shapes require review."""
    try:
        return _classify(repo, before, after)
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError("Malformed Poetry input") from exc
