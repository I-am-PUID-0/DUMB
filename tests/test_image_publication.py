"""Image automation contracts. No real webhook, registry or remote Git writes."""

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

from scripts import announce_image as publish

ROOT = Path(__file__).resolve().parents[1]
HEAD, BASE, FRONT = "a" * 40, "b" * 40, "c" * 40
URL = "https://discord.com/api/webhooks/123/placeholder?wait=false&thread_id=42"


def environment(branch="dev"):
    return {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": publish.BACKEND,
        "GITHUB_SHA": HEAD,
        "GITHUB_RUN_ID": "15",
        "GITHUB_REF_NAME": branch,
        "GITHUB_REF": "refs/heads/" + branch,
        "VERSION": "2.1.0",
        "DEV_VERSION": "2.1.0-dev.1" if branch == "dev" else "",
        "FRONTEND_SOURCE": "dev",
        "FRONTEND_REF": "dev",
        "FRONTEND_SHA": FRONT,
        "FRONTEND_PACKAGE_VERSION": "1.2.3",
        "DISCORD_ROLE": "123",
    }


class Announcements(unittest.TestCase):
    def test_linked_changes_both_channels_and_all_frontend_modes(self):
        history = (
            HEAD
            + "\0feat(one): add option (#89)\n\nRefs #55\nIssue-ready: #55\n\0"
            + BASE
            + "\0fix: fix option\n\0"
        )
        for branch in ("dev", "master"):
            for source, ref in (
                ("dev", "dev"),
                ("release", "v1.2.3"),
                ("commit", FRONT),
            ):
                env = dict(
                    environment(branch), FRONTEND_SOURCE=source, FRONTEND_REF=ref
                )
                with patch.object(publish, "git", return_value=history):
                    notice = "\n".join(publish.lines(env, BASE, None))
                self.assertIn(f"{source} / {ref} / v1.2.3", notice)
                self.assertIn("dmbdb/commit/" + FRONT, notice)
                self.assertIn(
                    "releases/tag/2.1.0" if branch == "master" else "2.1.0-dev.1",
                    notice,
                )
                self.assertIn("**Features**", notice)
                self.assertIn("DUMB/pull/89", notice)
                self.assertIn("**Fixes**", notice)
                self.assertIn("DUMB/commit/" + BASE, notice)
                self.assertEqual(notice.count("DUMB/issues/55"), 1)

    def test_dashboard_uses_actual_previous_commit_or_compare_fallback(self):
        data = {
            "status": "ahead",
            "total_commits": 1,
            "commits": [
                {
                    "sha": FRONT,
                    "commit": {"message": "feat: card (#22)\n\nIssue-ready: #21"},
                }
            ],
        }
        with patch.object(subprocess, "check_output", return_value=json.dumps(data)):
            text = "\n".join(publish.dashboard_changes(BASE, FRONT))
        self.assertIn("dmbdb/pull/22", text)
        self.assertIn("dmbdb/issues/21", text)
        with patch.object(subprocess, "check_output", side_effect=OSError):
            rows = list(publish.dashboard_changes(BASE, FRONT))
        self.assertEqual(len(rows), 1)
        self.assertIn(f"/compare/{BASE}...{FRONT}", rows[0])

    def test_multipart_is_ordered_mention_safe_and_keeps_complete_links(self):
        subject = (
            "feat: @everyone <@&123> [fake](https://example.org) " + "\U0001f680" * 210
        )
        rows = list(
            publish.changes(publish.BACKEND, [(HEAD, subject + " (#12)")] * 110)
        )
        parts = publish.messages(rows, "123")
        self.assertGreater(len(parts), 1)
        content = "\n".join(p["content"] for p in parts)
        self.assertEqual(content, "<@&123> " + "\n".join(rows))
        self.assertNotIn("@everyone", content)
        self.assertNotIn("example.org", content)
        self.assertEqual(content.count("/pull/12)"), 110)
        self.assertEqual(content.count("<@&123>"), 1)
        for i, part in enumerate(parts):
            self.assertLessEqual(len(part["content"].encode("utf-16-le")), 4000)
            self.assertEqual(
                part["allowed_mentions"], {"parse": [], "roles": [] if i else ["123"]}
            )

    def test_confirmed_delivery_only_retries_explicit_rate_limit(self):
        path = publish.webhook_path(URL)
        self.assertIn("wait=true", path)
        self.assertIn("thread_id=42", path)
        for other in (
            "http://discord.com",
            "https://discord.com.example.org",
            "https://user@discord.com",
        ):
            with self.assertRaises(ValueError):
                publish.webhook_path(URL.replace("https://discord.com", other))
        with (
            patch.object(publish.http.client, "HTTPSConnection") as connect,
            patch.object(publish.time, "sleep") as sleep,
        ):
            conn = connect.return_value
            conn.getresponse.side_effect = (
                Mock(status=429, read=Mock(return_value='{"retry_after":1.4}')),
                Mock(status=200, read=Mock(return_value='{"id":"11"}')),
                Mock(status=503, read=Mock(return_value="{}")),
            )
            publish.post(path, {})
            sleep.assert_called_once_with(2)
            self.assertEqual(conn.request.call_count, 2)
            with self.assertRaises(RuntimeError):
                publish.post(path, {})
            self.assertEqual(conn.request.call_count, 3)

    def test_pending_receipt_precedes_delivery_then_dev_tag_moves_atomically(self):
        git = self.enterContext(patch.object(publish, "git"))
        post = self.enterContext(patch.object(publish, "post"))
        records = []

        def execute(*args):
            if args[0] == "rev-parse":
                return HEAD if args[1] == "HEAD" else BASE
            if args[0] == "tag":
                return "dev-build"
            if args[0] == "push":
                records.append(args)
            return ""

        git.side_effect = execute
        post.side_effect = lambda *args: records.append(("post",))
        publish.announce(environment(), URL)
        self.assertEqual(records[0], ("push", "origin", "refs/notes/dumb-discord-dev"))
        self.assertEqual(records[1], ("post",))
        self.assertIn("--atomic", records[2])
        self.assertIn(HEAD + ":refs/tags/dev-build", records[2])
        records.clear()
        post.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            publish.announce(environment(), URL)
        self.assertEqual(len(records), 1)
        post.reset_mock()
        for state in ("pending", "sent"):
            receipt = {"state": state, "frontend": FRONT, "run": "15"}
            with patch.object(publish, "read_note", return_value=receipt):
                if state == "pending":
                    with self.assertRaises(ValueError):
                        publish.announce(environment(), URL)
                else:
                    publish.announce(environment(), URL)
        post.assert_not_called()

    def test_publication_jobs_only_use_trusted_sources(self):
        jobs = yaml.safe_load(
            (ROOT / ".github/workflows/docker-image.yml").read_text()
        )["jobs"]
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository",
            jobs["announce"]["if"],
        )
        for job in ("announce", "announce-dev"):
            self.assertIn("github.repository == 'I-am-PUID-0/DUMB'", jobs[job]["if"])
            self.assertFalse(jobs[job]["steps"][0]["with"]["persist-credentials"])
            self.assertIn("build-and-push", jobs[job]["needs"])
            self.assertIn("fetch-latest-tags", jobs[job]["needs"])
            self.assertIn(
                "python3 scripts/announce_image.py", jobs[job]["steps"][-1]["run"]
            )


