"""The caller sources: the sshd route's docker labels and the host route's command-line flags."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar, NamedTuple

from . import host
from .contract import BadRequest, Denied, Kind
from .store import commit_id, git_branch_tip, git_only

SESSION_ENV = "CLD_BROKER_SESSION"

_SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# Where cld mounts the host ssh-agent into a container (cld/docker.py:_CONTAINER_SSH_AUTH_SOCK).
_CALLER_AGENT_SOCK = "/run/host-ssh-agent.sock"
_STATE_FORMAT = ('{{.State.Running}}|{{index .Config.Labels "org.cld.kind"}}'
                 '|{{index .Config.Labels "org.cld.repo-root"}}')


def session_ok(session: str) -> bool:
    """The identifiers of cld/names.py are dotted (`t.x`, `a.x.y`); `..` stays out of the paths
    built from the caller id."""
    return bool(_SESSION_RE.fullmatch(session)) and ".." not in session


class ContainerState(NamedTuple):
    running: bool
    kind: str
    repo_root: str


def container_state(name: str) -> ContainerState | None:
    """One `docker inspect` of *name*: running state, kind label and repo-root label."""
    found = host.out("docker", "inspect", name, "--format", _STATE_FORMAT)
    if found is None:
        return None
    running, _, rest = found.partition("|")
    kind, _, repo_root = rest.partition("|")
    return ContainerState(running == "true", kind, repo_root)


def repo_root(path: str) -> str:
    """The repo at or above *path*; denies when there is none."""
    start = Path(path).resolve()
    if not (root := next((str(found) for found in (start, *start.parents) if host.is_repo(str(found))), "")):
        raise Denied(f"no repo at or above {start} -- pass -C <repo>")
    return root


def default_session(path: str) -> str:
    """`cld_host_<repo dir>`: the host route's session when `-s` is absent."""
    try:
        root = repo_root(path)
    except Denied:
        root = str(Path(path).resolve())
    return "cld_host_" + re.sub(r"[^A-Za-z0-9_-]", "-", Path(root).name)


def identify_ssh(env: dict[str, str]) -> LabelCaller:
    """The sshd route's caller, proved by the key's bound session, never by the request body."""
    session = env.get(SESSION_ENV, "")
    if not session:
        raise Denied("this key is not bound to a session -- restart the container")
    if not session_ok(session):
        raise Denied(f"bad session id '{session}'")
    return LabelCaller.from_session(session)


