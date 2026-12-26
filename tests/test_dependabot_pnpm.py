"""The lock graph is the input to the policy, not Dependabot's PR summary."""

import base64
import json
import unittest

import yaml

from scripts.dependabot_policy.pnpm import artifact_hashes, classify

LOCK = "pnpm-lock.yaml"


def integrity(n):
    return "sha512-" + base64.b64encode(bytes([n]) * 64).decode()


def fixture(ui="1.0.0", leaf="3.0.0", font="0.51.0", peer="2.0.0", spec="^1.0.0"):
    # The peer suffix repeats the same change in a snapshot and importer.
    specs = {"ui": spec, "theme": "^2.0.0", "@sample/font": "^0.51.0"}
    refs = {"ui": ui, "theme": f"{peer}(ui@{ui})", "@sample/font": font}
    direct = {n: {"specifier": rule, "version": refs[n]} for n, rule in specs.items()}
    packages = {
        f"{n}@{v}": {"resolution": {"integrity": integrity(i)}}
        for i, (n, v) in enumerate(
            (("ui", ui), ("theme", peer), ("@sample/font", font), ("parser", leaf))
        )
    }
    snaps = {
        "ui@" + ui: {"dependencies": {"parser": leaf}},
        "theme@" + refs["theme"]: {"dependencies": {"ui": ui}},
        "parser@" + leaf: {},
        "@sample/font@" + font: {},
    }
    lock = {
        "lockfileVersion": "9.0",
        "settings": {"autoInstallPeers": True},
        "overrides": {"thing": "1.0.0"},
        "importers": {".": {"dependencies": direct}},
        "packages": packages,
        "snapshots": snaps,
    }
    return {
        "package.json": json.dumps({"dependencies": specs}),
        LOCK: yaml.safe_dump(lock),
    }


