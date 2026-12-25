import assert from 'node:assert/strict';
import test from 'node:test';
import { assess, inspect as runInspection, summary } from './contribution-review.mjs';

const context = { GITHUB_REPOSITORY: 'I-am-PUID-0/DUMB', GITHUB_REF: 'refs/pull/24/merge' };
const inspect = (event, get, env = context) => runInspection(event, get, env);

function fixture(repo = 'DUMB', command = 'make verify') {
  const repository = { name: repo, owner: { login: 'I-am-PUID-0' }, full_name: 'I-am-PUID-0/' + repo };
  const sha = 'b'.repeat(40);
  return { repository, number: 24, pull_request: {
    head: { sha, repo: { full_name: 'example/fork' } },
    base: { sha: 'a'.repeat(40), ref: repo === 'DUMB_docs' ? 'master' : 'dev', repo: repository },
    user: { login: 'example' }, title: 'fix: update plan', draft: false, changed_files: 1,
    body: ['Refs I-am-PUID-0/DUMB#12', 'Scope: saved setup', 'Companions: None – backend only',
      'Tested SHA: ' + sha, 'Checks: ' + command + ' passed', 'Blockers: None'].join('\n'),
  } };
}

test('handoff format works with all three gates; no pass is inferred', () => {
  for (const event of [fixture(), fixture('dmbdb', 'pnpm verify'), fixture('DUMB_docs',
    'unittest discover; build_docs.py; audit_seo.py site; audit_seo.py site/dev; audit_reader_paths.py')]) {
    const pr = event.pull_request;
    pr.body = pr.body.replaceAll('\n', '\r\n');
    assert.deepEqual(assess(pr, ['README.md']).gaps, []);
    assert.match(summary(pr, []), /not verified passes/);
    assert.match(assess({ ...pr, body: pr.body.replace('passed', '') }, []).gaps.join(), /full gate/);
  }
});

test('draft accepts focused evidence but catches stale SHAs, unsafe references and incomplete fields', () => {
  const pr = fixture().pull_request;
  pr.body = pr.body.replace('make verify', 'unit tests').replace('Refs I-am-PUID-0/DUMB#12', 'Refs #12');
  assert.deepEqual(assess({ ...pr, draft: true }, []).gaps, []);
  assert.match(assess(pr, []).gaps.join(), /full gate/);
  pr.body = '<!-- Refs #123 -->\nTested SHA: ' + 'c'.repeat(40) + '\nIssue-ready: #1\nFixes I-am-PUID-0/DUMB#12';
  const gaps = assess(pr, []).gaps.join();
  for (const item of ['Refs', 'closing', 'SHA', 'Scope', 'companion', 'Blockers', 'Checks', 'completion']) {
    assert.ok(gaps.includes(item));
  }
  pr.title = 'Resolves https://github.com/I-am-PUID-0/DUMB/issues/12';
  pr.base.ref = 'master';
  assert.match(assess({ ...pr, body: null }, []).gaps.join(), /Target dev.*closing/);
});

test('warnings contain no contributor-controlled body, path, title or workflow commands', () => {
  const pr = fixture().pull_request;
  pr.body += '\n::error::from-body';
  pr.title = '::error::from-title';
  const report = summary(pr, ['.github/workflows/from-path.yml', 'utils/auth.py']);
  assert.match(report, /Release or workflow/);
  assert.match(report, /Sensitive/);
  assert.doesNotMatch(report, /from-body|from-title|from-path|::error/);
});

test('paginated file list checks renamed paths without relying on patches', async () => {
  const event = fixture();
  event.pull_request.changed_files = 101;
  const output = await inspect(event, async path => {
    if (path.endsWith('/24')) return event.pull_request;
    if (path.endsWith('page=1')) return Array.from({ length: 100 }, (_, i) => ({ filename: 'a' + i }));
    assert.match(path, /page=2$/);
    return [{ filename: 'README.md', status: 'renamed', previous_filename: 'auth.js' }];
  });
  assert.match(output, /Sensitive/);
});

test('do not assess stale, superseded, truncated or mismatched data', async () => {
  const event = fixture();
  const pr = event.pull_request;
  for (const change of [{ body: 'edited' }, { draft: true }, { changed_files: 3001 }, { head: { sha: 'f'.repeat(40) } }]) {
    await assert.rejects(inspect(event, async () => ({ ...pr, ...change })));
  }
  for (const rows of [[], [{ status: 'renamed', filename: 'new' }]]) {
    await assert.rejects(inspect(event, async path => path.includes('/files?') ? rows : pr), /Incomplete/);
  }
  let calls = 0;
  await assert.rejects(inspect(event, async () => [pr, [{ filename: 'x' }], { ...pr, title: 'edited' }][calls++]), /changed/);
});

test('template comments neither count as evidence nor join unrelated text', () => {
  const pr = fixture().pull_request;
  pr.body = 'Re<!-- ignored -->fs #12\nScope: <!-- explain -->\n<!--\nChecks: make verify passed\n-->';
  const gaps = assess(pr, []).gaps.join();
  assert.match(gaps, /Refs/);
  assert.match(gaps, /Scope/);
  assert.match(gaps, /Checks/);
});

