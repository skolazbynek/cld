"""The cld broker seam: local docker on the host, SSH to the host broker in a container.

On the host, cld talks to the Docker daemon directly. Inside a container there is no
docker socket (removed by design -- see docs/design-cld-broker.md); the only host
channel is the broker: an sshd whose ForceCommand is `broker/cld-broker.py`, reached
here by building the ssh argv ourselves. This module centralizes that host-vs-broker
decision so call sites stay backend-agnostic.

The set of functions here is deliberately the entire surface reachable from inside a
container -- each maps 1:1 to an `action_<name>` in the broker script. Anything not
exposed here simply cannot be done from a container, by construction.
"""

import json
import os
import subprocess
from pathlib import Path

from cld.docker import in_master_container
from cld.log import get_logger
from cld.manifest import TicketManifest

log = get_logger(__name__)

# Where stage_broker (cld/docker.py) mounts the restricted key and the pinned
# known_hosts. Their presence, with an endpoint, is the availability signal.
KEY_MOUNT = "/run/secrets/broker-key"
KNOWN_HOSTS_MOUNT = "/run/secrets/broker-known-hosts"

# Exit codes the broker uses for its own outcomes. Kept equal to
# broker/cld_broker/contract.py by hand: the broker is stdlib-only and this client
# does not import it.
EXIT_BAD_REQUEST = 80
EXIT_DENIED = 81
EXIT_BROKER_ERROR = 82
EXIT_RESERVED_CHILD = 83


def broker_available() -> bool:
    """True when this container has an endpoint naming a user, the key AND the known_hosts.

    The endpoint must carry ``user@``: the broker's sshd names the operator, and there
    is no default login. All mounts, because ``run_action`` always ssh's with
    ``StrictHostKeyChecking=yes`` against ``KNOWN_HOSTS_MOUNT``: without that mount the
    connection can only fail on the host-key check, so counting it here is what turns a
    raw ssh error into the callers' actionable "set broker_dir".
    """
    user, _host, _port = _endpoint()
    return (
        bool(user)
        and bool(os.environ.get("CLD_BROKER_ENDPOINT"))
        and Path(KEY_MOUNT).exists()
        and Path(KNOWN_HOSTS_MOUNT).exists()
    )


def _endpoint() -> tuple[str, str, str]:
    """Split ``CLD_BROKER_ENDPOINT`` (user@host:port) into (user, host, port).

    ``user`` is empty when the endpoint carries no ``@``; ``broker_available`` refuses
    that, because the broker's sshd has no default login.
    """
    endpoint = os.environ.get("CLD_BROKER_ENDPOINT", "")
    user, _sep, hostport = endpoint.rpartition("@")
    host, _, port = hostport.partition(":")
    return user, host, (port or "2222")


# Bounds the pre-call snapshot: a stuck jj lock must not hang every broker call.
_SNAPSHOT_TIMEOUT = 30


def _workspaces() -> list[str]:
    """This container's repo workspaces: one per mounted repo for a ticket, else the v1 one."""
    if raw := os.environ.get("CLD_TICKET_MANIFEST"):
        manifest = TicketManifest.from_json(raw)
        return [f"/workspace/{manifest.ticket}/{repo.name}" for repo in manifest.repos]
    return ["/workspace/current"]


