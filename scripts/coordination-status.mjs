// Public metadata only. Each trusted default branch writes only its own open
// issues. No cross-repository credentials, artifacts, issue text or fork code.
import { createHash } from 'node:crypto';

const owner = 'I-am-PUID-0';
const branches = { DUMB: 'dev', dmbdb: 'dev', DUMB_docs: 'master' };
const statuses = new Set(['Backlog', 'Todo', 'In progress', 'In review']);
const positive = n => Number.isSafeInteger(n) && n > 0;
const title = 'DUMB coordination v1';
const digest = data => createHash('sha256').update(JSON.stringify(data)).digest('hex');
const root = repo => 'repos/' + owner + '/' + repo;

// Prefer the job's built-in token: anonymous requests share the hosted
// runner's IP quota. A repository token may be denied access to public
// companion metadata. Only those reads get one anonymous fallback.
export function localClient(repo, token, send = fetch) {
  if (!['dmbdb', 'DUMB_docs'].includes(repo) || !token) throw Error('Expected local issue credentials');
  async function request(path, status) {
    const [, source, family] = /^repos\/I-am-PUID-0\/(DUMB|dmbdb|DUMB_docs)\/(actions|branches|check-runs|issues|pulls)\//.exec(path) || [];
    const write = status !== undefined;
    if (!family || path.includes('..') || (write && (source !== repo || !statuses.has(status) ||
        !/^issues\/[1-9]\d*$/.test(path.slice(root(repo).length + 1))))) throw Error('Unexpected coordination request');
    const method = write ? 'PATCH' : 'GET';
    const context = 'GitHub ' + method + ' ' + family;
    const attempt = async authenticated => {
      try {
        return await send('https://api.github.com/' + path, {
          method, redirect: 'error', signal: AbortSignal.timeout(20000),
          headers: { Accept: 'application/vnd.github+json', ...(authenticated && { Authorization: 'Bearer ' + token }),
            ...(write && { 'Content-Type': 'application/json' }) },
          ...(write && { body: JSON.stringify({ status }) }),
        });
      } catch {
        throw Error(context + ' request failed');
      }
    };
    let response = await attempt(true);
    if (!write && source !== repo && [403, 404].includes(response.status)) {
      await response.body?.cancel();
      response = await attempt(false);
    }
    if (!response.ok) {
      const remaining = response.headers.get('x-ratelimit-remaining');
      const quota = /^\d+$/.test(remaining) ? ', remaining=' + remaining : '';
      throw Error(context + ' failed (' + response.status + quota + ')');
    }
    try { return await response.json(); }
    catch { throw Error(context + ' returned invalid JSON'); }
  }
  return { get: path => request(path), patch: (path, status) => request(path, status) };
}

// One bounded annotation avoids per-step annotation limits. All URLs below
// are built locally, never taken from the public payload.
export function publish(rows, log = console.log) {
  const message = Buffer.from(JSON.stringify(rows)).toString('base64url');
  if (message.length > 40000) throw Error('Coordination batch too large');
  log('::notice title=' + title + '::coord-v1:' + message);
}

export async function readBatch(repo, get, now = Date.now(), unavailable = () => {}) {
  if (!Object.hasOwn(branches, repo)) throw Error('Unexpected source');
  const branch = branches[repo];
  const jobName = repo === 'DUMB' ? 'register' : 'status';
  const file = 'coordination-' + jobName + '.yml';
  const api = root(repo);
  const path = api + '/actions/workflows/' + file + '/runs?branch=' + branch + '&per_page=20';
  const trusted = async () => (await get(path)).workflow_runs.filter(r =>
    ['schedule', 'workflow_dispatch'].includes(r.event));
  const runs = await trusted();
  if (repo === 'DUMB') {
    // Proposals are live instructions. Never consider an earlier run.
    return readRun(runs[0], { api, get, branch, file, jobName, now, trusted, repo });
  }
  // Receipts are historical evidence, not instructions. Keep a bounded
  // history even if a subsequent run had nothing to do. The register
  // also requires the precise issue revision, intent and target to match.
  const rows = [];
  for (const run of runs.slice(0, 8)) {
    // Only the DUMB register consumes historical acknowledgements. Keep
    // successful rows even if one older run is unavailable. Never do this
    // for proposals: a failed current read must not enable an older order.
    try {
      rows.push(...await readRun(run, { api, get, branch, file, jobName, now, trusted, repo }));
    } catch {
      unavailable();
    }
  }
  return rows;
}

