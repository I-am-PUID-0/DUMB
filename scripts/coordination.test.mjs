import test from 'node:test';
import assert from 'node:assert/strict';
import { assemble, ciResult, configuration, claims, discover, progress, record, references } from './coordination.mjs';
import { authorize, changes, handoffState, reconcile as reconcileBoard, setup, statusWriter, receiptReader } from './coordination-board.mjs';

// Emulate GitHub mirroring a successful native issue mutation to the board.
// Route it through the mock's fault injection just like other field writes.
function reconcile(api, board, source, settings, options) {
  const writer = () => async (_, target) => {
    await api('mutation Update(', { input: { fieldId: 'status', value: { singleSelectOptionId: target } } });
    return true;
  };
  return reconcileBoard(api, board, source, settings, { writer, ...options });
}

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
  const current = { ...changes(g, {}, '1'), Risk: 'Critical', Verification: 'Passed', 'Maintainer review': 'Accepted' };
  Object.assign(current, changes(g, current, '1'));
  Object.assign(current, { 'Reviewed revision': current.Revision, Verification: 'Passed', 'Maintainer review': 'Accepted' });
  assert.deepEqual(changes(g, current, '1'), {});
  g.prs = [{ ...pr, head: { sha: 'b'.repeat(40) }, ci: 'success' }];
  const patch = changes(g, current, '1');
  assert.equal(patch.Verification, 'Pending');
  assert.equal(patch['Maintainer review'], 'Pending');
  assert.equal(patch.Risk, undefined);
  assert.equal(patch.Component, undefined);
  assert.equal(changes(g, { ...current, Component: 'Custom' }, '1').Component, undefined);
});

