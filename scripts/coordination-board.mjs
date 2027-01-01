// Trusted owner-side reconciliation. Read metadata; never load or run a proposed revision.
import { isDeepStrictEqual } from 'node:util';
import { createHash } from 'node:crypto';
import { appendFileSync } from 'node:fs';
import { request } from './community.mjs';
import { proposal, publish, readBatch } from './coordination-status.mjs';
import { bases, owner, configuration, discover, discussionUnchanged, record, progress, references } from './coordination.mjs';
import { requirementsOptions, requirementsStatus } from './coordination-requirements.mjs';
import { publicViewOrder } from './coordination-view-order.mjs';

const requirementsField = 'Requirements status';
const sourceField = 'Requirements source'; // public comment number, never the account ID
const selections = {
  [requirementsField]: requirementsOptions,
  Coordination: ['Planning', 'Claimed', 'Draft', 'Review', 'Overlap', 'Needs issue', 'Recheck', 'Inactive'],
  Risk: ['Low', 'Medium', 'High', 'Critical'],
  Verification: ['Pending', 'Partial', 'Passed', 'Failed'],
  'Maintainer review': ['Pending', 'Changes requested', 'Accepted'],
};
const textFields = [sourceField, 'Contributor', 'Component', 'Work scope', 'Affected repositories',
  'Acceptance criteria', 'Dependencies', 'Active PRs', 'Revision', 'Potential overlap',
  'Hosted CI', 'Progress origin', 'Scope fingerprint', 'Reviewed revision', 'Handoff PRs'];
const views = [
  ['Coordination', 'is:open has:contributor -coordination:Inactive',
    ['Title', 'Contributor', 'Component', 'Work scope', 'Coordination', requirementsField, 'Status', 'Risk',
      'Affected repositories', 'Active PRs', 'Potential overlap', 'Dependencies', 'Acceptance criteria']],
  ['Review queue', 'is:open has:contributor -coordination:Inactive,Planning,Claimed',
    ['Title', 'Contributor', 'Risk', 'Verification', 'Maintainer review', 'Hosted CI',
      'Coordination', requirementsField, 'Active PRs', 'Revision', 'Reviewed revision', 'Acceptance criteria', 'Potential overlap']],
];
const colors = { 'Requirements published': 'BLUE', 'Approved for development': 'GREEN',
  Low: 'GREEN', Medium: 'YELLOW', High: 'ORANGE', Critical: 'RED',
  Failed: 'RED', Passed: 'GREEN', Accepted: 'GREEN', Overlap: 'ORANGE', 'Changes requested': 'RED' };
const metadata = `query Registry($login:String!){
  user(login:$login){projectV2(number:7){
    id viewerCanUpdate public
    fields(first:100){pageInfo{hasNextPage} nodes{
      ...on ProjectV2FieldCommon{id name dataType}
      ...on ProjectV2SingleSelectField{options{id name}}
    }}
    views(first:100){pageInfo{hasNextPage} nodes{id name filter number layout updatedAt}}
  }}
}`;
const createField = `mutation Field($input:CreateProjectV2FieldInput!){
  createProjectV2Field(input:$input){projectV2Field{...on ProjectV2FieldCommon{id}}}
}`;
const createView = `mutation View($input:CreateProjectV2ViewInput!){
  createProjectV2View(input:$input){projectV2View{id name number}}
}`;
const filterView = `mutation Filter($input:UpdateProjectV2ViewInput!){
  updateProjectV2View(input:$input){projectV2View{id name number filter}}
}`;
// Resolve the view via the same owner and project as Registry. Resolving a
// ProjectV2View as a global node can fail even when the project is editable.
const viewColumns = `query Columns($login:String!,$number:Int!){
  user(login:$login){projectV2(number:7){
    id public viewerCanUpdate
    view(number:$number){
      id name number layout updatedAt filter
      configuration{visibleFields(first:100){
        totalCount pageInfo{hasNextPage} nodes{...on ProjectV2FieldCommon{id}}
      }}
    }
  }}
}`;
// When the configuration resolver is unavailable, verify membership here
// and use the independently checked public view only for display order.
const positionedColumns = `query PositionedColumns($login:String!,$number:Int!){
  user(login:$login){projectV2(number:7){
    id public viewerCanUpdate
    view(number:$number){
      id databaseId name number layout updatedAt filter
      fields(first:100,orderBy:{field:POSITION,direction:ASC}){
        totalCount pageInfo{hasNextPage} nodes{...on ProjectV2FieldCommon{id databaseId}}
      }
    }
  }}
}`;
const updateColumns = `mutation Columns($input:UpdateProjectV2ViewInput!){
  updateProjectV2View(input:$input){projectV2View{id}}
}`;
const rowData = `id isArchived updatedAt
  content{__typename ...on Issue{id number state repository{nameWithOwner}}
    ...on PullRequest{id number state repository{nameWithOwner}}}
  fieldValues(first:60){pageInfo{hasNextPage} nodes{
    ...on ProjectV2ItemFieldTextValue{text updatedAt field{...on ProjectV2FieldCommon{name}}}
    ...on ProjectV2ItemFieldSingleSelectValue{name updatedAt field{...on ProjectV2FieldCommon{name}}}
  }}`;
