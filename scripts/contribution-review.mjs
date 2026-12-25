// Advisory only: a PR description is a claim, not evidence that a command ran.
// Keep the same handoff format in DUMB, dmbdb and DUMB_docs.
import { appendFileSync, readFileSync } from 'node:fs';

const projects = new Map([
  ['DUMB', ['dev', ['make verify']]],
  ['dmbdb', ['dev', ['pnpm verify']]],
  ['DUMB_docs', ['master', ['unittest discover', 'build_docs.py', 'audit_seo.py site',
    'audit_seo.py site/dev', 'audit_reader_paths.py']]],
]);
const owner = 'I-am-PUID-0';
const closing = /\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)[ \t]*:?\s*(?:(?:[\w.-]+\/[\w.-]+)?#\d+|https?:\/\/github\.com\/[\w.-]+\/[\w.-]+\/issues\/\d+)/i;
const release = /(?:^|\/)(?:\.github\/(?:workflows|actions)\/|\.?release-please|dockerfile|.*(?:publish|release|deploy|signing))/i;
const sensitive = /(?:auth|oauth|secret|token|credential|password|backup|migration|restore|permissions|security|keychain|proxy|websocket|startup|processes|lifecycle|updater)/i;

// Only the first six plain-text lines are the coordination record. Do not
// search prose, quoted examples or hidden markup for missing information.
function handoff(text, head, gate, draft) {
  const [refs = '', ...fields] = text.split(/\r?\n/, 6);
  // Reject structural markup before trimming. An image or emphasis opener
  // in a field can swallow later lines, even if it closes after this header.
  const markup = /[\[\]<>\\\x60$|*~\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}]/u;
  const boundaryUnderscore = /(?<![\p{L}\p{N}\p{M}])_|_(?![\p{L}\p{N}\p{M}])/u;
  if ([refs, ...fields].some(line => markup.test(line) || boundaryUnderscore.test(line))) {
    return { gaps: ['Keep all six header lines plain text; put formatted content below Blockers.'], pending: true };
  }
  const names = ['Scope', 'Companions', 'Tested SHA', 'Checks', 'Blockers'];
  const gaps = [];
  if (!/^Refs (?:I-am-PUID-0\/(?:DUMB|dmbdb|DUMB_docs))?#[1-9]\d*$/i.test(refs.trimEnd())) {
    gaps.push('Start with Refs and a local or ecosystem issue number.');
  }
  const values = names.map((name, index) => {
    const line = fields[index] || '';
    const prefix = name + ': ';
    const value = line.startsWith(prefix) ? line.slice(prefix.length).trim() : '';
    if (!value || /^(?:tbd|tba|todo|pending|unknown|n\/a|not yet|[-.]+)[.!]?$/i.test(value) ||
        (name !== 'Blockers' && /^none[.!]?$/i.test(value))) {
      gaps.push('Use a plain ' + name + ' field on line ' + (index + 2) + '.');
      return '';
    }
    return value;
  });
  const [, , sha, checks, blockers] = values;
  if (sha.toLowerCase() !== head) gaps.push('Record the full tested SHA of the current head.');

  const results = new Map();
  for (const entry of checks.split(';')) {
    const pair = /^([^:;]+):[ \t]*(pass|fail|blocked|pending|skipped)$/i.exec(entry.trim());
    const key = pair?.[1].trim().replace(/^(audit_seo\.py site(?:\/dev)?)\/$/, '$1');
    if (!key || results.has(key) || (!gate.includes(key) && key !== 'focused')) {
      gaps.push('Use one command: result per key; do not repeat or combine results.');
      break;
    }
    results.set(key, pair[2].toLowerCase());
  }
  if (!draft && gate.some(command => !results.has(command))) gaps.push('Include every gate key: ' + gate.join('; ') + '.');
  const pending = [...results.values()].some(result => result !== 'pass') || blockers.toLowerCase() !== 'none';
  return { gaps, pending };
}

