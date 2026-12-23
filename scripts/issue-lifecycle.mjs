// Projects auto-add and status sync are configured on the board, not via a PAT.
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const available = 'Pushed to Dev Branch';
const run = (cmd, ...args) => execFileSync(cmd, args, { encoding: 'utf8' }).trim();
const git = (...args) => run('git', ...args);
const api = (...args) => run('gh', 'api', ...args);

export function readyIssues(log) {
  const ready = new Map();
  // git log returns newest first. Only accept complete, local issue trailers.
  for (const line of log.split('\n')) {
    const match = /^(\d+) (#\d+(?:,#\d+)*)$/.exec(line);
    if (!match) continue;
    for (const ref of match[2].split(',')) {
      const number = Number(ref.slice(1));
      if (number && !ready.has(number)) ready.set(number, Number(match[1]) * 1000);
    }
  }
  return ready;
}

export function transition(mode, issue, readyAt) {
  if (issue.state !== 'OPEN') return;
  const status = issue.status?.name;
  const reopened = issue.timelineItems.nodes[0]?.createdAt;
  if (!readyAt || Date.parse(issue.createdAt) > readyAt || Date.parse(reopened) >= readyAt) return;
  if (mode === 'dev' && status === 'In progress') return 'In review';
  if (mode === 'master' && status === 'In review' &&
      issue.labels.nodes.some(label => label.name === available)) return 'Done';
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
  return readyIssues(git('log', '--no-merges',
    '--format=%ct %(trailers:key=Issue-ready,valueonly,separator=%x2C)', base + '..HEAD'));
}

export function update(mode, number, readyAt, request = api) {
  const endpoint = 'repos/{owner}/{repo}/issues/' + number;
  const query = `query($owner:String!,$repo:String!,$number:Int!){
    repository(owner:$owner,name:$repo){
      planningStatuses(first:50){nodes{id name}}
      issue(number:$number){
        id state createdAt status{name} labels(first:100){nodes{name}}
        timelineItems(last:1,itemTypes:[REOPENED_EVENT]){nodes{... on ReopenedEvent{createdAt}}}
      }
    }
  }`;
  const { issue, planningStatuses } = JSON.parse(request('graphql', '-f', 'query=' + query,
    '-F', 'owner={owner}', '-F', 'repo={repo}', '-F', 'number=' + number)).data.repository;
  if (!issue) throw Error('Not an issue: #' + number);
  if (mode === 'intake') {
    // GitHub may promote Backlog to Todo on assignment. There is no
    // conditional status write, so never reset a newer triage decision.
    if (issue.state === 'OPEN') {
      request(endpoint + '/assignees', '-f', 'assignees[]=' + process.env.GITHUB_REPOSITORY_OWNER);
    }
    return;
  }
  const target = transition(mode, issue, readyAt);
  if (!target) return;
  const status = planningStatuses.nodes.find(item => item.name === target);
  if (!status) throw Error('Missing issue status: ' + target);
  if (target === 'In review') request(endpoint + '/labels', '-f', 'labels[]=' + available);
  request('graphql', '-f', 'query=mutation($i:ID!,$s:ID!){setIssueStatus(input:{issueId:$i,statusId:$s}){clientMutationId}}',
    '-f', 'i=' + issue.id, '-f', 's=' + status.id);
  if (target === 'Done') request(endpoint + '/labels/' + encodeURIComponent(available), '-X', 'DELETE');
  console.log('#' + number + ' → ' + target);
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { ISSUE_NUMBER, GITHUB_REF_NAME, RELEASE_VERSION } = process.env;
  if (process.argv[2] === 'intake' && /^[1-9]\d*$/.test(ISSUE_NUMBER)) {
    update('intake', Number(ISSUE_NUMBER));
  } else if (process.argv[2] === 'publish') {
    for (const [number, readyAt] of publishedIssues(GITHUB_REF_NAME, RELEASE_VERSION)) {
      try {
        update(GITHUB_REF_NAME, number, readyAt);
      } catch (error) {
        console.error('Failed to update #' + number, error.message);
        process.exitCode = 1;
      }
    }
  } else {
    throw Error('Expected intake with ISSUE_NUMBER or publish');
  }
}
