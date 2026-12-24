import test from 'node:test';
import assert from 'node:assert/strict';
import { readVoteReport, featureVotes, syncVotes, incidentPlan, monitors, reconcile } from './community.mjs';

const repo = 'I-am-PUID-0/DUMB';
const dashboard = 'I-am-PUID-0/dmbdb';
const key = repo + '#12';

test('counts only original thumbs-up, pages, ignores PRs and keeps repo numbers distinct', async () => {
  const votes = await featureVotes(async path => {
    assert.match(path, /state=open&labels=enhancement&per_page=100/);
    if (path.includes(dashboard)) return [{ number: 12, reactions: { '+1': 0 } }];
    if (path.endsWith('page=1')) return Array(100).fill({ pull_request: {} });
    return [{ number: 12, reactions: { '+1': 5, heart: 6, total_count: 11 } }];
  });
  assert.deepEqual([...votes], [[key, 5], [dashboard + '#12', 0]]);
  await assert.rejects(featureVotes(async () => [{ number: 12 }]), /reaction count/);
});

function item(id, number, votes, nameWithOwner = repo) {
  return { id, content: { number, repository: { nameWithOwner } }, fieldValueByName: { number: votes } };
}

function board(nodes, endCursor) {
  return { user: { projectV2: { id: 'board', viewerCanUpdate: true,
    field: { dataType: 'NUMBER', id: 'votes' },
    items: { nodes, pageInfo: { hasNextPage: !!endCursor, endCursor } } } } };
}

test('only changes the matching active Votes field, including decreases to zero', async () => {
  const writes = [];
  const graphql = async (query, variables) => {
    if (query.startsWith('mutation')) {
      writes.push(variables);
      return { updateProjectV2ItemFieldValue: { projectV2Item: { id: variables.item } } };
    }
    assert.equal(variables.number, 7);
    return variables.after ? board([item('write', 12, 5)]) : board([
      { content: null }, { content: {} }, item('other', 12, 5, 'other/repo'),
      item('same', 12, 4, dashboard), { ...item('archive', 12, 7), isArchived: true },
    ], 'next');
  };
  const data = new Map([[key, 0], [dashboard + '#12', 4], [repo + '#99', 3]]);
  for (const apply of [false, true]) {
    assert.deepEqual(await syncVotes(data, graphql, apply), { changes: 1, missing: [repo + '#99'] });
    assert.equal(writes.length, Number(apply));
  }
  assert.deepEqual(writes[0], { project: 'board', field: 'votes', item: 'write', votes: 0 });
});

test('unavailable project or invalid field, access or cursor stops writes', async () => {
  await assert.rejects(syncVotes(new Map(), async () => ({ user: null }), true), /Votes/);
  const page = board([], 'same');
  await assert.rejects(syncVotes(new Map(), async () => page, true), /cursor/);
  page.user.projectV2.viewerCanUpdate = false;
  await assert.rejects(syncVotes(new Map(), async () => page, true), /cannot update/);
});

const now = Date.parse('2026-11-15T10:00:00Z');
const spec = monitors.find(([, file]) => file === 'security-checks.yml');
const run = { head_repository: { full_name: repo }, head_branch: 'dev', path: '.github/workflows/' + spec[1],
  id: 123, run_number: 42, run_attempt: 1, event: 'schedule', status: 'completed', conclusion: 'failure', updated_at: new Date(now).toISOString() };
const plan = (changes = {}, issues = []) => incidentPlan(spec, [{ ...run, ...changes }], issues, now);
const ticket = { ...plan()[1], number: 34, state: 'open', user: { login: 'github-actions[bot]' },
  created_at: new Date(now - 60000).toISOString() };

test('one owner-assigned ticket per monitor; repeat, refresh and recover', () => {
  assert.deepEqual(ticket.assignees, ['I-am-PUID-0']);
  assert.deepEqual(ticket.labels, ['github_actions']);
  assert.equal(plan({}, [ticket]), undefined);
  const [path, { body }] = plan({ id: 124, run_number: 43, display_title: 'untrusted' }, [ticket]);
  assert.equal(path, 'repos/' + repo + '/issues/34');
  assert.match(body, /runs\/124/);
  assert.doesNotMatch(body, /untrusted/);
  assert.deepEqual(plan({ conclusion: 'success', run_attempt: 2 }, [ticket]), [path, { state: 'closed', state_reason: 'completed' }]);
  assert.equal(plan({ run_number: 41, conclusion: 'success', updated_at: new Date(now - 120000).toISOString() }, [ticket]), undefined);
});

