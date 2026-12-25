// Trusted owner-side reconciliation. Read metadata; never load or run a proposed revision.
import { createHash } from 'node:crypto';
import { appendFileSync } from 'node:fs';
import { request } from './community.mjs';
import { bases, owner, configuration, discover, record, progress } from './coordination.mjs';

const selections = {
  Coordination: ['Planning', 'Claimed', 'Draft', 'Review', 'Overlap', 'Needs issue', 'Inactive'],
  Risk: ['Low', 'Medium', 'High', 'Critical'],
  Verification: ['Pending', 'Partial', 'Passed', 'Failed'],
  'Maintainer review': ['Pending', 'Changes requested', 'Accepted'],
};
const textFields = ['Contributor', 'Component', 'Work scope', 'Affected repositories',
  'Acceptance criteria', 'Dependencies', 'Active PRs', 'Revision', 'Potential overlap',
  'Hosted CI', 'Progress origin', 'Scope fingerprint'];
const views = [
  ['Coordination', 'is:open has:contributor -coordination:Inactive',
    ['Title', 'Contributor', 'Component', 'Work scope', 'Coordination', 'Status', 'Risk',
      'Affected repositories', 'Active PRs', 'Potential overlap', 'Dependencies', 'Acceptance criteria']],
  ['Review queue', 'is:open has:contributor -coordination:Inactive,Planning,Claimed',
    ['Title', 'Contributor', 'Risk', 'Verification', 'Maintainer review', 'Hosted CI',
      'Coordination', 'Active PRs', 'Revision', 'Acceptance criteria', 'Potential overlap']],
];
const colors = { Low: 'GREEN', Medium: 'YELLOW', High: 'ORANGE', Critical: 'RED',
  Failed: 'RED', Passed: 'GREEN', Accepted: 'GREEN', Overlap: 'ORANGE', 'Changes requested': 'RED' };
