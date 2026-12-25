import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { coveredBy, readyIssues, transition, update, reviewIssues, withoutFollowups } from './issue-lifecycle.mjs';

const issue = (name, labels = []) => ({
  state: 'OPEN', status: name && { name }, createdAt: '2026-01-01T00:00:00Z',
  removedLabels: { nodes: [], pageInfo: { hasPreviousPage: false } },
  timelineItems: { nodes: [] }, labels: { nodes: labels.map(name => ({ name })) },
});
const ready = Date.parse('2026-01-02T00:00:00Z');

test('only local issue numbers in explicit trailers, newest wins', () => {
  assert.deepEqual([...readyIssues('30 #12,#13\n20 #12\n10 org/repo#9\n9 Refs #10\n8 #5 bad\n7 ')],
    [[12, { at: 30000, sha: undefined }], [13, { at: 30000, sha: undefined }]]);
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
  assert.equal(transition('dev', issue('In review'), ready), 'In review');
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
      if (endpoint === 'graphql') {
        current.status = { name: args.at(-1).slice(2) };
        if (current.status.name === 'Done') current.state = 'CLOSED';
      } else if (endpoint === path + '/labels') {
        current.labels.nodes.push({ name: args.at(-1).slice('labels[]='.length) });
      } else if (args.at(-1) === 'DELETE') {
        current.labels.nodes = current.labels.nodes.filter(l => !endpoint.endsWith('/' + encodeURIComponent(l.name)));
      }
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
    ['repos/{owner}/{repo}/issues/12/labels', 'labels[]=Available in dev image'],
    ['graphql', 's=In review'],
  ]);
  process.env.DEV_VERSION = '1.2.3-dev.8';
  update('dev', 12, ready, request);
  assert.equal(comments.length, 2);
  assert.equal(writes.length, 2);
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

test('only explicit ready lines mark review; related and partial PRs have no effect', t => {
  assert.deepEqual([...reviewIssues('Refs #12\nIssue-ready: other/repo#4\nnot Issue-ready: #1')], []);
  assert.deepEqual([...reviewIssues('Refs #9\r\n\r\nIssue-ready: #12\r\nIssue-ready: #17\r\n')], [12, 17]);
  const { comments, writes, request } = publication(t, issue('In progress'));
  update('review', 12, ready, request);
  assert.deepEqual(writes, [['graphql', 's=In review']]);
  assert.equal(comments.length, 0);
});

test('merge into dev is distinct from testing and cannot close an issue', t => {
  const current = issue('In review');
  const { comments, writes, request } = publication(t, current);
  update('merge', 12, ready, request);
  assert.deepEqual(writes, [['repos/{owner}/{repo}/issues/12/labels', 'labels[]=Merged to dev']]);
  assert.deepEqual(current.labels.nodes, [{ name: 'Merged to dev' }]);
  update('merge', 12, ready, request);
  update('master', 12, ready, request);
  assert.equal(writes.length, 1);
  assert.equal(comments.length, 0);
  update('dev', 12, ready, request);
  assert.deepEqual(writes.slice(1), [
    ['repos/{owner}/{repo}/issues/12/labels', 'labels[]=Available in dev image'],
    ['repos/{owner}/{repo}/issues/12/labels/Merged%20to%20dev', 'DELETE'],
  ]);
  assert.equal(comments.length, 1);
});

test('a subsequent fix returns to merged; an older build or tag cannot claim it', t => {
  const current = issue('In review', ['Available in dev image']);
  const { comments, writes, request } = publication(t, current);
  update('merge', 12, ready, request);
  assert.deepEqual(writes, [
    ['repos/{owner}/{repo}/issues/12/labels', 'labels[]=Merged to dev'],
    ['repos/{owner}/{repo}/issues/12/labels/Available%20in%20dev%20image', 'DELETE'],
  ]);
  assert.equal(comments.length, 0);
  assert.deepEqual([...withoutFollowups(readyIssues('30 #12,#14'), readyIssues('20 #12'))], [[14, { at: 30000, sha: undefined }]]);
});

test('stable publication removes current and legacy labels and retry cleans up without renotifying', t => {
  const current = issue('In review', ['Available in dev image', 'Pushed to Dev Branch']);
  const { comments, writes, request } = publication(t, current);
  update('master', 12, ready, request);
  assert.equal(comments.length, 1);
  assert.deepEqual(writes.map(row => row[1]), ['s=Done', 'DELETE', 'DELETE']);
  current.state = 'CLOSED';
  current.status = { name: 'Done' };
  current.labels.nodes = [{ name: 'Available in dev image' }];
  update('master', 12, ready, request);
  assert.equal(comments.length, 1);
  assert.deepEqual(writes[3], ['repos/{owner}/{repo}/issues/12/labels/Available%20in%20dev%20image', 'DELETE']);
});

