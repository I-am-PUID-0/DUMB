// Derive coordination metadata from the public issue. No comment body, author,
// URL or input supplied by a contributor is ever sent as requirements text.
import { createHash } from 'node:crypto';

export const requirementsOptions = [
  'Pending requirements', 'Requirements published', 'Approved for development',
  'Changes requested', 'Accepted',
];

const [pending, published, approved, changes, accepted] = requirementsOptions;
const title = '## Maintainer requirements';
const prefix = 'Requirements decision: ';
const positive = value => Number.isSafeInteger(value) && value > 0;
const fingerprint = row => createHash('sha256')
  .update(JSON.stringify([row.id, row.updated_at, row.body])).digest('hex');

// GitHub returns issue comments in creation order. A new brief supersedes the
// old one; decisions are standalone, owner-authored and reference its exact ID.
// Editing a brief invalidates decisions made before the edit. Never interpret
// quoted instructions, prose, PR descriptions or board edits as permission.
export function requirements(issue, maintainer, actors, active = new Map()) {
  if (issue.pull_request || issue.incomplete || !/^[1-9]\d*$/.test(maintainer || '')) return;
  // Resolve active claims using the same parser as the register. A prior
  // claim becoming active again after a replacement is edited or deleted
  // cannot inherit the decision for that replacement.
  const ids = [...active.values()].map(c => c.commentId).sort((a, b) => a - b);
  let brief, claimChanged = 0, claimSource = 0;
  for (const row of issue.discussion || []) {
    if (row.user?.type !== 'User' || typeof row.body !== 'string') continue;
    const body = row.body.replaceAll('\r\n', '\n').trimEnd();
    if (actors?.has(String(row.user.id)) && /^(?:Claim: .+|Release claim)(?:\n|$)/i.test(body.trim())) {
      claimChanged = Math.max(claimChanged, Date.parse(row.updated_at));
      if (positive(row.id)) claimSource = Math.max(claimSource, row.id);
    }
    if (String(row.user.id) !== maintainer) continue;
    const [first] = body.split('\n', 1);
    if (first === title) {
      const sections = body.split(/^### /m);
      const scope = sections.findIndex(s => /^Scope\n\s*\S/.test(s));
      const criteria = sections.findIndex(s => /^Acceptance criteria\n\s*\S/.test(s));
      const updated = Date.parse(row.updated_at);
      brief = positive(row.id) && Number.isFinite(updated) && scope > 0 && criteria > scope
        ? { id: row.id, source: row.id, updated, digest: fingerprint(row), status: published } : undefined;
      continue;
    }
    if (!brief || !first.startsWith(prefix)) continue;
    if (positive(row.id)) brief.source = Math.max(brief.source, row.id);
    const decision = first.slice(prefix.length);
    const header = first + '\nBrief: ' + brief.id;
    const exact = decision === approved
      ? ids.length > 0 && ids.every(id => positive(id) && id < row.id) &&
        body === header + '\nClaims: ' + ids.join(',')
      : body === header;
    if (!exact || ![pending, approved, changes].includes(decision) ||
        !positive(row.id) || row.id <= brief.id || row.created_at !== row.updated_at ||
        !(Date.parse(row.created_at) > brief.updated)) {
      brief.status = published;
      delete brief.decision;
      continue;
    }
    brief.status = decision;
    brief.decision = fingerprint(row);
    brief.authorizedAt = Date.parse(row.created_at);
  }
  // Remember an observed replacement even if it later becomes prose or
  // disappears. Unrelated discussion does not advance this checkpoint.
  if (brief) brief.source = Math.max(brief.source, claimSource);
  // A changed claim must not inherit a previous participant's clearance.
  if (brief?.status === approved && (!(brief.authorizedAt > claimChanged) || brief.source === claimSource)) {
    brief.status = published;
    delete brief.decision;
  }
  return brief;
}

// Acceptance is the existing independent review of a particular revision,
// not a command, a vote, an open PR or the result of an automated check.
export function requirementsStatus(group, current, revision, stale) {
  const brief = group.requirements;
  if (!brief) return pending;
  if (brief.status !== approved) return brief.status;
  // Negative review decisions do not require an affirmative sign-off digest.
  if (current['Maintainer review'] === changes && !stale.includes('Maintainer review')) return changes;
  // Compare public comment order, not the time a delayed board write landed.
  // Never let the disappearance of a later observed hold revive an older grant.
  const source = current['Requirements source'];
  const displayed = current['Requirements status'];
  // A successful withdrawal is itself evidence, even if the checkpoint
  // write then failed. A nonpositive card needs a strictly newer grant.
  const withdrawn = displayed && ![approved, accepted].includes(displayed);
  if (!group.active.size || (source && (!/^[1-9]\d*$/.test(source) ||
      !positive(Number(source)) || brief.source < Number(source) ||
      (withdrawn && brief.source === Number(source))))) return published;
  const reviewed = current.Revision === revision && current['Reviewed revision'] === revision;
  if (reviewed && !stale.includes('Maintainer review')) {
    if (current['Maintainer review'] === accepted && current.Verification === 'Passed' &&
        !stale.includes('Verification') && group.prs.length &&
        group.prs.every(pr => !pr.draft && !pr.unavailable && pr.ci === 'success')) return accepted;
  }
  return approved;
}
