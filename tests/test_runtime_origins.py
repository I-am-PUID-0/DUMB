"""Independent image origins and closed, non-executing program projections."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from utils import runtime_origins as origins
import yaml


class RuntimeOriginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / "image"
        self.image.mkdir()
        (self.image / "Dockerfile").write_text("FROM example.invalid/base\n")
        (self.image / "utils").mkdir()
        (self.image / "utils/controller.py").write_text("CONTROLLER_RECIPE = 1\n")
        self.enterContext(patch.object(origins, "TRUSTED_UID", os.geteuid()))
        interpreter = Path(sys.executable).resolve()
        self.enterContext(
            patch.object(origins, "_IMAGE_PYTHON_ALIASES", frozenset({interpreter}))
        )
        self.manifest = self.image / origins.ORIGIN_RELATIVE
        self.enterContext(patch.object(origins, "ORIGIN_PATH", self.manifest))
        for service, directory in origins.RUNTIME_PATHS.items():
            program = self.image / directory.lstrip("/")
            program.mkdir(parents=True)
            for relative in origins._REQUIRED[service]:
                path = program / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("baked-program-A:" + relative)
            if service != "dumb_frontend":
                (program / "venv/bin").mkdir()
                (program / "venv/lib").mkdir()
                (program / "venv/bin/python").symlink_to(interpreter)
                (program / "venv/bin/python3").symlink_to("python")
                (program / "venv/lib64").symlink_to("lib", target_is_directory=True)

    def program(self, service):
        return self.image / origins.RUNTIME_PATHS[service].lstrip("/")

    def stamp(self, build_id="image-A", **options):
        return origins.write_runtime_origins(
            self.image,
            build_id=build_id,
            abi=options.pop("abi", {"architecture": "fixture", "python_abi": "cp311"}),
            **options,
        )

    def test_three_origins_are_readable_and_cli_battery_shares_one_record(self):
        records = self.stamp()
        for service, record in records.items():
            with self.subTest(service=service):
                self.assertEqual(record, origins.read_runtime_origin(service))
                self.assertTrue(
                    origins.baked_payload_matches(
                        service, self.program(service), record
                    )
                )
                self.assertEqual(
                    {"image_origin_sha256": record["origin_sha256"]},
                    origins.origin_compatibility(record),
                )
                self.assertEqual(64, len(record["baked_manifest_sha256"]))
        self.assertEqual(
            records["cli_debrid"], origins.read_runtime_origin("cli_battery")
        )
        self.assertEqual(0o644, self.manifest.stat().st_mode & 0o777)

    def test_old_override_cannot_change_independent_origin_and_new_image_wins(self):
        first = self.stamp()["dumb_frontend"]
        entry = self.program("dumb_frontend") / ".output/server/index.mjs"
        baked = entry.read_bytes()
        entry.write_text("accepted-runtime-override-A")
        self.assertEqual(first, origins.read_runtime_origin("dumb_frontend"))
        self.assertFalse(
            origins.baked_payload_matches(
                "dumb_frontend", self.program("dumb_frontend"), first
            )
        )
        entry.write_bytes(baked)
        self.assertTrue(
            origins.baked_payload_matches(
                "dumb_frontend", self.program("dumb_frontend"), first
            )
        )
        entry.write_text("new-image-default-B")
        second = self.stamp("image-B")["dumb_frontend"]
        self.assertNotEqual(first["origin_sha256"], second["origin_sha256"])
        self.assertTrue(
            origins.baked_payload_matches(
                "dumb_frontend", self.program("dumb_frontend"), second
            )
        )
        self.assertFalse(
            origins.baked_payload_matches(
                "dumb_frontend", self.program("dumb_frontend"), first
            )
        )
        self.assertEqual("new-image-default-B", entry.read_text())

    def test_identical_payload_new_build_token_still_changes_origin(self):
        first, second = self.stamp("job-1"), self.stamp("job-2")
        for service in first:
            self.assertEqual(
                first[service]["baked_manifest_sha256"],
                second[service]["baked_manifest_sha256"],
            )
            self.assertNotEqual(
                first[service]["origin_sha256"], second[service]["origin_sha256"]
            )

    def test_controller_recipe_and_abi_inputs_are_separate_origin_boundaries(self):
        first = self.stamp()
        (self.image / "utils/controller.py").write_text("CONTROLLER_RECIPE = 2\n")
        changed_source = self.stamp()
        changed_abi = self.stamp(abi={"architecture": "different"})
        for service in first:
            self.assertNotEqual(
                first[service]["origin_sha256"],
                changed_source[service]["origin_sha256"],
            )
            self.assertNotEqual(
                changed_source[service]["origin_sha256"],
                changed_abi[service]["origin_sha256"],
            )
            self.assertEqual(
                first[service]["baked_manifest_sha256"],
                changed_abi[service]["baked_manifest_sha256"],
            )

    def test_missing_origin_under_unsafe_ancestor_still_fails_closed(self):
        self.root.chmod(0o775)
        self.assertFalse(self.manifest.exists())
        with self.assertRaisesRegex(origins.RuntimeOriginError, "unsafe path ancestor"):
            origins.read_runtime_origin("dumb_frontend")
        self.assertFalse(self.manifest.exists())

    def test_missing_origin_is_normal_without_creating_any_files(self):
        self.assertIsNone(origins.read_runtime_origin("zilean"))
        self.assertFalse(self.manifest.parent.exists())

    def test_local_executed_builds_receive_distinct_default_tokens(self):
        first = self.stamp(None)
        second = self.stamp(None)
        self.assertNotEqual(
            first["cli_debrid"]["origin_sha256"], second["cli_debrid"]["origin_sha256"]
        )

    def test_private_data_env_and_ephemeral_files_are_never_projected(self):
        records = self.stamp()
        cli = self.program("cli_debrid")
        private = self.root / "private-state"
        private.mkdir()
        (private / "database.json").write_text("private-credential-and-database")
        (cli / "data").symlink_to(private, target_is_directory=True)
        (private / "operator-selection.json").write_text("operator-selection")
        zilean = self.program("zilean")
        for relative in (
            "app/data/settings.json",
            "app/src/.env",
            "app/__pycache__/module.pyc",
        ):
            path = zilean / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("private-runtime-value")
        for service in ("cli_debrid", "zilean"):
            self.assertTrue(
                origins.baked_payload_matches(
                    service, self.program(service), records[service]
                )
            )
        content = self.manifest.read_text()
        for value in (
            "private-credential-and-database",
            "operator-selection",
            "private-runtime-value",
        ):
            self.assertNotIn(value, content)
        self.assertTrue(origins.runtime_excluded("zilean", "app/new/.env.private"))
        self.assertTrue(
            origins.runtime_excluded(
                "dumb_frontend", ".output/server/node-compile-cache/output"
            )
        )

    def test_root_directory_links_and_image_python_aliases_are_recorded_not_followed(
        self,
    ):
        cli = self.program("cli_debrid")
        first = origins.program_manifest_sha256("cli_debrid", cli)
        self.assertEqual(first, origins.program_manifest_sha256("cli_battery", cli))
        self.assertTrue((cli / "venv/lib64").is_symlink())
        self.assertTrue((cli / "venv/bin/python").is_symlink())
        (cli / "foreign").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(origins.RuntimeOriginError):
            origins.program_manifest_sha256("cli_debrid", cli)

    def test_projection_uid_override_is_per_call_and_baked_default_remains_strict(self):
        cli = self.program("cli_debrid")
        record = self.stamp()["cli_debrid"]
        with patch.object(origins, "TRUSTED_UID", os.geteuid() + 1):
            self.assertEqual(
                record["baked_manifest_sha256"],
                origins.program_manifest_sha256(
                    "cli_debrid", cli, trusted_uid=os.geteuid()
                ),
            )
            self.assertFalse(origins.baked_payload_matches("cli_debrid", cli, record))
            self.assertEqual(os.geteuid() + 1, origins.TRUSTED_UID)

    def test_shared_write_hardlinks_and_special_files_are_not_baked_programs(self):
        cli = self.program("cli_debrid")
        entry = cli / "main.py"
        entry.chmod(0o664)
        with self.assertRaises(origins.RuntimeOriginError):
            origins.program_manifest_sha256("cli_debrid", cli)
        entry.chmod(0o644)
        os.link(entry, cli / "hardlink")
        with self.assertRaises(origins.RuntimeOriginError):
            origins.program_manifest_sha256("cli_debrid", cli)
        (cli / "hardlink").unlink()
        os.mkfifo(cli / "pipe")
        with self.assertRaises(origins.RuntimeOriginError):
            origins.program_manifest_sha256("cli_debrid", cli)

    def test_program_mounts_are_rejected_before_any_payload_read(self):
        cli = self.program("cli_debrid")
        with (
            patch.object(origins, "_mounts", return_value=[cli / "venv"]),
            patch.object(
                origins,
                "_hash_at",
                side_effect=AssertionError("must not traverse runtime mount"),
            ),
            self.assertRaises(origins.RuntimeOriginError),
        ):
            origins.program_manifest_sha256("cli_debrid", cli)

    def test_origin_symlink_hardlink_or_shared_writes_are_never_missing(self):
        self.stamp()
        raw = self.manifest.read_bytes()
        target = self.root / "foreign-origin"
        target.write_bytes(raw)
        self.manifest.unlink()
        self.manifest.symlink_to(target)
        with self.assertRaises(origins.RuntimeOriginError):
            origins.read_runtime_origin("cli_debrid")
        self.manifest.unlink()
        os.link(target, self.manifest)
        with self.assertRaises(origins.RuntimeOriginError):
            origins.read_runtime_origin("cli_debrid")
        self.manifest.unlink()
        self.manifest.write_bytes(raw)
        self.manifest.chmod(0o666)
        with self.assertRaises(origins.RuntimeOriginError):
            origins.read_runtime_origin("cli_debrid")

    def test_corrupt_duplicate_and_unknown_schema_records_fail_closed(self):
        self.stamp()
        original = self.manifest.read_text()
        for raw in (
            "not-json",
            '{"schema_version":1,"schema_version":1,"services":{}}',
            original.replace('"schema_version":1', '"schema_version":2'),
        ):
            with self.subTest(raw=raw[:30]):
                self.manifest.write_text(raw)
                with self.assertRaises(origins.RuntimeOriginError):
                    origins.read_runtime_origin("dumb_frontend")

    def test_forged_origin_fields_cannot_claim_a_program_match(self):
        record = self.stamp()["dumb_frontend"]
        for invalid in (
            None,
            [],
            {},
            {**record, "baked_manifest_sha256": 42},
            {**record, "origin_sha256": "0" * 64},
            {**record, "identity": None},
        ):
            self.assertFalse(
                origins.baked_payload_matches(
                    "dumb_frontend", self.program("dumb_frontend"), invalid
                )
            )

    def test_origin_manifest_and_ancestor_mounts_are_not_adopted(self):
        self.stamp()
        for mounted in (self.manifest, self.manifest.parent):
            with (
                self.subTest(mounted=mounted),
                patch.object(origins, "_mounts", return_value=[mounted]),
                self.assertRaises(origins.RuntimeOriginError),
            ):
                origins.read_runtime_origin("dumb_frontend")

    def test_both_architecture_builds_supply_distinct_workflow_build_identity(self):
        root = Path(__file__).resolve().parents[1]
        workflow = yaml.safe_load(
            (root / ".github/workflows/docker-image.yml").read_text()
        )
        platforms = set()
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("docker/build-push-action@"):
                    settings = step["with"]
                    arguments = dict(
                        line.split("=", 1)
                        for line in settings["build-args"].splitlines()
                        if "=" in line
                    )
                    self.assertEqual(
                        "${{ github.run_id }}.${{ github.run_attempt }}.${{ github.sha }}",
                        arguments["DUMB_IMAGE_BUILD_ID"],
                    )
                    platforms.add(settings["platforms"])
        self.assertEqual({"linux/amd64", "linux/arm64"}, platforms)
        dockerfile = (root / "Dockerfile").read_text()
        final = dockerfile.split("FROM base AS final-stage", 1)[1]
        for name in ("DUMB_IMAGE_BUILD_ID", "CLI_DEBRID_TAG", "ZILEAN_TAG"):
            self.assertIn("ARG " + name, final)
        self.assertLess(
            final.index("COPY --from=cli_debrid-builder"),
            final.index("python3 /utils/runtime_origins.py"),
        )
        self.assertLess(
            final.index("--stamp-image"),
            final.index("python3 /utils/runtime_origins.py"),
        )

    def test_disappearing_existing_origin_is_not_treated_as_missing(self):
        self.stamp()
        original = origins.os.stat

        def disappear(path, *args, **kwargs):
            if path == self.manifest.name and kwargs.get("dir_fd") is not None:
                raise FileNotFoundError("concurrent replacement")
            return original(path, *args, **kwargs)

        with (
            patch.object(origins.os, "stat", side_effect=disappear),
            self.assertRaises(origins.RuntimeOriginError),
        ):
            origins.read_runtime_origin("zilean")

    def test_cli_utility_code_is_mandatory_and_never_a_mutable_exclusion(self):
        cli = self.program("cli_debrid")
        record = self.stamp()["cli_debrid"]
        self.assertFalse(
            origins.runtime_excluded("cli_debrid", "utilities/settings.py")
        )
        source = cli / "utilities/settings.py"
        source.write_text("operator-code-tamper")
        self.assertFalse(origins.baked_payload_matches("cli_debrid", cli, record))
        source.unlink()
        with self.assertRaises(origins.RuntimeOriginError):
            origins.program_manifest_sha256("cli_debrid", cli)


if __name__ == "__main__":
    unittest.main()
