// The project credential is separate from the repository-scoped issue writer.
// Never copy issue bodies, logs, job output or user-supplied text into reports.
import { appendFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const owner = 'I-am-PUID-0';
const repository = owner + '/DUMB';
const project = 7;
const bot = 'github-actions[bot]';
const api = 'https://api.github.com/';

export async function request(path, { token, method = 'GET', body } = {}) {
  const response = await fetch(api + path, {
    method, redirect: 'error', signal: AbortSignal.timeout(30000),
    headers: {
      Accept: 'application/vnd.github+json',
      ...(token && { Authorization: 'Bearer ' + token }),
      ...(body && { 'Content-Type': 'application/json' }),
    },
    body: body && JSON.stringify(body),
  });
  if (!response.ok) {
    const error = Error('GitHub returned ' + response.status + ' for ' + path.split('?')[0]);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

async function pages(get, path) {
  const result = [];
  for (let page = 1; ; page++) {
    const rows = await get(path + '&per_page=100&page=' + page);
    if (!Array.isArray(rows)) throw Error('Expected a list from GitHub');
    result.push(...rows);
    if (rows.length < 100) return result;
  }
}

export async function featureVotes(get) {
  const result = new Map();
  for (const repo of ['DUMB', 'dmbdb']) {
    const issues = await pages(get, 'repos/' + owner + '/' + repo + '/issues?state=open&labels=enhancement');
    for (const issue of issues) {
      if (issue.pull_request) continue;
      const votes = issue.reactions?.['+1'];
      if (!Number.isSafeInteger(votes) || votes < 0 || !Number.isSafeInteger(issue.number)) {
        throw Error('Missing issue number or reaction count');
      }
      result.set(owner + '/' + repo + '#' + issue.number, votes);
    }
  }
  return result;
}

const projectQuery = `query($owner:String!,$number:Int!,$after:String){
  user(login:$owner){projectV2(number:$number){
    id viewerCanUpdate field(name:"Votes"){...on ProjectV2Field{id dataType}}
    items(first:50,after:$after){
      pageInfo{hasNextPage endCursor}
      nodes{id isArchived content{...on Issue{number repository{nameWithOwner}}}
        fieldValueByName(name:"Votes"){...on ProjectV2ItemFieldNumberValue{number}}}
    }
  }}
}`;
const setVotes = `mutation($project:ID!,$field:ID!,$item:ID!,$votes:Float!){
  updateProjectV2ItemFieldValue(input:{projectId:$project,fieldId:$field,itemId:$item,value:{number:$votes}}){
    projectV2Item{id}
  }
}`;

export async function syncVotes(votes, graphql, write) {
  const missing = new Set(votes.keys());
  const edits = [];
  let after = null;
  do {
    const data = await graphql(projectQuery, { owner, number: project, after });
    const board = data.user?.projectV2;
    if (board?.field?.dataType !== 'NUMBER') throw Error('Expected the numeric Votes field on the DUMB project');
    if (!board.viewerCanUpdate) throw Error('Token cannot update this project');
    for (const item of board.items.nodes) {
      if (item.isArchived || !item.content?.repository) continue;
      const key = item.content.repository.nameWithOwner + '#' + item.content.number;
      if (!missing.delete(key)) continue;
      if (item.fieldValueByName?.number !== votes.get(key)) {
        edits.push({ project: board.id, field: board.field.id, item: item.id, votes: votes.get(key) });
      }
    }
    const { hasNextPage, endCursor } = board.items.pageInfo;
    if (hasNextPage && (!endCursor || endCursor === after)) throw Error('Invalid project cursor');
    after = hasNextPage ? endCursor : null;
  } while (after);
  if (write) {
    for (const edit of edits) {
      const updated = await graphql(setVotes, edit);
      if (updated.updateProjectV2ItemFieldValue?.projectV2Item?.id !== edit.item) {
        throw Error('Vote update not confirmed');
      }
    }
  }
  return { changes: edits.length, missing: [...missing] };
}

// Keep automation incidents distinct from product issues. Only observe
// trusted default-branch runs; PR failures and cancellations are not incidents.
export const monitors = [
  ['DUMB', 'security-checks.yml', 'schedule', 1],
  ['dmbdb', 'security-checks.yml', 'schedule', 1],
  ['DUMB_docs', 'security-checks.yml', 'schedule', 1],
  ['DUMB', 'image-scan.yml', 'schedule', 1],
  ['DUMB', 'service-update-regression.yml', 'workflow_dispatch', 1],
  ['DUMB', 'test-all-dependabot.yml', 'schedule', 1],
  ['DUMB_docs', 'deploy.yml', 'schedule', 2],
  ['DUMB_docs', 'refresh-frontend-media.yml', 'schedule', 2],
];

export function incidentPlan([repo, file, event, threshold], runs, issues, now) {
  const branch = repo === 'DUMB_docs' ? 'master' : 'dev';
  const source = owner + '/' + repo;
  const marker = '<!-- dumb:maintenance:' + repo + ':' + file + ' -->';
  const owned = issues.filter(i => !i.pull_request && i.user.login === bot && i.body?.startsWith(marker + '\n'));
  const matches = owned.filter(i => i.state === 'open');
  if (matches.length > 1) throw Error('Ambiguous automation tickets: ' + file);
  const ticket = matches[0];
  const eligible = runs.filter(run => run.event === event && run.head_branch === branch &&
    run.head_repository?.full_name === source && run.path === '.github/workflows/' + file &&
    run.status === 'completed' && ['failure', 'timed_out', 'success'].includes(run.conclusion));
  const latest = eligible[0];
  if (!latest) return;
  if (![latest.id, latest.run_number, latest.run_attempt].every(n => Number.isSafeInteger(n) && n > 0)) {
    throw Error('Missing workflow run identity');
  }
  // A recovery may finish while the failure ticket is being created. Order
  // by the workflow's run and attempt, not the time GitHub created the issue.
  if (ticket) {
    const recorded = /^<!-- run:(\d+):(\d+) -->$/.exec(ticket.body.split('\n')[1]);
    if (!recorded) throw Error('Missing incident run identity');
    if (latest.run_number < Number(recorded[1]) ||
        (latest.run_number === Number(recorded[1]) && latest.run_attempt <= Number(recorded[2]))) return;
  }
  const prefix = 'repos/' + repository + '/issues';
  if (latest.conclusion === 'success') {
    if (ticket) {
      return [prefix + '/' + ticket.number, { state: 'closed', state_reason: 'completed' }];
    }
    return;
  }
  if (!ticket && owned.some(i => Date.parse(i.closed_at) >= Date.parse(latest.updated_at))) return;
  if (!ticket && (eligible.length < threshold ||
      eligible.slice(0, threshold).some(run => run.conclusion === 'success') ||
      !(now - Date.parse(latest.updated_at) <= 48 * 3600 * 1000))) return;
  const link = 'https://github.com/' + source + '/actions/runs/' + latest.id;
  const title = '[Maintenance] ' + repo + ': ' + file.replace(/\.yml$/, '') + ' needs review';
  const receipt = '<!-- run:' + latest.run_number + ':' + latest.run_attempt + ' -->';
  const body = marker + '\n' + receipt + '\n\n[Latest unsuccessful check](' + link + '). ' +
    'The next successful check will close this tracking issue. Do not post logs, credentials or sensitive findings here.';
  if (!ticket) return [prefix, { title, body, assignees: [owner], labels: ['github_actions'] }];
  if (ticket.body !== body) return [prefix + '/' + ticket.number, { body }];
}

export async function reconcile(call, apply, report, now = Date.now()) {
  const issues = await pages(call, 'repos/' + repository + '/issues?state=all&creator=github-actions%5Bbot%5D');
  let errors = 0;
  for (const spec of monitors) {
    const [repo, file, event] = spec;
    const key = repo + '/' + file;
    try {
      const base = 'repos/' + owner + '/' + repo + '/actions/workflows/' + file;
      const branch = repo === 'DUMB_docs' ? 'master' : 'dev';
      const { workflow_runs: runs } = await call(base + '/runs?event=' + event + '&branch=' + branch + '&per_page=20');
      const plan = incidentPlan(spec, runs, issues, now);
      if (!plan) { report(key + ': no change'); continue; }
      const [path, body] = plan;
      const method = body.title ? 'POST' : 'PATCH';
      if (apply) await call(path, { method, body });
      report(key + ': ' + (apply ? '' : 'would ') + (body.title ? 'create' : body.state ? 'close' : 'refresh'));
    } catch (error) {
      if (error.status === 404 && error.message.endsWith('/runs')) {
        report(key + ': workflow unavailable; no changes');
        continue;
      }
      report(key + ': unable to reconcile; check workflow availability and permissions');
      errors++;
    }
  }
  if (errors) throw Error('Incomplete maintenance checks: ' + errors);
}

function report(line) {
  console.log(line);
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, line + '\n\n');
}

export async function readVoteReport(token, apply, call = request, warn = report) {
  try {
    return await featureVotes(path => call(path, { token }));
  } catch (error) {
    if (!token || apply || ![401, 403].includes(error.status)) throw error;
    warn('Authenticated issue read rejected (' + error.status + '). Retrying the public report without credentials.');
    // Restart from the first page. Never mix partial results or make a
    // project mutation from the fallback. The board query still uses auth.
    return featureVotes(call);
  }
}

async function main() {
  const [command, flag] = process.argv.slice(2);
  const apply = flag === '--apply';
  if (apply && (process.env.GITHUB_REPOSITORY !== repository || process.env.GITHUB_REF !== 'refs/heads/dev' ||
      !['workflow_dispatch', 'schedule'].includes(process.env.GITHUB_EVENT_NAME))) throw Error('Untrusted write context');
  if (command === 'maintenance') {
    // Anonymous reads of public companion repos avoid granting cross-repo write credentials.
    return reconcile((path, options) => request(path, { ...options,
      token: path.startsWith('repos/' + repository + '/') ? process.env.GH_TOKEN : undefined,
    }), apply, report);
  }
  if (command !== 'votes') throw Error('Expected votes or maintenance');
  // Anonymous reads share a small IP-based quota with unrelated hosted jobs.
  // Use the existing project credential only for the two fixed public issue
  // lists and the board. Without it, retain the local report-only path.
  const token = process.env.PROJECT_VOTES_TOKEN;
  const votes = await readVoteReport(token, apply);
  for (const [key, count] of [...votes].sort((a, b) => b[1] - a[1])) report(key + ': ' + count);
  if (!token) {
    report('Report only: PROJECT_VOTES_TOKEN not configured. No project changes.');
    return;
  }
  const result = await syncVotes(votes, async (query, variables) => {
    const response = await request('graphql', { token, method: 'POST', body: { query, variables } });
    if (response.errors?.length || !response.data) throw Error('Project request failed; check access and schema');
    return response.data;
  }, apply);
  report((apply ? 'Updated: ' : 'Would update: ') + result.changes);
  if (result.missing.length) report('Not on active board: ' + result.missing.join(', '));
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) await main();
