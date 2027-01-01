# Contributing to DUMB

Thanks for contributing to DUMB.

## Coordinate before coding

For people and coding agents: search the [shared DUMB project](https://github.com/users/I-am-PUID-0/projects/7)
and open PRs across DUMB, dmbdb and DUMB_docs. Reuse the issue that describes
the work, or open one in the repository that owns the problem. Post **one
comment** there, starting with `Claim:`, before editing. For example:

```text
Claim: distinguish intentionally skipped setup choices from unresolved inputs
Component: setup review, optional service selection
Repositories: DUMB, dmbdb, DUMB_docs
Acceptance: turning off an optional service no longer blocks a saved run
Dependencies: confirm the backend status contract before changing the UI
```

Name the specific area, not an entire repository. Coordinate any overlaps on
the issue. Link companion PRs as they open, and post `Release claim` on its
own to withdraw your claim. Anyone can declare scope; only invited accounts'
claims are recognised automatically. Otherwise wait for the maintainer to
confirm the claim. Check the **Coordination** and **Review queue** views in
the shared project. Assignment tracks maintainer responsibility, not who is
coding. Contributors need no project write access.

The maintainer controls risk, acceptance, approvals and merges. A claim is
not permission to change a sensitive design.

Discuss service lifecycle, startup, updates and configuration before coding.
Get explicit maintainer agreement before changing authentication, credentials,
backups, migrations, destructive operations or privileged workflows. Use private
reporting for suspected vulnerabilities. Keep credentials and personal data
out of issues, logs and examples.

### Requirements and permission to start

For a tracked contribution, read the issue before editing and before handing
off. The maintainer publishes technical requirements there. The project
summarizes the decision; it is not an access control or a source of merge
permission. If a comment and the board disagree, pause and check the issue
with the maintainer. Do not start from a claim or a published brief alone.

| Requirements status | Meaning |
| --- | --- |
| Pending requirements | Scope has not been published, is on hold, or cannot currently be confirmed. |
| Requirements published | Read the brief and flag conflicts. Wait for explicit permission to code. |
| Approved for development | The owner cleared the current claim for this brief only. |
| Changes requested | Address the stated concern before proceeding. This is not acceptance. |
| Accepted | The approved scope has current independent verification, maintainer acceptance and successful CI on all linked ready PRs. This does not merge or release anything. |

**Owner publication:** write a new, manually reviewed issue comment in
this format. Use technical content only. Do not copy conversations, logs,
private findings, identifiers, names, mentions, contact details, credentials
or deployment information. Use synthetic examples. The register never sends
a message or republishes the requirements body. GitHub displays the account
that posted the comment; notification delivery depends on subscription
settings. Check the issue directly rather than relying on email.

```markdown
## Maintainer requirements

Requirements published. Wait for explicit approval before coding.

### Scope
Describe the bounded change and exclusions.

### Acceptance criteria
- State observable results and tests, including failures.
```

**Owner decisions:** after checking the brief and each active claim, post a
separate issue comment. Use the numeric suffix after `#issuecomment-`
in each reviewed comment's permalink, not the issue number or user ID.
For approval, list all active claim comment numbers in increasing order,
comma-separated without spaces. Only the owner can issue this decision.

```text
Requirements decision: Approved for development
Brief: 123456
Claims: 123450
```

To hold work, use only the first two lines, replacing the decision with
`Changes requested` or `Pending requirements`. Publish a new brief for
changed scope. Use a fresh claim comment rather than editing one in place.
An edited claim cannot be cleared. Do not edit or delete commands to
change a decision. New or edited requirements, changed claims and
incomplete discussions require fresh confirmation.

**Replacing a cleared claim:** stop work first. The owner must post a hold
on the current brief and confirm the hold on the board **before** the
contributor releases or replaces the claim. Verify that **Requirements
status** shows the hold and **Requirements source** has reached at least
the hold's comment number (inspect the item's fields, not just the view).
Then post the replacement and wait for a new decision naming the exact
active claim comments. Never treat the old decision as permission for a
different scope.

The register reads snapshots, not a complete event history. It remembers
observed replacements, but cannot detect a comment created and deleted or
edited into unrelated text between reads. Such a comment cannot replace a
cleared scope or transfer its approval. If a change was attempted without
a confirmed hold, stop, notify the maintainer on the issue and complete
the hold procedure before resuming. Do not post private details.

