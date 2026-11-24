"""The task-agent action: launch and manage a task-scoped agent (design section 3.2)."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Mapping

from .. import contract, host, output, store
from ..contract import BadRequest, Denied, Request

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})
START_KINDS = frozenset({"ticket", "host"})

# Only these options of `cld task-agent start` take a separate value; the core parses them.
_START_OPTIONS = contract.OptionSpec(
    values={"-n": "name", "--name": "name", "-p": "prompt", "--prompt": "prompt",
            "--branch": "branch", "-m": "model", "--model": "model",
            "-r": "revision", "--revision": "revision", "--peer": "peer"},
    flags={"--shared-anchor": "shared-anchor"},
    repeatable=frozenset({"peer"}),
)


def _child_env() -> dict[str, str] | None:
    """The child's environment, with the operator's ssh-agent socket when it is live."""
    sock = host.CONF.get("SSH_AUTH_SOCK")
    if not sock:
        return None
    try:
        live = stat.S_ISSOCK(os.stat(sock).st_mode)
    except OSError:
        live = False
    env = dict(os.environ)
    if live:
        env["SSH_AUTH_SOCK"] = sock
    else:
        print(f"[cld-broker] SSH_AUTH_SOCK={sock} is not a live socket -- "
              "launching without agent forwarding", file=sys.stderr)
        env.pop("SSH_AUTH_SOCK", None)
    return env


def _deny_unsafe(args: list[str]) -> None:
    """The tokens a container must never hand to `cld task-agent`: `--` ends option parsing,
    and `--force`/`--parent` would override a reap refusal or forge the recorded owner."""
    for arg in args:
        if arg == "--":
            raise BadRequest("denied: '--' is not accepted")
        if arg == "--force" or arg.startswith("--force="):
            raise BadRequest("denied: --force is host-only")
        if arg == "--parent" or arg.startswith("--parent="):
            raise BadRequest("denied: --parent is set by the broker")


def _option_argv(options: Mapping[str, list[str]]) -> list[str]:
    """Re-emit parsed options in their long spelling: `<field>` names the option."""
    return [token for field, values in options.items() for value in values
            for token in (f"--{field}", value)]


def _run(req: Request, op: str, args: list[str], *, cwd: str | None = None) -> int:
    return output.run_child(["cld", "task-agent", op, *args], cwd=cwd, env=_child_env())


def _start(req: Request) -> int:
    # A listed value option consumes the next token whatever it looks like, `--` included;
    # the old broker refused that token before parsing, so refuse it here now that it is a value.
    if any("--" in values for values in req.options.values()):
        raise BadRequest("denied: '--' is not accepted")
    for arg in req.args:
        if not arg.startswith("@"):
            raise BadRequest(f"denied: prompt ref '{arg}' must be an @ref, not a path")
    assert req.repo is not None
    if store.git_only(req.repo):
        raise Denied(f"denied: task-agents need a jj repo: {req.repo} is a git repo, "
                     "and task-agents are not supported on git")
    args = ["--parent", req.caller.name, *_option_argv(req.options)]
    if "shared-anchor" in req.flags:
        args.append("--shared-anchor")
    return _run(req, "start", [*args, *req.args], cwd=req.repo)


def _status(req: Request) -> int:
    _deny_unsafe(req.args)
    if len(req.args) > 1:
        raise BadRequest("denied: status takes at most one name")
    return _run(req, "status", ["--parent", req.caller.name, *req.args])


def _logs(req: Request) -> int:
    return _run(req, "logs", [*_option_argv(req.options), *req.args])


def _shutdown(req: Request) -> int:
    name = req.args
    all_ = "all" in req.flags
    if len(name) > 1 or bool(name) == all_:
        raise BadRequest("denied: pass a task slug/container name, or --all -- not both")
    return _run(req, "shutdown", ["--parent", req.caller.name, *(["--all"] if all_ else []), *name])


ACTION = (contract.Action("task-agent", {
    "start": contract.Op(_start, START_KINDS, repo="registry", options=_START_OPTIONS),
    "status": contract.Op(_status, ALL_KINDS),
    "logs": contract.Op(_logs, ALL_KINDS,
                        options=contract.OptionSpec(values={"-n": "tail", "--tail": "tail"})),
    "shutdown": contract.Op(_shutdown, ALL_KINDS,
                            options=contract.OptionSpec(values={}, flags={"--all": "all"})),
}),)
