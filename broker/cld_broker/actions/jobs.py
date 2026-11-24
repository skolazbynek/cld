"""The run and chain actions: a ticket starts `cld run` / `cld chain run` on the host.

The broker parses the caller's tokens into fields and rebuilds the host command from them, so
nothing it has not checked can cross. The base must be one committed change inside the caller's
own editable tree. Launches are recorded in ~/.cld/broker-jobs/<caller session>/ -- only to
enforce the cap and to scope status / cancel to the caller's own jobs; nothing in a record
reaches the job. Both actions share the ops; `req.action` picks the kind.
"""

from __future__ import annotations

import calendar
import fcntl
import json
import os
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from .. import contract, host
from ..contract import BadRequest, Denied, Request
from ..output import run_child
from ..secrets import SecretsRefused, read_repo_file
from ..store import host_jj

_JOB_CAP = 2
# A record is "launching" until the host command shows its container or state.json: the cap
# has to count a start that is between the lock and the host command, or parallel starts pass it.
_JOB_LAUNCH_GRACE = 120
_JOB_KEEP_SECONDS = 7 * 24 * 3600
_JOB_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
# What status/cancel take: a record's name, which is `run.<name>` for a run.
_JOB_LOOKUP_RE = re.compile(r"[A-Za-z0-9_.-]+")
_JOB_TEXT_LINES = 5
_JOB_TEXT_WIDTH = 200

# The only start options that take a value; the core parses them, so arity is never guessed.
_START_OPTIONS = contract.OptionSpec(values={
    "-n": "name", "--name": "name",
    "-m": "model", "--model": "model",
    "-p": "prompt", "--prompt": "prompt",
    "-r": "revision", "--revision": "revision",
})


class Job(NamedTuple):
    """One launch record. *name* is the run's session (``run.<suffix>``) or the chain name,
    *base* the change id the job was anchored on."""

    kind: str
    name: str
    repo: str
    base: str
    started_at: int


class JobArgs(NamedTuple):
    refs: list[str]
    name: str
    model: str
    prompt: str
    revision: str


def parse_job_start(kind: str, refs: list[str], options: Mapping[str, list[str]]) -> JobArgs:
    """The checked fields of a start request: the core has split the options, this keeps only the
    domain rules. *refs* are the positionals, a chain's first is ``@<name>``."""
    if kind == "chain" and not (refs and re.fullmatch(r"@[A-Za-z0-9_-]+", refs[0])):
        raise BadRequest("denied: chain start needs @<name> first, with <name> matching [A-Za-z0-9_-]+")
    for ref in refs:
        if not ref.startswith("@") or ref == "@":
            raise BadRequest(f"denied: prompt ref '{ref}' must be an @ref, not a path")
    name = _option(options, "name")
    if name and not _JOB_NAME_RE.fullmatch(name):
        raise BadRequest(f"denied: -n '{name}' must match {_JOB_NAME_RE.pattern}")
    if not (revision := _option(options, "revision")):
        raise BadRequest("denied: -r <revision> is required")
    if kind == "chain" and not name:
        raise BadRequest("denied: chain start needs -n <chain>: the name of this chain, unused")
    return JobArgs(refs, name, _option(options, "model"), _option(options, "prompt"), revision)


def _option(options: Mapping[str, list[str]], field: str) -> str:
    return next(iter(options.get(field, ())), "")


# The revset cld/docker.py:_effective_anchor uses for an isolated anchor's scratch commit
# (a test keeps the two copies equal). The broker imports nothing from cld.
def effective_anchor_revset(session: str) -> str:
    return (
        f'heads(descendants(bookmarks(exact:"{session}")) & '
        # The trailing space before the wildcard is load-bearing, as in docker.py.
        f"description(glob:'cld anchor: {session} *'))"
    )


def _jj_nonempty(repo: str, revset: str) -> bool:
    out = host_jj(repo, "log", "--no-graph", "-r", revset, "-T", "commit_id")
    if out is None:
        raise Denied("denied: jj could not evaluate the base check")
    return bool(out.strip())


