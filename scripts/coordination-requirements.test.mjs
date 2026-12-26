import test from 'node:test';
import assert from 'node:assert/strict';
import { assemble, configuration, discussionUnchanged, record } from './coordination.mjs';
import { changes } from './coordination-board.mjs';
import { requirements, requirementsOptions } from './coordination-requirements.mjs';

const config = configuration({ GITHUB_REPOSITORY_OWNER_ID: '1', COORDINATION_ACTORS: '2,3' });
const maintainer = { type: 'User', id: 1, login: 'operator-fixture' };
const contributor = { type: 'User', id: 2, login: 'participant-fixture' };
const time = n => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
const comment = (id, body, user = maintainer) => ({
  id, body, user, created_at: time(id), updated_at: time(id),
});
const claim = comment(5, 'Claim: Fixture only\nComponent: private-marker\nRepositories: DUMB, dmbdb\nAcceptance: private-marker\nDependencies: private-marker', contributor);
const brief = comment(10, '## Maintainer requirements\n\nPublication only.\n\n### Scope\n\nprivate-marker\n\n### Acceptance criteria\n\n- Test a boundary.\n');
const decide = (value, id = 11, target = 10, ids = '5') => comment(id,
  'Requirements decision: ' + value + '\nBrief: ' + target +
  (value === 'Approved for development' ? '\nClaims: ' + ids : ''));
const approval = decide('Approved for development');
const ticket = { repo: 'DUMB', number: 12, user: maintainer, labels: [], node_id: 'ticket' };
const pr = { repo: 'DUMB', user: contributor, number: 42, body: 'Refs #12', pull_request: true,
  draft: false, head: { sha: 'b'.repeat(40) }, base: { sha: 'a'.repeat(40) }, ci: 'success', files: ['file.txt'] };
const group = (discussion, prs = []) => assemble([{ ...ticket, discussion }], prs, config).get('DUMB#12');
const project = (g, current = {}, stale = []) => ({ ...current, ...changes(g, current, config.maintainer, stale) });
const state = (...rows) => project(group([claim, ...rows]))['Requirements status'];

test('publishing a technical brief does not authorize development or move an owner issue', () => {
  const data = project(group([claim, brief]), { Status: 'Todo' });
  assert.equal(data.Coordination, 'Claimed');
  assert.equal(data.Status, 'Todo');
  assert.equal(data['Requirements status'], 'Requirements published');
  assert.equal(data['Maintainer review'], 'Pending');
  assert.equal(data.Verification, 'Pending');
  assert.equal(data['Active PRs'], 'None');
  assert.equal(state(), 'Pending requirements');
  assert.equal(project(group([brief])).Coordination, 'Planning');
  assert.equal(state({ ...brief, body: brief.body.replaceAll('\n', '\r\n') }), 'Requirements published');
  assert.equal(group([]), undefined);
});

test('no author, claim, brief, address or arbitrary command is republished in record or patch', () => {
  const sensitive = 'private-marker example@example.invalid @example https://example.invalid';
  const g = group([claim, { ...brief, body: brief.body + sensitive }, decide(sensitive)]);
  const output = JSON.stringify([record(g), project(g), g.requirements]);
  for (const marker of ['private-marker', 'example.invalid', '@example', 'operator-fixture', 'participant-fixture', 'Fixture only']) {
    assert.ok(!output.includes(marker));
  }
  assert.equal(project(g)['Affected repositories'], 'DUMB, dmbdb');
  assert.equal(project(g).Contributor, 'Contributor');
  assert.throws(() => configuration({ GITHUB_REPOSITORY_OWNER_ID: '1', COORDINATION_PLAN: sensitive }),
    error => error.message === 'Invalid coordination plan JSON');
});

test('only exact issue publications and standalone decisions from the numeric owner count', () => {
  for (const user of [contributor, { ...maintainer, id: 3 }, { ...maintainer, type: 'Bot' }]) {
    assert.equal(state({ ...brief, user }), 'Pending requirements');
    assert.equal(state(brief, { ...approval, user }), 'Requirements published');
  }
  assert.equal(requirements({ ...ticket, discussion: [brief], pull_request: true }, '1'), undefined);
  assert.equal(requirements({ ...ticket, discussion: [brief], incomplete: true }, '1'), undefined);
  for (const body of ['> ' + brief.body, 'preface\n' + brief.body, '## Maintainer requirements',
    brief.body.replace('private-marker', ''), brief.body.replace('### Acceptance criteria', '### Other')]) {
    assert.equal(state({ ...brief, body }), 'Pending requirements');
  }
  for (const body of ['> ' + approval.body, approval.body + '\nextra', 'Approved for development',
    'Requirements decision: Accepted\nBrief: 10', 'Requirements decision: Approved for development\nBrief: 99']) {
    assert.equal(state(brief, { ...approval, body }), 'Requirements published');
  }
  assert.equal(state(brief, approval), 'Approved for development');
  assert.equal(state(brief, approval, decide('Changes requested', 12)), 'Changes requested');
  assert.equal(state(brief, approval, decide('Pending requirements', 12)), 'Pending requirements');
});

test('changed publication, decision or claim cannot carry the old clearance forward', () => {
  const newer = comment(12, brief.body);
  assert.equal(state(brief, approval, newer), 'Requirements published');
  assert.equal(state(brief, newer, decide('Approved for development', 13)), 'Requirements published');
  assert.equal(state(brief, newer, decide('Approved for development', 13, 12)), 'Approved for development');
  assert.equal(state({ ...brief, updated_at: time(14) }, approval), 'Requirements published');
  assert.equal(state(brief, { ...approval, updated_at: time(12) }), 'Requirements published');
  assert.equal(state(brief, approval, comment(12, 'Claim: unrelated', contributor)), 'Requirements published');
  assert.equal(state(brief, approval, comment(12, 'Release claim', contributor)), 'Requirements published');
  assert.equal(state(brief, approval, comment(12, 'Just discussing', contributor)), 'Approved for development');
});

