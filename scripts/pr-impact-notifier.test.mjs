import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

import { classifyFiles, collectPullFiles, renderSummary } from "./pr-impact-notifier.mjs";

test("classifies frontend, documentation, migration, installer, and release paths", () => {
  const result = classifyFiles([
    "api/routers/process.py",
    "README.md",
    "utils/config_loader.py",
    "Dockerfile",
    "scripts/dev-version/calculate.mjs",
    "scripts/database_migration.py",
  ]);

  assert.deepEqual(result.paths, [
    "Dockerfile",
    "README.md",
    "api/routers/process.py",
    "scripts/database_migration.py",
    "scripts/dev-version/calculate.mjs",
    "utils/config_loader.py",
  ]);
  assert.deepEqual(
    result.areas.map(({ id }) => id),
    ["frontend", "docs", "migrations", "installer", "release"],
  );
  assert.equal(result.areas.find(({ id }) => id === "installer").paths.includes("Dockerfile"), true);
  assert.equal(result.areas.find(({ id }) => id === "release").paths.includes("Dockerfile"), true);
});

test("deduplicates file paths and includes both sides of renames", () => {
  const result = classifyFiles([
    { filename: "docs/setup.md", previous_filename: "README.md" },
    { filename: "docs/setup.md" },
    "./api\\routers\\config.py",
  ]);

  assert.deepEqual(result.paths, ["README.md", "api/routers/config.py", "docs/setup.md"]);
  assert.deepEqual(result.areas.map(({ id }) => id), ["frontend", "docs"]);
  assert.deepEqual(result.areas.find(({ id }) => id === "docs").paths, ["README.md", "docs/setup.md"]);
});

test("recognizes conventional migration and installer directories", () => {
  const { areas } = classifyFiles([
    "database/migrations/001_schema.sql",
    "installer/bootstrap.sh",
    "scripts/install_native.sh",
    ".github/workflows/dev-version.yml",
  ]);

  assert.deepEqual(areas.map(({ id }) => id), ["migrations", "installer", "release"]);
});

test("collects all API pages using read-only GitHub request headers", async () => {
  const requests = [];
  const pages = [
    [{ filename: "README.md" }, { filename: "Dockerfile" }],
    [{ filename: "api/routers/health.py" }, { filename: "utils/dumb_config.json" }],
    [],
  ];
  const files = await collectPullFiles({
    owner: "divicioso",
    repo: "DUMB",
    pullNumber: 42,
    token: "test-token",
    apiBase: "https://api.example.test/api/v3",
    pageSize: 2,
    fetchImpl: async (url, options) => {
      requests.push({ url: new URL(url), options });
      return { ok: true, json: async () => pages[requests.length - 1] };
    },
  });

  assert.equal(files.length, 4);
  assert.equal(requests.length, 3);
  assert.equal(requests[0].url.searchParams.get("page"), "1");
  assert.match(requests[0].url.pathname, /^\/api\/v3\/repos\/divicioso\/DUMB\/pulls\/42\/files$/);
  assert.equal(requests[1].url.searchParams.get("page"), "2");
  assert.equal(requests[0].options.headers.Authorization, "Bearer test-token");
  assert.equal(requests[0].options.headers["X-GitHub-Api-Version"], "2022-11-28");
});

test("reports API errors without exposing the authorization header", async () => {
  await assert.rejects(
    collectPullFiles({
      owner: "divicioso",
      repo: "DUMB",
      pullNumber: 42,
      token: "secret-token",
      fetchImpl: async () => ({ status: 403, ok: false, text: async () => "Forbidden" }),
    }),
    /GitHub pull file request failed \(403\): Forbidden/,
  );
});

test("renders a deterministic current-state summary without duplicate paths", () => {
  const { paths, areas } = classifyFiles(["README.md", "README.md"]);
  const summary = renderSummary({
    number: 12,
    title: "Update docs | config",
    action: "synchronize",
    paths,
    areas,
  });

  assert.match(summary, /# PR impact snapshot: #12/);
  assert.match(summary, /Update docs \| config/);
  assert.match(summary, /1 unique changed path/);
  assert.equal(summary.match(/README\.md/g).length, 1);
  assert.match(summary, /does not change labels, issue status, review requests, or merge permissions/);
});

test("renders an explicit empty classification", () => {
  const result = classifyFiles(["tests/test_misc.py"]);
  const summary = renderSummary({ number: 5, paths: result.paths, areas: result.areas });

  assert.match(summary, /No paths matched the cross-project review areas/);
});

test("workflow stays read-only and checks out only the trusted base revision", async () => {
  const workflow = await readFile(new URL("../.github/workflows/pr-impact-notifier.yml", import.meta.url), "utf8");

  assert.match(workflow, /pull_request:/);
  assert.match(workflow, /synchronize/);
  assert.match(workflow, /\n\s*-\s*edited\b/);
  assert.doesNotMatch(workflow, /pull_request_target/);
  assert.match(workflow, /pull-requests:\s*read/);
  assert.doesNotMatch(workflow, /pull-requests:\s*write/);
  assert.match(workflow, /head\.repo\.full_name == github\.repository/);
  assert.match(workflow, /github\.event\.pull_request\.base\.sha/);
  assert.doesNotMatch(workflow, /github\.event\.pull_request\.head\.sha/);
  assert.match(workflow, /persist-credentials:\s*false/);
  assert.match(workflow, /cancel-in-progress:\s*true/);
});
