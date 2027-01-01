import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml
from utils.frontend_source import (
    FrontendSourceError,
    frontend_archive_root,
    write_frontend_source,
)

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "frontend_image_resolver", ROOT / "scripts/resolve_frontend_build.py"
)
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)
SHA = "a" * 40
TAG_SHA = "b" * 40


def package_response(version="1.91.0"):
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(json.dumps({"version": version}).encode()).decode(),
    }


class PairedFrontendImageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.template = self.root / "utils/dumb_config.json"
        self.template.parent.mkdir()
        self.original = (ROOT / "utils/dumb_config.json").read_bytes()
        self.template.write_bytes(self.original)
        self.runtime = self.root / "dumb/frontend"
        self.entry = self.runtime / ".output/server/index.mjs"
        self.entry.parent.mkdir(parents=True)
        self.entry.write_text("// compiled frontend\n")
        (self.runtime / "package.json").write_text('{"version":"1.99.0"}')
        self.env = {
            "DUMB_API_VERSION": "2.99.0",
            "DUMB_FRONTEND_REPOSITORY": resolver.DEFAULT_REPOSITORY,
            "DUMB_FRONTEND_SOURCE_KIND": "branch",
            "DUMB_FRONTEND_REF": "dev",
            "DUMB_FRONTEND_SHA": SHA,
            "DUMB_FRONTEND_PACKAGE_VERSION": "1.99.0",
        }
        write_frontend_source(
            self.runtime,
            dict(
                repository=resolver.DEFAULT_REPOSITORY,
                source_kind="branch",
                requested_ref="dev",
                commit_sha=SHA,
            ),
        )

    def test_later_dev_build_changes_only_the_stock_template_pin(self):
        saved = self.root / "config/dumb_config.json"
        saved.parent.mkdir()
        saved.write_bytes(self.original)
        self.assertTrue(resolver.stamp_dev_image(self.root, self.env))
        self.assertFalse(resolver.stamp_dev_image(self.root, self.env))
        self.assertEqual(
            self.template.read_bytes(),
            self.original.replace(resolver.PINNED_FRONTEND_SHA.encode(), SHA.encode()),
        )
        self.assertEqual(saved.read_bytes(), self.original)

    def test_other_build_selections_do_not_stamp(self):
        for change in (
            {"DUMB_API_VERSION": ""},
            {"DUMB_FRONTEND_SOURCE_KIND": "release"},
            {"DUMB_FRONTEND_SOURCE_KIND": "commit"},
            {"DUMB_FRONTEND_REF": "other"},
            {"DUMB_FRONTEND_REPOSITORY": "example-fork/dmbdb"},
        ):
            with self.subTest(change=change):
                self.assertFalse(resolver.stamp_dev_image(self.root, self.env | change))
                self.assertEqual(self.template.read_bytes(), self.original)

    def test_custom_templates_remain_untouched(self):
        for change in (
            {"commit_sha": ""},
            {"commit_sha": TAG_SHA},
            {"branch_enabled": True},
            {"release_version_enabled": True},
            {"repo_owner": "example-fork"},
            {"repo_name": "other"},
            {"config_dir": "/custom/dashboard"},
            {"command": ["node", "custom.mjs"]},
            {"enabled": False},
        ):
            with self.subTest(change=change):
                config = json.loads(self.original)
                config["dumb"]["frontend"].update(change)
                raw = json.dumps(config).encode()
                self.template.write_bytes(raw)
                self.assertFalse(resolver.stamp_dev_image(self.root, self.env))
                self.assertEqual(self.template.read_bytes(), raw)

    def test_mismatched_or_modified_package_fails_closed_even_with_the_default_pin(
        self,
    ):
        for change in (
            {"DUMB_FRONTEND_SHA": resolver.PINNED_FRONTEND_SHA},
            {"DUMB_FRONTEND_SHA": "not-a-commit"},
            {"DUMB_FRONTEND_PACKAGE_VERSION": "1.99.1"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                resolver.stamp_dev_image(self.root, self.env | change)
        self.entry.write_text("// changed\n")
        with self.assertRaises(ValueError):
            resolver.stamp_dev_image(self.root, self.env)
        self.assertEqual(self.template.read_bytes(), self.original)

    def test_linked_template_cannot_write_outside_the_image(self):
        destination = self.root / "settings"
        self.template.rename(destination)
        self.template.symlink_to(destination)
        with self.assertRaises(ValueError):
            resolver.stamp_dev_image(self.root, self.env)
        self.assertEqual(destination.read_bytes(), self.original)

    def test_image_stamp_runs_only_in_dev_after_copy_and_before_origins(self):
        stage = (
            (ROOT / "Dockerfile").read_text().split("FROM base AS final-stage", 1)[1]
        )
        before, dev = stage.split('RUN if [ -n "$DUMB_API_VERSION" ]; then', 1)
        stamp, after = dev.split("\n    fi", 1)
        self.assertIn("COPY . /./", before)
        self.assertIn("/scripts/resolve_frontend_build.py --stamp-dev-image", stamp)
        self.assertIn("/utils/runtime_origins.py", after)


class FrontendBuildResolverTests(unittest.TestCase):
    def resolve(self, source, responses, commit="", ref="refs/heads/dev", event=None):
        calls = []

        def api(endpoint):
            calls.append(endpoint)
            result = responses[endpoint]
            if isinstance(result, Exception):
                raise result
            return result

        result = resolver.resolve_frontend_build(
            source, commit, ref, event or "workflow_dispatch", api
        )
        return result, calls

    def test_latest_release_peels_annotated_tag_then_reads_exact_commit_package(self):
        result, calls = self.resolve(
            "Latest release",
            {
                "releases/latest": {"tag_name": "v1.91.0"},
                "git/ref/tags/v1.91.0": {"object": {"type": "tag", "sha": TAG_SHA}},
                "git/tags/" + TAG_SHA: {"object": {"type": "commit", "sha": SHA}},
                "contents/package.json?ref=" + SHA: package_response(),
            },
            ref="refs/heads/master",
            event="pull_request",
        )
        self.assertEqual(result["DUMB_FRONTEND_SHA"], SHA)
        self.assertEqual(
            result["DUMB_FRONTEND_REPOSITORY"], resolver.DEFAULT_REPOSITORY
        )
        self.assertEqual(result["DUMB_FRONTEND_REF"], "v1.91.0")
        self.assertEqual(result["DUMB_FRONTEND_SOURCE_KIND"], "release")
        self.assertNotIn("DUMB_FRONTEND_IMAGE_TAG", result)
        self.assertEqual(
            calls,
            [
                "releases/latest",
                "git/ref/tags/v1.91.0",
                "git/tags/" + TAG_SHA,
                "contents/package.json?ref=" + SHA,
            ],
        )

    def test_dev_reads_branch_ref_once_and_pins_the_package_lookup(self):
        result, calls = self.resolve(
            "dmbdb dev",
            {
                "git/ref/heads/dev": {"object": {"type": "commit", "sha": SHA}},
                "contents/package.json?ref=" + SHA: package_response(),
            },
        )
        self.assertEqual(
            calls, ["git/ref/heads/dev", "contents/package.json?ref=" + SHA]
        )
        self.assertEqual(result["DUMB_FRONTEND_SOURCE_KIND"], "branch")
        self.assertEqual(result["DUMB_FRONTEND_REF"], "dev")
        self.assertEqual(result["DUMB_FRONTEND_REPOSITORY"], "I-am-PUID-0/dmbdb")
        self.assertNotIn("DUMB_FRONTEND_IMAGE_TAG", result)

    def test_exact_commit_verifies_identity_without_changing_image_channel(self):
        result, _ = self.resolve(
            "Exact commit",
            {
                "commits/" + SHA: {"sha": SHA},
                "contents/package.json?ref=" + SHA: package_response(),
            },
            commit=SHA.upper(),
        )
        self.assertEqual(result["DUMB_FRONTEND_SOURCE_KIND"], "commit")
        self.assertEqual(result["DUMB_FRONTEND_REF"], SHA)
        self.assertNotIn("DUMB_FRONTEND_IMAGE_TAG", result)

    def test_exact_commit_accepts_a_valid_configured_repository(self):
        result, calls = self.resolve(
            "Exact commit",
            {
                "commits/" + SHA: {"sha": SHA},
                "contents/package.json?ref=" + SHA: package_response(),
            },
            commit=SHA,
        )
        self.assertEqual(result["DUMB_FRONTEND_REPOSITORY"], "I-am-PUID-0/dmbdb")
        self.assertEqual(calls[0], "commits/" + SHA)
        result = resolver.resolve_frontend_build(
            "Exact commit",
            SHA,
            "refs/heads/dev",
            "workflow_dispatch",
            lambda endpoint: {
                "commits/" + SHA: {"sha": SHA},
                "contents/package.json?ref=" + SHA: package_response(),
            }[endpoint],
            repository="example-fork/dmbdb",
        )
        self.assertEqual(result["DUMB_FRONTEND_REPOSITORY"], "example-fork/dmbdb")

    def test_api_client_uses_only_the_validated_selected_repository(self):
        client = resolver.GitHubAPI(repository="example-fork/dmbdb")
        self.assertEqual(
            client.api_root, "https://api.github.com/repos/example-fork/dmbdb/"
        )

    def test_invalid_repository_is_rejected_before_github_calls(self):
        for repository in ("../dmbdb", "owner/repo/extra", "owner name/repo"):
            with self.subTest(repository=repository):
                api = mock.Mock()
                with self.assertRaises(ValueError):
                    resolver.resolve_frontend_build(
                        "Exact commit",
                        SHA,
                        "refs/heads/dev",
                        "workflow_dispatch",
                        api,
                        repository=repository,
                    )
                api.assert_not_called()

    def test_invalid_selection_never_reaches_github(self):
        selections = [
            ("unexpected", "", "refs/heads/dev", "workflow_dispatch"),
            ("Exact commit", "a" * 12, "refs/heads/dev", "workflow_dispatch"),
            ("Exact commit", "../dev", "refs/heads/dev", "workflow_dispatch"),
            ("Latest release", SHA, "refs/heads/dev", "workflow_dispatch"),
            ("dmbdb dev", SHA, "refs/heads/dev", "workflow_dispatch"),
        ]
        for mode in ("dmbdb dev", "Exact commit"):
            for ref in (
                "refs/heads/master",
                "refs/heads/main",
                "refs/tags/dev",
            ):
                selections.append(
                    (
                        mode,
                        SHA if mode == "Exact commit" else "",
                        ref,
                        "workflow_dispatch",
                    )
                )
            selections.append(
                (mode, SHA if mode == "Exact commit" else "", "refs/heads/dev", "push")
            )
        selections.append(("Exact commit", SHA, "refs/heads/master", "pull_request"))
        for selection in selections:
            with self.subTest(selection=selection):
                api = mock.Mock()
                with self.assertRaises(ValueError):
                    resolver.resolve_frontend_build(*selection, api)
                api.assert_not_called()

    def test_unreleased_frontend_can_be_built_manually_from_a_feature_branch(self):
        mode, commit = resolver.validate_selection(
            "Exact commit",
            SHA,
            "refs/heads/codex/dumb-audit-fixes",
            "workflow_dispatch",
        )
        self.assertEqual((mode, commit), ("commit", SHA))

    def test_release_build_allows_only_the_pinned_frontend_commit(self):
        for event in ("pull_request", "workflow_dispatch"):
            with self.subTest(event=event):
                self.assertEqual(
                    resolver.validate_selection(
                        "Exact commit",
                        resolver.PINNED_FRONTEND_SHA,
                        "refs/heads/master",
                        event,
                    ),
                    ("commit", resolver.PINNED_FRONTEND_SHA),
                )
        with self.assertRaises(ValueError):
            resolver.validate_selection(
                "Exact commit", SHA, "refs/heads/master", "pull_request"
            )

    def test_missing_selected_source_does_not_fall_back_to_another_channel(self):
        for mode, endpoint, commit in [
            ("Latest release", "releases/latest", ""),
            ("dmbdb dev", "git/ref/heads/dev", ""),
            ("Exact commit", "commits/" + SHA, SHA),
        ]:
            with self.subTest(mode=mode):
                api = mock.Mock(side_effect=ValueError("selected source unavailable"))
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    resolver.resolve_frontend_build(
                        mode, commit, "refs/heads/dev", "workflow_dispatch", api
                    )
                api.assert_called_once_with(endpoint)

    def test_mismatched_commit_and_tag_cycles_fail_before_source_build(self):
        with self.assertRaisesRegex(ValueError, "different"):
            self.resolve(
                "Exact commit", {"commits/" + SHA: {"sha": TAG_SHA}}, commit=SHA
            )
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.resolve(
                "Latest release",
                {
                    "releases/latest": {"tag_name": "v1.91.0"},
                    "git/ref/tags/v1.91.0": {"object": {"type": "tag", "sha": TAG_SHA}},
                    "git/tags/" + TAG_SHA: {"object": {"type": "tag", "sha": TAG_SHA}},
                },
            )

    def test_metadata_cannot_inject_output_lines_or_summary_markup(self):
        for version in (
            "1.91.0\nOTHER=value",
            "1.91.0`",
            "<script>",
            "",
            "01.91.0",
            "1.91.0+x+y",
        ):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.resolve(
                    "dmbdb dev",
                    {
                        "git/ref/heads/dev": {"object": {"type": "commit", "sha": SHA}},
                        "contents/package.json?ref=" + SHA: package_response(version),
                    },
                )
        for tag in ("tag\nOTHER=value", "$(example)", "tag`example`", ""):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.resolve("Latest release", {"releases/latest": {"tag_name": tag}})

    def test_cli_validation_and_output_use_the_same_guarded_resolver(self):
        env = {
            "FRONTEND_SOURCE_INPUT": "dmbdb dev",
            "GITHUB_REF": "refs/heads/dev",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(resolver.sys, "argv", ["resolver", "--validate-only"]),
            mock.patch.object(resolver, "GitHubAPI") as client,
        ):
            self.assertEqual(resolver.main(), 0)
            client.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "github-output")
            env["GITHUB_OUTPUT"] = str(output)
            response = {
                "git/ref/heads/dev": {"object": {"type": "commit", "sha": SHA}},
                "contents/package.json?ref=" + SHA: package_response(),
            }
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(resolver.sys, "argv", ["resolver"]),
                mock.patch.object(
                    resolver, "GitHubAPI", return_value=response.__getitem__
                ),
            ):
                self.assertEqual(resolver.main(), 0)
            rows = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(rows["DUMB_FRONTEND_SHA"], SHA)
            self.assertEqual(rows["DUMB_FRONTEND_REPOSITORY"], "I-am-PUID-0/dmbdb")
            self.assertEqual(len(rows), 6)

    def test_cli_without_source_keeps_pinned_frontend_commit_default(self):
        env = {
            "GITHUB_REF": "refs/heads/dev",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
        }
        response = {
            "commits/"
            + resolver.PINNED_FRONTEND_SHA: {"sha": resolver.PINNED_FRONTEND_SHA},
            "contents/package.json?ref="
            + resolver.PINNED_FRONTEND_SHA: package_response(),
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(resolver.sys, "argv", ["resolver"]),
            mock.patch.object(resolver, "GitHubAPI", return_value=response.__getitem__),
        ):
            self.assertEqual(resolver.main(), 0)

    def test_github_redirect_refuses_to_forward_workflow_credentials(self):
        handler = resolver.NoRedirect()
        request = resolver.urllib.request.Request(
            resolver.API_ROOT, headers={"Authorization": "Bearer fixture-only"}
        )
        with self.assertRaisesRegex(ValueError, "redirected"):
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://reserved.example/"
            )


class FrontendImageWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(
            (ROOT / ".github/workflows/docker-image.yml").read_text()
        )

    def test_frontend_selection_keeps_dev_tag_and_preserves_release_tags(self):
        job = self.workflow["jobs"]["build-and-push"]
        script = next(
            step["run"]
            for step in job["steps"]
            if step.get("name") == "Determine Docker tags"
        )
        self.assertNotIn("FRONTEND_IMAGE_TAG", job["env"])
        for branch, source, expected, latest in [
            ("dev", "release", "dev", ""),
            ("dev", "dev", "dev", ""),
            ("dev", "commit", "dev", ""),
            ("master", "release", "2.24.0", "latest"),
        ]:
            with (
                self.subTest(branch=branch, source=source),
                tempfile.TemporaryDirectory() as directory,
            ):
                output = Path(directory, "env")
                env = {
                    **os.environ,
                    "GITHUB_REF_NAME": branch,
                    "BRANCH_NAME": branch,
                    "FRONTEND_SOURCE": source,
                    # An obsolete override cannot divert the normal dev tag.
                    "FRONTEND_IMAGE_TAG": "dev-frontend-dev",
                    "GITHUB_ENV": str(output),
                    "DOCKER_USER": "example",
                    "REPO_NAME": "dumb",
                    "REPO_OWNER_LOWER": "example",
                    "VERSION": "2.24.0",
                }
                subprocess.run(
                    ["bash", "-e", "-c", script],
                    env=env,
                    check=True,
                    timeout=5,
                    capture_output=True,
                )
                values = dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                )
                self.assertEqual(
                    values["DH_VERSION"], "docker.io/example/dumb:" + expected
                )
                self.assertEqual(
                    values["GH_VERSION"], "ghcr.io/example/dumb:" + expected
                )
                for key, prefix in [
                    ("DH_LATEST", "docker.io"),
                    ("GH_LATEST", "ghcr.io"),
                ]:
                    self.assertEqual(
                        values[key],
                        prefix + "/example/dumb:" + latest if latest else "",
                    )

    def test_both_architectures_receive_one_resolved_frontend_revision(self):
        jobs = self.workflow["jobs"]
        frontend_outputs = jobs["fetch-latest-tags"]["outputs"]
        frontend_args = (
            "DUMB_FRONTEND_SOURCE_KIND",
            "DUMB_FRONTEND_REF",
            "DUMB_FRONTEND_SHA",
            "DUMB_FRONTEND_PACKAGE_VERSION",
        )
        self.assertNotIn("DUMB_FRONTEND_REPOSITORY", frontend_outputs)
        for name in ("build-amd64-digest", "build-arm64-digest"):
            job = jobs[name]
            checkout = next(
                step
                for step in job["steps"]
                if str(step.get("uses", "")).startswith("actions/checkout")
            )
            self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
            build = next(
                step["with"]
                for step in job["steps"]
                if str(step.get("uses", "")).startswith("docker/build-push-action")
            )
            for key in frontend_args:
                with self.subTest(architecture=name, argument=key):
                    self.assertEqual(
                        frontend_outputs[key],
                        f"${{{{ steps.frontend.outputs.{key} }}}}",
                    )
                    expected = f"{key}=${{{{ needs.fetch-latest-tags.outputs.{key} }}}}"
                    self.assertIn(expected, build["build-args"])
            self.assertNotIn("DUMB_FRONTEND_REPOSITORY=", build["build-args"])
            self.assertNotIn("DUMB_FRONTEND_TAG=", build["build-args"])
        condition = jobs["announce-dev"]["if"]
        self.assertIn("github.ref == 'refs/heads/dev'", condition)
        self.assertIn("github.event_name == 'workflow_dispatch'", condition)
        self.assertIn("github.actor_id == '41898282'", condition)

    def test_frontend_archive_root_comes_from_archive_not_selector_casing(self):
        dockerfile = (ROOT / "Dockerfile").read_text()

        self.assertIn(
            "frontend_archive_root=\"$(PYTHONPATH=/tmp python3 -c '",
            dockerfile,
        )
        self.assertNotIn(
            '"/tmp/dumb-frontend-source/${DUMB_FRONTEND_REPOSITORY##*/}-', dockerfile
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = Path(temp_dir, "frontend.zip")
            requested_repository = "i-AM-puid-0/DMbDB"
            canonical_archive_root = f"dmbdb-{SHA}"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(f"{canonical_archive_root}/package.json", "{}")

            self.assertNotEqual(
                requested_repository.rsplit("/", 1)[-1],
                canonical_archive_root.split("-")[0],
            )
            self.assertEqual(
                frontend_archive_root(archive_path), canonical_archive_root
            )

    def test_frontend_archive_root_rejects_escaping_and_multiple_roots(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            for entries in (
                ("repo-sha/../../outside",),
                ("repo-sha/package.json", "other-sha/package.json"),
            ):
                with self.subTest(entries=entries):
                    archive_path = Path(temp_dir, "frontend.zip")
                    with zipfile.ZipFile(archive_path, "w") as archive:
                        for entry in entries:
                            archive.writestr(entry, "{}")
                    with self.assertRaises(FrontendSourceError):
                        frontend_archive_root(archive_path)

    def test_workflow_defaults_to_latest_release_from_default_frontend_repository(self):
        on = self.workflow.get("on", self.workflow.get(True, {}))
        inputs = on["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["frontend_source"]["default"], "Latest release")
        frontend_config = json.loads((ROOT / "utils/dumb_config.json").read_text())[
            "dumb"
        ]["frontend"]
        configured_repository = (
            f"{frontend_config['repo_owner']}/{frontend_config['repo_name']}"
        )
        self.assertEqual(resolver.DEFAULT_REPOSITORY, configured_repository)
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn(
            f"ARG DUMB_FRONTEND_REPOSITORY={resolver.DEFAULT_REPOSITORY}", dockerfile
        )
        setup = self.workflow["jobs"]["setup"]["steps"]
        validation = next(
            step
            for step in setup
            if step.get("name") == "Validate frontend source selection"
        )
        source_input = validation["env"]["FRONTEND_SOURCE_INPUT"]
        self.assertEqual(
            source_input, "${{ inputs.frontend_source || 'Latest release' }}"
        )
        self.assertNotIn("DUMB_FRONTEND_REPOSITORY", validation["env"])
        frontend_step = next(
            step
            for step in self.workflow["jobs"]["fetch-latest-tags"]["steps"]
            if step.get("name") == "Resolve immutable frontend source"
        )
        self.assertEqual(
            frontend_step["env"]["FRONTEND_SOURCE_INPUT"],
            "${{ inputs.frontend_source || 'Latest release' }}",
        )
        self.assertNotIn("DUMB_FRONTEND_REPOSITORY", frontend_step["env"])

    def test_runtime_frontend_config_keeps_its_pinned_default_commit(self):
        frontend_config = json.loads((ROOT / "utils/dumb_config.json").read_text())[
            "dumb"
        ]["frontend"]
        self.assertEqual(frontend_config["commit_sha"], resolver.PINNED_FRONTEND_SHA)
        self.assertIn(
            "DUMB_FRONTEND_COMMIT_SHA=" + resolver.PINNED_FRONTEND_SHA,
            (ROOT / ".env.example").read_text().splitlines(),
        )

    def test_dev_tracking_and_announcement_include_each_frontend_source(self):
        job = self.workflow["jobs"]["announce-dev"]
        self.assertIn("build-and-push", job["needs"])
        self.assertNotIn("always()", job["if"])
        checkout = next(
            step
            for step in job["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout")
        )
        self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
        announcement = next(
            step
            for step in job["steps"]
            if step.get("name") == "Post dev announcement to Discord"
        )
        self.assertIn("python3 scripts/announce_image.py", announcement["run"])
        for field in ("SOURCE", "REF", "SHA", "PACKAGE_VERSION"):
            self.assertEqual(
                announcement["env"]["FRONTEND_" + field],
                "${{ needs.fetch-latest-tags.outputs.DUMB_FRONTEND_" + field + " }}",
            )


if __name__ == "__main__":
    unittest.main()
