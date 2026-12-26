"""Select one change on a read-only runner; recheck it on a fresh writer."""

import json
import os
import sys

from . import checks
from .api import GitHub, Unavailable
from .policy import (
    BOT,
    OWNER,
    OWNER_ID,
    PROJECTS,
    SHA,
    Manual,
    classify,
    identity,
    recheck_registry,
    require,
    version_allowed,
)


def report(message):
    print(message)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as out:
            print(message, end="\n\n", file=out)


def current(repo, get):
    branch = PROJECTS[repo][1]
    result = get(f"repos/{OWNER}/{repo}/git/ref/heads/{branch}")
    require(
        result["ref"] == f"refs/heads/{branch}"
        and result["object"]["type"] == "commit",
        "unexpected integration ref",
    )
    return result["object"]["sha"]


def ready(repo, base, get):
    require(current(repo, get) == base, "integration branch advanced")
    workflow = "deploy" if repo == "DUMB_docs" else "ci"
    runs = get(
        f"repos/{OWNER}/{repo}/actions/workflows/{workflow}.yml/runs?event=push&head_sha={base}&per_page=1"
    )["workflow_runs"]
    require(
        runs
        and runs[0]["event"] == "push"
        and runs[0]["head_sha"] == base
        and runs[0]["head_branch"] == PROJECTS[repo][1]
        and runs[0]["status"] == "completed"
        and runs[0]["conclusion"] == "success",
        "waiting for successful integration push CI",
    )


def refresh_message(head):
    return f"@dependabot rebase\n\n<!-- dependabot-maintenance:{head} -->"


def validate_action(repo, pr, action, base, api, *, planning=False):
    if action == "merge":
        require(pr["base"]["sha"] == base, "PR base not current")
        reasons = checks.blockers(repo, pr, api.get, api.graphql, planning=planning)
    else:
        reasons = checks.review_blockers(repo, pr, api.graphql)
        message = refresh_message(pr["head"]["sha"])
        comments = api.get(
            f"repos/{OWNER}/{repo}/issues/{pr['number']}/comments?per_page=100"
        )
        require(len(comments) < 100, "incomplete refresh history")
        require(
            not any(
                c["user"]["id"] == OWNER_ID and c["body"] == message for c in comments
            ),
            "already requested a refresh of this head",
        )
    if reasons:
        raise Manual(reasons[0])


def plan(repo, base, api):
    """Never import candidate code. Emit only policy-selected, bounded values."""
    root = f"repos/{OWNER}/{repo}"
    branch = PROJECTS[repo][1]
    ready(repo, base, api.get)
    pulls = api.get(f"{root}/pulls?state=open&base={branch}&per_page=100")
    require(len(pulls) < 100, "incomplete PR list")
    decisions = []
    for row in sorted(pulls, key=lambda p: p["number"]):
        if row["user"]["login"] != BOT:
            continue
        number = row["number"]
        require(type(number) is int and number > 0, "invalid PR number")
        try:
            pr = api.get(f"{root}/pulls/{number}")
            require(pr["number"] == number, "PR identity changed")
            candidate = classify(repo, pr, api.get)
            action = "merge" if candidate.parent == base else "rebase"
            if action == "merge" and pr["mergeable_state"] == "blocked":
                report(
                    f"- #{number}: read-only identity reports blocked; checking independent evidence"
                )
            validate_action(repo, pr, action, base, api, planning=True)
            decisions.append(
                dict(
                    action=action,
                    number=number,
                    head=candidate.head,
                    parent=candidate.parent,
                    base=base,
                    changes=candidate.changes,
                    receipts=candidate.receipts,
                )
            )
            changes = ", ".join(
                f"{name} {old} → {new}" for name, old, new in candidate.changes
            )
            status = (
                "merge candidate pending owner checks"
                if action == "merge"
                else "eligible for rebase"
            )
            report(f"- #{number}: {status} ({changes})")
        except Manual as exc:
            report(f"- #{number}: held — {exc}")
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            RecursionError,
        ):
            report(f"- #{number}: held — unsupported change or incomplete evidence")
    if not decisions:
        report("No eligible action.")
        return None
    # Prefer a tested head to starting more CI that would be invalidated by it.
    choice = min(decisions, key=lambda d: d["action"] != "merge")
    report(
        f"Selected: {choice['action']} #{choice['number']}. Planning made no changes."
    )
    return choice


