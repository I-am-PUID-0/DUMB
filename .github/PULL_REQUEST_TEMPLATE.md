## Summary

Describe the change clearly and concisely.

## Why

Explain the problem this solves or the reason for the change.

## Scope

- [ ] Backend API
- [ ] Setup / install flow
- [ ] Config / schema
- [ ] Service orchestration
- [ ] Embedded UI / proxying
- [ ] Docs
- [ ] Other

## Testing

Describe what you tested and how.

- [ ] Not run (explain below)
- [ ] Manual testing completed
- [ ] Automated tests updated or added
- [ ] Checked local hooks with `make check-hooks` or described equivalent checks for a custom Git setup
- [ ] `make verify` passes inside the DUMB devcontainer
- [ ] `make security` passes when security-sensitive files changed

## Contribution handoff

<!-- Replace the hints on each line. Keep evidence current after a push or rebase. -->
Refs <!-- #123 or I-am-PUID-0/DUMB#123; no closing keywords or completion trailers on fork PRs -->

Scope: <!-- Behavior and boundaries; name any sensitive or release paths. -->

Companions: <!-- Related backend, dashboard or docs PRs and order, or explain why none. -->

Tested SHA: <!-- Full commit tested, from git rev-parse HEAD. -->

Checks: <!-- Replace with commands and results, including make verify. -->

<!-- Use passed, failed, skipped, blocked, pending or exit N per command; separate runs with semicolons. -->

Blockers: <!-- Failures, skips, environment limits and help needed; otherwise None. -->

<!-- Use a draft until ready. Hosted CI is separate from reported local tests. -->

## Checklist

- [ ] PR targets `dev` (unless this is release automation or an exceptional maintainer change)
- [ ] PR title follows Conventional Commits
- [ ] Changes are focused and scoped to one logical change
- [ ] Documentation was updated if behavior changed
- [ ] `.env.example` was regenerated with `make env-example` if `utils/dumb_config.json` changed
- [ ] Sensitive values, secrets, and local-only artifacts were not committed

## Notes

Add rollout notes, migration concerns, screenshots, or anything reviewers should know.
