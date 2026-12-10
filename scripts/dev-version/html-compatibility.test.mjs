import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const htmlRequire = createRequire(require.resolve('node-html-parser'));
const selectRequire = createRequire(htmlRequire.resolve('css-select'));
const css = selectRequire('css-what');
const {parse} = require('node-html-parser');
const {PullRequestBody} = require('release-please/build/src/util/pull-request-body.js');
const {Version} = require('release-please/build/src/version.js');

// These public tokens were observed with the previously locked selector parser.
// css-select consumes their types and fields across the scoped security update.
test('selector token API preserves normal changelog queries', () => {
  assert.deepEqual(css.parse('details > summary'), [[
    {type: 'tag', name: 'details', namespace: null},
    {type: 'child'},
    {type: 'tag', name: 'summary', namespace: null},
  ]]);
  assert.deepEqual(css.parse('summary:first-child'), [[
    {type: 'tag', name: 'summary', namespace: null},
    {type: 'pseudo', name: 'first-child', data: null},
  ]]);
  for (const selector of [
    'details > summary',
    'details[data-component="api"]:not([hidden])',
    'a[href^="https://"]',
  ]) assert.equal(css.stringify(css.parse(selector)), selector);
});

test('existing CommonJS DOM selector consumer reads nested release HTML', () => {
  const root = parse('<section><details data-component="api"><summary>API &amp; tools</summary>'
    + '<p><a href="https://example.test/change">Fix</a></p></details>'
    + '<details data-component="api" hidden><summary>Hidden</summary></details>'
    + '<details data-component="worker"><summary>Worker</summary></details></section>');
  assert.deepEqual(root.querySelectorAll('details[data-component="api"]:not([hidden]) > summary')
    .map(node => node.text), ['API & tools']);
  assert.equal(root.querySelectorAll('a[href^="https://"]').length, 1);
  assert.equal(root.getElementsByTagName('details').length, 3);
});

test('real Release Please parser retains component versions and changelog text', () => {
  const body = new PullRequestBody([
    {component: 'api', version: Version.parse('2.26.0'),
      notes: '### Fixes\n\n* Preserve &amp; validate metadata.'},
    {component: 'worker', version: Version.parse('1.2.3'),
      notes: '### Changes\n\n* Keep paths.'},
  ]);
  const parsed = PullRequestBody.parse(body.toString());
  assert.ok(parsed);
  assert.deepEqual(parsed.releaseData.map(row => ({
    component: row.component, version: row.version.toString(), notes: row.notes,
  })), [
    {component: 'api', version: '2.26.0', notes: '### Fixes\n\n* Preserve & validate metadata.'},
    {component: 'worker', version: '1.2.3', notes: '### Changes\n\n* Keep paths.'},
  ]);
  const single = new PullRequestBody([
    {version: Version.parse('2.25.0'), notes: '## [2.25.0]\n\n### Fixes\n\n* Retain paths.'},
  ], {useComponents: false});
  const decoded = PullRequestBody.parse(single.toString());
  assert.equal(decoded.releaseData[0].version.toString(), '2.25.0');
  assert.equal(decoded.releaseData[0].notes, single.releaseData[0].notes);
});

test('selector serialization preserves hostile names as one token', () => {
  for (const name of ['1heading', 'x{color:red}', 'x[attr=oops]', '@scope']) {
    const tokens = [[{type: 'tag', name, namespace: null}]];
    assert.deepEqual(css.parse(css.stringify(tokens)), tokens);
  }
  assert.throws(() => css.parse('@scope'));
});

test('deep selectors parse and serialize without call-stack exhaustion', () => {
  const selector = ':not('.repeat(5000) + 'a' + ')'.repeat(5000);
  assert.equal(css.stringify(css.parse(selector)), selector);
});