test('never edits a human ticket, PR or lookalike and respects manual closure', () => {
  for (const change of [{ user: { login: 'person' } }, { pull_request: {} }, { body: 'same title' }]) {
    assert.equal(plan({ conclusion: 'success', run_number: 43 }, [{ ...ticket, ...change }]), undefined);
  }
  assert.throws(() => plan({}, [ticket, ticket]), /Ambiguous/);
  assert.equal(plan({}, [{ ...ticket, state: 'closed', closed_at: run.updated_at }]), undefined);
});

test('fork, PR, wrong path, cancelled, active and historical runs are not incidents', () => {
  for (const changes of [{ head_repository: { full_name: 'someone/fork' } }, { event: 'pull_request' },
    { head_branch: 'topic' }, { path: 'other' }, { status: 'in_progress' },
    { conclusion: 'cancelled' }, { updated_at: new Date(now - 72 * 3600000).toISOString() }]) {
    assert.equal(plan(changes), undefined);
  }
});

test('two consecutive failed documentation runs, not a transient failure', () => {
  const docs = monitors.find(([, file]) => file === 'deploy.yml');
  const failed = { ...run, head_repository: { full_name: repo + '_docs' }, head_branch: 'master',
    path: '.github/workflows/deploy.yml' };
  assert.equal(incidentPlan(docs, [failed], [], now), undefined);
  assert.equal(incidentPlan(docs, [failed, { ...failed, conclusion: 'success' }], [], now), undefined);
  assert.ok(incidentPlan(docs, [failed, { ...failed, id: 122 }], [], now));
});

test('report never writes and an API error cannot be mistaken for recovery', async () => {
  const writes = [];
  const call = async (path, options) => {
    if (options) return writes.push([path, options.method]);
    if (path.includes('creator=')) return [];
    if (path.includes('deploy.yml')) throw Error('unavailable');
    return { workflow_runs: [run] };
  };
  for (const apply of [false, true]) {
    await assert.rejects(reconcile(call, apply, () => {}, now), /Incomplete/);
    assert.equal(writes.length, Number(apply));
  }
  assert.deepEqual(writes, [['repos/' + repo + '/issues', 'POST']]);
});

test('recovery between failure discovery and ticket creation still closes it', () => {
  const late = { ...ticket, created_at: new Date(now + 30000).toISOString() };
  const recovery = { id: 124, run_number: 43, conclusion: 'success' };
  assert.equal(plan(recovery, [late])[1].state, 'closed');
  assert.equal(plan({ ...recovery, run_number: 41 }, [late]), undefined);
  assert.equal(plan({ ...recovery, run_number: 42 }, [late]), undefined);
  assert.equal(plan({ id: 122, run_number: 41 }, [late]), undefined);
  assert.throws(() => plan({ run_attempt: null }, [late]), /identity/);
});

test('an incomplete second page cannot apply already queued vote edits', async () => {
  for (const fail of [true, false]) {
    const calls = [];
    const graphql = async (query, variables) => {
      calls.push(query.split('(')[0]);
      if (variables.after && fail) throw Error('second page unavailable');
      return board([item('write', 12, 1)], 'same');
    };
    await assert.rejects(syncVotes(new Map([[key, 2]]), graphql, true), fail ? /unavailable/ : /cursor/);
    assert.deepEqual(calls, ['query','query']);
  }
});

test('a rejected token restarts the preview anonymously without partial data or credential output', async () => {
  for (const status of [401, 403]) {
    const calls = [], warnings = [];
    const votes = await readVoteReport('fixture', false, async (path, options) => {
      calls.push([path.includes(dashboard), options?.token]);
      if (!options) return [{ number: 31, reactions: { '+1': 1 } }];
      if (path.includes(dashboard)) throw Object.assign(Error('fixture'), { status });
      return [{ number: 32, reactions: { '+1': 2 } }];
    }, line => warnings.push(line));
    assert.deepEqual([...votes], [[repo + '#31', 1], [dashboard + '#31', 1]]);
    assert.deepEqual(calls, [[false, 'fixture'], [true, 'fixture'], [false, undefined], [true, undefined]]);
    assert.equal(warnings.length, 1);
    assert.ok(warnings[0].includes(String(status)) && !warnings[0].includes('fixture'));
  }
});

test('no fallback on apply, missing credentials or unrelated service errors', async () => {
  for (const [token, apply, status] of [['fixture', true, 401], [undefined, false, 403], ['fixture', false, 503]]) {
    const error = Object.assign(Error('response'), { status });
    let attempts = 0;
    await assert.rejects(readVoteReport(token, apply, async () => { attempts++; throw error; }), error);
    assert.equal(attempts, 1);
  }
});
