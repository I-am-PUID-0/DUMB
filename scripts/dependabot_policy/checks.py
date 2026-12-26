"""Read-only merge evidence. Never load or run code from the candidate PR."""

from .policy import PROJECTS, require

_REFS = """query($repo: String!, $number: Int!) {
  repository(owner: "I-am-PUID-0", name: $repo) {
    pullRequest(number: $number) {
      headRef { target { oid } }
      baseRef { name target { oid } }
    }
  }
}"""


def require_live_refs(repo, number, head, base, graphql):
    data = graphql(_REFS, {"repo": repo, "number": number})
    pr = data["repository"]["pullRequest"]
    require(
        pr["baseRef"]["name"] == PROJECTS[repo][1]
        and pr["baseRef"]["target"]["oid"] == base
        and pr["headRef"]["target"]["oid"] == head,
        "PR branches advanced before merge",
    )


_REVIEW = """query($repo: String!, $number: Int!) {
  repository(owner: "I-am-PUID-0", name: $repo) {
    pullRequest(number: $number) {
      headRefOid state isDraft reviewDecision
      reviews(first: 1, states: [PENDING]) { totalCount }
      latestOpinionatedReviews(first: 100) { totalCount nodes { state } }
      reviewThreads(first: 100) { totalCount nodes { isResolved } }
      commits(last: 1) { nodes { commit {
        oid status { state contexts { context state description creator { login } } }
      } } }
    }
  }
}"""

# A trusted job name alone is insufficient: reduced CI can finish successfully
# without running the integration steps. The same names are used in the gate.
_PYTHON = {
    "Unit tests",
    "Root Audiobookshelf build ownership regressions",
    "PHP conversion compatibility",
    "Security checks",
}
_GATE = {"CI gate": {"Require every validation job to succeed"}}
_ROUTE = {"Select CI coverage": {"Classify the checked-out changes"}, **_GATE}
_SECURITY = {
    "security": {
        "Select scanner policy from the actual merge base",
        "Audit workflows with zizmor",
        "Scan every PR commit or all branches and tags with Gitleaks",
    }
}
_CONVENTIONAL = {"Conventional Commits": {"Run webiny/action-conventional-commits"}}
_WORKFLOWS = {
    "DUMB": {
        "ci": {
            **_ROUTE,
            "Python 3.11": _PYTHON,
            "Python 3.12": _PYTHON,
            "Dev version automation": {
                "Dev release calculation regressions",
                "Release calculator dependency audit",
            },
        },
        "conventional-commits": _CONVENTIONAL,
        "security-checks": _SECURITY,
    },
    "dmbdb": {
        "ci": {
            **_ROUTE,
            "Node 24": {"Verify planned Node coverage"},
            "Unit tests, build and packaged browser": {
                "Unit tests",
                "Production build",
                "Built embedded UI browser regressions",
            },
            "Source browser regressions": {"Embedded UI browser regressions"},
            "Dev version automation": {
                "Test release calculation and guarded publication",
                "Audit release calculator dependencies",
            },
        },
        "conventional-commits": _CONVENTIONAL,
        "security-checks": _SECURITY,
        "codeql": {"JavaScript and TypeScript": {"Analyze"}},
    },
    "DUMB_docs": {
        "deploy": {
            **_GATE,
            "Validate release and development docs": {
                "Test documentation tooling",
                "Build release and development channels",
                "Audit release metadata and links",
                "Audit development metadata and links",
                "Audit reader paths and audience boundaries",
            },
        },
        "security-checks": _SECURITY,
    },
}