test('discovery ignores uninvited forks and marks incomplete comparisons explicitly', async () => {
  const foreign = { ...pr, user: { type: 'User', id: 900 } };
  const empty = await discover(config, async path => path.includes('/pulls?') ? [foreign] : []);
  assert.equal(empty.groups.size, 0);
  const changed = await discover(config, async path => {
    if (path.includes('/pulls?')) return [pr];
    if (path.endsWith('pulls/15')) return { ...pr, head: { sha: 'b'.repeat(40) } };
    return [];
  });
  assert.equal(record(changed.groups.get('DUMB#15')).Coordination, 'Recheck');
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
  const api = async (query, { input, login, number }) => {
    const op = query.split('(')[0];
    if (op === 'query Registry') return { user: { projectV2: structuredClone(project) } };
    if (op === 'query Columns') {
      assert.ok(login && Number.isInteger(number));
      const view = project.views.nodes.find(v => v.number === number);
      const nodes = view.configuration.visibleFieldIds.map(id => ({ id }));
      const visibleFields = { ...conn(), nodes, totalCount: nodes.length };
      return { user: { projectV2: { id: project.id, public: true, viewerCanUpdate: true,
        view: { ...view, configuration: { visibleFields } } } } };
    }
    if (op === 'query Rows') return { node: structuredClone(project) };
    if (op === 'query Item') return { node: structuredClone(item) };
    writes.push(input);
    if (op === 'mutation Field') {
      project.fields.nodes.push({ ...input, id: input.name, options: input.singleSelectOptions?.map(o => ({ ...o, id: o.name })) });
    } else if (op === 'mutation View') {
      const view = { ...input, id: input.name, number: project.views.nodes.length + 1, updatedAt: 'v1' };
      project.views.nodes.push(view);
      return { createProjectV2View: { projectV2View: view } };
    } else if (op === 'mutation Filter') {
      const view = project.views.nodes.find(v => v.id === input.viewId);
      Object.assign(view, { name: input.name ?? view.name, filter: input.filter });
      return { updateProjectV2View: { projectV2View: structuredClone(view) } };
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

test('a replacement claim invalidates stale acceptance without republishing claim text', () => {
  const register = scope => assemble([{ ...issue, discussion: [{ user: actor, body: 'Claim: ' + scope }] }], [], config).get('DUMB#12');
  const current = { ...changes(register('first'), {}, '1'), Verification: 'Passed', 'Maintainer review': 'Accepted' };
  const second = changes(register('second'), current, '1');
  assert.equal(current['Work scope'], 'See claim on DUMB#12');
  assert.equal(second['Work scope'], undefined);
  assert.notEqual(second.Revision, current.Revision);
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

test('revision identity covers all head and base SHAs without growing with PR count', () => {
  for (const count of [10, 11]) {
    const g = group();
    g.prs = Array.from({ length: count }, (_, i) => ({ ...pr, number: 20 + i, base: { sha: 'a'.repeat(40) } }));
    const initial = record(g);
    assert.equal(initial.Revision.length, 64);
    assert.ok(initial['Active PRs'].includes('DUMB#' + (19 + count)));
    for (const field of ['base', 'head']) {
      g.prs.at(-1)[field] = { sha: 'd'.repeat(40) };
      assert.notEqual(record(g).Revision, initial.Revision);
      g.prs.at(-1)[field] = { sha: 'a'.repeat(40) };
    }
  }
});

const options = { apply: true, report() {}, merged: async () => false };
const valueOf = (item, name) => {
  const field = item.fieldValues.nodes.find(v => v.field.name === name);
  return field?.text ?? field?.name;
};
const data = g => ({ issues: [issue], groups: g ? new Map([['DUMB#12', g]]) : new Map() });

test('interrupted scope writes retain automation ownership without overwriting manual edits', async () => {
  for (const populated of [true, false]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    if (populated) await reconcile(api, board, data(group()), config, options);
    const g = group();
    g.plan = { scope: 'new scope', acceptance: 'new criteria', component: 'services' };
    const stop = (q, args) => {
      if (args.input?.fieldId === 'Acceptance criteria') throw Error('offline');
      return api(q, args);
    };
    await assert.rejects(reconcile(stop, board, data(g), config, options), /offline/);
    assert.equal(valueOf(item, 'Work scope'), 'new scope');
    item.fieldValues.nodes.find(v => v.field.name === 'Component').text = 'operator';
    await reconcile(api, board, data(g), config, options);
    assert.equal(valueOf(item, 'Component'), 'operator');
    assert.equal(valueOf(item, 'Acceptance criteria'), 'new criteria');
    g.plan.scope = 'next scope';
    await reconcile(api, board, data(g), config, options);
    assert.equal(valueOf(item, 'Work scope'), 'next scope');
  }
});

test('interrupted status transitions can finish and restore on abandonment', async () => {
  for (const failure of ['status', 'Progress origin']) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const g = group();
    g.prs = [{ ...pr, draft: false }];
    const stop = (q, args) => {
      if (args.input?.fieldId === failure && !args.input.value.text?.startsWith('pending:')) throw Error('offline');
      return api(q, args);
    };
    await assert.rejects(reconcile(stop, board, data(g), config, options),
      failure === 'status' ? /Native issue updates failed/ : /offline/);
    await reconcile(api, board, data(g), config, options);
    assert.equal(valueOf(item, 'Status'), 'In review');
    const ambiguous = failure === 'Progress origin';
    assert.equal(valueOf(item, 'Progress origin'), ambiguous ? 'Manual' : 'Todo>In review');
    await reconcile(api, board, data(), config, options);
    assert.equal(valueOf(item, 'Status'), ambiguous ? 'In review' : 'Todo');
    assert.equal(valueOf(item, 'Coordination'), 'Inactive');
    assert.equal(valueOf(item, 'Progress origin'), ambiguous ? 'Manual' : undefined);
    const plan = { risk: 'High', scope: 'revisit', prs: [] };
    const reopened = assemble([issue], [], { ...config, plan: { 'DUMB#12': plan } });
    await reconcile(api, board, { issues: [issue], groups: reopened }, config, options);
    assert.equal(valueOf(item, 'Coordination'), 'Planning');
    assert.equal(valueOf(item, 'Work scope'), 'revisit');
  }
});

test('retire a superseded standalone PR without touching project status', async () => {
  const { api, item, writes } = mock();
  const board = await setup(api, true, () => {});
  item.content = { id: 'pr', __typename: 'PullRequest', state: 'OPEN', repository: { nameWithOwner: 'I-am-PUID-0/DUMB' }, number: 15 };
  const groups = assemble([], [pr], config);
  await reconcile(api, board, { issues: [], groups }, config, options);
  assert.equal(valueOf(item, 'Coordination'), 'Needs issue');
  writes.length = 0;
  const source = { ...data(), snapshots: new Map([['pr', pr]]) };
  await reconcile(api, board, source, { ...config, validate: async () => false }, options);
  assert.equal(valueOf(item, 'Coordination'), 'Needs issue');
  await reconcile(api, board, source, config, options);
  assert.equal(valueOf(item, 'Coordination'), 'Inactive');
  assert.ok(writes.every(w => w.fieldId !== 'status'));
});

test('a concurrent edit stops subsequent writes; evidence predating a revision expires', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const racing = async (q, args) => {
    const result = await api(q, args);
    if (args.input?.fieldId === 'Verification') item.fieldValues.nodes.push({ field: { name: 'Component' }, text: 'Manual' });
    return result;
  };
  await reconcile(racing, board, data(group()), config, options);
  assert.equal(valueOf(item, 'Component'), 'Manual');
  assert.equal(valueOf(item, 'Revision'), undefined);
  await reconcile(api, board, data(group()), config, options);
  for (const entry of item.fieldValues.nodes) {
    if (entry.field.name === 'Revision') entry.updatedAt = '2026-01-02T12:00:00Z';
    if (entry.field.name === 'Maintainer review') {
      delete entry.text;
      entry.name = 'Accepted';
      entry.updatedAt = '2026-01-01T12:00:00Z';
    }
  }
  await reconcile(api, board, data(group()), config, options);
  assert.equal(valueOf(item, 'Maintainer review'), 'Pending');
});

test('a maintainer can restore the previous automatic scope', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = group();
  g.plan = { scope: 'alpha' };
  await reconcile(api, board, data(g), config, options);
  g.plan.scope = 'beta';
  await reconcile(api, board, data(g), config, options);
  assert.equal(valueOf(item, 'Work scope'), 'beta');
  item.fieldValues.nodes.find(v => v.field.name === 'Work scope').text = 'alpha';
  await reconcile(api, board, data(g), config, options);
  assert.equal(valueOf(item, 'Work scope'), 'alpha');
});

test('an old decision saved after the new revision cannot carry over', () => {
  const g = group();
  const current = changes(g, {}, '1');
  const old = current.Revision;
  g.prs = [{ ...pr, head: { sha: '1'.repeat(40) } }];
  Object.assign(current, changes(g, current, '1'));
  Object.assign(current, { 'Reviewed revision': old, Verification: 'Passed', 'Maintainer review': 'Accepted' });
  const patch = changes(g, current, '1');
  assert.equal(patch.Verification, 'Pending');
  assert.equal(patch['Maintainer review'], 'Pending');
});

test('different base, PR or missing attribution never attests to the current head', () => {
  const change = { ...pr, base: { sha: 'base', ref: 'dev', repo: { id: 5 } }, head: { sha: 'head', ref: 'topic', repo: { id: 8 } } };
  const run = { event: 'pull_request', head_sha: 'head', head_branch: 'topic', head_repository: { id: 8 },
    pull_requests: [change], conclusion: 'success' };
  assert.equal(ciResult([run], change), 'success');
  for (const entry of [{ number: 16 }, { base: { ...change.base, sha: 'other' } }, { base: { ...change.base, ref: 'master' } }]) {
    assert.equal(ciResult([{ ...run, pull_requests: [{ ...change, ...entry }] }], change), 'Unattributed');
  }
  assert.equal(ciResult([{ ...run, pull_requests: [] }], change), 'Unattributed');
});

test('an unavailable PR does not leave its earlier coordination stage visible', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = group();
  await reconcile(api, board, data(g), config, options);
  g.prs = [{ ...pr, unavailable: true }];
  await reconcile(api, board, data(g), { ...config, validate: async () => false }, options);
  assert.equal(valueOf(item, 'Coordination'), 'Recheck');
  assert.equal(valueOf(item, 'Status'), 'In progress');
});

test('a tracking issue inherits a placeholder plan even when a claim already exists', () => {
  const plan = { 'DUMB#15': { prs: ['DUMB#15', 'dmbdb#19'], risk: 'Critical', scope: 'approved scope',
    component: 'API', acceptance: 'required', dependencies: 'dashboard' } };
  const linked = { ...issue, discussion: [{ user: actor, body: 'Claim: proposed scope' }] };
  const companion = { ...pr, repo: 'dmbdb', number: 19, body: '', files: ['index.md'] };
  for (const changes of [[pr, companion], [companion, pr]]) {
    const groups = assemble([linked], changes, { ...config, plan });
    assert.equal(groups.size, 1);
    assert.deepEqual(groups.get('DUMB#12').plan, plan['DUMB#15']);
    const details = record(groups.get('DUMB#12'));
    assert.equal(details.Risk, 'Critical');
    assert.equal(details['Work scope'], 'approved scope');
  }
});

test('only confirmed out-of-scope standalone PRs retire after leaving discovery', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  item.content = { id: 'pr', __typename: 'PullRequest', state: 'OPEN', repository: { nameWithOwner: 'I-am-PUID-0/DUMB' }, number: 15 };
  await reconcile(api, board, { issues: [], groups: assemble([], [pr], config) }, config, options);
  const source = await discover(config, async path => {
    if (path.endsWith('/pulls/15')) return { ...pr, state: 'open', base: { ref: 'master' } };
    return [];
  });
  await reconcile(api, board, { ...source, orphan: async () => { throw Error('offline'); } }, config, options);
  assert.equal(valueOf(item, 'Coordination'), 'Needs issue');
  await reconcile(api, board, source, config, options);
  assert.equal(valueOf(item, 'Coordination'), 'Inactive');
});

test('a second manual acceptance edit invalidates review even with unchanged ownership', () => {
  const g = group();
  const current = { ...changes(g, {}, '1'), 'Acceptance criteria': 'first' };
  Object.assign(current, changes(g, current, '1'));
  Object.assign(current, { 'Reviewed revision': current.Revision, 'Maintainer review': 'Accepted', Verification: 'Passed' });
  current['Acceptance criteria'] = 'second';
  const patch = changes(g, current, '1');
  assert.notEqual(patch.Revision, current.Revision);
  assert.equal(patch['Maintainer review'], 'Pending');
  assert.equal(patch.Verification, 'Pending');
});

test('retirement retains the PR identity if a merge interrupts restoration', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  await reconcile(api, board, data(group()), config, options);
  let reads = 0;
  await reconcile(api, board, data(), config, { ...options, merged: async () => ++reads > 1 });
  assert.equal(valueOf(item, 'Status'), 'In progress');
  assert.equal(valueOf(item, 'Active PRs'), 'DUMB#15');
  await reconcile(api, board, data(), config, { ...options, merged: async () => true });
  assert.equal(valueOf(item, 'Status'), 'In progress');
});

