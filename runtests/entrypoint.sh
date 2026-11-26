#!/usr/bin/env bash
# runtests entrypoint: check one commit out of a jj/git store and run pytest
# against it. All args are passed straight through to pytest.
#
#   REVISION            commit to test (default: @). A 40-hex commit id is used as
#                       is; anything else is resolved without snapshotting /repo.
#   PROJECT_SUBDIR      dir under the checkout holding pyproject.toml (default: .)
#   SECRETS_FILE        env file sourced into pytest's environment (default: /secrets/.env)
#   POETRY_INSTALL_ARGS flags for `poetry install` (default: --all-extras --all-groups,
#                       so test deps get installed however they're declared -- poetry
#                       groups or PEP 621 extras). Override e.g. for --no-root.
#   PYTEST_ADDOPTS      default pytest opts (default: short tracebacks, quiet, no
#                       warnings, stop after 30 failures -- keeps output small).
#                       Explicit args passed to the container still override these.
#   OUTPUT_MAX_BYTES    cap on returned output, standalone mode only; only the last
#                       N bytes (which hold pytest's summary) are emitted, with a
#                       truncation notice.
#   VENV_CACHE*         venv cache controls, see venv-cache.sh (the cache is
#                       used only when the broker mounts it at /cache).
#
# Results mode (the broker's background runs; docs/design-broker-test-jobs.md 8.1):
#
#   CLD_RT_RESULTS_DIR  dir mounted at /results. The run writes `events`, `log`
#                       and `exit` there and prints the body's output through a
#                       `head -c` cap.
#   CLD_RT_DEADLINE     epoch seconds; a body that starts at or past it is skipped
#                       and exits 124.
#   CLD_RT_KILL_GRACE   seconds between SIGINT and SIGKILL at the deadline (default 30).
#   CLD_RT_LOG_MAX_BYTES cap on `log` (default 33554432).
#
#   `events` holds one `<epoch> <name>` line per step: `start`, then `checkout`,
#   `install`, `pytest` as the body reaches them, then `deadline` (when it was
#   reached), `log_limit` (when `log` hit the cap) and `done <rc>`. `exit` holds
#   the run's exit code (tmp, then mv). The body runs under one `timeout -s INT
#   -k <grace> <left>`; its pid goes to /tmp/rt-timeout.pid for `tests cancel`, and the
#   body's process group is killed once `timeout` returns, so a process a test left
#   behind (a server holding the log pipe) cannot keep the run from writing `exit`.
#
# Only the repo's jj/git store is bind-mounted at /repo -- no checkout files. The
# commit is checked out with git plumbing (`read-tree` + `checkout-index`) from the
# store's own git dir into $HOME/rt-workspace: the result has no .jj and no .git,
# nothing is written to the store, and replace refs and grafts are ignored. The
# only secrets source is the broker's private copy of .env, mounted at /secrets/.env.
set -euo pipefail

: "${REVISION:=@}"
: "${PROJECT_SUBDIR:=.}"
: "${SECRETS_FILE:=/secrets/.env}"
# Unset-only defaults: a broker-set empty value stays empty (docs/design-broker-test-jobs.md
# 7.4, F13).
: "${POETRY_INSTALL_ARGS=--all-extras --all-groups}"
# Bound pytest output by default. PYTEST_ADDOPTS is combined with the project's own
# config and the args passed to the container, with the latter winning -- so a caller
# can still ask for --tb=long or a different --maxfail.
: "${PYTEST_ADDOPTS=--tb=short --disable-warnings -q --maxfail=30}"
export PYTEST_ADDOPTS
: "${OUTPUT_MAX_BYTES:=65536}"
export HOME="${HOME:-/tmp}"
# The host uid passed via --user has no /etc/passwd entry in this image, so
# any getpwuid() lookup (Python's getpass.getuser(), some git paths, etc.)
# would fail; USER/LOGNAME are what those tools check first, ahead of NSS.
export USER="${USER:-runtests}"
export LOGNAME="${LOGNAME:-$USER}"

# The control values are copied into shell locals here, before .env can set them;
# only the locals are read below, and the body restores them after sourcing .env
# (docs/design-broker-test-jobs.md 6.2, 8.1).
rt_results_dir=${CLD_RT_RESULTS_DIR:-}
rt_deadline=${CLD_RT_DEADLINE:-0}
rt_kill_grace=${CLD_RT_KILL_GRACE:-30}
rt_log_max_bytes=${CLD_RT_LOG_MAX_BYTES:-33554432}

