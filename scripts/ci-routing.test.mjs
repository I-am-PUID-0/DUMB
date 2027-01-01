import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { plan, route } from './ci-routing.mjs';

const event = {
  GITHUB_EVENT_NAME: 'pull_request', GITHUB_BASE_REF: 'dev', FORCE_FULL: 'false',
  PR_BASE: 'a'.repeat(40), PR_HEAD: 'b'.repeat(40), GITHUB_SHA: 'c'.repeat(40),
  PR_ACTION: 'opened', PR_DRAFT: 'false',
};
const entry = (path, modes = '100644 100644', state = 'M') =>
  ':' + modes + ' ' + event.PR_BASE + ' ' + event.PR_HEAD + ' ' + state + '\0' + path + '\0';
const diff = records => command => command === 'show' ? event.PR_BASE + ' ' + event.PR_HEAD : records;
const workflow = readFileSync(new URL('../.github/workflows/ci.yml', import.meta.url), 'utf8');
const job = name => workflow.split('\n  ' + name + ':\n')[1].split(/\n  [^ \n]/, 1)[0];

test('only allowlisted dev PR changes may narrow validation', () => {
  const read = diff(entry('README.md') + entry('scripts/issue-lifecycle.mjs'));
  assert.equal(route(event, read), 'quick');
  assert.equal(route({ ...event, PR_DRAFT: 'true' }, read), 'quick');
  for (const overrides of [
    { GITHUB_EVENT_NAME: 'push' }, { GITHUB_EVENT_NAME: 'workflow_dispatch' },
    { GITHUB_BASE_REF: 'release' }, { FORCE_FULL: 'true' }, { FORCE_FULL: '' },
    { PR_BASE: '' }, { GITHUB_SHA: 'wrong' }, { PR_HEAD: event.PR_BASE },
  ]) assert.equal(route({ ...event, ...overrides }, read), 'full');
});

test('renames, deletions, mode changes, incomplete or untrusted diffs default to full', () => {
  for (const path of ['server/auth.js', 'utils/auth.py', 'README.md\n', 'README.md/fake',
    'scripts/ci-routing.mjs', '.github/workflows/ci.yml', 'unknown/path', 'package.json', 'poetry.lock']) {
    for (const paths of [[path, 'README.md'], ['README.md', path]]) assert.equal(plan(paths), 'full');
  }
  for (const read of [
    () => { throw Error('no history'); }, () => 'wrong parents', diff(''), diff('truncated'),
    diff(entry('README.md') + 'half\0'), diff(entry('README.md', '100644 120000', 'T')),
    diff(entry('README.md', '100644 100755')), diff(entry('README.md', '100644 000000', 'D')),
  ]) assert.equal(route(event, read), 'full');
});

test('CI uses the actual base policy, keeps non-PR validation and reruns at ready-for-review', () => {
  assert.match(workflow, /^    types: \[opened, synchronize, reopened, ready_for_review, labeled\]$/m);
  assert.match(workflow, /^  workflow_dispatch:$/m);
  assert.match(job('route'), /git show HEAD\^1:scripts\/ci-routing.mjs/);
  assert.match(job('route'), /git diff --quiet HEAD\^1 HEAD -- scripts\/ci-routing.mjs/);
  for (const name of ['route', 'python-checks']) {
    assert.ok(job(name).includes("github.run_attempt > 1 || contains(github.event.pull_request.labels.*.name, 'full-ci')"));
  }
  assert.ok(workflow.includes("github.event_name == 'pull_request' && github.run_attempt == 1 && github.ref || github.run_id"));
  assert.match(job('route'), /contains\(github.event.pull_request.labels\.\*\.name, 'full-ci'\)/);
  assert.match(job('route'), /persist-credentials: false/);
  assert.match(job('route'), /fetch-depth: 2/);
  assert.match(workflow, /^  contents: read$/m);
  assert.doesNotMatch(workflow, /pull_request_target|self-hosted/);
});

function runStep(text, env) {
  const script = text.split('        run: |\n').at(-1).split('\n').map(line => line.slice(10)).join('\n');
  return spawnSync('bash', ['-eo', 'pipefail', '-c', script], { env: { PATH: process.env.PATH, ...env } }).status;
}

test('both required Python jobs fail on unavailable or inappropriate routing', () => {
  const python = job('python-checks');
  assert.match(python, /^    if: always\(\)$/m);
  assert.match(python, /^    needs: route$/m);
  const guard = python.split('\n      - name: Checkout')[0];
  for (const profile of ['full', 'quick']) {
    const env = { ...event, PLAN_RESULT: 'success', PROFILE: profile };
    assert.equal(runStep(guard, env), 0);
    for (const result of ['failure', 'cancelled', 'skipped', '']) {
      assert.notEqual(runStep(guard, { ...env, PLAN_RESULT: result }), 0);
    }
  }
  const quick = { ...event, PLAN_RESULT: 'success', PROFILE: 'quick' };
  for (const change of [{ GITHUB_EVENT_NAME: 'push' }, { GITHUB_EVENT_NAME: 'workflow_dispatch' },
    { GITHUB_BASE_REF: 'master' }, { FORCE_FULL: 'true' }, { PROFILE: '' }, { PROFILE: 'invalid' }]) {
    assert.notEqual(runStep(guard, { ...quick, ...change }), 0);
  }
});

test('the aggregate gate requires both matrix and automation checks even without a writable report', () => {
  const gate = job('ci-gate');
  assert.match(gate, /^    if: always\(\)$/m);
  assert.match(gate, /^    needs: \[route, python-checks, dev-version-checks\]$/m);
  assert.doesNotMatch(gate, /continue-on-error:/);
  assert.ok(gate.includes('ATTEMPT: ${{ github.run_attempt }}'));
  const ok = { ATTEMPT: '1', PROFILE: 'full', PLAN_RESULT: 'success', PYTHON_CHECKS_RESULT: 'success', DEV_VERSION_CHECKS_RESULT: 'success', GITHUB_STEP_SUMMARY: '/' };
  assert.equal(runStep(gate, ok), 0);
  assert.equal(runStep(gate, { ...ok, ATTEMPT: '2' }), 0);
  assert.notEqual(runStep(gate, { ...ok, PROFILE: 'unknown' }), 0);
  for (const PROFILE of ['quick']) {
    assert.equal(runStep(gate, { ...ok, PROFILE }), 0);
    for (const ATTEMPT of ['2', '15', '']) {
      assert.notEqual(runStep(gate, { ...ok, PROFILE, ATTEMPT }), 0);
    }
  }
  for (const key of ['PLAN_RESULT', 'PYTHON_CHECKS_RESULT', 'DEV_VERSION_CHECKS_RESULT']) {
    for (const result of ['failure', 'cancelled', 'skipped']) assert.notEqual(runStep(gate, { ...ok, [key]: result }), 0);
  }
});