export function assess(pr, paths) {
  const [base, gate] = projects.get(pr.base.repo.name);
  const body = pr.body || '';
  const { gaps, pending } = handoff(body, pr.head.sha, gate, pr.draft);
  const advice = [];
  if (pr.base.ref !== base) gaps.push('Target ' + base + ' or explain the maintainer-approved exception.');
  // These warnings inspect raw text for unsafe references, never as proof.
  if (closing.test(pr.title) || closing.test(body)) advice.push('Check for closing keywords. Use non-closing references.');
  if (/^Issue-ready:/im.test(body) && (pr.user.login !== owner || pr.head.repo?.full_name !== pr.base.repo.full_name)) {
    advice.push('Leave completion trailers to the maintainer.');
  }
  if (pending) advice.push('Reconcile validation gaps with the maintainer. Keep unverified work in draft.');
  if (pr.draft) advice.push('Draft: focused results are useful; refresh all evidence before marking ready.');
  if (paths.some(path => release.test(path))) advice.push('Release or workflow paths changed: review publication scope and permissions.');
  if (paths.some(path => sensitive.test(path))) advice.push('Sensitive or lifecycle paths changed: confirm design, isolation and runtime evidence.');
  return { gaps, advice };
}

// Do not print untrusted titles, paths, body text, commands or network responses.
export function summary(pr, paths) {
  const { gaps, advice } = assess(pr, paths);
  return [
    '### Contribution evidence — ' + (pr.draft ? 'draft' : 'ready for review'),
    '', 'PR head: ' + pr.head.sha, '',
    ...(gaps.length ? gaps.map(message => '- Unassessed: ' + message) :
      ['- Expected metadata present. Check the referenced issue and actual results independently.']),
    ...advice.map(message => '- ' + message),
    '', 'Advisory only. Reported commands are not verified passes. Path hints are not a complete risk assessment.',
    'Only the maintainer decides acceptance, workflow approval and release readiness.', '',
  ].join('\n');
}

export async function inspect(event, get, env = process.env) {
  // Derive the network endpoint solely from the runner's fixed PR context.
  // Event file data is used only to reject mismatches, never to build a URL.
  const repository = env.GITHUB_REPOSITORY;
  const number = /^refs\/pull\/([1-9]\d{0,9})\/merge$/.exec(env.GITHUB_REF)?.[1];
  const repo = event.repository;
  const expected = event.pull_request;
  if (repo?.owner?.login !== owner || !projects.has(repo.name) ||
      repository !== owner + '/' + repo.name || repo.full_name !== repository ||
      !number || Number(number) !== event.number ||
      !/^[a-f0-9]{40}$/.test(expected?.head?.sha)) throw Error('Invalid review event');
  const path = '/repos/' + repository + '/pulls/' + number;
  const snapshot = async () => {
    const pr = await get(path);
    if (pr.head.sha !== expected.head.sha || pr.base.sha !== expected.base.sha ||
        pr.base.ref !== expected.base.ref || pr.base.repo.full_name !== repo.full_name ||
        pr.draft !== expected.draft || (pr.body || '') !== (expected.body || '') || pr.title !== expected.title) {
      throw Error('Revision changed');
    }
    return pr;
  };
  const pr = await snapshot();
  if (!Number.isSafeInteger(pr.changed_files) || pr.changed_files < 1 || pr.changed_files > 3000) {
    throw Error('Incomplete change list');
  }
  const files = [];
  for (let page = 1; page <= Math.ceil(pr.changed_files / 100); page++) {
    files.push(...await get(path + '/files?per_page=100&page=' + page));
  }
  const latest = await snapshot();
  if (latest.changed_files !== files.length || files.length !== pr.changed_files ||
      new Set(files.map(file => file.filename)).size !== files.length ||
      files.some(file => !file.filename || (file.status === 'renamed' && !file.previous_filename))) {
    throw Error('Incomplete change list');
  }
  return summary(pr, files.flatMap(file => [file.filename, file.previous_filename].filter(Boolean)));
}

if (import.meta.main) {
  const report = process.env.GITHUB_STEP_SUMMARY;
  try {
    const event = JSON.parse(readFileSync(process.env.GITHUB_EVENT_PATH, 'utf8'));
    const result = await inspect(event, async path => {
      const response = await fetch('https://api.github.com' + path, {
        headers: { Authorization: 'Bearer ' + process.env.GH_TOKEN },
        redirect: 'error', signal: AbortSignal.timeout(15000),
      });
      if (!response.ok) throw Error('Review metadata unavailable');
      return response.json();
    });
    appendFileSync(report, result);
    if (result.includes('Unassessed:')) console.log('::warning::See the contribution evidence summary for missing information.');
  } catch {
    console.log('::warning::Contribution evidence unavailable. Inspect the current PR and changed files manually.');
    appendFileSync(report, 'Unable to assess this revision. Check the latest head, PR evidence and changed files manually.\n');
  }
}