def caller_effective_anchor(caller: contract.Caller, repo: str) -> str:
    """Change id of the root of *caller*'s editable tree in *repo*: its scratch commit in
    isolated mode, its base in shared mode. Base and mode come from the host-set launch manifest.
    """
    try:
        entries = json.loads(host.label(caller.name, "org.cld.manifest") or "")["repos"]
        entry = next(entry for entry in entries if os.path.realpath(entry["path"]) == os.path.realpath(repo))
        base, mode = entry["anchor_base"], entry.get("anchor_mode", "isolated")
    except (ValueError, KeyError, TypeError, StopIteration):
        raise Denied(f"denied: no anchor of {caller.name} for this repo in its launch manifest") from None
    if not (isinstance(base, str) and re.fullmatch(r"[0-9a-z]+", base)):
        raise Denied(f"denied: the anchor base of {caller.name} in its launch manifest is not an id")
    if mode != "isolated":
        return base
    found = host_jj(repo, "log", "--no-graph", "-n", "1", "-r", effective_anchor_revset(caller.name),
                    "-T", "change_id")
    if not (found and found.strip()):
        raise Denied(f"denied: the scratch commit of {caller.name} was not found -- cannot tell its editable tree")
    return found.strip()


def _job_commits(repo: str, revset: str) -> list[str]:
    """Up to two ``<commit id> <change id>`` rows of *revset*; none when it does not resolve."""
    out = host_jj(repo, "log", "--no-graph", "-n", "2", f"--revisions={revset}",
                  "-T", 'commit_id ++ " " ++ change_id ++ "\\n"')
    return (out or "").splitlines()


def resolve_job_base(caller: contract.Caller, repo: str, revision: str) -> str:
    """Change id of the one commit *revision* names, once it is a commit the caller may build
    on: inside its tree and not any workspace's working copy. The host command gets the change
    id, so it must resolve the same commit the checks saw."""
    rows = _job_commits(repo, revision)
    if len(rows) != 1:
        raise Denied(f"denied: -r '{revision}' must resolve to exactly one commit (none or several found)")
    commit, change = rows[0].split()
    if _job_commits(repo, change) != rows:
        raise Denied(f"denied: change id {change} is divergent or shadowed by a bookmark -- pick another commit")
    # commit_id() / change_id() read the id namespace only: a bookmark named like an id cannot shadow it.
    if not _jj_nonempty(repo, f"commit_id({commit}) & descendants(change_id({caller_effective_anchor(caller, repo)}))"):
        raise Denied(f"denied: -r '{revision}' is outside the editable tree of {caller.name}")
    if _jj_nonempty(repo, f"commit_id({commit}) & working_copies()"):
        raise Denied(f"denied: -r '{revision}' is a working-copy commit, which changes with every snapshot -- "
                     "run `jj new` first, or pick its parent change")
    return change


def _job_dir(caller: contract.Caller) -> Path:
    return Path.home() / ".cld" / "broker-jobs" / caller.name


