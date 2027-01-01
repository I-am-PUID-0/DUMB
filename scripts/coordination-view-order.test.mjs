import assert from 'node:assert/strict';
import test from 'node:test';
import { publicViewOrder } from './coordination-view-order.mjs';

const stamp = '2026-12-24T15:00:00Z';
const marker = 'private-fixture-marker';
const headers = { 'content-type': 'text/html; charset=utf-8' };
const html = body => new Response(body, { headers });
const script = (id, value) => '<script type="application/json" id="' + id + '">' +
  JSON.stringify(value) + '</script>';

function fixture() {
  // The query's membership order is deliberately not the displayed order.
  const nodes = [{ id: 'field-b', databaseId: 12, name: 'Second' },
    { id: 'field-a', databaseId: 14, name: 'First' }];
  const node = { id: 'view-node', databaseId: 88, number: 8, updatedAt: stamp, name: 'Coordination',
    layout: 'TABLE_LAYOUT', filter: 'is:open', fields: { nodes, totalCount: 2, pageInfo: { hasNextPage: false } } };
  const view = { id: 88, number: 8, name: node.name, updatedAt: stamp, layout: 'table_layout',
    filter: node.filter, visibleFields: [14, 12] };
  const relay = script('memex-relay-ids', { memexProject: 'project' });
  const views = rows => script('memex-views', rows);
  const page = () => relay + views([view]);
  return { node, view, relay, views, page };
}

test('public HTML supplies order only, with no token, cookie or forwarded identity', async () => {
  const { node, view, relay, views } = fixture();
  const copy = structuredClone(node);
  const requests = [];
  const other = { ...view, id: 89, number: 9, name: 'Review queue', visibleFields: [12, 14] };
  const order = await publicViewOrder('project', node, async (input, init) => {
    requests.push(new Request(input, init));
    return html('<!doctype html><html>' + relay + views([other, view]) + '</html>');
  });
  assert.deepEqual(order, ['field-a', 'field-b']);
  assert.deepEqual(node, copy);
  assert.equal(requests.length, 1);
  const [request] = requests;
  const url = new URL(request.url);
  assert.equal(url.origin, 'https://github.com');
  assert.equal(url.username + url.password, '');
  assert.match(url.pathname, /^\/users\/[^/]+\/projects\/7\/views\/8$/);
  assert.equal(url.search + url.hash, '');
  assert.equal(request.credentials, 'omit');
  assert.equal(request.cache, 'no-store');
  assert.equal(request.method, 'GET');
  assert.equal(request.redirect, 'error');
  for (const header of ['authorization', 'cookie', 'proxy-authorization']) assert.equal(request.headers.has(header), false);
});

test('wrong project, changed view metadata or ambiguous view identity cannot supply an order', async () => {
  const { node, view, relay, views, page } = fixture();
  await assert.rejects(publicViewOrder('another-project', node, async () => html(page())));
  for (const rows of [
    [], [null], [view, view], [view, { ...view, number: 9 }], [view, { ...view, id: 89 }],
    [{ ...view, id: 89 }], [{ ...view, number: 9 }], [{ ...view, name: 'Renamed' }],
    [{ ...view, layout: 'board_layout' }], [{ ...view, filter: 'is:closed' }],
    [{ ...view, updatedAt: '2026-12-24T15:00:01Z' }],
  ]) {
    await assert.rejects(publicViewOrder('project', node, async () => html(relay + views(rows))));
  }
});

test('missing, additional, duplicate or unrecognized public columns fail closed', async () => {
  for (const ids of [null, [], [14], [14, 12, 16], [14, 14], [14, 16], [14, '12']]) {
    const { node, view, page } = fixture();
    view.visibleFields = ids;
    await assert.rejects(publicViewOrder('project', node, async () => html(page())));
  }
});

test('an incomplete or ambiguous authenticated membership cannot be reconstructed from HTML', async () => {
  for (const change of [
    fields => { fields.totalCount++; },
    fields => { fields.pageInfo.hasNextPage = true; },
    fields => { fields.nodes[0] = null; },
    fields => { fields.nodes[0].databaseId = 14; },
    fields => { fields.nodes[0].id = 'field-a'; },
    fields => { fields.nodes[0].id = ''; },
  ]) {
    const { node, page } = fixture();
    change(node.fields);
    await assert.rejects(publicViewOrder('project', node, async () => html(page())));
  }
});

test('reject missing, malformed and duplicate JSON scripts without disclosing page or transport data', async t => {
  const { node, view, relay, views, page } = fixture();
  const logs = ['log', 'info', 'warn', 'error', 'debug'].map(key => t.mock.method(console, key, () => {}));
  const malformed = id => '<script type="application/json" id="' + id + '">' + marker + '</script>';
  const badPages = [
    '', relay, views([view]), relay + page(), page() + views([view]), page().slice(0, -1),
    script('memex-relay-ids', {}) + views([view]),
    malformed('memex-relay-ids') + views([view]), relay + malformed('memex-views'),
    relay + views({ [marker]: view }), relay + views([{ ...view, name: marker }]),
  ];
  const fetchers = badPages.map(body => async () => html(body));
  fetchers.push(async () => { throw Error(marker); });
  for (const fetcher of fetchers) {
    await assert.rejects(publicViewOrder('project', node, fetcher), err => {
      assert.ok(!String(err).includes(marker) && !String(err.cause).includes(marker));
      return true;
    });
  }
  for (const log of logs) assert.equal(log.mock.callCount(), 0);
});

test('an oversized page, redirect, error response or non-HTML document cannot be trusted even with valid scripts', async () => {
  const { node, page } = fixture();
  const redirected = html(page());
  Object.defineProperty(redirected, 'redirected', { value: true });
  for (const response of [
    html(' '.repeat(4 * 1024 * 1024) + page()),
    new Response(page(), { status: 302, headers }),
    new Response(page(), { status: 403, headers }),
    new Response(page(), { status: 503, headers }),
    new Response(page(), { headers: { 'content-type': 'text/plain' } }), redirected,
  ]) {
    await assert.rejects(publicViewOrder('project', node, async () => response));
  }
});