@dataclass
class LabelCaller:
    """The sshd route's Caller: the session container's host-set docker labels
    (org.cld.kind, org.cld.repo-root or org.cld.repo.<name>)
    and its jj workspace. Labels are set at launch, never by the caller, which
    is what makes them an authorization source."""

    name: str
    kind: Kind
    repo_root: str  # empty for a ticket, which carries org.cld.repo.<name> labels instead

    # The session doubles as the container name. A ticket's repo stays unresolved
    # here: it depends on the action's --repo, see repo().
    @classmethod
    def from_session(cls, session: str) -> LabelCaller:
        state = container_state(session)
        if state is None or not state.running:
            raise Denied(f"no running cld container for session {session}")
        if state.kind not in ("ticket", "task-agent"):
            raise Denied(f"no cld container for session {session}")
        if state.kind != "ticket" and not (state.repo_root and host.is_repo(state.repo_root)):
            raise Denied(f"no task-agent container for session {session}")
        return cls(session, state.kind, state.repo_root)  # type: ignore[arg-type]

    # Repo selection (docs/design-ticket-containers.md section 6.1): a ticket
    # container mounts several repos, resolved against its flat
    # `org.cld.repo.<name>` labels -- the flat encoding keeps this to plain line
    # parsing. No selector with exactly one labeled repo uses it (the single-repo
    # convenience); several without one is an error. A v1 kind keeps its
    # repo-root and refuses a selector. Names are matched against enumerated
    # labels, never spliced into an inspect format string, so a hostile name
    # cannot template-inject.
    def repo(self, selector: str) -> str:
        if self.kind != "ticket":
            if selector:
                raise BadRequest(f"denied: --repo is only for ticket containers "
                                 f"({self.name} is '{self.kind or 'unlabeled'}')")
            return self.repo_root
        mounted = " ".join(self._mounts) or "none"
        if not selector:
            if len(self._mounts) != 1:
                raise Denied(f"denied: {self.name} mounts {len(self._mounts)} repos -- "
                             f"pass --repo <name> (mounted: {mounted})")
            repo = next(iter(self._mounts.values()))
        else:
            repo = self._mounts.get(selector, "")
        if not repo:
            raise Denied(f"denied: repo '{selector}' is not mounted in {self.name} (mounted: {mounted})")
        if not host.is_repo(repo):
            raise Denied(f"denied: repo path '{repo}' for {self.name} is not a repo")
        return repo

    # A v1 kind mounts its repo-root under no name.
    def mounted_repo(self, selector: str) -> str | None:
        return self._mounts.get(selector) if self.kind == "ticket" else None

    # name -> host path of every org.cld.repo.<name> label, read once per request.
    @cached_property
    def _mounts(self) -> dict[str, str]:
        labels = host.capture(["docker", "inspect", self.name, "--format",
                               "{{range $k, $v := .Config.Labels}}{{$k}}={{$v}}{{println}}{{end}}"])
        return {key.removeprefix("org.cld.repo."): path
                for key, _, path in (line.partition("=") for line in os.fsdecode(labels.stdout).splitlines())
                if key.startswith("org.cld.repo.")}

    # "<session>@" is the *workspace* tip, not the session bookmark. The bookmark
    # is static: it sits on the anchor and never follows the work, so it would
    # resolve to the anchor instead of the code the caller just wrote.
    # --ignore-working-copy matters too: without it, `jj -R <repo> log`
    # snapshots the *host's* default workspace as a side effect.
    # A git-only repo has no workspace tip: the session branch is the tip (committed work only).
    def revision(self, repo: str) -> str | None:
        if git_only(repo):
            return git_branch_tip(repo, self.name)
        return commit_id(repo, f"{self.name}@")

    # The agent already forwarded into the caller (cld/docker.py:stage_ssh_agent),
    # so a run can do with the key exactly what the caller itself can, no more:
    # a container launched without an agent gets none here either.
    def ssh_agent(self) -> str:
        return host.out("docker", "inspect", self.name, "--format",
                        f'{{{{range .Mounts}}}}{{{{if eq .Destination "{_CALLER_AGENT_SOCK}"}}}}'
                        "{{.Source}}{{end}}{{end}}") or ""


@dataclass
class CliCaller:
    """The host route's Caller: every input given on the command line by the
    operator (`cld-brokerctl run`), no container involved. The operator already
    holds everything the broker guards, so nothing here is an authorization
    boundary."""

    name: str
    repo_path: str
    revset: str

    kind: ClassVar[Kind] = "host"

    # One repo, given by -C: a ticket's --repo selector has nothing to select here.
    def repo(self, selector: str) -> str:
        if selector:
            raise BadRequest(f"denied: --repo selects a ticket container's mounted repo -- on the host pass "
                             f"-C <path> (using {self.repo_path})")
        return repo_root(self.repo_path)

    # -C is the host's selector, so no repo has a name here.
    def mounted_repo(self, selector: str) -> str | None:
        return None

    # No --ignore-working-copy, unlike LabelCaller: the default revset `@` is the
    # operator's own working copy, and snapshotting it first is what makes
    # uncommitted edits part of the run.
    def revision(self, repo: str) -> str | None:
        return commit_id(repo, self.revset, snapshot=True)

    # `cld-brokerctl run` clears the environment, so the operator's agent comes
    # from broker.conf, as for the task-agent launcher (stage_agent_socket).
    def ssh_agent(self) -> str:
        return host.CONF.get("SSH_AUTH_SOCK", "")
