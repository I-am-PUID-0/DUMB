import test from 'node:test';
import assert from 'node:assert/strict';
import { applyBatch, destination, proposal, publish, readBatch } from './coordination-status.mjs';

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
    assert.deepEqual(await applyBatch('dmbdb', rows, get, assert.fail), []);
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