def review_blockers(repo: str, pr: dict, graphql) -> list[str]:
    """Also used before a refresh, when stale CI is not yet a merge decision."""
    data = graphql(_REVIEW, {"repo": repo, "number": pr["number"]})
    current = data["repository"]["pullRequest"]
    head = pr["head"]["sha"]
    if (
        not current
        or current["headRefOid"] != head
        or current["state"] != "OPEN"
        or current["isDraft"] is not False
    ):
        return ["PR changed or unavailable"]
    # Optional reviewer requests (automatically assigned on app PRs) are not
    # submitted reviews. Check actual opinions, including non-required ones.
    opinions = current["latestOpinionatedReviews"]
    threads = current["reviewThreads"]
    if (
        current["reviewDecision"] not in (None, "APPROVED")
        or current["reviews"]["totalCount"] != 0
        or opinions["totalCount"] != len(opinions["nodes"])
        or any(r["state"] != "APPROVED" for r in opinions["nodes"])
        or threads["totalCount"] != len(threads["nodes"])
        or any(t["isResolved"] is not True for t in threads["nodes"])
    ):
        return ["Review pending, unresolved or incomplete"]
    commit = current["commits"]["nodes"][0]["commit"]
    status = commit["status"]
    if commit["oid"] != head or not status or status["state"] != "SUCCESS":
        return ["Commit status not successful"]
    rabbit = [row for row in status["contexts"] if row["context"] == "CodeRabbit"]
    # CodeRabbit intentionally skips bot-authored PRs. This exact status is
    # advisory, not approval. A failed, paused or rate-limited review is not it.
    if (
        len(rabbit) != 1
        or rabbit[0]["state"] != "SUCCESS"
        or (rabbit[0]["creator"] or {}).get("login") != "coderabbitai"
        or rabbit[0]["description"]
        not in (
            "Review completed",
            "Review skipped: bot user not eligible for review",
        )
    ):
        return ["Review status incomplete"]
    return []


def _green(item):
    return item.get("status") == "completed" and item.get("conclusion") == "success"


def _page(response, key):
    # A partial page could hide a superseding run, job or check.
    if response["total_count"] != len(response[key]):
        raise ValueError("Incomplete GitHub evidence")
    return response[key]


def _validated_run(run, pr, root, required, checks, get):
    if not _green(run) or not any(
        p["number"] == pr["number"]
        and all(
            p[k]["ref"] == pr[k]["ref"] and p[k]["sha"] == pr[k]["sha"]
            for k in ("head", "base")
        )
        for p in run["pull_requests"]
    ):
        return False
    rid, attempt = run["id"], run["run_attempt"]
    jobs = _page(
        get(f"{root}/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100"), "jobs"
    )
    selected = [j for j in jobs if j["name"] in required]
    if (
        len(selected) != len(required)
        or {j["name"] for j in selected} != required.keys()
    ):
        return False
    for job in selected:
        check = checks.get(job["id"])
        if (
            not _green(job)
            or job["run_id"] != rid
            or job["run_attempt"] != attempt
            or job["head_sha"] != run["head_sha"]
            or not check
            or not _green(check)
            or check["name"] != job["name"]
            or check["app"]["id"] != 15368
            or check["check_suite"]["id"] != run["check_suite_id"]
        ):
            return False
        steps = {s["name"].split("@", 1)[0] for s in job["steps"] if _green(s)}
        if not required[job["name"]] <= steps:
            return False
    return True


def _codeql(repo, root, pr, checks, get):
    reports = [
        c for c in checks.values() if c["name"] == "CodeQL" and c["app"]["id"] == 57789
    ]
    if len(reports) != 1:
        return False
    check = reports[0]
    if _green(check):
        return True
    # Default setup intentionally doesn't analyze Dependabot PRs. Only accept
    # the specific missing-default-configurations notice and require successful
    # base analyses for every reported language. This isn't a green PR scan.
    ref = "refs/heads/" + pr["base"]["ref"]
    categories = {
        "/language:actions",
        "/language:javascript-typescript",
        "/language:python",
    }
    output = check["output"]
    expected_summary = (
        "**Warning**: Code scanning cannot determine the alerts introduced by this pull request, "
        f"because 3 configurations present on `{ref}` were not found:\n\n### Default setup\n\n"
        + "\n".join(
            f"* :question:&nbsp;&nbsp;`{category}`" for category in sorted(categories)
        )
        + f"\n\n\n[View all branch alerts](/I-am-PUID-0/{repo}/security/code-scanning?"
        f"query=pr%3A{pr['number']}+tool%3ACodeQL+is%3Aopen)."
    )
    if (
        repo == "dmbdb"
        or pr["user"]["login"] != "dependabot[bot]"
        or check["status"] != "completed"
        or check["conclusion"] != "neutral"
        or output["title"] != "3 configurations not found"
        or output["summary"] != expected_summary
    ):
        return False
    analyses = get(
        f"{root}/code-scanning/analyses?ref={ref}&tool_name=CodeQL&per_page=100"
    )
    matched = [
        a
        for a in analyses
        if a["commit_sha"] == pr["base"]["sha"]
        and a["ref"] == ref
        and a["analysis_key"] == "dynamic/github-code-scanning/codeql:analyze"
    ]
    return {a["category"] for a in matched} == categories and all(
        a["error"] == "" for a in matched
    )