A comment cannot declare acceptance. The maintainer records **Reviewed
revision** matching **Revision**, **Verification: Passed** and
**Maintainer review: Accepted**
after independent review. New revisions invalidate that evidence.

The register uses roles rather than repeating account names. Read the
issue for who claimed a task. Owner-reviewed technical summaries are separate
from claim text; an issue without a summary points back to the claim. The
normal issue, delivery and review workflows remain independent.

#### Operating the register

Before migration, review the entire roster and plan and validate them with
`configuration()` in `scripts/coordination.mjs`. Plan summaries are public.
Use short technical text starting with an ASCII letter or digit, at most
850 characters. Use spaces and simple punctuation; replace slashes (for
example, use “UI and API”), links, dotted names, mentions, long digit
strings and private details. The format check does not replace human review.

Before deployment, copy the reviewed `COORDINATION_ACTORS` (comma-separated
numeric account IDs) and `COORDINATION_PLAN` (technical scope mapping) from
Actions variables into **repository Actions secrets with the same names**.
Both settings must be nonempty. For a new installation or an existing one
with missing variables, use the owner's numeric account ID for an absent
roster and `{}` for an absent plan. Never replace a populated value with
a default. Do not paste values into logs or PRs. These settings grant no
access. The register reads only the encrypted copies; update them when
the roster or plan changes.

After integration, use **Coordination register** on the default branch:

1. On an existing board, run **preview** first and review the proposed
   changes and each view's column check. A new board may need setup
   before preview can run. Avoid concurrent view edits throughout setup:
   GitHub replaces the column list and cannot apply it conditionally.
   If the ordered API read fails, the register can use the public GitHub
   table for ordering only. The view identity, timestamp and exact field
   membership must agree with the authenticated API. If preview reports
   **column order unconfirmed**, stop and inspect the affected view. Wait
   for a successful preview before retrying. Normal sync does not read layouts.
2. Run **setup** for a missing or partially installed view, missing
   requirements field or missing column. This is a write operation: it
   adds missing fields and views and then reconciles cards and eligible
   issue statuses. A saved column may remain live even if its confirmation
   fails. Inspect both views, preview again and resume setup once the
   reads succeed. Setup skips columns already present.
3. Check both views and the source issues. Run **preview** again and then
   **sync** to verify convergence. Investigate unconfirmed writes in the
   run summary even when other cards succeeded.

Requirements source records only a public comment number, not the account
or comment body. A withdrawal takes effect before progress recovery. If
the register has withdrawn clearance, confirm the scope and post a fresh
decision; never clear the checkpoint to restore a prior grant.

For rollback, use **Actions → Coordination register → … → Disable workflow**
and confirm there are no queued or running register jobs. A code rollback
alone cannot revoke a project field.

1. Check the source issues as well as the badges. Post an owner hold
   (**Pending requirements**) for each outstanding grant. Verify the
   unedited owner comment and its reference to the current brief.
2. While paused, set each affected card to **Pending requirements** and
   record the validated hold's comment number in **Requirements source**
   if the field is blank or lower. Never decrease a checkpoint. Re-read
   both fields to confirm the withdrawal, even if the badge was already
   pending. If the source is invalid or either write fails, keep the
   register disabled. Compare the issue comments to the two card fields
   and correct them manually; there is no per-issue sync command.
3. Preserve both fields and their values. Hide both columns on both views
   and confirm no obsolete approvals remain visible. Do not resume an
   older version that logs unprotected configuration. Once the configuration
   is protected and all holds are verified, use **Enable workflow**, preview,
   run setup and require fresh decisions for withdrawn grants.

## Handoff to the maintainer

Open a draft for early coordination. Focused tests are useful while iterating;
do not bypass installed hooks. Before requesting review, run the full gate on
the clean revision you intend to submit. If blocked, keep the PR in draft and
explain the environment, checks that passed, failure and help needed. Refresh
the evidence after each push or rebase. A pending approval is not a test result.

Start the PR description with **six consecutive plain-text lines** in this
order, even when using a CLI. Replace the examples, including the issue number;
do not include a heading, blank line, Markdown fence, HTML or backticks in the
header. Normal Unicode text and plain URLs are welcome. Avoid square brackets,
backslashes, pipes, dollar signs, asterisks, tildes and invisible control
characters. Use underscores only inside words or keys. Add links with custom
text, code samples and other free-form details **after** Blockers.

