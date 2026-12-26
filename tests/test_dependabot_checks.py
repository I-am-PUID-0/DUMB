"""Coverage and review receipts are necessary, never inferred from PR badges."""

from copy import deepcopy
import unittest

from scripts.dependabot_policy.checks import _WORKFLOWS, blockers, review_blockers

GREEN = {"status": "completed", "conclusion": "success"}
HEAD = "a" * 40
BASE = "b" * 40


def page(key, rows):
    return {"total_count": len(rows), key: rows}


class Evidence:
    """Small synthetic Actions runs, each job tied to its actual check suite."""

    def __init__(self, repo="DUMB"):
        self.repo = repo
        self.name = f"I-am-PUID-0/{repo}"
        self.root = "repos/" + self.name
        self.pr = {
            "number": 12,
            "mergeable": True,
            "mergeable_state": "clean",
            "user": {"login": "dependabot[bot]"},
            "head": {"sha": HEAD, "ref": "dependabot/pip/example"},
            "base": {"sha": BASE, "ref": "master" if repo == "DUMB_docs" else "dev"},
        }
        self.rabbit = {
            "creator": {"login": "coderabbitai"},
            "context": "CodeRabbit",
            "state": "SUCCESS",
            "description": "Review skipped: bot user not eligible for review",
        }
        self.review = {
            "headRefOid": HEAD,
            "state": "OPEN",
            "isDraft": False,
            "reviewDecision": None,
            "reviews": {"totalCount": 0},
            "latestOpinionatedReviews": {"totalCount": 0, "nodes": []},
            "reviewThreads": {"totalCount": 0, "nodes": []},
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "oid": HEAD,
                            "status": {"state": "SUCCESS", "contexts": [self.rabbit]},
                        }
                    }
                ]
            },
        }
        self.codeql = {
            **GREEN,
            "name": "CodeQL",
            "id": 0,
            "head_sha": HEAD,
            "app": {"id": 57789},
        }
        self.checks = [self.codeql]
        self.runs = []
        self.jobs = {}
        self.requirement = {"context": "CI gate", "integration_id": 15368}
        self.responses = {
            f"rules/branches/{self.pr['base']['ref']}?per_page=100": [
                {
                    "type": "required_status_checks",
                    "parameters": {"required_status_checks": [self.requirement]},
                }
            ]
        }
        for rid, (name, contract) in enumerate(_WORKFLOWS[repo].items(), 1):
            run = {
                **GREEN,
                "id": rid,
                "run_number": 3,
                "run_attempt": 1,
                "event": "pull_request",
                "path": f".github/workflows/{name}.yml",
                "repository": {"full_name": self.name},
                "head_repository": {"full_name": self.name},
                "head_sha": HEAD,
                "head_branch": self.pr["head"]["ref"],
                "check_suite_id": rid,
                "pull_requests": [deepcopy(self.pr)],
            }
            self.runs.append(run)
            jobs = []
            for title, names in contract.items():
                check = {
                    **GREEN,
                    "name": title,
                    "id": len(self.checks),
                    "head_sha": HEAD,
                    "app": {"id": 15368},
                    "check_suite": {"id": rid},
                }
                self.checks.append(check)
                job = {
                    **check,
                    "run_id": rid,
                    "run_attempt": 1,
                    "steps": [{**GREEN, "name": step} for step in sorted(names)],
                }
                self.jobs[title] = job
                jobs.append(job)
            self.responses[f"actions/runs/{rid}/attempts/1/jobs?per_page=100"] = page(
                "jobs", jobs
            )
        self.alerts = []

    def graphql(self, query, variables):
        assert variables == {"repo": self.repo, "number": 12}
        return {"repository": {"pullRequest": self.review}}

    def evaluate(self, *, planning=False):
        self.responses[
            f"actions/runs?event=pull_request&head_sha={HEAD}&per_page=100"
        ] = page("workflow_runs", self.runs)
        self.responses[f"commits/{HEAD}/check-runs?per_page=100"] = page(
            "check_runs", self.checks
        )
        self.responses[
            "code-scanning/alerts?ref=refs/pull/12/merge&state=open&per_page=1"
        ] = self.alerts
        return blockers(
            self.repo,
            self.pr,
            lambda path: self.responses[path.removeprefix(self.root + "/")],
            self.graphql,
            planning=planning,
        )

    def default_setup(self):
        ref = "refs/heads/" + self.pr["base"]["ref"]
        categories = [
            "/language:python",
            "/language:actions",
            "/language:javascript-typescript",
        ]
        self.codeql.update(
            conclusion="neutral",
            output={
                "title": "3 configurations not found",
                "summary": "**Warning**: Code scanning cannot determine the alerts introduced by this pull request, "
                f"because 3 configurations present on `{ref}` were not found:\n\n### Default setup\n\n"
                + "\n".join(
                    f"* :question:&nbsp;&nbsp;`{name}`" for name in sorted(categories)
                )
                + f"\n\n\n[View all branch alerts](/{self.name}/security/code-scanning?"
                "query=pr%3A12+tool%3ACodeQL+is%3Aopen).",
            },
        )
        self.analyses = [
            {
                "commit_sha": BASE,
                "ref": ref,
                "analysis_key": "dynamic/github-code-scanning/codeql:analyze",
                "category": name,
                "error": "",
            }
            for name in categories
        ]
        self.responses[
            f"code-scanning/analyses?ref={ref}&tool_name=CodeQL&per_page=100"
        ] = self.analyses


