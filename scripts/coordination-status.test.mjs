import test from 'node:test';
import assert from 'node:assert/strict';
import { applyBatch, localClient, destination, proposal, publish, readBatch } from './coordination-status.mjs';

const now = Date.parse('2026-05-05T20:45:00Z');
const user = { login: 'example', id: 2, type: 'User' };
const issue = { repo: 'dmbdb', updated_at: 'one', number: 15, node_id: 'issue', user, state: 'open',
  status: { name: 'Todo' }, labels: [], comments: 1, discussion: [{ id: 5, updated_at: 'one', body: 'private text' }] };
const pr = { repo: 'DUMB', user, body: 'sample', head: { sha: 'a' }, number: 12, draft: true,
  base: { repo: { full_name: 'I-am-PUID-0/DUMB' }, ref: 'dev', sha: 'b' }, state: 'open' };
const row = proposal({ issue, prs: [pr] }, 'Todo', 'In progress', 'pending:Todo>Todo>In progress', []);
const path = 'repos/I-am-PUID-0/dmbdb/issues/15';

test('only first-attempt owner schedules or dispatches in the correct repository and branch', () => {
  const env = { ISSUES_TOKEN: 'test', GITHUB_EVENT_NAME: 'schedule', GITHUB_REPOSITORY: 'I-am-PUID-0/dmbdb',
    GITHUB_REF: 'refs/heads/dev', GITHUB_ACTOR: 'I-am-PUID-0', GITHUB_TRIGGERING_ACTOR: 'I-am-PUID-0', GITHUB_RUN_ATTEMPT: '1' };
  assert.equal(destination(env), 'dmbdb');
  assert.equal(destination({ ...env, GITHUB_EVENT_NAME: 'workflow_dispatch',
    GITHUB_REPOSITORY: 'I-am-PUID-0/DUMB_docs', GITHUB_REF: 'refs/heads/master' }), 'DUMB_docs');
  for (const change of [{ GITHUB_EVENT_NAME: 'pull_request' }, { GITHUB_REPOSITORY: 'other/dmbdb' },
    { GITHUB_TRIGGERING_ACTOR: 'other' }, { GITHUB_REF: 'refs/heads/main' },
    { GITHUB_RUN_ATTEMPT: '2' }, { ISSUES_TOKEN: '' }]) assert.throws(() => destination({ ...env, ...change }));
});

function feed() {
  const head = 'a'.repeat(40);
  const actor = { login: 'I-am-PUID-0' };
  const repository = { full_name: 'I-am-PUID-0/DUMB' };
  const run = { id: 3, event: 'schedule', actor, triggering_actor: actor, head_sha: head, head_branch: 'dev',
    path: '.github/workflows/coordination-register.yml', status: 'completed', created_at: new Date(now).toISOString(),
    conclusion: 'success', run_attempt: 1, repository, head_repository: repository, check_suite_id: 4 };
  const job = { name: 'register', id: 2, head_sha: head, conclusion: 'success', run_id: 3, run_attempt: 1 };
  const check = { name: job.name, conclusion: 'success', head_sha: head, app: { slug: 'github-actions' }, check_suite: { id: 4 } };
  const notes = [];
  publish([row], line => {
    const [, title, message] = /^::notice title=(.+?)::(.+)$/.exec(line);
    notes.push({ title, message, path: '.github', annotation_level: 'notice' });
  });
  const get = async url => {
    assert.ok(url.startsWith('repos/I-am-PUID-0/DUMB/'));
    if (url.includes('workflow')) return { workflow_runs: [run] };
    if (url.endsWith('/attempts/1/jobs')) return { jobs: [job] };
    if (url.endsWith('/check-runs/2')) return check;
    if (url.includes('/annotations?')) return notes;
    if (url.endsWith('/branches/dev')) return { commit: { sha: head } };
    assert.fail('Unexpected URL');
  };
  return { run, job, check, notes, get };
}

test('bind proposals to one recent, trusted, successful run and matching check', async () => {
  assert.deepEqual(await readBatch('DUMB', feed().get, now), [row]);
  assert.ok(!JSON.stringify(row).includes('private text'));
  for (const delta of [{ event: 'pull_request' }, { actor: user }, { run_attempt: 2 },
    { head_branch: 'fork' }, { head_repository: { full_name: 'other/DUMB' } }, { status: 'in_progress' },
    { path: '.github/workflows/other.yml' }, { created_at: new Date(now - 3600000).toISOString() }]) {
    const f = feed();
    Object.assign(f.run, delta);
    assert.deepEqual(await readBatch('DUMB', f.get, now), []);
  }
  for (const change of [f => { f.job.run_id++; }, f => { f.check.app.slug = 'other'; },
    f => { f.notes.push(f.notes[0]); }, f => { f.notes[0].title = 'other'; }]) {
    const f = feed();
    change(f);
    assert.deepEqual(await readBatch('DUMB', f.get, now), []);
  }
});

