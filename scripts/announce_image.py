"""Announce a published DUMB image. Serialized by the Docker Image CI workflow."""

import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

BACKEND = "I-am-PUID-0/DUMB"
FRONTEND = "I-am-PUID-0/dmbdb"
SHA = re.compile("[0-9a-f]{40}")
CATEGORIES = {
    "feat": "Features",
    "fix": "Fixes",
    "perf": "Performance",
    "security": "Security",
}


def git(*args):
    return subprocess.check_output(
        ["git", *args], text=True, errors="replace", timeout=60
    ).rstrip("\n")


def changes(repo, commits):
    """Link only explicit local issue references, never prose numbers."""
    grouped = {}
    for sha, message in commits:
        if not SHA.fullmatch(sha):
            raise ValueError("Invalid change identity")
        subject, _, body = message.partition("\n")
        pr = re.search(r" \(#([1-9]\d{0,9})\)$", subject)
        url = f"https://github.com/{repo}"
        link = f"[{sha[:8]}]({url}/commit/{sha})"
        if pr:
            link = f"[PR #{pr[1]}]({url}/pull/{pr[1]})"
            subject = subject[: pr.start()]
        kind = re.match(r"^([a-z]+)(?:\(([^)]*)\))?(!)?: ", subject)
        category = "Other changes"
        if kind:
            category = (
                "Breaking changes" if kind[3] else CATEGORIES.get(kind[1], category)
            )
            scope = f"{kind[2]}: " if kind[2] else ""
            subject = scope + subject[kind.end() :]
        # Do not render markup or links supplied by a commit author.
        title = re.sub(r"https?://\S+", "(link omitted)", subject, flags=re.I)
        title = re.sub(r"[\[\]<>*~_|\x60\\@\x00-\x1f]", " ", title)
        title = " ".join(title.split())[:240]
        rows = grouped.setdefault(category, [])
        rows.append(f"- {title} · {link}")
        for number in dict.fromkeys(
            re.findall(r"(?im)^(?:Issue-ready:|Refs:?) +#([1-9]\d{0,9}) *$", body)
        ):
            rows.append(f"  - [Issue #{number}]({url}/issues/{number})")
    for category, rows in grouped.items():
        yield f"**{category}**"
        yield from rows


def dashboard_changes(previous, head):
    url = f"https://github.com/{FRONTEND}"
    if not previous:
        yield f"[Dashboard history]({url}/commits/{head})"
    elif previous == head:
        yield "No dashboard changes."
    else:
        compare = f"{previous}...{head}"
        yield f"[Compare dashboard revisions]({url}/compare/{compare})"
        # The exact compare link remains authoritative for large or divergent
        # histories. Never substitute today's branch tip for a baked revision.
        try:
            data = json.loads(
                subprocess.check_output(
                    ["gh", "api", f"repos/{FRONTEND}/compare/{compare}"],
                    timeout=30,
                    stderr=subprocess.DEVNULL,
                )
            )
            if data["status"] == "ahead" and data["total_commits"] == len(
                data["commits"]
            ):
                entries = [
                    (row["sha"], row["commit"]["message"]) for row in data["commits"]
                ]
                yield from list(changes(FRONTEND, entries))
        except (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError):
            print("Dashboard comparison unavailable; using the pinned comparison link.")


