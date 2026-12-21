"""Report funding changes without importing the service or modifying donation links."""

import ast
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
# Projects distributed outside GitHub or through a separate release repository.
REPOS = {
    "dumb_api_service": "I-am-PUID-0/DUMB",
    "dumb_frontend": "nicocapalbo/dmbdb",
    "traefik": "traefik/traefik",
    "cloudflared": "cloudflare/cloudflared",
    "jellyfin": "jellyfin/jellyfin",
    "rclone": "rclone/rclone",
    "aiostreams": "Viren070/AIOStreams",
    "cli_battery": "godver3/clyde",
    "pgadmin": "pgadmin-org/pgadmin4",
    "postgres": "postgres/postgres",
}


def projects(config):
    for key, value in config.items():
        if not isinstance(value, dict):
            continue
        if key == "dumb":
            for name, child in value.items():
                if isinstance(child, dict) and child.get("process_name"):
                    yield "dumb_" + name, child
        elif value.get("process_name"):
            yield key, value
        elif value.get("instances"):
            yield key, next(iter(value["instances"].values()))


def funding(repo):
    owner, name = repo.split("/")
    payload = {
        "query": "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){fundingLinks{platform url}}}",
        "variables": {"owner": owner, "name": name},
    }
    request = Request(
        "https://api.github.com/graphql",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=15) as response:  # noqa: S310
        result = json.load(response)
    if result.get("errors"):
        raise ValueError("GitHub could not resolve repository funding")
    return result["data"]["repository"]["fundingLinks"]


def normalize(url):
    return url.rstrip("/").replace(
        "https://github.com/sponsors/", "https://github.com/"
    )


def main():
    config = json.loads((ROOT / "utils/dumb_config.json").read_text())
    module = ast.parse((ROOT / "api/routers/process.py").read_text())
    sponsors = next(
        ast.literal_eval(node.value)
        for node in module.body
        if isinstance(node, ast.Assign)
        and getattr(node.targets[0], "id", None) == "SPONSORSHIP_URLS_BY_KEY"
    )
    failures = 0
    for key, service in projects(config):
        repo = REPOS.get(key)
        if not repo and service.get("repo_owner") and service.get("repo_name"):
            repo = service["repo_owner"] + "/" + service["repo_name"]
        if not sponsors.get(key):
            print(
                f"::warning::{key}: no curated sponsorship destination; review project support options"
            )
        if not repo:
            print(f"{key}: manual review (no GitHub repository)")
            continue
        try:
            links = funding(repo)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"::warning::{key}: funding check failed ({type(error).__name__})")
            failures += 1
            continue
        if links and normalize(sponsors.get(key, "")) not in {
            normalize(link["url"]) for link in links
        }:
            print(
                f"::warning::{key}: review funding destinations at https://github.com/{repo}"
            )
        elif not links:
            print(f"{key}: no GitHub funding metadata; retain manual destination")
    if failures:
        raise SystemExit(f"{failures} incomplete funding checks")


if __name__ == "__main__":
    main()
