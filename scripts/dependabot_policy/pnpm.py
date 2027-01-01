"""Conservative registry-only pnpm v9 graph comparison for the dashboard."""

import json
import re
from functools import lru_cache

import yaml

_FILES = {"package.json", "pnpm-lock.yaml"}
_SECTIONS = {"dependencies", "devDependencies"}
_VERSION = r"(?:0|[1-9][0-9]{0,9})(?:\.(?:0|[1-9][0-9]{0,9})){2}"
_PACKAGE = re.compile(
    rf"((?:@[a-z0-9][a-z0-9_.-]*/)?[a-z0-9][a-z0-9_.-]*)@({_VERSION}(?:-[\w.-]+)?)"
)


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(
            isinstance(key, str) and key not in result and key != "<<",
            "invalid or duplicate dependency key",
        )
        result[key] = value
    return result


_LOCK_FIELDS = {
    "lockfileVersion",
    "settings",
    "overrides",
    "importers",
    "packages",
    "snapshots",
}
_BLOCKED_METADATA = {"hasBin", "requiresBuild", "cpu", "os", "bundledDependencies"}


class _LockLoader(yaml.SafeLoader):
    """Disallow alias expansion, merge keys, tags and ambiguous YAML 1.1 scalars."""

    depth = 0
    nodes = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        self.depth += 1
        self.nodes += 1
        _require(
            self.depth <= 32
            and self.nodes <= 80000
            and not event.anchor
            and not event.tag,
            "unsupported pnpm structure",
        )
        node = super().compose_node(parent, index)
        self.depth -= 1
        if isinstance(node, yaml.ScalarNode):
            _require(
                node.tag == "tag:yaml.org,2002:str"
                or (
                    node.tag == "tag:yaml.org,2002:bool"
                    and node.value in {"true", "false"}
                ),
                "ambiguous pnpm scalar",
            )
        return node

    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep))


@lru_cache(maxsize=2)
def _lock(text):
    _require(0 < len(text) <= 1_000_000, "unexpected pnpm lock size")
    try:
        lock = yaml.load(text, Loader=_LockLoader)
    except (yaml.YAMLError, RecursionError, OverflowError, AttributeError) as exc:
        raise ValueError("invalid pnpm lock") from exc
    _require(
        isinstance(lock, dict)
        and lock.get("lockfileVersion") == "9.0"
        and set(lock) <= _LOCK_FIELDS
        and all(isinstance(lock.get(k, {}), dict) for k in ("settings", "overrides"))
        and all(
            isinstance(lock.get(k), dict) and lock[k]
            for k in ("importers", "packages", "snapshots")
        )
        and set(lock["importers"]) == {"."},
        "expected a single pnpm v9 importer",
    )
    for key, record in lock["packages"].items():
        _require(
            _PACKAGE.fullmatch(key) and isinstance(record, dict),
            "unsupported pnpm package ID",
        )
        source = record.get("resolution")
        _require(
            isinstance(source, dict)
            and set(source) == {"integrity"}
            and isinstance(source["integrity"], str)
            and re.fullmatch(r"sha512-[A-Za-z0-9+/]{85}[AQgw]==", source["integrity"]),
            "expected registry package with SHA-512 integrity",
        )
    return lock


def artifact_hashes(lock_text: str, name: str, version: str) -> set[str]:
    """Return only the canonical SRI of the selected locked registry release."""
    _require(
        isinstance(lock_text, str)
        and isinstance(name, str)
        and isinstance(version, str)
        and _PACKAGE.fullmatch(f"{name}@{version}"),
        "invalid registry lookup",
    )
    record = _lock(lock_text)["packages"].get(f"{name}@{version}")
    _require(record, "missing pnpm registry artifact")
    return {record["resolution"]["integrity"]}


def _manifest(text, lock):
    _require(0 < len(text) <= 128000, "unexpected package.json size")
    try:
        package = json.loads(text, object_pairs_hook=_unique)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid package.json") from exc
    importer = lock["importers"]["."]
    _require(
        isinstance(package, dict)
        and isinstance(importer, dict)
        and set(importer) == package.keys() & _SECTIONS,
        "unexpected pnpm importer",
    )
    direct = {}
    for section in _SECTIONS:
        entries = importer.get(section, {})
        specs = package.pop(section, {})
        _require(
            isinstance(specs, dict)
            and isinstance(entries, dict)
            and specs.keys() == entries.keys(),
            "manifest and importer differ",
        )
        for name, spec in specs.items():
            item = entries[name]
            _require(
                name not in direct
                and isinstance(item, dict)
                and set(item) == {"specifier", "version"}
                and spec == item["specifier"]
                and isinstance(spec, str)
                and isinstance(item["version"], str),
                "ambiguous direct dependency",
            )
            ref = f"{name}@{item['version']}"
            _require(ref in lock["snapshots"], "missing direct snapshot")
            version = item["version"].partition("(")[0]
            _require(
                re.fullmatch(rf"[~^]?{_VERSION}", spec)
                and re.fullmatch(_VERSION, version),
                "unsupported dependency specifier",
            )
            floor = spec.lstrip("~^")
            low = tuple(map(int, floor.split(".")))
            actual = tuple(map(int, version.split(".")))
            fixed = 2 if spec.startswith("~") else (1 if low[0] else 2 if low[1] else 3)
            _require(
                actual == low
                or (spec != floor and actual > low and actual[:fixed] == low[:fixed]),
                "resolution outside manifest range",
            )
            direct[name] = (section, spec, ref)
    return json.dumps(package, sort_keys=True, allow_nan=False), direct