test('only a fresh local issue is updated, then read back before acknowledging', async () => {
  let saved;
  const get = async url => {
    if (url === path) return saved || issue;
    if (url.includes('/comments?')) return issue.discussion;
    if (url.endsWith('DUMB/pulls/12')) return pr;
    assert.fail('Unexpected URL');
  };
  const patch = async (url, after) => {
    assert.equal(url, path);
    assert.equal(after, 'In progress');
    saved = { ...issue, updated_at: 'two', status: { name: after } };
    return saved;
  };
  const receipts = await applyBatch('dmbdb', [row], get, patch);
  assert.deepEqual(receipts, [{ id: 'issue', origin: row.origin, updated: 'two', after: 'In progress' }]);
  assert.deepEqual(await applyBatch('dmbdb', [row], get, assert.fail), []);
});

test('ignore cross-repo, duplicate, stale, delivered or unsafe proposals', async () => {
  const reject = async (rows, data = issue, pull = pr) => {
    const get = async url => url === path ? data : url.includes('comments?') ? data.discussion : pull;
    assert.deepEqual(await applyBatch('dmbdb', rows, get, assert.fail, assert.fail), []);
  };
  await reject([row, row]);
  for (const delta of [{ after: 'Done' }, { repo: 'DUMB_docs' }, { number: '../99' }, { author: 3 },
    { before: 'In review' }, { pulls: [['other', 9]] }, { snapshot: 'other' }]) await reject([{ ...row, ...delta }]);
  for (const delta of [{ state: 'closed' }, { status: { name: 'Backlog' } }, { pull_request: {} }, { updated_at: 'new' },
    { labels: [{ name: 'Merged to dev' }] }, { discussion: [{ ...issue.discussion[0], body: 'changed' }] }]) {
    await reject([row], { ...issue, ...delta });
  }
  for (const delta of [{ draft: false }, { state: 'closed' }, { user: { id: 4 } }, { head: { sha: 'new' } }]) {
    await reject([row], issue, { ...pr, ...delta });
  }
});

test('public companion metadata uses authenticated GET first and retries only 403/404 anonymously', async () => {
  for (const status of [200, 403, 404]) {
    const calls = [];
    const { get } = localClient('dmbdb', 'fixture', async (url, init) => {
      calls.push({ url, auth: init.headers.Authorization, method: init.method, redirect: init.redirect });
      return Response.json({ ok: true }, { status: calls.length === 1 ? status : 200 });
    });
    const url = 'https://api.github.com/repos/I-am-PUID-0/DUMB/actions/workflows/coordination-register.yml/runs';
    assert.deepEqual(await get(url.slice('https://api.github.com/'.length)), { ok: true });
    assert.deepEqual(calls, [
      { url, auth: 'Bearer fixture', method: 'GET', redirect: 'error' },
      ...(status === 200 ? [] : [{ url, auth: undefined, method: 'GET', redirect: 'error' }]),
    ]);
  }
});

test('no anonymous fallback on local requests or other errors; never retry a write', async () => {
  for (const [method, code, target] of [
    ['GET', 403, path], ['GET', 404, path], ['GET', 401, 'repos/I-am-PUID-0/DUMB/branches/dev'],
    ['GET', 503, 'repos/I-am-PUID-0/DUMB/pulls/1'], ['PATCH', 403, path], ['PATCH', 404, path],
  ]) {
    const calls = [];
    const { get, patch } = localClient('dmbdb', 'fixture', async (_, init) => {
      calls.push(init);
      return new Response('do not reveal', { status: code, headers: { 'x-ratelimit-remaining': '0' } });
    });
    await assert.rejects(method === 'GET' ? get(target) : patch(target, 'In progress'), error =>
      error.message === 'GitHub ' + method + ' ' + target.split('/')[3] + ' failed (' + code + ', remaining=0)');
    assert.equal(calls.length, 1);
    assert.equal(calls[0].headers.Authorization, 'Bearer fixture');
    assert.equal(calls[0].method, method);
    if (method === 'PATCH') assert.deepEqual(JSON.parse(calls[0].body), { status: 'In progress' });
    await assert.rejects(patch('repos/I-am-PUID-0/DUMB/issues/15', 'In progress'), /Unexpected/);
    assert.equal(calls.length, 1);
  }
});

