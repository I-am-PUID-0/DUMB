import test from 'node:test';
import assert from 'node:assert/strict';
import { command, deliveryBoard } from './delivery-board.mjs';

const merged = 'Merged to dev';
const image = 'Available in dev image';
const owner = 'I-am-PUID-0';
const repository = owner + '/DUMB';
const initial = ['Backlog', 'In progress', 'In review', 'Waiting', 'Done'];
const complete = [...initial.slice(0, 3), merged, image, ...initial.slice(3)];
const option = name => ({ id: 'id:' + name, name, color: 'GRAY', description: 'keep ' + name });
const item = (number, labels, status = 'In review') => ({
  id: 'item:' + number, isArchived: false, project: { id: 'project' },
  fieldValueByName: { optionId: option(status).id },
  content: {
    id: 'issue:' + number, number, state: 'OPEN', repository: { nameWithOwner: repository },
    status: { name: 'In review' },
    labels: { nodes: labels.map(name => ({ name })), pageInfo: { hasNextPage: false } },
  },
});

function fixture({ names = complete, items = [], intercept } = {}) {
  const field = { id: 'status', options: names.map(option) };
  const mutations = [], lines = [];
  const graphql = async (query, variables) => {
    const operation = query.split('(')[0];
    const { input, id, after } = variables;
    const override = intercept?.(operation, variables, field);
    if (override) return override;
    switch (operation) {
      case 'query Board':
        assert.deepEqual(variables, { owner, number: 7 });
        return { user: { projectV2: { id: 'project', field: structuredClone(field), viewerCanUpdate: true } } };
      case 'mutation Configure':
        assert.equal(input.fieldId, 'status');
        mutations.push(input);
        field.options = input.singleSelectOptions.map(o => ({ id: option(o.name).id, ...o }));
        return { updateProjectV2Field: { projectV2Field: { id: 'status' } } };
      case 'query Items': {
        assert.equal(id, 'project');
        const index = Number(after);
        const pageInfo = { hasNextPage: index + 1 < items.length, endCursor: String(index + 1) };
        return { node: { items: { nodes: structuredClone(items.slice(index, index + 1)), pageInfo } } };
      }
      case 'query Current':
        return { node: items.find(row => row.id === id) };
      case 'mutation Move': {
        mutations.push(input);
        const row = items.find(i => i.id === input.itemId);
        row.fieldValueByName.optionId = input.value.singleSelectOptionId;
        return { updateProjectV2ItemFieldValue: { projectV2Item: row } };
      }
      default: assert.fail(operation);
    }
  };
  const run = flags => deliveryBoard(graphql, { ...flags, report: line => lines.push(line) });
  return { run, mutations, lines, field };
}

test('provision only missing stages without replacing option IDs, order, descriptions or assignments', async () => {
  for (const names of [initial, complete.filter(n => n !== merged), complete.filter(n => n !== image)]) {
    const { run, mutations, field } = fixture({ names, items: [item(1, [image])] });
    await run({ setup: true });
    assert.deepEqual(mutations, []);
    await run({ setup: true, apply: true });
    await run({ setup: true, apply: true });
    assert.equal(mutations.length, 1);
    assert.deepEqual(field.options.map(o => o.name), complete);
    assert.deepEqual(mutations[0].singleSelectOptions.filter(o => o.id), names.map(option));
  }
});

test('refuse unknown schema or option order, concurrency, and failed verification', async () => {
  for (const names of [[], [...initial, merged], [...initial, 'done'], ['Done', 'In review']]) {
    const { run, mutations } = fixture({ names });
    await assert.rejects(run({ setup: true, apply: true }));
    assert.deepEqual(mutations, []);
  }
  for (const changeOn of [2, 3]) {
    let reads = 0;
    const { run, mutations } = fixture({ names: initial, intercept(op, _, field) {
      if (op === 'query Board' && ++reads === changeOn) field.options[0].id = 'changed';
    } });
    await assert.rejects(run({ setup: true, apply: true }), /changed|not confirmed/);
    assert.equal(mutations.length, changeOn === 2 ? 0 : 1);
  }
  await assert.rejects(fixture({ names: initial }).run({ apply: true }), /setup/);
});

