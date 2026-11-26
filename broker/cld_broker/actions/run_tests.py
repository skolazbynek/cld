"""The run-tests and tests actions: background pytest runs and their records.

`run-tests` only starts a run in the runtests image and prints its id; `tests` follows it
(`status`, `log`, `wait`, `cancel`, and the host-only `sweep`). The run's state lives in files
below ``<TESTS_RUNS_ROOT>/<session>/<id>/`` (docs/design-broker-test-jobs.md §4-§6); this module
is the glue between `testplan`, `testruns` and the caller.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone

from .. import host, output, runner, settings, store, testplan, testruns
from ..contract import Action, BadRequest, Denied, HostError, Op, OptionSpec, Request
from ..testruns import ENDED_STATES, LIVE_STATES

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})
HOST_ONLY = frozenset({"host"})

# The image gate of design §8.3: an image without this label predates background runs.
_RUNTESTS_API_LABEL = "org.cld.runtests-api"
_RUNTESTS_API = "2"

_LITERAL_MIN = 8
# The page of one reply (design §4.1, §6.3) and the live raw line the op refuses to read.
_LOG_PAGE = 64 * 1024
_WAIT_PAGE = 16 * 1024
_RAW_LINE_MAX = 1 << 20
_LOG_TAIL_DEFAULT = 200
_LOG_TAIL_MAX = 2000
# `tests status` without an id lists the newest this many runs; an id gives the details.
_STATUS_LIST_LIMIT = 50
_WAIT_TAIL_LINES = 60
_WAIT_DEFAULT = 420
_WAIT_MAX = 420
_WAIT_POLL = 5
# Reserved before the wait budget ends for the final status, log and finalize (design §4.4).
_WAIT_RESERVE = 15
# The most the top-of-request sweep may use, so a wait's total stays under its timeout (§5.9).
_WAIT_SWEEP_MAX = 20
_EXIT_WAIT_TIMEOUT = 124
_EXIT_WAIT_OTHER_END = 86

_PROGRESS_RE = re.compile(rb"\[ *([0-9]+)%\]")


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _warn_all(warnings: list[str]) -> None:
    for warning in warnings:
        _warn(f"cld-broker: warning: {warning}")


# ---- run-tests ---------------------------------------------------------------------------------

def run_tests(req: Request) -> int:
    """Start one background run and return at once (design §5.3)."""
    assert req.repo is not None and req.revision is not None and req.secrets is not None
    caller = req.caller.name
    testruns.sweep(caller=caller, announce=True)
    loaded = settings.load_settings(req.repo)
    plan = testplan.plan_run(loaded, req.args, settings.max_runtime_cap())
    # The core already reported the base section's warnings for this request (design §7.1).
    _warn_all([warning for warning in plan.warnings if warning not in set(loaded.base_warnings)])
    # A bad broker.conf value must refuse before a run dir exists (design §5.11).
    testruns.cancel_grace()
    testruns.log_max_bytes()

    image = host.setting("RUNTESTS_IMAGE")
    _check_image(image)
    _refuse_conflicted(req.repo, req.revision)

    lf_source = _lf_source(req) if plan.lf else None
    # Everything below runs before a run dir exists, so a refused store or image leaves none.
    store_args = runner.store_container_args(req.repo, image)
    agent_args = runner.agent_mount(req.caller.ssh_agent())
    venv_args = runner.venv_cache_args(req.repo, image)
    image_id = host.out_strict("docker", "image", "inspect", "--format", "{{.Id}}", image)

    meta = {
        "caller_kind": req.caller.kind,
        "repo": req.repo,
        "repo_name": _mounted_name(req),
        "revision": req.revision,
        "argv": plan.argv,
        "lf_source": lf_source[0].id if lf_source is not None else None,
        "max_runtime": plan.max_runtime,
        "env_file": req.secrets.source,
        "image_id": image_id,
    }
    cancelled = launched_failure = None
    failure_reason = ""
    with testruns.start_run(req.caller.name, meta, env_data=req.secrets.data) as run:
        if testruns.read_cancel(run) is not None:
            cancelled = "before"
        else:
            if lf_source is not None:
                _seed_lastfailed(run, lf_source[1])
            result = host.capture(
                _run_argv(req, run, image, plan, store_args, agent_args, venv_args),
                stderr=subprocess.PIPE)
            if result.returncode:
                launched_failure = result
                # Written under the run lock: a reader's sweep can finalize the run as `lost`
                # between the release below and our own blocking finalize (design §5.3 step 6).
                failure_reason = _failure_reason(req, result)
                testruns.write_reason(run, failure_reason)
            else:
                testruns.mark_launched(run)
                if testruns.read_cancel(run) is not None:
                    cancelled = "after"

    # Never finalize inside start_run: the run lock would make a dead unlaunched run look starting.
    if launched_failure is not None:
        host.rm_container(run.container)
        # A reader's momentary lock probe must not drop docker's reason: wait for the lock.
        testruns.finalize(
            run, state_=testruns.State(testruns.STATE_SETUP_FAILED),
            reason=failure_reason or f"docker run exited with status {launched_failure.returncode}",
            caller=caller, blocking=True)
        raise HostError(f"docker run failed: {failure_reason or f'exit {launched_failure.returncode}'}")
    # The start's last check can miss a cancel written after it: a cancel that saw `starting`
    # only recorded the request, so re-check now the run lock is released (design §5.3 step 7).
    if cancelled is None and testruns.read_cancel(run) is not None:
        cancelled = "after"
    if cancelled is not None:
        # A cancel seen here is acted on at once: `docker rm -f`, no SIGINT/grace dance.
        if cancelled == "after":
            host.rm_container(run.container)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_CANCELLED), caller=caller)
        if cancelled == "before":
            raise Denied(f"denied: run {run.id} was cancelled before launch")
        raise Denied(f"denied: run {run.id} was cancelled after launch")

    _print_start(run, plan, req, loaded.base.project_dir)
    return 0


def _failure_reason(req: Request, failure: subprocess.CompletedProcess) -> str:
    """`docker run`'s stderr, masked whole before the cut: a secret crossing the cut loses its
    tail."""
    return req.masker.mask_text(os.fsdecode(failure.stderr or b"")).strip()[:500]


def _check_image(image: str) -> None:
    """Refuse a runner image that is not there, then one older than background runs (§8.3).
    Only docker's "No such image" (in any case) means the image was never built on the host; any
    other `docker image inspect` failure (a down daemon, say) is a host error, not a denial."""
    result = host.capture(["docker", "image", "inspect", "--format",
                           f'{{{{index .Config.Labels "{_RUNTESTS_API_LABEL}"}}}}', image],
                          stderr=subprocess.PIPE)
    if result.returncode:
        stderr = os.fsdecode(result.stderr or b"")
        if "no such image" not in stderr.lower():
            detail = host.first_line(stderr.strip()) or f"exit {result.returncode}"
            raise HostError(f"docker image inspect failed: {detail}")
        raise Denied(f"denied: image {image} is not built on the host -- build it with "
                     "runtests/build.sh")
    if os.fsdecode(result.stdout or b"").strip() != _RUNTESTS_API:
        raise Denied(f"denied: image {image} predates background runs -- rebuild it with "
                     "runtests/build.sh")


def _mounted_name(req: Request) -> str:
    """The caller's mounted name for *req.repo*, else the host directory name (design §7.4 step
    2): a ticket workspace is ``/workspace/<ticket>/<mounted name>``, not the host basename."""
    if req.caller.kind == "ticket":
        for name, path in getattr(req.caller, "_mounts", {}).items():
            if path == req.repo:
                return name
    return os.path.basename(req.repo)


def _refuse_conflicted(repo: str, revision: str) -> None:
    """A conflicted commit's git tree holds `.jjconflict-*` dirs, not the files (design §5.3)."""
    if store.git_only(repo):
        return
    conflict = store.host_jj(repo, "log", "--no-graph", "-r", revision, "-T", 'if(conflict, "c")')
    if conflict is None:
        raise HostError(f"cannot check revision {revision} for conflicts in {repo}")
    if conflict.strip():
        raise Denied(f"denied: revision {revision} has conflicts -- resolve them first")


