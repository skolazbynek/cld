"""The background test-run store: ids, host layout, locks, meta, the run's `.env` copy, the
active-run limit, untrusted reads of the runner-writable `out/`, the container probe, the state
derived from `out/events` and `out/exit`, and finalize, sweep and retention
(docs/design-broker-test-jobs.md §5).

A run lives at ``<TESTS_RUNS_ROOT>/<session>/<id>/``. The broker owns that directory; only its
``out/`` child is mounted into the runner, so everything read from ``out/`` is untrusted and goes
through :func:`read_out`, which never follows a link. Finalize never reads repo settings: the
``.env`` it masks with is the run's own copy and the ``meta.json`` ``env_file`` path.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, NamedTuple, TextIO

from . import host
from .contract import Denied, HostError
from .output import Masker
from .secrets import SecretsRefused, _mailbox_root, csv_unsafe, read_repo_file

# An id as the actions print and look it up (design §4.1): UTC YYMMDD-HHMMSS plus 4 random hex.
RUN_ID_RE = re.compile(r"[0-9]{6}-[0-9]{6}-[0-9a-f]{4}")
# What a session may be called: caller names (`t.x`, `a.t1.fix`, `a._host.x`), never a path.
_SESSION_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")

# The states of design §5.4. LIVE_STATES count against TESTS_MAX_ACTIVE; ENDED_STATES come from
# finalize or are derived here.
STATE_STARTING = "starting"
STATE_RUNNING = "running"
STATE_CANCELLING = "cancelling"
STATE_TIMED_OUT = "timed_out"
STATE_CANCELLED = "cancelled"
STATE_LOG_LIMIT = "log_limit"
STATE_LOST = "lost"
STATE_SETUP_FAILED = "setup_failed"
STATE_FINISHED = "finished"
STATE_CRASHED = "crashed"

LIVE_STATES = frozenset({STATE_STARTING, STATE_RUNNING, STATE_CANCELLING})
ENDED_STATES = frozenset({STATE_TIMED_OUT, STATE_CANCELLED, STATE_LOG_LIMIT, STATE_LOST,
                          STATE_SETUP_FAILED, STATE_FINISHED, STATE_CRASHED})

# The container probe (design §5.4).
PROBE_RUNNING = "running"
PROBE_GONE = "gone"
PROBE_UNKNOWN = "unknown"
# Only these mean the container is gone; any other inspect failure is "unknown" and must never
# make the broker finalize, cancel or orphan-reap a run. Lower case: docker's case varies by host.
_GONE_MARKERS = ("no such object", "no such container")

# `out/` files the broker reads whole: exit, events and lastfailed. `out/log` is streamed instead.
OUT_MAX_BYTES = 1 << 20
_ENV_MAX_BYTES = 1 << 20
# Finalize keeps at most this much of a raw log line; the rest of such a line is dropped (§5.8).
_RAW_LINE_MAX = 1 << 20
_LOG_READ_CHUNK = 64 * 1024

# Finalize (design §5.5).
_LITERAL_MIN = 8
_LASTFAILED_REL = "pytest-cache/v/cache/lastfailed"
_SUMMARY_TAIL_BYTES = 16 * 1024
_SUMMARY_MAX_LINE = 512
# One anchored match per line, no nested optional group: linear time on a hostile line.
_SUMMARY_RE = re.compile(
    r"(?:no tests ran|\d+ [a-z]+(?:, \d+ [a-z]+)*) in \d+(?:\.\d+)?s(?: \(\S+\))?")
_DAYS_SECONDS = 24 * 3600

# Sweep (design §5.9, §4.4).
_SWEEP_LOCK = ".sweep.lock"
_SWEEP_BUDGET = 20.0
# A request's sweep leaves a finalize of a raw log this big for the next request when the budget
# left cannot cover it (design §5.9). Measured: about 3.6 MiB/s for pytest-shaped logs and about
# 0.39 MiB/s for a hostile one-byte-per-line log; masking runs several regexes per line, so the
# conservative floor is used. A 20 s request budget therefore covers only about 5 MiB.
_FINALIZE_BYTES_PER_SEC = 256 * 1024
# The default `TESTS_LOG_MAX_BYTES` (design §5.11), used when finalize meets a bad setting.
_LOG_MAX_DEFAULT = 32 << 20
# The broker must know an existing session even when it is stopped: a stopped session keeps its
# runs and only a removed one orphans them (design §5.9 step 3).
_RT_ID_LABEL = "org.cld.rt-id"
_RT_SESSION_LABEL = "org.cld.rt-session"
# Every runner carries a label with a short hash of its runs root, so the stray sweep of one
# broker never removes another broker's containers (design §5.2, §5.9 step 5).
RUNS_ROOT_LABEL = "org.cld.rt-runs-root"
# The sweep retries the SIGINT of a `cancelling` run only after this long (design §5.7, §5.9).
_STOP_RETRY_SECONDS = 5
# A `.new-<id>` staging dir older than this was left by a start that died (design §5.3).
_STAGING_MAX_AGE = 5 * 60


class Probe(NamedTuple):
    """Result of a container probe. *detail* is the first stderr line when the status is unknown."""

    status: str
    detail: str = ""


@dataclass(frozen=True)
class State:
    """A run as the broker sees it now: its state, the runner phase while it runs, and a warning
    when the probe was unknown (then the state is a fallback, not a conclusion)."""

    name: str
    phase: str = ""
    warning: str = ""


@dataclass(frozen=True)
class Run:
    """One run's identity. Its directory is derived from *root*, *session* and *id*."""

    session: str
    id: str
    root: Path

    @property
    def directory(self) -> Path:
        return self.root / self.session / self.id

    @property
    def out(self) -> Path:
        return self.directory / "out"

    @property
    def lock_path(self) -> Path:
        return self.directory / ".lock"

    @property
    def meta_path(self) -> Path:
        return self.directory / "meta.json"

    @property
    def env_path(self) -> Path:
        return self.directory / "env"

    @property
    def cancel_path(self) -> Path:
        return self.directory / "cancel.json"

    @property
    def reason_path(self) -> Path:
        return self.directory / "reason"

    @property
    def final_path(self) -> Path:
        return self.directory / "final.json"

    @property
    def log_path(self) -> Path:
        return self.directory / "log"

    @property
    def lastfailed_path(self) -> Path:
        return self.directory / "lastfailed"

    @property
    def container(self) -> str:
        return container_name(self.session, self.id)


def container_name(session: str, run_id: str) -> str:
    return f"cld_rt_{session}_{run_id}"


def new_run_id() -> str:
    """UTC YYMMDD-HHMMSS plus 4 random hex; a clash is handled by creating the dir exclusively."""
    return f"{time.strftime('%y%m%d-%H%M%S', time.gmtime(int(time.time())))}-{os.urandom(2).hex()}"


