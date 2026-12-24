import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readyIssues, transition, update } from './issue-lifecycle.mjs';

const issue = (name, labels = []) => ({
  state: 'OPEN', status: name && { name }, createdAt: '2026-01-01T00:00:00Z',
  timelineItems: { nodes: [] }, labels: { nodes: labels.map(name => ({ name })) },
});
const ready = Date.parse('2026-01-02T00:00:00Z');

test('only local issue numbers in explicit trailers, newest wins', () => {
  assert.deepEqual([...readyIssues('30 #12,#13\n20 #12\n10 org/repo#9\n9 Refs #10\n8 #5 bad\n7 ')],
    [[12, 30000], [13, 30000]]);
});

test('intake only adds the owner, even if triage races assignment or a replay', t => {
  const env = { ...process.env, GITHUB_REPOSITORY_OWNER: 'owner' };
  t.mock.property(process, 'env', env);
  for (const status of [null, 'Draft', 'Backlog', 'Todo', 'In progress', 'In review']) {
    const current = issue(status);
    const calls = [];
    const request = (endpoint, ...args) => {
      if (endpoint === 'graphql' && args[1].startsWith('query=query(')) {
        return JSON.stringify({ data: { repository: { issue: current } } });
      }
      calls.push([endpoint, ...args]);
      current.status = { name: 'In progress' };
    };
    const add = ['repos/{owner}/{repo}/issues/12/assignees', '-f', 'assignees[]=owner'];
    update('intake', 12, undefined, request);
    update('intake', 12, undefined, request);
    assert.deepEqual(calls, [add, add]);
  }
});