const pageQuery = `query Rows($project:ID!,$after:String){
  node(id:$project){...on ProjectV2{items(first:30,after:$after,archivedStates:[NOT_ARCHIVED,ARCHIVED],query:"is:open"){
    nodes{${rowData}} pageInfo{hasNextPage endCursor}
  }}}
}`;
const readItem = `query Item($id:ID!){node(id:$id){...on ProjectV2Item{project{id} ${rowData}}}}`;
const add = `mutation Add($input:AddProjectV2ItemByIdInput!){
  addProjectV2ItemById(input:$input){item{id}}
}`;
const change = `mutation Update($input:UpdateProjectV2ItemFieldValueInput!){
  updateProjectV2ItemFieldValue(input:$input){projectV2Item{id}}
}`;
const clear = `mutation Clear($input:ClearProjectV2ItemFieldValueInput!){
  clearProjectV2ItemFieldValue(input:$input){projectV2Item{id}}
}`;

async function readColumns(api, project, view, fetcher) {
  if (!Number.isSafeInteger(view.number) || view.number <= 0) throw Error('Invalid project view number');
  const args = { login: owner, number: view.number };
  let data, positioned = false;
  try {
    data = await api(viewColumns, args);
  } catch (error) {
    if (!error?.columnsUnavailable) throw error;
    positioned = true;
    data = await api(positionedColumns, args);
  }
  const parent = data?.user?.projectV2;
  const node = parent?.view;
  const page = positioned ? node?.fields : node?.configuration?.visibleFields;
  const ids = page?.nodes?.map(field => field?.id);
  if (!node || parent.id !== project || !parent.public || !parent.viewerCanUpdate || node.id !== view.id ||
      node.name !== view.name || node.number !== view.number || node.filter !== view.filter ||
      node.layout !== 'TABLE_LAYOUT' || node.layout !== view.layout ||
      !node.updatedAt || page?.pageInfo?.hasNextPage !== false || !ids?.length ||
      page.totalCount !== ids.length || new Set(ids).size !== ids.length ||
      ids.some(id => typeof id !== 'string' || !id)) {
    throw Error('Incomplete or changed project view; check columns before retrying setup');
  }
  const ordered = positioned ? await publicViewOrder(project, node, fetcher) : ids;
  return { ids: ordered, updatedAt: node.updatedAt, positioned };
}

// GitHub replaces the entire column list; never reconstruct a live view from defaults.
async function addRequirementsColumn(api, project, view, fields, fetcher) {
  const read = () => readColumns(api, project, view, fetcher);
  const before = await read();
  const id = fields[requirementsField].id;
  if (before.ids.includes(id)) return;
  const visibleFieldIds = [...before.ids];
  const anchor = visibleFieldIds.indexOf(fields.Coordination.id);
  visibleFieldIds.splice(anchor < 0 ? visibleFieldIds.length : anchor + 1, 0, id);
  // View writes have no compare-and-set. Recheck the snapshot; do not retry
  // a conflicting write and never send a filter, layout, sort or grouping.
  if (before.updatedAt !== view.updatedAt || !isDeepStrictEqual(await read(), before)) {
    throw Error('Project view changed; refresh before retrying setup');
  }
  await api(updateColumns, { input: { viewId: view.id, configuration: { visibleFieldIds } } });
  if (!isDeepStrictEqual((await read()).ids, visibleFieldIds)) {
    throw Error('Unconfirmed project column change; inspect the view before retrying setup');
  }
}

export async function setup(api, provision, report, inspectViews = false, fetcher = fetch) {
  let viewReadFailed = false;
  const read = async () => {
    const data = await api(metadata, { login: owner });
    const board = data.user?.projectV2;
    if (!board?.id || !board.public || !board.viewerCanUpdate ||
        board.fields?.pageInfo?.hasNextPage !== false || board.views?.pageInfo?.hasNextPage !== false ||
        !Array.isArray(board.fields.nodes) || !Array.isArray(board.views.nodes) ||
        board.fields.nodes.some(field => !field?.id) || board.views.nodes.some(view => !view?.id)) {
      throw Error('Expected editable public project 7 with complete metadata');
    }
    return board;
  };
  let board = await read();
  const lookup = name => {
    const matches = board.fields.nodes.filter(f => f.name === name);
    const field = matches[0];
    if (!field) return;
    const options = selections[name];
    if (matches.length > 1 || field.dataType !== (options ? 'SINGLE_SELECT' : 'TEXT') ||
        options?.some(value => field.options?.filter(o => o.name === value && o.id).length !== 1)) {
      throw Error('Unexpected project field definition: ' + name);
    }
    return field;
  };
  const names = [...textFields, ...Object.keys(selections)];
  for (const name of names.filter(name => !lookup(name))) {
    if (provision) {
      const dataType = selections[name] ? 'SINGLE_SELECT' : 'TEXT';
      const singleSelectOptions = selections[name]?.map(value => ({
        name: value, description: '', color: colors[value] || 'GRAY',
      }));
      await api(createField, { input: { projectId: board.id, name, dataType, singleSelectOptions } });
      report('Created ' + name);
    } else if (name === requirementsField || name === sourceField) {
      report('Run owner setup to enable Requirements status; continuing existing coordination');
    } else {
      throw Error('Run owner setup first: ' + name);
    }
  }
  if (provision) {
    const project = board.id;
    board = await read();
    if (board.id !== project || names.some(name => !lookup(name))) {
      throw Error('Unconfirmed project fields; inspect before retrying setup');
    }
  }
  const fields = Object.fromEntries(board.fields.nodes.filter(f => f.name).map(f => [f.name, f]));
  for (const [name, filter, visible] of views) {
    // Creation cannot set a filter. Use a reserved name until both final name
    // and filter can be set together. A blank filter on a final view is manual.
    const staging = 'DUMB setup pending: ' + name;
    const candidates = snapshot => snapshot.views.nodes.filter(v => v.name === name || v.name === staging);
    const matches = candidates(board);
    if ((provision || inspectViews) && matches.length > 1) throw Error('Ambiguous managed project view');
    let view = matches.find(v => v.name === name);
    if (!provision && inspectViews && !view) {
      report(name + (matches.length ? ': setup incomplete; run owner setup' : ': view missing; run owner setup'));
      continue;
    }
    if (view && provision) {
      await addRequirementsColumn(api, board.id, view, fields, fetcher);
    } else if (view && inspectViews) {
      // Preflight the actual ordered read, not just the top-level view list.
      try {
        const snapshot = await readColumns(api, board.id, view, fetcher);
        const present = snapshot.ids.includes(fields[requirementsField]?.id);
        report(name + ': Requirements status ' + (present ? 'visible' : 'needs setup'));
      } catch (error) {
        // Report the other view and the card dry run before failing preview.
        viewReadFailed = true;
        report(name + ': column order unconfirmed; do not run setup');
        if (error?.viewPhase) report(name + ': check ' + error.viewPhase);
      }
    } else if (provision) {
      const visibleFieldIds = visible.map(n => fields[n].id);
      let pending = matches[0];
      if (!pending) {
        const result = await api(createView, { input: { projectId: board.id, name: staging,
          layout: 'TABLE_LAYOUT', configuration: { visibleFieldIds } } });
        pending = result.createProjectV2View.projectV2View;
      }
      const snapshot = await read();
      const [latest, other] = candidates(snapshot);
      if (snapshot.id !== board.id || other || !latest || latest.id !== pending.id ||
          latest.name !== staging || latest.filter) throw Error('Unexpected pending project view');
      const columns = await readColumns(api, board.id, latest, fetcher);
      if (columns.updatedAt !== latest.updatedAt || !isDeepStrictEqual(columns.ids, visibleFieldIds)) {
        throw Error('Changed pending project view; check before retrying setup');
      }
      const result = await api(filterView, { input: { viewId: latest.id, name, filter } });
      view = result.updateProjectV2View?.projectV2View;
      if (view?.id !== latest.id || view.name !== name || view.filter !== filter) {
        throw Error('Unconfirmed project view installation; inspect before retrying setup');
      }
    }
    if (view) report(name + ': view ' + view.number);
  }
  return { project: board.id, fields, viewReadFailed };
}

