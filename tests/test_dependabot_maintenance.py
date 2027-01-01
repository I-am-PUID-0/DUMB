"""The owner step consumes only a trusted decision and fresh GitHub evidence."""

from copy import deepcopy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

import yaml

from scripts.dependabot_policy import __main__ as runner
from scripts.dependabot_policy.policy import Candidate, Manual, OWNER, OWNER_ID
from tests.test_dependabot_policy import HEAD, PARENT, ROOT, pull

REPO = "DUMB_docs"
MERGED = "c" * 40
STALE = "d" * 40
CHANGES = (("pyyaml", "6.0.3", "6.0.5"),)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.pull = dict(pull(), mergeable=True, mergeable_state="clean")
        self.pull["title"] = "Closes #1\nIssue-ready: #2"
        self.base = PARENT
        self.parent = PARENT
        self.comments = []
        self.pulls = [self.pull]
        self.integration = dict(
            event="push",
            head_sha=PARENT,
            head_branch="master",
            status="completed",
            conclusion="success",
        )
        self.api = Mock(get=Mock(side_effect=self.get))
        self.api.graphql.side_effect = lambda *args: {
            "repository": {
                "pullRequest": {
                    "baseRef": {"name": "master", "target": {"oid": self.base}},
                    "headRef": {"target": {"oid": self.pull["head"]["sha"]}},
                }
            }
        }
        self.writer = Mock()
        self.owner = {"login": OWNER, "id": OWNER_ID}
        self.writer.get.side_effect = self.owner_read
        self.writer.squash.return_value = MERGED
        for target, name, result in [
            (runner, "report", None),
            (runner.checks, "blockers", []),
            (runner.checks, "review_blockers", []),
            (runner, "recheck_registry", None),
            (runner, "classify", Candidate(12, HEAD, PARENT, CHANGES, ("receipt",))),
        ]:
            mock = patch.object(target, name, return_value=result)
            mock.start()
            self.addCleanup(mock.stop)

    def owner_read(self, path):
        if path == "user":
            return self.owner
        self.assertEqual(path, ROOT + "/pulls/12")
        return self.get(path)

    def get(self, path):
        self.assertTrue(path.startswith(ROOT + "/"))
        path = path[len(ROOT) + 1 :]
        if path.startswith("git/ref/"):
            return {
                "ref": "refs/heads/master",
                "object": {"type": "commit", "sha": self.base},
            }
        if path.startswith("actions/workflows/deploy.yml/runs?"):
            return {"workflow_runs": [self.integration]}
        if path.startswith("pulls?"):
            return self.pulls
        if path.startswith("pulls/"):
            return deepcopy(
                next(p for p in self.pulls if p["number"] == int(path.split("/")[1]))
            )
        if path.startswith("issues/12/comments?"):
            return self.comments
        if path.startswith("commits/"):
            sha = path.split("/")[1]
            self.assertIn(sha, (HEAD, MERGED))
            return {
                "sha": sha,
                "parents": [{"sha": self.parent if sha == HEAD else PARENT}],
                "commit": {"tree": {"sha": "e" * 40}},
            }
        self.fail(path)

    def plan(self):
        return runner.plan(REPO, PARENT, self.api)

    def apply(self, decision):
        runner.apply(
            REPO, PARENT, json.loads(json.dumps(decision)), self.api, self.writer
        )

    def test_one_head_pinned_squash_without_pr_text_or_approval(self):
        self.pulls += [
            dict(self.pull, number=20),
            {"number": 1, "user": {"login": "another"}},
        ]
        decision = self.plan()
        self.assertEqual(runner.classify.call_count, 2)
        self.writer.squash.assert_not_called()
        self.apply(decision)
        self.writer.squash.assert_called_once_with(
            ROOT, 12, HEAD, "fix(deps): update pyyaml to 6.0.5 (#12)"
        )
        self.writer.rebase.assert_not_called()
        self.assertEqual(runner.checks.blockers.call_count, 3)

    def test_only_the_actual_writer_confirms_merge_state_on_both_reads(self):
        self.pull["mergeable_state"] = "blocked"
        plan = self.plan()
        self.writer.get.assert_not_called()
        self.assertTrue(runner.checks.blockers.call_args.kwargs["planning"])
        clean = dict(self.pull, mergeable_state="clean")
        self.writer.get.side_effect = [self.owner, clean, clean]
        self.apply(plan)
        self.assertEqual(
            self.writer.get.call_args_list,
            [call("user"), call(ROOT + "/pulls/12"), call(ROOT + "/pulls/12")],
        )
        self.assertFalse(runner.checks.blockers.call_args.kwargs["planning"])
        self.writer.squash.assert_called_once()

    def test_blocked_or_changed_writer_snapshot_stops_even_a_clean_plan(self):
        plan = self.plan()
        for changed in (
            dict(self.pull, mergeable_state="blocked"),
            dict(self.pull, mergeable=None),
            dict(self.pull, labels=[{"name": "manual merge"}]),
            dict(self.pull, head=dict(self.pull["head"], sha=STALE)),
            dict(self.pull, base=dict(self.pull["base"], sha=STALE)),
        ):
            for first, second in ((changed, self.pull), (self.pull, changed)):
                self.writer.get.side_effect = [self.owner, first, second]
                with self.assertRaises(Manual):
                    self.apply(plan)
        self.writer.squash.assert_not_called()

    def test_stale_only_requests_one_refresh_per_head(self):
        self.parent = STALE
        runner.classify.return_value = Candidate(12, HEAD, STALE, CHANGES, ("receipt",))
        decision = self.plan()
        self.assertEqual(decision["action"], "rebase")
        self.apply(decision)
        self.writer.get.assert_called_once_with("user")
        message = runner.refresh_message(HEAD)
        self.writer.rebase.assert_called_once_with(ROOT, 12, message)
        self.comments.append({"user": {"id": OWNER_ID}, "body": message})
        self.assertIsNone(self.plan())
        with self.assertRaises(Manual):
            self.apply(decision)
        self.writer.rebase.assert_called_once()
        self.writer.squash.assert_not_called()

    def test_new_approval_blockers_or_invalid_context_prevent_writes(self):
        original = self.plan()
        for change in (
            lambda: self.pull.update(draft=True),
            lambda: self.pull["head"].update(sha="f" * 40),
            lambda: self.pull["base"].update(sha=STALE),
            lambda: self.pull.update(mergeable_state="blocked"),
            lambda: self.owner.update(id=1),
            lambda: self.integration.update(conclusion="failure"),
            lambda: setattr(self, "parent", STALE),
            lambda: setattr(self, "base", STALE),
            lambda: setattr(runner.checks.blockers, "return_value", ["review pending"]),
        ):
            with (
                self.subTest(change=change),
                patch.dict(self.pull, deepcopy(self.pull)),
                patch.dict(self.owner),
                patch.dict(self.integration),
            ):
                self.base = self.parent = PARENT
                change()
                with self.assertRaises(Manual):
                    self.apply(original)
        self.writer.squash.assert_not_called()
        self.writer.rebase.assert_not_called()

    def test_race_during_checks_rechecks_label_and_branch(self):
        decision = self.plan()

        def hold(*args, **kwargs):
            self.pull["labels"] = [{"name": "manual merge"}]
            return []

        runner.checks.blockers.side_effect = hold
        with self.assertRaises(Manual):
            self.apply(decision)
        self.pull["labels"] = []

        def advance(*args, **kwargs):
            self.base = STALE
            return []

        runner.checks.blockers.side_effect = advance
        with self.assertRaises(Manual):
            self.apply(decision)
        self.writer.squash.assert_not_called()

    def test_invalid_or_incomplete_evidence_does_not_become_a_plan(self):
        runner.checks.blockers.return_value = ["not green"]
        self.assertIsNone(self.plan())
        runner.classify.side_effect = ValueError("untrusted summary text")
        self.assertIsNone(self.plan())
        self.assertNotIn("untrusted", str(runner.report.call_args_list))
        self.integration["status"] = "in_progress"
        with self.assertRaises(Manual):
            self.plan()

    def test_final_registry_reviews_and_both_live_refs_can_stop_merge(self):
        decision = self.plan()
        runner.recheck_registry.side_effect = Manual("yanked")
        with self.assertRaises(Manual):
            self.apply(decision)
        runner.recheck_registry.side_effect = None
        runner.checks.review_blockers.return_value = ["late changes requested"]
        with self.assertRaises(Manual):
            self.apply(decision)

        def move_head(*args):
            self.pull["head"]["sha"] = STALE
            return []

        runner.checks.review_blockers.side_effect = move_head
        with self.assertRaises(Manual):
            self.apply(decision)
        self.writer.squash.assert_not_called()

    def test_unsafe_or_tampered_decision_not_executed(self):
        for change in (
            dict(base=STALE),
            dict(action="rebase"),
            dict(action="delete"),
            dict(head="hello"),
            dict(number="12"),
            dict(changes=[["pyyaml", "1.0.0", "2.0.0"]]),
        ):
            with self.subTest(change=change), self.assertRaises(Manual):
                self.apply({**self.plan(), **change})
        self.writer.squash.assert_not_called()
        self.writer.rebase.assert_not_called()

    def test_dispatch_and_schedule_only_from_the_owner_and_default_ref(self):
        env = dict(
            GITHUB_REPOSITORY=f"{OWNER}/{REPO}",
            GITHUB_REPOSITORY_ID="1005638086",
            GITHUB_REF="refs/heads/master",
            GITHUB_SHA=PARENT,
            GITHUB_ACTOR_ID=str(OWNER_ID),
            GITHUB_TRIGGERING_ACTOR=OWNER,
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_RUN_ATTEMPT="1",
            GH_TOKEN="read",
        )
        with (
            patch("sys.argv", ["maintenance", "plan"]),
            patch.object(runner, "plan", return_value=None) as preview,
        ):
            for key, value in (
                ("GITHUB_REPOSITORY", "other/DUMB_docs"),
                ("GITHUB_EVENT_NAME", "pull_request_target"),
                ("GITHUB_REF", "refs/heads/feature"),
                ("GITHUB_ACTOR_ID", "1"),
                ("GITHUB_TRIGGERING_ACTOR", "other"),
                ("GITHUB_RUN_ATTEMPT", "2"),
            ):
                with (
                    patch.dict(os.environ, {**env, key: value}, clear=True),
                    self.assertRaises(Manual),
                ):
                    runner.main()
            preview.assert_not_called()
            with (
                patch("sys.argv", ["maintenance", "apply"]),
                patch.dict(os.environ, env, clear=True),
                patch.object(runner, "apply") as write,
            ):
                runner.main()
                write.assert_not_called()
                self.assertIn("No changes made", runner.report.call_args.args[0])
            for event in ("schedule", "workflow_dispatch"):
                with patch.dict(
                    os.environ, {**env, "GITHUB_EVENT_NAME": event}, clear=True
                ):
                    runner.main()
            self.assertEqual(preview.call_count, 2)

    def test_only_fresh_writer_job_can_access_owner_token(self):
        workflow = yaml.safe_load(
            (
                Path(__file__).resolve().parents[1]
                / ".github/workflows/dependabot-merge.yml"
            ).read_text()
        )
        trigger = workflow[True]
        self.assertEqual(set(trigger), {"schedule", "workflow_dispatch"})
        self.assertEqual(
            trigger["workflow_dispatch"]["inputs"]["mode"]["default"], "preview"
        )
        self.assertEqual(set(workflow["permissions"].values()), {"read"})
        jobs = workflow["jobs"]
        self.assertEqual(set(jobs), {"plan", "apply"})
        self.assertNotIn("secrets.", str(jobs["plan"]))
        self.assertIn("vars.DEPENDABOT_MERGE_ENABLED == 'true'", jobs["apply"]["if"])
        self.assertIn("inputs.mode == 'apply'", jobs["apply"]["if"])
        self.assertEqual(jobs["apply"]["needs"], "plan")
        self.assertNotIn("secrets.", str(jobs["apply"]["steps"][:-1]))
        for job in jobs.values():
            checkout = job["steps"][0]["with"]
            self.assertEqual(checkout["ref"], "${{ github.sha }}")
            self.assertFalse(checkout["persist-credentials"])
            self.assertEqual(checkout["sparse-checkout"], "/scripts/dependabot_policy/")