test('intake rejects missing issues before assignment', () => {
  const request = endpoint => {
    assert.equal(endpoint, 'graphql');
    return JSON.stringify({ data: { repository: { issue: null } } });
  };
  assert.throws(() => update('intake', 12, undefined, request), /Not an issue: #12/);
});

test('intake propagates an assignment failure', () => {
  const failure = new Error('Assignment rejected');
  const request = endpoint => {
    if (endpoint === 'graphql') {
      return JSON.stringify({ data: { repository: { issue: issue('Backlog') } } });
    }
    assert.equal(endpoint, 'repos/{owner}/{repo}/issues/12/assignees');
    throw failure;
  };
  assert.throws(() => update('intake', 12, undefined, request), error => error === failure);
});

test('intake skips a closed issue', () => {
  const closed = { ...issue('Todo'), state: 'CLOSED' };
  const calls = [];
  update('intake', 12, undefined, (endpoint, ...args) => {
    calls.push(endpoint);
    assert.ok(args[1].startsWith('query=query('));
    return JSON.stringify({ data: { repository: { issue: closed } } });
  });
  assert.deepEqual(calls, ['graphql']);
});

test('only active work moves to review and only tested-channel work can close', () => {
  assert.equal(transition('dev', issue('In progress'), ready), 'In review');
  assert.equal(transition('dev', issue('Todo'), ready), undefined);
  assert.equal(transition('dev', issue('In review'), ready), undefined);
  assert.equal(transition('master', issue('In review'), ready), undefined);
  assert.equal(transition('master', issue('In progress'), ready), undefined);
  assert.equal(transition('master', issue('In review', ['Pushed to Dev Branch']), ready), 'Done');
});

test('old builds do not act on later or reopened issues', () => {
  const active = issue('In progress');
  assert.equal(transition('dev', active, 1), undefined);
  active.timelineItems.nodes.push({ createdAt: '2026-01-03T00:00:00Z' });
  assert.equal(transition('dev', active, ready), undefined);
  assert.equal(transition('dev', active, ready + 172800000), 'In review');
});

function publication(t, current) {
  t.mock.property(process, 'env', {
    ...process.env, GITHUB_SERVER_URL: 'https://github.com', GITHUB_REPOSITORY: 'Example/DUMB',
    GITHUB_RUN_ID: '456', DEV_VERSION: '1.2.3-dev.7', RELEASE_VERSION: '1.2.3',
  });
  const comments = [];
  const writes = [];
  const path = 'repos/{owner}/{repo}/issues/12';
  const request = (endpoint, ...args) => {
    if (endpoint === 'graphql' && args[1].startsWith('query=query(')) {
      const nodes = ['In review', 'Done'].map(name => ({ name, id: name }));
      return JSON.stringify({ data: { repository: { issue: current, planningStatuses: { nodes } } } });
    }
    if (endpoint === path + '/comments?per_page=100') {
      assert.deepEqual(args.slice(0, 2), ['--paginate', '--jq']);
      // Exercise the actual filter with the same JSON shape as a REST page.
      return execFileSync('jq', ['-r', args[2]], {
        input: JSON.stringify(comments), encoding: 'utf8',
      }).trim();
    }
    if (endpoint === path + '/comments') {
      assert.equal(args[0], '-f');
      assert.ok(args[1].startsWith('body='));
      comments.push({ id: comments.length + 1, user: { login: 'github-actions[bot]' }, body: args[1].slice(5) });
    } else {
      writes.push([endpoint, args.at(-1)]);
    }
  };
  return { comments, writes, request };
}

test('dev notifies once per ready change, not once per build or retry', t => {
  const { comments, writes, request } = publication(t, issue('In progress'));
  const marker = '<!-- dumb:publication:dev:' + ready + ' -->';
  comments.push({ id: 42, user: { login: 'someone' }, body: marker });
  update('dev', 12, ready, request);
  assert.ok(comments[1].body.includes('[DUMB 1.2.3-dev.7 development image](https://github.com/Example/DUMB/actions/runs/456)'));
  assert.ok(comments[1].body.includes('ghcr.io/example/dumb:dev'));
  assert.deepEqual(writes, [
    ['repos/{owner}/{repo}/issues/12/labels', 'labels[]=Pushed to Dev Branch'],
    ['graphql', 's=In review'],
  ]);
  process.env.DEV_VERSION = '1.2.3-dev.8';
  update('dev', 12, ready, request);
  assert.equal(comments.length, 2);
  update('dev', 12, ready + 1000, request);
  assert.equal(comments.length, 3);
});

test('stable links the exact tag once even if the status write fails and retries', t => {
  const current = issue('In review', ['Pushed to Dev Branch']);
  const { comments, writes, request } = publication(t, current);
  assert.throws(() => update('master', 12, ready, (endpoint, ...args) => {
    if (endpoint === 'graphql' && args[1].startsWith('query=mutation')) throw Error('status failed');
    return request(endpoint, ...args);
  }), /status failed/);
  assert.equal(comments.length, 1);
  assert.ok(comments[0].body.includes('[DUMB v1.2.3](https://github.com/Example/DUMB/releases/tag/1.2.3)'));
  update('master', 12, ready, request);
  assert.equal(comments.length, 1);
  assert.deepEqual(writes, [
    ['graphql', 's=Done'],
    ['repos/{owner}/{repo}/issues/12/labels/Pushed%20to%20Dev%20Branch', 'DELETE'],
  ]);
});

test('no notification for ineligible issues and no transition after a failed comment', t => {
  const current = issue('In progress');
  const { comments, writes, request } = publication(t, current);
  update('master', 12, ready, request);
  update('dev', 12, 1, request);
  assert.throws(() => update('dev', 12, ready, (endpoint, ...args) => {
    if (endpoint.endsWith('/comments')) throw Error('post failed');
    return request(endpoint, ...args);
  }), /post failed/);
  assert.deepEqual(comments, []);
  assert.deepEqual(writes, []);
});

test('a maintainer move during notification is not reset', t => {
  const current = issue('In progress');
  const { comments, writes, request } = publication(t, current);
  update('dev', 12, ready, (endpoint, ...args) => {
    if (endpoint.endsWith('/comments')) current.status.name = 'Todo';
    return request(endpoint, ...args);
  });
  assert.equal(comments.length, 1);
  assert.deepEqual(writes, []);
});

test('a new feature gets one voting hint; no issue body edits, replay spam or manual backfill', t => {
  const current = issue('Todo', ['enhancement']);
  const { comments, writes, request } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'workflow_dispatch';
  update('intake', 12, undefined, request);
  assert.equal(comments.length, 0);
  process.env.GITHUB_EVENT_NAME = 'issues';
  comments.push({ user: { login: 'someone' }, body: '<!-- dumb:community-voting -->' });
  update('intake', 12, undefined, request);
  update('intake', 12, undefined, request);
  assert.equal(comments.length, 2);
  assert.match(comments[1].body, /thumbs-up reaction/);
  assert.ok(writes.every(([endpoint]) => endpoint.endsWith('/assignees')));
});