def _lf_source(req: Request) -> tuple[testruns.Run, bytes]:
    """The newest earlier `finished` run of the same repo with failures (7.4 step 6), together
    with its `lastfailed` bytes read once, so a later retention cannot empty the seed."""
    for run in reversed(testruns.runs(req.caller.name)):
        meta = testruns.read_meta(run) or {}
        if meta.get("repo") != req.repo:
            continue
        current = testruns.state(run)
        if current.name not in ENDED_STATES:
            continue
        if testruns.read_final(run) is None:
            current = testruns.finalize(run, state_=current, caller=req.caller.name)
            if testruns.read_final(run) is None:
                # Another process owns the run's lock; its `lastfailed` is not there yet, but an
                # older finished run may still be the source (design §7.4 step 6).
                continue
        if current.name != testruns.STATE_FINISHED:
            continue
        if data := _lastfailed(run):
            return run, data
        # The first finished run is the source: an empty lastfailed means it passed.
        break
    raise Denied("denied: no earlier finished run with failures -- run it without --lf first")


def _lastfailed(run: testruns.Run) -> bytes:
    """The run's kept `lastfailed` bytes when they name at least one failure; `{}` (what pytest
    writes after a passing `--lf` run), an unreadable file and malformed JSON are no failures
    (design §7.4 step 6)."""
    try:
        data = run.lastfailed_path.read_bytes()
    except OSError:
        return b""
    try:
        parsed = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return b""
    return data if isinstance(parsed, dict) and parsed else b""