if [ -n "$rt_results_dir" ] && [ "${CLD_RT_BODY:-}" != 1 ]; then
    # Outer part. `set -e` would end the run at a failing pipeline before PIPESTATUS
    # is read, and `|| true` resets PIPESTATUS, so everything here runs without them.
    # The EXIT trap is the one place that writes `deadline`, `log_limit`, `done` and
    # `exit`; every path, the past-deadline one included, goes through it.
    set +e +o pipefail
    rc=
    log_capped=0
    on_exit() {
        local status=$? now
        : "${rc:=$status}"
        now=$(date +%s)
        {
            # `deadline` means the time limit stopped the body: the past-deadline skip
            # (rc 124) or timeout's own codes. A natural end just after the deadline
            # is `finished`, not `timed_out` (docs/design-broker-test-jobs.md 5.6).
            if [ "$rt_deadline" -gt 0 ] && [ "$now" -ge "$rt_deadline" ]; then
                case "$rc" in
                    124 | 137) printf '%s deadline\n' "$now" ;;
                esac
            fi
            [ "$log_capped" -eq 0 ] || printf '%s log_limit\n' "$now"
            printf '%s done %s\n' "$now" "$rc"
        } >> "$rt_results_dir/events"
        printf '%s\n' "$rc" > "$rt_results_dir/exit.tmp"
        mv "$rt_results_dir/exit.tmp" "$rt_results_dir/exit"
    }
    trap on_exit EXIT

    now=$(date +%s)
    printf '%s start\n' "$now" >> "$rt_results_dir/events"
    if [ "$rt_deadline" -le 0 ]; then
        # Only the broker uses results mode, and it always passes a deadline. Without
        # one the run has no bound and 5.4 would read a `deadline` mark as a timeout,
        # so this is a setup failure (5.4: exit, no `pytest` in `events`).
        rc=2
        echo "[runtests] CLD_RT_DEADLINE is unset or 0: results mode needs a deadline" >&2
        exit 2
    fi
    left=$((rt_deadline - now))
    if [ "$left" -le 0 ]; then
        rc=124
        exit 124
    fi
    # grace and left are unexported locals: they go in as positional arguments, read
    # inside the quoted text. The shell records its own pid first -- it execs timeout,
    # so this is timeout's pid -- for `tests cancel` and the sweep.
    #
    # The body group is killed once timeout returns: a server a test started outlives
    # pytest and keeps `head`'s pipe open, so the run (and `exit`) would wait for it
    # until the broker's overdue sweep. `setsid` puts the body in its own session and
    # timeout leads that session's process group (coreutils setpgid(0,0) on itself), so
    # the pid it records is the group's pid too. The `wait` is what tells us that
    # timeout returned, and killing then lets `head` see the end of its input.
    run_bounded() {
        # A stale pid would name some other group.
        rm -f /tmp/rt-timeout.pid
        CLD_RT_BODY=1 setsid -w sh -c 'echo $$ >/tmp/rt-timeout.pid; g=$1 l=$2; shift 2; exec timeout -s INT -k "$g" "$l" "$@"' \
            rt-timeout "$rt_kill_grace" "$left" "$0" "$@" &
        local pid=$! status
        wait "$pid"
        status=$?
        [ -s /tmp/rt-timeout.pid ] && kill -KILL -- "-$(cat /tmp/rt-timeout.pid)" 2>/dev/null
        return "$status"
    }
    run_bounded "$@" 2>&1 | head -c "$rt_log_max_bytes" > "$rt_results_dir/log"
    ps=("${PIPESTATUS[@]}")
    rc=${ps[0]}
    if [ "$(wc -c <"$rt_results_dir/log")" -ge "$rt_log_max_bytes" ]; then
        log_capped=1
    fi
    exit "$rc"
fi

# Body: also the standalone path (no results dir, output as before).
mark() {
    [ -z "$rt_results_dir" ] || printf '%s %s\n' "$(date +%s)" "$1" >> "$rt_results_dir/events"
}

git_store() {
    # advice.* only silences the deprecation hint GIT_GRAFT_FILE triggers, which would
    # otherwise be the first lines of the run's log.
    GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null \
        git -c core.commitGraph=false -c advice.graftFileDeprecated=false \
        --git-dir="$git_dir" --work-tree="$work" "$@"
}

checkout() {
    if [ -d /repo/.git ]; then
        git_dir=/repo/.git
    else
        git_dir=/repo/.jj/repo/store/git
    fi
    # jj needs an author identity only to write; resolution never does, but an empty
    # user config keeps jj from reading the host's own.
    export JJ_CONFIG=/tmp/jj-config.toml
    printf '[user]\nname = "runtests"\nemail = "runtests@localhost"\n' > "$JJ_CONFIG"
    cd /repo
    # Before any jj call: jj would rewrite the read-only config ids otherwise.
    seed-secure-config.sh /repo || return $?

    work=$HOME/rt-workspace
    if [[ $REVISION =~ ^[0-9a-f]{40}$ ]]; then
        commit=$REVISION
    elif [ -d /repo/.jj ]; then
        commit=$(jj --ignore-working-copy log --no-graph -n1 -r "$REVISION" -T commit_id) ||
            return $?
    else
        commit=$(git_store rev-parse --verify --quiet "$REVISION^{commit}") ||
            { echo "[runtests] cannot resolve $REVISION in the git store" >&2; exit 1; }
    fi
    [ -n "$commit" ] || { echo "[runtests] cannot resolve $REVISION" >&2; exit 1; }

    # The index lives in $HOME, never in the store. checkout-index writes only the
    # work tree; a replace ref or a graft in the store cannot swap the commit. The
    # index is passed per call: exporting GIT_INDEX_FILE here would leak into pytest,
    # and a test that creates its own git repo would then use this index.
    rm -rf "$work"
    mkdir -p "$work" || return $?
    GIT_INDEX_FILE=$HOME/rt-index git_store read-tree "$commit" || return $?
    GIT_INDEX_FILE=$HOME/rt-index git_store checkout-index -a -f || return $?
    cd "$work/$PROJECT_SUBDIR" || return $?
}