test('backfill and push replay cannot demote a published fix if Discord did not advance dev-build', t => {
  const current = issue('In review', ['Merged to dev']);
  const { comments, writes, request } = publication(t, current);
  update('dev', 12, ready, request);
  assert.deepEqual(current.labels.nodes, [{ name: 'Available in dev image' }]);
  writes.length = 0;
  update('merge', 12, ready, request);
  assert.deepEqual(writes, []);
  assert.equal(transition('master', current, ready), 'Done');
  update('merge', 12, ready + 5000, request);
  assert.deepEqual(current.labels.nodes, [{ name: 'Merged to dev' }]);
  assert.equal(comments.length, 1);
});

test('a reopen before a cleanup retry preserves the new issue state', t => {
  const current = { ...issue('Done', ['Available in dev image']), state: 'CLOSED' };
  const { writes, request } = publication(t, current);
  let reads = 0;
  update('master', 12, ready, (endpoint, ...args) => {
    if (++reads === 2) {
      current.state = 'OPEN';
      current.status.name = 'In progress';
      current.timelineItems.nodes.push({ createdAt: new Date(ready + 5000).toISOString() });
    }
    return request(endpoint, ...args);
  });
  assert.deepEqual(writes, []);
});

test('coverage follows ancestry despite clock skew; old receipts cannot cover new fixes', () => {
  const first = 'a'.repeat(40), second = 'b'.repeat(40);
  const contains = (fix, announced) => fix === first && announced === second;
  const legacy = commit => commit === first;
  const log = second + ' 20 #12\n' + first + ' 30 #12';
  assert.deepEqual(readyIssues(log).get(12), { sha: second, at: 20000 });
  assert.equal(coveredBy(['sha:' + first], 20000, second, contains, legacy), false);
  assert.equal(coveredBy(['sha:' + second], 30000, first, contains, legacy), true);
  assert.equal(coveredBy(['30000'], 30000, first, contains, legacy), true);
  assert.equal(coveredBy(['30000'], 30000, second, contains, legacy), false);
  assert.equal(coveredBy(['30000'], 20000, second, contains, legacy), false);
});

test('the exact SHA deduplicates dev messages and prevents merge replay', t => {
  const sha = 'c'.repeat(40);
  const current = issue('In review', ['Merged to dev']);
  const { comments, writes, request } = publication(t, current);
  update('dev', 12, ready, request, sha);
  assert.ok(comments[0].body.endsWith('<!-- dumb:publication:dev:sha:' + sha + ' -->'));
  writes.length = 0;
  update('merge', 12, ready, request, sha);
  update('dev', 12, ready, request, sha);
  assert.deepEqual(writes, []);
  assert.equal(comments.length, 1);
});

test('stable can recover an interrupted label swap only with an exact bot testing receipt', t => {
  const current = issue('In review', ['Merged to dev']);
  const { comments, writes, request } = publication(t, current);
  assert.throws(() => update('dev', 12, ready, (endpoint, ...args) => {
    if (args.at(-1) === 'DELETE') throw Error('interrupted');
    return request(endpoint, ...args);
  }), /interrupted/);
  writes.length = 0;
  comments.push({ id: 99, user: { login: 'someone' }, body: '<!-- dumb:publication:dev:' + (ready + 5000) + ' -->' });
  update('master', 12, ready + 5000, request);
  assert.deepEqual(writes, []);
  update('master', 12, ready, request);
  assert.equal(current.state, 'CLOSED');
  assert.deepEqual(current.labels.nodes, []);
  assert.deepEqual(writes.map(w => w[1]), ['s=Done', 'DELETE', 'DELETE']);
});

test('a testing notice followed by failed label writes converges on replay or release', t => {
  const sha = 'd'.repeat(40);
  const current = issue('In review', ['Merged to dev']);
  const { comments, writes, request } = publication(t, current);
  assert.throws(() => update('dev', 12, ready, (endpoint, ...args) => {
    if (endpoint.endsWith('/labels')) throw Error('label failed');
    return request(endpoint, ...args);
  }, sha), /label failed/);
  assert.equal(comments.length, 1);
  assert.deepEqual(writes, []);
  update('merge', 12, ready, request, sha);
  assert.deepEqual(current.labels.nodes, [{ name: 'Available in dev image' }]);
  assert.equal(comments.length, 1);
  writes.length = 0;
  update('merge', 12, ready, request, sha);
  assert.deepEqual(writes, []);
  // Even when no replay ran before release, a confirmed testing receipt
  // remains sufficient evidence for the otherwise eligible issue.
  current.labels.nodes = [{ name: 'Merged to dev' }];
  update('master', 12, ready, request, sha);
  assert.equal(current.state, 'CLOSED');
  assert.deepEqual(current.labels.nodes, []);
  assert.equal(comments.length, 2);
});

