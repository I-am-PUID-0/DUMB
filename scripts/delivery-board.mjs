// Reflect an issue's delivery label on the board, never edit the issue itself.
import { appendFileSync } from 'node:fs';
import { request } from './community.mjs';

const owner = 'I-am-PUID-0';
const repository = owner + '/DUMB';
const stages = [
  { name: 'Merged to dev', color: 'BLUE', description: 'Merged into dev; not yet in a published development image.' },
  { name: 'Available in dev image', color: 'PURPLE', description: 'Included in a published development image for testing.' },
];

const metadata = `query Board($owner:String!,$number:Int!){
  user(login:$owner){projectV2(number:$number){
    id viewerCanUpdate field(name:"Status"){...on ProjectV2SingleSelectField{
      id options{id name color description}
    }}
  }}
}`;
const configure = `mutation Configure($input:UpdateProjectV2FieldInput!){
  updateProjectV2Field(input:$input){projectV2Field{...on ProjectV2SingleSelectField{id}}}
}`;
const itemFields = `id isArchived
  fieldValueByName(name:"Status"){...on ProjectV2ItemFieldSingleSelectValue{optionId}}
  content{...on Issue{id number state repository{nameWithOwner} status{name}
    labels(first:100){nodes{name} pageInfo{hasNextPage}}
  }}`;
const page = `query Items($id:ID!,$after:String){
  node(id:$id){...on ProjectV2{items(first:50,after:$after){
    nodes{${itemFields}} pageInfo{hasNextPage endCursor}
  }}}
}`;
const current = `query Current($id:ID!){
  node(id:$id){...on ProjectV2Item{project{id} ${itemFields}}}
}`;
const move = `mutation Move($input:UpdateProjectV2ItemFieldValueInput!){
  updateProjectV2ItemFieldValue(input:$input){projectV2Item{
    id fieldValueByName(name:"Status"){...on ProjectV2ItemFieldSingleSelectValue{optionId}}
  }}
}`;

async function readBoard(graphql, apply) {
  const data = await graphql(metadata, { owner, number: 7 });
  const board = data.user?.projectV2;
  const options = board?.field?.options;
  if (!board?.id || !board.field?.id || !Array.isArray(options) ||
      options.some(o => !o.id || !o.name || !o.color || typeof o.description !== 'string') ||
      new Set(options.map(o => o.id)).size !== options.length ||
      new Set(options.map(o => o.name.toLowerCase())).size !== options.length) {
    throw Error('Missing or ambiguous project Status field');
  }
  if (apply && !board.viewerCanUpdate) throw Error('Project update permission required');
  return board;
}

function provision(options) {
  const result = [...options];
  let position = result.findIndex(o => o.name === 'In review');
  if (position < 0 || !result.some(o => o.name === 'Done')) throw Error('Missing Status anchors');
  // Retire only the wording originally installed by the old publication flow.
  // Keep every other user-authored description and each option ID unchanged.
  if (result[position].description === 'Ready for review. The Pushed to Dev Branch label indicates an available development image.') {
    result[position] = { ...result[position], description: 'A pull request is ready for review. Delivery labels indicate merged or testable changes.' };
  }
  for (const stage of stages) {
    const index = result.findIndex(o => o.name.toLowerCase() === stage.name.toLowerCase());
    if (index < 0) result.splice(++position, 0, stage);
    else {
      if (index <= position || result[index].name !== stage.name) throw Error('Conflicting delivery options');
      position = index;
    }
  }
  if (position >= result.findIndex(o => o.name === 'Done')) throw Error('Unexpected Status order');
  return result;
}

function matches(board, actual, expected) {
  const options = actual.field.options;
  return board.id === actual.id && board.field.id === actual.field.id &&
    options.length === expected.length && expected.every((o, i) =>
      o.name === options[i].name && o.color === options[i].color &&
      o.description === options[i].description && (!o.id || o.id === options[i].id));
}

function target(item, options, report) {
  const issue = item?.content;
  if (item?.isArchived !== false || issue?.repository?.nameWithOwner !== repository ||
      issue.state !== 'OPEN' || issue.status?.name !== 'In review') return;
  const previous = options.find(o => o.id === item.fieldValueByName?.optionId);
  if (!['In progress', 'In review', ...stages.map(s => s.name)].includes(previous?.name)) return;
  const labels = issue.labels;
  const names = new Set(labels?.nodes.map(label => label.name));
  if (names.has('Pushed to Dev Branch')) names.add('Available in dev image');
  const matching = stages.filter(s => names.has(s.name));
  if (labels?.pageInfo.hasNextPage !== false || matching.length > 1) {
    report('Warning: skipping incomplete or conflicting labels on #' + issue.number);
    return;
  }
  if (!matching.length || previous.name === matching[0].name) return;
  return options.find(o => o.name === matching[0].name);
}