```text
Refs I-am-PUID-0/DUMB#123
Scope: Display the new setup state without changing other states
Companions: None because the API already returns this state
Tested SHA: FULL_COMMIT_SHA
Checks: make verify: pass
Blockers: None
```

Use a local `Refs #123` or a full ecosystem reference as shown. State the
affected behavior and boundaries, companion PR links or why none are needed,
and the full tested commit from `git rev-parse HEAD`. Use the exact check keys
above once each with `pass`, `fail`, `skipped`, `blocked` or `pending`. Separate
entries with semicolons. Drafts can instead use `Checks: focused: pass`. List
gaps in Blockers or write `None`. Include actual commands, counts, environment
and separate hosted evidence below. Leave completion trailers to maintainers.

The **Contribution evidence (advisory)** Actions summary flags missing details
and highlights sensitive changes for manual review. The workflow normally loads the reviewer
from the base branch. Review workflow changes themselves before relying on
their output. This summary cannot prove a local test ran or authorize a
merge. Maintainers independently check issues, changed files and CI. Fork
checks may require approval before they start.

## Opening issues

Prefer the repository issue forms. If you open an issue from a CLI, start the
title with `[BUG]`, `[FEATURE]` or `[HELP]`. Unambiguous `fix:`, `feat:` and `perf(scope):`
titles also work. On first intake, missing bug or feature metadata and the
question label for help requests can be added after checking existing triage.
GitHub cannot atomically reserve an empty issue type. Wait for intake to finish
before confirming or correcting the final type and voting label. Setting
Feature can add the enhancement label when safe. If a maintainer removes
that label, restore it explicitly to opt back in. Changing the type alone
does not remove a label.

Only eligible open enhancements receive a voting reminder. Adding the label
does not reassign an issue. Conflicting bug or help signals, non-Feature
types, and duplicate, invalid or wontfix labels suppress the reminder.
Use a separate issue for each distinct problem.

## Voting on feature requests

Add a **thumbs-up reaction to the opening post** of an existing feature
request. Reactions on comments and separate +1 replies do not count.
Votes help maintainers prioritise work but do not guarantee a delivery date.

## Branch Model

- `dev` is the default collaboration branch.
- `master` is the production and release branch.
- Open normal feature and bugfix PRs to `dev`.

## Basic Workflow

1. Fork the repository.
2. Create a branch from `dev`.
3. Make focused changes with clear commit messages.
4. Run relevant checks before opening a PR.
5. Open your PR to `dev`.

## Local Checks

The devcontainer installs local Git hooks with `pre-commit` after dependencies are
installed. Commits and pushes from VS Code or a terminal inside the devcontainer
run `make verify` before Git accepts the operation.

When invoked as root in the DUMB devcontainer, `make verify` runs the same checks
as the checkout's unprivileged owner in disposable mount and process namespaces.
Runtime directories, temporary files and tool caches are isolated from the live
development instance; the controller and its data are left running and untouched.
This avoids testing service-ownership contracts as root and prevents verification
from reading or changing the devcontainer's persistent service state. Outside
that root devcontainer context, run verification as your normal development user.
The generated Git launchers enter isolation before `pre-commit` temporarily
shelves unstaged edits, so local verification fixes work before they are committed.
Tests explicitly requiring controller-root privileges are skipped in this
unprivileged gate, as on CI; a passing gate does not imply root runtime qualification.
Normal cancellation restores shelved edits. Pre-commit recovery patches remain
private in Git metadata, outside disposable runtime storage, if cleanup is interrupted.

The devcontainer does not assign a maintainer identity. On create/attach it keeps
an existing repository-local identity, or copies a complete global identity into
the bind-mounted checkout so it survives container rebuilds. For a new checkout,
configure your own identity once with `git config --local user.name` and
`git config --local user.email`, or provide both `GIT_USER_NAME` and
`GIT_USER_EMAIL` as explicit devcontainer environment values.

Git does not copy hooks when cloning a fork. Run `make check-hooks` in the
checkout you actually commit from. A custom `core.hooksPath` is preserved;
in that case, wire `make verify` into your existing hooks. GitHub web edits
and bypassed hooks still depend on the independent CI checks.

To install the same hooks manually in an existing checkout:

```bash
bash .devcontainer/install-hooks.sh
make check-hooks
```

Run the full backend gate on the revision submitted for review:

```bash
make verify
```

If the Black formatting gate fails, apply the formatter and then re-run verification:

```bash
make format
make verify
```

`make verify` is intentionally check-only so it matches CI and pre-push behavior;
it reports formatting drift but does not rewrite files.

