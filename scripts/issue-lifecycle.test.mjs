import test from 'node:test';
import assert from 'node:assert/strict';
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