test('fresh untyped issues use only known title prefixes, with additive metadata and no status change', t => {
  t.mock.property(process, 'env', { ...process.env, GITHUB_EVENT_NAME: 'issues', GITHUB_RUN_ATTEMPT: '1' });
  for (const [title, type, label] of [
    ['[BUG] A problem', 'Bug', 'bug'], ['fix(api): handle restarts', 'Bug', 'bug'],
    ['[FEATURE] Better reports', 'Feature', 'enhancement'], ['perf(map): batch requests', 'Feature', 'enhancement'], ['feat(ui)!: new screen', 'Feature', 'enhancement'],
    ['[help] Setup question', null, 'question'],
  ]) {
    const current = { ...issue('Backlog'), title };
    const calls = [];
    update('intake', 12, undefined, (endpoint, ...args) => {
      if (endpoint === 'graphql') {
        assert.ok(args[1].startsWith('query=query('));
        return JSON.stringify({ data: { repository: { issue: current } } });
      }
      if (endpoint.endsWith('/assignees')) current.status.name = 'Todo';
      else if (endpoint.endsWith('/comments?per_page=100')) return '';
      else if (endpoint.endsWith('/comments')) calls.push('voting hint');
      else {
        calls.push(args.at(-1));
        if (endpoint.endsWith('/labels')) current.labels.nodes.push({ name: label });
        else { assert.equal(args[1], 'PATCH'); current.issueType = { name: type }; }
      }
    });
    assert.deepEqual(calls, [...(type ? ['type=' + type] : []), 'labels[]=' + label,
      ...(label === 'enhancement' ? ['voting hint'] : [])]);
  }
});

test('intake preserves manual decisions, ignores ambiguous titles, and does not classify replays', t => {
  t.mock.property(process, 'env', { ...process.env, GITHUB_EVENT_NAME: 'issues', GITHUB_RUN_ATTEMPT: '1' });
  for (const data of [
    { title: 'fix the dashboard' }, { title: '[BUG] [FEATURE] UI' }, { title: 'perf: requests' },
    { issueType: { name: 'Task' } }, issue('In progress'), issue('Todo', ['documentation']),
    { timelineItems: { nodes: [{ createdAt: '2026-01-05' }] } }, { duringAssignment: true },
    { event: 'workflow_dispatch' }, { attempt: '2' },
  ]) {
    process.env.GITHUB_EVENT_NAME = data.event || 'issues';
    process.env.GITHUB_RUN_ATTEMPT = data.attempt || '1';
    const current = { ...issue('Todo'), title: '[BUG] Startup', ...data };
    update('intake', 12, undefined, endpoint => {
      if (endpoint === 'graphql') return JSON.stringify({ data: { repository: { issue: current } } });
      assert.ok(endpoint.endsWith('/assignees'));
      if (data.duringAssignment) current.issueType = { name: 'Feature' };
    });
  }
});

test('an enhancement added after opening sends one hint, without reassigning or classifying', t => {
  const current = { ...issue('In progress', ['enhancement']), title: 'Current behavior' };
  const { comments, request, writes } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'issues';
  process.env.GITHUB_RUN_ATTEMPT = '1';
  update('remind', 12, undefined, request);
  update('remind', 12, undefined, request);
  assert.equal(comments.length, 1);
  assert.deepEqual(writes, []);
});

test('a Feature type gets an additive enhancement label and a single voting hint', t => {
  const current = { ...issue('Todo'), title: 'An improvement', issueType: { name: 'Feature' } };
  const { comments, request, writes } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'issues';
  process.env.GITHUB_RUN_ATTEMPT = '1';
  const apply = (endpoint, ...args) => {
    const result = request(endpoint, ...args);
    if (endpoint.endsWith('/labels') && !current.labels.nodes.length) current.labels.nodes.push({ name: 'enhancement' });
    return result;
  };
  update('typed', 12, undefined, apply);
  assert.deepEqual(writes, [['repos/{owner}/{repo}/issues/12/labels', 'labels[]=enhancement']]);
  update('remind', 12, undefined, apply);
  update('intake', 12, undefined, apply);
  assert.equal(comments.length, 1);
  assert.ok(writes[1][0].endsWith('/assignees'));
  assert.equal(writes.length, 2);
});

test('no voting reminders for closed issues, bug conflicts, removed labels, or unknown types', t => {
  const current = issue('Todo', ['enhancement']);
  const { comments, request, writes } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'issues';
  process.env.GITHUB_RUN_ATTEMPT = '1';
  for (const data of [
    { state: 'CLOSED' }, { issueType: { name: 'Bug' } }, { issueType: { name: 'Task' } },
    { title: '[BUG] Fix this' }, { title: 'fix(api): handle missing state' },
    issue('Todo', ['bug', 'enhancement']),
    { ...issue('Todo', ['bug']), issueType: { name: 'Feature' } }, issue('Todo'),
  ]) {
    Object.assign(current, issue('Todo', ['enhancement']), { title: '', issueType: null }, data);
    update('remind', 12, undefined, request);
    update('typed', 12, undefined, request);
  }
  assert.deepEqual([comments, writes], [[], []]);
});