The core checks include:

```bash
poetry run python scripts/verify_project.py
poetry check --lock
poetry run black --check api utils tests scripts
poetry run ruff check api utils tests scripts
PYTHONPYCACHEPREFIX=/tmp/dumb-pycache poetry run python -m compileall -q api utils tests scripts
poetry run python -m unittest discover -s tests
```

`verify_project.py` checks project metadata, JSON config files, `.env.example` sync, workflow permissions, and test discovery scaffolding. Poetry lock consistency is checked before install. Black and Ruff are required gates. The temp pycache prefix avoids failures from root-owned `__pycache__` directories created by devcontainer/runtime processes.

When changing `utils/dumb_config.json`, regenerate `.env.example` before running verification:

```bash
make env-example
```

`make verify` checks that `.env.example` is current, but it does not rewrite the file for you. Use `make env-check` when you only want to check generated env-file drift.

Dependency scanning and dependency vulnerability auditing now live in one command:

```bash
make security
```

`make security` runs `pip-audit` and the local project secret scan script in `scripts/security_scan.py` (for obvious hard-coded secrets).

## Disposable Service Update Regressions

Updater changes can be exercised without downgrading a live DUMB deployment. The
retained regression suite creates a fresh container, `/config`, and `/data` tree
for every case; installs the configured previous release; updates it through the
real DUMB API; verifies application health; and removes the disposable state.

Build the local regression image first with `make regression-image`. It pulls
and extends the current published DUMB development image with the dependencies
needed by `main.py` and tags it `dumb-regression-base:local`. Each worker then
bind-mounts the current checkout's `main.py`, `api/`, and `utils/`, so the tested
service lifecycle code is the latest working tree rather than the older code
baked into that base image. Cases are defined in
`scripts/service_update_regression_matrix.json`. Qualified cases run by default,
while pending entries document services that still need deterministic versions,
dependencies, or safe credential fixtures.

Run two cases concurrently (the recommended default for a development machine):

```bash
python scripts/regression_service_updates.py --jobs 2
```

The equivalent Make target is `make regression-service-updates`; override
`REGRESSION_JOBS` and pass extra suite arguments through `REGRESSION_ARGS`.
Run this Docker-backed target from a host/workbench shell with Docker access,
not from a devcontainer that lacks the Docker socket.

Run selected cases or deliberately qualify pending coverage:

```bash
python scripts/regression_service_updates.py --jobs 2 \
  --case pulsarr-release --case nzbdav-release
python scripts/regression_service_updates.py --jobs 1 \
  --case nzbdav-prebuilt-rc
python scripts/regression_service_updates.py --jobs 2 \
  --include-pending --case tautulli-release
```

Anonymous GitHub API quotas are small and parallel source tests consume them
quickly. The harness fails fast instead of sleeping until a distant quota reset.
When explicitly appropriate on a trusted development machine, add
`--use-gh-auth-token`; the runner reads the current `gh` CLI token without
printing it, places it only in each disposable private config, and deletes that
config during normal cleanup.

Each worker uses isolated service state and a shared verified install cache under
the workspace parent. Reports and per-case stdout/stderr are written beneath
`.regression-reports/` and are ignored by Git. Keep concurrency bounded: source
builds such as Seerr, InfiniDysk, and Traefik Proxy Admin can consume substantial CPU,
memory, network bandwidth, and temporary storage.

The `nzbdav-prebuilt-rc` case starts an older fixed RC, changes the saved target
to DUMB's `prerelease` selector through the API, and verifies that the
architecture-specific archive update leaves both the frontend and backend
healthy. Matrix cases with `target_version` use the configured-target update
path by default; `update_target: channel` exercises a moving release channel,
and cases without either continue to exercise **Override + latest**.

Maintainers can also dispatch the **Service Update Regression** workflow. It
runs the qualified matrix independently on the native X64 and ARM64 self-hosted
runner pools and retains each architecture's report as a workflow artifact.
Credential-free install-only cases (currently Zurg) validate downloadable
runtime artifacts without contacting a provider account; provider-backed health
tests require a deliberately supplied disposable credential and are not part of
the default workflow.

## Pull Request Expectations

- Use Conventional Commit style for PR titles and commits.
- Include a concise summary and testing notes.
- Start with an existing issue or open one for the change. Use a short-lived
  branch and a focused PR against `dev`. Reference issues with `Refs #123`;
  closing keywords can close them before a stable release.