def runs_root() -> Path:
    """``TESTS_RUNS_ROOT``, created 0700 and checked like the secrets stage dir (design §5.1):
    the broker user's own private directory, outside the mailbox root, the venv cache,
    ``~/.claude`` and every registry repo. A comma or quote is refused because `out/` and `env`
    go into a ``--mount`` value."""
    path = os.path.expanduser(host.setting("TESTS_RUNS_ROOT"))
    if csv_unsafe(path):
        raise HostError("the test runs root path contains a comma or a quote")
    try:
        if parent := os.path.dirname(path):
            os.makedirs(parent, exist_ok=True)
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as e:
        raise HostError(f"cannot create the test runs root {path}: {e.strerror}") from None
    try:
        info = os.lstat(path)
    except OSError as e:
        raise HostError(f"cannot use the test runs root {path}: {e.strerror}") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise HostError("the test runs root is not a private directory of the broker user")
    real = Path(path).resolve()
    forbidden = (_mailbox_root(), host.CONF.get("VENV_CACHE_ROOT", "~/.cld/cache"), "~/.claude",
                 *host.host_registry().values())
    if any(root and _overlaps(real, Path(os.path.expanduser(root)).resolve())
           for root in forbidden):
        raise HostError("the test runs root is inside or contains a directory the containers write")
    return real


def _overlaps(first: Path, second: Path) -> bool:
    """True when one path is the other or holds it, either way round: a runs root that contains
    the mailbox root would let the sweep walk into it."""
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def runs_root_label(root: Path | None = None) -> str:
    """The ``org.cld.rt-runs-root`` value: the first 12 hex of sha256 of the runs root's real
    path. The action puts it on every runner and the stray sweep matches it, so it never reaps
    another broker's runs."""
    root = (root or runs_root()).resolve()
    return hashlib.sha256(os.fsencode(str(root))).hexdigest()[:12]


def _session_dir(root: Path, session: str) -> Path:
    if not _SESSION_RE.fullmatch(session) or ".." in session:
        raise Denied(f"denied: '{session}' is not a valid broker session name")
    return root / session


