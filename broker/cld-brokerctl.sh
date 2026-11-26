#!/usr/bin/env bash
# cld-brokerctl -- operate the cld host broker sshd. First-time setup is manual
# (see ../broker-setup-home.md); day-to-day this is all you need:
#
#     cld-brokerctl install
#     cld-brokerctl start | restart | shutdown | status | logs [N] | requests [N] | graphql-sweep | sweep
#     cld-brokerctl run [-C repo] [-r revset] [-s session] [-h] <action> [args...]
#
# Everything lives under $CLD_BROKER_DIR (default ~/.cld/broker): the broker
# script and package, the sshd config, its PID file, and its log. No sshd flags
# to remember.
set -euo pipefail

BROKER="${CLD_BROKER_DIR:-$HOME/.cld/broker}"
CONF="$BROKER/sshd_cld_broker.conf"
PIDFILE="$BROKER/sshd.pid"
LOG="$BROKER/sshd.log"
SSHD="$(command -v sshd || echo /usr/sbin/sshd)"

# Echo the running pid (and succeed) only if the PID file names a live process.
running() {
    local pid
    pid=$(cat "$PIDFILE" 2>/dev/null) || return 1
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || return 1
    echo "$pid"
}

# Copy the entry script and the cld_broker package into $BROKER. The source is
# the checkout this script lives in (readlink -f, so a symlinked brokerctl still
# finds it). A copy, never a symlink: Python resolves a symlinked script to its
# real directory, which would run the live checkout. No restart needed -- each
# request is a new process.
install() {
    local src tmp
    src=$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")
    [ -f "$src/cld-broker.py" ] || { echo "no cld-broker.py next to this script at $src" >&2; exit 1; }
    [ -d "$src/cld_broker" ] || { echo "no cld_broker package next to this script at $src" >&2; exit 1; }
    mkdir -p "$BROKER"
    tmp=$(mktemp -d "$BROKER/.install.XXXXXX")
    cp -R "$src/cld_broker" "$tmp/cld_broker"
    cp "$src/cld-broker.py" "$tmp/cld-broker.py"
    chmod +x "$tmp/cld-broker.py"
    rm -rf "$BROKER/cld_broker"
    mv "$tmp/cld_broker" "$BROKER/cld_broker"
    mv -f "$tmp/cld-broker.py" "$BROKER/cld-broker.py"
    rm -rf "$tmp"
    echo "installed cld-broker.py and cld_broker/ into $BROKER"
}

# sshd must take CLD_BROKER_SESSION from the matched authorized_keys line, and
# nothing operator-owned may set it instead: both ~/.ssh/environment and a
# SetEnv line would override or forge the binding.
check_binding() {
    if ! awk 'tolower($1) == "permituserenvironment" { for (i = 2; i <= NF; i++) if ($i == "CLD_BROKER_SESSION") found = 1 } END { exit !found }' "$CONF"; then
        echo "refusing to start: $CONF lacks 'PermitUserEnvironment CLD_BROKER_SESSION'" >&2
        exit 1
    fi
    if [ -r "$HOME/.ssh/environment" ] && grep -q '^CLD_BROKER_SESSION=' "$HOME/.ssh/environment"; then
        echo "refusing to start: $HOME/.ssh/environment sets CLD_BROKER_SESSION" >&2
        exit 1
    fi
    if awk 'tolower($1) == "setenv" { for (i = 2; i <= NF; i++) if ($i ~ /^CLD_BROKER_SESSION=/) found = 1 } END { exit !found }' "$CONF"; then
        echo "refusing to start: $CONF sets CLD_BROKER_SESSION with SetEnv" >&2
        exit 1
    fi
}

