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

test('only the visible six-line header is assessed, independently of later prose', () => {
  for (const event of [fixture(), fixture('dmbdb', 'pnpm verify: pass'), fixture('DUMB_docs', docsChecks)]) {
    const pr = event.pull_request;
    const example = pr.body;
    const prose = '\n\n## Summary\n<!-- notes\n' + example + '\n-->\n~~~\n' + example + '\n~~~';
    const body = (example + prose).replaceAll('\n', '\r\n');
    assert.deepEqual(assess({ ...pr, body }, []).gaps, []);
    assert.match(summary({ ...pr, body }, []), /not verified passes/);
    for (const prefix of ['\n', '## Example\n', '<!--\n', '~~~text\n', '\x60\x60\x60\n', '> ']) {
      assert.match(summary({ ...pr, body: prefix + body }, []), /Unassessed/);
    }
    for (const bad of ['<!-- hidden -->', '\x60value\x60', 'TODO', '']) {
      assert.match(summary({ ...pr, body: body.replace('saved setup', bad) }, []), /Unassessed/);
    }
    const moved = example.split('\n');
    [moved[1], moved[2]] = [moved[2], moved[1]];
    assert.match(summary({ ...pr, body: moved.join('\n') + prose }, []), /Unassessed/);
  }
});

test('draft accepts focused results; stale SHA, wrong branch and unsafe references are visible', () => {
  const pr = fixture('DUMB', 'focused: pass').pull_request;
  pr.body = pr.body.replace('Refs I-am-PUID-0/DUMB#12', 'Refs #12');
  assert.deepEqual(assess({ ...pr, draft: true }, []).gaps, []);
  assert.match(assess(pr, []).gaps.join(), /gate key/);
  pr.body = pr.body.replace(pr.head.sha, 'c'.repeat(40)) + '\n\nIssue-ready: #12';
  pr.title = 'Fixes https://github.com/I-am-PUID-0/DUMB/issues/12';
  pr.base.ref = 'master';
  const result = summary(pr, []);
  for (const text of ['SHA', 'closing', 'completion', 'Target dev']) assert.ok(result.includes(text));
});

test('every required key needs its own explicit result', () => {
  const pr = fixture('DUMB_docs', docsChecks).pull_request;
  for (const body of [
    pr.body.replace('audit_seo.py site: pass; ', ''),
    pr.body.replace('audit_seo.py site/dev: pass; ', ''),
    pr.body.replaceAll(': pass;', ';'),
    pr.body.replace('build_docs.py: pass', 'build_docs.py: fail; build_docs.py: pass'),
  ]) assert.match(summary({ ...pr, body }, []), /Unassessed/);
  assert.deepEqual(assess({ ...pr, body: pr.body.replaceAll('site:', 'site/:').replaceAll('site/dev:', 'site/dev/:') }, []).gaps, []);
});

test('unknown, missing or negated outcomes never imply approval', () => {
  for (const value of ['not yet passed', 'did not pass', 'passes', 'exit: 1', '', 'pass; extra: pass']) {
    assert.match(summary(fixture('DUMB', 'make verify: ' + value).pull_request, []), /Unassessed/);
  }
  for (const result of ['pass', 'fail', 'blocked', 'pending', 'skipped']) {
    const pr = fixture('dmbdb', 'pnpm verify: ' + result + '; focused: pass').pull_request;
    const report = assess(pr, []);
    assert.deepEqual(report.gaps, []);
    assert.equal(report.advice.some(line => line.includes('validation gaps')), result !== 'pass');
  }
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

test('reject a mismatched event file before sending any request', async () => {
  let reads = 0;
  for (const change of [{ GITHUB_REPOSITORY: 'I-am-PUID-0/dmbdb' },
    { GITHUB_REF: 'refs/pull/25/merge' }, { GITHUB_REF: 'refs/heads/dev' }]) {
    await assert.rejects(inspect(fixture(), async () => { reads++; }, { ...context, ...change }), /Invalid review event/);
  }
  assert.equal(reads, 0);
});

test('unfilled placeholders are not scope or companion details; command results can be pending', () => {
  const pr = fixture().pull_request;
  for (const sample of ['pending', 'PENDING.', 'TODO', 'TBA', 'tbd', 'N/A', 'None', 'unknown', '...']) {
    for (const field of ['saved setup', 'None – backend only']) {
      const body = pr.body.replace(field, sample);
      assert.match(summary({ ...pr, body }, []), /Unassessed/);
    }
  }
  const waiting = assess({ ...pr, body: pr.body.replace('make verify: pass', 'make verify: pending') }, []);
  assert.deepEqual(waiting.gaps, []);
  assert.ok(waiting.advice.some(line => line.includes('validation gaps')));
  assert.deepEqual(assess(pr, []).gaps, []);
});

test('reject markup and invisible characters inside the header, never scan later prose for evidence', () => {
  const pr = fixture().pull_request;
  const after = '\n](https://example.com/pixel.png)\n\n## Additional detail\n![example](https://example.com/image.png)';
  const plain = pr.body.replace('saved setup', 'Résumé — análisis de la configuración 漢字')
    .replace('None – backend only', 'I-am-PUID-0/DUMB_docs#123 https://example.com/path_to/file?a=1&b=2');
  assert.deepEqual(assess({ ...pr, body: plain + after }, []).gaps, []);
  for (const bad of ['![saved setup', '[[text]]', '\\', '\x60', '~~text', '_hidden_', '**text', 'a|b',
    '$', '\u202e', '\u2067', '\u200b', '\ufeff', '\u00ad', '\u0000', '\t', '\u2028', '\u2029']) {
    const body = pr.body.replace('saved setup', () => bad) + after;
    assert.match(summary({ ...pr, body }, []), /Unassessed/);
  }
  const tail = pr.body.replace('Blockers: None', 'Blockers: None\u200b');
  assert.match(summary({ ...pr, body: tail }, []), /Unassessed/);
});
