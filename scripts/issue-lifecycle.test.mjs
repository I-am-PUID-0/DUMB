import test from 'node:test';
import assert from 'node:assert/strict';
import { intakeStatus, readyIssues, transition } from './issue-lifecycle.mjs';

const issue = (name, labels = []) => ({
  state: 'OPEN', status: name && { name }, createdAt: '2026-01-01T00:00:00Z',
  timelineItems: { nodes: [] }, labels: { nodes: labels.map(name => ({ name })) },
});
const ready = Date.parse('2026-01-02T00:00:00Z');

test('only local issue numbers in explicit trailers, newest wins', () => {
  assert.deepEqual([...readyIssues('30 #12,#13\n20 #12\n10 org/repo#9\n9 Refs #10\n8 #5 bad\n7 ')],
    [[12, 30000], [13, 30000]]);
});

test('intake does not overwrite ongoing work or reopen closed issues', () => {
  assert.equal(transition('intake', issue(null)), 'Backlog');
  assert.equal(transition('intake', issue('Draft')), 'Backlog');
  assert.equal(transition('intake', issue('In progress')), undefined);
  assert.equal(transition('intake', { ...issue(null), state: 'CLOSED' }), undefined);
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

test('fresh assignment does not mean acceptance; replays preserve decisions', () => {
  assert.equal(intakeStatus(issue('Backlog'), issue('Todo'), true), 'Backlog');
  assert.equal(intakeStatus(issue(null), issue('Todo'), true), 'Backlog');
  assert.equal(intakeStatus(issue('Todo'), issue('Todo'), true), undefined);
  assert.equal(intakeStatus(issue('Backlog'), issue('Todo'), false), undefined);
  assert.equal(intakeStatus(issue('Backlog'), issue('In progress'), true), undefined);
  assert.equal(intakeStatus(issue('Backlog'), { ...issue('Todo'), state: 'CLOSED' }, true), undefined);
});