start() {
    local pid
    if pid=$(running); then echo "already running (pid $pid)"; return 0; fi
    [ -r "$CONF" ] || { echo "no broker config at $CONF -- run first-time setup" >&2; exit 1; }
    check_binding
    rm -f "$PIDFILE" 2>/dev/null || true          # clear any stale pidfile
    # No -D: sshd daemonizes, detaching from this shell. -E logs to the file.
    if ! "$SSHD" -f "$CONF" -E "$LOG"; then
        echo "sshd failed to start. Last log lines:" >&2
        tail -n 15 "$LOG" 2>/dev/null >&2 || true
        echo "(if it mentions /run/sshd: 'sudo mkdir -p /run/sshd' once, or start via sudo)" >&2
        exit 1
    fi
    if pid=$(running); then echo "started (pid $pid)"; else
        echo "sshd exited immediately -- check $LOG" >&2; exit 1; fi
}

shutdown() {
    local pid
    if pid=$(running); then kill "$pid" && echo "stopped (pid $pid)"; else echo "not running"; fi
    rm -f "$PIDFILE" 2>/dev/null || true
}

restart() { shutdown; sleep 0.3; start; }

# Reaps any graphql broker-action server whose owning session container is gone
# -- useful after a host reboot, without needing to start any session first.
# Runs the broker's own sweep, so the jj store checks guarding its `workspace
# forget` are the broker's, not a copy.
graphql-sweep() { run graphql sweep; }

# Reap both kinds of host leftovers: orphaned graphql servers and finished,
# overdue or stray test runs. Each is the broker's own host-only sweep op.
# `run` execs the broker, so the two sweeps run as child processes of this one.
sweep() {
    local self status=0
    self=$(readlink -f "${BASH_SOURCE[0]}")
    "$self" run graphql sweep || status=1
    "$self" run tests sweep || status=1
    return "$status"
}

# Run one broker action from the host, for debugging -- no sshd, no container.
# Runs the same ForceCommand with the sshd config's SetEnv lines and an
# otherwise cleared environment, close to what sshd gives it (sshd's
# compiled-in PATH varies by build; broker.conf's PATH wins either way). The
# arguments select the broker's host route. SetEnv values are split on
# whitespace, so quoted values with spaces are not supported.
run() {
    local cmd
    local -a setenv
    [ -r "$CONF" ] || { echo "no broker config at $CONF -- run first-time setup" >&2; exit 1; }
    cmd=$(awk 'tolower($1) == "forcecommand" { $1 = ""; sub(/^[ \t]+/, ""); print; exit }' "$CONF")
    [ -n "$cmd" ] || { echo "no ForceCommand in $CONF" >&2; exit 1; }
    mapfile -t setenv < <(awk 'tolower($1) == "setenv" { for (i = 2; i <= NF; i++) print $i }' "$CONF")
    # sshd runs the ForceCommand through a shell too; "$@" passes the args intact.
    exec env -i HOME="$HOME" USER="${USER:-$(id -un)}" LOGNAME="${LOGNAME:-${USER:-$(id -un)}}" \
        SHELL=/bin/sh PATH=/usr/bin:/bin:/usr/sbin:/sbin "${setenv[@]}" \
        /bin/sh -c "$cmd \"\$@\"" cld-broker "$@"
}

# One JSON line per request, written by the broker (design 3.8).
requests() { tail -n "${1:-40}" "$BROKER/requests.log" 2>/dev/null || echo "no request log at $BROKER/requests.log"; }

status() {
    local pid
    if pid=$(running); then
        echo "running (pid $pid)"
        grep -E '^(ListenAddress|Port|AllowUsers)' "$CONF" 2>/dev/null | sed 's/^/  /' || true
    else
        echo "stopped"
    fi
}

case "${1:-}" in
    install)          install ;;
    start)            start ;;
    restart)          restart ;;
    shutdown|stop)    shutdown ;;
    status)           status ;;
    logs)             tail -n "${2:-40}" "$LOG" 2>/dev/null || echo "no log at $LOG" ;;
    requests)         requests "${2:-40}" ;;
    graphql-sweep)    graphql-sweep ;;
    sweep)            sweep ;;
    run)              shift; run "$@" ;;
    *) echo "usage: cld-brokerctl {install|start|restart|shutdown|status|logs [N]|requests [N]|graphql-sweep|sweep|run [-h] <action> [args...]}" >&2; exit 2 ;;
esac
