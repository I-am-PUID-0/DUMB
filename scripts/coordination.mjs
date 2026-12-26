// Collect public metadata only. No fork checkout, artifacts, titles or PR-supplied URLs.
import { createHash } from 'node:crypto';
import { request } from './community.mjs';
import { requirements } from './coordination-requirements.mjs';

export const owner = 'I-am-PUID-0';
export const bases = { DUMB: 'dev', dmbdb: 'dev', DUMB_docs: 'master' };
const limits = { Low: 0, Medium: 1, High: 2, Critical: 3 };
const key = item => item.repo + '#' + item.number;
const ref = /^(DUMB|dmbdb|DUMB_docs)#[1-9]\d*$/;

// The plan is owner-reviewed public copy, never an issue/comment export.
// Reject links, mentions, coordinates, long identifiers and control characters.
// This is a format guard, not a substitute for reviewing text before publication.
const publicSummary = value => typeof value === 'string' && value.trim() && value.length <= 850 &&
  /^[a-zA-Z0-9][a-zA-Z0-9 ,;:()#_.-]*$/.test(value) &&
  !/(?:\.\w|\d{7}|gh[pousr]_|github_pat_)/i.test(value);

export function configuration(env) {
  const actors = new Set([env.GITHUB_REPOSITORY_OWNER_ID, ...(env.COORDINATION_ACTORS || '').split(',')].filter(Boolean));
  if (!actors.size || [...actors].some(id => !/^[1-9]\d*$/.test(id))) throw Error('Expected numeric participant IDs');
  let plan;
  try { plan = JSON.parse(env.COORDINATION_PLAN || '{}'); }
  catch { throw Error('Invalid coordination plan JSON'); }
  if (!plan || typeof plan !== 'object' || Array.isArray(plan)) throw Error('Invalid coordination plan');
  for (const [anchor, entry] of Object.entries(plan)) {
    if (!ref.test(anchor) || !entry || !Object.hasOwn(limits, entry.risk) ||
        !['scope', 'component', 'acceptance', 'dependencies'].every(k => publicSummary(entry[k])) ||
        !Array.isArray(entry.prs) || !entry.prs.every(p => ref.test(p))) throw Error('Invalid coordination plan');
  }
  return { actors, plan, maintainer: env.GITHUB_REPOSITORY_OWNER_ID };
}

export function references(pr) {
  const links = new Set();
  for (const line of (pr.body || '').split(/\r?\n/)) {
    const match = /^Refs:?\s+(?:I-am-PUID-0\/(DUMB|dmbdb|DUMB_docs))?#([1-9]\d*)\b/i.exec(line);
    if (match) {
      const repo = match[1] ? Object.keys(bases).find(r => r.toLowerCase() === match[1].toLowerCase()) : pr.repo;
      links.add(repo + '#' + match[2]);
    }
  }
  return links;
}

function text(value) {
  // Prevent spreadsheet formulas, links, mentions, hidden controls and Markdown.
  return value?.replace(/\S*(?:https?:|www\.|@|\.\w{2,})\S*/gi, ' ')
    .replace(/[^a-zA-Z0-9_() /,:#-]/g, ' ').trim().replace(/^-+/, '').trim().slice(0, 180);
}

function claimState(comments, actors) {
  const active = new Map();
  let changed = 0, source = 0;
  // Only an actual transition can invalidate the reviewed set of claims.
  const observe = row => {
    changed = Math.max(changed, Date.parse(row.updated_at));
    if (Number.isSafeInteger(row.id) && row.id > 0) source = Math.max(source, row.id);
  };
  for (const row of comments) {
    if (row.user?.type !== 'User' || !actors.has(String(row.user.id)) || typeof row.body !== 'string') continue;
    const lines = row.body.trim().split(/\r?\n/);
    if (/^Release claim$/i.test(lines[0]) && lines.length === 1) {
      if (active.delete(row.user.id)) observe(row);
      continue;
    }
    const match = /^Claim: (.+)$/i.exec(lines[0]);
    if (!match || !text(match[1])) continue;
    const data = { user: row.user, scope: text(match[1]) };
    // A permalink identifies immutable scope only for an unedited comment.
    // Keep this reference internal; never copy it to the project.
    if (Number.isSafeInteger(row.id) && row.id > 0 && row.created_at === row.updated_at &&
        Number.isFinite(Date.parse(row.created_at))) data.commentId = row.id;
    for (const line of lines.slice(1)) {
      const pair = /^(Component|Repositories|Acceptance|Dependencies): (.+)$/i.exec(line);
      if (pair) data[pair[1].toLowerCase()] = text(pair[2]);
    }
    active.set(row.user.id, data);
    observe(row);
  }
  return { active, changed, source };
}

export function claims(comments, actors) {
  return claimState(comments, actors).active;
}

function riskOf(pr) {
  if (pr.files.length >= 100 || !pr.files.length) return 'Critical';
  if (pr.files.some(f => /auth|oauth|oidc|credential|security|secret|\.github\/workflows|migration|backup|permission|token/i.test(f))) return 'Critical';
  if (pr.files.some(f => /setup|start|arrangement|config|process|health|docker|install|updat|proxy|lifecycle|release/i.test(f))) return 'High';
  return pr.files.every(f => /\.md$/i.test(f)) ? 'Low' : 'Medium';
}

const higher = (a, b) => limits[a] >= limits[b] ? a : b;

export function assemble(issues, prs, config) {
  const groups = new Map(), assignments = new Map();
  for (const [anchor, entry] of Object.entries(config.plan)) {
    for (const id of entry.prs) {
      if (assignments.has(id)) throw Error('A PR cannot have multiple primary work items');
      assignments.set(id, anchor);
    }
  }
  for (const issue of issues) {
    const plan = config.plan[key(issue)];
    const history = claimState(issue.discussion, config.actors);
    const { active } = history;
    const brief = requirements(issue, config.maintainer, history);
    if (plan || active.size || brief) {
      groups.set(key(issue), { issue, plan, active, prs: [], requirements: brief });
    }
  }
  for (const pr of prs) {
    const pinned = assignments.get(key(pr));
    // A PR placeholder reserves scope only until a real issue is supplied.
    const placeholder = pinned && prs.find(p => key(p) === pinned);
    const ids = pinned && !placeholder ? [pinned] : [...references(placeholder || pr)];
    // Unrelated references do not let someone take over another person's work.
    const anchor = issues.find(issue => ids.length === 1 && ids.includes(key(issue)) &&
      // Incomplete discussion means association is unknown. Defer this group,
      // rather than invent a new standalone claim or retiring the prior one.
      (issue.incomplete || issue.user.id === pr.user.id || String(pr.user.id) === config.maintainer ||
       groups.get(key(issue))?.active.has(pr.user.id) || (pinned && !placeholder)));
    const track = anchor || placeholder || pr;
    const id = key(track);
    if (!groups.has(id)) groups.set(id, { issue: track, plan: config.plan[id], active: new Map(), prs: [] });
    const group = groups.get(id);
    // A named plan on the issue wins. Otherwise migrate its linked PR's
    // configured plan, including into an existing claim group.
    if (anchor && placeholder && !group.plan) group.plan = config.plan[pinned];
    group.prs.push(pr);
  }

  const byPath = new Map();
  for (const [id, group] of groups) {
    group.collisions = new Set();
    for (const pr of group.prs) {
      for (const file of pr.files) {
        const path = pr.repo + '/' + file;
        if (!byPath.has(path)) byPath.set(path, new Set());
        byPath.get(path).add(id);
      }
    }
  }
  for (const matches of byPath.values()) {
    for (const id of matches) for (const other of matches) {
      if (id !== other) groups.get(id).collisions.add(other);
    }
  }
  return groups;
}

export function record(group) {
  const { issue, plan, active, prs, collisions } = group;
  const people = [...active.values()].map(c => c.user).concat(prs.map(p => p.user));
  const first = [...active.values()][0];
  const risk = prs.reduce((r, p) => higher(r, riskOf(p)), plan?.risk || (prs.length ? 'Low' : 'High'));
  const repos = new Set([issue.repo, ...prs.map(p => p.repo), ...(first?.repositories || '').split(/[, ]+/).filter(r => Object.hasOwn(bases, r))]);
  // Keep the issue as the place to find the people and their original wording.
  // Never redistribute account names or free-form claim text to the board.
  const contributors = new Set(people.map(u => u.id));
  const role = contributors.size > 1 ? 'Multiple contributors' :
    people[0]?.login === owner ? 'Maintainer' : people.length ? 'Contributor' : 'Unclaimed';
  const drafts = prs.some(p => p.draft);
  const revision = prs.map(p => key(p) + ':' + p.head.sha + '/' + p.base?.sha + (p.unavailable ? ':stale' : '')).sort();
  if (active.size) {
    const claims = [...active.values()].map(c => [c.user.id, c.scope, c.component, c.repositories,
      c.acceptance, c.dependencies]).sort((a, b) => a[0] - b[0]);
    revision.push('claims:' + createHash('sha256').update(JSON.stringify(claims)).digest('hex').slice(0, 20));
  }
  if (plan) revision.push('plan:' + JSON.stringify(plan));
  if (group.requirements) revision.push('brief:' + group.requirements.digest,
    'decision:' + (group.requirements.decision || ''));
  const stage = prs.some(p => p.unavailable) ? 'Recheck' : issue.pull_request ? 'Needs issue' : contributors.size > 1 || collisions.size ? 'Overlap' :
    drafts ? 'Draft' : prs.length ? 'Review' : active.size ? 'Claimed' : 'Planning';
  const bounded = value => value.length <= 850 ? value : value.slice(0, 830) + ' (truncated)';
  return {
    Contributor: role,
    Coordination: stage,
    'Work scope': plan?.scope || (first ? 'See claim on ' + key(issue) : key(issue)),
    Component: plan?.component || issue.repo,
    'Affected repositories': [...repos].sort().join(', '),
    'Acceptance criteria': plan?.acceptance || 'Confirm on the tracking issue',
    Dependencies: plan?.dependencies || 'Check before starting',
    Risk: risk,
    'Active PRs': bounded(prs.map(key).join(', ')) || 'None',
    'Potential overlap': bounded([...collisions].sort().join(', ')) || (contributors.size > 1 ? 'Multiple contributors' : 'None'),
    'Hosted CI': bounded(prs.map(p => key(p) + ': ' + p.ci).join('; ')) || 'Not run',
    Revision: createHash('sha256').update(JSON.stringify(revision)).digest('hex'),
  };
}

// Only the issue author's own invited work may advance their open issue.
// An owner-managed delivery stage, manual move or mixed authorship always wins.
export function progress(group, previous, current, maintainer) {
  const { issue, active, prs } = group;
  if (issue.pull_request || String(issue.user.id) === maintainer || !current ||
      issue.labels.some(l => ['Merged to dev', 'Available in dev image', 'Pushed to Dev Branch'].includes(l.name))) return;
  const prior = /^(Todo|Backlog|In progress)>(In progress|In review)$/.exec(previous || '');
  if (previous && (!prior || prior[2] !== current)) return;
  if (!prior && !['Todo', 'Backlog', 'In progress'].includes(current)) return;
  if (prs.some(p => p.user.id !== issue.user.id) || [...active.keys()].some(id => id !== issue.user.id)) return;
  const base = prior?.[1] || current;
  const next = prs.length && prs.every(p => !p.draft) ? 'In review' :
    prs.length || active.size ? 'In progress' : base;
  if (current !== next) return { status: next, marker: next === base ? '' : base + '>' + next };
}

async function collect(get, path, pages = Infinity) {
  const all = [];
  for (let page = 1; ; page++) {
    const rows = await get(path + (path.includes('?') ? '&' : '?') + 'per_page=100&page=' + page);
    if (!Array.isArray(rows)) throw Error('Expected a list');
    all.push(...rows);
    if (rows.length < 100) return all;
    if (page >= pages) throw Error('Page budget exceeded');
  }
}

export function ciResult(runs, pr) {
  const run = runs.find(r => r.event === 'pull_request' && r.head_sha === pr.head.sha &&
    r.head_repository?.id === pr.head.repo?.id && r.head_branch === pr.head.ref &&
    r.pull_requests?.some(link => link.number === pr.number &&
      link.base?.repo?.id === pr.base.repo.id && link.base.ref === pr.base.ref && link.base.sha === pr.base.sha));
  if (!run) return runs.length ? 'Unattributed' : 'Not run';
  return run.conclusion || run.status || 'Not run';
}

// GitHub may not advance the issue timestamp on a discussion edit. Verify
// the actual publication and claims immediately before a positive display.
export async function discussionUnchanged(issue, get) {
  if (!Object.hasOwn(bases, issue.repo) || !Number.isSafeInteger(issue.number) ||
      issue.number < 1 || issue.incomplete || issue.pull_request) return false;
  const path = 'repos/' + owner + '/' + issue.repo + '/issues/' + issue.number + '/comments';
  const signature = rows => JSON.stringify(rows.map(row =>
    [row.id, row.user?.id, row.user?.type, row.created_at, row.updated_at, row.body]));
  try {
    const rows = await collect(get, path, 4);
    return rows.length === issue.comments && signature(rows) === signature(issue.discussion);
  } catch { return false; }
}

export async function discover(config, get = path => request(path, { token: process.env.PROJECT_VOTES_TOKEN })) {
  const issues = [], prs = [], snapshots = new Map();
  for (const [repo, branch] of Object.entries(bases)) {
    const root = 'repos/' + owner + '/' + repo;
    for (const issue of await collect(get, root + '/issues?state=open')) {
      if (issue.pull_request) continue;
      // A long or temporarily unavailable discussion is not a release.
      // Preserve its existing claims rather than inferring abandonment.
      let discussion = [], incomplete = false;
      if (issue.comments) {
        try {
          if (issue.comments > 300) throw Error('Review long discussion manually');
          discussion = await collect(get, root + '/issues/' + issue.number + '/comments', 4);
          incomplete = discussion.length !== issue.comments;
        } catch { incomplete = true; }
      }
      issues.push({ ...issue, repo, discussion, incomplete });
    }
    for (const pr of await collect(get, root + '/pulls?state=open&base=' + branch)) {
      snapshots.set(pr.node_id, { ...pr, repo, pull_request: true });
      if (!config.actors.has(String(pr.user.id)) || pr.user.type !== 'User') continue;
      const url = root + '/pulls/' + pr.number;
      let latest = pr;
      try {
        const files = await collect(get, url + '/files');
        latest = await get(url);
        if (pr.head.sha !== latest.head.sha || latest.base?.sha !== pr.base?.sha || latest.state !== 'open' || latest.base.ref !== branch) throw Error('PR changed during collection');
        if (files.length !== latest.changed_files) throw Error('Incomplete file list');
        const workflow = repo === 'DUMB_docs' ? 'deploy.yml' : 'ci.yml';
        const runs = await get(root + '/actions/workflows/' + workflow + '/runs?event=pull_request&head_sha=' + latest.head.sha);
        prs.push({ ...latest, pull_request: true, repo, files: files.flatMap(f => [f.filename, f.previous_filename].filter(Boolean)),
          ci: ciResult(runs.workflow_runs, latest) });
      } catch {
        prs.push({ ...latest, pull_request: true, repo, files: [], unavailable: true, ci: 'Unavailable' });
      }
    }
  }
  for (const pr of prs) snapshots.set(pr.node_id, pr);
  const groups = assemble(issues, prs, config);
  if (prs.some(p => p.unavailable)) {
    for (const entry of groups.values()) entry.collisions.add('Incomplete comparison');
  }
  const orphan = async (repo, number, id) => {
    if (!Object.hasOwn(bases, repo) || !Number.isSafeInteger(number) || number < 1) return;
    const pr = await get('repos/' + owner + '/' + repo + '/pulls/' + number);
    if (pr.node_id !== id || pr.state !== 'open' ||
        (pr.base.ref === bases[repo] && config.actors.has(String(pr.user.id)))) return;
    return { ...pr, repo, pull_request: true };
  };
  return { issues, groups, snapshots, orphan };
}