test('annotation and failure diagnostics contain no response text or tokens', async () => {
  const { get } = localClient('dmbdb', 'fixture', async () => new Response('private text', { status: 403 }));
  await assert.rejects(get('repos/I-am-PUID-0/DUMB/check-runs/1/annotations'), /^Error: GitHub GET check-runs failed \(403\)$/);
  const { patch } = localClient('dmbdb', 'fixture', async () => { throw Error('private text'); });
  await assert.rejects(patch(path, 'In review'), /^Error: GitHub PATCH issues request failed$/);
  publish([], line => assert.equal(line, '::notice title=DUMB coordination v1::coord-v1:W10'));
});

test('a newer no-op cannot hide a trusted earlier receipt, and no older proposal can execute', async () => {
  const receipt = { id: 'issue', after: 'In progress', updated: 'two', origin: row.origin };
  const f = feed();
  const repository = { full_name: 'I-am-PUID-0/dmbdb' };
  const earlier = { ...f.run, head_repository: repository, repository, path: '.github/workflows/coordination-status.yml' };
  const latest = { ...earlier, id: 7 };
  const get = async url => {
    if (url.includes('workflow')) return { workflow_runs: [latest, earlier] };
    if (url.endsWith('/actions/runs/3')) return earlier;
    if (url.endsWith('/jobs')) {
      const old = url.includes('/runs/3/');
      return { jobs: [{ ...f.job, name: 'status', id: old ? 2 : 8, run_id: old ? 3 : 7 }] };
    }
    if (url.includes('/annotations?')) {
      let message;
      publish(url.includes('/2/') ? [receipt] : [], line => { message = line.split('::').at(-1); });
      return [{ ...f.notes[0], message }];
    }
    if (url.includes('/check-runs/')) return { ...f.check, name: 'status' };
    assert.fail('Unexpected URL');
  };
  assert.deepEqual(await readBatch('dmbdb', get, now), [receipt]);
  for (const failure of ['runs/7/attempts/1/jobs', 'check-runs/8', 'check-runs/8/annotations?per_page=100']) {
    let unavailable = 0;
    const partial = async url => {
      if (url.endsWith(failure)) throw Error('transient');
      return get(url);
    };
    assert.deepEqual(await readBatch('dmbdb', partial, now, () => unavailable++), [receipt]);
    assert.equal(unavailable, 1);
  }
  const failed = async url => {
    if (url.endsWith('/jobs')) throw Error('proposal unavailable');
    return f.get(url);
  };
  await assert.rejects(readBatch('DUMB', failed, now), /proposal unavailable/);
  earlier.run_attempt = 2;
  assert.deepEqual(await readBatch('dmbdb', get, now), []);
  const superseded = async path => path.includes('workflow') ?
    { workflow_runs: [{ ...f.run, id: 7, status: 'in_progress' }, f.run] } : f.get(path);
  assert.deepEqual(await readBatch('DUMB', superseded, now), []);
});

test('failed rows warn but cannot discard previously confirmed receipts', async () => {
  const warnings = [];
  let saved;
  const get = async url => {
    if (url === path) return saved || issue;
    if (url.includes('/issues/16')) throw Error('untrusted text');
    if (url.includes('/comments?')) return issue.discussion;
    return pr;
  };
  const patch = async () => (saved = { ...issue, updated_at: 'two', status: { name: row.after } });
  const received = await applyBatch('dmbdb', [row, { ...row, number: 16 }], get, patch, line => warnings.push(line));
  assert.deepEqual(received, [{ id: 'issue', origin: row.origin, updated: 'two', after: row.after }]);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /#16/);
  assert.doesNotMatch(warnings[0], /untrusted text/);
});

test('native manual status label cancels a published proposal even during the final read', async () => {
  let calls = 0, writes = 0;
  const get = async url => {
    if (url === path) return ++calls === 1 ? issue : { ...issue, labels: [{ name: 'Manual Status' }] };
    return url.includes('comments?') ? issue.discussion : pr;
  };
  const warnings = [];
  const received = await applyBatch('dmbdb', [row], get, () => { writes++; }, line => warnings.push(line));
  assert.equal(calls, 2);
  assert.equal(writes, 0);
  assert.deepEqual(warnings, []);
  assert.deepEqual(received, []);
});