def _seed_lastfailed(run: testruns.Run, data: bytes) -> None:
    cache = run.out / "pytest-cache" / "v" / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "lastfailed").write_bytes(data)


def _run_argv(req: Request, run: testruns.Run, image: str, plan: testplan.TestPlan,
              store_args: list[str], agent_args: list[str], venv_args: list[str]) -> list[str]:
    """The detached `docker run` of design §5.3 step 5: only the store rows, the run's own
    `out/` and `.env` copy, the caller's agent and the venv cache are mounted."""
    meta = testruns.read_meta(run) or {}
    deadline = int(meta["deadline"])
    argv = [
        "docker", "run", "--detach", "--rm", "--init", "--name", run.container,
        "--label", f"org.cld.rt-session={run.session}",
        "--label", f"org.cld.rt-id={run.id}",
        "--label", f"org.cld.rt-deadline={deadline}",
        # The stray sweep reaps only containers of this broker's runs root (design §5.2).
        "--label", f"{testruns.RUNS_ROOT_LABEL}={testruns.runs_root_label(run.root)}",
        "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
        *store_args,
    ]
    if run.env_path.exists():
        argv += ["--mount", f"type=bind,src={run.env_path},dst=/secrets/.env,readonly"]
    argv += [
        *agent_args,
        *venv_args,
        "--mount", f"type=bind,src={run.out},dst=/results",
        "-e", f"REVISION={req.revision}",
    ]
    for key in ("PROJECT_SUBDIR", "PYTEST_ADDOPTS", "POETRY_INSTALL_ARGS", "TZ"):
        if key in plan.env:
            argv += ["-e", f"{key}={plan.env[key]}"]
    argv += [
        "-e", "CLD_RT_RESULTS_DIR=/results",
        "-e", f"CLD_RT_DEADLINE={deadline}",
        "-e", f"CLD_RT_KILL_GRACE={testruns.cancel_grace()}",
        "-e", f"CLD_RT_LOG_MAX_BYTES={testruns.log_max_bytes()}",
        image,
        *plan.argv,
    ]
    return argv


def _print_start(run: testruns.Run, plan: testplan.TestPlan, req: Request, project_dir: str) -> None:
    """The start block of design §4.3."""
    print(f"started: {run.id}")
    print(f"pytest cwd: {project_dir}  max runtime: {plan.max_runtime}s  revision: {req.revision}")
    print(f"pytest args: {shlex.join(plan.argv)}")
    print(f"next: cld broker tests wait {run.id}")


# ---- tests: shared helpers ---------------------------------------------------------------------

def _strip_repo(args: list[str]) -> list[str]:
    """A leading `--repo NAT` is accepted and ignored: runs are found by session and id (§9)."""
    if args[:1] == ["--repo"] and len(args) >= 2:
        return args[2:]
    if args[:1] and args[0].startswith("--repo="):
        return args[1:]
    return list(args)


def _find_run(req: Request, run_id: str) -> testruns.Run:
    """Only the caller's own runs are visible; an unknown or foreign id is no run (design §4.1)."""
    if not testruns.RUN_ID_RE.fullmatch(run_id):
        raise BadRequest(f"'{run_id}' is not a run id")
    for run in testruns.runs(req.caller.name):
        if run.id == run_id:
            return run
    raise Denied(f"no test run '{run_id}' for {req.caller.name}")