export async function deliveryBoard(graphql, { setup = false, apply = false, report = console.log } = {}) {
  const board = await readBoard(graphql, apply);
  const options = board.field.options;
  const desired = provision(options);
  const missing = desired.filter(o => !o.id);
  if (setup) {
    const changed = desired.some(o => o.id && options.find(current => current.id === o.id)?.description !== o.description);
    if (changed) report((apply ? 'Updating' : 'Would update') + ' obsolete In review description');
    if (apply && (missing.length || changed)) {
      // The mutation replaces the entire option list. Preserve IDs and reject
      // concurrent edits before writing; the API has no compare-and-swap.
      if (!matches(board, await readBoard(graphql, true), options)) throw Error('Status options changed');
      const result = await graphql(configure, { input: { fieldId: board.field.id, singleSelectOptions: desired } });
      if (result.updateProjectV2Field?.projectV2Field?.id !== board.field.id ||
          !matches(board, await readBoard(graphql, true), desired)) throw Error('Status update not confirmed');
    }
    report((apply ? 'Added' : 'Would add') + ' Status options: ' + (missing.map(o => o.name).join(', ') || 'none'));
    return;
  }
  if (missing.length) throw Error('Missing delivery options; run --setup first');

  const edits = [];
  const cursors = new Set();
  let after = null;
  do {
    const { node } = await graphql(page, { id: board.id, after });
    for (const item of node.items.nodes) {
      const stage = target(item, options, report);
      if (stage) edits.push({ item, stage });
    }
    const { hasNextPage, endCursor } = node.items.pageInfo;
    if (hasNextPage && (!endCursor || cursors.has(endCursor))) throw Error('Invalid project cursor');
    after = hasNextPage ? endCursor : null;
    cursors.add(after);
  } while (after);

  let changed = 0;
  for (const { item, stage } of edits) {
    if (apply) {
      const { node } = await graphql(current, { id: item.id });
      if (node?.project?.id !== board.id || node.id !== item.id || node.content?.id !== item.content.id ||
          node.fieldValueByName?.optionId !== item.fieldValueByName.optionId ||
          target(node, options, report)?.id !== stage.id) {
        report('Warning: item changed; skipping #' + item.content.number);
        continue;
      }
      const response = await graphql(move, { input: {
        projectId: board.id, fieldId: board.field.id, itemId: item.id, value: { singleSelectOptionId: stage.id },
      } });
      const updated = response.updateProjectV2ItemFieldValue?.projectV2Item;
      if (updated?.id !== item.id || updated.fieldValueByName?.optionId !== stage.id) {
        throw Error('Project status not confirmed for #' + item.content.number);
      }
    }
    report((apply ? 'Moved' : 'Would move') + ' #' + item.content.number + ' to ' + stage.name);
    changed++;
  }
  report((apply ? 'Updated' : 'Would update') + ' project items: ' + changed);
}

export function command(args, env) {
  if (args.some(arg => !['--setup', '--apply'].includes(arg))) throw Error('Expected --setup and/or --apply');
  const apply = args.includes('--apply');
  if (apply && (env.GITHUB_REPOSITORY !== repository || env.GITHUB_REF !== 'refs/heads/dev' ||
      !['push', 'workflow_dispatch', 'schedule'].includes(env.GITHUB_EVENT_NAME) ||
      (env.GITHUB_EVENT_NAME === 'workflow_dispatch' &&
        (env.GITHUB_ACTOR !== owner || (env.GITHUB_TRIGGERING_ACTOR && env.GITHUB_TRIGGERING_ACTOR !== owner))))) {
    throw Error('Untrusted project write context');
  }
  return { apply, setup: args.includes('--setup') };
}

if (import.meta.main) {
  const flags = command(process.argv.slice(2), process.env);
  const token = process.env.PROJECT_VOTES_TOKEN;
  if (!token) throw Error('PROJECT_VOTES_TOKEN is required to inspect the project');
  const report = line => {
    console.log(line);
    if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, line + '\n\n');
  };
  await deliveryBoard(async (query, variables) => {
    const result = await request('graphql', { token, method: 'POST', body: { query, variables } });
    if (result.errors?.length || !result.data) throw Error('Project query failed; check schema and permissions');
    return result.data;
  }, { ...flags, report });
}
