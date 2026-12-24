#!/usr/bin/env bash
# Local integration probes: Linux, Git with configured identity, jq, OpenSSL.
# Only scratch commits; no remote, credentials or real findings are involved.
set -euo pipefail
scanner=$(realpath "$(dirname "$0")/security-checks.sh")
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
GIT_AUTHOR_NAME=$(git config user.name)
GIT_AUTHOR_EMAIL=$(git config user.email)
export GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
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
mkdir "$tmp/suppress"
cd "$tmp/suppress"
git init -q
git commit --allow-empty -qm 'initial'
first=$(git rev-parse HEAD)
dummy="ghp_$(openssl rand -hex 18)"
echo "key=$dummy" >fixture
echo 'fixture:github-pat:1' >.gitleaksignore
git add fixture .gitleaksignore
git commit -qm 'attempted suppression'
assert_detected
BASE_SHA=$first HEAD_SHA=$(git rev-parse HEAD) assert_detected

mkdir "$tmp/delta"
cd "$tmp/delta"
git init -q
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
# An ordinary commit remains detectable, even after removing the file.
echo "token=$dummy" >ordinary
git add ordinary
git commit -qm 'control'
git rm -q ordinary
git commit -qm 'remove control'
BASE_SHA=$merge HEAD_SHA=$(git rev-parse HEAD) assert_detected
echo 'Workflow delta, duplicate, merge-only, deletion and redaction checks passed.'