def _settle(run: testruns.Run, caller: str | None = None, *, started: float | None = None,
            budget: float | None = None) -> testruns.State:
    """An ended run is finalized before its log or state is read (design §6.3). A status *list*
    passes the request's *started* and *budget*, so a run whose finalize does not fit shows its
    derived state and stays raw for a later request (design §5.9); an id op finalizes its own."""
    current = testruns.state(run)
    if current.name in ENDED_STATES and testruns.read_final(run) is None:
        final = testruns.finalize_if_fits(run, state_=current, caller=caller,
                                          started=started, budget=budget)
        if final is not None:
            current = final
    return current


def _one(options: dict[str, list[str]], field: str) -> str | None:
    return next(iter(options.get(field, ())), None)


def _positive(value: str, name: str) -> int:
    if not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise BadRequest(f"denied: {name} must be a positive integer, got '{value}'")
    return int(value)


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{minutes:02d}m{seconds:02d}s"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours:02d}h{minutes:02d}m"


def _human_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} KB"
    if size < 1024 ** 3:
        return f"{size / 1024 ** 2:.1f} MB"
    return f"{size / 1024 ** 3:.1f} GB"


def _repo_name(meta: dict) -> str:
    name = meta.get("repo_name")
    if isinstance(name, str) and name:
        return name
    repo = meta.get("repo")
    return os.path.basename(repo) if isinstance(repo, str) and repo else ""


def _masked_log(run: testruns.Run, final: dict) -> bytes:
    """The masked log finalize wrote, bounded by `final.json`'s `log_bytes`: masking expands a
    line, so the masked log may be several times the raw cap (design §6.3). A missing or bad
    `log_bytes` falls back to a bounded read of four caps, never an unbounded one."""
    limit = final.get("log_bytes")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        limit = 4 * testruns.log_max_bytes_lenient()
    try:
        with open(run.log_path, "rb") as file:
            return file.read(limit)
    except OSError:
        return b""


def _raw_log_head(run: testruns.Run, cap: int) -> bytes | None:
    """The first *cap* bytes of the raw `out/log`; None when it is absent or not a regular file."""
    stream = testruns._open_out(run, "log")
    if stream is None:
        return None
    with stream:
        return stream.read(cap)


def _log_source(run: testruns.Run, req: Request | None = None) -> tuple[bytes, bool]:
    """(bytes, live) of the run's log: the masked copy after finalize, else the raw `out/log`.

    The reader invariant of design §6.3: finalize masks the log, writes `final.json`, and only
    then deletes the raw log and `<id>/env`, so the merged literals of the env copy must be
    read *before* the raw log, and a missing env copy means `final.json` is already there. The
    raw log is read bounded to the cap: a live log past `TESTS_LOG_MAX_BYTES` shows its first
    bytes instead of nothing (user decision 17)."""
    cap = testruns.log_max_bytes_lenient()
    final = testruns.read_final(run)
    if final is not None:
        return _masked_log(run, final), False
    if req is not None:
        env = testruns.read_env(run)
        _add_env_literals(req, env)
        if env is None and (final := testruns.read_final(run)) is not None:
            return _masked_log(run, final), False
    data = _raw_log_head(run, cap)
    if data is None and (final := testruns.read_final(run)) is not None:
        return _masked_log(run, final), False
    return data or b"", True


def _complete_lines(data: bytes, live: bool) -> list[bytes]:
    """Whole lines only: a trailing partial line waits until the run ends (design §6.3)."""
    if live and data and not data.endswith(b"\n"):
        end = data.rfind(b"\n")
        data = data[:end + 1] if end >= 0 else b""
    if not data:
        return []
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _add_env_literals(req: Request, data: bytes | None) -> None:
    """The run's own `.env` values, so a live line is masked before any page cut (design §6.3)."""
    if data:
        values = host.parse_env_text(data.decode(errors="surrogateescape")).values()
        req.masker.add_literals(value for value in values if len(value) >= _LITERAL_MIN)


def _log_lines(req: Request, run: testruns.Run) -> tuple[list[bytes], bool]:
    data, live = _log_source(run, req)
    return _complete_lines(data, live), live


