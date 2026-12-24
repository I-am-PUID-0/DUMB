#!/usr/bin/env bash
# Local reproduction (Linux, jq): bash scripts/security-checks.sh audit|secrets
# Set BASE_SHA and HEAD_SHA to compare a checked-out merge against its base
# and scan the PR commits. SECURITY_DETAILS=1 shows diagnostics locally only.
set -euo pipefail
umask 077
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
tmp=$(realpath "$tmp")
export LC_ALL=C

# Use upstream CLI archives, not a hosted scan service. Verify before extraction.
install_scanner() {
  local tool=$1 version=$2 path=$3 digest=$4
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --retry 3 --max-time 180 "https://github.com/$path/releases/download/v$version/$5" \
    --output "$tmp/archive"
  echo "$digest  $tmp/archive" | sha256sum --check --status
  tar -xzf "$tmp/archive" -C "$tmp" --no-same-owner "$tool"
}

# Never emit findings, paths, diffs or scanner-controlled text in public CI.
details() {
  if [[ ${SECURITY_DETAILS:-} == 1 && -z ${GITHUB_ACTIONS:-} ]]; then
    cat "$1" >&2
  fi
}

audit_tree() (
  cd "$1"
  local flags=(--offline)
  if [[ -n ${GH_TOKEN:-} ]]; then
    flags=()
  else
    # Actions sets the variable to an empty string on PRs; zizmor rejects it.
    unset GH_TOKEN
  fi
  "$tmp/zizmor" --strict-collection --no-config --no-ignores --no-exit-codes \
    --cache-dir "$tmp/cache" --format json --collect all "${flags[@]}" -- .github \
    >"$tmp/$2.json" 2>"$tmp/$2.log" || {
    details "$tmp/$2.log"
    echo "Workflow analysis failed. Reproduce locally with security-checks.sh audit." >&2
    exit 1
  }
  # Match rule, severity, workflow, YAML key path and affected source, not step or line
  # numbers. Use a multiset so duplicate findings cannot cancel each other out.
  jq -cS '.[] | [.ident, .determinations, [.locations[] | [(.symbolic | del(.route.route[]? | select(has("Index")))), .concrete.feature]]]' \
    "$tmp/$2.json" | sort >"$tmp/$2.keys"
)

audit() {
  case "$(uname -m)" in
    x86_64) sha=3e6a301c7a820a2501915f5a9de8c0486da82bdec7965f068477538a98743d43 ;;
    aarch64) sha=aa487c792a7cbbe86e4f8dccd3b66de33b3b51813c090aaa0842d7ea08a3fc35 ;;
    *) exit 2 ;;
  esac
  install_scanner zizmor 1.33.1 zizmorcore/zizmor "$sha" "zizmor-$(uname -m)-unknown-linux-gnu.tar.gz"
  : >"$tmp/base.keys"
  if [[ -n ${BASE_SHA:-} ]]; then
    local entry
    entry=$(git ls-tree "$BASE_SHA" -- .github)
    if [[ -n "$entry" ]]; then
      [[ "$entry" == "040000 tree "* ]] || exit 2
      mkdir "$tmp/base"
      git archive "$BASE_SHA" .github | tar -x -C "$tmp/base"
      audit_tree "$tmp/base" base
    fi
  fi
  audit_tree . current
  comm -13 "$tmp/base.keys" "$tmp/current.keys" >"$tmp/findings"
  if [[ -s "$tmp/findings" ]]; then
    details "$tmp/findings"
    echo "Workflow findings require private review. Run security-checks.sh audit locally." >&2
    exit 1
  fi
}

secrets() {
  case "$(uname -m)" in
    x86_64) arch=x64; sha=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb ;;
    aarch64) arch=arm64; sha=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080 ;;
    *) exit 2 ;;
  esac
  install_scanner gitleaks 8.30.1 gitleaks/gitleaks "$sha" "gitleaks_8.30.1_linux_$arch.tar.gz"
  local range=--all
  if [[ -n ${BASE_SHA:-} ]]; then range="$BASE_SHA..$HEAD_SHA"; fi
  # Ignore repository-provided suppressions, including inline allow comments.
  cat >"$tmp/rules.toml" <<'TOML'
[extend]
useDefault = true

[[allowlists]]
description = "Literal truncated example from the published API authentication guide"
targetRules = ["generic-api-key", "curl-auth-header"]
condition = "AND"
paths = ['^(dev/)?(api/(auth|websocket)/index\.html|llms-full\.txt|search\.json)$']
regexTarget = "secret"
regexes = ['^eyJhbGciOiJIUzI1NiIs\.\.\.$']
TOML
  # Gitleaks also loads .gitleaksignore from the scan root, even with an
  # explicit ignore path. Read the same Git history from an empty worktree.
  GIT_DIR=$(git rev-parse --absolute-git-dir)
  export GIT_DIR GIT_WORK_TREE="$tmp"
  cd "$tmp"
  GIT_TRACE2_EVENT="$tmp/git-events" "$tmp/gitleaks" git --config "$tmp/rules.toml" --gitleaks-ignore-path "$tmp" \
    --ignore-gitleaks-allow --redact=100 --no-banner --no-color --log-level error --verbose --exit-code 3 \
    --log-opts="--diff-merges=first-parent $range" . >"$tmp/scan.log" 2>&1 || {
    status=$?
    details "$tmp/scan.log"
    if [[ $status == 3 ]]; then
      echo "Potential secrets require private review. Run security-checks.sh secrets locally." >&2
    else
      echo "History scan failed. No clean result is available." >&2
    fi
    exit "$status"
  }
  # Gitleaks 8.30.1 can log a Git failure yet exit successfully. At error
  # level clean runs (including allowlisted warnings) have no output.
  if [[ -s "$tmp/scan.log" ]]; then
    echo "History scan logged errors. No clean result is available." >&2
    exit 2
  fi
  # The pinned scanner may swallow a failed git log without stderr. Require
  # Git's own completion record for each log session, not auxiliary commands
  # (e.g. ls-remote can legitimately fail in a local repository).
  if ! jq -es '
    . as $events
    | [.[] | select(.event == "cmd_name" and .name == "log") | .sid]
    | length > 0 and all(.[]; . as $id |
        [$events[] | select(.event == "exit" and .sid == $id) | .code] == [0])
  ' "$tmp/git-events" >/dev/null 2>&1; then
    echo "Incomplete Git history traversal. No clean result is available." >&2
    exit 2
  fi
}

if [[ ${GITHUB_EVENT_NAME:-} == pull_request ]]; then
  # GitHub can rebuild the merge ref against a newer base than the event.
  # Compare like-for-like, and never scan another head on a superseded run.
  [[ $(git rev-parse HEAD^2) == "${HEAD_SHA:-}" ]] || exit 2
  BASE_SHA=$(git rev-parse HEAD^1)
  # Include the checked-out merge resolution as well as the incoming commits.
  HEAD_SHA=$(git rev-parse --verify HEAD)
fi
if [[ ${GITHUB_EVENT_NAME:-} == pull_request || -n ${BASE_SHA:-}${HEAD_SHA:-} ]]; then
  [[ ${BASE_SHA:-} =~ ^[0-9a-f]{40}$ && ${HEAD_SHA:-} =~ ^[0-9a-f]{40}$ ]] || exit 2
  git cat-file -e "$BASE_SHA^{commit}"
  git cat-file -e "$HEAD_SHA^{commit}"
fi
case "${1:-}" in
  audit) audit ;;
  secrets) secrets ;;
  *) echo "Expected audit or secrets" >&2; exit 2 ;;
esac
