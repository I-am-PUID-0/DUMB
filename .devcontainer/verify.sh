#!/usr/bin/env bash
# Keep Git's full verification gate separate from the controller's runtime state.
set -euo pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)

fail() {
    printf 'DUMB verification: %s\n' "$*" >&2
    exit 64
}

inside_namespace=false
if [[ "${1:-}" == --namespace ]]; then
    [[ $# -ge 2 && $(id -u) -eq 0 && $$ -eq 1 ]] ||
        fail 'The internal verification mode requires a new PID namespace.'
    original_namespace=$2
    shift 2
    namespace=$(readlink /proc/self/ns/mnt)
    [[ "$original_namespace" =~ ^mnt:\[[0-9]+\]$ && "$namespace" != "$original_namespace" ]] ||
        fail 'Refusing verification mounts in the original mount namespace.'
    [[ $(findmnt -rn -o PROPAGATION /) == private ]] ||
        fail 'Verification requires private mount propagation.'
    inside_namespace=true
fi

forward_arguments=("$@")
hook_type=
hook_arguments=()
if [[ "${1:-}" == --hook ]]; then
    [[ $# -ge 2 && ( "$2" == pre-commit || "$2" == pre-push ) ]] ||
        fail 'The hook type must be pre-commit or pre-push.'
    hook_type=$2
    shift 2
    hook_arguments=("$@")
else
    [[ $# -eq 0 ]] || fail 'Unexpected verification arguments.'
fi

if [[ "$inside_namespace" == false ]]; then
    cd -- "$repo_root"
    if [[ $(id -u) -ne 0 ]]; then
        if [[ -n "$hook_type" ]]; then
            hooks_directory=$(git rev-parse --path-format=absolute --git-path hooks)
            recovery_directory=$(git rev-parse --path-format=absolute --git-path dumb-precommit)
            if [[ ! -e "$recovery_directory" && ! -L "$recovery_directory" ]]; then
                mkdir -m 0700 -- "$recovery_directory"
            fi
            [[ -d "$recovery_directory" && ! -L "$recovery_directory" && \
                $(stat -Lc '%u:%a' "$recovery_directory") == "$(id -u):700" ]] ||
                fail 'The Git pre-commit recovery directory must be owned by this user and private (0700).'
            # pre-commit's unstaged patch is recovery data, not disposable cache.
            # Keep it outside the namespace even if cancellation needs SIGKILL.
            export PRE_COMMIT_HOME="$recovery_directory"
            exec /venv/bin/python -c '
import signal
from pre_commit.main import main

def interrupted(signum, frame):
    # A second signal must not interrupt staged_files_only restoring the patch.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM, interrupted)
signal.signal(signal.SIGINT, interrupted)
raise SystemExit(main())
' hook-impl \
                --config .pre-commit-config.yaml --hook-type "$hook_type" \
                --hook-dir "$hooks_directory" -- "${hook_arguments[@]}"
        fi
        exec make verify-checks
    fi
    [[ -f /.dockerenv && -x /venv/bin/python && -x /opt/poetry/bin/poetry ]] ||
        fail 'Root verification requires the DUMB development container.'
    for program in unshare mount umount findmnt setpriv setsid stat; do
        command -v "$program" >/dev/null || fail "Required tool is missing: $program"
    done
    original_namespace=$(readlink /proc/self/ns/mnt)
    namespace_pid=
    cancel_namespace() {
        trap - INT TERM
        if [[ -n "$namespace_pid" ]]; then
            # --fork does not forward TERM. Its one recorded child is PID 1
            # inside the new namespace, where the hook can restore its patch.
            namespace_child=
            read -r namespace_child < "/proc/$namespace_pid/task/$namespace_pid/children" || true
            if [[ "$namespace_child" =~ ^[0-9]+$ ]]; then
                kill -TERM "$namespace_child" 2>/dev/null || true
            fi
            deadline=$((SECONDS + 12))
            while kill -0 "$namespace_pid" 2>/dev/null && ((SECONDS < deadline)); do
                sleep 0.05
            done
            if kill -0 "$namespace_pid" 2>/dev/null; then
                printf '%s\n' 'DUMB verification: cancellation grace expired; recovery patches remain in Git metadata (dumb-precommit).' >&2
            fi
            kill -KILL "$namespace_pid" 2>/dev/null || true
            wait "$namespace_pid" 2>/dev/null || true
        fi
        exit "$1"
    }
    trap 'cancel_namespace 130' INT
    trap 'cancel_namespace 143' TERM
    # unshare --fork ignores INT/TERM itself. Supervise its exact PID, and use
    # its parent-death signal to terminate only the new namespace on cancel.
    unshare --mount --pid --fork --mount-proc --kill-child=KILL \
        --propagation private -- bash "$repo_root/.devcontainer/verify.sh" \
        --namespace "$original_namespace" "${forward_arguments[@]}" <&0 &
    namespace_pid=$!
    set +e
    wait "$namespace_pid"
    result=$?
    set -e
    trap - INT TERM
    exit "$result"
fi

read -r verification_uid verification_gid < <(stat -Lc '%u %g' "$repo_root")
[[ "$verification_uid" -gt 0 && "$verification_gid" -gt 0 ]] ||
    fail 'The checkout must have a non-root development-user UID and GID.'
for target in /tmp /config /data /log /healthcheck /mnt/debrid /api /utils; do
    [[ -d "$target" && ! -L "$target" ]] || fail "Required container directory is absent: $target"
done
[[ -f /main.py && ! -L /main.py ]] || fail 'Required container file is absent: /main.py'
for source in api utils main.py; do
    [[ -e "$repo_root/$source" && ! -L "$repo_root/$source" ]] ||
        fail "Required checkout source is absent: $source"
done

targets=()
identities=()
scratch=
cleanup() {
    [[ $(readlink /proc/self/ns/mnt) == "$namespace" ]] || return
    # /tmp is last: the scratch tree must remain visible until it is removed.
    for ((index=${#targets[@]}-1; index>=1; index--)); do
        if [[ $(stat -Lc '%d:%i' "${targets[index]}" 2>/dev/null) == "${identities[index]}" ]]; then
            umount -- "${targets[index]}" 2>/dev/null || true
        fi
    done
    if [[ -n "$scratch" && "$scratch" == /tmp/dumb-verify.* ]]; then
        rm -rf -- "$scratch"
    fi
    if [[ ${#targets[@]} -gt 0 && $(stat -Lc '%d:%i' /tmp) == "${identities[0]}" ]]; then
        umount -- /tmp 2>/dev/null || true
    fi
}
trap cleanup EXIT
gate_pid=
cancel_gate() {
    trap '' INT TERM
    if [[ -n "$gate_pid" ]]; then
        kill -TERM -- "-$gate_pid" 2>/dev/null || true
        deadline=$((SECONDS + 10))
        while kill -0 "$gate_pid" 2>/dev/null && ((SECONDS < deadline)); do
            sleep 0.05
        done
        if kill -0 "$gate_pid" 2>/dev/null; then
            printf '%s\n' 'DUMB verification: hook did not stop; recovery patches remain in Git metadata (dumb-precommit).' >&2
        else
            wait "$gate_pid" 2>/dev/null || true
        fi
    fi
    exit "$1"
}
trap 'cancel_gate 130' INT
trap 'cancel_gate 143' TERM

record_mount() {
    targets+=("$1")
    identities+=("$(stat -Lc '%d:%i' "$1")")
}

# The size is a ceiling, not preallocated memory. Archive-capacity fixtures need
# at least 4 GiB free, executable storage and a root-owned sticky /tmp.
mount -t tmpfs -o mode=1777,size=8G tmpfs /tmp
record_mount /tmp
read -r available_blocks block_size < <(stat -f -c '%a %S' /tmp)
((available_blocks * block_size >= 4 * 1024 * 1024 * 1024)) ||
    fail 'The private /tmp has less than 4 GiB available.'
scratch=$(mktemp -d /tmp/dumb-verify.XXXXXX)
chown "$verification_uid:$verification_gid" "$scratch"
chmod 0711 "$scratch"

for target in /config /data /log /healthcheck /mnt/debrid; do
    install -d -m 0755 -o "$verification_uid" -g "$verification_gid" "$scratch$target"
    mount --bind "$scratch$target" "$target"
    record_mount "$target"
done
for source in api utils main.py; do
    # Git can replace the host file while Docker retains its deleted old inode.
    # Detach that file bind only in this private namespace before covering the
    # image's original file with the current checkout.
    if [[ "$source" == main.py ]] && findmnt -rn --mountpoint /main.py >/dev/null; then
        umount -- /main.py
        [[ -f /main.py && ! -L /main.py ]] || fail 'The image has no /main.py mount target.'
    fi
    mount --bind "$repo_root/$source" "/$source"
    record_mount "/$source"
    mount -o remount,bind,ro "/$source"
done
for directory in home auth cache; do
    install -d -m 0700 -o "$verification_uid" -g "$verification_gid" "$scratch/$directory"
done

export HOME="$scratch/home"
export TMPDIR=/tmp
export TMP=/tmp
export TEMP=/tmp
export DUMB_PROJECT_ROOT="$repo_root"
export DUMB_AUTH_CONFIG_PATH="$scratch/auth/users.json"
export XDG_CACHE_HOME="$scratch/cache"
export PYTHONPYCACHEPREFIX="$scratch/cache/pycache"
export PRE_COMMIT_HOME="$scratch/cache/pre-commit"
export POETRY_CACHE_DIR="$scratch/cache/poetry"
export PIP_CACHE_DIR="$scratch/cache/pip"
export RUFF_CACHE_DIR="$scratch/cache/ruff"
export BLACK_CACHE_DIR="$scratch/cache/black"
export PATH="/venv/bin:/opt/poetry/bin:$PATH"
export VIRTUAL_ENV=/venv
cd -- "$repo_root"
printf 'DUMB verification: isolated runtime; running full checks as UID %s, GID %s.\n' \
    "$verification_uid" "$verification_gid"

# Keep a live parent around the gate, including for native PID-identity tests.
# Exiting PID 1 also terminates any remaining descendants in this namespace.
gate_command=(make verify-checks)
if [[ -n "$hook_type" ]]; then
    gate_command=(bash "$repo_root/.devcontainer/verify.sh" --hook "$hook_type" "${hook_arguments[@]}")
fi
set +e
setsid setpriv --reuid="$verification_uid" --regid="$verification_gid" --clear-groups \
    bash -c 'umask 0022; trap : INT TERM; "$@"; result=$?; exit "$result"' \
    dumb-verify "${gate_command[@]}" <&0 &
gate_pid=$!
# A background child plus Bash's interruptible wait lets PID 1 handle TERM
# immediately instead of deferring the trap until a foreground gate finishes.
wait "$gate_pid"
result=$?
set -e
exit "$result"