def _log_capped(run: testruns.Run, final: dict | None) -> bool:
    """Whether the log reached `TESTS_LOG_MAX_BYTES`: recorded in `final.json` once finalized;
    before that the runner's `log_limit` mark or a raw log of at least the cap (design §5.8)."""
    if final is not None:
        return bool(final.get("log_truncated"))
    events = testruns.read_out(run, "events") or b""
    if b"log_limit" in events.split():
        return True
    try:
        info = os.lstat(run.out / "log")
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size >= testruns.log_max_bytes_lenient()


def _print_from(req: Request, lines: list[bytes], start: int, live: bool) -> list[int]:
    """Whole lines from line *start* (1-based) up to the page, then a next-page footer (§4.1);
    return the line numbers on the page."""
    total = len(lines)
    if start > total:
        _warn(f"[cld-broker] line {start} is past the end ({total} lines)")
        return []
    used = 0
    last = start - 1
    for index in range(start - 1, total):
        number = index + 1
        raw = lines[index]
        if live and len(raw) > _RAW_LINE_MAX:
            _warn(f"[cld-broker] line {number}: {len(raw)} bytes, shown after the run ends")
            last = number
            continue
        masked = req.masker.mask_bytes(raw) + b"\n"
        room = _LOG_PAGE - used
        if len(masked) <= room:
            output.emit(masked, sys.stdout)
            used += len(masked)
            last = number
            continue
        # Stop before a line that does not fit so the next page starts at it; only a first line
        # longer than the whole page is cut (design §4.1).
        if used == 0:
            output.emit(masked[:_LOG_PAGE - 1] + b"\n", sys.stdout)
            last = number
            _warn(f"[cld-broker] line {number} cut at {_LOG_PAGE // 1024} KiB")
        break
    if last < start:
        return []
    next_ = f"; next: --from {last + 1}" if last < total else ""
    _warn(f"[cld-broker] lines {start}-{last} of {total}{next_}")
    return list(range(start, last + 1))


def _print_tail(req: Request, lines: list[bytes], count: int, live: bool, page: int) -> list[int]:
    """The last *count* lines, keeping the newest that fit *page*, masked before the cut; return
    the line numbers on the page."""
    total = len(lines)
    selected = lines[max(0, total - count):]
    start = total - len(selected)
    chunks: list[tuple[int, bytes, bool]] = []
    notices: list[tuple[int, str]] = []
    used = 0
    for offset in range(len(selected) - 1, -1, -1):
        raw = selected[offset]
        number = start + offset + 1
        if live and len(raw) > _RAW_LINE_MAX:
            notices.append((number, f"[cld-broker] line {number}: {len(raw)} bytes, "
                                    "shown after the run ends"))
            continue
        masked = req.masker.mask_bytes(raw)
        if not chunks and len(masked) + 1 > page:
            chunks.insert(0, (number, masked[:page - 1], True))
            break
        if used + len(masked) + 1 > page:
            break
        chunks.insert(0, (number, masked, False))
        used += len(masked) + 1
    for number, data, cut in chunks:
        output.emit(data + b"\n", sys.stdout)
        if cut:
            _warn(f"[cld-broker] line {number} cut at {page // 1024} KiB")
    for _number, notice in sorted(notices):
        _warn(notice)
    return [number for number, _data, _cut in chunks]


def _warn_cut_lines(cut_lines: object, shown: list[int]) -> None:
    """A finalized log line cut at 1 MiB says so when its page shows it (design §6.3)."""
    if not isinstance(cut_lines, list):
        return
    on_page = set(shown)
    for number in cut_lines:
        if isinstance(number, int) and not isinstance(number, bool) and number in on_page:
            _warn(f"[cld-broker] line {number} cut at 1 MiB")