function values(item) {
  if (item.fieldValues.pageInfo.hasNextPage) throw Error('Incomplete card');
  return Object.fromEntries(item.fieldValues.nodes.filter(v => v.field?.name).map(v => [v.field.name, v.text ?? v.name]));
}

async function existing(api, project) {
  const rows = new Map();
  let after = null;
  const cursors = new Set();
  do {
    const { node } = await api(pageQuery, { project, after });
    for (const item of node.items.nodes) {
      if (item.content?.id) rows.set(item.content.id, item);
    }
    const { hasNextPage, endCursor } = node.items.pageInfo;
    if (hasNextPage && (!endCursor || cursors.has(endCursor))) throw Error('Invalid project pagination');
    after = hasNextPage ? endCursor : null;
    cursors.add(after);
  } while (after);
  return rows;
}

const manual = ['Component', 'Work scope', 'Acceptance criteria', 'Dependencies'];
const digest = value => createHash('sha256').update(value || '').digest('hex').slice(0, 24);

// Record both expected values before a field update. After an interruption
// we recognize either value until the scope fields have all been written.
function scopeIntent(current, desired) {
  let saved;
  try { saved = JSON.parse(current['Scope fingerprint'] || '[]'); } catch { saved = null; }
  const intent = manual.map((name, index) => {
    const was = digest(current[name]), next = digest(desired[name]);
    const previous = saved?.[index];
    if (!Array.isArray(saved) || (saved.length === 0 ? current[name] :
        !Array.isArray(previous) || !previous.includes(was))) {
      delete desired[name];
      return null;
    }
    if (was === next) return [next];
    return [was, next];
  });
  return JSON.stringify(intent);
}

function progressPatch(group, current, maintainer) {
  let origin = current['Progress origin'] || '';
  const status = current.Status;
  const pending = /^pending:(Todo|Backlog|In progress)>(Todo|Backlog|In progress|In review)>(Todo|Backlog|In progress|In review)$/.exec(origin);
  if (pending) {
    const [, base, before, after] = pending;
    // If the final acknowledgement was lost we cannot tell an automated
    // change from a human moving to the same target. Keep human ownership.
    if (status !== before || status === after) return { 'Progress origin': 'Manual' };
    origin = status === base ? '' : base + '>' + status;
  }
  const withdrawal = /^withdraw:(In progress|In review)>(Todo|Backlog|In progress)$/.exec(origin);
  if (withdrawal && status === withdrawal[1]) origin = withdrawal[2] + '>' + status;
  const step = progress(group, origin, status, maintainer);
  if (step) return { Status: step.status, 'Progress origin': step.marker };
  if (origin.includes('>') && !origin.endsWith('>' + status)) return { 'Progress origin': 'Manual' };
  return pending ? { 'Progress origin': origin } : {};
}

export function changes(group, current, maintainer, stale = []) {
  const desired = record(group);
  const result = {};
  const intent = scopeIntent(current, desired);
  // Include the effective manual values, not merely the ownership bits.
  const criteria = manual.map(name => desired[name] ?? current[name] ?? '');
  desired.Revision = createHash('sha256').update(JSON.stringify([desired.Revision, criteria])).digest('hex');
  // Revision already covers claim identities and linked PRs. Migrating a
  // display name to a role alone must not erase current manual evidence.
  const revised = current.Revision !== desired.Revision || intent !== current['Scope fingerprint'];
  for (const name of ['Verification', 'Maintainer review']) {
    const positive = ['Accepted', 'Passed'].includes(current[name]);
    if (revised || stale.includes(name) || !current[name] ||
        (positive && current['Reviewed revision'] !== desired.Revision)) result[name] = 'Pending';
  }
  if (!group.issue.pull_request) {
    desired[requirementsField] = requirementsStatus(group, { ...current, ...result }, desired.Revision, stale);
  }
  if (current['Scope fingerprint'] !== intent || JSON.parse(intent).some(pair => pair?.length === 2)) result['Scope fingerprint'] = intent;
  for (const [name, value] of Object.entries(desired)) {
    if (name === 'Risk' && selections.Risk.indexOf(current.Risk) > selections.Risk.indexOf(value)) continue;
    if (current[name] !== value) result[name] = value;
  }
  return { ...result, ...progressPatch(group, current, maintainer) };
}

