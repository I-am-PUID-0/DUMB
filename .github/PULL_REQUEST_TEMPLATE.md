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

## Related Issues

Use `Refs #123` for related issues, not auto-closing keywords. For a completing change, include a standalone `Issue-ready: #123` line with the real issue number. Preserve it in the final squash trailer (see CONTRIBUTING.md).

## Checklist

- [ ] PR targets `dev` (unless this is release automation or an exceptional maintainer change)
- [ ] PR title follows Conventional Commits
- [ ] Changes are focused and scoped to one logical change
- [ ] Documentation was updated if behavior changed
- [ ] `.env.example` was regenerated with `make env-example` if `utils/dumb_config.json` changed
- [ ] Sensitive values, secrets, and local-only artifacts were not committed

## Notes

Add rollout notes, migration concerns, screenshots, or anything reviewers should know.