test('incomplete discussions preserve standalone cards and never synthesize missing claims', async () => {
  const { api, item, writes } = mock();
  const board = await setup(api, true, () => {});
  item.content = { id: 'pr', __typename: 'PullRequest', state: 'OPEN', repository: { nameWithOwner: 'I-am-PUID-0/DUMB' }, number: 15 };
  await reconcile(api, board, { issues: [], groups: assemble([], [pr], config) }, config, options);
  writes.length = 0;
  for (const user of [actor, { ...actor, id: 3, login: 'different' }]) {
    const tracking = { ...issue, incomplete: true, user };
    const groups = assemble([tracking], [pr], config);
    assert.deepEqual([...groups.keys()], ['DUMB#12']);
    await reconcile(api, board, { issues: [tracking], groups, snapshots: new Map([['pr', pr]]) }, config, options);
  }
  assert.equal(valueOf(item, 'Coordination'), 'Needs issue');
  assert.deepEqual(writes, []);
});

test('a claim outlasting its PR retains the handoff and guards a merge during restoration', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  await reconcile(api, board, data(group()), config, options);
  const claim = { ...issue, discussion: [{ user: actor, body: 'Claim: group' }] };
  await reconcile(api, board, { issues: [claim], groups: assemble([claim], [], config) }, config, options);
  assert.equal(valueOf(item, 'Active PRs'), 'None');
  assert.equal(valueOf(item, 'Handoff PRs'), 'DUMB#15');
  let reads = 0;
  await reconcile(api, board, data(), config, { ...options, merged: async () => ++reads === 3 });
  assert.equal(valueOf(item, 'Status'), 'In progress');
});

test('merged companions survive partial withdrawal; detached PRs are not merges', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = group();
  g.prs.push({ ...pr, repo: 'dmbdb', number: 27, node_id: 'second' });
  await reconcile(api, board, data(g), config, options);
  g.prs.shift();
  await reconcile(api, board, data(g), config, options);
  assert.equal(valueOf(item, 'Active PRs'), 'dmbdb#27');
  assert.equal(valueOf(item, 'Handoff PRs'), 'DUMB#15, dmbdb#27');
  const lookup = async path => ({ merged: path.endsWith('/15'), state: 'closed' });
  await reconcile(api, board, data(), config, { ...options, merged: (refs, id) => handoffState(refs, id, config, lookup) });
  assert.equal(valueOf(item, 'Status'), 'In progress');
  const open = body => handoffState('DUMB#15', 'DUMB#12', config, async () => ({ state: 'open', merged: false, body }));
  assert.equal(await open('Refs #33'), 'manual');
  assert.equal(await open('Refs #12'), 'unresolved');
});

test('an interrupted compensation can restore only the marked withdrawn status', async () => {
  for (const delivered of [true, false]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    await reconcile(api, board, data(group()), config, options);
    let reads = 0;
    const stopped = (q, args) => {
      if (args.input?.fieldId === 'status' && args.input.value.singleSelectOptionId === 'In progress') throw Error('lost response');
      return api(q, args);
    };
    await assert.rejects(reconcile(stopped, board, data(), config, { ...options, merged: async () => ++reads === 3 }), /Native issue updates failed/);
    assert.equal(valueOf(item, 'Status'), 'Todo');
    assert.equal(valueOf(item, 'Progress origin'), 'withdraw:In progress>Todo');
    const next = delivered ? { ...issue, labels: [{ name: 'Merged to dev' }] } : issue;
    await reconcile(api, board, { issues: [next], groups: new Map() }, config, { ...options, merged: async () => true });
    assert.equal(valueOf(item, 'Status'), delivered ? 'In review' : 'In progress');
    assert.equal(valueOf(item, 'Progress origin'), 'Manual');
  }
});

test('a changed no-edit destination cannot retire the old card', async () => {
  const { api, item, project, writes } = mock();
  const board = await setup(api, true, () => {});
  const g = group();
  await reconcile(api, board, data(g), config, options);
  const old = structuredClone(item);
  old.id = 'prior';
  old.content = { id: 'pr', __typename: 'PullRequest', state: 'OPEN', repository: { nameWithOwner: 'I-am-PUID-0/DUMB' }, number: 15 };
  project.items.nodes.push(old);
  writes.length = 0;
  const altered = async (q, args) => {
    if (q.startsWith('query Item')) {
      if (args.id === 'prior') return { node: old };
      const node = structuredClone(item);
      node.fieldValues.nodes.find(v => v.field.name === 'Contributor').text = 'other';
      return { node };
    }
    return api(q, args);
  };
  await reconcile(altered, board, { ...data(g), snapshots: new Map([['pr', pr]]) }, config, options);
  assert.deepEqual(writes, []);
});

test('only repository issue writers may change safe native states, never a project token', async () => {
  const env = { PROJECT_VOTES_TOKEN: 'project', DUMB_ISSUES_TOKEN: 'local' };
  let calls = [];
  const send = async (path, { token, method, body }) => {
    calls.push([path, token, method, body]);
    return { ...issue, state: 'open', status: { name: calls.length > 1 ? 'In progress' : 'Todo' } };
  };
  const writer = statusWriter(env, send);
  const companion = { ...issue, repo: 'dmbdb' };
  assert.equal(writer(companion), undefined);
  assert.equal(statusWriter({ PROJECT_VOTES_TOKEN: 'only' }, send)(issue), undefined);
  assert.throws(() => writer(pr), /Invalid/);
  assert.throws(() => writer({ ...issue, repo: 'outside' }), /Invalid/);
  assert.throws(() => writer({ ...issue, number: '../9' }), /Invalid/);
  await assert.rejects(writer(issue)('Todo', 'Done'), /Unsafe/);
  assert.equal(calls.length, 0);
  assert.equal(writer({ ...issue, repo: 'DUMB_docs' }), undefined);
  assert.equal(await writer(issue)('Todo', 'In progress'), true);
  assert.equal(calls.length, 3);
  assert.deepEqual(calls[1], ['repos/I-am-PUID-0/DUMB/issues/12', 'local', 'PATCH', { status: 'In progress' }]);
});

