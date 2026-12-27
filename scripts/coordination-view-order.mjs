// Project field position is not the column order configured for a particular
// table. The public view may supply a permutation, never a new field or write
// target. Resolve every ID against the authenticated visible-field connection.
import { owner } from './coordination.mjs';

const valid = id => Number.isSafeInteger(id) && id > 0;
const limit = 4 * 1024 * 1024;

function payload(html, key) {
  const tag = '<script type="application/json" id="' + key + '">';
  const start = html.indexOf(tag);
  const end = html.indexOf('</script>', start + tag.length);
  if (start < 0 || start !== html.lastIndexOf(tag) || end < 0) throw Error();
  return JSON.parse(html.slice(start + tag.length, end));
}

export async function publicViewOrder(projectId, node, fetcher = fetch) {
  let phase = 'authenticated field identities';
  try {
    const { number, databaseId, fields } = node;
    if (!projectId || !valid(number) || !valid(databaseId) || !node.id ||
        node.layout !== 'TABLE_LAYOUT' || !Number.isFinite(Date.parse(node.updatedAt)) ||
        fields.pageInfo.hasNextPage !== false || !fields.nodes.length ||
        fields.nodes.length !== fields.totalCount) throw Error();
    const byId = new Map();
    for (const field of fields.nodes) {
      if (!valid(field.databaseId) || typeof field.id !== 'string' || !field.id) throw Error();
      byId.set(field.databaseId, field.id);
    }
    if (byId.size !== fields.totalCount || new Set(byId.values()).size !== byId.size) throw Error();

    // No API token, cookies or redirects. Do not execute the page, scrape
    // issue rows, or forward any response contents to the workflow log.
    phase = 'public view fetch';
    const response = await fetcher('https://github.com/users/' + owner + '/projects/7/views/' + number, {
      credentials: 'omit', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(15000),
    });
    if (!response.ok || response.redirected || !/^text\/html(?:;|$)/i.test(response.headers.get('content-type'))) throw Error();
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > limit) throw Error();
      chunks.push(chunk);
    }
    phase = 'public view metadata';
    const html = Buffer.concat(chunks).toString('utf8');
    if (payload(html, 'memex-relay-ids').memexProject !== projectId) throw Error();
    const matches = payload(html, 'memex-views').filter(v => v.number === number || v.id === databaseId);
    phase = 'view identity and timestamp';
    const [view] = matches;
    if (matches.length !== 1 || view.id !== databaseId || view.number !== number ||
        view.name !== node.name || view.layout !== 'table_layout' ||
        (view.filter ?? '') !== (node.filter ?? '') || view.updatedAt !== node.updatedAt) throw Error();
    phase = 'visible field membership';
    const order = view.visibleFields;
    if (!Array.isArray(order) || order.length !== byId.size || new Set(order).size !== byId.size ||
        !order.every(id => byId.has(id))) throw Error();
    return order.map(id => byId.get(id));
  } catch {
    const error = Error('Cannot confirm public project view order: ' + phase);
    error.viewPhase = phase;
    throw error;
  }
}