// Only evidence recorded after the currently displayed revision counts.
function staleEvidence(item) {
  const fields = item?.fieldValues.nodes.filter(v => v.field?.name) || [];
  const revision = fields.find(v => v.field.name === 'Revision');
  return fields.filter(v => ['Verification', 'Maintainer review'].includes(v.field.name) &&
    v.name !== 'Pending' && v.updatedAt && revision?.updatedAt && v.updatedAt <= revision.updatedAt)
    .map(v => v.field.name);
}

// Keep evidence for *all* previously linked revisions until the issue is
// delivered. Never silently truncate a handoff to the most recent PR.
function handoffs(previous, active) {
  const refs = new Set([previous, active].filter(v => v && v !== 'None').flatMap(v => v.split(', ')));
  const history = [...refs].join(', ');
  return history.length > 850 || history.includes('(truncated)') ? 'Manual check' : history;
}

export async function handoffState(refs, id, config, get) {
  let unresolved = false, detached = false;
  for (const value of refs.split(', ')) {
    const [repo, number] = value.split('#');
    if (!Object.hasOwn(bases, repo) || !/^[1-9]\d*$/.test(number)) return 'unresolved';
    const pr = await get('repos/' + owner + '/' + repo + '/pulls/' + number);
    if (pr.merged === true) return true;
    if (pr.state === 'open') {
      // A confirmed detached open PR is not a merge. A reattached or
      // owner-pinned PR requires fresh discovery before any rollback.
      if (references({ repo, body: pr.body }).has(id) || config.plan[id]?.prs.includes(value)) unresolved = true;
      else detached = true;
    } else if (pr.state !== 'closed' || pr.merged !== false) unresolved = true;
  }
  // Even a detached PR can merge after our last read. Do not withdraw
  // through an open PR and make a delivery job ineligible.
  return unresolved ? 'unresolved' : detached ? 'manual' : false;
}

// A Projects-only credential cannot change the native issue. GitHub silently
// reverses such board moves. Keep the two permission boundaries separate.
const openStatuses = new Set(['Todo', 'Backlog', 'In progress', 'In review']);
export function statusWriter(env, send = request) {
  return (issue, restoreDelivery = false) => {
    const { repo, number, node_id: id } = issue;
    if (!Object.hasOwn(bases, repo) || !Number.isSafeInteger(number) || number <= 0 ||
        !id || issue.pull_request) throw Error('Invalid tracking issue');
    if (repo !== 'DUMB') return;
    const token = env.DUMB_ISSUES_TOKEN;
    if (!token) return;
    const path = 'repos/' + owner + '/' + repo + '/issues/' + number;
    const matches = (row, value) => row.node_id === id && row.state === 'open' &&
      !row.pull_request && row.status?.name === value;
    return async (before, after) => {
      if (!openStatuses.has(before) || !openStatuses.has(after)) throw Error('Unsafe issue status');
      const latest = await send(path, { token });
      if (!matches(latest, before) || latest.labels.some(l => l.name.toLowerCase() === 'manual status')) return false;
      // Never turn a later delivery into unfinished work during a rollback.
      if (!(restoreDelivery && after === 'In review') && latest.labels.some(l =>
        ['Merged to dev', 'Available in dev image', 'Pushed to Dev Branch'].includes(l.name))) return false;
      const result = await send(path, { token, method: 'PATCH', body: { status: after } });
      return matches(result, after) && matches(await send(path, { token }), after);
    };
  };
}

// An issue reaching the target is not by itself proof of an automatic
// transition. A companion must acknowledge that exact issue revision.
async function acknowledged(issue, current, receipts) {
  if (!receipts || issue.repo === 'DUMB' || issue.pull_request) return;
  const origin = current['Progress origin'];
  const pending = /^pending:(Todo|Backlog|In progress)>(Todo|Backlog|In progress|In review)>(Todo|Backlog|In progress|In review)$/.exec(origin);
  if (!pending || current.Status !== pending[3] || issue.status?.name !== current.Status || !issue.updated_at) return;
  const { rows, incomplete } = await receipts(issue.repo);
  if (rows.some(row => row?.id === issue.node_id && row.origin === origin &&
      row.updated === issue.updated_at && row.after === current.Status)) {
    return pending[1] === current.Status ? '' : pending[1] + '>' + current.Status;
  }
  // Distinguish an incomplete scan from a confirmed absence of proof.
  if (incomplete) return null;
}

export function receiptReader(get, report) {
  const inbox = new Map();
  return async repo => {
    if (!inbox.has(repo)) {
      const history = { rows: [], incomplete: false };
      const unavailable = () => { history.incomplete = true; };
      try {
        history.rows = await readBatch(repo, get, Date.now(), unavailable);
      } catch {
        unavailable();
      }
      if (history.incomplete) report(repo + ': incomplete receipt scan; deferring unconfirmed transitions');
      inbox.set(repo, history);
    }
    return inbox.get(repo);
  };
}

