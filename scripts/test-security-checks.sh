#!/usr/bin/env bash
# Local integration probes: Linux, Git with configured identity, jq, OpenSSL.
# Only scratch commits; no remote, credentials or real findings are involved.
set -euo pipefail
scanner=$(realpath "$(dirname "$0")/security-checks.sh")
tmp=$(realpath "$(mktemp -d)")
trap 'rm -rf -- "$tmp"' EXIT
GIT_AUTHOR_NAME=$(git config user.name)
GIT_AUTHOR_EMAIL=$(git config user.email)
export GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
# Git hooks export repository locations that can redirect even a fresh
# git init or commit into the caller. Keep only its configured identity.
unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
unset GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX GIT_IMPLICIT_WORK_TREE
unset GIT_CONFIG GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_TEMPLATE_DIR
unset GIT_SHALLOW_FILE GIT_GRAFT_FILE GIT_REPLACE_REF_BASE GIT_NAMESPACE
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
init_scratch() {
  mkdir "$tmp/$1"
  cd "$tmp/$1"
  git init -q --template=
  [[ $(git rev-parse --absolute-git-dir) == "$tmp/$1/.git" ]]
  [[ $(git rev-parse --show-toplevel) == "$tmp/$1" ]]
}
export GH_TOKEN='' GITHUB_ACTIONS=true SECURITY_DETAILS=1
unset GITHUB_EVENT_NAME BASE_SHA HEAD_SHA
assert_detected() {
  local status=0
  bash "$scanner" secrets >result 2>&1 || status=$?
  [[ $status == 3 ]]
  grep -q 'Potential secrets require private review' result
  if grep -qF "$dummy" result; then exit 1; fi
}
# A checkout-supplied ignore cannot suppress a finding in either scan mode.
init_scratch suppress
git commit --allow-empty -qm 'initial'
first=$(git rev-parse HEAD)
# Gitleaks 8.30.1 can return 0 after git log fails. Exercise both
# the failure and an allowed Git warning against a clean history.
mkdir "$tmp/bin"
REAL_GIT=$(command -v git)
export REAL_GIT
cat >"$tmp/bin/git" <<'SH'
#!/usr/bin/env bash
for arg; do
  if [[ "$arg" == log ]]; then
    if [[ ${PROBE:-} == silent ]]; then exit 128; fi
    if [[ ${PROBE:-} == error ]]; then
      echo 'fatal: cannot read object: Permission denied' >&2
      exit 128
    fi
    echo 'warning: exhaustive rename detection was skipped due to too many files.' >&2
    break
  fi
done
exec "$REAL_GIT" "$@"
SH
chmod +x "$tmp/bin/git"
PATH="$tmp/bin:$PATH" PROBE=warning bash "$scanner" secrets
for probe in error silent; do
  status=0
  PATH="$tmp/bin:$PATH" PROBE=$probe bash "$scanner" secrets >result 2>&1 || status=$?
  [[ $status == 2 ]]
  grep -q 'No clean result is available' result
  if grep -q 'Permission denied' result; then exit 1; fi
done
dummy="ghp_$(openssl rand -hex 18)"
echo "key=$dummy" >fixture
echo 'fixture:github-pat:1' >.gitleaksignore
git add fixture .gitleaksignore
git commit -qm 'attempted suppression'
assert_detected
BASE_SHA=$first HEAD_SHA=$(git rev-parse HEAD) assert_detected

init_scratch delta
git commit --allow-empty -qm 'no workflows'
empty=$(git rev-parse HEAD)
mkdir -p .github/workflows
workflow=.github/workflows/check.yml
cat >"$workflow" <<'YAML'
name: Example
on: pull_request
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
YAML
git add "$workflow"
git commit -qm 'baseline'
base=$(git rev-parse HEAD)
# The first workflow must be audited rather than failing an empty git archive.
if BASE_SHA=$empty HEAD_SHA=$base bash "$scanner" audit >result 2>&1; then exit 1; fi
grep -q 'Workflow findings require private review' result
git switch -qc topic
sed -i '/steps:/a\      - run: echo hello' "$workflow"
git commit -qam 'move existing finding'
head=$(git rev-parse HEAD)
BASE_SHA=$base HEAD_SHA=$head bash "$scanner" audit
echo '      - uses: actions/checkout@v4' >>"$workflow"
if BASE_SHA=$base HEAD_SHA=$head bash "$scanner" audit >result 2>&1; then exit 1; fi
grep -q 'Workflow findings require private review' result
git restore "$workflow"
git switch -q --detach "$base"
echo "base" >other
git add other
git commit -qm 'base moved'
git merge --no-ff --no-commit -q topic
# The only credential-shaped text is introduced by the merge resolution.
dummy="ghp_$(openssl rand -hex 18)"
echo "token=$dummy" >fixture
git add fixture
git commit -qm 'merge resolution'
merge=$(git rev-parse HEAD)
assert_detected
BASE_SHA=$base HEAD_SHA=$merge assert_detected
GITHUB_EVENT_NAME=pull_request BASE_SHA=$base HEAD_SHA=$head assert_detected
# An ordinary commit remains detectable, even after removing the file.
echo "token=$dummy" >ordinary
git add ordinary
git commit -qm 'control'
git rm -q ordinary
git commit -qm 'remove control'
BASE_SHA=$merge HEAD_SHA=$(git rev-parse HEAD) assert_detected
echo 'Workflow delta, duplicate, merge-only, deletion and redaction checks passed.'
