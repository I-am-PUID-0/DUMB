Refs #NUMBER
Scope: TODO
Companions: TODO
Tested SHA: TODO
Checks: make verify: pending
Blockers: TODO

<!-- Keep those six lines first. Replace NUMBER or use Refs I-am-PUID-0/DUMB#123.
Use plain text and bare URLs only. No Markdown, HTML, square brackets or hidden characters.
Use underscores inside words only. Supply the full commit from git rev-parse HEAD.
For each key choose pass, fail, blocked, skipped or pending. Drafts may use focused.
Explain companion work or why none. State blockers or None. Put details below.
Never use closing keywords. Leave completion trailers to maintainers. -->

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

## Checklist

- [ ] PR targets `dev` (unless this is release automation or an exceptional maintainer change)
- [ ] PR title follows Conventional Commits
- [ ] Changes are focused and scoped to one logical change
- [ ] Documentation was updated if behavior changed
- [ ] `.env.example` was regenerated with `make env-example` if `utils/dumb_config.json` changed
- [ ] Sensitive values, secrets, and local-only artifacts were not committed

## Notes

Add rollout notes, migration concerns, screenshots, or anything reviewers should know.