- Maintainers: check the latest revision's CI, reviews and cross-project impact
  before squash merging. For each issue fully addressed by this change, end
  the squash message with a separate `Issue-ready: #123` line in the final
  trailer block, after a blank line. Check the actual merge message, not just
  the branch commits. Do not mark partial fixes or unrelated issues ready.
  For a completing owner PR put the same standalone trailer in the PR body
  when ready for review. Active work then moves to In review. Refs alone
  never marks a partial PR complete. After squash, the Merged to dev label
  and project column mean the change is not yet available to test. Only a
  successful dev image publication adds Available in dev image and sends
  testing instructions. Both delivery stages use the native In review status;
  stable publication links the release and completes eligible tested items.
  For project-only retries use Issue delivery stages on dev: preview checks
  the Status options, setup adds missing delivery stages, sync refreshes
  columns from issue labels, and backfill recovers merges since dev-build.
  None of these actions posts a testing announcement.
  Non-owner dispatches never receive the project token; their board changes
  can lag until the next six-hour sync. Before promoting a stable release,
  confirm it includes the current issue updater. Avoid manual board edits
  during setup; GitHub cannot atomically compare and replace options.
- Add docs updates when behavior changes.

## Dependabot and CI Notes

- Dependabot updates are targeted to `dev`.
- Conventional commit checks run on PRs to `dev` and `master`.
- Hosted CI and security checks run independently. A shorter hosted path does not replace local verification or maintainer acceptance.
- Release automation remains pinned to `master`.

### Image announcements and diagnostics

The image workflow announces each new stable release and successful development
build to Discord. Use a conventional squash title and explicit `Refs #123` or
`Issue-ready: #123` lines to link the relevant issues. The first announcement
per channel links dashboard history; later ones compare the exact dashboard
commits, not the current branch tip. The message links the build summary for
dependency-only rebuilds.

Delivery receipts live in `refs/notes/dumb-discord-dev` and
`refs/notes/dumb-discord-master`. Each has one note anchored to the first
publication, with the last confirmed `sent` receipt retained while a new batch
is `pending`. A receipt identifies the backend, dashboard and both platform
digests. An identical artifact is not replayed. A rebuild with changed
artifacts is a new announcement, even in the same workflow run. Only
explicit rate-limit refusals retry automatically. For uncertain delivery,
check the run's confirmed part count and the actual channel **before** any
retry. Reconcile missing parts manually and correct the receipt only after
verification. A pending receipt blocks the entire channel, not just that
commit. For confirmed delivery, copy `pending` to `sent` and set `pending` to
`null` in that note. Never clear pending just to force another post.
Development advances `dev-build` with the final receipt. Rerunning the
announcement job with identical artifacts can repair a stale tag without
replaying messages; the publisher refuses to move it backwards.

For a temporary troubleshooting image, the repository owner can manually run
**Build diagnostic image** from `dev` and choose the published `dev` or `latest`
base. This creates a run-specific `dumb-diagnostics` package on GHCR. Share the
exact image digest from its summary, not a floating tag. No DUMB release tags,
issue transitions or announcements are triggered. Use a separate test stack
and run `docker exec dumb-test dumb-snapshot --samples 6 --interval 5` to
collect aggregate resource and startup data.

## Full Contributor Guide

For full guidance, see:

- <https://dumbarr.com/contributing>

### Coordinating issue status

