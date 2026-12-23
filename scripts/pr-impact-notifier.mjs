import { appendFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const PAGE_SIZE = 100;

const IMPACT_AREAS = [
  {
    id: "frontend",
    title: "Frontend and API contract",
    followUp: "Review the matching dmbdb UI and API contract.",
    matches: [
      /^frontend\//i,
      /^dmbdb\//i,
      /^ui\//i,
      /^api\/routers\//i,
      /^api\/(?:api_service|api_state)\.py$/i,
      /^utils\/(?:core_services|dependency_map|service_ui[^/]*)\.py$/i,
    ],
  },
  {
    id: "docs",
    title: "Documentation and operator guidance",
    followUp: "Review the matching DUMB docs site and operator guidance.",
    matches: [
      /^README(?:\.[^/]+)?$/i,
      /^CONTRIBUTING\.md$/i,
      /^docs\//i,
      /^\.env\.example$/i,
      /^scripts\/generate_env_example\.py$/i,
      /^\.github\/ISSUE_TEMPLATE\//i,
    ],
  },
  {
    id: "migrations",
    title: "Configuration and data migrations",
    followUp: "Review upgrade compatibility, rollback behavior, and configuration docs.",
    matches: [
      /^(?:migrations|db\/migrations|database\/migrations)\//i,
      /^utils\/(?:config_loader|[^/]*_migration|[^/]*_migrations)\.py$/i,
      /^utils\/dumb_config(?:_schema)?\.json$/i,
      /^scripts\/[^/]*(?:migration|migrate)[^/]*\.(?:mjs|js|py)$/i,
      /^tests\/test_[^/]*(?:migration|config_loader|config_schema)[^/]*\.py$/i,
    ],
  },
  {
    id: "installer",
    title: "Installer and deployment",
    followUp: "Review Docker and native/Proxmox installation effects.",
    matches: [
      /^Dockerfile(?:\.[^/]+)?$/i,
      /^(?:docker-compose|compose)(?:\.[^/]+)?\.ya?ml$/i,
      /^entrypoint(?:\.[^/]+)?$/i,
      /^Makefile$/i,
      /^utils\/(?:[^/]*installer[^/]*|setup|runtime_install_state)\.py$/i,
      /^scripts\/(?:[^/]*install[^/]*|[^/]*native[^/]*|proxmox\/)/i,
      /^install(?:er)?\//i,
      /^proxmox\//i,
      /^(?:pyproject\.toml|poetry\.lock)$/i,
    ],
  },
  {
    id: "release",
    title: "Release and image automation",
    followUp: "Review versioning, image publishing, and release ordering.",
    matches: [
      /^\.github\/workflows\/(?:release[^/]*|dev-version\.yml|docker-image\.yml)$/i,
      /^\.github\/(?:\.release-please-manifest\.json|release-please-config\.json)$/i,
      /^scripts\/dev-version\//i,
      /^(?:pyproject\.toml|poetry\.lock|CHANGELOG\.md)$/i,
      /^utils\/versions\.py$/i,
      /^Dockerfile(?:\.[^/]+)?$/i,
    ],
  },
];

function normalizePath(value) {
  return String(value ?? "")
    .trim()
    .replaceAll("\\", "/")
    .replace(/^\.\//, "")
    .replace(/^\/+/, "");
}

export function classifyFiles(files) {
  const paths = new Set();
  for (const file of files) {
    if (typeof file === "string") {
      const path = normalizePath(file);
      if (path) paths.add(path);
      continue;
    }
    for (const candidate of [file?.filename, file?.previous_filename]) {
      const path = normalizePath(candidate);
      if (path) paths.add(path);
    }
  }

  const sortedPaths = [...paths].sort((left, right) => (left < right ? -1 : left > right ? 1 : 0));
  const areas = IMPACT_AREAS.map((area) => ({
    id: area.id,
    title: area.title,
    followUp: area.followUp,
    paths: sortedPaths.filter((path) => area.matches.some((pattern) => pattern.test(path))),
  })).filter((area) => area.paths.length > 0);

  return { paths: sortedPaths, areas };
}

export async function collectPullFiles({
  owner,
  repo,
  pullNumber,
  token,
  apiBase = "https://api.github.com",
  fetchImpl = fetch,
  pageSize = PAGE_SIZE,
}) {
  if (!owner || !repo || !token || !Number.isInteger(Number(pullNumber)) || Number(pullNumber) < 1) {
    throw new Error("A repository, positive pull request number, and read token are required.");
  }
  if (!Number.isInteger(pageSize) || pageSize < 1 || pageSize > PAGE_SIZE) {
    throw new Error(`Page size must be an integer from 1 to ${PAGE_SIZE}.`);
  }

  const files = [];
  const apiRoot = String(apiBase).replace(/\/+$/, "");
  for (let page = 1; ; page += 1) {
    const url = new URL(
      `${apiRoot}/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/pulls/${Number(pullNumber)}/files`,
      apiBase,
    );
    url.searchParams.set("per_page", String(pageSize));
    url.searchParams.set("page", String(page));

    const response = await fetchImpl(url, {
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
      },
    });
    if (!response.ok) {
      const detail = (await response.text()).slice(0, 400);
      throw new Error(`GitHub pull file request failed (${response.status}): ${detail}`);
    }
    const pageFiles = await response.json();
    if (!Array.isArray(pageFiles)) {
      throw new Error("GitHub returned an unexpected pull file response.");
    }
    files.push(...pageFiles);
    if (pageFiles.length < pageSize) return files;
  }
}

function codeSpan(value) {
  const text = String(value ?? "").replace(/[\r\n]+/g, " ").trim();
  const longestTickRun = Math.max(0, ...[...text.matchAll(/`+/g)].map(([ticks]) => ticks.length));
  const fence = "`".repeat(longestTickRun + 1);
  const padding = /^[ `]|[ `]$/.test(text) ? " " : "";
  return `${fence}${padding}${text}${padding}${fence}`;
}

export function renderSummary({ number, title, action, paths, areas }) {
  const safeTitle = String(title ?? "").trim() || "Untitled pull request";
  const safeAction = String(action ?? "updated").trim() || "updated";
  const lines = [
    `# PR impact snapshot: #${Number(number)}`,
    "",
    `**${codeSpan(safeTitle)}** · refreshed after ${codeSpan(safeAction)} · ${paths.length} unique changed path(s)`,
    "",
    "This read-only snapshot is recomputed from the current pull request file list on each update. It does not change labels, issue status, review requests, or merge permissions.",
    "",
  ];

  if (areas.length === 0) {
    lines.push("No paths matched the cross-project review areas tracked here.");
    return `${lines.join("\n")}\n`;
  }

  lines.push("| Review area | Changed paths | Follow-up |", "| --- | ---: | --- |");
  for (const area of areas) {
    lines.push(`| ${area.title} | ${area.paths.length} | ${area.followUp} |`);
    for (const path of area.paths) lines.push(`  - ${codeSpan(path)}`);
  }
  lines.push(
    "",
    "The notifier is informational only. Reviewers decide whether a companion-repository change is needed.",
  );
  return `${lines.join("\n")}\n`;
}

async function main() {
  const repository = process.env.GITHUB_REPOSITORY ?? "";
  const match = /^([^/]+)\/([^/]+)$/.exec(repository);
  if (!match) throw new Error("GITHUB_REPOSITORY must use owner/repository format.");

  const files = await collectPullFiles({
    owner: match[1],
    repo: match[2],
    pullNumber: Number(process.env.PR_NUMBER),
    token: process.env.GH_TOKEN,
    apiBase: process.env.GITHUB_API_URL || "https://api.github.com",
  });
  const { paths, areas } = classifyFiles(files);
  const summary = renderSummary({
    number: process.env.PR_NUMBER,
    title: process.env.PR_TITLE,
    action: process.env.PR_ACTION,
    paths,
    areas,
  });

  if (process.env.GITHUB_STEP_SUMMARY) {
    await appendFile(process.env.GITHUB_STEP_SUMMARY, summary, "utf8");
  } else {
    process.stdout.write(summary);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
  });
}
