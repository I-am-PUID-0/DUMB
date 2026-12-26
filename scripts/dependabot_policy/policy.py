"""Eligibility is based on the authenticated commit and complete lock diff, not PR prose."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
import re

from .api import registry

OWNER = "I-am-PUID-0"
OWNER_ID = 36779668
BOT = "dependabot[bot]"
PROJECTS = {
    "DUMB": (863771951, "dev"),
    "dmbdb": (890536468, "dev"),
    "DUMB_docs": (1005638086, "master"),
}

# Positive lists are intentional: additions, authentication, security, databases,
# workflow actions, container bases and unknown transitives stay with a human.
PATCH = {
    "DUMB": {
        "regex",
        "schedule",
        "psutil",
        "plexapi",
        "requests",
        "packaging",
        "ruamel-yaml",
        "colorlog",
        "pydantic",
        "fastapi",
        "uvicorn",
        "websockets",
        "jsonschema",
        "scalar-fastapi",
        "pyyaml",
        "xmltodict",
        "starlette",
        "apprise",
        "prometheus-client",
        "backports-zstd",
        "black",
        "ruff",
    },
    "dmbdb": {
        "@material-symbols/font-400",
        "@pinia/nuxt",
        "@vueuse/core",
        "ajv",
        "ajv-errors",
        "ajv-formats",
        "floating-vue",
        "izitoast",
        "json-editor-vue",
        "nuxt-svgo",
        "nuxt-toast",
        "pinia",
        "vue",
        "vue-router",
        "vue-screen",
        "@nuxtjs/tailwindcss",
        "ws",
    },
    "DUMB_docs": {"pyyaml", "zensical", "zensical-ui", "jinja2"},
}
MINOR = {
    "DUMB": {"colorlog", "schedule", "prometheus-client"},
    "dmbdb": {"izitoast", "vue-screen", "floating-vue"},
    "DUMB_docs": set(),
}
SHA = re.compile(r"[a-f0-9]{40}")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


@dataclass(frozen=True)
class Candidate:
    number: int
    head: str
    parent: str
    changes: tuple[tuple[str, str, str], ...]
    receipts: tuple[str, ...]


class Manual(ValueError):
    """Only fixed descriptions can be emitted in a public summary."""


def require(condition, reason):
    if not condition:
        raise Manual(reason)


def version_allowed(repo, name, old, new):
    if (
        name not in PATCH[repo]
        or not VERSION.fullmatch(old)
        or not VERSION.fullmatch(new)
    ):
        return False
    a, b = [tuple(map(int, value.split("."))) for value in (old, new)]
    return (
        b > a and a[0] == b[0] and (a[1] == b[1] or (a[0] > 0 and name in MINOR[repo]))
    )


def identity(repo, pr):
    project_id, branch = PROJECTS[repo]
    user = pr["user"]
    require(
        user["id"] == 49699333 and user["login"] == BOT and user["type"] == "Bot",
        "not GitHub Dependabot",
    )
    for side in ("head", "base"):
        remote = pr[side]["repo"]
        require(
            remote
            and remote["id"] == project_id
            and not remote["fork"]
            and remote["full_name"] == f"{OWNER}/{repo}"
            and remote["owner"]["id"] == OWNER_ID
            and SHA.fullmatch(pr[side]["sha"]),
            "not a same-repository branch",
        )
    require(pr["base"]["ref"] == branch, "not the integration branch")
    require(
        pr["state"] == "open"
        and pr["draft"] is False
        and not pr["merged"]
        and pr["auto_merge"] is None
        and pr["commits"] == 1
        and not any(
            label["name"].lower()
            in {"hold", "manual merge", "do not merge", "no-automerge", "security"}
            for label in pr["labels"]
        ),
        "draft, hold, external merge or additional commits",
    )
    prefix = "npm_and_yarn" if repo == "dmbdb" else "pip"
    require(pr["head"]["ref"].startswith(f"dependabot/{prefix}/"), "manual ecosystem")


def _tree(root, sha, get):
    response = get(f"{root}/git/trees/{sha}")
    require(response["truncated"] is False, "incomplete Git tree")
    tree = {
        row["path"]: (row["type"], row["mode"], row["sha"]) for row in response["tree"]
    }
    require(len(tree) == len(response["tree"]), "ambiguous Git tree")
    return tree


def _blob(root, entry, get):
    kind, mode, sha = entry
    require(
        kind == "blob" and mode == "100644" and SHA.fullmatch(sha),
        "unexpected file type",
    )
    blob = get(f"{root}/git/blobs/{sha}")
    require(
        blob["sha"] == sha
        and blob["encoding"] == "base64"
        and 0 < blob["size"] <= 2_000_000,
        "unverified file",
    )
    raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
    require(len(raw) == blob["size"], "truncated file")
    return raw.decode("utf-8")


def _registry_artifacts(repo, name, version, lookup):
    """Return only currently usable artifacts, not volatile download metadata."""
    release = lookup(repo, name, version)
    if repo == "dmbdb":
        require(
            release["name"] == name
            and release["version"] == version
            and not release.get("deprecated")
            and release["dist"]["integrity"],
            "unverified npm release",
        )
        return {name: release["dist"]["integrity"]}
    else:
        require(
            release["info"]["version"] == version
            and not release["info"]["yanked"]
            and release["vulnerabilities"] == [],
            "unverified or flagged PyPI release",
        )
        artifacts = {
            f["filename"]: "sha256:" + f["digests"]["sha256"]
            for f in release["urls"]
            if f["yanked"] is False
        }
        require(artifacts, "no current PyPI artifacts")
        return artifacts


def _receipt(artifacts):
    return hashlib.sha256(json.dumps(artifacts, sort_keys=True).encode()).hexdigest()


def _verify_registry(repo, name, version, hashes, lookup):
    artifacts = _registry_artifacts(repo, name, version, lookup)
    if repo == "dmbdb":
        require(hashes == {artifacts[name]}, "npm artifact mismatch")
    else:
        require(
            hashes and hashes.items() <= artifacts.items(), "PyPI artifact mismatch"
        )
    return _receipt(artifacts)


def recheck_registry(repo, changes, receipts):
    # The writer rechecks yanks, advisories, deprecations and exact evidence.
    # It never needs a YAML parser, a raw lock file or a list of candidate URLs.
    require(len(receipts) == len(changes), "incomplete registry evidence")
    for (name, _, version), expected in zip(changes, receipts, strict=True):
        fresh = _registry_artifacts(repo, name, version, registry)
        require(_receipt(fresh) == expected, "registry artifacts changed")


def classify(repo, pr, get, lookup=registry):
    identity(repo, pr)
    root = f"repos/{OWNER}/{repo}"
    head = pr["head"]["sha"]
    commit = get(f"{root}/commits/{head}")
    verification = commit["commit"]["verification"]
    require(
        commit["sha"] == head
        and len(commit["parents"]) == 1
        and commit["author"]["id"] == 49699333
        and commit["author"]["login"] == BOT
        and commit["committer"]["id"] == 19864447
        and commit["committer"]["login"] == "web-flow"
        and verification["verified"] is True
        and verification["reason"] == "valid",
        "not a single verified Dependabot commit",
    )
    parent = commit["parents"][0]["sha"]
    require(SHA.fullmatch(parent), "invalid parent")
    if repo == "dmbdb":
        from . import pnpm as parser

        manifest, lock = "package.json", "pnpm-lock.yaml"
    else:
        from . import poetry as parser

        manifest, lock = "pyproject.toml", "poetry.lock"
    old, new = (_tree(root, revision, get) for revision in (parent, head))
    changed = {path for path in old if old[path] != new.get(path)}
    require(
        old.keys() == new.keys()
        and changed in ({lock}, {manifest, lock})
        and len(changed) == pr["changed_files"],
        "outside the root manifest and lockfile",
    )
    files = (manifest, lock)
    before = {p: _blob(root, old[p], get) for p in files}
    after = {p: _blob(root, new[p], get) if p in changed else before[p] for p in files}
    changes = parser.classify(repo, before, after)
    require(0 < len(changes) <= 20, "empty or oversized dependency group")
    require(
        all(version_allowed(repo, *c) for c in changes),
        "sensitive, major or unlisted update",
    )
    receipts = tuple(
        _verify_registry(
            repo,
            name,
            version,
            parser.artifact_hashes(after[lock], name, version),
            lookup,
        )
        for name, _, version in changes
    )
    return Candidate(pr["number"], head, parent, tuple(changes), receipts)