def lines(env, base, previous):
    version = env.get("DEV_VERSION") or env["VERSION"]
    sha = env["GITHUB_SHA"]
    frontend = env["FRONTEND_SHA"]
    url = f"https://github.com/{BACKEND}"
    if env["GITHUB_REF_NAME"] == "master":
        yield f"**[DUMB release {version}]({url}/releases/tag/{version})**"
    else:
        yield f"**[DUMB dev {version}]({url}/commit/{sha})**"
    yield (
        f"**Dashboard:** {env['FRONTEND_SOURCE']} / {env['FRONTEND_REF']} / "
        f"v{env['FRONTEND_PACKAGE_VERSION']} · [{frontend[:8]}](https://github.com/{FRONTEND}/commit/{frontend})"
    )
    yield f"[Build and bundled versions]({url}/actions/runs/{env['GITHUB_RUN_ID']})"
    yield from dashboard_changes(previous, frontend)
    yield f"**[Backend changes]({url}/compare/{base}...{sha})**"
    history = git(
        "log", "--reverse", "--no-merges", "-z", "--format=%H%x00%B", f"{base}..{sha}"
    )
    if not history:
        yield "No backend changes."
        return
    records = history.removesuffix("\0").split("\0")
    yield from changes(BACKEND, zip(records[::2], records[1::2], strict=True))


def messages(rows, role):
    """Keep links atomic and count the final serialized UTF-16 content."""
    if not re.fullmatch(r"\d{1,20}", role):
        raise ValueError("Invalid announcement role")

    def fits(content):
        return len(content.rstrip().encode("utf-16-le")) <= 4000

    parts = []
    part = f"<@&{role}> "
    has_row = False
    for row in rows:
        if not isinstance(row, str) or not row.strip():
            raise ValueError("Empty or invalid announcement line")
        if not fits(row):
            raise ValueError("Oversized announcement line")
        candidate = part + ("\n" if has_row else "") + row
        if not fits(candidate):
            if not has_row:
                raise ValueError("Announcement line does not fit with role mention")
            parts.append(part.rstrip())
            part = row
        else:
            part = candidate
        has_row = True
    if not has_row:
        raise ValueError("Empty announcement")
    parts.append(part.rstrip())
    return [
        {
            "content": part,
            "flags": 4,
            "allowed_mentions": {"parse": [], "roles": [role] if index == 0 else []},
        }
        for index, part in enumerate(parts)
    ]


def webhook_path(webhook):
    parsed = urlsplit(webhook)
    params = dict(parse_qsl(parsed.query))
    if (
        parsed.scheme != "https"
        or parsed.netloc not in {"discord.com", "discordapp.com"}
        or parsed.fragment
        or set(params) - {"wait", "thread_id"}
        or not re.fullmatch(
            r"/api(?:/v10)?/webhooks/[0-9]+/[A-Za-z0-9._-]+", parsed.path
        )
        or not params.get("thread_id", "0").isdigit()
    ):
        raise ValueError("Expected a Discord webhook")
    return parsed.path + "?" + urlencode({**params, "wait": "true"})


def post(path, message):
    # Discord's default wait=false does not guarantee persistence. Retry only
    # explicit rate-limit refusals, never a connection loss or uncertain 5xx.
    for attempt in range(4):
        conn = http.client.HTTPSConnection("discord.com", timeout=30)
        try:
            conn.request(
                "POST",
                path,
                json.dumps(message),
                {"Content-Type": "application/json", "User-Agent": "DUMB-release"},
            )
            response = conn.getresponse()
            data = json.loads(response.read(1024 * 1024))
            if response.status == 200 and re.fullmatch(r"[1-9]\d*", data.get("id", "")):
                return
            if response.status != 429 or attempt == 3:
                break
            delay = float(data["retry_after"])
            if not 0 <= delay <= 60:
                break
        finally:
            conn.close()
        time.sleep(math.ceil(delay))
    raise RuntimeError("Unconfirmed Discord delivery")


def read_note(ref, head):
    # Each channel has one ledger, anchored to its first publication. Read the
    # confirmed baseline independently of later, unannounced tags or attempts.
    listing = git("notes", "--ref=" + ref, "list")
    if not listing:
        return head, None
    blob, anchor = listing.split()
    ledger = json.loads(git("cat-file", "blob", blob))
    if ledger["pending"] is not None:
        raise ValueError("Inspect pending receipt before any further delivery")
    previous = ledger["sent"]
    if previous is not None:
        image = previous["image"]
        if not SHA.fullmatch(image["backend"]) or not SHA.fullmatch(image["frontend"]):
            raise ValueError("Unexpected announcement receipt")
        git("merge-base", "--is-ancestor", image["backend"], head)
    return anchor, previous


