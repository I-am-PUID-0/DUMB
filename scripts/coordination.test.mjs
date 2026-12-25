import test from 'node:test';
import assert from 'node:assert/strict';
import { assemble, configuration, claims, discover, progress, record, references } from './coordination.mjs';
import { authorize, changes, reconcile, setup } from './coordination-board.mjs';

const config = configuration({ GITHUB_REPOSITORY_OWNER_ID: '1', COORDINATION_ACTORS: '2,3' });
const actor = { type: 'User', id: 2, login: 'example' };
const issue = { repo: 'DUMB', number: 12, node_id: 'issue', discussion: [], user: actor, labels: [] };
const pr = { ...issue, number: 15, node_id: 'pr', pull_request: true, body: 'Refs #12',
  head: { sha: 'a'.repeat(40) }, files: ['setup.js'], ci: 'action_required', draft: true };
const group = () => assemble([issue], [pr], config).get('DUMB#12');

test('untrusted events, missing participant configuration and rerun identities cannot write', () => {
  const env = { GITHUB_REPOSITORY: 'I-am-PUID-0/DUMB', GITHUB_REF: 'refs/heads/dev', GITHUB_EVENT_NAME: 'workflow_dispatch',
    GITHUB_ACTOR_ID: '1', GITHUB_REPOSITORY_OWNER_ID: '1', GITHUB_ACTOR: 'I-am-PUID-0', GITHUB_TRIGGERING_ACTOR: 'I-am-PUID-0' };
  authorize('setup', env);
  for (const override of [{ GITHUB_EVENT_NAME: 'pull_request' }, { GITHUB_EVENT_NAME: 'schedule' },
    { GITHUB_ACTOR_ID: '2' }, { GITHUB_REF: 'refs/heads/topic' }, { GITHUB_TRIGGERING_ACTOR: 'other' }]) {
    assert.throws(() => authorize('setup', { ...env, ...override }), /trusted/);
  }
  authorize('sync', { ...env, GITHUB_EVENT_NAME: 'schedule' });
  assert.throws(() => configuration({ COORDINATION_ACTORS: 'anyone' }), /numeric/);
});

test('one explicit reference per primary item; no implicit closing keywords or foreign repositories', () => {
  assert.deepEqual([...references({ ...pr, body: 'Fixes #9\nRefs other/repo#1\nRefs I-am-PUID-0/dmbdb#31. Companion #42' })], ['dmbdb#31']);
  assert.deepEqual([...assemble([issue], [{ ...pr, body: 'Refs #12\nRefs #5' }], config).keys()], ['DUMB#15']);
  const other = { ...actor, id: 3, login: 'other' };
  assert.equal(record(assemble([issue], [{ ...pr, user: other }], config).get('DUMB#15')).Coordination, 'Needs issue');
});

test('invited contributors claim themselves only, cannot release each other or impersonate approval', () => {
  const comments = [{ user: actor, body: 'Claim: checklist state\nComponent: setup\nRisk: Low\nMaintainer review: Accepted' },
    { user: { ...actor, id: 3 }, body: 'Release claim' }, { user: { ...actor, id: 5 }, body: 'Claim: all' }];
  const open = claims(comments, config.actors);
  assert.deepEqual([...open.keys()], [2]);
  assert.deepEqual(open.get(2), { user: actor, scope: 'checklist state', component: 'setup' });
  assert.equal(claims([...comments, { user: actor, body: 'Release claim' }], config.actors).size, 0);
});

test('companion PRs share an issue; overlaps across scopes are visible without locking entire repos', () => {
  const docs = { ...pr, repo: 'DUMB_docs', number: 2, files: ['guide.md'], body: 'Refs I-am-PUID-0/DUMB#12' };
  const second = { ...issue, number: 42 };
  const rows = assemble([issue, second], [pr, docs, { ...docs, number: 3, body: 'Refs I-am-PUID-0/DUMB#42' }], config);
  assert.equal(rows.size, 2);
  const data = record(rows.get('DUMB#12'));
  assert.equal(data['Active PRs'], 'DUMB#15, DUMB_docs#2');
  assert.equal(data['Potential overlap'], 'DUMB#42');
  assert.equal(data.Coordination, 'Overlap');
  assert.equal(data.Risk, 'High');
});