test('no writes to stale, closed, unrelated or delivered issues; recheck after a mutation', async () => {
  const initial = { ...issue, state: 'open', status: { name: 'Todo' } };
  const env = { DUMB_ISSUES_TOKEN: 'local' };
  for (const diff of [{ state: 'closed' }, { node_id: 'other' }, { pull_request: {} },
    { status: { name: 'Backlog' } }, { labels: [{ name: 'Merged to dev' }] },
    { labels: [{ name: 'manual status' }] }]) {
    const move = statusWriter(env, async (_, options) => {
      assert.equal(options.method, undefined);
      return { ...initial, ...diff };
    })(issue);
    assert.equal(await move('Todo', 'In progress'), false);
    assert.equal(await move('Todo', 'In review'), false);
  }
  const move = statusWriter(env, async (_, options) => options.method === 'PATCH' ?
    { ...initial, status: { name: 'In progress' } } : initial)(issue);
  assert.equal(await move('Todo', 'In progress'), false);
});

test('unavailable native writer or rejected move cannot hide active PRs or acknowledge progress', async () => {
  for (const writer of [() => undefined, () => async () => false, () => async () => true]) {
    const { api, item, writes } = mock();
    const board = await setup(api, true, () => {});
    const report = [];
    await reconcileBoard(api, board, data(group()), config, { ...options, writer, report: line => report.push(line) });
    assert.equal(valueOf(item, 'Active PRs'), 'DUMB#15');
    assert.equal(valueOf(item, 'Coordination'), 'Draft');
    assert.ok(valueOf(item, 'Revision'));
    assert.notEqual(valueOf(item, 'Progress origin'), 'Todo>In progress');
    assert.ok(!writes.some(w => w.fieldId === 'status'));
    assert.ok(report.some(line => /native status|card changed/.test(line)));
  }
});

test('a delayed project mirror must converge before progress ownership is recorded', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  let remaining;
  const delayed = async (q, args) => {
    if (q.startsWith('query Item') && remaining && --remaining === 0) {
      await api('mutation Update(', { input: { fieldId: 'status', value: { singleSelectOptionId: 'In progress' } } });
    }
    return api(q, args);
  };
  const writer = () => async () => { remaining = 3; return true; };
  await reconcileBoard(delayed, board, data(group()), config, { ...options, writer });
  assert.equal(valueOf(item, 'Progress origin'), 'Todo>In progress');
});

test('a writer exception keeps the active card and retry marker, without reporting upstream text', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const writer = () => async () => { throw Error('upstream message'); };
  const logs = [];
  await assert.rejects(reconcileBoard(api, board, data(group()), config,
    { ...options, writer, report: line => logs.push(line) }), /Native issue updates failed/);
  assert.doesNotMatch(logs.join(), /upstream message/);
  assert.equal(valueOf(item, 'Active PRs'), 'DUMB#15');
  assert.equal(valueOf(item, 'Progress origin'), 'pending:Todo>Todo>In progress');
});

test('companion moves require the local writer and an exact acknowledgement before automation owns progress', async () => {
  for (const valid of [false, true]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const ticket = { ...issue, repo: 'dmbdb', status: { name: 'Todo' }, updated_at: 'first' };
    const peer = { ...pr, repo: 'dmbdb', base: { sha: 'b' } };
    const source = { issues: [ticket], groups: assemble([ticket], [peer], config) };
    const out = [], inbox = [];
    const args = { ...options, writer: assert.fail, enqueue: order => out.push(order), receipts: async () => ({ rows: inbox }) };
    await reconcileBoard(api, board, source, config, { ...args, apply: false });
    assert.equal(out.length, 0);
    await reconcileBoard(api, board, source, config, args);
    assert.equal(out.length, 1);
    assert.equal(out[0].repo, 'dmbdb');
    assert.equal(out[0].after, 'In progress');
    assert.equal(valueOf(item, 'Progress origin'), out[0].origin);
    assert.equal(valueOf(item, 'Active PRs'), 'dmbdb#15');
    await api('mutation Update(', { input: { fieldId: 'status', value: { singleSelectOptionId: 'In progress' } } });
    ticket.status.name = 'In progress';
    ticket.updated_at = 'second';
    const reports = [];
    const receipts = receiptReader(async () => { throw Error('untrusted upstream text'); }, message => reports.push(message));
    await reconcileBoard(api, board, source, config, { ...args, receipts });
    assert.equal(valueOf(item, 'Progress origin'), out[0].origin);
    assert.equal(reports.length, 1);
    assert.doesNotMatch(reports[0], /upstream text/);
    inbox.push({ id: ticket.node_id, updated: valid ? 'second' : 'first', after: 'In progress', origin: out[0].origin });
    await reconcileBoard(api, board, source, config, args);
    assert.equal(valueOf(item, 'Progress origin'), valid ? 'Todo>In progress' : 'Manual');
    peer.draft = false;
    await reconcileBoard(api, board, source, config, args);
    assert.equal(out.length, valid ? 2 : 1);
    if (valid) assert.equal(out[1].after, 'In review');
  }
});

test('owner handback pins one manually corrected draft without changing native status', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = group();
  g.issue = { ...issue, updated_at: 'revision', status: { name: 'In progress' } };
  await api('mutation Update(', { input: { fieldId: 'status', value: { singleSelectOptionId: 'In progress' } } });
  await api('mutation Update(', { input: { fieldId: 'Progress origin', value: { text: 'Manual' } } });
  const run = resume => reconcileBoard(api, board, data(g), { ...config, resume }, { ...options, writer: assert.fail });
  for (const value of ['', 'DUMB#12@older', 'dmbdb#12@revision']) {
    await run(value);
    assert.equal(valueOf(item, 'Progress origin'), 'Manual');
  }
  await run('DUMB#12@revision');
  assert.equal(valueOf(item, 'Progress origin'), 'Todo>In progress');
});

test('a merge during withdrawal restores native eligibility even before a delayed board mirror', async () => {
  for (const mergedAt of [3, 4]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    await reconcile(api, board, data(group()), config, options);
    let checks = 0, native = 'In progress';
    const writer = () => async (before, target) => {
      assert.equal(native, before);
      native = target;
      return true; // Deliberately never update the project mirror.
    };
    await reconcileBoard(api, board, data(), config, { ...options, writer, merged: async () => ++checks >= mergedAt });
    assert.equal(native, 'In progress');
    assert.equal(valueOf(item, 'Active PRs'), 'DUMB#15');
  }
});

