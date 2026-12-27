import test from 'node:test';
import assert from 'node:assert/strict';
import { reconcile, setup } from './coordination-board.mjs';

const column = 'Requirements status';
const labels = ['Pending requirements', 'Requirements published', 'Approved for development',
  'Changes requested', 'Accepted'];
const connection = (nodes = []) => ({ nodes, totalCount: nodes.length, pageInfo: { hasNextPage: false } });

function fixture() {
  const fields = [{ id: 'title', name: 'Title' }, { id: 'status', name: 'Status' }];
  const views = [];
  const writes = [];
  const reports = [];
  const columns = view => view.configuration.visibleFieldIds;
  const api = async (query, { input, login, number }) => {
    const op = query.split('(')[0];
    if (op === 'query Registry') {
      const metadata = { id: 'project', public: true, viewerCanUpdate: true,
        views: connection(views), fields: connection(fields) };
      return { user: { projectV2: structuredClone(metadata) } };
    }
    if (op === 'query Columns') {
      assert.match(query, /user\(login:\$login\)\{projectV2\(number:7\)\{/);
      assert.match(query, /view\(number:\$number\)\{/);
      assert.match(query, /configuration\s*\{visibleFields\(first:100\)/);
      assert.doesNotMatch(query, /node\(id:/);
      assert.equal(login, 'I-am-PUID-0');
      const view = views.find(v => v.number === number);
      const visibleFields = connection(columns(view).map(id => ({ id })));
      return { user: { projectV2: { id: 'project', public: true, viewerCanUpdate: true,
        view: structuredClone({ ...view, configuration: { visibleFields } }) } } };
    }
    writes.push(structuredClone(input));
    if (op === 'mutation Field') {
      const options = input.singleSelectOptions?.map((option, i) => ({ ...option, id: 'option-' + i }));
      fields.push({ name: input.name, id: input.name, dataType: input.dataType, options });
    } else if (op === 'mutation View') {
      const view = { ...input, id: input.name, number: views.length + 1, updatedAt: 'initial' };
      views.push(view);
      return { createProjectV2View: { projectV2View: view } };
    } else if (op === 'mutation Filter') {
      const view = views.find(v => v.id === input.viewId);
      Object.assign(view, { name: input.name ?? view.name, filter: input.filter });
      return { updateProjectV2View: { projectV2View: structuredClone(view) } };
    } else if (op === 'mutation Columns') {
      assert.deepEqual(Object.keys(input).sort(), ['configuration', 'viewId']);
      assert.deepEqual(Object.keys(input.configuration), ['visibleFieldIds']);
      const view = views.find(v => v.id === input.viewId);
      view.configuration = structuredClone(input.configuration);
      view.updatedAt = 'after';
    } else assert.fail('Unexpected operation');
  };
  const run = (provision = true, send = api) => setup(send, provision, line => reports.push(line));
  return { fields, views, reports, writes, api, run, columns };
}

test('new views include one requirements column and use the five decision labels', async () => {
  const { run, views, writes, reports, columns } = fixture();
  const { fields } = await run();
  assert.equal(fields[column].dataType, 'SINGLE_SELECT');
  assert.deepEqual(fields[column].options.map(o => o.name), labels);
  assert.deepEqual(views.map(v => v.name), ['Coordination', 'Review queue']);
  for (const view of views) {
    assert.ok(view.filter);
    assert.equal(columns(view).filter(id => id === column).length, 1);
    assert.equal(columns(view).indexOf(column), columns(view).indexOf('Coordination') + 1);
  }
  assert.ok(reports.every(v => !v.includes('https:') && !v.includes('@')));
  writes.length = 0;
  await run();
  assert.deepEqual(writes, []);
});

test('an interrupted view install resumes its filter once without duplicating the view', async () => {
  for (const lostReceipt of [false, true]) {
    const { api, run, views, writes } = fixture();
    await assert.rejects(run(true, async (query, args) => {
      if (query.startsWith('mutation Filter')) {
        if (lostReceipt) await api(query, args);
        throw Error('simulated interruption');
      }
      return api(query, args);
    }), /simulated interruption/);
    assert.equal(views.length, 1);
    const firstId = views[0].id;
    writes.length = 0;
    await run(false);
    assert.deepEqual(writes, []);
    await run();
    assert.deepEqual(views.map(v => v.name), ['Coordination', 'Review queue']);
    assert.equal(views[0].id, firstId);
    assert.equal(views[0].filter, 'is:open has:contributor -coordination:Inactive');
    assert.equal(writes.filter(w => w.viewId === firstId).length, lostReceipt ? 0 : 1);
    views[0].filter = '';
    writes.length = 0;
    await run();
    assert.equal(views[0].filter, '');
    assert.deepEqual(writes, []);
  }
});

test('a modified or ambiguous staging view cannot silently replace a manual view', async () => {
  for (const change of [
    views => { views[0].filter = 'is:closed'; },
    views => { views[0].configuration.visibleFieldIds.pop(); },
    views => { views.push({ ...views[0], id: 'custom', name: 'Coordination' }); },
  ]) {
    const { api, run, views, writes } = fixture();
    await assert.rejects(run(true, (query, args) => {
      if (query.startsWith('mutation Filter')) throw Error('simulated interruption');
      return api(query, args);
    }), /simulated interruption/);
    change(views);
    writes.length = 0;
    await assert.rejects(run(), /project view/);
    assert.deepEqual(writes, []);
  }
});

test('non-provisioning sync tolerates an unmigrated board; only setup adds the column', async () => {
  const { fields, views, run, writes, reports, columns } = fixture();
  await run();
  fields.splice(fields.findIndex(f => f.name === column), 1);
  views[0].filter = '';
  views[1].filter = 'is:open -is:draft';
  views[0].configuration.visibleFieldIds = ['title', 'custom', 'Coordination', 'status'];
  views[1].configuration.visibleFieldIds = ['title', 'status', 'custom'];
  const original = structuredClone(views);
  writes.length = 0;
  const pending = await run(false);
  assert.equal(pending.fields[column], undefined);
  assert.ok(reports.some(line => line.includes('Run owner setup')));
  assert.deepEqual(writes, []);
  assert.deepEqual(views, original);
  await run();
  assert.equal(writes.length, 3);
  assert.deepEqual(columns(views[0]), ['title', 'custom', 'Coordination', column, 'status']);
  assert.deepEqual(columns(views[1]), ['title', 'status', 'custom', column]);
  for (const [i, view] of views.entries()) {
    assert.equal(view.filter, original[i].filter);
    assert.equal(view.layout, original[i].layout);
  }
  columns(views[0]).splice(3, 1);
  columns(views[0]).push(column); // Owner reordered the column.
  writes.length = 0;
  await run();
  assert.deepEqual(writes, []);
});

test('a partial board or a field that was not persisted cannot produce a column update', async () => {
  for (const missing of ['fields', 'views']) {
    const { api, run, writes } = fixture();
    await assert.rejects(run(true, async (query, input) => {
      const result = await api(query, input);
      if (query.startsWith('query Registry')) result.user.projectV2[missing].pageInfo.hasNextPage = true;
      return result;
    }), /complete metadata/);
    assert.deepEqual(writes, []);
  }
  const { api, run, views } = fixture();
  await assert.rejects(run(true, (query, input) => {
    if (query.startsWith('mutation Field') && input.input.name === column) return {};
    return api(query, input);
  }), /Unconfirmed project fields/);
  assert.deepEqual(views, []);
});

test('ambiguous field or view metadata cannot redirect a view update', async () => {
  for (const change of [
    ({ fields }) => fields.push({ ...fields.find(f => f.name === column), id: 'other' }),
    ({ fields }) => fields.find(f => f.name === column).options.pop(),
    ({ fields }) => { fields.find(f => f.name === column).dataType = 'TEXT'; },
    ({ views }) => views.push({ ...views[0], id: 'other' }),
    ({ views }) => { views[0].layout = 'BOARD_LAYOUT'; },
  ]) {
    const f = fixture();
    await f.run();
    f.writes.length = 0;
    change(f);
    await assert.rejects(f.run(), /project (view|field)/);
    assert.deepEqual(f.writes, []);
  }
});

test('reject partial, duplicate, wrong-project and racing snapshots without guessing columns', async () => {
  for (const change of [
    node => { node.configuration.visibleFields.pageInfo.hasNextPage = true; },
    node => { node.configuration.visibleFields.totalCount++; },
    node => { node.configuration.visibleFields.nodes[0] = null; },
    node => { node.configuration.visibleFields.nodes[0].id = 'custom'; },
    node => { node.id = 'other'; },
    node => { node.number++; },
    node => { node.updatedAt = 'changed'; },
    (node, n) => { if (n === 2) node.configuration.visibleFields.nodes.reverse(); },
  ]) {
    const { run, api, views, writes } = fixture();
    await run();
    views[0].configuration.visibleFieldIds = ['title', 'custom'];
    writes.length = 0;
    let reads = 0;
    await assert.rejects(run(true, async (query, input) => {
      const result = await api(query, input);
      if (query.startsWith('query Columns')) change(result.user.projectV2.view, ++reads);
      return result;
    }), /project view|Project view/);
    assert.deepEqual(writes, []);
  }
});

test('preview checks both numbered views without writing; sync does not depend on view access', async () => {
  const { run, api, views, writes, columns } = fixture();
  await run();
  views[0].number = 8;
  views[1].number = 9;
  columns(views[0]).splice(columns(views[0]).indexOf(column), 1);
  writes.length = 0;
  const reports = [], requests = [];
  const inspect = (query, args) => {
    if (query.startsWith('query Columns')) requests.push(args.number);
    return api(query, args);
  };
  await setup(inspect, false, line => reports.push(line), true);
  assert.deepEqual(requests, [8, 9]);
  assert.ok(reports.includes('Coordination: Requirements status needs setup'));
  assert.ok(reports.includes('Review queue: Requirements status visible'));
  await run(false, inspect);
  assert.deepEqual(requests, [8, 9]);
  assert.deepEqual(writes, []);
});

test('preview reports missing and partially installed views without changing either', async () => {
  const { run, api, views, writes } = fixture();
  await run();
  const preview = async () => {
    const reports = [];
    await setup(api, false, line => reports.push(line), true);
    return reports;
  };
  writes.length = 0;
  const review = views.pop();
  let reports = await preview();
  assert.ok(reports.includes('Coordination: Requirements status visible'));
  assert.ok(reports.includes('Review queue: view missing; run owner setup'));
  views[0].name = 'DUMB setup pending: Coordination';
  reports = await preview();
  assert.ok(reports.includes('Coordination: setup incomplete; run owner setup'));
  assert.ok(reports.includes('Review queue: view missing; run owner setup'));
  views.push({ ...review, name: 'Coordination' });
  await assert.rejects(preview(), /Ambiguous managed project view/);
  assert.deepEqual(writes, []);
});

test('positioned fallback preserves a custom order and rejects an inconsistent public snapshot', async () => {
  const { run, api, views, writes, columns } = fixture();
  const { fields } = await run();
  const database = new Map(Object.values(fields).map((field, i) => [field.id, i + 1]));
  for (const view of views) {
    view.databaseId = view.number + 10;
    view.updatedAt = '2026-12-25T05:55:38Z';
  }
  const fallback = async (query, args) => {
    if (query.startsWith('query Columns')) throw Object.assign(Error('resolver unavailable'), { columnsUnavailable: true });
    if (query.startsWith('mutation Columns')) {
      await api(query, args);
      views[0].updatedAt = '2026-12-25T05:56:00Z';
      return;
    }
    if (!query.startsWith('query PositionedColumns')) return api(query, args);
    assert.match(query, /id databaseId name number layout/);
    assert.match(query, /ProjectV2FieldCommon\{id databaseId\}/);
    const view = views.find(v => v.number === args.number);
    const fields = connection(columns(view).map(id => ({ id, databaseId: database.get(id) })).reverse());
    return { user: { projectV2: { id: 'project', public: true, viewerCanUpdate: true,
      view: structuredClone({ ...view, fields }) } } };
  };
  let inconsistent = false;
  const page = async () => {
    const data = views.map(v => ({ ...v, id: v.databaseId, layout: 'table_layout',
      visibleFields: columns(v).map(id => database.get(id)) }));
    if (inconsistent) data[0].visibleFields.pop();
    return new Response('<script type="application/json" id="memex-relay-ids">{"memexProject":"project"}</script>' +
      '<script type="application/json" id="memex-views">' + JSON.stringify(data) + '</script>',
    { headers: { 'content-type': 'text/html' } });
  };
  views[0].configuration.visibleFieldIds = ['title', 'Risk', 'Coordination', 'Component', 'status'];
  writes.length = 0;
  await setup(fallback, true, () => {}, false, page);
  assert.equal(writes.length, 1);
  assert.deepEqual(columns(views[0]), ['title', 'Risk', 'Coordination', column, 'Component', 'status']);
  writes.length = 0;
  await setup(fallback, true, () => {}, false, page);
  assert.deepEqual(writes, []);
  inconsistent = true;
  await assert.rejects(setup(fallback, true, () => {}, false, page), /public project view order/);
  const reports = [];
  const preview = await setup(fallback, false, line => reports.push(line), true, page);
  assert.equal(preview.viewReadFailed, true);
  assert.ok(reports.includes('Coordination: column order unconfirmed; do not run setup'));
  assert.ok(reports.includes('Review queue: Requirements status visible'));
  let inspected = false;
  const readOnly = async query => {
    assert.match(query, /^query Rows/);
    inspected = true;
    return { node: { items: connection() } };
  };
  await assert.rejects(reconcile(readOnly, preview, { issues: [], groups: new Map() }, {},
    { apply: false, writer: assert.fail, enqueue: assert.fail }), /Preview could not verify all project views/);
  assert.equal(inspected, true);
  assert.deepEqual(writes, []);
});

test('a failed confirmation after a saved column change resumes without repeating that change', async () => {
  const { run, api, views, writes, columns } = fixture();
  await run();
  for (const view of views) columns(view).splice(columns(view).indexOf(column), 1);
  writes.length = 0;
  await assert.rejects(run(true, (query, args) => {
    if (query.startsWith('query Columns') && writes.length) throw Error('confirmation unavailable');
    return api(query, args);
  }), /confirmation unavailable/);
  assert.deepEqual(writes.map(w => w.viewId), [views[0].id]);
  await run();
  assert.deepEqual(writes.map(w => w.viewId), views.map(view => view.id));
  for (const view of views) assert.equal(columns(view).filter(id => id === column).length, 1);
});

test('reject an inaccessible or substituted parent project before modifying either view', async () => {
  const { run, api, views, writes } = fixture();
  await run();
  views[0].configuration.visibleFieldIds = ['title', 'custom'];
  writes.length = 0;
  for (const patch of [{ id: 'other' }, { public: false }, { viewerCanUpdate: false }, { view: null }]) {
    await assert.rejects(run(true, async (query, args) => {
      const result = await api(query, args);
      if (query.startsWith('query Columns')) Object.assign(result.user.projectV2, patch);
      return result;
    }), /project view/);
    assert.deepEqual(writes, []);
  }
});

test('a missing write receipt is checked against the actual ordered IDs without retry', async () => {
  const { run, api, views, writes } = fixture();
  await run();
  views[0].configuration.visibleFieldIds = ['title', 'custom'];
  writes.length = 0;
  await assert.rejects(run(true, async (query, input) => {
    const result = await api(query, input);
    if (query.startsWith('mutation Columns')) views[0].configuration.visibleFieldIds.reverse();
    return result;
  }), /Unconfirmed project column change/);
  assert.equal(writes.length, 1);
});
