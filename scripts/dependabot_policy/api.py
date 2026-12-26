"""Narrow HTTP boundary for the trusted dependency updater."""

from __future__ import annotations

from http.client import HTTPSConnection, HTTPException
import json
import re
from urllib.parse import quote


class Unavailable(RuntimeError):
    """Safe for reporting: never include response bodies, credentials or URLs."""


def _request(host, path, token=None, method="GET", data=None):
    if not path or path.startswith("/") or "\n" in path or "\r" in path:
        raise ValueError("Invalid request path")
    headers = {"User-Agent": "DUMB-dependency-checks", "Accept": "application/json"}
    if token:
        if host != "api.github.com":
            raise ValueError("Invalid credential destination")
        headers.update(
            Authorization="Bearer " + token,
            Accept="application/vnd.github+json",
        )
    if data is not None:
        headers["Content-Type"] = "application/json"
    connection = HTTPSConnection(host, timeout=20)
    try:
        connection.request(
            method, "/" + path, json.dumps(data) if data is not None else None, headers
        )
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise Unavailable(f"HTTP {response.status}")
        raw = response.read(12_000_001)
        if len(raw) > 12_000_000:
            raise Unavailable("Response too large")
        return json.loads(raw)
    except (HTTPException, OSError, ValueError) as exc:
        raise Unavailable("Invalid or unavailable response") from exc
    finally:
        connection.close()


class GitHub:
    def __init__(self, token):
        if not token:
            raise Unavailable("Missing GitHub credential")
        self._token = token

    def get(self, path):
        return _request("api.github.com", path, self._token)

    def graphql(self, query, variables):
        result = _request(
            "api.github.com",
            "graphql",
            self._token,
            "POST",
            {"query": query, "variables": variables},
        )
        if result.get("errors") or not result.get("data"):
            raise Unavailable("Incomplete GitHub GraphQL response")
        return result["data"]

    def rebase(self, root, number, message):
        result = _request(
            "api.github.com",
            f"{root}/issues/{number}/comments",
            self._token,
            "POST",
            {"body": message},
        )
        if result.get("body") != message or not result.get("id"):
            raise Unavailable("Refresh not confirmed")

    def squash(self, root, number, sha, title):
        result = _request(
            "api.github.com",
            f"{root}/pulls/{number}/merge",
            self._token,
            "PUT",
            {
                "sha": sha,
                "merge_method": "squash",
                "commit_title": title,
                "commit_message": "",
            },
        )
        if result.get("merged") is not True or not re.fullmatch(
            "[0-9a-f]{40}", result.get("sha", "")
        ):
            raise Unavailable("Merge not confirmed")
        return result["sha"]


def registry(repo, name, version):
    # Separate unauthenticated endpoints; never follow a redirect with a token.
    safe_name = quote(name, safe="@")
    if repo == "dmbdb":
        return _request("registry.npmjs.org", f"{safe_name}/{version}")
    return _request("pypi.org", f"pypi/{safe_name}/{version}/json")