test('withdrawal of a claim-only companion can be acknowledged before a new claim', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const ticket = { ...issue, repo: 'dmbdb', status: { name: 'Todo' }, updated_at: 'second' };
  const origin = 'pending:Todo>In progress>Todo';
  const receipts = async () => ({ rows: [{ id: ticket.node_id, updated: 'second', after: 'Todo', origin }] });
  await api('mutation Update(', { input: { fieldId: 'Progress origin', value: { text: origin } } });
  const active = () => ({ issues: [ticket], groups: assemble([ticket], [], config) });
  const out = [];
  const args = { ...options, enqueue: proposal => out.push(proposal), receipts };
  ticket.discussion = [{ user: actor, body: 'Claim: first' }];
  await reconcileBoard(api, board, active(), config, args);
  assert.equal(out.length, 1);
  assert.equal(out[0].after, 'In progress');
  const lookup = async () => ({ state: 'open', merged: false, body: 'Refs #44' });
  assert.equal(await handoffState('dmbdb#15', 'dmbdb#12', config, lookup), 'manual');
});

test('a detached open PR cannot demote an issue and disable a queued delivery', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  await reconcile(api, board, data(group()), config, options);
  const get = async () => ({ state: 'open', merged: false, body: 'Refs #999' });
  await reconcileBoard(api, board, data(), config, { ...options, writer: assert.fail,
    merged: (refs, id) => handoffState(refs, id, config, get) });
  assert.equal(valueOf(item, 'Status'), 'In progress');
  assert.equal(valueOf(item, 'Progress origin'), 'Manual');
});

test('manual status suppresses proposals while preserving active work', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = group();
  g.issue = { ...issue, labels: [{ name: 'Manual Status' }] };
  await reconcileBoard(api, board, data(g), config, { ...options, writer: assert.fail, enqueue: assert.fail });
  assert.equal(valueOf(item, 'Progress origin'), undefined);
  assert.equal(valueOf(item, 'Active PRs'), 'DUMB#15');
});

// Only the status enum crosses the discussion-to-board boundary. Model
// GitHub field timestamps for the publication and decision lifecycle.
function requirementGroup(state, prs = [], decisionId = 4) {
  const maintainer = { type: 'User', id: 1, login: 'operator-fixture' };
  const when = n => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
  const message = (id, body, user = maintainer) => ({
    id, user, created_at: when(id), updated_at: when(id), body,
  });
  const discussion = [message(2, 'Claim: private-marker', actor),
    message(3, '## Maintainer requirements\n\n### Scope\nprivate-marker\n### Acceptance criteria\nSample')];
  if (state) discussion.push(message(decisionId, 'Requirements decision: ' + state + '\nBrief: 3' +
    (state === 'Approved for development' ? '\nClaims: 2' : '')));
  const ticket = { ...issue, user: maintainer, discussion };
  return assemble([ticket], prs, config).get('DUMB#12');
}

test('sync publishes a label without mirroring issue text or moving progress; preview is read-only', async () => {
  const { api, item, writes } = mock();
  const board = await setup(api, true, () => {});
  const g = requirementGroup();
  const reports = [], settings = { ...options, report: text => reports.push(text), writer: assert.fail };
  const sync = apply => reconcileBoard(api, board, data(g), config, { ...settings, apply });
  writes.length = 0;
  await sync(false);
  assert.equal(writes.length, 0);
  await sync(true);
  assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
  assert.equal(valueOf(item, 'Coordination'), 'Claimed');
  assert.ok(!writes.some(w => w.fieldId === 'status'));
  for (const marker of ['private-marker', 'operator-fixture', 'example', '## Maintainer']) {
    assert.ok(!JSON.stringify([writes, reports]).includes(marker));
  }
  writes.length = 0;
  await sync(true);
  assert.equal(writes.length, 0);
  const missing = structuredClone(board);
  delete missing.fields['Requirements status'];
  await reconcileBoard(api, missing, data(requirementGroup('Approved for development')), config, settings);
  assert.ok(!writes.some(w => w.fieldId === 'Requirements status'));
  await reconcileBoard(api, board, data(), config, settings);
  assert.equal(valueOf(item, 'Requirements status'), undefined);
});

test('preview never runs recovery writes on a settled card when validation fails', async () => {
  const { api, item, writes } = mock();
  const board = await setup(api, true, () => {});
  const g = requirementGroup(undefined, [{ ...pr, unavailable: true, files: [], ci: 'Unavailable' }]);
  await reconcile(api, board, data(g), config, options);
  assert.equal(valueOf(item, 'Coordination'), 'Recheck');
  assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
  writes.length = 0;
  await reconcileBoard(api, board, data(g), { ...config, validate: async () => false },
    { ...options, apply: false, writer: assert.fail, enqueue: assert.fail });
  assert.deepEqual(writes, []);
});