def _status_lines(run: testruns.Run, current: testruns.State | None = None, *,
                  caller: str | None = None) -> list[str]:
    """The `key: value` block of `tests status ID` (design §4.3)."""
    current = current or _settle(run, caller)
    meta = testruns.read_meta(run) or {}
    final = testruns.read_final(run) or {}
    now = int(time.time())
    started = meta.get("started")
    fields: list[tuple[str, str | None]] = [("id", run.id), ("state", current.name)]
    if current.phase:
        fields.append(("phase", current.phase))
    fields.append(("repo", _repo_name(meta)))
    if meta.get("revision"):
        fields.append(("revision", str(meta["revision"])))
    if isinstance(started, int):
        ended = final.get("ended")
        elapsed = (int(ended) if isinstance(ended, int) else now) - started
        fields.append(("started", _iso(started)))
        fields.append(("elapsed", _duration(elapsed)))
        deadline = meta.get("deadline")
        if current.name in LIVE_STATES and isinstance(deadline, int):
            fields.append(("deadline", f"{_duration(deadline - now)} left"))
    progress = _progress(run, current)
    if progress:
        fields.append(("progress", progress))
    if current.name in LIVE_STATES:
        idle = _idle(run)
        if idle is not None:
            fields.append(("idle", f"{idle}s"))
    log_bytes = _log_bytes(run, final)
    if log_bytes is not None:
        fields.append(("log", _human_bytes(log_bytes)))
    if _log_capped(run, final or None):
        fields.append(("capped", "log passed the cap"))
    if current.name in ENDED_STATES:
        if final.get("summary"):
            fields.append(("summary", str(final["summary"])))
        exit_ = _status_exit(run, final)
        if exit_ is not None:
            fields.append(("exit", str(exit_)))
    return [f"{key}: {value}" for key, value in fields if value not in (None, "")]


def _progress(run: testruns.Run, current: testruns.State) -> str:
    """The last `[ NN%]` in the tail of a live run's raw log; an ended run has no progress."""
    if current.name not in LIVE_STATES:
        return ""
    stream = testruns._open_out(run, "log")
    if stream is None:
        return ""
    with stream:
        try:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - _WAIT_PAGE))
            data = stream.read(_WAIT_PAGE)
        except OSError:
            return ""
    found = _PROGRESS_RE.findall(data)
    return f"{int(found[-1])}%" if found else ""


def _idle(run: testruns.Run) -> int | None:
    try:
        info = os.lstat(run.out / "log")
    except OSError:
        return None
    return max(0, int(time.time() - info.st_mtime)) if stat.S_ISREG(info.st_mode) else None


def _log_bytes(run: testruns.Run, final: dict) -> int | None:
    if final.get("log_bytes") is not None:
        return int(final["log_bytes"])
    try:
        info = os.lstat(run.out / "log")
    except OSError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def _raw_exit(run: testruns.Run) -> int | None:
    data = testruns.read_out(run, "exit")
    if not data:
        return None
    try:
        return int(data.decode("ascii", "strict").strip())
    except ValueError:
        return None


def _status_exit(run: testruns.Run, final: dict) -> int | None:
    """`final.json`'s exit, or the raw `out/exit` while finalize was skipped (design §4.3)."""
    exit_ = final.get("exit")
    return _raw_exit(run) if exit_ is None and not final else exit_


# ---- tests ops ---------------------------------------------------------------------------------

def tests_status(req: Request) -> int:
    """`status [ID]`: one detail block, or one line per own run, oldest first (design §4.3)."""
    caller = req.caller.name
    started = time.monotonic()
    testruns.sweep(caller=caller, announce=True)
    args = _strip_repo(req.args)
    if len(args) > 1:
        raise BadRequest("denied: tests status takes at most one run id")
    if args:
        run = _find_run(req, args[0])
        current = _settle(run, caller)
        _report_state_warning(current)
        print("\n".join(_status_lines(run, current)))
        return 0
    runs = testruns.runs(req.caller.name)
    for run in runs[-_STATUS_LIST_LIMIT:]:
        # The list shares the request budget: a finalize that does not fit stays raw.
        current = _settle(run, caller, started=started, budget=testruns._SWEEP_BUDGET)
        _report_state_warning(current)
        meta = testruns.read_meta(run) or {}
        final = testruns.read_final(run) or {}
        exit_ = _status_exit(run, final)
        print("\t".join([
            run.id, current.name, _repo_name(meta) or "-",
            _iso(meta["started"]) if isinstance(meta.get("started"), int) else "-",
            "-" if exit_ is None else str(exit_),
        ]))
    if len(runs) > _STATUS_LIST_LIMIT:
        print(f"showing {_STATUS_LIST_LIMIT} of {len(runs)} runs; use an id for details")
    return 0