test('inactive releases and rejected claims do not advance the clearance checkpoint', () => {
  const peer = { ...contributor, id: 3 };
  const noise = [comment(12, 'Release claim', peer), comment(13, 'Release claim', peer),
    comment(14, 'Claim: https://example.invalid', peer), comment(15, 'Release claim\nquoted', contributor)];
  const g = group([claim, brief, approval, ...noise]);
  assert.equal(g.requirements.source, approval.id);
  assert.equal(project(g)['Requirements status'], 'Approved for development');
  const released = group([claim, brief, approval, ...noise, comment(16, 'Release claim', contributor)]);
  assert.equal(released.requirements.source, 16);
  assert.equal(project(released)['Requirements status'], 'Requirements published');
});

test('clearance names the reviewed claim, not whatever is active at approval time', () => {
  const replacement = comment(8, 'Claim: revised scope', contributor);
  const reviewed = decide('Approved for development', 11, 10, '8');
  // The contributor replaced the claim after the owner read it but before posting.
  assert.equal(state(replacement, brief, approval), 'Requirements published');
  assert.equal(state(replacement, brief, reviewed), 'Approved for development');
  assert.equal(state(brief, reviewed), 'Requirements published'); // deleted B
  for (const body of ['Discussion only', 'Claim: edited in place']) {
    for (const updated_at of [time(9), time(12)]) {
      assert.equal(state({ ...replacement, body, updated_at }, brief, reviewed), 'Requirements published');
    }
  }
  const peer = comment(7, 'Claim: second participant', { ...contributor, id: 3 });
  assert.equal(state(peer, brief, approval), 'Requirements published');
  assert.equal(state(peer, brief, decide('Approved for development', 11, 10, '5,7')), 'Approved for development');
  assert.equal(state(brief, comment(11, 'Requirements decision: Approved for development\nBrief: 10')), 'Requirements published');
});

test('acceptance requires exact manual evidence and current ready PRs, not a green badge or text', () => {
  const g = group([claim, brief, approval], [pr]);
  const first = project(g, project(g)); // settle the initial two-phase scope write
  const accepted = { ...first, Verification: 'Passed', 'Maintainer review': 'Accepted', 'Reviewed revision': first.Revision };
  const result = (input, current = accepted, stale) => project(input, current, stale)['Requirements status'];
  assert.equal(first['Requirements status'], 'Approved for development');
  assert.equal(result(g), 'Accepted');
  assert.equal(result(g, { ...accepted, 'Maintainer review': 'Changes requested' }), 'Changes requested');
  assert.equal(result(g, { ...first, 'Maintainer review': 'Changes requested' }), 'Changes requested');
  assert.equal(result({ ...g, active: new Map() }), 'Requirements published');
  for (const field of ['Verification', 'Maintainer review', 'Reviewed revision']) {
    assert.notEqual(result(g, { ...accepted, [field]: '' }), 'Accepted');
  }
  for (const field of ['Verification', 'Maintainer review']) assert.notEqual(result(g, accepted, [field]), 'Accepted');
  for (const patch of [{ ci: 'failure' }, { ci: 'Unattributed' }, { draft: true }, { unavailable: true },
    { head: { sha: 'c'.repeat(40) } }, { base: { sha: 'd'.repeat(40) } }]) {
    assert.notEqual(result({ ...g, prs: [{ ...pr, ...patch }] }), 'Accepted');
  }
  const updated = group([claim, { ...brief, body: brief.body + 'New requirement' }, approval], [pr]);
  assert.notEqual(project(updated, accepted).Revision, first.Revision);
  assert.equal(project(updated, accepted).Verification, 'Pending');
  assert.equal(result(group([claim, brief, approval])), 'Approved for development');
  assert.equal(result(group([claim]), { ...accepted, 'Requirements status': 'Accepted' }), 'Pending requirements');
  assert.equal(requirementsOptions.length, 5);
});

test('an edited, missing, extra or unreadable comment fails the final discussion check', async () => {
  const rows = [claim, brief, approval];
  const original = { ...ticket, discussion: rows, comments: rows.length };
  assert.equal(await discussionUnchanged(original, async () => structuredClone(rows)), true);
  for (const changed of [
    [claim, { ...brief, body: brief.body + 'Amended' }, approval],
    [claim, brief, { ...approval, user: contributor }],
    [claim, brief], [...rows, decide('Changes requested', 15)],
  ]) assert.equal(await discussionUnchanged(original, async () => changed), false);
  assert.equal(await discussionUnchanged(original, async () => { throw Error('not public'); }), false);
  assert.equal(await discussionUnchanged({ ...original, repo: 'other' }, assert.fail), false);
});

test('reject non-public plan values without echoing them', () => {
  const sample = { scope: 'Read only', acceptance: 'No change', dependencies: 'DUMB#123', component: 'UI', risk: 'High', prs: [] };
  const plan = scope => configuration({ GITHUB_REPOSITORY_OWNER_ID: '1',
    COORDINATION_PLAN: JSON.stringify({ 'DUMB#12': { ...sample, scope } }) });
  assert.equal(plan(sample.scope).plan['DUMB#12'].scope, sample.scope);
  for (const input of ['@fixture', 'fixture@example.invalid', 'See https://example.invalid',
    'Storage 192.0.2.1', 'Ref 12345678', 'Hidden\u200btext', 'Text\nmarker']) {
    assert.throws(() => plan(input), error => error.message === 'Invalid coordination plan');
  }
});