# Broker settings win over .env (docs/design-broker-test-jobs.md 6.2, 8.1): the values the broker
# set are saved before the file is sourced and restored after, so `.env` cannot override them. A
# variable the broker did not set (TZ with no configured timezone) may come from `.env` (user
# decision 27); the runner's own control values are always restored, so `.env` cannot set them.
source_secrets() {
    local -a names=() values=() states=()
    local name i
    for name in PYTEST_ADDOPTS POETRY_INSTALL_ARGS TZ PROJECT_SUBDIR REVISION \
                rt_results_dir rt_deadline rt_kill_grace rt_log_max_bytes \
                CLD_RT_RESULTS_DIR CLD_RT_DEADLINE CLD_RT_KILL_GRACE \
                CLD_RT_LOG_MAX_BYTES CLD_RT_BODY; do
        names+=("$name")
        values+=("${!name-}")
        case "$(declare -p "$name" 2>/dev/null)" in
            "") states+=("unset") ;;
            "declare -x "*) states+=("exported") ;;
            *) states+=("-") ;;
        esac
    done
    set -a
    . "$SECRETS_FILE"
    set +a
    for i in "${!names[@]}"; do
        name=${names[i]}
        if [ "${states[i]}" = unset ]; then
            case "$name" in
                rt_* | CLD_RT_*) unset "$name" ;;
            esac
        else
            printf -v "$name" '%s' "${values[i]}"
            if [ "${states[i]}" = exported ]; then export "$name"; else export -n "$name"; fi
        fi
    done
}

run_body() {
    mark checkout
    checkout || return $?
    if [ -f "$SECRETS_FILE" ]; then
        source_secrets
        # The broker's own graphql credentials (cld-broker.py:lookup_alias): code
        # under test has no use for them, so keep them out of its environment.
        unset "${!CLD_GRAPHQL_@}"
    else
        echo "[runtests] WARN: secrets file $SECRETS_FILE not found; running without it" >&2
    fi
    mark install
    echo "[runtests] installing dependencies (poetry install $POETRY_INSTALL_ARGS)..." >&2
    # Seeds $VIRTUAL_ENV from the cache (never fails); the install below then only
    # adds the project itself. See scripts/venv-cache.sh for VENV_CACHE*.
    POETRY_INSTALL_ARGS="$POETRY_INSTALL_ARGS" venv-cache.sh >&3 2>&3 || return $?
    # shellcheck disable=SC2086  -- intentional word-splitting into separate flags
    poetry install --no-interaction $POETRY_INSTALL_ARGS >&3 2>&3 || return $?
    mark pytest
    echo "[runtests] running: pytest ${*:-<all tests>}  (PYTEST_ADDOPTS=$PYTEST_ADDOPTS)" >&2
    if [ -n "$rt_results_dir" ]; then
        poetry run pytest -o cache_dir="$rt_results_dir/pytest-cache" "$@" >&3 2>&3
    else
        poetry run pytest "$@" >&3 2>&3
    fi
}

if [ -n "$rt_results_dir" ]; then
    # stdout/stderr flow into the outer part's `head -c` pipe.
    exec 3>&1
    run_body "$@"
    exit 0
fi

# Standalone: buffer install + pytest into one log so we can cap what the caller
# sees. Markers go to stderr live; the log holds the deliverable.
log=/tmp/runtests.out
exec 3>"$log"
rc=0
# `||` turns set -e off inside run_body, so its steps return their code explicitly: a
# failed install or checkout must not let pytest run (design 8.1: standalone unchanged).
run_body "$@" || rc=$?
exec 3>&-
# Return only the last OUTPUT_MAX_BYTES -- pytest's summary (and any install error)
# is at the end -- so a huge failing run can't flood the caller's context.
total=$(wc -c <"$log")
if [ "$total" -gt "$OUTPUT_MAX_BYTES" ]; then
    echo "[runtests] output truncated to last $OUTPUT_MAX_BYTES of $total bytes (raise OUTPUT_MAX_BYTES for more)" >&2
    tail -c "$OUTPUT_MAX_BYTES" "$log"
else
    cat "$log"
fi
exit "$rc"