def runs(session: str, root: Path | None = None) -> list[Run]:
    """The session's runs, oldest first. A missing session dir is no runs, not an error."""
    root = root or runs_root()
    folder = _session_dir(root, session)
    try:
        with os.scandir(folder) as entries:
            found = [entry.name for entry in entries
                     if RUN_ID_RE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    return [Run(session, name, root) for name in sorted(found)]


def max_active() -> int:
    return _int_setting("TESTS_MAX_ACTIVE", minimum=1)


def keep_days() -> int:
    """``TESTS_KEEP_DAYS``: retention of a finalized run, in days (design §5.9 step 4)."""
    return _int_setting("TESTS_KEEP_DAYS", minimum=1)


def log_max_bytes() -> int:
    """``TESTS_LOG_MAX_BYTES``: how many raw log bytes finalize keeps and masks (design §5.8).
    Strict: a bad value is a `HostError`, so a start refuses before a run dir exists (§5.11)."""
    return _int_setting("TESTS_LOG_MAX_BYTES", minimum=1)


def log_max_bytes_lenient(report: Callable[[str], None] | None = None) -> int:
    """The same setting, but never failing: finalize must not fail on a bad config, or the raw
    log and the run's `.env` would stay behind for good. A bad value is one warning and the
    default cap (design §5.5, §5.8)."""
    try:
        return log_max_bytes()
    except HostError as e:
        (report or _warn)(f"[cld-broker] {e}; using {_LOG_MAX_DEFAULT} bytes")
        return _LOG_MAX_DEFAULT


def cancel_grace() -> int:
    """``TESTS_CANCEL_GRACE``: seconds from SIGINT to SIGKILL, and the overdue backstop's unit."""
    return _int_setting("TESTS_CANCEL_GRACE", minimum=1)


def _int_setting(key: str, *, minimum: int) -> int:
    """A broker-wide integer from broker.conf; the defaults live in host._DEFAULTS (§5.11)."""
    raw = host.setting(key).strip()
    try:
        value = int(raw)
    except ValueError:
        raise HostError(f"broker setting {key} is not an integer: {raw!r}") from None
    if value < minimum:
        raise HostError(f"broker setting {key} must be at least {minimum}: {value}")
    return value


# ---- locks -------------------------------------------------------------------------------------

@contextmanager
def session_lock(session: str, root: Path | None = None) -> Iterator[None]:
    """Exclusive lock on the session dir, so two starts cannot both pass the active limit. It
    creates the session dir 0700; session dirs are never removed, because unlinking a `.lock`
    that a parallel start waits on would let both pass the limit."""
    root = root or runs_root()
    folder = _session_dir(root, session)
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    os.chmod(folder, 0o700)
    with open(folder / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def run_lock(run: Run, *, blocking: bool = False) -> Iterator[bool]:
    """Lock the run's `.lock`. Yields True when the lock is held, False when *blocking* is false
    and another process holds it (start blocks; finalize and sweep use it non-blocking)."""
    try:
        lock = open(run.lock_path, "a")
    except OSError:
        yield False
        return
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        lock.close()


def _run_lock_busy(run: Run) -> bool:
    """True when a process holds the run lock; used by the state derivation, so it never waits."""
    try:
        fd = os.open(run.lock_path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ---- start bookkeeping -------------------------------------------------------------------------

@contextmanager
def start_run(session: str, meta: Mapping[str, object], *,
              env_data: bytes | None = None) -> Iterator[Run]:
    """Create a run's directory, `meta.json` and its `.env` copy under the active limit, holding
    the run lock until the caller leaves the block (design §5.3 steps 2-3). The caller runs
    ``docker run`` inside the block and calls :func:`mark_launched` on success.

    The directory is built under a name `runs()` ignores and renamed into place only after its
    `.lock` is held and `meta.json` exists, so no sweep can see an unlocked run (design §5.9)."""
    root = runs_root()
    with session_lock(session, root):
        active = active_runs(session, root)
        if (limit := max_active()) <= len(active):
            names = ", ".join(run.id for run in active)
            raise Denied(f"denied: {session} already has {len(active)} active test runs ({names}) -- "
                         "wait for one to finish or cancel it")
        run, lock = _stage_locked_run(session, root, meta)
    try:
        if env_data is not None:
            write_env(run, env_data)
        yield run
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _stage_locked_run(session: str, root: Path, meta: Mapping[str, object]) -> tuple[Run, TextIO]:
    """Build the run under a hidden name and rename it into place with its `.lock` held and
    `meta.json` written, so no sweep can see an unlocked run (design §5.9). The target is checked
    first and a taken id retried with a fresh one: a plain `rename` would silently replace an
    empty target dir and fail on a full one."""
    while True:
        run, staged = _create_run(session, root)
        try:
            lock = open(staged.lock_path, "a")
            fcntl.flock(lock, fcntl.LOCK_EX)
        except BaseException:
            _remove_tree(staged.directory)
            raise
        try:
            write_meta(staged, _meta_record(run, meta))
            if not os.path.lexists(run.directory):
                os.rename(staged.directory, run.directory)
                return run, lock
        except BaseException:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            _remove_tree(staged.directory)
            raise
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        _remove_tree(staged.directory)


def _create_run(session: str, root: Path) -> tuple[Run, Run]:
    """Return ``(run, staged)``: the run's final identity and the hidden directory holding it
    until :func:`start_run` holds its lock and has written `meta.json`. A failure while building
    the staging dir removes it, so a start that dies leaves no `.new-<id>` behind."""
    folder = _session_dir(root, session)
    while True:
        run = Run(session, new_run_id(), root)
        staged = Run(session, f".new-{run.id}", root)
        try:
            os.mkdir(staged.directory, 0o700)
        except FileExistsError:
            continue
        break
    try:
        os.chmod(staged.directory, 0o700)
        os.mkdir(staged.out, 0o700)
        os.chmod(staged.out, 0o700)
    except BaseException:
        _remove_tree(staged.directory)
        raise
    return run, staged


def _meta_record(run: Run, meta: Mapping[str, object]) -> dict[str, object]:
    record = dict(meta)
    record.update({"v": 1, "id": run.id, "session": run.session, "launched": False,
                   "container": record.get("container", run.container)})
    record.setdefault("started", int(time.time()))
    if isinstance(record.get("max_runtime"), int) and "deadline" not in record:
        record["deadline"] = record["started"] + record["max_runtime"]
    return record


def active_runs(session: str, root: Path | None = None) -> list[Run]:
    """The session's runs in a live state, oldest first: what TESTS_MAX_ACTIVE counts."""
    return [run for run in runs(session, root) if state(run).name in LIVE_STATES]


# ---- broker-owned files ------------------------------------------------------------------------

def read_meta(run: Run) -> dict | None:
    return _read_json(run.meta_path)


def write_meta(run: Run, meta: Mapping[str, object]) -> None:
    _write_json(run.meta_path, meta)


def mark_launched(run: Run) -> None:
    """Record that ``docker run`` returned 0, so a gone container is a lost run, not a starting one."""
    meta = read_meta(run)
    if meta is None:
        raise HostError(f"run {run.id}: meta.json is missing")
    meta["launched"] = True
    write_meta(run, meta)


def read_final(run: Run) -> dict | None:
    return _read_json(run.final_path)


def write_final(run: Run, final: Mapping[str, object]) -> None:
    _write_json(run.final_path, final)


def read_cancel(run: Run) -> dict | None:
    return _read_json(run.cancel_path)


def write_cancel(run: Run, cancel: Mapping[str, object]) -> None:
    _write_json(run.cancel_path, cancel)


def write_reason(run: Run, reason: str) -> None:
    """The start's failure note, written while it still holds the run lock: a sweep that finalizes
    the run before the start's own blocking finalize keeps docker's reason (design §5.3, §5.5)."""
    fd = os.open(run.reason_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", errors="surrogateescape") as file:
        file.write(reason)


def read_reason(run: Run) -> str:
    try:
        return run.reason_path.read_text(errors="surrogateescape")
    except OSError:
        return ""


def write_env(run: Run, data: bytes) -> None:
    """The run's own `.env` copy, 0600 and never through a link; it lives from start to finalize."""
    fd = os.open(run.env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    except BaseException:
        run.env_path.unlink(missing_ok=True)
        raise


def read_env(run: Run) -> bytes | None:
    """The run's `.env` copy for finalize's masker; None when absent or unreadable."""
    try:
        fd = os.open(run.env_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as file:
            return file.read(_ENV_MAX_BYTES)
    except OSError:
        return None


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(errors="surrogateescape"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: Mapping[str, object]) -> None:
    """Atomic replace through a unique temp file in the same directory: two writers of the same
    file (cancel.json, say) must not truncate each other's `*.tmp`."""
    fd, tmp = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(dict(data), file)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---- untrusted `out/` reads --------------------------------------------------------------------

def read_out(run: Run, name: str, max_bytes: int = OUT_MAX_BYTES) -> bytes | None:
    """Bytes of a regular file *name* in the runner-writable `out/`. A missing, symlinked,
    directory, FIFO or unreadable file, or one over *max_bytes*, is absent (None). No path is
    built from file content, and the open never follows a link nor blocks on a FIFO; `out/`
    itself must be a real directory, never a link."""
    try:
        if not stat.S_ISDIR(os.lstat(run.out).st_mode):
            return None
    except OSError:
        return None
    try:
        return read_repo_file(str(run.out), name, max_bytes)
    except (SecretsRefused, OSError):
        return None


def _event_tokens(run: Run) -> list[str]:
    data = read_out(run, "events")
    return data.decode(errors="surrogateescape").split() if data else []


def _exit_code(run: Run) -> int | None:
    data = read_out(run, "exit")
    if not data:
        return None
    try:
        return int(data.decode("ascii", "strict").strip())
    except ValueError:
        return None


# ---- probe and state ---------------------------------------------------------------------------

def probe_container(container: str) -> Probe:
    """Ask docker whether *container* runs. Only "No such object"/"No such container" (or a clean
    `false`) means gone; any other failure is unknown, because `host.out` hides which error it was."""
    result = host.capture(["docker", "inspect", "-f", "{{.State.Running}}", container],
                          stderr=subprocess.PIPE)
    if result.returncode == 0:
        return Probe(PROBE_RUNNING if host.text(result) == "true" else PROBE_GONE)
    stderr = os.fsdecode(result.stderr or b"")
    if any(marker in stderr.lower() for marker in _GONE_MARKERS):
        return Probe(PROBE_GONE)
    detail = host.first_line(stderr.strip()) or f"docker inspect exited with status {result.returncode}"
    return Probe(PROBE_UNKNOWN, detail)


def state(run: Run, *, lock_held: bool = False) -> State:
    """The run's state (design §5.4): `final.json` first, else the container probe, then
    `meta.json`, `out/events`, `out/exit` and `cancel.json`. The probe comes before the files: a
    container that exits while they are read cannot leave a stale state behind. An unknown probe
    never concludes: a launched run reports `running`, an unlaunched one `starting`, with one
    warning, so callers never finalize, cancel or orphan-reap on it.

    *lock_held* is set by :func:`finalize` while it owns the run lock: a dead unlaunched run then
    cannot be `starting`, because holding the lock rules out a start in progress."""
    final = read_final(run)
    if final and isinstance(final.get("state"), str) and final["state"]:
        return State(final["state"])
    probe = probe_container(run.container)
    meta = read_meta(run) or {}
    launched = bool(meta.get("launched"))
    tokens = _event_tokens(run)
    exit_code = _exit_code(run)
    cancel = read_cancel(run)
    marks = set(tokens)
    if probe.status == PROBE_UNKNOWN:
        # Returned, never printed here: a caller that spins (a wait) prints it once, and the
        # sweep routes another session's warning off the caller's stderr (design §5.4, §5.9).
        warning = f"[cld-broker] docker inspect failed: {probe.detail}"
        return State(STATE_RUNNING, _phase(tokens), warning) if launched else State(
            STATE_STARTING, "", warning)
    if probe.status == PROBE_RUNNING:
        return State(STATE_CANCELLING) if cancel is not None else State(
            STATE_RUNNING, _phase(tokens))
    # A gone unlaunched run whose start still holds the lock is `starting`; without the lock the
    # rows below decide (design §5.4), so a death after `cancel.json` is `cancelled`, not `lost`.
    # The holder may also be a finalize that wrote `final.json` after the first read here, so
    # re-read it rather than report `starting` for a run that already ended (design §5.4).
    if not launched and not lock_held and _run_lock_busy(run):
        return _final_or(run, STATE_STARTING)
    # A user or orphan cancel wins over the deadline: the sweep never overwrites `cancel.json`
    # with `overdue` then, so the run stays `cancelled` (design §5.4, user decision 25).
    cancel_reason = (cancel or {}).get("reason")
    if cancel is not None and cancel_reason in ("user", "orphan"):
        return _final_or(run, STATE_CANCELLED)
    if "deadline" in marks or cancel_reason == "overdue":
        return _final_or(run, STATE_TIMED_OUT)
    if cancel is not None:
        return _final_or(run, STATE_CANCELLED)
    if "log_limit" in marks:
        return _final_or(run, STATE_LOG_LIMIT)
    if exit_code is None:
        return _final_or(run, STATE_LOST)
    if "pytest" not in marks:
        return _final_or(run, STATE_SETUP_FAILED)
    return _final_or(run, STATE_FINISHED if 0 <= exit_code <= 5 else STATE_CRASHED)


def _final_or(run: Run, name: str) -> State:
    """The ended state derived from `out/`, unless a finalize that ran since the first
    `final.json` read wrote the record and removed `out/`: then that state wins, because the
    missing files are only the finalize's cleanup, not the absence of an end (design §5.4)."""
    final = read_final(run)
    if final and isinstance(final.get("state"), str) and final["state"]:
        return State(final["state"])
    return State(name)


def _phase(tokens: list[str]) -> str:
    """The runner phase: the last of checkout, install, pytest the runner appended to `events`."""
    return next((token for token in reversed(tokens) if token in ("checkout", "install", "pytest")), "")


def session_gone(session: str) -> bool | None:
    """True when the session container was removed, False when it exists (running or stopped),
    None when the probe was unknown. Only a removed session orphans its runs; a stopped session
    keeps them, so a clean `false` must not count as gone here (design §5.9 step 3)."""
    result = host.capture(["docker", "inspect", "-f", "{{.State.Running}}", session],
                          stderr=subprocess.PIPE)
    if result.returncode == 0:
        return False
    stderr = os.fsdecode(result.stderr or b"")
    return True if any(marker in stderr.lower() for marker in _GONE_MARKERS) else None


def _warn(message: str) -> None:
    """Best effort stderr: a gone client must not turn a finished finalize into an error."""
    try:
        print(message, file=sys.stderr)
    except (BrokenPipeError, OSError):
        pass


def _say(message: str) -> None:
    """Best effort stderr: an announce line must never join the calling op's stdout, and a gone
    client must not turn it into an error."""
    try:
        print(message, file=sys.stderr)
    except (BrokenPipeError, OSError):
        pass


def _log_notice(message: str) -> None:
    """Write a message about another session's run to the broker request log (design §5.9); it
    names that run's id and host paths, which must not reach the caller's stderr."""
    from . import core  # local: core reaches this module through the actions registry
    core.log_notice(message)


def _reporter(session: str, caller: str | None) -> Callable[[str], None]:
    """The message sink for a run (or a session): stderr for the caller's own, the request log
    for another session's. *caller* is the calling session's name; None means the host route
    (`tests sweep`), which has no session boundary, so every message prints on the operator's
    stderr (design §5.9)."""
    if caller is not None and session != caller:
        return _log_notice
    return _say


# ---- finalize ----------------------------------------------------------------------------------

def finalize(run: Run, *, state_: State | None = None, reason: str = "",
             caller: str | None = None, blocking: bool = False) -> State:
    """Finalize an ended run into `final.json` (design §5.5): mask the raw log line for line,
    keep `lastfailed`, write `final.json`, delete the raw log and the run's `.env`, and remove
    `out/`. Runs under the run lock taken non-blocking; a busy lock means a start or another
    finalize owns the run, so nothing is done and the computed state is returned. *blocking*
    waits for the lock instead: a start whose `docker run` failed uses it, because a reader's
    momentary state probe must not drop docker's reason.

    *state_* is the state the caller already derived; it is only a guard, because the state is
    recomputed under the lock. Holding the lock rules out a start in progress, so a run that is
    live by then is left alone and its recomputed state is returned. *caller* is the calling
    session: its own run's messages print on stderr, another session's go to the request log.
    The caller must not hold the run lock itself: `start` leaves :func:`start_run` first. Never
    reads repo settings: a broken `.cld/config.toml` cannot block it."""
    current = state_ if state_ is not None else state(run)
    if current.name not in ENDED_STATES:
        return current
    report = _reporter(run.session, caller)
    with run_lock(run, blocking=blocking) as held:
        if not held:
            return current
        fresh = state(run, lock_held=True)
        if fresh.name in LIVE_STATES:
            return fresh
        # `lost` is only the absence of proof; an ended state the caller derived from something
        # other than `out/` (a failed `docker run`, say) is more informative than that.
        if fresh.name == STATE_LOST and current.name != STATE_LOST:
            fresh = current
        return _finalize_locked(run, fresh, reason, report)


def finalize_if_fits(run: Run, *, state_: State | None = None, reason: str = "",
                     caller: str | None = None, started: float | None = None,
                     budget: float | None = None) -> State | None:
    """Finalize unless the request's remaining *budget* cannot cover the run's raw log, in which
    case it returns None and the run stays raw for a later request (design §5.9, user decision
    33). Every lazy finalize goes through here; *started* is when the request began spending its
    budget. No budget (the host sweep) always finalizes. A skipped finalize still leaves any
    container removal the caller did before it in place."""
    if budget is not None and not _finalize_fits(
            run, started if started is not None else time.monotonic(), budget):
        return None
    return finalize(run, state_=state_, reason=reason, caller=caller)


def _finalize_locked(run: Run, current: State, reason: str,
                     report: Callable[[str], None]) -> State:
    final = read_final(run)
    if final and isinstance(final.get("state"), str) and final["state"]:
        # A finalize that died after `final.json` (deleting the env copy, say) left the rest
        # behind; finishing the cleanup here is safe under the run lock (design §5.5).
        _cleanup_finalized(run, report)
        return State(final["state"])
    meta = read_meta(run) or {}
    if current.name == STATE_LOST or not meta.get("launched"):
        # A start that died inside `docker run` can leave a `created` container that `--rm` never
        # removes; a gone container answers "no such container", which this ignores (design §5.3
        # step 6, §5.9 step 5). A finalized run never reaches this: no docker call per request.
        host.rm_container(run.container)
    cap = log_max_bytes_lenient(report)
    masker, literals = _finalize_masker(run, meta, report)
    log_bytes, log_lines, passed_cap, cut_lines = _mask_log(run, masker, cap, literals, report)
    _keep_lastfailed(run)
    exit_code = _exit_code(run)
    # Order matters for a live reader (design §6.3): the masked log is already in place, then
    # `final.json`, and only then the raw log, the env copy and `out/` go. A reader between the
    # steps sees either the raw log or `final.json` with the masked log, never an empty page.
    final_record = {
        "state": current.name,
        "exit": exit_code,
        "ended": int(time.time()),
        "summary": _summary(run.log_path) if run.log_path.exists() else "",
        "reason": masker.mask_text(_reason(run, current, reason)),
        "log_bytes": log_bytes,
        "log_lines": log_lines,
        "log_truncated": _log_truncated(run, passed_cap, cap),
        "cut_lines": cut_lines,
    }
    write_final(run, final_record)
    _cleanup_finalized(run, report)
    return current


def _cleanup_finalized(run: Run, report: Callable[[str], None]) -> None:
    """The steps after `final.json` (design §5.5): the raw log, the run's `.env` copy and `out/`.
    A finalize that finds `final.json` already there repeats them for a crash in between."""
    _delete_in_dir(run.out, "log", report)
    _delete(run.env_path, report)
    if warning := _remove_tree(run.out):
        report(f"[cld-broker] finalize {run.id}: {warning}")


def _log_truncated(run: Run, passed_cap: bool, cap: int) -> bool:
    """Whether the run hit the log cap (design §5.8). `head -c` stops at exactly *cap* and appends
    the `log_limit` event, so the raw log is never longer than the cap: the event and a raw size
    at the cap are the real signals, *passed_cap* the rare over-cap one."""
    if passed_cap or "log_limit" in _event_tokens(run):
        return True
    try:
        return os.lstat(run.out / "log").st_size >= cap
    except OSError:
        return False


def _finalize_masker(run: Run, meta: Mapping[str, object],
                     report: Callable[[str], None] = _warn) -> tuple[Masker, list[bytes]]:
    """The fixed patterns plus every value of 8+ characters from the run's own `.env` copy and
    from the current `.env` at ``meta.json``'s ``env_file`` (design §5.5 step 1). The literals
    are returned as bytes too, so :func:`_mask_log` can refuse to cut through one."""
    masker = Masker()
    literals: list[str] = []
    for data in (read_env(run), _current_env(meta, report)):
        if data:
            values = host.parse_env_text(data.decode(errors="surrogateescape")).values()
            literals.extend(value for value in values if len(value) >= _LITERAL_MIN)
    masker.add_literals(literals)
    return masker, [literal.encode(errors="surrogateescape") for literal in literals]


def _current_env(meta: Mapping[str, object],
                 report: Callable[[str], None] = _warn) -> bytes | None:
    """The current `.env` the run was started with, read without following a link. Any failure
    is one warning and copy-only masking: finalize must not fail on it."""
    env_file = meta.get("env_file")
    repo = meta.get("repo")
    if not isinstance(env_file, str) or not env_file:
        return None
    if isinstance(repo, str) and repo and env_file.startswith(f"{repo}/"):
        root, rel = repo, env_file[len(repo) + 1:]
    else:
        root, rel = os.path.dirname(env_file), os.path.basename(env_file)
    try:
        return read_repo_file(root, rel, _ENV_MAX_BYTES)
    except (SecretsRefused, OSError) as e:
        report(f"[cld-broker] finalize {meta.get('id', '?')}: cannot read {env_file}: {e}")
        return None


def _open_dir(path: Path) -> tuple[int | None, str | None]:
    """An fd of the directory *path* itself, never through a link; a missing, symlinked or
    non-directory path is (None, None), any other failure (None, message)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
            return None, None
        return None, f"cannot open {path}: {e.strerror}"
    return fd, None


def _open_out(run: Run, name: str) -> BinaryIO | None:
    """A streaming binary file for the regular file *name* in `out/`, opened through a dir fd
    with O_NOFOLLOW and O_NONBLOCK. A link, dir, FIFO or unreadable file is absent; `out/` itself
    is opened without following a link either, so a planted `out` symlink is never entered."""
    dir_fd, _warning = _open_dir(run.out)
    if dir_fd is None:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    return os.fdopen(fd, "rb")


def _mask_log(run: Run, masker: Masker, cap: int, literals: Sequence[bytes] = (),
              report: Callable[[str], None] = _warn) -> tuple[int, int, bool, list[int]]:
    """Mask the first *cap* bytes of the raw log line for line into `<id>/log`, one masked line
    per raw line so paging by line number is the same before and after finalize. A raw line
    longer than `_RAW_LINE_MAX` is cut and the rest of it dropped. Returns (bytes, lines,
    passed_cap, cut_lines) of the masked log; *passed_cap* means the raw log was longer than
    *cap*, and *cut_lines* the cut line numbers, for `final.json`. Every cut line is listed: a
    cut consumes at least `_RAW_LINE_MAX` bytes of the cap, so the list is bounded by the cap.

    A cut never splits a literal from *literals*: the window is masked with up to the longest
    literal's lookahead past the cut, and a literal that reaches past it is dropped whole. A raw
    log that ends inside a literal gets that literal's tail dropped too, because masking cannot
    match a value it only partly sees (design §6.3).

    Reads bounded: at most *cap* bytes are kept, and no single read asks for more than
    `_RAW_LINE_MAX` plus one longest literal (or `_LOG_READ_CHUNK`), so a newline-free file
    never lands in memory whole."""
    raw = _open_out(run, "log")
    if raw is None:
        return 0, 0, False, []
    slack = max((len(literal) for literal in literals), default=0)
    tmp = run.directory / "log.tmp"
    written = lines = 0
    passed_cap = False
    cut_lines: list[int] = []
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    except OSError:
        raw.close()
        raise
    try:
        with os.fdopen(fd, "wb") as target, raw:
            remaining = cap
            while remaining > 0:
                take = min(_RAW_LINE_MAX, remaining)
                # One extra byte tells a line longer than *take* from the end of the file.
                line = raw.readline(take + 1 if take < remaining else take)
                if not line:
                    break
                remaining -= len(line)
                if line.endswith(b"\n"):
                    written += _write_masked(target, masker, line)
                    lines += 1
                    continue
                if len(line) == take + 1:
                    # A line over the line cap: keep its first *take* bytes and drop the rest.
                    number = lines + 1
                    cut_lines.append(number)
                    report(f"[cld-broker] line {number} cut at {take // (1 << 20)} MiB")
                    lookahead = raw.readline(slack) if slack else b""
                    remaining -= len(lookahead)
                    extra = line[take:] + lookahead
                    eof = len(lookahead) < slack and not extra.endswith(b"\n")
                    cut = _safe_cut(line[:take], extra, literals, eof=eof)
                    written += _write_masked(target, masker, line[:cut] + b"\n")
                    lines += 1
                    if extra.endswith(b"\n"):
                        continue
                    consumed, hit_cap = _discard_line(raw, remaining)
                    remaining -= consumed
                    passed_cap = passed_cap or hit_cap
                    continue
                # End of file, or the total cap, in the middle of a line.
                if len(line) == take and take == remaining and slack:
                    # Read past the total cap only to finish a literal at the cut (bounded by
                    # the longest literal); the bytes past the cap are never written.
                    lookahead = raw.readline(slack)
                    remaining -= len(lookahead)
                    eof = len(lookahead) < slack
                    passed_cap = passed_cap or bool(lookahead)
                else:
                    lookahead = b""
                    eof = True
                    if len(line) == take and raw.read(1):
                        passed_cap = True
                cut = _safe_cut(line, lookahead, literals, eof=eof)
                written += _write_masked(target, masker, line[:cut])
                lines += 1
                break
            if remaining <= 0 and not passed_cap and raw.read(1):
                passed_cap = True
        os.replace(tmp, run.log_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return written, lines, passed_cap, cut_lines


def _safe_cut(window: bytes, extra: bytes, literals: Sequence[bytes], *, eof: bool) -> int:
    """How much of *window* may be written when *extra* is what follows it and *eof* says the
    raw log ends at the end of *extra*. A literal that reaches past the cut is not emitted in
    part: when it is fully visible in *window*+*extra* the cut moves to its start, and at the end
    of the raw log a tail that is a literal's prefix of at least `_LITERAL_MIN` bytes is dropped
    too. Returns at most ``len(window)``."""
    combined = window + extra
    cut = len(window)
    crossing = _crossing_literal_start(window, combined, literals)
    if crossing is not None:
        cut = min(cut, crossing)
    if eof and not combined.endswith(b"\n"):
        truncated = _truncated_literal_start(combined, literals)
        if truncated is not None:
            cut = min(cut, truncated)
    return cut


def _crossing_literal_start(window: bytes, combined: bytes,
                            literals: Sequence[bytes]) -> int | None:
    """The leftmost start inside *window* of a literal of *combined* that ends past it. Only
    occurrences whose start is past ``len(window) - len(literal)`` can cross, so one `find`
    from there per literal is enough: the cost is not per byte of the window."""
    cut: int | None = None
    for literal in literals:
        start = max(0, len(window) - len(literal) + 1)
        p = combined.find(literal, start)
        if p != -1 and p < len(window):
            cut = p if cut is None else min(cut, p)
    return cut


def _truncated_literal_start(combined: bytes, literals: Sequence[bytes]) -> int | None:
    """The start of the longest tail of *combined* that is a proper prefix of a literal and at
    least `_LITERAL_MIN` bytes long: the raw log or the cap cut a value in the middle."""
    best_start: int | None = None
    for literal in literals:
        low, high = _LITERAL_MIN, min(len(literal) - 1, len(combined))
        longest = 0
        while low <= high:  # "combined ends with literal[:k]" is monotone in k
            middle = (low + high) // 2
            if combined.endswith(literal[:middle]):
                longest = middle
                low = middle + 1
            else:
                high = middle - 1
        if longest:
            start = len(combined) - longest
            best_start = start if best_start is None else min(best_start, start)
    return best_start


def _write_masked(target: BinaryIO, masker: Masker, line: bytes) -> int:
    masked = masker.mask_bytes(line)
    target.write(masked)
    return len(masked)


def _discard_line(raw: BinaryIO, remaining: int) -> tuple[int, bool]:
    """Drop bytes up to and including the next newline, reading at most *remaining*. Returns
    (bytes consumed, hit_cap); *hit_cap* means the newline was not reached before the cap."""
    consumed = 0
    while consumed < remaining:
        chunk = raw.readline(min(_LOG_READ_CHUNK, remaining - consumed))
        if not chunk:
            return consumed, False
        consumed += len(chunk)
        if chunk.endswith(b"\n"):
            return consumed, False
    return consumed, True


def _summary(log_path: Path) -> str:
    """The last line of the last 16 KiB of *log* that is at most 512 characters and, after
    stripping `=` and spaces, is a pytest summary line (design §5.5 step 4). One anchored match
    per line, so a hostile line costs linear time."""
    try:
        with open(log_path, "rb") as file:
            size = os.fstat(file.fileno()).st_size
            file.seek(max(0, size - _SUMMARY_TAIL_BYTES))
            tail = file.read()
    except OSError:
        return ""
    if size > _SUMMARY_TAIL_BYTES:
        _, separator, rest = tail.partition(b"\n")  # the first line is partial
        tail = rest if separator else b""
    summary = ""
    for line in tail.decode(errors="surrogateescape").split("\n"):
        stripped = line.strip("= ")
        if len(line) <= _SUMMARY_MAX_LINE and _SUMMARY_RE.fullmatch(stripped):
            summary = stripped
    return summary


def _reason(run: Run, current: State, passed: str) -> str:
    if passed:
        return passed
    if note := read_reason(run):
        return note
    cancel = read_cancel(run)
    if cancel and isinstance(cancel.get("reason"), str) and cancel["reason"]:
        return cancel["reason"]
    if current.name == STATE_TIMED_OUT:
        return "deadline"
    return "log_limit" if current.name == STATE_LOG_LIMIT else ""


def _keep_lastfailed(run: Run) -> None:
    """Copy `out/pytest-cache/v/cache/lastfailed` to `<id>/lastfailed` when it is a JSON object
    of at most 1 MiB, so a later `--lf` run can be seeded from it (design §5.5 step 3)."""
    data = read_out(run, _LASTFAILED_REL, OUT_MAX_BYTES)
    if data is None:
        return
    try:
        parsed = json.loads(data)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    fd = os.open(run.lastfailed_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)


def _delete(path: Path, report: Callable[[str], None] = _warn) -> None:
    if warning := _unlink(path, chmod_dir=path.parent):
        report(f"[cld-broker] finalize: {warning}")


def _delete_in_dir(directory: Path, name: str, report: Callable[[str], None] = _warn) -> None:
    """Unlink *name* inside *directory* through a dir fd; on EACCES chmod the directory 0700 and
    retry once. A missing file is fine; any other failure is one warning."""
    if warning := _unlink_in_dir(directory, name):
        report(f"[cld-broker] finalize: {warning}")


def _unlink(path: Path, *, chmod_dir: Path) -> str | None:
    for attempt in (0, 1):
        try:
            os.unlink(path)
            return None
        except FileNotFoundError:
            return None
        except OSError as e:
            if attempt:
                return f"cannot delete {path}: {e.strerror}"
            try:
                os.chmod(chmod_dir, 0o700)
            except OSError:
                return f"cannot delete {path}: {e.strerror}"
    return None


def _unlink_in_dir(directory: Path, name: str) -> str | None:
    dir_fd, warning = _open_dir(directory)
    if dir_fd is None:
        return warning
    try:
        for attempt in (0, 1):
            try:
                os.unlink(name, dir_fd=dir_fd)
                return None
            except FileNotFoundError:
                return None
            except OSError as e:
                if attempt:
                    return f"cannot delete {name}: {e.strerror}"
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    return f"cannot delete {name}: {e.strerror}"
        return None
    finally:
        os.close(dir_fd)


def _remove_tree(path: Path) -> str | None:
    """Remove *path* recursively without following a link; a directory that denies access is
    chmodded 0700 and retried once (test code runs as the broker uid and can `chmod 000` dirs).
    Returns the first remaining error, or None. Iterative, so 600 nested dirs do not raise
    `RecursionError` and abort a sweep. `shutil.rmtree` is not used because its error hook cannot
    retry a directory it failed to open."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"cannot stat {path}: {e.strerror}"
    if not stat.S_ISDIR(info.st_mode):
        return _unlink_tree(path)
    warning = None
    stack: list[tuple[Path, bool]] = [(path, False)]
    while stack:
        current, expanded = stack.pop()
        if expanded:
            warning = warning or _rmdir(current)
            continue
        try:
            entries = list(os.scandir(current))
        except FileNotFoundError:
            continue
        except OSError:
            try:
                os.chmod(current, 0o700)
                entries = list(os.scandir(current))
            except OSError as e:
                warning = warning or f"cannot list {current}: {e.strerror}"
                continue
        stack.append((current, True))
        for entry in entries:
            child = Path(entry.path)
            try:
                child_info = os.lstat(child)
            except FileNotFoundError:
                continue
            except OSError as e:
                warning = warning or f"cannot stat {child}: {e.strerror}"
                continue
            if stat.S_ISDIR(child_info.st_mode):
                stack.append((child, False))
            else:
                warning = warning or _unlink_tree(child)
    return warning


def _rmdir(path: Path) -> str | None:
    for attempt in (0, 1):
        try:
            os.rmdir(path)
            return None
        except FileNotFoundError:
            return None
        except OSError as e:
            if attempt:
                return f"cannot remove {path}: {e.strerror}"
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                return f"cannot remove {path}: {e.strerror}"
    return None


def _unlink_tree(path: Path) -> str | None:
    for attempt in (0, 1):
        try:
            os.unlink(path)
            return None
        except FileNotFoundError:
            return None
        except OSError as e:
            if attempt:
                return f"cannot delete {path}: {e.strerror}"
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                return f"cannot delete {path}: {e.strerror}"
    return None


# ---- sweep and retention -----------------------------------------------------------------------

def sweep(*, announce: bool = False, budget: float | None = _SWEEP_BUDGET,
          root: Path | None = None, caller: str | None = None) -> None:
    """The lazy sweep of design §5.9: finalize gone runs, stop overdue ones, cancel orphans,
    apply retention and remove stray containers. Under `.sweep.lock` taken non-blocking (busy:
    skip). Never fails the request: every error is one `[cld-broker]` warning. *budget* seconds
    bounds the items a request's sweep starts (`tests sweep` passes None); *announce* prints one
    line per reaped item; *caller* is the calling session, so messages about another session's
    runs go to the request log instead of its stderr. *caller* None is the host route: it has no
    session boundary, prints every message on stderr and never skips a finalize for the budget."""
    try:
        root = root or runs_root()
    except (HostError, OSError) as e:
        _warn(f"[cld-broker] sweep: {e}")
        return
    try:
        lock = open(root / _SWEEP_LOCK, "a")
    except OSError as e:
        _warn(f"[cld-broker] sweep: cannot lock: {e.strerror}")
        return
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            _sweep(root, announce=announce, budget=budget, caller=caller)
        except Exception as e:  # never fail the caller's request
            _warn(f"[cld-broker] sweep: {e}")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        lock.close()


def _sweep(root: Path, *, announce: bool, budget: float | None,
           caller: str | None) -> None:
    started = time.monotonic()
    try:
        days = keep_days()
        grace = cancel_grace()
    except HostError as e:
        _warn(f"[cld-broker] sweep: {e}")
        return
    for session in _sessions(root):
        if _over_budget(started, budget):
            return
        try:
            session_runs = runs(session, root)
        except Exception as e:  # one bad session must not abort the others
            _reporter(session, caller)(f"[cld-broker] sweep {session}: {e}")
            continue
        for run in session_runs:
            if _over_budget(started, budget):
                return
            try:
                _sweep_run(run, days=days, grace=grace, announce=announce, caller=caller,
                           started=started, budget=budget)
            except Exception as e:  # a deep tree or a hostile file must not abort the sweep
                _reporter(run.session, caller)(f"[cld-broker] sweep {run.id}: {e}")
        try:
            _sweep_staging(session, root)
        except Exception as e:  # a leftover staging dir must not abort the sweep
            _reporter(session, caller)(f"[cld-broker] sweep {session}: {e}")
    _sweep_strays(root, announce=announce, started=started, budget=budget, caller=caller)


def _sweep_staging(session: str, root: Path) -> None:
    """Remove `.new-<id>` staging dirs a start that died left behind (design §5.3). The session
    lock is taken non-blocking: a start in progress owns the staging dirs, so this pass skips."""
    folder = _session_dir(root, session)
    cutoff = time.time() - _STAGING_MAX_AGE
    try:
        lock = open(folder / ".lock", "a")
    except OSError:
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return
    try:
        stale: list[Path] = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if not (entry.name.startswith(".new-") and entry.is_dir(follow_symlinks=False)):
                    continue
                try:
                    if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        stale.append(Path(entry.path))
                except OSError:
                    continue
        for path in stale:
            _remove_tree(path)
    except OSError:
        pass
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def request_stop(run: Run) -> bool:
    """SIGINT the run body through the runner's `/tmp/rt-timeout.pid` (design §5.7). Returns True
    when docker says the signal was delivered; the cancel op and the sweep's stale-cancel
    backstop share this helper."""
    result = host.capture(
        ["docker", "exec", run.container, "sh", "-c", 'kill -INT "$(cat /tmp/rt-timeout.pid)"'],
        stderr=subprocess.PIPE)
    return result.returncode == 0


def _sweep_run(run: Run, *, days: int, grace: int, announce: bool,
               caller: str | None, started: float, budget: float | None) -> None:
    report = _reporter(run.session, caller)
    result = state(run)
    if result.warning:
        report(result.warning)  # never concludes on an unknown probe (design §5.4)
        return
    if result.name in LIVE_STATES:
        if result.name in (STATE_RUNNING, STATE_CANCELLING) and _overdue(run, grace):
            _cancel_run(run, "overdue", announce, caller, started=started, budget=budget)
        elif result.name == STATE_CANCELLING:
            _sweep_cancelling(run, grace, announce, caller, started=started, budget=budget)
        elif result.name == STATE_RUNNING and _orphaned(run):
            _cancel_run(run, "orphan", announce, caller, started=started, budget=budget)
        return
    if result.name not in ENDED_STATES:
        return
    fresh = read_final(run) is None
    final = finalize_if_fits(run, state_=result, caller=caller, started=started, budget=budget)
    if final is None:
        return  # leave a large finalize to the next request's sweep (design §5.9)
    if announce and fresh and read_final(run) is not None:
        report(f"finalized {run.session}/{run.id} as {final.name}")
    if retention(run, days=days, caller=caller) and announce:
        report(f"removed run {run.session}/{run.id} ended more than {days} days ago")


def _sweep_cancelling(run: Run, grace: int, announce: bool, caller: str | None, *,
                      started: float, budget: float | None) -> None:
    """Finish a cancel whose request was lost (a client that disappeared mid-cancel): retry the
    SIGINT once after a few seconds, then `docker rm -f` once the grace has passed. A SIGINT that
    was not delivered (no pid file, exec failed) removes the container at once."""
    cancel = read_cancel(run) or {}
    requested = cancel.get("requested_at")
    if isinstance(requested, bool) or not isinstance(requested, int):
        return
    age = time.time() - requested
    if age < _STOP_RETRY_SECONDS:
        return
    if age >= grace:
        host.rm_container(run.container)
    elif not cancel.get("retried"):
        if request_stop(run):
            write_cancel(run, {**cancel, "retried": True})
        else:
            host.rm_container(run.container)
    # A retry already sent: wait out the grace; finalize still probes the container and only
    # records an end, so an early exit after the SIGINT is still caught here.
    final = finalize_if_fits(run, caller=caller, started=started, budget=budget)
    if final is None:
        return
    if announce and read_final(run) is not None:
        _reporter(run.session, caller)(f"cancelled run {run.session}/{run.id} ({final.name})")


def _overdue(run: Run, grace: int) -> bool:
    deadline = (read_meta(run) or {}).get("deadline")
    return isinstance(deadline, int) and time.time() > deadline + 2 * grace


def _orphaned(run: Run) -> bool:
    meta = read_meta(run) or {}
    if meta.get("caller_kind") == "host":
        return False  # the host route has no session container to lose
    return session_gone(run.session) is True


def _cancel_run(run: Run, reason: str, announce: bool, caller: str | None, *,
                started: float, budget: float | None) -> None:
    existing = read_cancel(run)
    # A user cancel wins over the overdue backstop: overwriting it would read as `timed_out`.
    if not (existing and existing.get("reason") == "user"):
        write_cancel(run, {"requested_at": int(time.time()), "reason": reason})
    removed = host.rm_container(run.container)
    if not removed and probe_container(run.container).status == PROBE_RUNNING:
        # The container still runs: finalizing now would delete its log and env under it.
        _reporter(run.session, caller)(
            f"[cld-broker] sweep: cannot remove {run.container}; it still runs")
        return
    # The container is gone either way; only the finalize waits for a later request's budget.
    if finalize_if_fits(run, caller=caller, started=started, budget=budget) is None:
        return
    final = read_final(run)
    if announce and final is not None:
        _reporter(run.session, caller)(
            f"cancelled {reason} run {run.session}/{run.id} ({final.get('state')})")


def retention(run: Run, *, days: int | None = None, caller: str | None = None) -> bool:
    """Remove a finalized run ended more than ``TESTS_KEEP_DAYS`` ago (design §5.9 step 4).
    Under the run lock taken non-blocking (busy: skip). Session dirs are never removed.
    Returns True when the run directory was removed."""
    with run_lock(run) as held:
        if not held:
            return False
        final = read_final(run)
        if final is None:
            return False
        ended = final.get("ended")
        if isinstance(ended, bool) or not isinstance(ended, (int, float)):
            try:
                ended = run.final_path.stat().st_mtime
            except OSError:
                return False
        days = keep_days() if days is None else days
        if time.time() - ended <= days * _DAYS_SECONDS:
            return False
        if warning := _remove_tree(run.directory):
            _reporter(run.session, caller)(f"[cld-broker] retention {run.id}: {warning}")
            return False
        return True


def _sweep_strays(root: Path, *, announce: bool, started: float, budget: float | None,
                  caller: str | None) -> None:
    """Remove a container labelled as a run of *this* runs root whose run dir is gone (design
    §5.9 step 5). Containers of another broker's runs root carry a different rt-root label and
    are never touched. A failing docker is harmless: the next sweep tries again."""
    root_label = runs_root_label(root)
    result = host.capture(
        ["docker", "ps", "-a", "--filter", f"label={_RT_ID_LABEL}",
         "--filter", f"label={RUNS_ROOT_LABEL}={root_label}", "--format",
         f'{{{{.Label "{_RT_SESSION_LABEL}"}}}} {{{{.Label "{_RT_ID_LABEL}"}}}} '
         f'{{{{.Label "{RUNS_ROOT_LABEL}"}}}} {{{{.Names}}}}'], stderr=subprocess.PIPE)
    if result.returncode:
        return
    for line in host.text(result).splitlines():
        if _over_budget(started, budget):
            return
        session, _, rest = line.partition(" ")
        run_id, _, rest = rest.partition(" ")
        labelled_root, _, name = rest.partition(" ")
        if labelled_root != root_label:
            continue
        if not (name and _SESSION_RE.fullmatch(session) and ".." not in session
                and RUN_ID_RE.fullmatch(run_id)):
            continue
        if (root / session / run_id).is_dir():
            continue
        host.rm_container(name)
        if announce:
            _reporter(session, caller)(f"removed stray container {name}")


def _sessions(root: Path) -> list[str]:
    """The session dirs under *root*, filtered by the same rule as :func:`_session_dir` (a name
    with `..` is not a session, even though it is a valid file name)."""
    try:
        with os.scandir(root) as entries:
            return sorted(entry.name for entry in entries
                          if _SESSION_RE.fullmatch(entry.name) and ".." not in entry.name
                          and entry.is_dir(follow_symlinks=False))
    except OSError:
        return []


def _over_budget(started: float, budget: float | None) -> bool:
    return budget is not None and time.monotonic() - started > budget


def _finalize_fits(run: Run, started: float, budget: float | None) -> bool:
    """Whether a request's sweep has budget left for this run's finalize, estimated from the raw
    log size at `_FINALIZE_BYTES_PER_SEC`. No budget (the host route, `tests sweep`) never
    skips; a skipped run stays raw and the next request finalizes it (design §5.9)."""
    if budget is None:
        return True
    left = budget - (time.monotonic() - started)
    return left > _raw_log_size(run) / _FINALIZE_BYTES_PER_SEC


def _raw_log_size(run: Run) -> int:
    """The raw `out/log` size, 0 when it is absent or not a regular file."""
    try:
        info = os.lstat(run.out / "log")
    except OSError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0