async function readRun(run, { api, get, branch, file, jobName, now, trusted, repo }) {
  const age = now - Date.parse(run?.created_at);
  if (!run || !(age >= 0 && age <= (repo === 'DUMB' ? 55 : 240) * 60000) || !positive(run.id) || run.run_attempt !== 1 ||
      run.path !== '.github/workflows/' + file || run.status !== 'completed' || run.conclusion !== 'success' ||
      run.head_branch !== branch || run.repository?.full_name !== owner + '/' + repo ||
      run.head_repository?.full_name !== run.repository.full_name ||
      run.actor?.login !== owner || run.triggering_actor?.login !== owner ||
      !/^[a-f0-9]{40}$/.test(run.head_sha)) return [];
  const { jobs } = await get(api + '/actions/runs/' + run.id + '/attempts/1/jobs');
  const [job, extra] = jobs.filter(j => j.name === jobName);
  if (extra || !positive(job?.id) || job.run_id !== run.id || job.run_attempt !== 1 ||
      job.conclusion !== 'success' || job.head_sha !== run.head_sha) return [];
  const check = await get(api + '/check-runs/' + job.id);
  if (!positive(run.check_suite_id) || check.app?.slug !== 'github-actions' ||
      check.check_suite?.id !== run.check_suite_id || check.head_sha !== run.head_sha ||
      check.name !== jobName || check.conclusion !== 'success') return [];
  const list = await get(api + '/check-runs/' + job.id + '/annotations?per_page=100');
  const [note, other] = list.filter(a => a.annotation_level === 'notice' && a.title === title && a.path === '.github');
  if (!note || other || !/^coord-v1:[a-zA-Z0-9_-]{1,40000}$/.test(note.message)) return [];
  const rows = JSON.parse(Buffer.from(note.message.slice('coord-v1:'.length), 'base64url').toString('utf8'));
  if (!Array.isArray(rows) || rows.length > 100) throw Error('Invalid coordination batch');
  if (!rows.length) return [];
  if (repo !== 'DUMB') {
    // Only accept evidence from the original successful attempt. A newer
    // branch head or a later no-op is not itself a revocation.
    const original = await get(api + '/actions/runs/' + run.id);
    return original.id === run.id && original.run_attempt === 1 && original.conclusion === 'success' &&
      original.status === 'completed' && original.head_sha === run.head_sha ? rows : [];
  }
  const head = await get(api + '/branches/' + branch);
  const [currentRun] = await trusted();
  if (head.commit.sha !== run.head_sha || currentRun?.id !== run.id || currentRun?.run_attempt !== 1 ||
      currentRun.status !== 'completed' || currentRun.conclusion !== 'success') return [];
  return rows;
}

const snapshot = (issue, comments, prs) => digest([issue.node_id, issue.updated_at,
  comments.map(c => [c.id, c.updated_at, c.body]),
  prs.map(p => [p.node_id, p.state, p.draft, p.head.sha, p.base.sha, p.updated_at, p.body])]);

export function proposal(group, before, after, origin, history) {
  const { issue, prs } = group;
  return { repo: issue.repo, number: issue.number, id: issue.node_id, author: issue.user.id,
    before, after, origin, history, pulls: prs.map(p => [p.repo, p.number]),
    snapshot: snapshot(issue, issue.discussion, prs) };
}

