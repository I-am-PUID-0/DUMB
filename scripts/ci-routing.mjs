// Measurement only: no job may use this recommendation as a condition.
import { execFileSync } from 'node:child_process';
import { appendFileSync } from 'node:fs';

const rules = [
  [/^(?:README|CONTRIBUTING|SUPPORT)\.md$/, 'Contributor documentation and links'],
  [/^\.github\/workflows\/(?:issue-intake|dev-version)\.yml$/, 'Workflow validation'],
  [/^\.github\/workflows\/issue-intake\.yml$|^scripts\/issue-lifecycle(?:\.test)?\.mjs$/, 'Issue lifecycle tests'],
  [/^(?:scripts\/dev-version\/|tests\/test_dev_version_[\w.-]+\.py$|\.github\/workflows\/dev-version\.yml$)/, 'Dev version automation and Python workflow contracts'],
];

export function plan(files) {
  const suites = new Set();
  if (!files.length) return 'Full CI (empty diff)';
  for (const path of files) {
    const matches = rules.filter(([pattern]) => pattern.test(path));
    // Control characters and unfamiliar paths must never narrow coverage.
    if (!matches.length || /[\x00-\x1f\x7f]/.test(path)) return 'Full CI (unclassified or shared paths)';
    for (const [, suite] of matches) suites.add(suite);
  }
  return [...suites].sort().join('; ');
}

function git(...args) {
  return execFileSync('git', args, { encoding: 'utf8', timeout: 15000, stdio: ['ignore', 'pipe', 'pipe'] });
}

export function observe(env, read = git) {
  const { GITHUB_EVENT_NAME, GITHUB_SHA, PR_BASE, PR_HEAD, GITHUB_BASE_REF } = env;
  if (GITHUB_EVENT_NAME !== 'pull_request' || GITHUB_BASE_REF !== 'dev') {
    return 'Full CI (non-integration PR or trusted run)';
  }
  if (![GITHUB_SHA, PR_BASE, PR_HEAD].every(sha => /^[0-9a-f]{40}$/.test(sha))) {
    return 'Full CI (missing revision)';
  }
  try {
    // Measure the actual merge result, not a moving branch, abbreviated API
    // response or last commit. Treat renames as removal + addition.
    if (read('show', '-s', '--format=%P', GITHUB_SHA).trim() !== PR_BASE + ' ' + PR_HEAD) {
      return 'Full CI (merge parents changed)';
    }
    const paths = read('diff', '--name-only', '--no-renames', '-z', PR_BASE, GITHUB_SHA, '--');
    const files = paths.split('\0');
    if (files.pop() !== '') return 'Full CI (incomplete diff)';
    return plan(files) + ' (' + files.length + ' changed paths)';
  } catch {
    return 'Full CI (diff unavailable)';
  }
}

if (import.meta.main) {
  // Never include potentially untrusted file names in a workflow command or report.
  const report = [
    '### Change routing (observation only)',
    '',
    '**Proposed:** ' + observe(process.env),
    '',
    '**Scheduled:** Python 3.11 and 3.12, issue lifecycle and dev version automation. No checks skipped by routing.',
    '',
    'See CI gate for actual job outcomes.',
    '',
  ].join('\n');
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, report);
  else console.log(report);
}