def _versions(old, new):
    removed = old.keys() - new.keys()
    added = new.keys() - old.keys()

    def index(keys):
        pairs = [key.rsplit("@", 1) for key in sorted(keys)]
        _require(
            len(dict(pairs)) == len(pairs), "multiple versions changed for one package"
        )
        return dict(pairs)

    previous, current = index(removed), index(added)
    _require(
        previous and previous.keys() == current.keys(),
        "package additions, removals or no version changes",
    )
    _require(
        all(old[k] == new[k] for k in old.keys() & new.keys()),
        "same-version artifact or metadata changed",
    )
    changes = []
    for name, before in previous.items():
        after = current[name]
        _require(
            re.fullmatch(_VERSION, before) and re.fullmatch(_VERSION, after),
            "prerelease update requires review",
        )
        left, right = old[f"{name}@{before}"], new[f"{name}@{after}"]
        _require(
            {k: v for k, v in left.items() if k != "resolution"}
            == {k: v for k, v in right.items() if k != "resolution"}
            and not any(k in right for k in _BLOCKED_METADATA),
            "executable, platform or changed package metadata",
        )
        changes.append((name, before, after))
    return changes


def classify(
    repo: str, before: dict[str, str], after: dict[str, str]
) -> list[tuple[str, str, str]]:
    """Report every changed version, provided the old graph explains the new one."""
    _require(
        repo == "dmbdb"
        and all(
            isinstance(files, dict)
            and set(files) == _FILES
            and all(isinstance(v, str) for v in files.values())
            for files in (before, after)
        ),
        "expected dashboard manifest and lock",
    )
    old, new = (_lock(files["pnpm-lock.yaml"]) for files in (before, after))
    meta, direct = _manifest(before["package.json"], old)
    candidate, updated = _manifest(after["package.json"], new)
    _require(
        meta == candidate
        and direct.keys() == updated.keys()
        and all(old.get(k) == new.get(k) for k in ("settings", "overrides")),
        "manifest or lock policy changed",
    )
    changes = _versions(old["packages"], new["packages"])
    moves = {f"{name}@{a}": f"{name}@{b}" for name, a, b in changes}

    # pnpm repeats peer-qualified IDs in importer versions, snapshot keys
    # and dependency edges. Rewrite exact tokens, never version substrings.
    def translate(ref):
        return re.sub(r"[^()]+", lambda m: moves.get(m[0], m[0]), ref)

    roots = set()
    for name, (section, spec, ref) in direct.items():
        target, rule, next_ref = updated[name]
        _require(
            section == target and translate(ref) == next_ref,
            "unexplained direct dependency change",
        )
        if ref.partition("(")[0] in moves:
            roots.add(ref)
        if rule != spec:
            operator = spec[0] if spec[0] in "^~" else ""
            _require(
                ref in roots
                and rule == operator + next_ref.partition("(")[0].rsplit("@", 1)[1],
                "unexpected manifest range change",
            )

    snapshots = old["snapshots"]
    graph = {}
    expected = {}
    for ref, record in snapshots.items():
        _require(
            ref.partition("(")[0] in old["packages"] and isinstance(record, dict),
            "invalid snapshot",
        )
        graph[ref] = []
        mapped = record.copy()
        for section in ("dependencies", "optionalDependencies"):
            if section not in record:
                continue
            _require(isinstance(record[section], dict), "invalid snapshot dependencies")
            mapped[section] = {}
            for name, value in record[section].items():
                edge = f"{name}@{value}"
                _require(
                    isinstance(value, str) and edge in snapshots,
                    "invalid snapshot reference",
                )
                graph[ref].append(edge)
                mapped[section][name] = translate(edge)[len(name) + 1 :]
        expected[translate(ref)] = mapped
    _require(
        len(expected) == len(snapshots) and expected == new["snapshots"],
        "independent dependency graph change",
    )
    visited = set()
    while roots:
        ref = roots.pop()
        if ref not in visited:
            visited.add(ref)
            roots.update(graph[ref])
    _require(
        moves.keys() <= {ref.partition("(")[0] for ref in visited},
        "unrelated or purely transitive change",
    )
    return changes