The [register](https://github.com/users/I-am-PUID-0/projects/7/views/8)
tracks work independently of approval and delivery. Its trusted DUMB workflow
uses the project credential described below for the board. Each repository
sets **only its own** issue statuses with its built-in Actions token. No
additional secret or contributor permission is needed. Keep the project
credential in DUMB; never give it repository write access.

Dashboard and docs status workflows check the latest trusted register run
for pending transitions. They recheck issue and PR metadata before applying
a change. The next register sync checks the receipt. If the source changed,
wait for the next sync rather than replaying an old run. Owner dispatches
must use the default branch. Use a fresh run, not a rerun.

To pause a coordination move, add the **manual status** label to the issue
first. Each local writer checks it before writing. A project-only edit to
Progress origin cannot revoke an already published proposal: the companion
cannot read the project. It accepts only the latest successful proposal
at load time, up to 55 minutes old. A new register run or expiry prevents
new loads but does not cancel an already running job. The local writer
rechecks the issue label immediately before writing. Keep the label until
a new sync completes and any local status run finishes. This affects coordination,
not release handling. Detached open PRs require manual withdrawal.

A failed row is reported separately and cannot erase another issue's
confirmed receipt. The register checks up to eight recent companion runs
within four hours, including runs before a later no-op. A receipt must
still match the exact issue revision, transition and current board state.
An unreadable historical run does not discard other receipts. If a match
cannot be established during an incomplete scan, the intent stays pending.

After an interrupted status update, compare the issue with the project and
check whether a maintainer moved it. Ambiguous changes stay manual. Only
for a verified draft originally promoted from Todo to In progress, the
owner can return progress tracking to automation: dispatch **Coordination
register** in **sync** mode with `resume_progress` set to the issue key and
exact current REST `updated_at`, e.g. `dmbdb#123@2026-01-01T12:00:00Z`.
This restores the progress marker; it does not move the issue.

### Community and maintenance checks

Open issues with the `enhancement` label in DUMB and dmbdb appear in
[Community Requests](https://github.com/users/I-am-PUID-0/projects/7/views/7)
when added to the project. New requests receive a voting hint once. The
six-hourly **Community and maintenance** workflow counts thumbs-up reactions
on the opening post and updates only the numeric Votes field on active items.
The board's auto-add rules own membership. For this user-owned project, set
the DUMB Actions secret `PROJECT_VOTES_TOKEN` to a dedicated expiring classic
token with `project` scope. This scope is account-wide for projects; it is
not the release credential. Without it the report still works, but no project
fields are written. Manual runs default to read-only. On a missing item check
the label, archive and board membership; never reset triage to fix a vote.

The maintenance job monitors trusted default-branch scheduled checks and the
manually run service regression. Two consecutive docs failures or one other
failure in the last 48 hours open an owner-assigned tracking issue. A later
failure refreshes its run link; recovery closes only the matching bot issue.
Unavailable workflows are reported without changing issues. Review sensitive
findings locally. Never paste logs or credentials into a public ticket.

Run `node --test scripts/community.test.mjs scripts/issue-lifecycle.test.mjs`
for the contracts. Run `node scripts/community.mjs votes` or
`node scripts/community.mjs maintenance` for a read-only report.

### Dependabot maintenance

Use **Actions → Dependabot maintenance → Run workflow → preview** on the
default branch to see each decision without writing. Add the `manual merge`
label to hold a PR before the next run. Removing the label makes it eligible
for evaluation again; it does not guarantee a merge.

Every two hours, an enabled repository can take **one** action: ask
Dependabot to rebase a stale update, or squash an eligible PR. It waits for
successful integration CI, checks the actual signed commit and the complete
manifest/lock change against the [package policy](scripts/dependabot_policy/policy.py)
and registry hashes, and requires fresh full CI against the current base.
A rebase is never merged in the same run. The read-only planner can report
a conflict-free candidate as blocked on an owner-controlled branch. It must
still verify all independent checks. Only the separate writer can confirm
eligibility: it must see the exact PR as clean both before and after
rechecking those checks. No blocked or unknown writer state is accepted.

Unknown changes, major releases, Actions, images, credential and database
packages, failed checks and unresolved review feedback need a maintainer.
Only listed stable patch updates and a small subset of minor updates
qualify. A known CodeRabbit bot skip is not an approval. CodeQL must
report success on the current PR. A neutral result or a scan of the base
branch alone does not qualify. DUMB and DUMB_docs require Actions,
JavaScript/TypeScript and Python analysis; the dashboard requires its
JavaScript/TypeScript analysis.

The owner enables each repository separately with the Actions variable
`DEPENDABOT_MERGE_ENABLED=true` and can pause future writes by setting it
to `false`. Cancel any active run separately. The dedicated Actions secret
`DEPENDABOT_MERGE_TOKEN` needs a fine-grained owner token scoped to the
participating repositories with Contents and Pull requests read/write.
Without the secret, an enabled run can only report decisions; the next run
after it is saved can act on a fresh plan. Only the final step on a fresh
hosted runner receives the secret. Never put it in
a PR workflow. The dashboard and docs workflows pin this policy to a
reviewed DUMB commit; update both checkout pins together when adopting a
new policy. No candidate checkout, review approval or ruleset change is
part of this process. GitHub pins the head, not the target, in the merge
request. The workflow checks both live refs immediately beforehand and
verifies the resulting parent and tree. Avoid concurrent manual merges;
a mismatch needs inspection, not an automatic retry or revert.