export async function reconcile(api, board, source, config, { apply, report, merged, writer, enqueue, receipts }) {
  const { project, fields } = board;
  const rows = await existing(api, project);
  let writerFailed = false;
  const transition = async (move, before, after, id) => {
    try {
      return await move(before, after);
    } catch {
      // Preserve intent and finish unrelated rows, then fail the run. Never
      // forward upstream response text into the public workflow log.
      report(id + ': issue writer failed; preserving progress for retry');
      writerFailed = true;
      return false;
    }
  };
  // A rejected read is not permission to write from the old snapshot. Keep
  // that card deferred even if a later recovery step would read it again.
  const unreadable = new Set();
  const fresh = async id => {
    if (unreadable.has(id)) return;
    let response;
    try {
      response = await api(readItem, { id });
    } catch {
      unreadable.add(id);
      report('Card read unavailable; deferring this item until the next sync');
      return;
    }
    const { node } = response;
    if (node?.project?.id !== project || node.isArchived || node.content?.state !== 'OPEN') return;
    return node;
  };
  const write = async (itemId, name, value) => {
    if (!apply) throw Error('Unexpected project mutation during preview');
    const field = fields[name];
    if (!field?.id || name === 'Status') throw Error('Not a writable register field: ' + name);
    const input = { projectId: project, itemId, fieldId: field.id };
    if (value === '') {
      await api(clear, { input });
      return;
    }
    if (field.dataType === 'SINGLE_SELECT') {
      const option = field.options.find(o => o.name === value);
      if (!option) throw Error('Unrecognized project field option');
      input.value = { singleSelectOptionId: option.id };
    } else {
      if (field.dataType !== 'TEXT' || value.length > 900) throw Error('Invalid text for ' + name);
      input.value = { text: value };
    }
    await api(change, { input });
  };

  // Source reads may reject instead of returning false. Neither case confirms
  // permission. Do not expose an upstream exception or drop other proposals.
  const confirmed = async (validate, source) => {
    if (!validate) return true;
    try { return await validate(source) === true; }
    catch { return false; }
  };

  // Retire orphaned cards (including standalone PRs that acquired a tracking
  // issue), but only if this register actually managed them.
  const anchors = new Set([...source.groups.values()].map(g => g.issue.node_id));
  for (const item of rows.values()) {
    if (item.isArchived || anchors.has(item.content.id) || !values(item)['Scope fingerprint']) continue;
    const found = source.issues.find(i => i.node_id === item.content.id);
    const repo = item.content.repository?.nameWithOwner;
    if (!found && (item.content.__typename !== 'PullRequest' ||
        !Object.keys(bases).some(r => repo === owner + '/' + r))) continue;
    let issue = found || source.snapshots?.get(item.content.id);
    if (!issue && source.orphan) {
      try { issue = await source.orphan(repo.split('/')[1], item.content.number, item.content.id); }
      catch { report('Standalone PR lookup unavailable; preserving card'); }
    }
    if (!issue || issue.unavailable) continue;
    source.groups.set(issue.repo + '#' + issue.number, { issue, retiring: true, prs: [], active: new Map(), collisions: new Set() });
  }
  // Destinations run first. Keep an old standalone card visible until the
  // destination is confirmed active, even when a discussion cannot be read.
  const pending = new Set();
  for (const group of source.groups.values()) {
    for (const pr of group.prs) if (pr.node_id !== group.issue.node_id) pending.add(pr.node_id);
  }
  const confirm = (group, fields) => {
    if (!fields.Contributor || !fields.Coordination || ['Inactive', 'Recheck'].includes(fields.Coordination)) return;
    const visible = (fields['Active PRs'] || '').split(', ');
    for (const pr of group.prs) if (visible.includes(pr.repo + '#' + pr.number)) pending.delete(pr.node_id);
  };
  for (const [id, group] of source.groups) {
    const issue = group.issue;
    if (group.retiring && pending.has(issue.node_id)) {
      report(id + ': preserving card until tracking issue is ready');
      continue;
    }
    let item = rows.get(issue.node_id);
    const positive = value => ['Approved for development', 'Accepted'].includes(value);
    const sourceOK = () => confirmed(config.validate, group);
    const discussionOK = () => confirmed(config.validateDiscussion, issue);
    // Never retry an ambiguous mutation in this run. Continue independent
    // receipt and progress work only from the exact before or after image.
    // True means the snapshot is known, not necessarily that the edit landed.
    const deferred = new Set();
    const writeRequirement = async (field, value, expected) => {
      if (deferred.has(field)) return false;
      try {
        await write(item.id, field, value);
      } catch {
        deferred.add(field);
        report(id + ': requirements write unconfirmed; inspect the card before the next sync');
        const latest = await fresh(item.id);
        if (latest?.content.id !== issue.node_id) return false;
        const actual = values(latest);
        if (isDeepStrictEqual(actual, expected)) return true;
        const after = { ...expected, [field]: value };
        if (!value) delete after[field];
        if (!isDeepStrictEqual(actual, after)) return false;
      }
      if (value) expected[field] = value;
      else delete expected[field];
      return true;
    };
    // Withdraw an endorsement independently of native status recovery. Compare
    // against our own completed edits, never against a concurrent manual edit.
    const downgrade = async (expected, value = 'Pending requirements') => {
      if (!apply || !fields[requirementsField] || !item || item.isArchived ||
          !positive(expected[requirementsField])) return false;
      if (config.throttle) await config.throttle();
      const latest = await fresh(item.id);
      if (latest?.content.id !== issue.node_id || !isDeepStrictEqual(values(latest), expected)) return false;
      return writeRequirement(requirementsField, value, expected);
    };
    if (issue.incomplete) {
      // Fail closed without retiring claims or changing progress.
      if (item && !item.isArchived) await downgrade(values(item));
      report(id + ': discussion unavailable or too long; confirm claims manually');
      continue;
    }
    if (item?.isArchived) continue;
    if (!item && apply) {
      const result = await api(add, { input: { projectId: project, contentId: issue.node_id } });
      const addedId = result.addProjectV2ItemById.item.id;
      item = await fresh(addedId);
      if (unreadable.has(addedId)) continue;
      if (!item || item.content.id !== issue.node_id) throw Error('Unconfirmed new project item');
    }
    const current = item ? values(item) : {};
    const delivered = ['Merged to dev', 'Available in dev image'].includes(current.Status) ||
      issue.labels.some(l => ['Merged to dev', 'Available in dev image', 'Pushed to Dev Branch'].includes(l.name));
    const retiring = group.retiring || delivered;
    const unconfirmed = async expected => {
      if (!apply) return;
      if (positive(expected[requirementsField]) && !await downgrade(expected)) return;
      if (group.prs.some(pr => pr.unavailable) && !retiring) {
        const latest = await fresh(item.id);
        if (latest?.content.id === issue.node_id && isDeepStrictEqual(values(latest), expected)) {
          await write(item.id, 'Coordination', 'Recheck');
        }
      }
      report(id + ': source changed; refresh on next sync');
    };
    const stale = staleEvidence(item);
    const requested = retiring || issue.pull_request ? '' :
      changes(group, current, config.maintainer, stale)[requirementsField] ?? current[requirementsField];
    const target = !fields[sourceField] && positive(requested) ? 'Pending requirements' : requested;
    if (apply && fields[requirementsField] && positive(current[requirementsField])) {
      // Do this before a pending receipt, missing writer or unresolved handoff
      // can defer the rest of the card. Never downgrade Accepted to a positive
      // value without a fresh discussion and source check.
      if (!await sourceOK() || (positive(target) && !await discussionOK())) {
        await unconfirmed(current);
        continue;
      }
      if (target !== current[requirementsField] && target !== 'Accepted') {
        if (!await downgrade(current, target)) {
          report(id + ': card changed; refresh on next sync');
          continue;
        }
        if (!positive(current[requirementsField])) report(id + ': withdrew prior requirements endorsement');
      }
    }
    // Preserve the highest observed directive even across withdrawal/recovery.
    // Incomplete discussions never advance this marker; a newer decision that
    // arrived while a run was pending remains eligible on the next complete read.
    const observed = group.requirements?.source;
    const advanceSource = fields[requirementsField] && fields[sourceField] && !retiring &&
      observed > Number(current[sourceField] || 0);
    // For new grants, commit the positive display first. Until that succeeds
    // the previous checkpoint must not consume an uncommitted approval.
    // A validated hold must also survive a rejected badge withdrawal.
    if (apply && advanceSource && !positive(target)) {
      if (config.throttle) await config.throttle();
      if (!await sourceOK() || !await discussionOK()) {
        await unconfirmed(current);
        continue;
      }
      const latest = await fresh(item.id);
      if (latest?.content.id !== issue.node_id || !isDeepStrictEqual(values(latest), current)) {
        report(id + ': card changed; refresh on next sync');
        continue;
      }
      if (!await writeRequirement(sourceField, String(observed), current)) continue;
    }
    // Explicit one-time handback after the owner corrected a failed board
    // promotion. Only resume an exact, still-active, same-author draft.
    const resume = config.resume && issue.updated_at && config.resume === id + '@' + issue.updated_at &&
      !delivered && !issue.pull_request && current['Progress origin'] === 'Manual' &&
      issue.status?.name === 'In progress' && current.Status === 'In progress' &&
      group.prs.some(pr => pr.draft) && group.prs.every(pr => !pr.unavailable && pr.user.id === issue.user.id) &&
      [...group.active.keys()].every(actor => actor === issue.user.id) &&
      String(issue.user.id) !== config.maintainer && config.actors.has(String(issue.user.id));
    const accepted = resume ? 'Todo>In progress' : delivered ? undefined : await acknowledged(issue, current, receipts);
    if (accepted === null && retiring) continue;
    const effective = accepted == null ? current : { ...current, 'Progress origin': accepted };
    const patch = retiring ? {
      ...(!delivered && !issue.pull_request ? progressPatch(group, effective, config.maintainer) : {}),
      Contributor: '', 'Active PRs': 'None', Revision: 'Inactive', 'Hosted CI': 'Not run',
      Verification: 'Pending', 'Maintainer review': 'Pending', Coordination: 'Inactive',
    } : changes(group, effective, config.maintainer, stale);
    if (!fields[requirementsField]) delete patch[requirementsField];
    else if (!fields[sourceField] && positive(patch[requirementsField] || current[requirementsField])) {
      patch[requirementsField] = 'Pending requirements';
    } else if ((retiring || issue.pull_request) && current[requirementsField]) patch[requirementsField] = '';
    if (advanceSource && positive(target)) patch[sourceField] = String(observed);
    if (deferred.size) {
      delete patch[requirementsField];
      delete patch[sourceField];
    }
    if (accepted != null) patch['Progress origin'] ??= accepted;
    // A claim can outlast its PR. Keep the last handoff independently of the
    // active display so a subsequent withdrawal cannot undo a merge.
    const handoff = current['Handoff PRs'] || current['Active PRs'];
    if (!issue.pull_request && group.prs.length && !delivered) {
      patch['Handoff PRs'] = handoffs(handoff, record(group)['Active PRs']);
    }
    const withdrawal = /^withdraw:(In progress|In review)>(Todo|Backlog|In progress)$/.exec(current['Progress origin'] || '');
    const interrupted = withdrawal && withdrawal[2] === current.Status && !issue.pull_request && handoff;
    if (interrupted) {
      const outcome = delivered || await merged(handoff, id);
      if (outcome === 'unresolved') continue;
      if (outcome === 'manual') {
        delete patch.Status;
        patch['Progress origin'] = 'Manual';
      } else if (outcome) {
        patch.Status = delivered ? 'In review' : withdrawal[1];
        patch['Progress origin'] = 'Manual';
      } else patch['Progress origin'] = '';
    }
    const abandoning = !interrupted && !issue.pull_request && !delivered && !group.prs.length &&
      !group.active.size && handoff && handoff !== 'None' && patch.Status;
    if (abandoning) {
      const outcome = await merged(handoff, id);
      if (outcome === 'unresolved') continue;
      if (outcome) {
        if (outcome === 'manual') report(id + ': detached open PR; confirm withdrawal manually');
        delete patch.Status;
        patch['Progress origin'] = 'Manual';
      }
    }
    if (accepted === null || group.prs.some(pr => pr.unavailable) ||
        issue.labels.some(l => l.name.toLowerCase() === 'manual status')) {
      delete patch.Status;
      delete patch['Progress origin'];
    }
    const relay = patch.Status && enqueue && ['dmbdb', 'DUMB_docs'].includes(issue.repo);
    const move = patch.Status && !relay && writer?.(issue, Boolean(interrupted && delivered));
    if (patch.Status && !move && !relay) {
      report(id + ': native status requires a repository issue writer; keeping register metadata');
      if (abandoning || interrupted || retiring) continue;
      delete patch.Status;
      delete patch['Progress origin'];
    }
    const edits = Object.entries(patch).filter(([name, value]) => (current[name] || '') !== value);
    report(id + ': ' + (apply ? 'changes' : 'proposed') + ' ' + edits.length);
    if (!apply) continue;
    if (!edits.length && !retiring && item && group.prs.some(pr => pending.has(pr.node_id))) {
      if (!await sourceOK()) {
        await unconfirmed(current);
        continue;
      }
      const latest = await fresh(item.id);
      if (latest?.content.id === issue.node_id && isDeepStrictEqual(values(latest), current)) confirm(group, current);
    }
    if (!edits.length) continue;
    // Publish active PRs even if native status sync stalls. On withdrawal
    // keep the previous handoff visible until recovery is complete.
    const progressFirst = retiring || abandoning || interrupted;
    const order = name => {
      // Positive decisions follow review data; their checkpoint follows them.
      if (name === sourceField) return 9;
      if (name === requirementsField) return positive(patch[name]) ? 8 : -1;
      return ({ 'Progress origin': progressFirst ? 2 : 7, Status: progressFirst ? 1 : 6,
        'Active PRs': 3, Revision: 4, Coordination: 5 })[name] || 0;
    };
    edits.sort(([a], [b]) => order(a) - order(b));
    if (!interrupted && patch['Progress origin'] === 'Manual') edits.sort(([a], [b]) => Number(b === 'Progress origin') - Number(a === 'Progress origin'));
    if (patch.Status && !interrupted) {
      const saved = effective['Progress origin']?.replace(/^pending:/, '').split('>')[0] || current.Status;
      const intent = abandoning ? 'withdraw:' : 'pending:' + saved + '>';
      const index = edits.findIndex(([name]) => name === 'Status');
      if (!edits.some(([name]) => name === 'Progress origin')) {
        edits.splice(index + 1, 0, ['Progress origin', patch['Progress origin'] || '']);
      }
      edits.splice(index, 0, ['Progress origin', intent + current.Status + '>' + patch.Status]);
    }
    if (patch['Scope fingerprint'] && JSON.parse(patch['Scope fingerprint']).some(pair => pair?.length === 2)) {
      const settled = JSON.stringify(JSON.parse(patch['Scope fingerprint']).map(pair => pair && [pair.at(-1)]));
      const at = edits.findIndex(([name]) => ['Revision', 'Coordination', 'Status'].includes(name));
      edits.splice(at < 0 ? edits.length : at, 0, ['Scope fingerprint', settled]);
    }
    if (!await sourceOK()) {
      await unconfirmed(current);
      continue;
    }
    const expected = { ...current };
    let complete = true;
    for (const [name, value] of edits) {
      // No atomic compare-and-set exists. Re-read before every write,
      // taking our own completed operations into account.
      if (config.throttle) await config.throttle();
      const latest = await fresh(item.id);
      if (!latest || latest.content.id !== issue.node_id || !isDeepStrictEqual(values(latest), expected) ||
          ((name === 'Status' || name === requirementsField || name === sourceField) && !await sourceOK()) ||
          ((name === sourceField || (name === requirementsField && positive(value))) && !await discussionOK()) ||
          (name === 'Status' && abandoning && await merged(handoff, id))) {
        if ([requirementsField, sourceField, 'Status'].includes(name)) await downgrade(expected);
        complete = false;
        report(id + ': card changed; refresh on next sync');
        break;
      }
      if (name === 'Status') {
        if (relay) {
          // Publish only after validating the source and persisting the
          // intent. Never send an issue writer credential across repos.
          const history = abandoning ? handoff.split(', ').map(reference => {
            const [repo, n] = reference.split('#');
            return [repo, Number(n)];
          }) : [];
          enqueue(proposal(group, current.Status, value, expected['Progress origin'], history));
          report(id + ': waiting for the repository status workflow');
          complete = false;
          break;
        }
        const updated = await transition(move, current.Status, value, id);
        // A queued delivery job reads the issue, not the Project mirror.
        // Restore eligibility immediately if a merge raced withdrawal, even
        // when the write response was lost or the board has not caught up.
        if (abandoning && await merged(handoff, id)) {
          await transition(move, value, current.Status, id);
          complete = false;
          break;
        }
        if (!updated) {
          complete = false;
          report(id + ': native status not confirmed; refresh on next sync');
          break;
        }
      } else if (name === requirementsField || name === sourceField) {
        if (!await writeRequirement(name, value, expected)) {
          complete = false;
          break;
        }
        // Never consume an unapplied grant or leave a positive badge after
        // a confirmed checkpoint rejection. A lost acknowledgement with an
        // exact post-image is already accounted for in expected.
        if (expected[name] !== (value || undefined)) {
          if (name === sourceField) await downgrade(expected);
          if (name === sourceField || positive(value)) {
            complete = false;
            break;
          }
        }
        continue;
      } else await write(item.id, name, value);
      if (value === '') delete expected[name];
      else expected[name] = value;
      if (name === 'Status') {
        // The issue can update before the Project mirror. Wait only while
        // the original card is intact, never through an unrelated edit.
        let confirmed = false;
        for (let attempt = 0; attempt < 4; attempt++) {
          if (attempt && config.throttle) await config.throttle();
          const after = await fresh(item.id);
          if (after?.content.id !== issue.node_id) break;
          const now = values(after);
          if (isDeepStrictEqual(now, expected)) {
            confirmed = true;
            break;
          }
          if (!isDeepStrictEqual(now, { ...expected, Status: current.Status })) break;
        }
        if (abandoning && await merged(handoff, id)) {
          // The state can change during the mirror wait. The writer itself
          // rechecks native identity, exact prior status and delivery labels.
          await transition(move, value, current.Status, id);
          complete = false;
          break;
        }
        if (!confirmed) {
          report(id + ': card changed or sync delayed; check for manual ownership on the next run');
          complete = false;
          break;
        }
      }
    }
    if (complete && !retiring && group.prs.some(pr => pending.has(pr.node_id))) {
      const after = await fresh(item.id);
      if (after?.content.id === issue.node_id && isDeepStrictEqual(values(after), expected)) confirm(group, expected);
    }
  }
  if (!apply && board.viewReadFailed) throw Error('Preview could not verify all project views');
  if (writerFailed) throw Error('Native issue updates failed; check issue permissions and retry');
}