class DependabotChecksTests(unittest.TestCase):
    def test_full_real_job_names_and_skipped_integration_steps(self):
        for repo, job_name, step in (
            ("DUMB", "Python 3.11", "Unit tests"),
            ("DUMB", "Python 3.12", "Root Audiobookshelf build ownership regressions"),
            ("DUMB", "Conventional Commits", "Run webiny/action-conventional-commits"),
            ("dmbdb", "Source browser regressions", "Embedded UI browser regressions"),
            (
                "dmbdb",
                "Unit tests, build and packaged browser",
                "Built embedded UI browser regressions",
            ),
            ("dmbdb", "JavaScript and TypeScript", "Analyze"),
            (
                "DUMB_docs",
                "Validate release and development docs",
                "Build release and development channels",
            ),
            ("DUMB_docs", "security", "Audit workflows with zizmor"),
        ):
            with self.subTest(repo=repo, job=job_name):
                evidence = Evidence(repo)
                receipt = next(
                    s for s in evidence.jobs[job_name]["steps"] if s["name"] == step
                )
                if job_name == "Conventional Commits":
                    receipt["name"] += "@" + "1" * 40
                self.assertEqual(evidence.evaluate(), [])
                receipt["conclusion"] = "skipped"
                self.assertTrue(evidence.evaluate())

    def test_latest_matching_workflow_supersedes_old_failures_not_newer_pending(self):
        evidence = Evidence()
        earlier = {**evidence.runs[0], "run_number": 2, "conclusion": "cancelled"}
        evidence.runs.append(earlier)
        self.assertEqual(evidence.evaluate(), [])
        earlier.update(run_number=4, status="queued", conclusion=None)
        self.assertTrue(evidence.evaluate())
        earlier.update(
            run_number=3, run_attempt=2, status="completed", conclusion="failure"
        )
        self.assertTrue(evidence.evaluate())

    def test_green_must_be_the_correct_pr_run_and_check(self):
        for change in (
            lambda e: e.pr.update(mergeable_state="blocked"),
            lambda e: e.responses["rules/branches/dev?per_page=100"].append(
                {"type": "required_deployments"}
            ),
            lambda e: e.requirement.update(context="Additional validation"),
            lambda e: e.requirement.update(integration_id=5),
            lambda e: e.runs.pop(),
            lambda e: e.runs[0].update(head_sha="unknown"),
            lambda e: e.runs[0].update(head_branch="other"),
            lambda e: e.runs[0].update(event="push"),
            lambda e: e.runs[0]["head_repository"].update(full_name="other/DUMB"),
            lambda e: e.runs[0]["pull_requests"][0].update(number=13),
            lambda e: e.runs[0]["pull_requests"][0]["base"].update(sha="old"),
            lambda e: e.jobs["Python 3.11"].update(run_attempt=0),
            lambda e: e.jobs["CI gate"].update(conclusion="cancelled"),
            lambda e: e.checks[1]["app"].update(id=99),
            lambda e: e.checks[1].update(head_sha="wrong"),
            lambda e: e.checks[1]["check_suite"].update(id=100),
            lambda e: e.checks.pop(),
            lambda e: e.checks.append(
                {**e.checks[1], "id": 999, "name": "extra", "conclusion": "failure"}
            ),
            lambda e: e.alerts.append({"number": 1}),
        ):
            with self.subTest(change=change):
                e = Evidence()
                change(e)
                self.assertTrue(e.evaluate())

    def test_restricted_reader_can_only_nominate_a_conflict_free_fully_checked_head(
        self,
    ):
        e = Evidence()
        e.pr["mergeable_state"] = "blocked"
        self.assertTrue(e.evaluate(planning=True))  # No update restriction.
        e.responses["rules/branches/dev?per_page=100"].append({"type": "update"})
        self.assertEqual(e.evaluate(planning=True), [])
        self.assertTrue(e.evaluate())  # It cannot authorize the write.
        for fields in (
            {"mergeable": None},
            {"mergeable": False},
            {"mergeable_state": "unknown"},
            {"mergeable_state": "dirty"},
            {"mergeable_state": "unstable"},
            {"mergeable_state": "behind"},
            {"mergeable_state": None},
        ):
            with self.subTest(fields=fields):
                original = e.pr.copy()
                e.pr.update(fields)
                self.assertTrue(e.evaluate(planning=True))
                e.pr = original
        e.review["reviewDecision"] = "CHANGES_REQUESTED"
        self.assertTrue(e.evaluate(planning=True))
        e.review["reviewDecision"] = None
        e.alerts.append({"number": 1})
        self.assertTrue(e.evaluate(planning=True))
        e.alerts.clear()
        e.jobs["Python 3.11"]["conclusion"] = "failure"
        self.assertTrue(e.evaluate(planning=True))

    def test_rebase_review_safety_and_explicit_bot_skip(self):
        for change in (
            lambda e: e.review.update(isDraft=True),
            lambda e: e.review.update(headRefOid="changed"),
            lambda e: e.review.update(reviewDecision="REVIEW_REQUIRED"),
            lambda e: e.review["reviews"].update(totalCount=1),
            lambda e: e.review["reviewThreads"].update(totalCount=1),
            lambda e: e.review["reviewThreads"].update(
                totalCount=1, nodes=[{"isResolved": False}]
            ),
            lambda e: e.review["latestOpinionatedReviews"].update(
                totalCount=1, nodes=[{"state": "CHANGES_REQUESTED"}]
            ),
            lambda e: e.rabbit.update(state="PENDING"),
            lambda e: e.rabbit.update(
                description="Review skipped: rate limit exceeded"
            ),
            lambda e: e.rabbit.update(creator=None),
        ):
            with self.subTest(change=change):
                e = Evidence()
                change(e)
                self.assertTrue(review_blockers(e.repo, e.pr, e.graphql))

    def test_neutral_is_limited_to_the_known_dependabot_default_setup_gap(self):
        for repo in ("DUMB", "DUMB_docs", "dmbdb"):
            e = Evidence(repo)
            e.default_setup()
            self.assertEqual(bool(e.evaluate()), repo == "dmbdb")
        for change in (
            lambda e: e.codeql["output"].update(summary="other warning"),
            lambda e: e.codeql.update(app={"id": 999}),
            lambda e: e.pr["user"].update(login="other"),
            lambda e: e.analyses.pop(),
            lambda e: e.analyses[0].update(error="failed"),
            lambda e: e.analyses[0].update(commit_sha="old"),
            lambda e: e.jobs["security"].update(conclusion="failure"),
        ):
            with self.subTest(change=change):
                e = Evidence()
                e.default_setup()
                change(e)
                self.assertTrue(e.evaluate())