def blockers(repo: str, pr: dict, get, graphql, *, planning=False) -> list[str]:
    """Collect evidence. A read-only nomination never authorizes the squash."""
    # The read-only Actions identity cannot update an owner-controlled branch.
    # A blocked status alone does not tell us why. Only a conflict-free head
    # with the actual update restriction may proceed to a separate owner check.
    provisional = planning and pr["mergeable_state"] == "blocked"
    if pr["mergeable"] is not True:
        return ["GitHub conflict or undetermined mergeability"]
    if not provisional and pr["mergeable_state"] != "clean":
        return ["GitHub merge state not clean"]
    reasons = review_blockers(repo, pr, graphql)
    if reasons:
        return reasons
    full_name = f"I-am-PUID-0/{repo}"
    root = f"repos/{full_name}"
    head = pr["head"]["sha"]
    # A new repository requirement needs an explicit evidence contract. Do
    # not assume an owner-authorized merge would be stopped by the ruleset.
    rules = get(f"{root}/rules/branches/{pr['base']['ref']}?per_page=100")
    known = {job for contract in _WORKFLOWS[repo].values() for job in contract}
    if (
        not rules
        or len(rules) >= 100
        or (provisional and not any(rule["type"] == "update" for rule in rules))
        or not any(rule["type"] == "required_status_checks" for rule in rules)
        or any(
            rule["type"]
            not in {
                "update",
                "deletion",
                "non_fast_forward",
                "required_linear_history",
                "required_status_checks",
                "pull_request",
                "code_scanning",
            }
            for rule in rules
        )
        or any(
            requirement["context"] not in known
            or requirement["integration_id"] != 15368
            for rule in rules
            if rule["type"] == "required_status_checks"
            for requirement in rule["parameters"]["required_status_checks"]
        )
    ):
        return ["Required check policy changed or incomplete"]
    runs = _page(
        get(f"{root}/actions/runs?event=pull_request&head_sha={head}&per_page=100"),
        "workflow_runs",
    )
    checks = {
        c["id"]: c
        for c in _page(
            get(f"{root}/commits/{head}/check-runs?per_page=100"), "check_runs"
        )
        if c["head_sha"] == head
    }
    # Known validation jobs are checked against their latest workflow attempt
    # below. Do not overlook a failed or pending independent check.
    for check in checks.values():
        if check["name"] in known and check["app"]["id"] == 15368:
            continue
        if check["name"] == "CodeQL" and check["app"]["id"] == 57789:
            continue
        if check["status"] != "completed" or check["conclusion"] not in {
            "success",
            "skipped",
        }:
            return ["Additional check pending or unsuccessful"]
    for name, required in _WORKFLOWS[repo].items():
        # A new run supersedes earlier cancellations on the same head. Never
        # use a previous green run if the newest attempt is partial or pending.
        latest = max(
            (
                r
                for r in runs
                if r["path"] == f".github/workflows/{name}.yml"
                and r["event"] == "pull_request"
                and r["head_sha"] == head
                and r["head_branch"] == pr["head"]["ref"]
                and r["repository"]["full_name"] == full_name
                and r["head_repository"]["full_name"] == full_name
            ),
            key=lambda r: (r["run_number"], r["run_attempt"]),
            default=None,
        )
        if not latest or not _validated_run(latest, pr, root, required, checks, get):
            return ["Required workflow or integration coverage incomplete"]
    if not _codeql(repo, root, pr, checks, get):
        return ["CodeQL evidence incomplete"]
    if (
        get(
            f"{root}/code-scanning/alerts?ref=refs/pull/{pr['number']}/merge&state=open&per_page=1"
        )
        != []
    ):
        return ["Open or unverified merge-ref alerts"]
    return []
