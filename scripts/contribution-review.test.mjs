import assert from 'node:assert/strict';
import test from 'node:test';
import { assess, inspect as runInspection, summary } from './contribution-review.mjs';

const context = { GITHUB_REPOSITORY: 'I-am-PUID-0/DUMB', GITHUB_REF: 'refs/pull/24/merge' };
const inspect = (event, get, env = context) => runInspection(event, get, env);

function fixture(repo = 'DUMB', command = 'make verify: pass') {
  const repository = { name: repo, owner: { login: 'I-am-PUID-0' }, full_name: 'I-am-PUID-0/' + repo };
  const sha = 'b'.repeat(40);
  return { repository, number: 24, pull_request: {
    head: { sha, repo: { full_name: 'example/fork' } },
    base: { sha: 'a'.repeat(40), ref: repo === 'DUMB_docs' ? 'master' : 'dev', repo: repository },
    user: { login: 'example' }, title: 'fix: update plan', draft: false, changed_files: 1,
    body: ['Refs I-am-PUID-0/DUMB#12', 'Scope: saved setup', 'Companions: None – backend only',
      'Tested SHA: ' + sha, 'Checks: ' + command, 'Blockers: None'].join('\n'),
  } };
}

const docsChecks = 'unittest discover: pass; build_docs.py: pass; audit_seo.py site: pass; audit_seo.py site/dev: pass; audit_reader_paths.py: pass';

test('handoff format works with all three gates; no pass is inferred', () => {
  for (const event of [fixture(), fixture('dmbdb', 'pnpm verify: pass'), fixture('DUMB_docs', docsChecks)]) {
    const pr = event.pull_request;
    pr.body = pr.body.replaceAll('\n', '\r\n');
    assert.deepEqual(assess(pr, ['README.md']).gaps, []);
    assert.match(summary(pr, []), /not verified passes/);
    assert.match(assess({ ...pr, body: pr.body.replace(': pass', '') }, []).gaps.join(), /Unassessed/);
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
  pr.body = 'Re<!-- ignored -->fs #12\nScope: <!-- explain -->\n<!--\nChecks: make verify: pass\n-->';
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

test('a nonstandard comment end does not hide later handoff lines', () => {
  const pr = fixture().pull_request;
  pr.body = '<!-- test notes --!>\n' + pr.body;
  assert.deepEqual(assess(pr, []).gaps, []);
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

test('a closed inline comment can hide multiline fields without hiding following evidence', () => {
  const pr = fixture().pull_request;
  for (const end of ['-->', '--!>']) {
    const body = pr.body.replace('Checks: make verify: pass', 'Risk: no <!-- note\nChecks: make verify: pass\n' + end);
    const result = assess({ ...pr, body }, []);
    assert.match(result.gaps.join(), /List commands/);
    assert.doesNotMatch(result.gaps.join(), /Blockers/);
  }
});

test('a fenced sample is not a handoff; visible inline commands are accepted', () => {
  const pr = fixture().pull_request;
  for (const fence of ['\x60\x60\x60', '~~~', '  \x60\x60\x60\x60']) {
    const sample = fence + 'text\n' + pr.body + '\n' + fence;
    const hidden = { ...pr, body: sample };
    assert.match(assess(hidden, []).gaps.join(), /Refs/);
    assert.doesNotMatch(summary(hidden, []), /Expected metadata present/);
    assert.deepEqual(assess({ ...pr, body: sample + '\n' + pr.body }, []).gaps, []);
  }
});

test('unknown or negated outcomes, duplicate keys and incomplete commands are unassessed', () => {
  for (const checks of ['make verify: not yet passed', 'make verify did not pass', 'make verify: exit: 1',
    'make verify passes', 'make verify: 0', 'make verify: fail; make verify: pass',
    'make verify-lite: pass', 'make verify; focused: pass', 'make verify: pass; pending']) {
    const pr = fixture('DUMB', checks).pull_request;
    assert.match(assess(pr, []).gaps.join(), /Unassessed/);
    assert.doesNotMatch(summary(pr, []), /Expected metadata present/);
  }
});

test('every gate has its own result; development and release SEO checks remain distinct', () => {
  const checks = docsChecks.replaceAll('site:', 'site/:').replaceAll('site/dev:', 'site/dev/:');
  assert.deepEqual(assess(fixture('DUMB_docs', checks).pull_request, []).gaps, []);
  for (const bad of [docsChecks.replaceAll(': pass;', ';'), checks.replace('audit_seo.py site/: pass; ', ''),
    checks.replace('audit_seo.py site/dev/: pass; ', ''), 'unittest discover, build_docs.py, audit_seo.py site, audit_seo.py site/dev, audit_reader_paths.py: pass']) {
    assert.match(assess(fixture('DUMB_docs', bad).pull_request, []).gaps.join(), /Unassessed/);
  }
});

test('one non-passing command cannot be hidden by another passing command', () => {
  for (const token of ['pass', 'fail', 'blocked', 'skipped', 'pending']) {
    const pr = fixture('dmbdb', 'pnpm verify: ' + token + '; focused: pass').pull_request;
    const result = assess(pr, []);
    assert.deepEqual(result.gaps, []);
    assert.equal(result.advice.some(line => line.includes('validation gaps')), token !== 'pass');
  }
});

test('fences in comments and comments in fences do not hide the following handoff', () => {
  const pr = fixture().pull_request;
  for (const fence of ['\x60\x60\x60', '~~~']) {
    for (const prefix of ['<!--\n' + fence + '\n-->', fence + 'text\n<!--\n' + fence]) {
      for (const ending of ['\n', '\r\n']) {
        const body = (prefix + '\n' + pr.body).replaceAll('\n', ending);
        assert.deepEqual(assess({ ...pr, body }, []).gaps, []);
        assert.match(summary({ ...pr, body }, []), /Expected metadata present/);
      }
    }
  }
});

test('a standalone triple-backtick command neither opens a fence nor exposes a later fenced sample', () => {
  const pr = fixture().pull_request;
  const ticks = '\x60'.repeat(3);
  const inline = ticks + 'make verify' + ticks + '\n';
  assert.deepEqual(assess({ ...pr, body: inline + pr.body }, []).gaps, []);
  for (const suffix of ['', 'text']) {
    const body = inline + ticks + suffix + '\n' + pr.body + '\n' + ticks;
    assert.match(assess({ ...pr, body }, []).gaps.join(), /Unassessed/);
  }
});