async function current(order, get) {
  const { repo, number, author, before, after, pulls, history } = order;
  if (typeof order.id !== 'string' || !order.id || !positive(number) || !positive(author) || !statuses.has(before) || !statuses.has(after) ||
      before === after || !Array.isArray(pulls) || pulls.length > 30 || !Array.isArray(history) ||
      history.length > 30) return;
  const path = root(repo) + '/issues/' + number;
  const issue = await get(path);
  const matches = row => row.node_id === order.id && row.state === 'open' && !row.pull_request &&
    row.user?.id === author && row.user.type === 'User' && row.user.login !== owner &&
    row.status?.name === before && !row.labels.some(l =>
      ['Merged to dev', 'Available in dev image', 'Pushed to Dev Branch'].includes(l.name) ||
      l.name.toLowerCase() === 'manual status');
  if (!matches(issue) || !Number.isSafeInteger(issue.comments) || issue.comments < 0 || issue.comments > 300) return;
  const comments = [];
  for (let i = 0; i < issue.comments; i += 100) {
    comments.push(...await get(path + '/comments?per_page=100&page=' + (1 + i / 100)));
  }
  if (comments.length !== issue.comments) return;
  const prs = [];
  for (const [source, n] of [...pulls, ...history]) {
    if (typeof source !== 'string' || !Object.hasOwn(branches, source) || !positive(n)) return;
    const pr = await get(root(source) + '/pulls/' + n);
    if (pr.number !== n || pr.base.repo.full_name !== owner + '/' + source || pr.base.ref !== branches[source]) return;
    if (prs.length < pulls.length) {
      if (pr.state !== 'open' || pr.user.id !== author) return;
      prs.push(pr);
    } else if (pr.state !== 'closed' || pr.merged !== false) return;
  }
  if (snapshot(issue, comments, prs) !== order.snapshot) return;
  const latest = await get(path);
  if (matches(latest) && latest.updated_at === issue.updated_at) return path;
}

export async function applyBatch(repo, rows, get, patch, warn = console.warn) {
  if (!['dmbdb', 'DUMB_docs'].includes(repo)) throw Error('Unexpected destination');
  const local = rows.filter(row => row?.repo === repo);
  const receipts = [];
  for (const row of local) {
    if (local.filter(other => other.number === row.number).length !== 1) continue;
    try {
      const path = await current(row, get);
      if (!path) continue;
      const saved = await patch(path, row.after);
      const now = await get(path);
      if (![saved, now].every(v => v.node_id === row.id && v.state === 'open' && !v.pull_request &&
          v.status?.name === row.after && v.updated_at && v.updated_at === saved.updated_at)) {
        throw Error('Native status not confirmed');
      }
      receipts.push({ id: row.id, origin: row.origin, updated: saved.updated_at, after: row.after });
    } catch {
      // A later error cannot invalidate earlier confirmed writes. Do not
      // repeat an ambiguous mutation or expose arbitrary response data.
      warn('::warning::Unconfirmed local issue ' + (positive(row.number) ? '#' + row.number : 'number') +
        '; compare native status with the register before recovery.');
    }
  }
  return receipts;
}

export function destination(env) {
  const repo = env.GITHUB_REPOSITORY?.split('/')[1];
  if (!['dmbdb', 'DUMB_docs'].includes(repo) || env.GITHUB_REPOSITORY !== owner + '/' + repo ||
      env.GITHUB_REF !== 'refs/heads/' + branches[repo] || env.GITHUB_ACTOR !== owner ||
      env.GITHUB_TRIGGERING_ACTOR !== owner || !['workflow_dispatch', 'schedule'].includes(env.GITHUB_EVENT_NAME) ||
      env.GITHUB_RUN_ATTEMPT !== '1' || !env.ISSUES_TOKEN) throw Error('Expected trusted status workflow');
  return repo;
}

if (import.meta.main) {
  const env = process.env;
  const repo = destination(env);
  const { get, patch } = localClient(repo, env.ISSUES_TOKEN);
  const rows = await readBatch('DUMB', get);
  const changes = await applyBatch(repo, rows, get, patch);
  publish(changes);
  console.log('Confirmed issue transitions: ' + changes.length);
}