export function authorize(mode, env) {
  if (!['preview', 'setup', 'sync'].includes(mode) || env.GITHUB_REPOSITORY !== owner + '/DUMB' ||
      env.GITHUB_REF !== 'refs/heads/dev' || !(env.GITHUB_EVENT_NAME === 'schedule' && mode === 'sync' ||
      env.GITHUB_EVENT_NAME === 'workflow_dispatch' && env.GITHUB_ACTOR_ID === env.GITHUB_REPOSITORY_OWNER_ID &&
      env.GITHUB_ACTOR === env.GITHUB_TRIGGERING_ACTOR && env.GITHUB_ACTOR === owner)) {
    throw Error('Expected a trusted owner dispatch or scheduled dev reconciliation');
  }
}

if (import.meta.main) {
  const env = process.env;
  const mode = process.argv[2];
  authorize(mode, env);
  const token = env.PROJECT_VOTES_TOKEN;
  if (!token) throw Error('Missing project credential');
  const config = configuration(env);
  if (mode === 'sync' && env.GITHUB_EVENT_NAME === 'workflow_dispatch' && env.GITHUB_RUN_ATTEMPT === '1') {
    config.resume = env.RESUME_PROGRESS;
  }
  const report = line => {
    console.log(line);
    if (env.GITHUB_STEP_SUMMARY) appendFileSync(env.GITHUB_STEP_SUMMARY, line + '\n\n');
  };
  const api = async (query, variables) => {
    // Initial setup writes many independent fields. Keep well below GitHub's
    // secondary content-creation limit and let an interrupted run resume.
    if (query.startsWith('mutation') && !query.startsWith('mutation Update(')) {
      await new Promise(resolve => setTimeout(resolve, 900));
    }
    const response = await request('graphql', { token, method: 'POST', body: { query, variables } });
    if (response.errors?.length || !response.data) {
      const error = Error('Project operation failed: ' + query.split('(')[0] +
        ' (' + (response.errors?.[0]?.type || 'unknown') + ')');
      // Do not fall back on a partial response, failed mutation or bad snapshot.
      if (query === viewColumns && response.errors?.length && !response.data) error.columnsUnavailable = true;
      throw error;
    }
    return response.data;
  };
  const merged = (refs, id) => handoffState(refs, id, config, path => request(path, { token }));
  config.throttle = () => new Promise(resolve => setTimeout(resolve, 900));
  config.validate = async group => {
    for (const item of [group.issue, ...group.prs]) {
      const kind = item.pull_request ? 'pulls' : 'issues';
      const latest = await request('repos/' + owner + '/' + item.repo + '/' + kind + '/' + item.number, { token });
      if (latest.node_id !== item.node_id || latest.state !== 'open' || latest.updated_at !== item.updated_at ||
          latest.head?.sha !== item.head?.sha || latest.base?.sha !== item.base?.sha) return false;
    }
    return true;
  };
  config.validateDiscussion = issue => discussionUnchanged(issue, path => request(path, { token }));
  const source = await discover(config);
  const board = await setup(api, mode === 'setup', report, mode === 'preview');
  const outgoing = [];
  const receipts = receiptReader(path => request(path, { token }), report);
  await reconcile(api, board, source, config, { apply: mode !== 'preview', report, merged,
    writer: statusWriter(env), enqueue: item => outgoing.push(item), receipts });
  if (mode !== 'preview') publish(outgoing);
}
