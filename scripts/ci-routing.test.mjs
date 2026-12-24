import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { observe, plan } from './ci-routing.mjs';

const event = {
  GITHUB_EVENT_NAME: 'pull_request', GITHUB_BASE_REF: 'dev',
  PR_BASE: 'a'.repeat(40), PR_HEAD: 'b'.repeat(40), GITHUB_SHA: 'c'.repeat(40),
};

test('classify the union of all paths and report no raw paths', () => {
  const result = observe(event, (...args) => {
    if (args[0] === 'show') return event.PR_BASE + ' ' + event.PR_HEAD;
    assert.deepEqual(args, ['diff', '--name-only', '--no-renames', '-z', event.PR_BASE, event.GITHUB_SHA, '--']);
    return 'README.md\0scripts/issue-lifecycle.mjs\0';
  });
  assert.ok(result.includes('Contributor documentation'));
  assert.ok(result.includes('Issue lifecycle tests'));
  assert.ok(!result.includes('README.md'));
});

test('an unknown or sensitive path dominates, independent of order and repetitions', () => {
  for (const path of ['utils/auth.py', 'unknown/file', 'README.md\n#bad', '.github/workflows/ci.yml']) {
    for (let position = 0; position <= 10; position++) {
      const files = Array(10).fill('scripts/issue-lifecycle.mjs');
      files.splice(position, 0, path);
      assert.match(plan(files), /^Full CI/);
    }
  }
});

test('release, push, missing, stale, empty and truncated comparisons stay full', () => {
  const diff = paths => command => command === 'show' ? event.PR_BASE + ' ' + event.PR_HEAD : paths;
  for (const override of [{ GITHUB_EVENT_NAME: 'push' }, { GITHUB_BASE_REF: 'release' }, { PR_BASE: '' }]) {
    assert.match(observe({ ...event, ...override }, diff('README.md\0')), /^Full CI/);
  }
  for (const read of [() => { throw Error(); }, () => 'wrong parents', diff(''), diff('README.md')]) {
    assert.match(observe(event, read), /^Full CI/);
  }
});

test('the aggregate gate always checks success for every validation job', () => {
  const workflow = readFileSync(new URL('../.github/workflows/ci.yml', import.meta.url), 'utf8');
  const gate = workflow.split('\n  ci-gate:\n')[1];
  assert.match(gate, /if: always\(\)/);
  const jobs = ['python-checks', 'dev-version-checks'];
  assert.ok(gate.includes('needs: [' + jobs.join(', ') + ']'));
  const checks = jobs.map(job => {
    const name = job.replaceAll('-', '_').toUpperCase() + '_RESULT';
    assert.ok(gate.includes(name + ': ${{ needs.' + job + '.result }}'));
    return '"$' + name + '" == success';
  });
  assert.ok(gate.includes('[[ ' + checks.join(' && ') + ' ]]'));
});