test('trusted plan can pair two unlinked PRs without implying an issue or authorization', () => {
  const plan = { 'DUMB#15': { prs: ['DUMB#15', 'dmbdb#8'], risk: 'Medium', component: 'Setup', scope: 'Sample' } };
  const other = { ...pr, repo: 'dmbdb', number: 8, files: ['components/Auth.vue'] };
  const rows = assemble([], [other, pr], { ...config, plan });
  assert.equal(rows.size, 1);
  const entry = rows.get('DUMB#15');
  assert.equal(record(entry).Risk, 'Critical');
  assert.equal(record(entry).Coordination, 'Needs issue');
  assert.equal(progress(entry, '', 'Todo', '1'), undefined);
});

test('draft, review, abandonment, owner override and delivery are distinct', () => {
  const g = group();
  assert.deepEqual(progress(g, '', 'Todo', '1'), { status: 'In progress', marker: 'Todo>In progress' });
  g.prs = [{ ...pr, draft: false }];
  assert.deepEqual(progress(g, 'Todo>In progress', 'In progress', '1'), { status: 'In review', marker: 'Todo>In review' });
  for (const state of ['Backlog', 'Done', 'Merged to dev', 'Available in dev image']) {
    assert.equal(progress(g, 'Todo>In progress', state, '1'), undefined);
  }
  assert.equal(progress(g, '', 'Todo', '2'), undefined);
  g.prs = [];
  assert.deepEqual(progress(g, 'Todo>In review', 'In review', '1'), { status: 'Todo', marker: '' });
  g.issue = { ...issue, labels: [{ name: 'Merged to dev' }] };
  assert.equal(progress(g, 'Todo>In review', 'In review', '1'), undefined);
});

test('never infers approval from CI; revisions invalidate stale manual evidence but do not lower risk', () => {
  const g = group();
  const current = { ...record(g), Risk: 'Critical', Verification: 'Passed', 'Maintainer review': 'Accepted', Component: 'Custom' };
  assert.deepEqual(changes(g, current, '1'), {});
  g.prs = [{ ...pr, head: { sha: 'b'.repeat(40) }, ci: 'success' }];
  const patch = changes(g, current, '1');
  assert.equal(patch.Verification, 'Pending');
  assert.equal(patch['Maintainer review'], 'Pending');
  assert.equal(patch.Risk, undefined);
  assert.equal(patch.Component, undefined);
});

test('discovery does not consult uninvited forks and rejects a changed revision before board writes', async () => {
  const foreign = { ...pr, user: { type: 'User', id: 900 } };
  const empty = await discover(config, async path => path.includes('/pulls?') ? [foreign] : []);
  assert.equal(empty.groups.size, 0);
  await assert.rejects(discover(config, async path => {
    if (path.includes('/pulls?')) return [pr];
    if (path.endsWith('pulls/15')) return { ...pr, head: { sha: 'b'.repeat(40) } };
    return [];
  }), /changed/);
});

function mock() {
  const conn = () => ({ nodes: [], pageInfo: { hasNextPage: false } });
  const project = { id: 'p', public: true, viewerCanUpdate: true, fields: conn(), views: conn(), items: conn() };
  project.fields.nodes.push({ id: 'title', name: 'Title', dataType: 'TITLE' },
    { id: 'status', name: 'Status', dataType: 'SINGLE_SELECT',
      options: ['Todo', 'Backlog', 'In progress', 'In review', 'Done'].map(name => ({ id: name, name })) });
  const writes = [];
  const item = { id: 'card', project: { id: 'p' }, content: { id: 'issue', state: 'OPEN' },
    fieldValues: { ...conn(), nodes: [{ field: { name: 'Status' }, name: 'Todo' }] } };
  project.items.nodes.push(item);
  const api = async (query, { input }) => {
    const op = query.split('(')[0];
    if (op === 'query Registry') return { user: { projectV2: structuredClone(project) } };
    if (op === 'query Rows') return { node: structuredClone(project) };
    if (op === 'query Item') return { node: structuredClone(item) };
    writes.push(input);
    if (op === 'mutation Field') {
      project.fields.nodes.push({ ...input, id: input.name, options: input.singleSelectOptions?.map(o => ({ ...o, id: o.name })) });
    } else if (op === 'mutation View') {
      const view = { ...input, id: input.name, number: 1 };
      project.views.nodes.push(view);
      return { createProjectV2View: { projectV2View: view } };
    } else if (op === 'mutation Filter') {
      project.views.nodes.find(v => v.id === input.viewId).filter = input.filter;
    } else if (op === 'mutation Clear') {
      item.fieldValues.nodes = item.fieldValues.nodes.filter(f => f.field.name !== input.fieldId);
    } else if (op === 'mutation Update') {
      const name = project.fields.nodes.find(f => f.id === input.fieldId).name;
      item.fieldValues.nodes = item.fieldValues.nodes.filter(f => f.field.name !== name);
      item.fieldValues.nodes.push({ field: { name }, text: input.value.text ?? input.value.singleSelectOptionId });
    } else assert.fail('Unexpected operation ' + op);
  };
  return { api, writes, project, item };
}

