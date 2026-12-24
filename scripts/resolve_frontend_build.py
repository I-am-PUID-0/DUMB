#!/usr/bin/env python3
"""Resolve one frontend revision before either architecture starts building."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

DEFAULT_REPOSITORY = "nicocapalbo/dmbdb"
# Kept as a compatibility alias for callers that inspect the default API root.
API_ROOT = f"https://api.github.com/repos/{DEFAULT_REPOSITORY}/"
REPOSITORY_PART_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
PINNED_FRONTEND_REPOSITORY = "divicioso/dmbdb"
PINNED_FRONTEND_SHA = "6d4e289807d23fecf1e2dbc7c857617b7561f4c2"
SOURCE_CHOICES = {
    "Latest release": "release",
    "dmbdb dev": "dev",
    "Exact commit": "commit",
}
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
VERSION_PATTERN = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the workflow token to another origin after a redirect.
        raise ValueError("GitHub frontend resolution unexpectedly redirected")


def checked_repository(value):
    if not isinstance(value, str) or value.count("/") != 1:
        raise ValueError("Frontend repository must be in owner/repository form")
    owner, repository = value.split("/", 1)
    if not all(REPOSITORY_PART_PATTERN.fullmatch(part) for part in (owner, repository)):
        raise ValueError(
            "Frontend repository must contain valid GitHub owner and repository names"
        )
    return value


class GitHubAPI:
    def __init__(self, token="", repository=DEFAULT_REPOSITORY):
        self.token = token
        self.repository = checked_repository(repository)
        self.api_root = f"https://api.github.com/repos/{self.repository}/"
        self.opener = urllib.request.build_opener(NoRedirect)

    def __call__(self, endpoint):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "DUMB-frontend-build-resolver",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        # Fixed HTTPS API origin; validated/quoted repository paths are appended.
        request = urllib.request.Request(  # noqa: S310
            self.api_root + endpoint, headers=headers
        )
        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=30) as response:
                    body = response.read(1024 * 1024 + 1)
                if len(body) > 1024 * 1024:
                    raise ValueError("GitHub frontend response exceeds its size limit")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError("GitHub frontend response must be an object")
                return data
            except urllib.error.HTTPError as error:
                if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise ValueError(
                        f"Frontend source resolution failed (GitHub HTTP {error.code})"
                    ) from None
            except urllib.error.URLError:
                if attempt == 2:
                    raise ValueError("Cannot reach GitHub to resolve frontend source")
            time.sleep(attempt + 1)
        raise AssertionError("Unreachable retry state")


def validate_selection(source, commit, backend_ref, event):
    if source not in SOURCE_CHOICES:
        raise ValueError("Select Latest release, dmbdb dev, or Exact commit")
    mode = SOURCE_CHOICES[source]
    commit = commit.strip().lower()
    stable_branches = {"refs/heads/main", "refs/heads/master"}
    manual_development_build = (
        event == "workflow_dispatch"
        and backend_ref.startswith("refs/heads/")
        and backend_ref not in stable_branches
    )
    pinned_release_build = (
        mode == "commit"
        and commit == PINNED_FRONTEND_SHA
        and event in {"pull_request", "workflow_dispatch"}
        and backend_ref in stable_branches
    )
    if mode != "release" and not (manual_development_build or pinned_release_build):
        raise ValueError(
            "Unreleased frontends require a manual non-production build; production builds may use only the pinned frontend commit"
        )
    if mode == "commit":
        if not SHA_PATTERN.fullmatch(commit):
            raise ValueError(
                "Frontend commit SHA must contain exactly 40 hex characters"
            )
    elif commit:
        raise ValueError("Frontend commit SHA is only valid with Exact commit")
    return mode, commit


def checked_sha(value):
    if not isinstance(value, str) or not SHA_PATTERN.fullmatch(value):
        raise ValueError("GitHub returned an invalid full frontend commit SHA")
    return value


def peel_tag(api, tag):
    obj = api("git/ref/tags/" + quote(tag, safe="")).get("object", {})
    seen = set()
    for _ in range(8):
        sha = checked_sha(obj.get("sha"))
        if sha in seen:
            raise ValueError("Frontend release tag contains a reference cycle")
        seen.add(sha)
        if obj.get("type") == "commit":
            return sha
        if obj.get("type") != "tag":
            raise ValueError("Frontend release tag does not point to a commit")
        obj = api("git/tags/" + sha).get("object", {})
    raise ValueError("Frontend release tag nesting exceeds its supported limit")


def resolve_frontend_build(
    source, commit, backend_ref, event, api, repository=DEFAULT_REPOSITORY
):
    repository = checked_repository(repository)
    mode, commit = validate_selection(source, commit, backend_ref, event)
    if mode == "release":
        ref = api("releases/latest").get("tag_name")
        if (
            not isinstance(ref, str)
            or not 1 <= len(ref) <= 128
            or not re.fullmatch(r"[0-9A-Za-z._/+\-]+", ref)
        ):
            raise ValueError("GitHub returned an invalid frontend release tag")
        sha = peel_tag(api, ref)
        kind = "release"
    elif mode == "dev":
        ref = "dev"
        obj = api("git/ref/heads/dev").get("object", {})
        if obj.get("type") != "commit":
            raise ValueError("The frontend dev branch does not point to a commit")
        sha = checked_sha(obj.get("sha"))
        kind = "branch"
    else:
        ref = commit
        sha = checked_sha(api("commits/" + commit).get("sha"))
        if sha != commit:
            raise ValueError("GitHub resolved a different frontend commit")
        kind = "commit"

    package_file = api("contents/package.json?ref=" + sha)
    if package_file.get("encoding") != "base64" or package_file.get("type") != "file":
        raise ValueError("Frontend source has no readable package.json")
    content = package_file.get("content")
    if not isinstance(content, str) or len(content) > 256 * 1024:
        raise ValueError("Frontend package.json exceeds its supported size")
    package = json.loads(base64.b64decode("".join(content.split()), validate=True))
    version = package.get("version") if isinstance(package, dict) else None
    if (
        not isinstance(version, str)
        or len(version) > 128
        or not VERSION_PATTERN.fullmatch(version)
    ):
        raise ValueError("Frontend source has an invalid package version")
    return {
        "DUMB_FRONTEND_REPOSITORY": repository,
        "DUMB_FRONTEND_SOURCE": mode,
        "DUMB_FRONTEND_SOURCE_KIND": kind,
        "DUMB_FRONTEND_REF": ref,
        "DUMB_FRONTEND_SHA": sha,
        "DUMB_FRONTEND_PACKAGE_VERSION": version,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    selection = {
        "source": os.environ.get("FRONTEND_SOURCE_INPUT") or "Exact commit",
        "commit": os.environ.get("FRONTEND_COMMIT_INPUT")
        or (
            PINNED_FRONTEND_SHA
            if (os.environ.get("FRONTEND_SOURCE_INPUT") or "Exact commit")
            == "Exact commit"
            else ""
        ),
        "backend_ref": os.environ.get("GITHUB_REF") or "",
        "event": os.environ.get("GITHUB_EVENT_NAME") or "",
    }
    repository = os.environ.get("DUMB_FRONTEND_REPOSITORY") or (
        PINNED_FRONTEND_REPOSITORY
        if selection["commit"].strip().lower() == PINNED_FRONTEND_SHA
        else DEFAULT_REPOSITORY
    )
    try:
        checked_repository(repository)
        if args.validate_only:
            validate_selection(**selection)
            print("Frontend source selection is valid")
            return 0
        result = resolve_frontend_build(
            **selection,
            api=GitHubAPI(os.environ.get("GH_TOKEN") or "", repository),
            repository=repository,
        )
        output = os.environ.get("GITHUB_OUTPUT")
        if output:
            with Path(output).open("a", encoding="utf-8") as handle:
                for name, value in result.items():
                    handle.write(f"{name}={value}\n")
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ValueError, KeyError, TypeError) as error:
        print(f"Frontend build input error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
