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

// Treat comments as separators, except when quoted as inline code. Keep
// line boundaries for the handoff fields and backtick-wrapped commands.
function evidenceText(body) {
  // A closed comment can span fields. An unmatched inline opener is literal;
  // do not let it hide the next field. This is not an HTML renderer.
  const lastEnd = Math.max(body.lastIndexOf('-->'), body.lastIndexOf('--!>'));
  let comment = false, ticks = 0, offset = 0, atStart = true;
  const output = [];
  for (const part of body.split(/(\x60+|<!--|--!?>|\n)/)) {
    if (part === '\n') {
      atStart = true;
      ticks = 0;
      output.push(part);
    } else if (comment) {
      if (part === '-->' || part === '--!>') comment = false;
    } else if (!ticks && part === '<!--' && (atStart || offset < lastEnd)) {
      comment = true;
      output.push(' ');
    } else if (part.startsWith('\x60') && (!ticks || part.length === ticks)) {
      ticks = ticks ? 0 : part.length;
      atStart = false;
    } else {
      output.push(part);
      if (part.trim()) atStart = false;
    }
    offset += part.length;
  }
  return output.join('');
}

function mentionsCommand(checks, command) {
  // The command list is fixed above. Match complete arguments so site/dev
  // cannot also count as the release audit of site.
  const pattern = command.replaceAll('.', '\\.').replaceAll(' ', '[ \\t]+');
  const trailingSlash = command.startsWith('audit_seo.py ') ? '/?' : '';
  return new RegExp('(?:^|[\\s;/])' + pattern + trailingSlash + '(?=$|[\\s;,():]|[.]$)').test(checks);
}

export function assess(pr, paths) {
  const [base, gate] = projects.get(pr.base.repo.name);
  const body = evidenceText(pr.body || '');
  const field = name => {
    const values = body.split(/\r?\n/).filter(line => line.toLowerCase().startsWith(name + ':'));
    if (values.length !== 1) return '';
    const value = values[0].slice(name.length + 1).trim();
    return /^(?:tbd|todo|pending|n\/a|[-.]+|<.*>)$/i.test(value) ? '' : value;
  };
  const gaps = [];
  const advice = [];
  if (pr.base.ref !== base) gaps.push('Target ' + base + ' or explain the maintainer-approved exception.');
  if (!/^Refs[ \t]+(?:I-am-PUID-0\/(?:DUMB|dmbdb|DUMB_docs))?#[1-9]\d*\b/im.test(body)) {
    gaps.push('Reference the tracking issue on a Refs line (not a companion PR).');
  }
  if (closing.test(pr.title) || closing.test(body)) gaps.push('Replace closing keywords with non-closing references.');
  if (/^Issue-ready:/im.test(body) && (pr.user.login !== owner || pr.head.repo?.full_name !== pr.base.repo.full_name)) {
    gaps.push('Leave completion trailers to the maintainer.');
  }
  if (!field('scope')) gaps.push('Describe the affected behavior and boundaries in Scope.');
  if (!field('companions') || /^none$/i.test(field('companions'))) gaps.push('List companion work or explain why no companion change is needed.');
  if (field('tested sha').toLowerCase() !== pr.head.sha) gaps.push('Report the full tested SHA for this revision.');
  const checks = field('checks');
  const blockers = field('blockers');
  if (!checks) gaps.push('List commands and results in Checks.');
  if (!blockers) gaps.push('Describe failed or skipped checks in Blockers, or state None.');
  // Classify explicit result tokens only. Failure signals take precedence
  // over a later success; prose and self-reports are not test attestation.
  const exits = [...checks.matchAll(/\bexit(?:[ \t]+(?:code|status))?(?:[ \t]*[:=][ \t]*|[ \t]+)([+-]?\d+)\b/gi)];
  const negative = /\b(?:fail(?:s|ed|ing|ure)?|pending|blocked|skipped|not run|unsuccessful|(?:not|never|[a-z]+n['’]t)\s+(?:pass(?:es|ed|ing)?|succeed(?:s|ed)?|successful|ok))\b/i.test(checks);
  const reported = negative || exits.length > 0 || /\b(?:pass(?:es|ed)?|ok|succeeded|success|successful)\b/i.test(checks);
  if (!pr.draft && (!reported || gate.some(command => !mentionsCommand(checks, command)))) {
    gaps.push('Report the full gate (' + gate.join(', ') + ') and result or explain the blocker before handoff.');
  }
  if (negative || exits.some(match => Number(match[1]) !== 0) || (!pr.draft && blockers.toLowerCase() !== 'none')) {
    advice.push('Reconcile validation gaps with the maintainer. Keep unverified work in draft.');
  }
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
    ...(gaps.length ? gaps.map(message => '- Missing or inconsistent: ' + message) :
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
    if (result.includes('Missing or inconsistent:')) console.log('::warning::See the contribution evidence summary for missing information.');
  } catch {
    console.log('::warning::Contribution evidence unavailable. Inspect the current PR and changed files manually.');
    appendFileSync(report, 'Unable to assess this revision. Check the latest head, PR evidence and changed files manually.\n');
  }
}