def announce(env, webhook):
    branch = env["GITHUB_REF_NAME"]
    head = env["GITHUB_SHA"]
    frontend = env["FRONTEND_SHA"]
    run = env["GITHUB_RUN_ID"]
    if (
        env["GITHUB_REPOSITORY"] != BACKEND
        or not run.isdigit()
        or env["GITHUB_ACTIONS"] != "true"
        or branch not in {"dev", "master"}
        or env["GITHUB_REF"] != "refs/heads/" + branch
        or not SHA.fullmatch(head)
        or not SHA.fullmatch(frontend)
        or git("rev-parse", "HEAD") != head
    ):
        raise ValueError("Unexpected image publication context")
    path = webhook_path(webhook)
    ref = "refs/notes/dumb-discord-" + branch
    if git("ls-remote", "--refs", "origin", ref):
        git("fetch", "--no-tags", "origin", f"{ref}:{ref}")
    dev_tag = "refs/tags/dev-build"
    old_tag = ""
    if branch == "dev" and git("tag", "--list", "dev-build"):
        old_tag = git("rev-parse", dev_tag)
        git("merge-base", "--is-ancestor", old_tag, head)
    anchor, previous = read_note(ref, head)
    digests = [env["AMD64_DIGEST"], env["ARM64_DIGEST"]]
    if not all(re.fullmatch(r"sha256:[a-f0-9]{64}", item) for item in digests):
        raise ValueError("Expected published platform digests")
    identity = {"backend": head, "frontend": frontend, "digests": digests}
    lease = f"--force-with-lease={dev_tag}:{old_tag}"
    if previous and previous["image"] == identity:
        # An operator may have reconciled the receipt after Discord confirmed
        # all parts but the atomic Git update failed. Repair only this tag.
        if branch == "dev" and old_tag != head:
            git("push", lease, "origin", f"{head}:{dev_tag}")
        print("This publication was already announced.")
        return
    if previous:
        base = previous["image"]["backend"]
    elif old_tag:
        base = git("rev-parse", dev_tag + "^{commit}")
    else:
        tag = git(
            "describe",
            "--tags",
            "--abbrev=0",
            "--match",
            "[0-9]*.[0-9]*.[0-9]*",
            "HEAD^",
        )
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", tag):
            raise ValueError("Unexpected release baseline")
        base = git("rev-parse", f"refs/tags/{tag}^{{commit}}")
    before = previous["image"]["frontend"] if previous else None
    batch = messages(lines(env, base, before), env["DISCORD_ROLE"])

    # A single serialized publisher owns this ref. Claim before the first POST
    # and never force-push a receipt: duplicate delivery is worse than a pause.
    def record(state):
        receipt = {"image": identity, "run": run}
        note = json.dumps(
            {
                "sent": receipt if state == "sent" else previous,
                "pending": receipt if state == "pending" else None,
            }
        )
        git("notes", "--ref=" + ref, "add", "-f", "-m", note, anchor)
        if branch == "dev" and state == "sent":
            git(
                "push",
                "--atomic",
                lease,
                "origin",
                ref,
                f"{head}:{dev_tag}",
            )
        else:
            git("push", "origin", ref)

    record("pending")
    for index, message in enumerate(batch, 1):
        post(path, message)
        print(f"Discord confirmed part {index}/{len(batch)}.")
    record("sent")


if __name__ == "__main__":
    try:
        announce(os.environ, os.environ.pop("DISCORD_WEBHOOK_URL"))
    except Exception:
        # Never print a webhook path, returned message, or HTTP exception.
        sys.exit(
            "Announcement stopped. Check the run, Discord and the channel's Git note before retrying."
        )