class DashboardUpdates(unittest.TestCase):
    def setUp(self):
        self.base = fixture()
        self.patch = fixture(ui="1.0.1")

    def check_hold(self, after):
        with self.assertRaises(ValueError):
            classify("dmbdb", self.base, after)

    def test_direct_lock_only_and_peer_rekeys(self):
        self.assertEqual(
            classify("dmbdb", self.base, self.patch), [("ui", "1.0.0", "1.0.1")]
        )
        self.assertEqual(
            artifact_hashes(self.patch[LOCK], "ui", "1.0.1"), {integrity(0)}
        )
        with self.assertRaises(ValueError):
            artifact_hashes(self.patch[LOCK], "ui", "1.0.0")

    def test_group_returns_actual_direct_and_transitive_versions(self):
        group = fixture(ui="1.0.2", leaf="3.0.2", font="0.51.1", spec="^1.0.2")
        self.assertCountEqual(
            classify("dmbdb", self.base, group),
            [
                ("ui", "1.0.0", "1.0.2"),
                ("parser", "3.0.0", "3.0.2"),
                ("@sample/font", "0.51.0", "0.51.1"),
            ],
        )

    def test_unsupported_inputs(self):
        for after in (
            self.base,
            {},
            self.patch | {"extra": ""},
            {LOCK: self.patch[LOCK]},
            self.patch | {"package.json": '{"dependencies":{},"dependencies":{}}'},
            self.patch | {"package.json": "{"},
            self.patch | {"package.json": []},
            self.patch | {LOCK: None},
        ):
            self.check_hold(after)
        with self.assertRaises(ValueError):
            classify("other", self.base, self.patch)

    def test_malformed_or_ambiguous_yaml(self):
        text = self.patch[LOCK]
        for data in (
            "[",
            "[]",
            text + "settings: {}\n",
            text + "---\n{}\n",
            text + "other: &id [*id]\n",
            text + "x: !!str value\n",
            text.replace("autoInstallPeers: true", "autoInstallPeers: yes"),
            "[" * 40 + "]" * 40,
            "a" * 1_000_001,
        ):
            with self.subTest(size=len(data)):
                self.check_hold(self.patch | {LOCK: data})

    def test_hold_independent_transitive_moves_and_unrelated_changes(self):
        self.check_hold(fixture(leaf="3.0.1"))
        self.check_hold(fixture(font="0.51.1", leaf="3.0.1"))
        self.check_hold(fixture(ui="1.0.1", spec="~1.0.1"))
        self.check_hold(fixture(ui="1.0.1", spec="^1.2.0"))
        self.check_hold(fixture(ui="1.0.1", spec="^1.0.1-beta.1"))
        manifest = json.loads(self.patch["package.json"])
        for field in ("scripts", "pnpm", "packageManager", "engines"):
            self.check_hold(
                self.patch
                | {"package.json": json.dumps(manifest | {field: {"extra": "changed"}})}
            )

    def test_hold_graph_drift_and_source_changes(self):
        for kind in (
            "bad-hash",
            "simple-rewire",
            "specifier",
            "peer",
            "version",
            "edge",
            "optional",
            "metadata",
            "source",
            "integrity",
            "addition",
            "removal",
            "duplicate-version",
            "build",
            "override",
            "settings",
            "importer",
        ):
            lock = yaml.safe_load(self.patch[LOCK])
            root = lock["importers"]["."]["dependencies"]["ui"]
            packages = lock["packages"]
            snapshots = lock["snapshots"]
            match kind:
                case "bad-hash":
                    packages["ui@1.0.1"]["resolution"][
                        "integrity"
                    ] = "sha512-not-an-artifact"
                case "simple-rewire":
                    snapshots["ui@1.0.1"]["dependencies"] = {"@sample/font": "0.51.0"}
                case "specifier":
                    root["specifier"] = "^1.0.1"
                case "peer":
                    snapshots["theme@2.0.0(ui@1.0.0)"] = snapshots.pop(
                        "theme@2.0.0(ui@1.0.1)"
                    )
                case "version":
                    root["version"] = "file:folder"
                case "edge":
                    snapshots["ui@1.0.1"]["dependencies"]["parser"] = "3.0.1"
                case "optional":
                    snapshots["ui@1.0.1"]["optionalDependencies"] = {"theme": "2.0.0"}
                case "metadata":
                    packages["ui@1.0.1"]["engines"] = {"node": ">=26"}
                case "source":
                    packages["ui@1.0.1"]["resolution"][
                        "tarball"
                    ] = "https://example.invalid/archive"
                case "integrity":
                    packages["parser@3.0.0"]["resolution"]["integrity"] = integrity(9)
                case "addition":
                    packages["new@1.0.0"] = {"resolution": {"integrity": integrity(4)}}
                case "removal":
                    del packages["@sample/font@0.51.0"]
                case "duplicate-version":
                    packages["ui@1.0.2"] = {"resolution": {"integrity": integrity(8)}}
                case "build":
                    packages["ui@1.0.1"]["requiresBuild"] = True
                case "override":
                    lock["overrides"]["thing"] = "2.0.0"
                case "settings":
                    lock["settings"]["autoInstallPeers"] = False
                case "importer":
                    lock["importers"]["another"] = {}
            with self.subTest(kind=kind):
                self.check_hold(self.patch | {LOCK: yaml.safe_dump(lock)})

    def test_manifest_nonfinite_values_and_changed_empty_sections_are_held(self):
        original = json.loads(self.base["package.json"])
        current = json.loads(self.patch["package.json"])
        self.base["package.json"] = json.dumps(original | {"unused": None})
        self.check_hold(
            self.patch
            | {"package.json": json.dumps(current | {"unused": float("nan")})}
        )
        self.check_hold(
            self.patch
            | {
                "package.json": json.dumps(
                    current | {"unused": None, "devDependencies": {}}
                )
            }
        )

    def test_integrity_can_change_only_on_a_versioned_replacement(self):
        lock = yaml.safe_load(self.patch[LOCK])
        lock["packages"]["ui@1.0.1"]["resolution"]["integrity"] = integrity(7)
        self.patch[LOCK] = yaml.safe_dump(lock)
        self.assertEqual(
            classify("dmbdb", self.base, self.patch), [("ui", "1.0.0", "1.0.1")]
        )
        self.assertEqual(
            artifact_hashes(self.patch[LOCK], "ui", "1.0.1"), {integrity(7)}
        )