def tests_log(req: Request) -> int:
    """`log ID [--tail N | --from LINE]`: page the run's log by line number (design §4.1)."""
    caller = req.caller.name
    testruns.sweep(caller=caller, announce=True)
    args = _strip_repo(req.args)
    if len(args) != 1:
        raise BadRequest("denied: tests log takes exactly one run id")
    tail, from_ = _one(req.options, "tail"), _one(req.options, "from")
    if tail is not None and from_ is not None:
        raise BadRequest("denied: --tail and --from are exclusive")
    count = _LOG_TAIL_DEFAULT if tail is None else _positive(tail, "--tail")
    if count > _LOG_TAIL_MAX:
        raise BadRequest(f"denied: --tail is at most {_LOG_TAIL_MAX} lines")
    start = None if from_ is None else _positive(from_, "--from")
    run = _find_run(req, args[0])
    _report_state_warning(_settle(run, caller))
    final = testruns.read_final(run)
    lines, live = _log_lines(req, run)
    if start is not None:
        shown = _print_from(req, lines, start, live)
    else:
        shown = _print_tail(req, lines, count, live, _LOG_PAGE)
    if final is not None:
        _warn_cut_lines(final.get("cut_lines"), shown)
    if _log_capped(run, final):
        _warn(f"[cld-broker] log passed the cap -- only the first {testruns.log_max_bytes_lenient()} bytes were kept")
    return 0