class Diagnostics(unittest.TestCase):
    def test_manual_separate_image_with_no_service_changes(self):
        path = ROOT / ".github/workflows/diagnostic-image.yml"
        workflow = yaml.safe_load(path.read_text())
        self.assertEqual(
            list(workflow.get("on", workflow.get(True))), ["workflow_dispatch"]
        )
        job = workflow["jobs"]["diagnostic"]
        self.assertIn("github.actor == github.repository_owner", job["if"])
        self.assertIn("github.triggering_actor == github.repository_owner", job["if"])
        self.assertIn("github.ref == 'refs/heads/dev'", job["if"])
        self.assertEqual(job["permissions"], {"contents": "read", "packages": "write"})
        self.assertNotIn("secrets.", path.read_text())
        script = job["steps"][-1]["run"]
        self.assertIn("base}-diagnostics:", script)
        self.assertIn("BASE=$base@$digest", script)
        self.assertIn("linux/amd64,linux/arm64", script)
        dockerfile = (ROOT / ".github/diagnostics/Dockerfile").read_text()
        directives = [
            l.split()[0] for l in dockerfile.splitlines() if l and not l.startswith("#")
        ]
        self.assertEqual(directives, ["ARG", "FROM", "COPY"])

    def test_snapshot_excludes_identifiers_and_raw_messages(self):
        spec = importlib.util.spec_from_file_location(
            "sampler", ROOT / ".github/diagnostics/snapshot.py"
        )
        sampler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sampler)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(sampler.psutil, "Process") as init,
        ):
            path = Path(tmp) / "state.json"
            child = Mock(pid=123, num_threads=Mock(return_value=7))
            child.memory_info.return_value.rss = 1024**2
            init.return_value.children.return_value = [child]
            for phase in ["starting_services", "private"]:
                path.write_text(
                    json.dumps(
                        {
                            "phase": phase,
                            "expected_services": ["private"],
                            "failures": {"private": "message"},
                        }
                    )
                )
                result = sampler.snapshot(path)
                self.assertEqual(
                    result["phase"], "unknown" if phase == "private" else phase
                )
                self.assertEqual(result["expected"], 1)
                self.assertEqual(result["failures"], 1)
                self.assertEqual(result["threads"], 7)
                self.assertEqual(result["rss_mib"], 1)
                self.assertNotIn("private", json.dumps(result))
            path.write_text("{")
            self.assertIsNone(sampler.snapshot(path)["expected"])