def snapshot_workspaces() -> None:
    """Snapshot every repo workspace, so the broker sees edits made a moment ago.

    Watchman snapshots on its own, but only after the edit settles. Best effort:
    a git repo, an unreadable manifest or a failed snapshot leaves the broker
    reading the last snapshot.
    """
    try:
        workspaces = _workspaces()
    except (ValueError, KeyError, RuntimeError) as e:
        log.warning("not snapshotting before the broker call: %s", e)
        return
    for path in workspaces:
        try:
            subprocess.run(["jj", "-R", path, "status"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=_SNAPSHOT_TIMEOUT)
        except subprocess.TimeoutExpired:
            log.warning("snapshot of %s timed out; the broker reads its last snapshot", path)
        except OSError:
            return


def run_action(
    action: str, *args: str, repo: str = "", capture: bool = False,
) -> subprocess.CompletedProcess:
    """Run *action* on the host broker with *args*, over ssh.

    The wire is ``ssh ... -- request``: sshd passes no arguments, so the action, the
    repo and the argv travel as one JSON body on stdin,
    ``{"v": 1, "action": ..., "repo": ..., "args": [...]}``. The body holds no session;
    sshd binds the caller's identity to its key. The caller's own stdin is never
    inherited (inside the graphql MCP server it carries the protocol). With
    ``capture=False`` stdout/stderr are inherited so the broker's output streams
    straight to the user (lifecycle ops); with ``capture=True`` stdout is captured for
    parsing.
    """
    if not broker_available():
        log.warning(
            "the cld broker is not configured for this container, so '%s' cannot "
            "reach the host.", action,
        )
        return subprocess.CompletedProcess(
            [], 127, stdout="", stderr="the cld broker is not configured for this container",
        )

    # Every call snapshots first: the client cannot import the broker's action
    # registry, and the broker may read the caller's revision without snapshotting.
    snapshot_workspaces()
    user, host, port = _endpoint()
    body = json.dumps({"v": 1, "action": action, "repo": repo, "args": list(args)})
    cmd = [
        "ssh", "-i", KEY_MOUNT,
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS_MOUNT}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes",
        "-p", port, f"{user}@{host}",
        "--", "request",
    ]
    log.debug("broker: %s %s (%d args)", action, repo, len(args))
    result = subprocess.run(cmd, input=body, capture_output=capture, text=True)
    if result.returncode == 255:
        # ssh's own code: the connection or the key failed before the broker ran.
        log.warning(
            "the cld broker did not accept this container (ssh exit 255): the broker may "
            "be down, or this container's key is not registered -- restart the container.",
        )
    return result


def _parse_container_line(line: str) -> dict | None:
    """Parse one tab-separated `list-containers` broker line into a record.

    Line shape: ``name<TAB>kind<TAB>repo<TAB>raw-status`` (raw-status is the
    ``docker ps`` Status column, e.g. "Up 3 minutes"). Mirrors the mapping the
    local-docker path applies so both backends return identical records.
    """
    parts = line.split("\t")
    if len(parts) < 4:
        return None
    name, kind, repo, raw_status = parts[0], parts[1], parts[2], parts[3]
    if not name:
        return None
    return {
        "name": name,
        "kind": kind,
        "repo": repo,
        "status": "running" if raw_status.lower().startswith("up") else "stopped",
    }