def apply(repo, base, decision, api, writer):
    """The plan is an internal job output, never dispatch input or a PR artifact."""
    root = f"repos/{OWNER}/{repo}"
    action, number, head = (decision[k] for k in ("action", "number", "head"))
    parent, changes = decision["parent"], decision["changes"]
    require(
        decision["base"] == base
        and SHA.fullmatch(head)
        and SHA.fullmatch(parent)
        and type(number) is int
        and number > 0
        and action in {"merge", "rebase"}
        and (action == "merge") == (parent == base)
        and 0 < len(changes) <= 20
        and all(version_allowed(repo, *c) for c in changes),
        "invalid plan",
    )
    owner = writer.get("user")
    require(
        owner["id"] == OWNER_ID and owner["login"] == OWNER, "expected owner credential"
    )
    ready(repo, base, api.get)
    commit = api.get(f"{root}/commits/{head}")
    require(
        commit["sha"] == head and [p["sha"] for p in commit["parents"]] == [parent],
        "commit no longer matches the plan",
    )

    def reread():
        # Only the verified writer can confirm its own merge eligibility.
        # Keep PR file parsing, reviews, CI, rules and scans on the reader.
        reader = writer if action == "merge" else api
        pr = reader.get(f"{root}/pulls/{number}")
        identity(repo, pr)
        require(pr["number"] == number and pr["head"]["sha"] == head, "PR head changed")
        if action == "merge":
            require(
                pr["base"]["sha"] == base
                and pr["mergeable"] is True
                and pr["mergeable_state"] == "clean",
                "owner merge state not clean or base changed",
            )
        return pr

    validate_action(repo, reread(), action, base, api)
    recheck_registry(repo, changes, decision["receipts"])
    # A maintainer can object during the slower CI and registry queries.
    reasons = checks.review_blockers(repo, reread(), api.graphql)
    if reasons:
        raise Manual(reasons[0])
    if action == "rebase":
        require(current(repo, api.get) == base, "integration branch advanced")
        writer.rebase(root, number, refresh_message(head))
        report(
            f"Requested a Dependabot rebase of #{number}. New CI is required before merge."
        )
        return
    name, _, version = changes[0]
    kind = "fix" if repo == "DUMB_docs" else "build"
    title = (
        f"{kind}(deps): update {name} to {version} (#{number})"
        if len(changes) == 1
        else f"{kind}(deps): update {len(changes)} linked dependencies (#{number})"
    )
    # Last read observes both live refs together; REST also checks the head
    # inside the write. Do not substitute the PR's cached base SHA here.
    checks.require_live_refs(repo, number, head, base, api.graphql)
    merged = writer.squash(root, number, head, title)
    report(f"Squashed #{number} as {merged}.")
    # GitHub's merge API pins the head but not the base. Surface a race; never
    # retry an ambiguous write, auto-revert or merge a second PR in this run.
    result = api.get(f"{root}/commits/{merged}")
    require(
        result["sha"] == merged
        and [p["sha"] for p in result["parents"]] == [base]
        and result["commit"]["tree"]["sha"] == commit["commit"]["tree"]["sha"],
        "inspect merged commit: unexpected parent or tree",
    )


def main():
    (command,) = sys.argv[1:]
    env = os.environ
    repo = env["GITHUB_REPOSITORY"].removeprefix(OWNER + "/")
    require(repo in PROJECTS, "unknown project")
    project, branch = PROJECTS[repo]
    base = env["GITHUB_SHA"]
    require(
        env["GITHUB_REPOSITORY"] == f"{OWNER}/{repo}"
        and env["GITHUB_REPOSITORY_ID"] == str(project)
        and env["GITHUB_REF"] == f"refs/heads/{branch}"
        and SHA.fullmatch(base)
        and env["GITHUB_ACTOR_ID"] == str(OWNER_ID)
        and env["GITHUB_TRIGGERING_ACTOR"] == OWNER
        and env["GITHUB_EVENT_NAME"] in {"workflow_dispatch", "schedule"}
        and env["GITHUB_RUN_ATTEMPT"] == "1",
        "not the trusted integration workflow",
    )
    api = GitHub(env["GH_TOKEN"])
    if command == "plan":
        decision = plan(repo, base, api)
        if decision:
            with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
                print(
                    "decision=" + json.dumps(decision, separators=(",", ":")), file=out
                )
    elif command == "apply":
        if not env.get("DEPENDABOT_MERGE_TOKEN"):
            report(
                "::warning::Waiting for the DEPENDABOT_MERGE_TOKEN Actions secret. No changes made."
            )
            return
        apply(
            repo,
            base,
            json.loads(env["DECISION"]),
            api,
            GitHub(env["DEPENDABOT_MERGE_TOKEN"]),
        )
    else:
        raise Manual("unknown mode")


if __name__ == "__main__":
    try:
        main()
    except (Manual, Unavailable) as exc:
        report(
            f"Stopped: {exc}. Check the repository, token permissions and latest checks."
        )
        sys.exit(1)
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        RecursionError,
    ):
        report("Stopped: invalid context or incomplete GitHub response.")
        sys.exit(1)