const metadata = `query Registry($login:String!){
  user(login:$login){projectV2(number:7){
    id viewerCanUpdate public
    fields(first:100){pageInfo{hasNextPage} nodes{
      ...on ProjectV2FieldCommon{id name dataType}
      ...on ProjectV2SingleSelectField{options{id name}}
    }}
    views(first:100){pageInfo{hasNextPage} nodes{id name filter number}}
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
const rowData = `id isArchived updatedAt
  content{...on Issue{id number state repository{nameWithOwner}}
    ...on PullRequest{id number state repository{nameWithOwner}}}
  fieldValues(first:60){pageInfo{hasNextPage} nodes{
    ...on ProjectV2ItemFieldTextValue{text field{...on ProjectV2FieldCommon{name}}}
    ...on ProjectV2ItemFieldSingleSelectValue{name field{...on ProjectV2FieldCommon{name}}}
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

export async function setup(api, provision, report) {
  const read = async () => {
    const data = await api(metadata, { login: owner });
    const board = data.user?.projectV2;
    if (!board?.public || !board.viewerCanUpdate || board.fields.pageInfo.hasNextPage ||
        board.views.pageInfo.hasNextPage) throw Error('Expected editable public project 7 with complete metadata');
    return board;
  };
  let board = await read();
  for (const name of [...textFields, ...Object.keys(selections)]) {
    const dataType = selections[name] ? 'SINGLE_SELECT' : 'TEXT';
    const field = board.fields.nodes.find(f => f.name === name);
    if (field) {
      if (field.dataType !== dataType || selections[name]?.some(v => !field.options.some(o => o.name === v))) {
        throw Error('Unexpected project field definition: ' + name);
      }
    } else if (provision) {
      const singleSelectOptions = selections[name]?.map(value => ({
        name: value, description: '', color: colors[value] || 'GRAY',
      }));
      await api(createField, { input: { projectId: board.id, name, dataType, singleSelectOptions } });
      report('Created ' + name);
    } else {
      throw Error('Run owner setup first: ' + name);
    }
  }
  if (provision) board = await read();
  const fields = Object.fromEntries(board.fields.nodes.filter(f => f.name).map(f => [f.name, f]));
  for (const [name, filter, visible] of views) {
    let view = board.views.nodes.find(v => v.name === name);
    if (!view && provision) {
      const visibleFieldIds = visible.map(n => fields[n].id);
      const result = await api(createView, { input: { projectId: board.id, name,
        layout: 'TABLE_LAYOUT', configuration: { visibleFieldIds } } });
      view = result.createProjectV2View.projectV2View;
    }
    if (view && !view.filter && provision) {
      await api(filterView, { input: { viewId: view.id, filter } });
    }
    if (view) report(name + ': https://github.com/users/' + owner + '/projects/7/views/' + view.number);
  }
  return { project: board.id, fields };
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

const manual = new Set(['Component', 'Work scope', 'Acceptance criteria', 'Dependencies']);
const fingerprint = values => createHash('sha256').update(JSON.stringify([...manual].map(k => values[k]))).digest('hex').slice(0, 20);
export function changes(group, current, maintainer) {
  const desired = record(group);
  const result = {};
  const owned = current['Scope fingerprint'] === fingerprint(current);
  if (owned || [...manual].every(name => !current[name])) desired['Scope fingerprint'] = fingerprint(desired);
  // Human decisions are never inferred from a PR or a green CI badge.
  // Invalidate old evidence before advertising a new revision.
  const revised = current.Revision !== desired.Revision || current.Contributor !== desired.Contributor ||
    (owned && desired['Scope fingerprint'] !== current['Scope fingerprint']);
  for (const name of ['Verification', 'Maintainer review']) {
    if (revised || !current[name]) result[name] = 'Pending';
  }
  for (const [name, value] of Object.entries(desired)) {
    if (manual.has(name) && current[name] && !owned) continue;
    if (name === 'Risk' && selections.Risk.indexOf(current.Risk) > selections.Risk.indexOf(value)) continue;
    if (current[name] !== value) result[name] = value;
  }
  const step = progress(group, current['Progress origin'], current.Status, maintainer);
  if (step) {
    result.Status = step.status;
    result['Progress origin'] = step.marker;
  } else if (current['Progress origin']?.includes('>') &&
      !current['Progress origin'].endsWith('>' + current.Status)) {
    result['Progress origin'] = 'Manual';
  }
  return result;
}

export async function reconcile(api, board, source, config, { apply, report, merged }) {
  const { project, fields } = board;
  const rows = await existing(api, project);
  const fresh = async id => {
    const { node } = await api(readItem, { id });
    if (node?.project?.id !== project || node.isArchived || node.content?.state !== 'OPEN') return;
    return node;
  };
  const write = async (itemId, name, value) => {
    const field = fields[name];
    if (!field?.id) throw Error('No field: ' + name);
    const input = { projectId: project, itemId, fieldId: field.id };
    if (value === '') {
      await api(clear, { input });
      return;
    }
    if (field.dataType === 'SINGLE_SELECT') {
      const option = field.options.find(o => o.name === value);
      if (!option || (name === 'Status' && !['In progress', 'In review', 'Todo', 'Backlog'].includes(value))) {
        throw Error('Unrecognized or unsafe project status');
      }
      input.value = { singleSelectOptionId: option.id };
    } else {
      if (field.dataType !== 'TEXT' || value.length > 900) throw Error('Invalid text for ' + name);
      input.value = { text: value };
    }
    await api(change, { input });
  };

  // Previously managed open issues survive abandoned claims and closed PRs.
  // Restore only a status this automation still owns, never a merge/delivery.
  for (const issue of source.issues) {
    const id = issue.repo + '#' + issue.number;
    const item = rows.get(issue.node_id);
    if (source.groups.has(id) || !item || item.isArchived || !values(item).Coordination) continue;
    source.groups.set(id, { issue, prs: [], active: new Map(), collisions: new Set() });
  }
  for (const [id, group] of source.groups) {
    const issue = group.issue;
    let item = rows.get(issue.node_id);
    if (item?.isArchived) continue;
    if (!item && apply) {
      const result = await api(add, { input: { projectId: project, contentId: issue.node_id } });
      item = await fresh(result.addProjectV2ItemById.item.id);
      if (!item || item.content.id !== issue.node_id) throw Error('Unconfirmed new project item');
    }
    const current = item ? values(item) : {};
    if (current.Coordination === 'Inactive' && !group.prs.length && !group.active.size) continue;
    const patch = changes(group, current, config.maintainer);
    if (!group.prs.length && !group.active.size && current['Active PRs'] && current['Active PRs'] !== 'None') {
      if (await merged(current['Active PRs'])) {
        // Merging is not abandoning. The delivery workflow owns subsequent state.
        delete patch.Status;
        patch['Progress origin'] = 'Manual';
      }
    }
    const delivered = ['Merged to dev', 'Available in dev image'].includes(current.Status);
    if ((!group.plan && !group.active.size && !group.prs.length) || delivered) {
      patch.Coordination = 'Inactive';
      patch.Contributor = '';
      if (delivered) {
        delete patch.Status;
        delete patch['Progress origin'];
      }
    }
    const edits = Object.entries(patch).filter(([name, value]) => (current[name] || '') !== value);
    report(id + ': ' + (apply ? 'changes' : 'proposed') + ' ' + edits.length);
    if (!edits.length || !apply) continue;
    const check = await fresh(item.id);
    if (!check || check.content.id !== issue.node_id ||
      JSON.stringify(values(check)) !== JSON.stringify(current)) {
      report(id + ': changed while reading; retry next sync');
      continue;
    }
    if (config.validate && !await config.validate(group)) {
      report(id + ': source changed; retry next sync');
      continue;
    }
    for (const [name, value] of edits) {
      if (name === 'Status') {
        const latest = await fresh(item.id);
        if (!latest || values(latest).Status !== current.Status) break;
      }
      await write(item.id, name, value);
    }
  }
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
  const report = line => {
    console.log(line);
    if (env.GITHUB_STEP_SUMMARY) appendFileSync(env.GITHUB_STEP_SUMMARY, line + '\n\n');
  };
  const api = async (query, variables) => {
    const response = await request('graphql', { token, method: 'POST', body: { query, variables } });
    if (response.errors?.length || !response.data) throw Error('Project operation failed: ' + query.split('(')[0] +
      ' (' + (response.errors?.[0]?.type || 'unknown') + ')');
    return response.data;
  };
  const merged = async refs => {
    for (const value of refs.split(', ')) {
      const [repo, number] = value.split('#');
      if (!Object.hasOwn(bases, repo) || !/^[1-9]\d*$/.test(number)) return true;
      const pr = await request('repos/' + owner + '/' + repo + '/pulls/' + number, { token });
      if (pr.state !== 'closed' || pr.merged) return true;
    }
    return false;
  };
  config.validate = async group => {
    for (const item of [group.issue, ...group.prs]) {
      const kind = item.pull_request ? 'pulls' : 'issues';
      const latest = await request('repos/' + owner + '/' + item.repo + '/' + kind + '/' + item.number, { token });
      if (latest.node_id !== item.node_id || latest.state !== 'open' || latest.updated_at !== item.updated_at ||
          latest.head?.sha !== item.head?.sha || latest.base?.sha !== item.base?.sha) return false;
    }
    return true;
  };
  const source = await discover(config);
  const board = await setup(api, mode === 'setup', report);
  await reconcile(api, board, source, config, { apply: mode !== 'preview', report, merged });
}