test('preview and sync only eligible DUMB items, skip conflicts, and converge without repeated writes', async () => {
  const rows = Array.from({ length: 13 }, (_, i) => item(i + 1, [merged]));
  rows[0] = item(1, [merged], 'In progress');
  rows[1] = item(2, [image], merged);
  rows[2] = item(3, [merged], image);
  rows[3].isArchived = true;
  rows[4].content.state = 'CLOSED';
  rows[5].content.repository.nameWithOwner = owner + '/dmbdb';
  rows[6].content.status.name = 'In progress';
  rows[7] = item(8, [merged], 'Waiting');
  rows[8] = item(9, [merged, image]);
  rows[9].content = null;
  rows[10].content.labels.pageInfo.hasNextPage = true;
  rows[11] = item(12, []);
  rows[12].content = {};
  const { run, lines, mutations } = fixture({ items: rows });
  await run();
  assert.deepEqual(mutations, []);
  assert.ok(lines.includes('Would update project items: 3'));
  assert.ok(lines.some(line => /conflicting labels on #9/.test(line)));
  await run({ apply: true });
  await run({ apply: true });
  assert.deepEqual(mutations, [merged, image, merged].map((stage, i) => ({
    projectId: 'project', fieldId: 'status', itemId: 'item:' + (i + 1),
    value: { singleSelectOptionId: option(stage).id },
  })));
});

test('a manual move or label change before writing wins; incomplete reads never drain queued changes', async () => {
  for (const fresh of [item(1, [merged], 'In progress'), item(1, [image]), null]) {
    const { run, mutations } = fixture({ items: [item(1, [merged])], intercept(op) {
      if (op === 'query Current') return { node: fresh };
    } });
    await run({ apply: true });
    assert.deepEqual(mutations, []);
  }
  const { run, mutations } = fixture({ items: [item(1, [image]), item(2, [merged])], intercept(op, { after }) {
    if (op === 'query Items' && after) throw Error('incomplete');
  } });
  await assert.rejects(run({ apply: true }), /incomplete/);
  assert.deepEqual(mutations, []);
});

test('writes require explicit apply on trusted dev events, with owner-only manual dispatch', () => {
  const env = { GITHUB_REPOSITORY: repository, GITHUB_REF: 'refs/heads/dev',
    GITHUB_EVENT_NAME: 'workflow_dispatch', GITHUB_ACTOR: owner };
  assert.deepEqual(command([], {}), { apply: false, setup: false });
  assert.deepEqual(command(['--setup'], {}), { apply: false, setup: true });
  for (const event of ['push', 'schedule', 'workflow_dispatch']) {
    assert.deepEqual(command(['--setup', '--apply'], { ...env, GITHUB_EVENT_NAME: event }),
      { apply: true, setup: true });
  }
  for (const override of [{ GITHUB_ACTOR: 'other' }, { GITHUB_TRIGGERING_ACTOR: 'other' },
    { GITHUB_EVENT_NAME: 'pull_request' }, { GITHUB_REF: 'refs/heads/master' }, { GITHUB_REPOSITORY: 'other' }]) {
    assert.throws(() => command(['--apply'], { ...env, ...override }), /Untrusted/);
  }
  assert.throws(() => command(['--update'], env));
});

test('retire only the exact old publication hint, even on an already provisioned board', async () => {
  const { run, mutations, field } = fixture();
  const review = field.options.find(o => o.name === 'In review');
  review.description = 'Ready for review. The Pushed to Dev Branch label indicates an available development image.';
  await run({ setup: true, apply: true });
  await run({ setup: true, apply: true });
  assert.equal(mutations.length, 1);
  const updated = field.options.find(o => o.id === review.id);
  assert.match(updated.description, /pull request/);
  updated.description = 'Custom review policy';
  await run({ setup: true, apply: true });
  assert.equal(mutations.length, 1);
});

test('legacy or overlapping old and new publication labels count as one available stage', async () => {
  const old = 'Pushed to Dev Branch';
  const { run, mutations } = fixture({ items: [item(1, [old]), item(2, [image, old]), item(3, [merged, old])] });
  await run({ apply: true });
  assert.deepEqual(mutations.map(m => m.itemId), ['item:1', 'item:2']);
  assert.ok(mutations.every(m => m.value.singleSelectOptionId === option(image).id));
});