@contextmanager
def _job_lock(caller: contract.Caller) -> Iterator[None]:
    """Exclusive lock on the caller's job folder, so two starts cannot both pass the cap."""
    folder = _job_dir(caller)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    with open(folder / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _job_write(caller: contract.Caller, job: Job) -> None:
    path = _job_dir(caller) / f"{job.kind}-{job.name}.json"
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump(job._asdict(), file)
    os.replace(tmp, path)


def _job_records(caller: contract.Caller) -> list[Job]:
    """The caller's records, oldest first. Finished ones past the retention are removed here,
    so every call sweeps."""
    jobs = []
    for path in _job_dir(caller).glob("*.json"):
        try:
            job = Job(**json.loads(path.read_text()))
            old = time.time() - job.started_at > _JOB_KEEP_SECONDS
        except (OSError, ValueError, TypeError):
            continue
        if old and not _job_running(job):
            path.unlink(missing_ok=True)
        else:
            jobs.append(job)
    return sorted(jobs, key=lambda job: job.started_at)


def _chain_state(job: Job) -> dict | None:
    try:
        # chain.<name>: the identifier of cld/names.py:chain_id (the broker cannot import it).
        data = read_repo_file(job.repo, f".cld/chains/chain.{job.name}/state.json")
        state = json.loads(data) if data else None
    except (SecretsRefused, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _pid_alive(pid: object) -> bool:
    if not (isinstance(pid, int) and pid > 0):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _job_launching(job: Job) -> bool:
    return time.time() - job.started_at < _JOB_LAUNCH_GRACE


def _job_running(job: Job) -> bool:
    """Liveness (design §5.6): a run's container is running; a chain's state.json says running
    and its pid is alive. A young record with no sign of the job yet counts as live."""
    if job.kind == "run":
        running = host.out("docker", "inspect", "-f", "{{.State.Running}}", job.name)
        return _job_launching(job) if running is None else running == "true"
    state = _chain_state(job)
    if state is None:
        return _job_launching(job)
    if state.get("status") != "running":
        return False
    return _pid_alive(state.get("pid")) or (state.get("pid") == 0 and _job_launching(job))


def _jj_file(job: Job, revision: str, path: str) -> str | None:
    return host_jj(job.repo, "file", "show", "-r", revision, path)


def _jj_json(job: Job, revision: str, path: str) -> dict | None:
    """A JSON object committed on *revision*: None when the file is absent, {} when unreadable."""
    if (raw := _jj_file(job, revision, path)) is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _status_text(value: object) -> str:
    return value if isinstance(value, str) and value else "unknown"


def _job_state(job: Job) -> str:
    """running, a run's summary status (success, failed, no_changes, ...), a chain's state.json
    status (success, failed, interrupted, ...), `stale` (running, runner gone) or `gone`.
    """
    if _job_running(job):
        return "running"
    if job.kind == "run":
        summary = _jj_json(job, job.name, f"agent-output-{job.name}/summary.json")
        return "gone" if summary is None else _status_text(summary.get("status"))
    state = _chain_state(job)
    if state is None:
        return "gone"
    return "stale" if state.get("status") == "running" else _status_text(state.get("status"))


def _clip(text: str) -> str:
    return text[:_JOB_TEXT_WIDTH]


def _number(value: object, template: str) -> str | None:
    return template.format(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _iso_epoch(text: object) -> int | None:
    try:
        return calendar.timegm(time.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _job_detail(job: Job) -> list[str]:
    """The `key: value` lines of `status <name>`: name, kind and state first, the rest as
    available (design §5.5). Capped, and relative to the repo: no host path is printed.
    """
    state = _job_state(job)
    fields: dict[str, str | None] = {"name": job.name, "kind": job.kind, "state": state}
    failure = ""
    if job.kind == "run":
        summary = _jj_json(job, job.name, f"agent-output-{job.name}/summary.json")
        result = _jj_json(job, job.name, f"agent-output-{job.name}/result.json") or {}
        fields |= {
            "bookmark": job.name,
            "base": job.base,
            "cost": _number(result.get("cost_usd", result.get("total_cost_usd")), "{:.4f}"),
            "duration": _number((summary or {}).get("duration_seconds"), "{:.0f}s"),
            "outputs": None if summary is None else f"agent-output-{job.name}/",
        }
        failure = _jj_file(job, job.name, f"agent-output-{job.name}/AGENT-FAILURE.md") or ""
    else:
        chain = _chain_state(job) or {}
        started, finished = _iso_epoch(chain.get("started_at")), _iso_epoch(chain.get("finished_at"))
        steps = [step for step in chain.get("completed_steps") or [] if isinstance(step, dict)]
        fields |= {
            "bookmark": f"chain.{job.name}",
            "base": job.base,
            "cost": _number(chain.get("total_cost_usd"), "{:.4f}"),
            "duration": None if started is None else f"{(finished or int(time.time())) - started}s",
            "outputs": f"chain-outputs/{job.name}/" if steps else None,
            "steps": " ".join(f"{step.get('name')}={step.get('status')}" for step in steps) or None,
        }
        failure = chain.get("failure_reason") if isinstance(chain.get("failure_reason"), str) else ""
    lines = [f"{key}: {_clip(value)}" for key, value in fields.items() if value is not None]
    if shown := [_clip(line) for line in failure.splitlines() if line.strip()][:_JOB_TEXT_LINES]:
        lines += [f"failure: {shown[0]}", *(f"  {line}" for line in shown[1:])]
    return lines


def _job_name_free(kind: str, repo: str, name: str, jobs: list[Job]) -> bool:
    if any(job.kind == kind and job.name == name and _job_running(job) for job in jobs):
        return False
    if kind == "run":  # a stopped container of that name would still block `docker run --name`
        return host.out("docker", "inspect", "-f", "{{.State.Running}}", name) is None
    return (_chain_state(Job(kind, name, repo, "", 0)) or {}).get("status") != "running"


def _job_pick_name(kind: str, repo: str, requested: str, jobs: list[Job]) -> str:
    # run.<name>: the identifier of cld/names.py:run_id (the broker cannot import it).
    if kind == "run" and not requested:
        while not _job_name_free(kind, repo, name := f"run.{os.urandom(3).hex()}", jobs):
            pass
        return name
    name = f"run.{requested}" if kind == "run" else requested
    if not _job_name_free(kind, repo, name, jobs):
        raise Denied(f"denied: a {kind} named '{name}' already exists or is running")
    return name


def _job_command(kind: str, args: JobArgs, name: str, change: str) -> list[str]:
    command = (["cld", "run", *args.refs, "-n", name.removeprefix("run.")]
               if kind == "run" else ["cld", "chain", "run", *args.refs, "-n", name])
    command += ["-r", change]
    if args.model:
        command += ["-m", args.model]
    if args.prompt:
        command += ["-p", args.prompt]
    return command


def _start(req: Request) -> int:
    kind = req.action
    assert req.repo is not None  # the registry declares start's repo need as mounted
    repo = req.repo
    args = parse_job_start(kind, req.args, req.options)
    if not os.path.isdir(f"{repo}/.jj"):
        raise Denied(f"denied: repo '{Path(repo).name}' is not jj-backed -- {kind} start needs jj")
    change = resolve_job_base(req.caller, repo, args.revision)
    with _job_lock(req.caller):
        jobs = _job_records(req.caller)
        if len(live := [job.name for job in jobs if _job_running(job)]) >= _JOB_CAP:
            raise Denied(f"denied: {req.caller.name} already has {len(live)} live jobs ({', '.join(live)}) -- "
                         "wait for one to finish or cancel it")
        name = _job_pick_name(kind, repo, args.name, jobs)
        _job_write(req.caller, Job(kind, name, repo, change, int(time.time())))
    print(f"started: {name}")
    return run_child(_job_command(kind, args, name, change), cwd=repo)


def _find_job(caller: contract.Caller, kind: str, repo: str | None, name: str) -> Job:
    if not _JOB_LOOKUP_RE.fullmatch(name):
        raise BadRequest(f"denied: '{name}' is not a {kind} name")
    if job := next((job for job in _job_records(caller)
                    if job.kind == kind and job.name == name and repo in (None, job.repo)), None):
        return job
    raise Denied(f"denied: {caller.name} has no {kind} '{name}' started through the broker")


def _status(req: Request) -> int:
    kind = req.action
    if len(req.args) > 1:
        raise BadRequest("denied: status takes at most one name")
    if req.args:
        print("\n".join(_job_detail(_find_job(req.caller, kind, req.repo, req.args[0]))))
        return 0
    for job in _job_records(req.caller):
        if job.kind == kind and req.repo in (None, job.repo):
            print(f"{job.name}\t{job.kind}\t{_job_state(job)}\t{job.base}")
    return 0


def _cancel(req: Request) -> int:
    kind = req.action
    if len(req.args) != 1:
        raise BadRequest("denied: cancel takes exactly one name")
    job = _find_job(req.caller, kind, req.repo, req.args[0])
    # A stale chain is cancelled too: `cld chain cancel` is what marks it interrupted.
    if (state := _job_state(job)) not in ("running", "stale"):
        raise Denied(f"denied: {kind} '{job.name}' is not running (state: {state})")
    if kind == "run":
        return run_child(["docker", "stop", job.name])
    return run_child(["cld", "chain", "cancel", job.name], cwd=job.repo)


_OPS = {
    "start": contract.Op(run=_start, kinds=frozenset({"ticket"}), repo="mounted", options=_START_OPTIONS),
    "status": contract.Op(run=_status, kinds=frozenset({"ticket"}), repo="optional"),
    "cancel": contract.Op(run=_cancel, kinds=frozenset({"ticket"}), repo="optional"),
}
RUN = contract.Action("run", _OPS)
CHAIN = contract.Action("chain", _OPS)
ACTION = (RUN, CHAIN)