def _list_via_local_docker(kind: str | None) -> list[dict]:
    """Enumerate cld containers with the local Docker daemon (host path)."""
    filters = ["--filter", f"label=org.cld.kind={kind}"] if kind else ["--filter", "label=org.cld.kind"]
    result = subprocess.run(
        ["docker", "ps", "-a", *filters, "--format", "{{.Names}}\t{{.Status}}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        log.warning("docker ps failed: %s", result.stderr.strip())
        return []

    containers = []
    for line in result.stdout.strip().splitlines():
        if not line:
            continue
        name, _, status = line.partition("\t")
        inspect = subprocess.run(
            ["docker", "inspect", name, "--format",
             '{{index .Config.Labels "org.cld.kind"}}|{{index .Config.Labels "org.cld.repo-root"}}'],
            capture_output=True, text=True,
        )
        if inspect.returncode != 0:
            continue
        parts = inspect.stdout.strip().split("|", 1)
        containers.append({
            "name": name,
            "kind": parts[0] if parts else "",
            "repo": parts[1] if len(parts) > 1 else "",
            "status": "running" if status.lower().startswith("up") else "stopped",
        })
    return containers


def list_cld_containers(kind: str | None = None) -> list[dict]:
    """Enumerate cld containers, returning ``{name, kind, repo, status}`` records.

    Host: reads the local daemon. Inside a container: the broker's
    ``list-containers`` action. *kind* filters to one ``org.cld.kind`` label value:
    ``"agent"``, ``"task-agent"`` or ``"ticket"``.

    The in-container branch keys on ``in_master_container()``, whose env has no
    producer left; it stays until that dispatch is reworked (cld/docker.py).
    """
    if not in_master_container():
        return _list_via_local_docker(kind)

    result = run_action("list-containers", *([kind] if kind else []), capture=True)
    if result.returncode != 0:
        log.warning("broker list-containers failed: %s", (result.stderr or "").strip())
        return []
    records = []
    for line in result.stdout.strip().splitlines():
        rec = _parse_container_line(line)
        if rec:
            records.append(rec)
    return records


def graphql_op(
    op: str, *args: str, capture: bool = True, repo: str = "",
) -> subprocess.CompletedProcess:
    """Delegate a `graphql <op>` to the host broker.

    Backs every tool in cld/mcp/graphql.py: the broker owns the server's
    lifecycle and attaches credentials to queries the container never sees
    (docs/impl-graphql-broker-plan.md). *op* is one of
    start/stop/restart/status/logs/query/introspect/endpoints. *repo* names
    the target repo of a multi-repo ticket container, sent as the request's ``repo``
    field, which the broker validates against the caller's manifest labels
    (design-ticket-containers.md section 6.1); empty means the caller's single repo,
    which is all a v1 kind has. Defaults to ``capture=True`` (unlike
    ``broker_task_agent_op``, which streams to the user) because every caller here is
    an MCP tool that needs the broker's stdout back as a return value, not a human
    watching a terminal.
    """
    return run_action("graphql", op, *args, repo=repo, capture=capture)


def broker_task_agent_op(
    op: str, extra_args: list[str] | None = None, repo: str = "",
) -> int:
    """Delegate a `cld task-agent <op>` to the host broker.

    The broker's task-agent action enforces the argv rules a container must not
    be able to bypass -- it denies ``--force`` and a caller-supplied
    ``--parent``, and stamps the calling session as the parent itself (see
    broker/cld-broker.py). *repo* travels as the request's ``repo`` field for
    ``start``, which the broker resolves against the caller's mounts, then the host
    registry; the other ops need no repo.
    """
    return run_action("task-agent", op, *(extra_args or []), repo=repo).returncode


def _broker_job_op(
    action: str, op: str, args: tuple[str, ...], repo: str, capture: bool,
) -> subprocess.CompletedProcess:
    return run_action(action, op, *args, repo=repo, capture=capture)


def broker_run_op(
    op: str, *args: str, repo: str = "", capture: bool = False,
) -> subprocess.CompletedProcess:
    """Delegate a `cld run <op>` (start|status|cancel) to the host broker.

    *repo* names the target repo of a multi-repo ticket container as the request's
    ``repo`` field. Output streams to the user unless ``capture=True``, which ``wait``
    needs to read the state.
    """
    return _broker_job_op("run", op, args, repo, capture)


def broker_chain_op(
    op: str, *args: str, repo: str = "", capture: bool = False,
) -> subprocess.CompletedProcess:
    """Delegate a `cld chain <op>` (start|status|cancel) to the host broker, like ``broker_run_op``."""
    return _broker_job_op("chain", op, args, repo, capture)


def list_registered_repos() -> list[tuple[str, str, bool]]:
    """The host repo registry as ``(name, path, mounted here)``, via the broker's ``list-repos``.

    Empty when the broker is unreachable or fails: the registry is a hint for
    picking ``task-agent start --repo``, never needed to work on the mounted repos.
    """
    result = run_action("list-repos", capture=True)
    if result.returncode != 0:
        log.warning("broker list-repos failed: %s", (result.stderr or "").strip())
        return []
    return [(name, path, mounted == "yes")
            for name, path, mounted in (line.split("\t") for line in result.stdout.splitlines())]