test('inline code delimiters do not consume later fields or HTML instructions', () => {
  const pr = fixture().pull_request;
  pr.body = pr.body.replace('saved setup', 'document the ' + '\x60<!--\x60' + ' marker')
    .replace('make verify', '\x60make verify\x60') + '\n<!-- Instructions: fill the fields -->';
  assert.deepEqual(assess(pr, []).gaps, []);
});

test('explicit success words and complete gate tokens are accepted on both channels', () => {
  const pr = fixture('DUMB_docs',
    'python -m unittest discover; scripts/build_docs.py; scripts/audit_seo.py site; scripts/audit_seo.py site/dev --development; scripts/audit_reader_paths.py site').pull_request;
  for (const word of ['succeeded', 'success', 'successful', 'OK', 'exit 0']) {
    assert.deepEqual(assess({ ...pr, body: pr.body.replace('passed', word) }, []).gaps, []);
  }
  for (const missing of ['scripts/audit_seo.py site;', 'scripts/audit_seo.py site/dev --development;']) {
    assert.match(assess({ ...pr, body: pr.body.replace(missing, '') }, []).gaps.join(), /full gate/);
  }
  assert.match(assess(fixture('DUMB', 'make verify-lite').pull_request, []).gaps.join(), /full gate/);
});

test('a nonstandard comment end does not hide later handoff lines', () => {
  const pr = fixture().pull_request;
  pr.body = '<!-- test notes --!>\n' + pr.body;
  assert.deepEqual(assess(pr, []).gaps, []);
});

test('a nonzero exit is a reported result but cannot be hidden by a later success', () => {
  for (const [result, expected] of [
    ['exit 0', false], ['exit 1', true], ['exit code 127', true],
    ['(exit 1); focused tests (exit 0)', true],
  ]) {
    const pr = fixture().pull_request;
    pr.body = pr.body.replace('passed', result);
    const { gaps, advice } = assess(pr, []);
    assert.deepEqual(gaps, []);
    assert.equal(advice.some(line => line.includes('validation gaps')), expected);
  }
});

test('reject a mismatched event file before sending any request', async () => {
  let reads = 0;
  for (const change of [{ GITHUB_REPOSITORY: 'I-am-PUID-0/dmbdb' },
    { GITHUB_REF: 'refs/pull/25/merge' }, { GITHUB_REF: 'refs/heads/dev' }]) {
    await assert.rejects(inspect(fixture(), async () => { reads++; }, { ...context, ...change }), /Invalid review event/);
  }
  assert.equal(reads, 0);
});

test('unclosed inline notes do not swallow later fields', () => {
  const pr = fixture().pull_request;
  pr.body = pr.body.replace('saved setup', 'saved setup <!-- todo');
  assert.deepEqual(assess(pr, []).gaps, []);
});

test('trailing slashes are optional for directories without conflating SEO targets', () => {
  const pr = fixture('DUMB_docs',
    'unittest discover; build_docs.py; audit_seo.py site/; audit_seo.py site/dev/; audit_reader_paths.py').pull_request;
  assert.deepEqual(assess(pr, []).gaps, []);
  pr.body = pr.body.replace('audit_seo.py site/;', '');
  assert.match(assess(pr, []).gaps.join(), /full gate/);
});

test('parse both command exit values and diagnostic separators', () => {
  for (const [result, failed] of [['exit: 1; unit tests passed', true], ['exit code=2', true],
    ['exit: 0', false], ['exit status: 0', false]]) {
    const pr = fixture().pull_request;
    const { gaps, advice } = assess({ ...pr, body: pr.body.replace('passed', result) }, []);
    assert.deepEqual(gaps, []);
    assert.equal(advice.some(item => item.includes('validation gaps')), failed);
  }
});

test('a closed inline comment can hide multiline fields without hiding following evidence', () => {
  const pr = fixture().pull_request;
  for (const end of ['-->', '--!>']) {
    const body = pr.body.replace('Checks: make verify passed', 'Risk: no <!-- note\nChecks: make verify passed\n' + end);
    const result = assess({ ...pr, body }, []);
    assert.match(result.gaps.join(), /List commands/);
    assert.doesNotMatch(result.gaps.join(), /Blockers/);
  }
});

test('accept template success wording and report negations even alongside success', () => {
  const pr = fixture('dmbdb', 'pnpm verify').pull_request;
  for (const [word, failed] of [
    ['passes', false], ['did not pass', true], ["didn't pass", true],
    ['not successful', true], ['never passed; focused tests passed', true],
    ['failed; rerun passes', true], ['fails', true], ['not run', true],
  ]) {
    const { gaps, advice } = assess({ ...pr, body: pr.body.replace('passed', word) }, []);
    assert.deepEqual(gaps, []);
    assert.equal(advice.some(line => line.includes('validation gaps')), failed);
  }
});