test('a blank badge after withdrawal cannot restore a checkpointed grant', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const approved = requirementGroup('Approved for development');
  await reconcile(api, board, data(approved), config, options);
  assert.equal(valueOf(item, 'Requirements source'), '4');
  await reconcile(api, board, data({ ...approved, issue: { ...approved.issue, incomplete: true } }), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
  item.fieldValues.nodes = item.fieldValues.nodes.filter(v => v.field.name !== 'Requirements status');
  await reconcile(api, board, data(approved), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
  await reconcile(api, board, data(requirementGroup('Approved for development', [], 7)), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
});

test('a withdrawn decision cannot resurrect a previously observed approval', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const approved = requirementGroup('Approved for development');
  await reconcile(api, board, data(approved), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
  await reconcile(api, board, data(requirementGroup('Changes requested', [], 5)), config, options);
  assert.equal(valueOf(item, 'Requirements source'), '5');
  const status = item.fieldValues.nodes.find(v => v.field.name === 'Requirements status');
  assert.equal(status.text, 'Changes requested');
  Object.assign(status, { name: status.text, updatedAt: '2026-01-01T00:00:09Z' });
  await reconcile(api, board, data(approved), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
  const next = item.fieldValues.nodes.find(v => v.field.name === 'Requirements status');
  Object.assign(next, { name: next.text, updatedAt: '2026-01-01T00:00:10Z' });
  const fresh = requirementGroup('Approved for development');
  const renewed = { ...fresh.issue.discussion.at(-1), id: 20,
    created_at: '2026-01-01T00:00:20Z', updated_at: '2026-01-01T00:00:20Z' };
  fresh.issue.discussion.push(renewed);
  const renewedGroup = assemble([fresh.issue], [], config).get('DUMB#12');
  await reconcile(api, board, data(renewedGroup), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
});

test('rollback records a hold even if the prior grant never finished checkpointing', async () => {
  for (const checkpoint of ['3', '7']) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const original = requirementGroup('Approved for development');
    await reconcile(api, board, data(original), config, options);
    const field = name => item.fieldValues.nodes.find(v => v.field.name === name);
    field('Requirements source').text = checkpoint;
    // Operator verifies hold 5 and withdraws the grant while writes are paused.
    field('Requirements status').text = 'Pending requirements';
    if (Number(checkpoint) < 5) field('Requirements source').text = '5';
    await reconcile(api, board, data(original), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
    assert.equal(valueOf(item, 'Requirements source'), checkpoint === '3' ? '5' : '7');
  }
});

test('a checkpointed owner hold covers a replacement that disappears entirely between reads', async () => {
  for (const edited of [false, true]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const original = requirementGroup('Approved for development');
    await reconcile(api, board, data(original), config, options);
    const hold = requirementGroup('Pending requirements', [], 5);
    await reconcile(api, board, data(hold), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
    assert.equal(valueOf(item, 'Requirements source'), '5');

    // Neither the replacement command nor even the hold remains visible.
    // The last confirmed hold, not the unseen event, protects the decision.
    const ticket = structuredClone(original.issue);
    const stamp = n => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
    if (edited) ticket.discussion.push({ id: 6, user: actor, body: 'Discussion only',
      created_at: stamp(6), updated_at: stamp(7) });
    await reconcile(api, board, { issues: [ticket], groups: assemble([ticket], [], config) }, config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
    assert.equal(valueOf(item, 'Requirements source'), '5');
    await reconcile(api, board, data(requirementGroup('Approved for development', [], 8)), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
  }
});

test('a confirmed hold survives a rejected or ambiguous checkpoint even if the hold disappears', async () => {
  for (const committed of [false, true]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const peer = { ...pr, draft: false, ci: 'success' };
    const approved = requirementGroup('Approved for development', [peer]);
    await reconcile(api, board, data(approved), config, options);
    item.fieldValues.nodes.push({ field: { name: 'Reviewed revision' }, text: valueOf(item, 'Revision') });
    for (const [name, text] of [['Verification', 'Passed'], ['Maintainer review', 'Accepted']]) {
      item.fieldValues.nodes.find(v => v.field.name === name).text = text;
    }
    await reconcile(api, board, data(approved), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Accepted');
    const hold = requirementGroup('Changes requested', [peer], 5);
    const failure = async (query, args) => {
      if (args.input?.fieldId === 'Requirements source') {
        if (committed) await api(query, args);
        throw Error('interrupted');
      }
      return api(query, args);
    };
    await reconcile(failure, board, data(hold), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Changes requested');
    assert.equal(valueOf(item, 'Requirements source'), committed ? '5' : '4');
    for (let n = 0; n < 2; n++) {
      await reconcile(api, board, data(approved), config, options);
      assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
    }
    await reconcile(api, board, data(requirementGroup('Approved for development', [peer], 6)), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
    assert.equal(valueOf(item, 'Verification'), 'Pending');
  }
});

test('a rejected withdrawal still checkpoints a validated hold without repeating the write', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const original = requirementGroup('Approved for development');
  await reconcile(api, board, data(original), config, options);
  let attempts = 0;
  const rejectBadge = (query, args) => {
    if (args.input?.fieldId === 'Requirements status') {
      attempts++;
      throw Error('rejected');
    }
    return api(query, args);
  };
  await reconcile(rejectBadge, board, data(requirementGroup('Changes requested', [], 5)), config, options);
  assert.equal(attempts, 1);
  assert.equal(valueOf(item, 'Requirements source'), '5');
  await reconcile(api, board, data(original), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
});

test('a new clearance never consumes its checkpoint if the badge is rejected', async () => {
  for (const field of ['Requirements status', 'Requirements source']) {
    for (const committed of [false, true]) {
      const { api, item } = mock();
      const board = await setup(api, true, () => {});
      await reconcile(api, board, data(requirementGroup()), config, options);
      const fresh = data(requirementGroup('Approved for development'));
      let attempts = 0;
      const failed = async (query, args) => {
        if (args.input?.fieldId === field) {
          attempts++;
          if (committed) await api(query, args);
          throw Error('ambiguous receipt');
        }
        return api(query, args);
      };
      await reconcile(failed, board, fresh, config, options);
      assert.equal(attempts, 1);
      if (!committed) {
        assert.notEqual(valueOf(item, 'Requirements status'), 'Approved for development');
        assert.equal(valueOf(item, 'Requirements source'), '3');
      }
      await reconcile(api, board, fresh, config, options);
      assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
      assert.equal(valueOf(item, 'Requirements source'), '4');
    }
  }
});

test('an observed replacement edited into prose or deleted cannot restore the earlier clearance', async () => {
  for (const deleted of [false, true]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const ticket = structuredClone(requirementGroup('Approved for development').issue);
    const sync = () => reconcile(api, board, { issues: [ticket], groups: assemble([ticket], [], config) }, config, options);
    await sync();
    assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
    const stamp = '2026-01-01T00:00:05Z';
    ticket.discussion.push({ id: 5, body: 'Claim: replacement scope', user: actor, created_at: stamp, updated_at: stamp });
    await sync();
    assert.equal(valueOf(item, 'Requirements source'), '5');
    assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
    if (deleted) ticket.discussion.pop();
    else Object.assign(ticket.discussion.at(-1), { body: 'Discussion only', updated_at: '2026-01-01T00:00:06Z' });
    await sync();
    assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
    ticket.discussion.push(requirementGroup('Approved for development', [], 7).issue.discussion.at(-1));
    await sync();
    assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
  }
});

test('a missing checkpoint revokes clearance before a deferred native withdrawal', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = requirementGroup('Approved for development');
  await reconcile(api, board, data(g), config, options);
  delete board.fields['Requirements source'];
  item.fieldValues.nodes = item.fieldValues.nodes.filter(v => v.field.name !== 'Requirements source');
  item.fieldValues.nodes.push(
    { field: { name: 'Progress origin' }, text: 'withdraw:In progress>Todo' },
    { field: { name: 'Handoff PRs' }, text: 'DUMB#15' });
  await reconcileBoard(api, board, data(g), config, { ...options, writer: assert.fail, merged: async () => 'unresolved' });
  assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
  assert.equal(valueOf(item, 'Status'), 'Todo');
});

test('unchanged endorsements also require a successful source recheck', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = requirementGroup('Approved for development', [pr]);
  await reconcile(api, board, data(g), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
  await reconcile(api, board, data(g), { ...config, validate: async () => false }, { ...options, apply: false });
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
  await reconcile(api, board, data(g), { ...config, validate: async () => false }, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
});

test('a missing discussion or incomplete PR revokes positive display without touching progress', async () => {
  for (const incomplete of [true, false]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const g = requirementGroup('Approved for development', [pr]);
    await reconcile(api, board, data(g), config, options);
    assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
    if (incomplete) g.issue.incomplete = true;
    else g.prs = [{ ...pr, unavailable: true }];
    await reconcileBoard(api, board, data(g), { ...config, validate: async () => false },
      { ...options, writer: assert.fail });
    assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
    assert.equal(valueOf(item, 'Coordination'), incomplete ? 'Draft' : 'Recheck');
    assert.equal(valueOf(item, 'Status'), 'Todo');
  }
});

test('a delayed nonpositive board write does not suppress an unseen newer approval', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const first = requirementGroup('Approved for development');
  await reconcile(api, board, data(first), config, options);
  assert.equal(valueOf(item, 'Requirements source'), '4');
  first.issue.incomplete = true;
  await reconcile(api, board, data(first), config, options);
  assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
  const status = item.fieldValues.nodes.find(v => v.field.name === 'Requirements status');
  Object.assign(status, { name: status.text, updatedAt: '2026-01-01T00:00:11Z' });
  const newer = requirementGroup('Approved for development', [], 7);
  await reconcile(api, board, data(newer), config, options);
  assert.equal(valueOf(item, 'Requirements source'), '7');
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
});

test('rejected source checks withdraw acceptance without echoing the error or moving progress', async () => {
  for (const field of ['validate', 'validateDiscussion']) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const g = requirementGroup('Approved for development', [{ ...pr, draft: false, ci: 'success' }]);
    await reconcile(api, board, data(g), config, options);
    item.fieldValues.nodes.find(v => v.field.name === 'Requirements status').text = 'Accepted';
    g.prs[0].head = { sha: 'f'.repeat(40) };
    const messages = [];
    const rejected = async () => { throw Error('private-marker'); };
    await reconcileBoard(api, board, data(g), { ...config, [field]: rejected },
      { ...options, writer: assert.fail, report: message => messages.push(message) });
    assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
    assert.equal(valueOf(item, 'Status'), 'Todo');
    assert.ok(messages.some(m => m.includes('source changed')));
    assert.doesNotMatch(messages.join(), /private-marker/);
  }
});

test('an interrupted revision change cannot leave a stale Accepted badge', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const g = requirementGroup('Approved for development', [{ ...pr, draft: false, ci: 'success' }]);
  await reconcile(api, board, data(g), config, options);
  Object.assign(item.fieldValues.nodes.find(v => v.field.name === 'Requirements status'),
    { name: 'Accepted', text: 'Accepted', updatedAt: '2026-01-01T00:00:09Z' });
  g.prs[0].head = { sha: 'e'.repeat(40) };
  const interrupted = async (q, args) => {
    if (args.input?.fieldId === 'Revision') throw Error('simulated interruption');
    return api(q, args);
  };
  await assert.rejects(reconcile(interrupted, board, data(g), config, options), /simulated interruption/);
  assert.equal(valueOf(item, 'Requirements status'), 'Approved for development');
});

test('a changed discussion cannot publish an approval even if issue and PR timestamps match', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  const before = requirementGroup();
  await reconcile(api, board, data(before), config, options);
  const g = requirementGroup('Approved for development');
  const field = item.fieldValues.nodes.find(v => v.field.name === 'Requirements status');
  Object.assign(field, { name: field.text, updatedAt: '2026-01-01T00:00:03Z' });
  let checks = 0;
  for (const valid of [false, true]) {
    await reconcile(api, board, data(g), { ...config,
      // Reject the positive write, then verify both the badge and the
      // checkpoint against the same complete discussion on the next run.
      validate: async () => true, validateDiscussion: async () => { checks++; return valid; },
    }, options);
    assert.equal(checks, valid ? 3 : 1);
    assert.equal(valueOf(item, 'Requirements status'), valid ? 'Approved for development' : 'Requirements published');
  }
});

test('rejected final discussion check immediately withdraws stale acceptance on a new head', async () => {
  const { api, item, writes } = mock();
  const board = await setup(api, true, () => {});
  const g = requirementGroup('Approved for development', [{ ...pr, draft: false, ci: 'success' }]);
  await reconcile(api, board, data(g), config, options);
  Object.assign(item.fieldValues.nodes.find(v => v.field.name === 'Requirements status'),
    { name: 'Accepted', text: 'Accepted', updatedAt: '2026-01-01T00:00:09Z' });
  g.prs[0].head = { sha: 'e'.repeat(40) };
  let calls = 0;
  writes.length = 0;
  await reconcile(api, board, data(g), { ...config, validate: async () => true,
    validateDiscussion: async () => { calls++; return false; } }, options);
  assert.equal(calls, 1);
  assert.equal(valueOf(item, 'Requirements status'), 'Pending requirements');
  assert.deepEqual(writes.map(w => w.value.singleSelectOptionId), ['Pending requirements']);
});

test('an owner hold takes precedence over unresolved native withdrawal recovery', async () => {
  const { api, item } = mock();
  const board = await setup(api, true, () => {});
  await reconcile(api, board, data(requirementGroup('Approved for development')), config, options);
  item.fieldValues.nodes.push(
    { field: { name: 'Progress origin' }, text: 'withdraw:In progress>Todo' },
    { field: { name: 'Handoff PRs' }, text: 'DUMB#15' });
  let checks = 0;
  await reconcileBoard(api, board, data(requirementGroup('Changes requested')), config, {
    ...options, writer: assert.fail, merged: async () => { checks++; return 'unresolved'; },
  });
  assert.equal(checks, 1);
  assert.equal(valueOf(item, 'Requirements status'), 'Changes requested');
  assert.equal(valueOf(item, 'Progress origin'), 'withdraw:In progress>Todo');
  assert.equal(valueOf(item, 'Status'), 'Todo');
});

test('a late source failure revokes a positive badge without overwriting a concurrent edit', async () => {
  for (const race of [false, true]) {
    const { api, item } = mock();
    const board = await setup(api, true, () => {});
    const g = requirementGroup('Approved for development', [{ ...pr, draft: false, ci: 'success' }]);
    await reconcile(api, board, data(g), config, options);
    const set = (name, value) => {
      const old = item.fieldValues.nodes.find(v => v.field.name === name);
      if (old) old.text = value;
      else item.fieldValues.nodes.push({ field: { name }, text: value });
    };
    set('Reviewed revision', valueOf(item, 'Revision'));
    set('Verification', 'Passed');
    set('Maintainer review', 'Accepted');
    const status = item.fieldValues.nodes.find(v => v.field.name === 'Requirements status');
    status.name = status.text;
    let reads = 0;
    await reconcile(api, board, data(g), { ...config, validate: async () => {
      if (++reads === 1) return true;
      if (race) set('Requirements status', 'Changes requested');
      return false;
    } }, options);
    assert.equal(reads, 2);
    assert.equal(valueOf(item, 'Requirements status'), race ? 'Changes requested' : 'Pending requirements');
  }
});

// A failed register job would invalidate the entire annotation. Isolate
// unreadable cards, but keep native proposals when a failed write can be
// reconciled with the exact prior or intended state of the same card.
test('requirements failures preserve every companion proposal with a confirmed snapshot', async () => {
  const { publish } = await import('./coordination-status.mjs');
  for (const field of ['Requirements status', 'Requirements source']) {
    const failures = ['reject-write', 'lost-receipt', 'concurrent-edit', 'lost-confirmation'];
    if (field === 'Requirements source') failures.push('read', 'read-after-add');
    for (const failure of failures) {
      const committed = failure === 'lost-receipt';
      const readFailure = failure.startsWith('read');
      const defer = readFailure || failure === 'concurrent-edit' || failure === 'lost-confirmation';
      const issues = ['dmbdb', 'dmbdb', 'DUMB_docs'].map((repo, index) => ({
        ...issue, repo, number: index + 1, node_id: 'issue-' + index, status: { name: 'Todo' },
        updated_at: 'first', discussion: requirementGroup().issue.discussion,
      }));
      const cards = issues.map(() => mock());
      const [board] = await Promise.all(cards.map(card => setup(card.api, true, () => {})));
      for (const [index, card] of cards.entries()) {
        card.item.id = 'card-' + index;
        card.item.content.id = issues[index].node_id;
      }
      const target = cards[1];
      const out = [], reports = [];
      const args = { ...options, writer: assert.fail, enqueue: row => out.push(row), report: line => reports.push(line) };
      const source = { issues, groups: assemble(issues, [], config) };
      let attempts = 0, additions = 0, rejectedReads = 0;
      target.writes.length = 0;
      const interrupted = async (query, variables) => {
        if (query.startsWith('query Rows')) {
          const present = cards.filter(card => failure !== 'read-after-add' || card !== target);
          const items = { nodes: present.map(card => structuredClone(card.item)), pageInfo: { hasNextPage: false } };
          return { node: { items } };
        }
        if (query.startsWith('mutation Add')) {
          additions++;
          assert.equal(variables.input.contentId, target.item.content.id);
          return { addProjectV2ItemById: { item: { id: target.item.id } } };
        }
        const card = cards.find(c => c.item.id === (variables.id ?? variables.input?.itemId));
        if (card === target && attempts && query.startsWith('query Item') && failure === 'lost-confirmation') {
          rejectedReads++;
          throw Error('private-response-marker');
        }
        if (card === target && (readFailure ? query.startsWith('query Item') : variables.input?.fieldId === field)) {
          attempts++;
          if (committed) await card.api(query, variables);
          if (failure === 'concurrent-edit') {
            card.item.fieldValues.nodes.push({ field: { name: 'Component' }, text: 'Manual change' });
          }
          throw Error('private-response-marker');
        }
        return card.api(query, variables);
      };
      await reconcileBoard(interrupted, board, source, config, args);
      assert.equal(attempts, 1);
      assert.equal(additions, failure === 'read-after-add' ? 1 : 0);
      assert.equal(rejectedReads, failure === 'lost-confirmation' ? 1 : 0);
      if (readFailure) assert.deepEqual(target.writes, []);
      if (failure === 'concurrent-edit') assert.equal(valueOf(target.item, 'Component'), 'Manual change');
      const origin = defer ? undefined : 'pending:Todo>Todo>In progress';
      assert.equal(valueOf(target.item, 'Progress origin'), origin);
      assert.equal(valueOf(target.item, field) !== undefined, committed);
      assert.match(reports.join(), readFailure ? /card read unavailable/i : /requirements write unconfirmed/);
      assert.doesNotMatch(reports.join(), /private-response-marker|private-marker/);
      const notices = [];
      publish(out, line => notices.push(line));
      assert.equal(notices.length, 1);
      const batch = JSON.parse(Buffer.from(notices[0].split('coord-v1:')[1], 'base64url').toString());
      const expected = [['dmbdb', 1, 'In progress'], ['DUMB_docs', 3, 'In progress']];
      if (!defer) expected.splice(1, 0, ['dmbdb', 2, 'In progress']);
      assert.deepEqual(batch.map(row => [row.repo, row.number, row.after]), expected);
      assert.doesNotMatch(JSON.stringify(batch), /private-response-marker|private-marker/);

      // A fresh run must rediscover a successful write whose response was lost
      // and acknowledge the prior native move rather than proposing it again.
      if (!defer) {
        const order = batch.find(row => row.number === 2);
        assert.equal(order.origin, origin);
        await target.api('mutation Update(', { input: { fieldId: 'status', value: { singleSelectOptionId: order.after } } });
        issues[1].status.name = order.after;
        issues[1].updated_at = 'second';
        args.receipts = async () => ({ rows: [{ id: order.id, origin, updated: 'second', after: order.after }] });
      }
      target.writes.length = 0;
      out.length = 0;
      const retry = { issues: [issues[1]], groups: assemble([issues[1]], [], config) };
      await reconcileBoard(target.api, board, retry, config, args);
      assert.equal(target.writes.filter(w => w.fieldId === field).length, committed ? 0 : 1);
      assert.equal(valueOf(target.item, 'Requirements status'), 'Requirements published');
      assert.equal(valueOf(target.item, 'Requirements source'), '3');
      if (failure === 'concurrent-edit') assert.equal(valueOf(target.item, 'Component'), 'Manual change');
      assert.equal(valueOf(target.item, 'Progress origin'), defer ? 'pending:Todo>Todo>In progress' : 'Todo>In progress');
      assert.deepEqual(out.map(row => row.number), defer ? [2] : []);
    }
  }
});

test('a requirements mutation failure cannot consume a matching companion receipt without recording it', async () => {
  for (const field of ['Requirements source', 'Requirements status']) {
    const { api, item, writes } = mock();
    const board = await setup(api, true, () => {});
    const ticket = { ...issue, repo: 'dmbdb', status: { name: 'Todo' }, updated_at: 'first',
      discussion: requirementGroup().issue.discussion.slice(0, 1) };
    const source = () => ({ issues: [ticket], groups: assemble([ticket], [], config) });
    const out = [], reports = [];
    const args = { ...options, writer: assert.fail, enqueue: row => out.push(row), report: line => reports.push(line) };
    await reconcileBoard(api, board, source(), config, args);
    assert.equal(out.length, 1);
    const [order] = out;
    assert.equal(order.after, 'In progress');
    assert.equal(valueOf(item, 'Progress origin'), order.origin);
    await api('mutation Update(', { input: { fieldId: 'status', value: { singleSelectOptionId: order.after } } });
    ticket.status.name = order.after;
    ticket.updated_at = 'second';
    ticket.discussion = requirementGroup().issue.discussion;
    const receipt = { id: order.id, origin: order.origin, updated: 'second', after: order.after };
    const receipts = async () => ({ rows: [receipt] });
    let attempts = 0;
    const interrupted = (query, variables) => {
      if (variables.input?.fieldId === field) {
        attempts++;
        throw Error('private-response-marker');
      }
      return api(query, variables);
    };
    writes.length = 0;
    await reconcileBoard(interrupted, board, source(), config, { ...args, receipts });
    assert.equal(attempts, 1);
    assert.equal(out.length, 1);
    assert.equal(valueOf(item, 'Status'), 'In progress');
    assert.equal(valueOf(item, 'Progress origin'), 'Todo>In progress');
    assert.equal(writes.filter(w => w.fieldId === 'Progress origin').length, 1);
    assert.doesNotMatch(reports.join(), /private-response-marker|private-marker/);
    // Even once the receipt ages out, the saved origin remains authoritative.
    await reconcileBoard(api, board, source(), config, { ...args, receipts: async () => ({ rows: [] }) });
    assert.equal(valueOf(item, 'Progress origin'), 'Todo>In progress');
    assert.equal(valueOf(item, 'Requirements source'), '3');
    assert.equal(valueOf(item, 'Requirements status'), 'Requirements published');
    assert.equal(out.length, 1);
  }
});