test('a failed Feature label write recovers on rerun without inferring again or repeating the hint', t => {
  const current = { ...issue('Todo'), title: 'feat(ui): status' };
  const { comments, writes, request } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'issues';
  process.env.GITHUB_RUN_ATTEMPT = '1';
  let typed = 0;
  const apply = (endpoint, ...args) => {
    if (args[1] === 'PATCH') {
      current.issueType = { name: 'Feature' };
      typed++;
    } else if (endpoint.endsWith('/labels')) {
      if (process.env.GITHUB_RUN_ATTEMPT === '1') throw Error('interrupted');
      if (!current.labels.nodes.length) current.labels.nodes.push({ name: 'enhancement' });
    }
    return request(endpoint, ...args);
  };
  assert.throws(() => update('intake', 12, undefined, apply), /interrupted/);
  assert.equal(comments.length, 0);
  process.env.GITHUB_RUN_ATTEMPT = '2';
  update('intake', 12, undefined, apply);
  update('typed', 12, undefined, apply);
  assert.equal(typed, 1);
  assert.equal(writes.filter(([path]) => path.endsWith('/labels')).length, 1);
  assert.equal(comments.length, 1);
});

test('never restore an intentionally removed voting label or guess from incomplete history', t => {
  const current = { ...issue('Todo'), title: 'feat(ui): selection', issueType: { name: 'Feature' } };
  const { comments, writes, request } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'issues';
  for (const history of [
    { nodes: [{ label: { name: 'Enhancement' } }], pageInfo: { hasPreviousPage: false } },
    { nodes: [], pageInfo: { hasPreviousPage: true } },
    { nodes: [{ label: null }], pageInfo: { hasPreviousPage: false } },
    null,
  ]) {
    current.removedLabels = history;
    for (const attempt of ['1', '2']) {
      process.env.GITHUB_RUN_ATTEMPT = attempt;
      update('typed', 12, undefined, request);
      update('intake', 12, undefined, request);
    }
  }
  assert.deepEqual(comments, []);
  assert.equal(writes.length, 8);
  assert.ok(writes.every(([path]) => path.endsWith('/assignees')));
});

test('Bug intake retries only an unfinished label write and never hints or overrides removal', t => {
  const current = { ...issue('Todo'), title: '[BUG] setup choice' };
  const { comments, writes, request } = publication(t, current);
  process.env.GITHUB_EVENT_NAME = 'issues';
  process.env.GITHUB_RUN_ATTEMPT = '1';
  const apply = (endpoint, ...args) => {
    if (args[1] === 'PATCH') current.issueType = { name: 'Bug' };
    if (endpoint.endsWith('/labels')) {
      if (process.env.GITHUB_RUN_ATTEMPT === '1') throw Error('interrupted');
    }
    return request(endpoint, ...args);
  };
  assert.throws(() => update('intake', 12, undefined, apply), /interrupted/);
  process.env.GITHUB_RUN_ATTEMPT = '2';
  update('intake', 12, undefined, apply);
  assert.deepEqual(current.labels.nodes, [{ name: 'bug' }]);
  current.labels.nodes = [];
  current.removedLabels.nodes.push({ label: { name: 'bug' } });
  update('intake', 12, undefined, apply);
  assert.equal(writes.filter(([path]) => path.endsWith('/labels')).length, 1);
  assert.equal(writes.filter(([, value]) => value === 'type=Bug').length, 1);
  assert.deepEqual(comments, []);
});

test('an interrupted untyped intake asks for manual triage without repeating title inference', t => {
  const current = { ...issue('Todo'), title: '[BUG] untrusted issue title' };
  const { comments, writes, request } = publication(t, current);
  const log = t.mock.method(console, 'log', () => {});
  for (const [event, attempt] of [['issues', '2'], ['workflow_dispatch', '1']]) {
    process.env.GITHUB_EVENT_NAME = event;
    process.env.GITHUB_RUN_ATTEMPT = attempt;
    update('intake', 12, undefined, request);
  }
  assert.equal(log.mock.calls.length, 2);
  for (const call of log.mock.calls) {
    assert.match(call.arguments[0], /^::warning::Issue intake/);
    assert.doesNotMatch(call.arguments[0], /untrusted/);
  }
  assert.equal(writes.length, 2);
  assert.ok(writes.every(([path]) => path.endsWith('/assignees')));
  assert.deepEqual(comments, []);
});