def tests_wait(req: Request) -> int:
    """`wait ID [--timeout SEC]`: block until the run ends, at most 420 s (design §4.4)."""
    request_started = time.monotonic()
    caller = req.caller.name
    args = _strip_repo(req.args)
    if len(args) != 1:
        raise BadRequest("denied: tests wait takes exactly one run id")
    timeout = _wait_timeout(req.options)
    reserve = min(_WAIT_RESERVE, timeout // 3)
    # The sweep may spend what the poll loop does not need, so the whole request stays under
    # the requested timeout (design §4.4).
    testruns.sweep(caller=caller, announce=True,
                   budget=max(0.0, min(_WAIT_SWEEP_MAX, timeout - reserve)))
    run = _find_run(req, args[0])
    deadline = request_started + timeout - reserve
    warned = False
    while True:
        # A finalize eats into the wait's time; when the log does not fit what is left, the
        # derived state and the raw exit are reported and a later call finalizes (design §4.4).
        current = _settle(run, caller, started=request_started, budget=timeout - reserve)
        if current.warning and not warned:
            _warn(current.warning)
            warned = True
        if current.name in ENDED_STATES:
            print("\n".join(_status_lines(run, current)))
            _print_wait_log(req, run)
            if current.name != testruns.STATE_FINISHED:
                return _EXIT_WAIT_OTHER_END
            final = testruns.read_final(run) or {}
            exit_ = final.get("exit")
            if exit_ is None:
                exit_ = _raw_exit(run)
            if exit_ is None:
                # Another process's finalize may have removed `out/` after our own settle; its
                # `final.json` is the record, so do not report the run as `86` then (design §5.5).
                exit_ = (testruns.read_final(run) or {}).get("exit")
            return exit_ if isinstance(exit_, int) and 0 <= exit_ <= 5 else _EXIT_WAIT_OTHER_END
        if time.monotonic() >= deadline:
            print("\n".join(_status_lines(run, current)))
            elapsed = int(time.monotonic() - request_started)
            _warn(f"[cld-broker] still running after {elapsed}s (asked for {timeout}s) -- "
                  "run wait again")
            return _EXIT_WAIT_TIMEOUT
        time.sleep(min(_WAIT_POLL, max(0.0, deadline - time.monotonic())))


def _report_state_warning(current: testruns.State) -> None:
    """An unknown probe never concludes; the action says so once, never per `wait` poll (§5.4)."""
    if current.warning:
        _warn(current.warning)


def _wait_timeout(options: dict[str, list[str]]) -> int:
    value = _one(options, "timeout")
    if value is None:
        return _WAIT_DEFAULT
    timeout = _positive(value, "--timeout")
    if timeout > _WAIT_MAX:
        raise BadRequest(f"denied: --timeout is at most {_WAIT_MAX} seconds")
    return timeout


def _print_wait_log(req: Request, run: testruns.Run) -> None:
    print(f"--- last {_WAIT_TAIL_LINES} log lines ---")
    lines, live = _log_lines(req, run)
    _print_tail(req, lines, _WAIT_TAIL_LINES, live, _WAIT_PAGE)


def tests_cancel(req: Request) -> int:
    """`cancel ID`: SIGINT the run body, then `docker rm -f` after the grace (design §5.7)."""
    caller = req.caller.name
    testruns.sweep(caller=caller, announce=True)
    args = _strip_repo(req.args)
    if len(args) != 1:
        raise BadRequest("denied: tests cancel takes exactly one run id")
    run = _find_run(req, args[0])
    current = testruns.state(run)
    if current.warning:
        # An unknown probe falls back to a state that is not a conclusion: never act on it.
        raise Denied(f"denied: cannot tell the state of run {run.id}: {current.warning}")
    if current.name not in LIVE_STATES:
        raise Denied(f"denied: run {run.id} is not running (state: {current.name})")
    existing_cancel = testruns.read_cancel(run)
    cancelled_before = existing_cancel is not None
    # Keep an earlier request's `requested_at`, `reason` and `retried` flag: only a first cancel
    # writes a fresh record (design §5.7).
    testruns.write_cancel(run, existing_cancel if existing_cancel is not None
                          else {"requested_at": int(time.time()), "reason": "user"})
    # Re-derive: the start may have launched the container while we wrote cancel.json.
    current = testruns.state(run)
    if not cancelled_before and _ended_naturally(run):
        # The run ended on its own before this cancel took effect; its natural end wins.
        _delete_cancel(run)
        current = testruns.finalize(run, caller=caller)
        print("\n".join(_status_lines(run, current)))
        return 0
    if current.warning:
        print("cancel requested")
        print("\n".join(_status_lines(run, current)))
        return 0
    if current.name == testruns.STATE_STARTING:
        # The start checks cancel.json before its last step; it finalizes the run.
        print("cancel requested")
        print("\n".join(_status_lines(run, current)))
        return 0
    if current.name not in LIVE_STATES:
        current = testruns.finalize(run, state_=current, caller=caller)
        print("\n".join(_status_lines(run, current)))
        return 0
    if not _stop_and_wait(run):
        # The sweep's stale-cancel backstop finishes a cancel whose stop did not take (§5.7).
        print(f"cancel pending: {run.container} still runs -- the sweep will stop it")
        print("\n".join(_status_lines(run, current)))
        return 0
    current = testruns.finalize(run, caller=caller)
    print("\n".join(_status_lines(run, current)))
    return 0


def _ended_naturally(run: testruns.Run) -> bool:
    """The container is gone and the body left an `exit`: it ended before the cancel reached it."""
    return (testruns.probe_container(run.container).status == testruns.PROBE_GONE
            and _raw_exit(run) is not None)


def _delete_cancel(run: testruns.Run) -> None:
    try:
        run.cancel_path.unlink()
    except OSError:
        pass


def _stop_and_wait(run: testruns.Run) -> bool:
    """Stop a running run (design §5.7): SIGINT the body, `docker rm -f` at once when there is no
    pid to signal (user decision 19), and again after the grace if it still runs. Returns False
    when the container still runs, so a run that did not stop is never recorded as cancelled."""
    if not testruns.request_stop(run):
        host.rm_container(run.container)
    if not _wait_gone(run):
        if not host.rm_container(run.container) and (
                testruns.probe_container(run.container).status != testruns.PROBE_GONE):
            return False
    return True


def _wait_gone(run: testruns.Run) -> bool:
    limit = time.monotonic() + testruns.cancel_grace() + 5
    while time.monotonic() < limit:
        if testruns.probe_container(run.container).status == testruns.PROBE_GONE:
            return True
        time.sleep(1)
    return False


def tests_sweep(req: Request) -> int:
    """The host-only `sweep`: the same lazy sweep with one line per reaped item (design §5.9)."""
    testruns.sweep(announce=True, budget=None, caller=None)
    return 0


_RUN_TESTS = Action("run-tests", {
    "": Op(run=run_tests, kinds=ALL_KINDS, repo="mounted", revision="required", secrets="read"),
})

_TESTS = Action("tests", {
    "status": Op(run=tests_status, kinds=ALL_KINDS, repo="optional"),
    "log": Op(run=tests_log, kinds=ALL_KINDS, repo="optional",
              options=OptionSpec(values={"--tail": "tail", "--from": "from", "--repo": "repo"})),
    "wait": Op(run=tests_wait, kinds=ALL_KINDS, repo="optional",
              options=OptionSpec(values={"--timeout": "timeout", "--repo": "repo"})),
    "cancel": Op(run=tests_cancel, kinds=ALL_KINDS, repo="optional"),
    "sweep": Op(run=tests_sweep, kinds=HOST_ONLY),
})

ACTION = (_RUN_TESTS, _TESTS)