test('setup is additive, preview is read-only and a second reconciliation converges', async () => {
  const { api, writes, project } = mock();
  const report = () => {};
  const board = await setup(api, true, report);
  assert.equal(project.views.nodes.length, 2);
  writes.length = 0;
  await setup(api, true, report);
  const source = { issues: [issue], groups: new Map([['DUMB#12', group()]]) };
  await reconcile(api, board, source, config, { apply: false, report });
  assert.equal(writes.length, 0);
  await reconcile(api, board, source, config, { apply: true, report });
  assert.ok(writes.length > 0);
  assert.ok(writes.every(w => w.fieldId !== 'Assignees' && w.value.singleSelectOptionId !== 'Done'));
  writes.length = 0;
  await reconcile(api, board, source, config, { apply: true, report });
  assert.deepEqual(writes, []);
});

test('a replacement claim refreshes only autogenerated text and invalidates stale acceptance', () => {
  const register = scope => assemble([{ ...issue, discussion: [{ user: actor, body: 'Claim: ' + scope }] }], [], config).get('DUMB#12');
  const current = { ...changes(register('first'), {}, '1'), Verification: 'Passed', 'Maintainer review': 'Accepted' };
  const second = changes(register('second'), current, '1');
  assert.equal(second['Work scope'], 'second');
  assert.equal(second.Verification, 'Pending');
  assert.equal(second['Maintainer review'], 'Pending');
  current.Component = 'Manual';
  assert.equal(changes(register('third'), current, '1').Component, undefined);
  assert.equal(claims([{ user: actor, body: 'Claim: https://example.org @somebody' }], config.actors).size, 0);
});

test('a released claim restores only the progress managed by this sync', async () => {
  const { api, item, writes } = mock();
  const board = await setup(api, true, () => {});
  const args = { apply: true, report() {}, merged: async () => false };
  await reconcile(api, board, { issues: [issue], groups: new Map([['DUMB#12', group()]]) }, config, args);
  writes.length = 0;
  const restore = async (merged = false) => reconcile(api, board, { issues: [issue], groups: new Map() },
    config, { ...args, merged: async () => merged });
  item.isArchived = true;
  await restore();
  assert.deepEqual(writes, []);
  item.isArchived = false;
  // Confirm the restoration and marker clearing were requested.
  await restore();
  assert.ok(writes.some(w => w.fieldId === 'status' && w.value.singleSelectOptionId === 'Todo'));
});

test('changed source or merged work never rolls back to the inbox', async () => {
  const { api, writes } = mock();
  const board = await setup(api, true, () => {});
  const args = { apply: true, report() {}, merged: async () => true };
  const source = { issues: [issue], groups: new Map([['DUMB#12', group()]]) };
  writes.length = 0;
  await reconcile(api, board, source, { ...config, validate: async () => false }, args);
  assert.deepEqual(writes, []);
  await reconcile(api, board, source, config, args);
  writes.length = 0;
  await reconcile(api, board, { issues: [issue], groups: new Map() }, config, args);
  assert.ok(!writes.some(w => w.fieldId === 'status'));
});
