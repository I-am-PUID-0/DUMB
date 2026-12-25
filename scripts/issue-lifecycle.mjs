// Native issue state and labels use the repository token. The separate
// delivery-board job maps these labels to custom project-only stages.
import { execFileSync, spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const legacy = 'Pushed to Dev Branch';
const merged = 'Merged to dev';
const available = 'Available in dev image';
const has = (issue, label) => issue.labels.nodes.some(item => item.name === label);
const run = (cmd, ...args) => execFileSync(cmd, args, { encoding: 'utf8' }).trim();
const git = (...args) => run('git', ...args);
const api = (...args) => run('gh', 'api', ...args);

export function readyIssues(log) {
  const ready = new Map();
  // git log returns newest first. Only accept complete, local issue trailers.
  for (const line of log.split('\n')) {
    const match = /^(?:([a-f0-9]{40}) )?(\d+) (#\d+(?:,#\d+)*)$/.exec(line);
    if (!match) continue;
    for (const ref of match[3].split(',')) {
      const number = Number(ref.slice(1));
      if (number && !ready.has(number)) {
        ready.set(number, { sha: match[1], at: Number(match[2]) * 1000 });
      }
    }
  }
  return ready;
}

export function transition(mode, issue, readyAt, confirmed = false) {
  if (issue.state !== 'OPEN') return;
  const status = issue.status?.name;
  const reopened = issue.timelineItems.nodes[0]?.createdAt;
  if (!readyAt || Date.parse(issue.createdAt) > readyAt || Date.parse(reopened) >= readyAt) return;
  if (!['In progress', 'In review'].includes(status)) return;
  if (mode === 'review' && status === 'In progress') return 'In review';
  if (mode === 'merge' || mode === 'dev') return 'In review';
  if (mode === 'master' && status === 'In review' &&
      (confirmed || ((has(issue, available) || has(issue, legacy)) && !has(issue, merged)))) return 'Done';
}

function rangeIssues(range) {
  return readyIssues(git('log', '--no-merges', '--topo-order',
    '--format=%H %ct %(trailers:key=Issue-ready,valueonly,separator=%x2C)', range));
}

// Ignore older delivery events when dev contains a follow-up for the same issue.
export function withoutFollowups(candidates, later) {
  return new Map([...candidates].filter(([number]) => !later.has(number)));
}

export function reviewIssues(body) {
  // Refs alone are deliberately insufficient. The maintainer identifies
  // completing PRs using the same standalone lines as the squash trailer.
  const numbers = new Set();
  for (const line of body.split(/\r?\n/)) {
    const match = /^Issue-ready: #([1-9]\d{0,8})$/.exec(line);
    if (match) numbers.add(Number(match[1]));
  }
  return numbers;
}

function mergeIssues() {
  const { GITHUB_EVENT_NAME, BEFORE_SHA } = process.env;
  const before = GITHUB_EVENT_NAME === 'push' ? BEFORE_SHA : git('rev-parse', 'refs/tags/dev-build^{commit}');
  if (!/^[a-f0-9]{40}$/.test(before)) throw Error('Invalid merge baseline');
  git('merge-base', '--is-ancestor', before, 'HEAD');
  const candidates = rangeIssues(before + '..HEAD');
  // Replays must not demote work already included in a newer published image.
  const undelivered = rangeIssues('refs/tags/dev-build..HEAD');
  const pending = new Map([...candidates].filter(([n]) => undelivered.has(n)));
  return withoutFollowups(pending, rangeIssues('HEAD..refs/remotes/origin/dev'));
}

function publishedIssues(branch, version) {
  if (!['dev', 'master'].includes(branch)) throw Error('Unexpected publication branch');
  if (branch === 'master') {
    if (!/^\d+\.\d+\.\d+$/.test(version) ||
        git('rev-parse', 'refs/tags/' + version + '^{commit}') !== git('rev-parse', 'HEAD') ||
        api('repos/{owner}/{repo}/releases/tags/' + version, '--jq', '.draft or .prerelease') !== 'false') {
      throw Error('Expected a published stable release at the built commit');
    }
  }
  const base = git('describe', '--tags', '--abbrev=0', '--match', '[0-9]*.[0-9]*.[0-9]*', 'HEAD^');
  if (!/^\d+\.\d+\.\d+$/.test(base)) throw Error('Unexpected release baseline');
  return withoutFollowups(rangeIssues(base + '..HEAD'), rangeIssues('HEAD..refs/remotes/origin/dev'));
}

function notifyPublication(endpoint, mode, readyAt, request, sha) {
  const { GITHUB_SERVER_URL, GITHUB_REPOSITORY, GITHUB_RUN_ID, DEV_VERSION, RELEASE_VERSION } = process.env;
  const repo = GITHUB_SERVER_URL + '/' + GITHUB_REPOSITORY;
  let key, message;
  if (mode === 'dev') {
    if (!/^\d+\.\d+\.\d+-dev\.\d+$/.test(DEV_VERSION) || !/^\d+$/.test(GITHUB_RUN_ID)) {
      throw Error('Expected a development image version and workflow run');
    }
    // A later image can contain the same ready commit. Notify once per fix.
    key = 'dev:' + (sha ? 'sha:' + sha : readyAt);
    message = '🧪 This change is ready to test in the [DUMB ' + DEV_VERSION +
      ' development image](' + repo + '/actions/runs/' + GITHUB_RUN_ID +
      '). Please try `ghcr.io/' + GITHUB_REPOSITORY.toLowerCase() +
      ':dev` and share your feedback here before the stable release.';
  } else {
    // publishedIssues already verified the tag, commit and published release.
    key = 'stable:' + RELEASE_VERSION;
    message = '✅ This change is included in [DUMB v' + RELEASE_VERSION +
      '](' + repo + '/releases/tag/' + RELEASE_VERSION + '). Thank you for your contribution!';
  }

  // Image workflows are serialized. Check all pages on retry, including if
  // GitHub accepted a comment but the following status mutation failed.
  const marker = '<!-- dumb:publication:' + key + ' -->';
  if (mode === 'dev' ? !alreadyTestable(endpoint, readyAt, request, sha) : !published(endpoint, marker, request)) {
    request(endpoint + '/comments', '-f', 'body=' + message + '\n\n' + marker);
  }
}

function published(endpoint, marker, request) {
  const filter = '.[] | select(.user.login == "github-actions[bot]" and ' +
    '(.body | endswith(' + JSON.stringify(marker) + '))) | .id';
  return Boolean(request(endpoint + '/comments?per_page=100', '--paginate', '--jq', filter));
}

function includesFix(fix, announced) {
  const result = spawnSync('git', ['merge-base', '--is-ancestor', fix, announced], { timeout: 10000 });
  if (result.status === 0) return true;
  if (result.status === 1) return false;
  throw Error('Cannot verify published fix ancestry');
}

// The original publisher used a timestamp only. Accept an exact legacy
// match only for commits predating this workflow. Never order by wall time.
export function coveredBy(receipts, at, sha, contains = includesFix,
  predatesMigration = commit => !git('ls-tree', commit, '--', '.github/workflows/delivery-stages.yml')) {
  for (const receipt of receipts) {
    if (receipt === String(at) && (!sha || predatesMigration(sha))) return true;
    const match = /^sha:([0-9a-f]{40})$/.exec(receipt);
    if (sha && match && (match[1] === sha || contains(sha, match[1]))) return true;
  }
  return false;
}

function alreadyTestable(endpoint, readyAt, request, sha) {
  const filter = '.[] | select(.user.login == "github-actions[bot]") | ' +
    '(.body // "") | capture("<!-- dumb:publication:dev:(?<ref>sha:[0-9a-f]{40}|[0-9]+) -->$") | .ref';
  const refs = request(endpoint + '/comments?per_page=100', '--paginate', '--jq', filter);
  return coveredBy(refs.split('\n'), readyAt, sha);
}

// Explicit label removal takes precedence over automatic recovery. If the
// removal history is incomplete, leave addition to the maintainer instead.
function mayAddLabel(issue, label) {
  const history = issue?.removedLabels;
  return history?.pageInfo?.hasPreviousPage === false && Array.isArray(history.nodes) &&
    history.nodes.every(event => event?.label?.name && event.label.name.toLowerCase() !== label);
}

// Title conventions fill missing metadata only at intake. Never replace
// maintainer decisions or infer a category from unstructured issue text.
function classification(issue) {
  if (issue?.state !== 'OPEN' || ![undefined, 'Backlog', 'Todo'].includes(issue.status?.name) ||
      issue.timelineItems.nodes.length) return;
  const prefix = /^(?:\[(bug|feature|help)\]|((?:feat|fix)(?:\([a-z0-9_.-]+\))?|perf\([a-z0-9_.-]+\))!?:)\s+(.+)$/i;
  const match = prefix.exec(issue.title?.trim() || '');
  if (!match || prefix.test(match[3])) return;
  const kind = (match[1] || match[2]).split('(')[0].toLowerCase();
  const [label, type] = kind === 'help' ? ['question', null]
    : ['bug', 'fix'].includes(kind) ? ['bug', 'Bug'] : ['enhancement', 'Feature'];
  if (issue.issueType && issue.issueType.name !== type) return;
  if (!mayAddLabel(issue, label)) return;
  if (issue.labels.nodes.some(item => item.name !== label)) return;
  return { label: issue.labels.nodes.length ? null : label, type: issue.issueType ? null : type };
}

function labelsOf(issue) {
  return new Set(issue.labels.nodes.map(item => item.name.toLowerCase()));
}

function votingEligible(issue) {
  if (issue?.state !== 'OPEN' || (issue.issueType && issue.issueType.name !== 'Feature')) return false;
  if (/^(?:\[(?:bug|help)\]|fix(?:\([^)]*\))?!?:)/i.test(issue.title?.trim() || '')) return false;
  const labels = labelsOf(issue);
  return !['bug', 'question', 'invalid', 'duplicate', 'wontfix'].some(label => labels.has(label)) &&
    (issue.issueType?.name === 'Feature' || labels.has('enhancement'));
}

function completeClassification(issue, read, endpoint, request, mode) {
  // Never infer from a title on replay. A confirmed type can still
  // recover if its first label write failed after a successful type write.
  const expected = mode === 'intake' && process.env.GITHUB_RUN_ATTEMPT === '1'
    ? classification(issue) : null;
  const typedLabel = row => {
    if (row?.state !== 'OPEN') return;
    if (row.issueType?.name === 'Feature' && votingEligible(row) &&
        !labelsOf(row).has('enhancement') && mayAddLabel(row, 'enhancement')) return 'enhancement';
    // A failed intake can leave Bug set but no label. Do not re-infer
    // type, add voting eligibility, or modify active or reopened triage.
    if (mode === 'intake' && row.issueType?.name === 'Bug' && !row.labels.nodes.length &&
        [undefined, 'Backlog', 'Todo'].includes(row.status?.name) && !row.timelineItems.nodes.length &&
        mayAddLabel(row, 'bug')) return 'bug';
  };
  const repair = typedLabel(issue);
  if (!repair && !expected?.label && !expected?.type) return issue;
  // Assignment can race triage. Recheck before each write and send only
  // the missing type or an additive label, never a full set of labels.
  let current = read().issue;
  if (current?.title !== issue.title) return current;
  if (expected?.type && classification(current)?.type === expected.type) {
    request(endpoint, '-X', 'PATCH', '-f', 'type=' + expected.type);
    current = read().issue;
  }
  if (current?.title !== issue.title) return current;
  const label = typedLabel(current) || (expected?.label && classification(current)?.label);
  if (label && (label === expected?.label || label === repair)) {
    request(endpoint + '/labels', '-f', 'labels[]=' + label);
    current = read().issue;
  }
  return current;
}

function votingHint(read, endpoint, request) {
  // The opening post owns the count. Never edit its text or trust a
  // contributor's own copy of the marker. Intake jobs serialize by issue.
  const marker = '<!-- dumb:community-voting -->';
  const comments = endpoint + '/comments';
  const existing = request(comments + '?per_page=100', '--paginate', '--jq',
    '.[] | select(.user.login == "github-actions[bot]") | .body | @json');
  if (existing.split('\n').some(line => line && JSON.parse(line).endsWith(marker))) return;
  const current = read().issue;
  if (votingEligible(current) && labelsOf(current).has('enhancement')) {
    request(comments, '-f', 'body=Interested in this feature? Please add a thumbs-up reaction to the ' +
      '**opening post** instead of a +1 reply. [Community requests](https://github.com/users/I-am-PUID-0/projects/7/views/7) ' +
      'help prioritise work, but votes do not guarantee delivery.\n\n' + marker);
  }
}

export function update(mode, number, readyAt, request = api, sha) {
  const endpoint = 'repos/{owner}/{repo}/issues/' + number;
  const removals = ['intake', 'typed'].includes(mode) ? `removedLabels:timelineItems(last:100,itemTypes:[UNLABELED_EVENT]){
          nodes{... on UnlabeledEvent{label{name}}} pageInfo{hasPreviousPage}
        }` : '';
  const query = `query($owner:String!,$repo:String!,$number:Int!){
    repository(owner:$owner,name:$repo){
      planningStatuses(first:50){nodes{id name}}
      issue(number:$number){
        id state title issueType{name} createdAt status{name} labels(first:100){nodes{name}}
        ${removals}
        timelineItems(last:1,itemTypes:[REOPENED_EVENT]){nodes{... on ReopenedEvent{createdAt}}}
      }
    }
  }`;
  const read = () => JSON.parse(request('graphql', '-f', 'query=' + query,
    '-F', 'owner={owner}', '-F', 'repo={repo}', '-F', 'number=' + number)).data.repository;
  const { issue, planningStatuses } = read();
  if (!issue) throw Error('Not an issue: #' + number);
  if (['intake', 'typed', 'remind'].includes(mode)) {
    if (issue.state !== 'OPEN') return;
    if (mode === 'intake') {
      // Assignment can promote Backlog to Todo. Never reset active triage.
      request(endpoint + '/assignees', '-f', 'assignees[]=' + process.env.GITHUB_REPOSITORY_OWNER);
      if (!issue.issueType && !issue.labels.nodes.length &&
          (process.env.GITHUB_EVENT_NAME === 'workflow_dispatch' || Number(process.env.GITHUB_RUN_ATTEMPT) > 1)) {
        console.log('::warning::Issue intake did not infer a type on replay. Check the issue type and labels manually.');
      }
    }
    if (process.env.GITHUB_EVENT_NAME !== 'issues') return;
    if (mode === 'typed' && issue.issueType?.name !== 'Feature') return;
    const latest = mode === 'remind' ? issue : completeClassification(issue, read, endpoint, request, mode);
    if (votingEligible(latest) && labelsOf(latest).has('enhancement')) votingHint(read, endpoint, request);
    return;
  }
  const remove = label => request(endpoint + '/labels/' + encodeURIComponent(label), '-X', 'DELETE');
  const cleanClosed = () => {
    for (const label of [merged, available, legacy]) {
      const fresh = read().issue;
      if (fresh?.state !== 'CLOSED' || fresh.status?.name !== 'Done' ||
          !(Date.parse(fresh.createdAt) <= readyAt) || Date.parse(fresh.timelineItems.nodes[0]?.createdAt) >= readyAt) return;
      if (has(fresh, label)) remove(label);
    }
  };
  if (mode === 'master' && issue.state === 'CLOSED') return cleanClosed();
  // A previous dev publication may have been interrupted after adding its
  // label. Only an exact receipt can settle a conflicting pair on release.
  const confirmed = mode === 'master' && issue.status?.name === 'In review' &&
    (has(issue, merged) || !(has(issue, available) || has(issue, legacy))) &&
    alreadyTestable(endpoint, readyAt, request, sha);
  const target = transition(mode, issue, readyAt, confirmed);
  if (!target) return;
  const status = planningStatuses.nodes.find(item => item.name === target);
  if (!status) throw Error('Missing issue status: ' + target);
  // The dev-build tag belongs to Discord, which can fail independently of
  // image publication. An authenticated testing notice for this exact fix
  // supersedes a stale tag. A later ready commit has its own marker.
  // A confirmed notice is durable even when the subsequent label request
  // failed. Reconcile the desired labels without posting a second notice.
  const repair = mode === 'merge' && alreadyTestable(endpoint, readyAt, request, sha);
  const stage = repair ? 'dev' : mode;
  // Notify before advancing, so a failed post stays eligible for a retry.
  if (mode === 'dev' || mode === 'master') notifyPublication(endpoint, mode, readyAt, request, sha);
  const current = read().issue;
  if (current.status?.name !== issue.status?.name || transition(stage, current, readyAt, confirmed) !== target) return;
  const label = stage === 'merge' ? merged : stage === 'dev' ? available : null;
  if (label && !has(current, label)) request(endpoint + '/labels', '-f', 'labels[]=' + label);
  if (current.status.name !== target) {
    request('graphql', '-f', 'query=mutation($i:ID!,$s:ID!){setIssueStatus(input:{issueId:$i,statusId:$s}){clientMutationId}}',
      '-f', 'i=' + issue.id, '-f', 's=' + status.id);
  }
  if (target === 'Done') {
    // A successful mutation can precede read visibility. Never silently
    // report cleanup complete while the old open state is still visible.
    for (const delay of [0, 250, 1000, 2000]) {
      if (delay) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, delay);
      const fresh = read().issue;
      if (fresh?.state === 'CLOSED' && fresh.status?.name === 'Done') return cleanClosed();
      if (Date.parse(fresh?.timelineItems.nodes[0]?.createdAt) >= readyAt) return;
    }
    throw Error('Stable closure not confirmed; retry publication cleanup');
  }
  if (mode !== 'review') {
    for (const previous of [merged, available, legacy]) {
      if (previous !== label && has(current, previous)) remove(previous);
    }
  }
  console.log('#' + number + ' → ' + target);
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { ISSUE_NUMBER, GITHUB_REF_NAME, RELEASE_VERSION } = process.env;
  if (['intake', 'typed', 'remind'].includes(process.argv[2]) && /^[1-9]\d*$/.test(ISSUE_NUMBER)) {
    update(process.argv[2], Number(ISSUE_NUMBER));
  } else if (process.argv[2] === 'review') {
    // Only an owner-authored, same-repository PR can advance active work.
    const pr = JSON.parse(api('repos/{owner}/{repo}/pulls/' + process.env.PR_NUMBER));
    if (pr.state === 'open' && !pr.draft && pr.base.ref === 'dev' &&
        pr.user.login === process.env.GITHUB_REPOSITORY_OWNER &&
        pr.head.repo?.full_name === process.env.GITHUB_REPOSITORY) {
      for (const number of reviewIssues(pr.body || '')) update('review', number, Date.parse(pr.updated_at));
    }
  } else if (['publish', 'merge'].includes(process.argv[2])) {
    const merging = process.argv[2] === 'merge';
    if (merging && GITHUB_REF_NAME !== 'dev') throw Error('Expected dev integration branch');
    const changes = merging ? mergeIssues() : publishedIssues(GITHUB_REF_NAME, RELEASE_VERSION);
    for (const [number, { at, sha }] of changes) {
      try {
        update(merging ? 'merge' : GITHUB_REF_NAME, number, at, api, sha);
      } catch (error) {
        console.error('Failed to update #' + number, error.message);
        process.exitCode = 1;
      }
    }
  } else {
    throw Error('Expected intake with ISSUE_NUMBER or publish');
  }
}
