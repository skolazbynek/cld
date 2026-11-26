"""The graphql action: server lifecycle and credentialed queries over the broker.

One server per caller (`cld_gql_<session>`, jj workspace `gql-<session>`), started from the
`graphqlserver` image at the caller's revision. The broker holds the credentials: the aliases a
query names are resolved here from the caller's `.env`, so the container never sees a token.
Masking is the core's; this module only adds the alias auth and cookie values as literals.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import IO, NamedTuple

from .. import host, output, runner, store
from ..contract import Action, BadRequest, Denied, Op, Request
from ..secrets import Secrets
from ..settings import load_settings

_ALL = frozenset({"ticket", "task-agent", "host"})
_HOST = frozenset({"host"})


class GraphqlConfig(NamedTuple):
    command: str
    port: int
    health_path: str
    note: str = ""
    timezone: str = ""
    install_args: tuple[str, ...] = ()


# Per-repo graphql config, soft: does NOT require a command, so status/logs/stop/endpoints
# still work (or report "not configured") for a repo that has never been wired up. Only start
# hard-requires it -- that is the op about to spend a poetry install on it. The per-section
# settings validation replaces the old quoted-string reader and its port/path checks
# (docs/design-broker-test-jobs.md section 7.6).
def resolve_graphql_config(repo: str) -> GraphqlConfig:
    loaded = load_settings(repo)
    base, server = loaded.base, loaded.server
    # The core already reported the base section's warnings for this request (design §7.1).
    reported = set(loaded.base_warnings)
    for warning in loaded.warnings:
        if warning not in reported:
            print(f"cld-broker: warning: {warning}", file=sys.stderr)
    return GraphqlConfig(server.command, server.port, server.health_path, server.note,
                         base.timezone, tuple(base.install_args))


def local_url(host_port: str, health_path: str) -> str:
    """The server's URL from its own parts: the health path (settings validated it) can only add
    path and query, never change the host."""
    parts = urllib.parse.urlsplit(health_path)
    return urllib.parse.urlunsplit(("http", host_port, parts.path, parts.query, ""))


# GRAPHQL_BIND resolved lazily (only `start` publishes a port) and only if the operator hasn't
# pinned one in broker.conf. Bridge gateway, not 0.0.0.0 -- binding the wildcard address would
# expose a real-credentials server to the whole LAN, mirroring the sshd's bridge-only posture.
def resolve_graphql_bind() -> str:
    if bind := host.CONF.get("GRAPHQL_BIND"):
        return bind
    gateway = host.out("docker", "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    return "172.17.0.1" if gateway is None else gateway


# Nothing reaps what `start` spawns: no host-side hook fires when a session container is removed.
# Run at the top of `start` and `status` so staleness never survives past the next lookup, and
# exposed standalone as the host-only `graphql sweep` op for an operator to reap after a host
# reboot without starting any session. Never fatal -- a sweep failure must not block the caller's
# own request. *announce* prints a line per reaped server.
def sweep_gql_orphans(announce: bool = False) -> None:
    servers = host.capture(["docker", "ps", "-a", "--filter", "label=org.cld.gql-session",
                            "--format", "{{.Names}}"], stderr=None)
    for container in host.text(servers).split():
        if (session := host.label(container, "org.cld.gql-session")) is None:
            continue
        # Deliberately "exists", not "running": a stopped-but-not-removed session container is
        # expected to resume (cld persistence model), and reaping its graphql server on every
        # stop would defeat the point of this being an *orphan* sweep -- only a session that is
        # actually gone (container removed) should cost its server.
        if not host.capture(["docker", "inspect", session]).returncode:
            continue  # owning session exists -- keep
        repo = host.label(container, "org.cld.gql-repo")
        if announce:
            print(f"reaping orphaned graphql server {container} (session {session} gone)")
        host.rm_container(container)
        if repo:
            store.forget_workspace(repo, f"gql-{session}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
                         headers: http.client.HTTPMessage, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes] | None:
    """POST the way `curl -sS` did: every HTTP status (a redirect included, which is not
    followed) is a response, URL userinfo becomes basic auth, and only a transport failure --
    reported on stderr -- returns None. Shared by the readiness probe and query execution."""
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None:
        credentials = f"{urllib.parse.unquote(parts.username)}:{urllib.parse.unquote(parts.password or '')}"
        headers = {**headers, "Authorization": f"Basic {base64.b64encode(credentials.encode()).decode()}"}
        url = urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (OSError, ValueError, http.client.HTTPException) as e:
        # The text of these errors can quote the URL, which may carry userinfo from the repo's .env.
        cause = e.reason if isinstance(getattr(e, "reason", None), BaseException) else e
        reason = cause.strerror if isinstance(cause, OSError) and cause.strerror else type(cause).__name__
        print(f"[cld-broker] graphql request failed: {reason}", file=sys.stderr)
        return None


def _alias_key(alias: str) -> str:
    return alias.upper().replace("-", "_")


# Aliases come from the repo's own .env (the same per-repo secrets file run-tests already mounts)
# -- no new secret store, no new broker config:
#   CLD_GRAPHQL_URL_<ALIAS>    = https://dev.example/graphql
#   CLD_GRAPHQL_AUTH_<ALIAS>   = Bearer eyJ...        # full Authorization value
#   CLD_GRAPHQL_COOKIE_<ALIAS> = session=...          # full Cookie value
# Parsed into a local dict over the broker's own settings, so the broker's environment is never
# polluted by whatever else the repo's .env defines.
def lookup_alias(alias: str, secrets: Secrets) -> tuple[str, str, str]:
    values = dict(host.CONF)
    values.update(secrets.values())
    key = _alias_key(alias)
    return (values.get(f"CLD_GRAPHQL_URL_{key}", ""), values.get(f"CLD_GRAPHQL_AUTH_{key}", ""),
            values.get(f"CLD_GRAPHQL_COOKIE_{key}", ""))


# If the broker will POST to any URL the container names, the container gains the host as an
# egress channel and SSRF pivot -- it could reach an internal service it cannot itself route to.
# It cannot leak a credential that way (raw URLs get no auth, see resolve_target), but the
# channel is new. Gated on an explicit hostname allowlist; empty (the default) means no raw URLs
# at all, aliases only. Exact hostname match, no substring/prefix/wildcard.
def check_url_allowlisted(target: str) -> None:
    if target.startswith("http://"):
        hostname = target.removeprefix("http://")
    elif target.startswith("https://"):
        hostname = target.removeprefix("https://")
    else:
        raise BadRequest(f"denied: unsupported URL scheme in '{target}' (http/https only)")
    hostname = hostname.split("/", 1)[0]     # strip path
    hostname = hostname.split("?", 1)[0]     # strip query (in case no path preceded it)
    hostname = hostname.split("#", 1)[0]     # strip fragment
    hostname = hostname.rpartition("@")[2]   # strip userinfo (user:pass@) -- must precede the port strip
    hostname = hostname.split(":", 1)[0]     # strip port
    if hostname not in [h for h in host.setting("GRAPHQL_URL_ALLOWLIST").split(" ") if h]:
        raise Denied(f"denied: host '{hostname}' is not in GRAPHQL_URL_ALLOWLIST -- set it in "
                     "broker.conf to permit raw-URL graphql targets (empty = none allowed)")


def _with_credentials(req: Request, url: str, auth: str, cookie: str) -> tuple[str, str, str]:
    """Mask the alias credentials the server may echo back in an error or a reply."""
    req.masker.add_literals(value for value in (auth, cookie) if value)
    return url, auth, cookie


# Resolves <target> into (url, authorization, cookie):
#   local              this caller's own server, discovered via `docker port` -- with the alias
#                      `local`'s auth/cookie from the repo's .env, if set
#   [A-Za-z0-9_-]+     an alias, looked up in the repo's .env -- auth attached
#   http(s)://...      the URL verbatim, gated on the allowlist -- never any auth
#   anything else      denied
def resolve_target(req: Request, target: str) -> tuple[str, str, str]:
    if target == "local":
        config = resolve_graphql_config(req.repo)
        host_port = host.first_line(host.out("docker", "port", f"cld_gql_{req.caller.name}",
                                             f"{config.port}/tcp") or "")
        if not host_port:
            raise Denied(f"denied: no local graphql server running for {req.caller.name} -- start one first")
        url, auth, cookie = lookup_alias("local", req.secrets)
        return _with_credentials(req, local_url(host_port, config.health_path), auth, cookie)
    if target.startswith(("http://", "https://")):
        check_url_allowlisted(target)
        return target, "", ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", target):
        raise BadRequest(f"denied: bad target '{target}'")
    url, auth, cookie = lookup_alias(target, req.secrets)
    if not url:
        raise Denied(f"denied: unknown graphql alias '{target}' -- set CLD_GRAPHQL_URL_{_alias_key(target)} in "
                     f"{req.secrets.source}")
    return _with_credentials(req, url, auth, cookie)


# Argv: query <target> <query-string> [variables-json]. The body is built with json.dumps (never
# string concatenation, so a query containing quotes cannot corrupt it) and never appears in any
# child process's argv, where it would be visible in the host's process table.
def do_graphql_query(req: Request, target: str, query: str, variables: str = "") -> int:
    url, auth, cookie = resolve_target(req, target)

    try:
        body = json.dumps({"query": query, "variables": json.loads(variables) if variables else {}})
    except json.JSONDecodeError as e:
        print(f"bad variables JSON: {e}", file=sys.stderr)
        raise BadRequest("denied: malformed variables JSON for graphql query") from None

    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = auth
    if cookie:
        headers["Cookie"] = cookie

    if (response := http_post(url, body.encode(), headers,
                              float(host.setting("GRAPHQL_QUERY_TIMEOUT")))) is None:
        # Never the resolved URL: an alias URL from .env can hold credentials.
        raw = urllib.parse.urlsplit(target)
        shown = f"{raw.scheme}://{raw.hostname}" if raw.scheme in ("http", "https") else target
        raise Denied(f"graphql request to '{shown}' failed (connection error)")
    status, data = response

    # Mask before capping: a literal that straddles the cut would otherwise leak its tail.
    output.cap_output(req.masker.mask_bytes(data), int(host.setting("GRAPHQL_OUTPUT_MAX_BYTES")), "head")
    print()

    if not 200 <= status <= 299:
        print(f"graphql endpoint returned HTTP {status}", file=sys.stderr)
        return 1
    return 0


# Kept broker-side so the container doesn't need to ship the introspection document itself.
_GRAPHQL_INTROSPECTION_QUERY = "{__schema{queryType{name} mutationType{name} types{name kind description fields{name description type{name kind ofType{name kind ofType{name kind}}} args{name type{name kind ofType{name kind}}}} inputFields{name type{name kind ofType{name kind ofType{name kind}}}} enumValues{name description}}}}"


# Alias names only, one per line, discovered by scanning .env for CLD_GRAPHQL_URL_* -- never any
# value. Printed in the alias's canonical lower-case/hyphenated spelling (_alias_key is lossy --
# both `-` and `_` fold to `_` -- so this is *a* valid spelling that round-trips through
# lookup_alias, not necessarily byte-identical to however the operator originally wrote it).
def do_graphql_endpoints(req: Request) -> int:
    text = (req.secrets.data or b"").decode(errors="surrogateescape")
    for alias in re.findall(r"^CLD_GRAPHQL_URL_([A-Za-z0-9_]+)", text, re.MULTILINE):
        print(alias.replace("_", "-").lower())
    return 0


# One tab-separated line: state<TAB>port<TAB>endpoint<TAB>revision<TAB>container<TAB>stale.
# state in running|starting|exited|not_started. stale is "true"/"false" when there's a serving
# revision to compare against the caller's current tip, empty otherwise (not_started, exited, or
# the tip couldn't be resolved).
def print_gql_status_line(state: str, port: str, endpoint: str, revision: str, container: str,
                          stale: str) -> None:
    print("\t".join((state, port, endpoint, revision, container, stale)))


def _probe(url: str, timeout: float) -> bool:
    # {__typename} is valid at the root of every GraphQL schema, unlike `query { hello }`, which
    # could never succeed against a real schema.
    response = http_post(url, b'{"query":"{__typename}"}', {"Content-Type": "application/json"}, timeout)
    return response is not None and response[0] == 200 and b'"errors"' not in response[1]


def do_graphql_status(req: Request) -> int:
    sweep_gql_orphans()
    config = resolve_graphql_config(req.repo)
    cname = f"cld_gql_{req.caller.name}"
    if host.capture(["docker", "inspect", cname]).returncode:
        print_gql_status_line("not_started", "", "", "", "", "")
        return 0
    if host.out_strict("docker", "inspect", cname, "--format", "{{.State.Running}}") != "true":
        print_gql_status_line("exited", "", "", "", cname, "")
        return 0
    # Read the actually-serving revision back off the container's own env rather than
    # re-resolving the caller's *current* tip -- they can differ once the caller has kept editing
    # since this server started.
    env = host.out_strict("docker", "inspect", cname, "--format", "{{range .Config.Env}}{{println .}}{{end}}")
    rev = "\n".join(line.removeprefix("REVISION=") for line in env.splitlines()
                    if line.startswith("REVISION="))
    # Compare against the current tip so the caller can tell a running server is serving stale
    # code without a second call. The tip is optional -- status has to keep answering on a
    # git-backed repo, or after graphql_command was removed, same as stop does -- so an
    # unresolvable tip (None) leaves stale empty rather than aborting the op.
    stale = str(rev != req.revision).lower() if req.revision and rev else ""
    host_port = host.first_line(host.out_strict("docker", "port", cname, f"{config.port}/tcp"))
    # docker port publishing early (or `poetry install` still running behind it) doesn't mean the
    # server itself answers yet -- a live probe is the only way to tell "running" from "starting".
    if not host_port or not _probe(local_url(host_port, config.health_path), 3):
        print_gql_status_line("starting", "", "", rev, cname, stale)
        return 0
    print_gql_status_line("running", host_port.rpartition(":")[2], local_url(host_port, config.health_path),
                          rev, cname, stale)
    return 0


# `docker rm -f` sends SIGKILL, so the entrypoint's own `trap EXIT` never gets a chance to forget
# the jj workspace -- it would leak into the user's store. So `stop` forgets it explicitly,
# unconditionally. Deliberately does NOT call resolve_graphql_config -- teardown must work even
# for a repo whose graphql_command was since unset or removed.
def do_graphql_stop(req: Request) -> int:
    cname = f"cld_gql_{req.caller.name}"
    # Forget the workspace in the repo the server was STARTED for (its own org.cld.gql-repo
    # label), not req.repo: a multi-repo ticket can pass a different --repo to stop than it did
    # to start. Falls back to req.repo for a container without the label (or already gone).
    gql_repo = host.label(cname, "org.cld.gql-repo")
    host.capture(["docker", "stop", "-t", "10", cname])
    host.rm_container(cname)
    store.forget_workspace(gql_repo or req.repo, f"gql-{req.caller.name}")
    return 0


def _dump_logs(cname: str) -> None:
    logs = host.capture(["docker", "logs", "--tail", "50", cname], stderr=subprocess.STDOUT)
    output.emit(logs.stdout, sys.stderr)


# Port allocation: let Docker do it. No probing for a free port, no deriving one from a hash --
# publish with an empty host port and read it back via `docker port`. Race-free, no port range.
def do_graphql_start(req: Request) -> int:
    sweep_gql_orphans()
    config = resolve_graphql_config(req.repo)
    if not config.command:
        note = f": {config.note}" if config.note else ""
        raise Denied(f"denied: no server command for {req.repo} -- [broker.server] command in its "
                     f".cld/config.toml is empty{note}")
    image = host.setting("GRAPHQL_IMAGE")
    cname, wsname = f"cld_gql_{req.caller.name}", f"gql-{req.caller.name}"

    # start is idempotent: a running server already answers, so return its existing endpoint
    # rather than erroring -- it's what makes the MCP's start_server safe to call without
    # checking status first. Idempotence is per repo, though: a multi-repo ticket asking for a
    # different repo than the running server's own org.cld.gql-repo label must be refused, not
    # handed the wrong repo's endpoint. An unlabeled container (pre-label image) keeps the old
    # always-idempotent behavior.
    if not host.capture(["docker", "inspect", cname]).returncode:
        if host.out_strict("docker", "inspect", cname, "--format", "{{.State.Running}}") == "true":
            if (gql_repo := host.label(cname, "org.cld.gql-repo")) and gql_repo != req.repo:
                raise Denied(f"denied: graphql server for {req.caller.name} is already running for repo "
                             f"{gql_repo}, not {req.repo} -- `graphql stop` it first")
            return do_graphql_status(req)
        # Stopped/crashed leftover from a previous start -- clear it before relaunching so
        # `docker run --name` below doesn't collide. Its workspace lives in the repo it was
        # started for, as in do_graphql_stop.
        left_repo = host.label(cname, "org.cld.gql-repo")
        host.rm_container(cname)
        store.forget_workspace(left_repo or req.repo, wsname)

    bind = resolve_graphql_bind()

    if config.timezone and not host.label(image, "org.cld.tzdata"):
        print(f"cld-broker: warning: image {image} has no tzdata -- rebuild graphqlserver to use "
              f"timezone {config.timezone}", file=sys.stderr)

    # The store at /repo is read-write where `jj workspace add` writes objects. The server serves
    # from its own workspace and never touches the caller's @ or bookmarks.
    host.out_strict(
        "docker", "run", "-d", "--name", cname,
        "--label", f"org.cld.gql-session={req.caller.name}",
        "--label", f"org.cld.gql-repo={req.repo}",
        "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
        *runner.store_container_args(req.repo, image), *req.secrets.mount_args(),
        *runner.agent_mount(req.caller.ssh_agent()),
        *runner.venv_cache_args(req.repo, image),
        "-e", f"REVISION={req.revision}", "-e", f"PROJECT_SUBDIR={req.secrets.project_subdir}",
        *(["-e", f"TZ={config.timezone}"] if config.timezone else []),
        "-e", f"POETRY_INSTALL_ARGS={shlex.join(config.install_args)}",
        "-e", f"GQL_WORKSPACE={wsname}", "-e", f"GQL_COMMAND={config.command}",
        "-e", f"GQL_PORT={config.port}",
        "-p", f"{bind}:0:{config.port}",
        image,
        stderr=None,
    )

    host_port = host.first_line(host.out_strict("docker", "port", cname, f"{config.port}/tcp", stderr=None))
    if not (host_port := host_port.rpartition(":")[2]):
        host.rm_container(cname)
        raise Denied(f"denied: could not read back the published port for {cname}")

    timeout = int(host.setting("GRAPHQL_START_TIMEOUT"))
    deadline = time.monotonic() + timeout
    ready = died = False
    while time.monotonic() < deadline:
        # Check the container is still alive before probing it -- otherwise a crash (bad
        # graphql_command, poetry install failure) just busy-loops the probe against a dead port
        # until the full timeout elapses.
        if host.out("docker", "inspect", cname, "--format", "{{.State.Running}}") != "true":
            died = True
            break
        if _probe(local_url(f"{bind}:{host_port}", config.health_path), 5):
            ready = True
            break
        time.sleep(2)

    if died:
        print(f"[cld-broker] graphql server for {req.caller.name} exited before becoming healthy "
              "-- last logs:", file=sys.stderr)
        _dump_logs(cname)
        host.rm_container(cname)
        store.forget_workspace(req.repo, wsname)
        return 1

    if not ready:
        print(f"[cld-broker] graphql server for {req.caller.name} did not become healthy within "
              f"{timeout}s -- last logs:", file=sys.stderr)
        _dump_logs(cname)
        do_graphql_stop(req)
        return 1

    return do_graphql_status(req)


def _op_start(req: Request) -> int:
    return do_graphql_start(req)


def _op_stop(req: Request) -> int:
    do_graphql_stop(req)
    print("stopped")
    return 0


def _op_restart(req: Request) -> int:
    do_graphql_stop(req)
    return do_graphql_start(req)


def _op_status(req: Request) -> int:
    return do_graphql_status(req)


def _op_logs(req: Request) -> int:
    tail = req.args[0] if req.args and req.args[0] else "50"
    if not re.fullmatch(r"[0-9]+", tail):
        raise BadRequest(f"denied: bad tail count '{tail}'")
    if int(tail) > 2000:  # a debugging aid, not a log export
        tail = "2000"
    cname = f"cld_gql_{req.caller.name}"
    if host.capture(["docker", "inspect", cname]).returncode:
        raise Denied(f"no graphql server for {req.caller.name} -- start one first (a failed start "
                     "already printed its last logs)")
    logs = host.capture(["docker", "logs", "--tail", tail, cname], stderr=subprocess.STDOUT)
    # Mask before capping: a literal that straddles the cut would otherwise leak its tail.
    output.cap_output(req.masker.mask_bytes(logs.stdout),
                      int(host.setting("GRAPHQL_OUTPUT_MAX_BYTES")), "tail")
    return logs.returncode


def _op_query(req: Request) -> int:
    if len(req.args) < 2:
        raise BadRequest("denied: query needs <target> <query-string> [variables-json]")
    return do_graphql_query(req, *req.args[:3])


def _op_introspect(req: Request) -> int:
    return do_graphql_query(req, req.args[0] if req.args and req.args[0] else "local",
                            _GRAPHQL_INTROSPECTION_QUERY)


def _op_endpoints(req: Request) -> int:
    return do_graphql_endpoints(req)


def _op_sweep(req: Request) -> int:
    sweep_gql_orphans(announce=True)
    return 0


ACTION = (Action("graphql", {
    "start": Op(_op_start, _ALL, repo="mounted", revision="required", secrets="staged"),
    "restart": Op(_op_restart, _ALL, repo="mounted", revision="required", secrets="staged"),
    "stop": Op(_op_stop, _ALL, repo="mounted"),
    "status": Op(_op_status, _ALL, repo="mounted", revision="optional"),
    "logs": Op(_op_logs, _ALL, repo="mounted", secrets="read"),
    "query": Op(_op_query, _ALL, repo="mounted", secrets="read"),
    "introspect": Op(_op_introspect, _ALL, repo="mounted", secrets="read"),
    "endpoints": Op(_op_endpoints, _ALL, repo="mounted", secrets="read"),
    "sweep": Op(_op_sweep, _HOST),
}),)
