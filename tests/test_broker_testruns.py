"""Run store: part 1 (ids, layout, locks, meta, the `env` copy, the active limit, untrusted `out/`
reads, the container probe, the state table) and part 2 (finalize, sweep and retention)
(design §5.1-5.5, §5.9, §10.1).
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from cld_broker import secrets, testruns
from cld_broker.contract import Denied, HostError
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _fakebin, _mode, conf, stage,
)

RUN_ID = "260101-120000-abcd"


def _meta(**overrides: object) -> dict[str, object]:
    return {
        "caller_kind": "ticket", "repo": "/host/repo", "repo_name": "repo",
        "revision": "abc123", "suite": "unit", "suite_source": "inferred",
        "argv": ["-x"], "lf_source": None, "max_runtime": 600,
        "env_file": "/host/repo/.env", "image_id": "sha256:img",
        **overrides,
    }


def _make_run(root: Path, run_id: str = RUN_ID, session: str = "t.x") -> testruns.Run:
    run = testruns.Run(session, run_id, root)
    run.out.mkdir(parents=True, exist_ok=True)
    run.directory.chmod(0o700)
    run.out.chmod(0o700)
    return run


def _write(run: testruns.Run, name: str, data: str | bytes) -> None:
    (run.out / name).write_bytes(data.encode() if isinstance(data, str) else data)


@pytest.fixture
def store(tmp_path: Path, monkeypatch, conf) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    conf["TESTS_RUNS_ROOT"] = str(tmp_path / "runs")
    conf["VENV_CACHE_ROOT"] = ""
    return testruns.runs_root()


class TestRunStore:
    """The host layout of design §5.1 and the start bookkeeping of §5.3 steps 2-3."""

    def test_a_run_id_is_a_utc_stamp_plus_four_hex(self, store, monkeypatch):
        monkeypatch.setattr(testruns.time, "time", lambda: 1767225600)  # 2026-01-01T00:00:00Z
        with testruns.start_run("t.x", _meta()) as run:
            assert testruns.RUN_ID_RE.fullmatch(run.id)
            assert run.id.startswith("260101-000000-")
            assert run.container == f"cld_rt_t.x_{run.id}"

    def test_the_run_and_out_dirs_are_private(self, store):
        with testruns.start_run("t.x", _meta()) as run:
            assert _mode(run.directory) == 0o700
            assert _mode(run.out) == 0o700

    def test_the_env_copy_is_private_and_holds_the_secrets(self, store):
        with testruns.start_run("t.x", _meta(), env_data=b"TOKEN=s3cret\n") as run:
            assert _mode(run.env_path) == 0o600
            assert run.env_path.read_bytes() == b"TOKEN=s3cret\n"
            assert testruns.read_env(run) == b"TOKEN=s3cret\n"

    def test_no_env_file_without_a_dot_env(self, store):
        with testruns.start_run("t.x", _meta()) as run:
            assert not run.env_path.exists()
            assert testruns.read_env(run) is None

    def test_meta_json_holds_the_run_fields(self, store):
        with testruns.start_run("t.x", _meta()) as run:
            meta = testruns.read_meta(run)
            assert meta["v"] == 1
            assert meta["id"] == run.id
            assert meta["session"] == "t.x"
            assert meta["launched"] is False
            assert meta["container"] == run.container
            assert meta["env_file"] == "/host/repo/.env"
            assert meta["started"] == int(meta["started"])
            assert meta["deadline"] == meta["started"] + 600
            assert meta["argv"] == ["-x"]
            assert _mode(run.meta_path) == 0o600

    def test_mark_launched_flips_the_flag(self, store):
        with testruns.start_run("t.x", _meta()) as run:
            testruns.mark_launched(run)
            assert testruns.read_meta(run)["launched"] is True

    def test_the_active_limit_counts_only_live_states(self, store, monkeypatch):
        ids = ["260101-000001-aaaa", "260101-000002-bbbb", "260101-000003-cccc",
               "260101-000004-dddd", "260101-000005-eeee", "260101-000006-ffff"]
        states = dict(zip(ids, [testruns.STATE_RUNNING, testruns.STATE_CANCELLING,
                                testruns.STATE_STARTING, testruns.STATE_FINISHED,
                                testruns.STATE_LOST, testruns.STATE_TIMED_OUT]))
        for run_id in ids:
            _make_run(store, run_id)
        monkeypatch.setattr(testruns, "state", lambda run: testruns.State(states[run.id]))
        assert [run.id for run in testruns.active_runs("t.x")] == ids[:3]

    def test_the_active_limit_refuses_and_names_the_live_runs(self, store, monkeypatch):
        live = [_make_run(store, run_id) for run_id in ("260101-000001-aaaa", "260101-000002-bbbb")]
        finished = _make_run(store, "260101-000003-cccc")
        states = {live[0].id: testruns.STATE_RUNNING, live[1].id: testruns.STATE_STARTING,
                  finished.id: testruns.STATE_FINISHED}
        monkeypatch.setattr(testruns, "state", lambda run: testruns.State(states.get(run.id, testruns.STATE_LOST)))
        with pytest.raises(Denied) as excinfo:
            with testruns.start_run("t.x", _meta()):
                pass
        message = str(excinfo.value)
        assert "2 active test runs" in message
        assert live[0].id in message and live[1].id in message
        assert len(testruns.runs("t.x")) == 3

    def test_a_finished_run_frees_a_slot(self, store, monkeypatch):
        _make_run(store, "260101-000001-aaaa")
        finished = _make_run(store, "260101-000002-bbbb")
        monkeypatch.setattr(testruns, "state", lambda run: testruns.State(
            testruns.STATE_FINISHED if run.id == finished.id else testruns.STATE_RUNNING))
        with testruns.start_run("t.x", _meta()):
            pass
        assert len(testruns.runs("t.x")) == 3

    def test_two_parallel_starts_cannot_both_pass_the_cap(self, store, monkeypatch):
        """One live run, limit 2: the session lock lets exactly one of two simultaneous starts take
        the last slot. The live run's probe sleeps, so without the lock both would count one."""
        with testruns.start_run("t.x", _meta()) as live:
            testruns.mark_launched(live)

        def probe(container: str) -> testruns.Probe:
            if container == live.container:
                time.sleep(0.6)
                return testruns.Probe(testruns.PROBE_RUNNING)
            return testruns.Probe(testruns.PROBE_GONE)

        monkeypatch.setattr(testruns, "probe_container", probe)
        outcomes: list[str] = []
        decided = threading.Event()

        def start() -> None:
            try:
                with testruns.start_run("t.x", _meta()):
                    outcomes.append("started")
                    assert decided.wait(5)
            except Denied:
                outcomes.append("denied")
                decided.set()

        threads = [threading.Thread(target=start) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(outcomes) == ["denied", "started"]
        assert len(testruns.runs("t.x")) == 2

    def test_the_session_dir_is_never_removed(self, store):
        with testruns.start_run("t.x", _meta()) as run:
            pass
        session = store / "t.x"
        assert session.is_dir() and (session / ".lock").exists()
        shutil.rmtree(run.directory)  # what retention does to a run: the session dir stays
        assert session.is_dir() and (session / ".lock").exists()

    def test_a_sweep_never_sees_a_run_before_its_lock_exists(self, store, monkeypatch):
        """F4: the run dir is renamed into place only after its lock is held and meta written,
        so a sweep landing mid-start sees no run at all."""
        seen: list[list[str]] = []
        real = testruns.write_meta

        def write_meta(run, meta):
            real(run, meta)
            testruns.sweep(root=store)  # lands before the run dir is renamed into place
            seen.append([visible.id for visible in testruns.runs("t.x", store)])

        monkeypatch.setattr(testruns, "write_meta", write_meta)
        with testruns.start_run("t.x", _meta()) as run:
            pass
        assert seen == [[]]
        assert testruns.read_meta(run) is not None
        assert testruns.read_final(run) is None

    def test_a_sweep_while_the_start_holds_the_lock_leaves_the_run(self, store, monkeypatch):
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))
        with testruns.start_run("t.x", _meta()) as run:
            testruns.sweep(root=store)
            assert testruns.read_final(run) is None
            assert run.out.is_dir()

    def test_a_foreign_session_name_is_refused(self, store):
        with pytest.raises(Denied):
            testruns.runs("../escape")

    def test_a_runs_root_that_contains_a_forbidden_dir_is_refused(self, tmp_path, monkeypatch,
                                                                  conf):
        """#5: a root that merely *contains* the mailbox root is refused too: the sweep would
        otherwise walk into it and delete look-alike run dirs."""
        home = tmp_path / "home"
        mailbox = home / ".cld" / "mailboxes"
        mailbox.mkdir(parents=True)
        (home / ".cld").chmod(0o700)
        monkeypatch.setenv("HOME", str(home))
        conf["TESTS_RUNS_ROOT"] = str(home / ".cld")
        conf["CLD_MAILBOX_ROOT"] = str(mailbox)
        with pytest.raises(HostError, match="inside or contains"):
            testruns.runs_root()

    def test_a_runs_root_inside_a_forbidden_dir_is_refused(self, tmp_path, monkeypatch, conf):
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        conf["TESTS_RUNS_ROOT"] = str(home / ".claude" / "runs")
        with pytest.raises(HostError, match="inside or contains"):
            testruns.runs_root()

    def test_a_start_that_dies_leaves_no_staging_dir(self, store, monkeypatch):
        """#14: a failure while building `.new-<id>` removes it, so a dead start leaves no
        orphan staging dir behind."""
        real = os.mkdir

        def mkdir(path, *args, **kwargs):
            if ".new-" in str(path) and str(path).endswith("/out"):
                raise OSError(28, "No space left on device")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os, "mkdir", mkdir)
        with pytest.raises(OSError):
            with testruns.start_run("t.x", _meta()):
                pass
        monkeypatch.setattr(os, "mkdir", real)
        assert [name for name in os.listdir(store / "t.x") if name.startswith(".new-")] == []

    @pytest.mark.parametrize("full", [pytest.param(True, id="non-empty"),
                                      pytest.param(False, id="empty")])
    def test_a_taken_run_dir_gets_a_new_id(self, store, monkeypatch, full):
        """#19: a plain `rename` replaces an empty target dir and fails on a full one; `start`
        checks the target is absent and retries with a fresh id instead."""
        first, second = "260101-000001-aaaa", "260101-000002-bbbb"
        taken = store / "t.x" / first
        taken.mkdir(parents=True)
        if full:
            (taken / "keep").write_text("x")
        ids = iter([first, second])
        monkeypatch.setattr(testruns, "new_run_id", lambda: next(ids))
        with testruns.start_run("t.x", _meta()) as run:
            assert run.id == second
        assert taken.is_dir()  # neither replaced nor removed


class TestRunState:
    """Every row of the design §5.4 table."""

    @pytest.mark.parametrize(("probe", "launched", "events", "exit_", "cancel", "expected", "phase"), [
        pytest.param(testruns.PROBE_RUNNING, True, "1 start\ncheckout\n", None, None,
                     testruns.STATE_RUNNING, "checkout", id="running-checkout"),
        pytest.param(testruns.PROBE_RUNNING, True, "checkout\ninstall\npytest\n", None, None,
                     testruns.STATE_RUNNING, "pytest", id="running-pytest-phase"),
        pytest.param(testruns.PROBE_RUNNING, True, "", None, {"reason": "user"},
                     testruns.STATE_CANCELLING, "", id="running-cancel"),
        pytest.param(testruns.PROBE_GONE, True, "deadline\n", "124", None,
                     testruns.STATE_TIMED_OUT, "", id="deadline-124"),
        pytest.param(testruns.PROBE_GONE, True, "deadline\n", "137", None,
                     testruns.STATE_TIMED_OUT, "", id="deadline-137"),
        pytest.param(testruns.PROBE_GONE, True, "", None, {"reason": "overdue"},
                     testruns.STATE_TIMED_OUT, "", id="overdue-cancel"),
        pytest.param(testruns.PROBE_GONE, True, "", "143", {"reason": "user"},
                     testruns.STATE_CANCELLED, "", id="cancelled"),
        pytest.param(testruns.PROBE_GONE, True, "deadline\n", "124", {"reason": "user"},
                     testruns.STATE_CANCELLED, "", id="user-cancel-wins-over-deadline"),
        pytest.param(testruns.PROBE_GONE, True, "deadline\n", "124", {"reason": "orphan"},
                     testruns.STATE_CANCELLED, "", id="orphan-cancel-wins-over-deadline"),
        pytest.param(testruns.PROBE_GONE, True, "log_limit\n", None, None,
                     testruns.STATE_LOG_LIMIT, "", id="log-limit"),
        pytest.param(testruns.PROBE_GONE, True, "checkout\n", None, None,
                     testruns.STATE_LOST, "", id="no-exit-lost"),
        pytest.param(testruns.PROBE_GONE, True, "checkout\ninstall\n", "0", None,
                     testruns.STATE_SETUP_FAILED, "", id="setup-failed"),
        pytest.param(testruns.PROBE_GONE, True, "checkout\npytest\n", "0", None,
                     testruns.STATE_FINISHED, "", id="finished-0"),
        pytest.param(testruns.PROBE_GONE, True, "pytest\n", "1", None,
                     testruns.STATE_FINISHED, "", id="finished-1"),
        pytest.param(testruns.PROBE_GONE, True, "pytest\n", "5", None,
                     testruns.STATE_FINISHED, "", id="finished-5"),
        pytest.param(testruns.PROBE_GONE, True, "pytest\n", "137", None,
                     testruns.STATE_CRASHED, "", id="crashed-137"),
        pytest.param(testruns.PROBE_GONE, True, "pytest\n", "141", None,
                     testruns.STATE_CRASHED, "", id="crashed-141"),
        pytest.param(testruns.PROBE_GONE, True, "pytest\n", "125", None,
                     testruns.STATE_CRASHED, "", id="crashed-125"),
        pytest.param(testruns.PROBE_GONE, False, "", None, {"reason": "user"},
                     testruns.STATE_CANCELLED, "", id="cancelled-before-launch"),
        pytest.param(testruns.PROBE_GONE, False, "", None, {"reason": "overdue"},
                     testruns.STATE_TIMED_OUT, "", id="overdue-before-launch"),
        pytest.param(testruns.PROBE_GONE, False, "", None, None,
                     testruns.STATE_LOST, "", id="lost-before-launch"),
    ])
    def test_the_state_table(self, tmp_path, monkeypatch, probe, launched, events, exit_, cancel,
                             expected, phase):
        monkeypatch.setattr(testruns, "probe_container", lambda container: testruns.Probe(probe))
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": launched})
        if events:
            _write(run, "events", events)
        if exit_ is not None:
            _write(run, "exit", exit_)
        if cancel is not None:
            testruns.write_cancel(run, cancel)
        assert testruns.state(run) == testruns.State(expected, phase)

    def test_final_json_wins_over_the_probe_and_log(self, tmp_path, monkeypatch):
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_RUNNING))
        run = _make_run(tmp_path)
        _write(run, "events", "pytest\n")
        _write(run, "exit", "1")
        testruns.write_final(run, {"state": testruns.STATE_CANCELLED, "exit": 1})
        assert testruns.state(run) == testruns.State(testruns.STATE_CANCELLED)

    def test_a_gone_unlaunched_run_with_the_lock_held_is_starting(self, tmp_path, monkeypatch):
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": False})
        with open(run.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert testruns.state(run) == testruns.State(testruns.STATE_STARTING)

    def test_a_gone_unlaunched_run_unlocked_is_lost(self, tmp_path, monkeypatch):
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": False})
        assert testruns.state(run) == testruns.State(testruns.STATE_LOST)

    def test_a_busy_lock_does_not_report_a_finalized_run_as_starting(
            self, tmp_path, monkeypatch):
        """#4: the lock holder may be a finalize that wrote `final.json` after our first read;
        a busy lock must not turn that recorded end back into `starting`."""
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": False})
        testruns.write_final(run, {"state": testruns.STATE_SETUP_FAILED})
        real = testruns.read_final
        reads = {"n": 0}

        def racing_read_final(target):
            reads["n"] += 1
            return None if reads["n"] == 1 else real(target)

        monkeypatch.setattr(testruns, "read_final", racing_read_final)
        with testruns.run_lock(run):
            assert testruns.state(run) == testruns.State(testruns.STATE_SETUP_FAILED)

    def test_a_finalize_between_the_probe_and_the_reads_does_not_lose_the_run(
            self, tmp_path, monkeypatch):
        """#3: another request's finalize can write `final.json` and remove `out/` after this
        reader's probe; the missing files must not turn a finished run into `lost`."""
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": True})
        _write(run, "events", "pytest\n")
        _write(run, "exit", "0")
        _write(run, "log", "hello\n")
        finalized: list[bool] = []

        def probe(container):
            if not finalized:
                finalized.append(True)
                testruns.finalize(testruns.Run(run.session, run.id, run.root))
            return testruns.Probe(testruns.PROBE_GONE)

        monkeypatch.setattr(testruns, "probe_container", probe)
        assert testruns.state(run) == testruns.State(testruns.STATE_FINISHED)
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED
        assert not run.out.exists()


_PROBE_DOCKER = r"""
printf '%s' "${FAKE_DOCKER_STDOUT:-}"
printf '%s' "${FAKE_DOCKER_STDERR:-}" >&2
exit "${FAKE_DOCKER_RC:-0}"
"""


class TestContainerProbe:
    """The probe rule of design §5.4: only "No such object/container" (or a clean false) is gone."""

    @pytest.fixture(autouse=True)
    def docker(self, tmp_path, monkeypatch):
        _fakebin(tmp_path, monkeypatch, docker=_PROBE_DOCKER)

    def _answer(self, monkeypatch, stdout: str, rc: int, stderr: str) -> None:
        monkeypatch.setenv("FAKE_DOCKER_STDOUT", stdout)
        monkeypatch.setenv("FAKE_DOCKER_STDERR", stderr)
        monkeypatch.setenv("FAKE_DOCKER_RC", str(rc))

    @pytest.mark.parametrize(("stdout", "rc", "stderr", "expected"), [
        pytest.param("true", 0, "", testruns.PROBE_RUNNING, id="true-is-running"),
        pytest.param("false", 0, "", testruns.PROBE_GONE, id="false-is-gone"),
        pytest.param("", 1, "Error: No such object: cld_rt_x\n", testruns.PROBE_GONE,
                     id="no-such-object"),
        pytest.param("", 1, "Error response from daemon: No such container: cld_rt_x\n",
                     testruns.PROBE_GONE, id="no-such-container"),
        pytest.param("", 1, "error: no such object: cld_rt_x\n", testruns.PROBE_GONE,
                     id="no-such-object-lowercase"),
        pytest.param("", 1, "Cannot connect to the Docker daemon\n", testruns.PROBE_UNKNOWN,
                     id="daemon-down"),
        pytest.param("", 1, "permission denied while trying to connect\n", testruns.PROBE_UNKNOWN,
                     id="other-error"),
    ])
    def test_the_probe(self, monkeypatch, stdout, rc, stderr, expected):
        self._answer(monkeypatch, stdout, rc, stderr)
        assert testruns.probe_container("cld_rt_t.x_" + RUN_ID).status == expected

    def test_a_lowercase_gone_probe_lets_the_run_finish(self, tmp_path, monkeypatch):
        """The user's host prints "error: no such object" in lower case; a finished runner
        container must read its real end state and exit, not stay running forever."""
        self._answer(monkeypatch, "", 1, "error: no such object: cld_rt_x\n")
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": True})
        _write(run, "events", "checkout\npytest\n")
        _write(run, "exit", "0")
        assert testruns.state(run).name == testruns.STATE_FINISHED
        assert testruns.finalize(run).name == testruns.STATE_FINISHED
        assert testruns.read_final(run)["exit"] == 0

    def test_an_unknown_probe_returns_the_warning_without_printing(
            self, tmp_path, monkeypatch, capfd):
        """#21: `state` reports the warning and never prints it; a caller that spins (a wait)
        prints it once, so a long wait does not repeat it on every poll."""
        self._answer(monkeypatch, "", 1, "Cannot connect to the Docker daemon\nmore\n")
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": True})
        result = testruns.state(run)
        assert result.name == testruns.STATE_RUNNING
        assert result.warning == ("[cld-broker] docker inspect failed: "
                                  "Cannot connect to the Docker daemon")
        assert testruns.state(run).warning == result.warning
        assert capfd.readouterr().err == ""

    def test_an_unknown_probe_on_an_unlaunched_run_is_starting(self, tmp_path, monkeypatch):
        self._answer(monkeypatch, "", 1, "Cannot connect to the Docker daemon\n")
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": False})
        result = testruns.state(run)
        assert result.name == testruns.STATE_STARTING
        assert "docker inspect failed" in result.warning


class TestUntrustedOut:
    """Everything the runner writes to `out/` is untrusted: a link, dir, FIFO or unreadable file
    is absent, and no read blocks (design §5.5, §6.4)."""

    def test_a_regular_file_is_read(self, tmp_path):
        run = _make_run(tmp_path)
        _write(run, "log", "hello\n")
        assert testruns.read_out(run, "log") == b"hello\n"

    def test_a_missing_file_is_absent(self, tmp_path):
        assert testruns.read_out(_make_run(tmp_path), "log") is None

    def test_a_missing_out_dir_is_absent(self, tmp_path):
        assert testruns.read_out(testruns.Run("t.x", RUN_ID, tmp_path), "log") is None

    @pytest.mark.parametrize(("kind", "name"), [
        pytest.param(kind, name, id=f"{kind}-{name}")
        for kind in ("symlink", "directory", "fifo")
        for name in ("log", "exit", "lastfailed")
    ])
    def test_unsafe_entries_are_absent(self, tmp_path, kind, name):
        run = _make_run(tmp_path)
        path = run.out / name
        if kind == "symlink":
            (tmp_path / "target").write_text("a secret\n")
            path.symlink_to(tmp_path / "target")
        elif kind == "directory":
            path.mkdir()
        else:
            os.mkfifo(path)
        assert testruns.read_out(run, name) is None

    def test_an_oversized_lastfailed_is_absent(self, tmp_path):
        run = _make_run(tmp_path)
        _write(run, "lastfailed", b"x" * (testruns.OUT_MAX_BYTES + 1))
        assert testruns.read_out(run, "lastfailed") is None

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
    def test_an_unreadable_log_is_absent(self, tmp_path):
        run = _make_run(tmp_path)
        path = run.out / "log"
        path.write_text("hidden\n")
        path.chmod(0o000)
        assert testruns.read_out(run, "log") is None

    def test_state_ignores_a_symlinked_exit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": True})
        _write(run, "events", "pytest\n")
        (run.out / "exit").symlink_to(tmp_path / "elsewhere")
        assert testruns.state(run).name == testruns.STATE_LOST

    def test_a_planted_out_symlink_is_never_followed(self, tmp_path, monkeypatch):
        """#5: `out/` itself is opened with O_NOFOLLOW, so a planted link cannot make finalize
        copy a victim's log or delete files inside the victim's directory."""
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))
        run = _make_run(tmp_path)
        testruns.write_meta(run, {"launched": True})
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "log").write_text("precious\n")
        run.out.rmdir()
        run.out.symlink_to(victim, target_is_directory=True)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert (victim / "log").read_text() == "precious\n"
        assert not (victim / "log.tmp").exists()
        assert not run.log_path.exists()
        assert not os.path.lexists(run.out)


def _finalizable(store: Path, run_id: str = RUN_ID, session: str = "t.x", *,
                 env: bytes | None = b"TOKEN=supersecretvalue\n", **meta) -> testruns.Run:
    """A run with meta and (by default) its `.env` copy, ready to finalize."""
    run = _make_run(store, run_id, session)
    testruns.write_meta(run, {"launched": True, **_meta(**meta)})
    if env is not None:
        testruns.write_env(run, env)
    return run


def _ended_run(store: Path, run_id: str = RUN_ID, session: str = "t.x", *,
               launched: bool = True, events: str = "pytest\n", exit_: str | None = "0",
               **meta) -> testruns.Run:
    """A run that a probe will find gone, with the files the state table reads."""
    run = _make_run(store, run_id, session)
    testruns.write_meta(run, {"launched": launched, **_meta(**meta)})
    if events is not None:
        _write(run, "events", events)
    if exit_ is not None:
        _write(run, "exit", exit_)
    return run


class TestFinalize:
    """Design §5.5: mask the log line for line, keep `lastfailed`, delete the raw log, write
    `final.json`, delete `env` and remove `out/`, without ever reading repo settings."""

    @pytest.fixture(autouse=True)
    def gone_probe(self, monkeypatch):
        """Finalize recomputes the state under the lock; these cases need the container gone
        without a real docker daemon."""
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_GONE))

    def test_the_log_is_masked_with_the_run_env_and_the_current_env(self, store, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        env_file = repo / ".env"
        env_file.write_text("OTHER=anothersecretvalue\n")
        run = _finalizable(store, repo=str(repo), env_file=str(env_file))
        _write(run, "log", "a supersecretvalue b anothersecretvalue c\n")
        assert testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED)).name == \
            testruns.STATE_FINISHED
        log = run.log_path.read_text()
        assert "supersecretvalue" not in log and "anothersecretvalue" not in log
        assert log.count("<redacted:env>") == 2

    def test_the_run_env_is_used_after_a_stage_copy_is_swept(self, store, stage):
        """A staged copy older than 24 h is deleted; the run's own `env` is not the stage dir,
        so finalize still masks with it (design §6.2)."""
        stale = Path(secrets._stage_dir()) / "deadbeefdeadbeef.env"
        stale.write_text("OLD=oldsecretvalue\n")
        old = time.time() - 25 * 3600
        os.utime(stale, (old, old))
        run = _finalizable(store)
        os.utime(run.env_path, (old, old))
        secrets._stage_dir()
        assert not stale.exists() and run.env_path.exists()
        _write(run, "log", "supersecretvalue\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert "<redacted:env>" in run.log_path.read_text()

    def test_the_raw_log_and_final_json_precede_the_cleanup(self, store, monkeypatch):
        """#8/#24/#29 window 1: at `final.json` time the masked log is in place, the raw log is
        still there and the env copy has not gone, so a reader mid-finalize never sees an empty
        page (design §6.3)."""
        run = _finalizable(store)
        _write(run, "log", "x\n")
        seen: dict[str, bool] = {}
        real = testruns.write_final

        def checking(target, record):
            seen["env"] = target.env_path.exists()
            seen["raw_log"] = (target.out / "log").exists()
            seen["masked_log"] = target.log_path.exists()
            real(target, record)

        monkeypatch.setattr(testruns, "write_final", checking)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert seen == {"env": True, "raw_log": True, "masked_log": True}
        assert not run.env_path.exists() and not run.out.exists()
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_finalize_that_finds_final_json_finishes_the_cleanup(self, store, monkeypatch):
        """#8/#24/#29 window 2: a finalize that died after `final.json` left the env copy and
        `out/`; the next finalize deletes them and returns the recorded state."""
        run = _finalizable(store)
        _write(run, "log", "x\n")
        real = testruns._unlink

        def die(path, *, chmod_dir):
            if path == run.env_path:
                raise SystemExit("killed")
            return real(path, chmod_dir=chmod_dir)

        monkeypatch.setattr(testruns, "_unlink", die)
        with pytest.raises(SystemExit):
            testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        monkeypatch.setattr(testruns, "_unlink", real)
        assert run.final_path.exists() and run.env_path.exists() and run.out.exists()
        result = testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert result.name == testruns.STATE_FINISHED
        assert not run.env_path.exists() and not run.out.exists()

    def test_a_chmod_000_directory_in_out_is_removed(self, store):
        run = _finalizable(store)
        _write(run, "log", "x\n")
        locked = run.out / "locked"
        locked.mkdir()
        (locked / "file").write_text("x")
        locked.chmod(0o000)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert not run.out.exists()
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_broken_repo_config_does_not_block_finalize(self, store, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".cld").mkdir(parents=True)
        (repo / ".cld" / "config.toml").write_text("this is [not toml")
        run = _finalizable(store, repo=str(repo), env_file=str(repo / ".env"))
        _write(run, "log", "x\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    @pytest.mark.parametrize(("data", "kept"), [
        pytest.param('{"tests/a.py::t": true}', True, id="json-object"),
        pytest.param('["tests/a.py::t"]', False, id="json-list"),
        pytest.param("not json at all", False, id="garbage"),
        pytest.param("x" * (testruns.OUT_MAX_BYTES + 1), False, id="oversized"),
    ])
    def test_lastfailed_is_kept_when_it_is_a_json_object(self, store, data, kept):
        run = _finalizable(store)
        cache = run.out / "pytest-cache" / "v" / "cache"
        cache.mkdir(parents=True)
        (cache / "lastfailed").write_text(data)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert run.lastfailed_path.exists() is kept
        if kept:
            assert run.lastfailed_path.read_text() == data
        assert not run.out.exists()

    def test_the_summary_is_the_last_matching_line(self, store):
        run = _finalizable(store)
        _write(run, "log", "=== 1 failed in 0.20s ===\nnoise\n"
                          "=== 3 passed in 1.5s (0:00:01) ===\ntrailing\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert testruns.read_final(run)["summary"] == "3 passed in 1.5s (0:00:01)"

    def test_the_summary_accepts_no_tests_ran(self, store):
        """#23: pytest prints `no tests ran in 0.08s` for an empty selection; it is a summary."""
        run = _finalizable(store)
        _write(run, "log", "collected 0 items\n\n=== no tests ran in 0.08s ===\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert testruns.read_final(run)["summary"] == "no tests ran in 0.08s"

    def test_an_adversarial_summary_line_is_fast(self, store):
        run = _finalizable(store)
        _write(run, "log", " ".join(["1 a,"] * 4000) + " no-suffix\n")
        started = time.perf_counter()
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert time.perf_counter() - started < 1.0
        assert testruns.read_final(run)["summary"] == ""

    def test_the_masked_log_has_the_same_line_count(self, store):
        run = _finalizable(store)
        lines = [f"raw line {number}" for number in range(250)]
        _write(run, "log", "\n".join(lines) + "\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        final = testruns.read_final(run)
        assert final["log_lines"] == len(lines)
        assert run.log_path.read_text().count("\n") == len(lines)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
    def test_an_unreadable_raw_log_counts_as_absent(self, store):
        run = _finalizable(store)
        raw = run.out / "log"
        raw.write_text("hidden\n")
        raw.chmod(0o000)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        final = testruns.read_final(run)
        assert final["log_bytes"] == 0 and final["log_lines"] == 0
        assert not run.log_path.exists()

    def test_a_busy_run_lock_is_skipped(self, store):
        run = _finalizable(store)
        _write(run, "log", "x\n")
        with open(run.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
            assert result.name == testruns.STATE_FINISHED
            assert testruns.read_final(run) is None
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_blocking_finalize_waits_for_the_lock(self, store):
        """#4: the start's `setup_failed` finalize waits out a reader's momentary lock probe so
        docker's reason is not dropped."""
        run = _finalizable(store)
        _write(run, "events", "pytest\n")
        _write(run, "exit", "0")
        _write(run, "log", "x\n")
        acquired = threading.Event()

        def hold() -> None:
            with testruns.run_lock(run, blocking=True):
                acquired.set()
                time.sleep(0.2)

        holder = threading.Thread(target=hold)
        holder.start()
        assert acquired.wait(1)
        started = time.monotonic()
        final = testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED),
                                  blocking=True)
        holder.join()
        assert time.monotonic() - started >= 0.1
        assert final.name == testruns.STATE_FINISHED
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_finalized_run_makes_no_docker_call(self, store, docker):
        """#2: a run with `final.json` is only re-cleaned; it never gets a `docker rm -f`."""
        run = _finalizable(store)
        testruns.write_final(run, {"state": testruns.STATE_LOST})
        testruns.finalize(run, state_=testruns.State(testruns.STATE_LOST))
        assert docker.rm_calls() == []
        assert testruns.read_final(run)["state"] == testruns.STATE_LOST

    def test_every_cut_line_is_recorded(self, store, conf):
        """#6: the list of cut lines is bounded by the cap, not by a fixed 16, so a page of a
        later cut line still gets its notice."""
        conf["TESTS_LOG_MAX_BYTES"] = str(18 << 20)
        run = _finalizable(store, env=None)
        _write(run, "events", "1 start\n2 pytest\n3 done 0\n")
        _write(run, "exit", "0\n")
        _write(run, "log", (b"a" * ((1 << 20) + 10) + b"\n") * 20)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        cut_lines = testruns.read_final(run)["cut_lines"]
        assert len(cut_lines) > 16
        assert cut_lines == list(range(1, len(cut_lines) + 1))

    def test_a_crossing_literal_is_found_without_a_per_byte_walk(self):
        """#12: the crossing start of a literal that repeats every byte is one `find`, not a
        scan of every occurrence."""
        window = b"a" * (1 << 20)
        combined = window + b"a" * 8
        started = time.perf_counter()
        cut = testruns._crossing_literal_start(window, combined, [b"a" * 8])
        assert time.perf_counter() - started < 0.5
        assert cut == len(window) - 7

    def test_the_passed_reason_is_masked(self, store):
        run = _finalizable(store)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_SETUP_FAILED),
                          reason="docker said supersecretvalue")
        final = testruns.read_final(run)
        assert final["reason"] == "docker said <redacted:env>"
        assert final["exit"] is None

    def test_the_final_json_fields(self, store):
        run = _finalizable(store)
        _write(run, "events", "pytest\n")
        _write(run, "exit", "3")
        _write(run, "log", "=== 1 failed in 0.10s ===\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        final = testruns.read_final(run)
        assert set(final) == {"state", "exit", "ended", "summary", "reason", "log_bytes",
                              "log_lines", "log_truncated", "cut_lines"}
        assert final["exit"] == 3
        assert final["ended"] == int(final["ended"])
        assert final["log_bytes"] == len(run.log_path.read_bytes())
        assert final["log_truncated"] is False
        assert final["cut_lines"] == []

    def test_a_stale_passed_state_is_recomputed_under_the_lock(self, store):
        """F3: the caller's state was derived before the lock; finalize trusts the fresh one."""
        run = _finalizable(store)
        _write(run, "events", "pytest\n")
        _write(run, "exit", "3")
        final = testruns.finalize(run, state_=testruns.State(testruns.STATE_LOST))
        assert final.name == testruns.STATE_FINISHED
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_run_that_is_live_again_is_not_finalized(self, store, monkeypatch):
        """F3: under the lock a running container wins over the stale passed state."""
        monkeypatch.setattr(testruns, "probe_container",
                            lambda container: testruns.Probe(testruns.PROBE_RUNNING))
        run = _finalizable(store)
        _write(run, "exit", "0")
        _write(run, "log", "x\n")
        result = testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert result.name == testruns.STATE_RUNNING
        assert testruns.read_final(run) is None
        assert run.env_path.exists() and (run.out / "log").exists()

    def test_the_probe_runs_before_the_files_are_read(self, store, monkeypatch):
        """F3: the trap runs and exits during the probe; its files must still be seen."""
        run = _finalizable(store)
        _write(run, "events", "pytest\n")
        _write(run, "exit", "1")

        def probe(container):
            _write(run, "events", "pytest\ndeadline\n")
            _write(run, "exit", "124")
            return testruns.Probe(testruns.PROBE_GONE)

        monkeypatch.setattr(testruns, "probe_container", probe)
        assert testruns.state(run).name == testruns.STATE_TIMED_OUT

    def test_the_log_is_kept_up_to_the_cap_and_marked_truncated(self, store, conf):
        """#2: `head -c` stops at exactly the cap and appends `log_limit`, so the raw log is never
        longer than the cap; `log_truncated` comes from that event, not from the raw size."""
        conf["TESTS_LOG_MAX_BYTES"] = "100"
        run = _finalizable(store)
        _write(run, "events", "pytest\nlog_limit\n")
        _write(run, "log", "line\n" * 20)  # exactly the cap, as `head -c` leaves it
        testruns.finalize(run, state_=testruns.State(testruns.STATE_LOG_LIMIT))
        final = testruns.read_final(run)
        assert final["log_truncated"] is True
        assert final["log_bytes"] == final["log_lines"] * len(b"line\n") == 100
        assert run.log_path.read_bytes() == b"line\n" * 20

    def test_a_raw_log_at_the_cap_is_truncated_without_the_event(self, store, conf):
        """#2: a raw log at least as long as the cap is capped even when the event is missing."""
        conf["TESTS_LOG_MAX_BYTES"] = "20"
        run = _finalizable(store)
        _write(run, "log", "line\n" * 4)  # exactly the 20-byte cap, no `log_limit` event
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert testruns.read_final(run)["log_truncated"] is True

    def test_a_line_over_one_mib_is_cut(self, store):
        """F5: a single raw line over 1 MiB is kept only up to the line cap; the cut line number
        is recorded for `log` pages (#7)."""
        run = _finalizable(store)
        _write(run, "log", b" " * (testruns._RAW_LINE_MAX + 5000) + b"\nafter\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        final = testruns.read_final(run)
        assert final["log_lines"] == 2
        masked = run.log_path.read_bytes()
        assert masked.startswith(b" " * testruns._RAW_LINE_MAX + b"\n")
        assert masked.endswith(b"after\n")
        assert final["log_truncated"] is False  # the total cap was not reached
        assert final["cut_lines"] == [1]

    def test_a_newline_free_log_is_read_bounded(self, store, conf, monkeypatch):
        """F5: never ask a newline-free file for more than the bounded chunk size."""
        conf["TESTS_LOG_MAX_BYTES"] = str(testruns._RAW_LINE_MAX)
        run = _finalizable(store)
        _write(run, "log", b" " * (testruns._RAW_LINE_MAX + 4096))
        sizes: list[int] = []

        class Recording:
            def __init__(self, file):
                self._file = file

            def readline(self, size=-1):
                sizes.append(size)
                return self._file.readline(size)

            def read(self, size=-1):
                sizes.append(size)
                return self._file.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._file.close()

        real_open = testruns._open_out

        def open_(target, name):
            file = real_open(target, name)
            return None if file is None else Recording(file)

        monkeypatch.setattr(testruns, "_open_out", open_)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert testruns.read_final(run)["log_truncated"] is True
        assert max(sizes) <= testruns._RAW_LINE_MAX
        assert len(run.log_path.read_bytes()) == testruns._RAW_LINE_MAX

    def test_a_literal_across_the_line_cut_is_not_left_in_part(self, store):
        """#8: the 1 MiB line cut must not split a `.env` value from its tail."""
        secret = b"supersecretvalue"
        run = _finalizable(store, env_file="/nonexistent/.env")
        _write(run, "log", b"x" * ((1 << 20) - 8) + secret + b"tail\n"
                          b"after " + secret + b"\n")
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        data = run.log_path.read_bytes()
        final = testruns.read_final(run)
        assert b"supersec" not in data and secret not in data
        assert data.split(b"\n")[1] == b"after <redacted:env>"
        assert final["cut_lines"] == [1]
        assert final["log_lines"] == 2

    def test_a_literal_across_the_total_cap_is_not_left_in_part(self, store, conf):
        """#8: the raw log and the total cap can both end in the middle of a value; its prefix
        is dropped, never written."""
        conf["TESTS_LOG_MAX_BYTES"] = "100"
        secret = b"supersecretvalue"
        run = _finalizable(store, env_file="/nonexistent/.env")
        _write(run, "log", b"a" * 50 + b"\n" + b"b" * 41 + secret[:8])
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert run.log_path.read_bytes() == b"a" * 50 + b"\n" + b"b" * 41

    def test_a_bad_log_max_setting_does_not_block_finalize(self, store, conf, capfd):
        """#9/#17: finalize must not fail on a bad `TESTS_LOG_MAX_BYTES`, or the raw log and the
        `.env` copy would stay behind forever; it warns once and uses the default cap."""
        conf["TESTS_LOG_MAX_BYTES"] = "32M"
        run = _finalizable(store, env_file="/nonexistent/.env")
        _write(run, "log", "x\n")
        result = testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        assert result.name == testruns.STATE_FINISHED
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED
        assert not run.env_path.exists() and not run.out.exists()
        err = capfd.readouterr().err
        assert err.count("TESTS_LOG_MAX_BYTES") == 1
        assert str(testruns._LOG_MAX_DEFAULT) in err

    def test_log_max_bytes_is_strict_for_start_validation(self, store, conf, capfd):
        """#9: the action validates a start with the strict parser; the lenient one is for
        finalize only."""
        conf["TESTS_LOG_MAX_BYTES"] = "32M"
        with pytest.raises(HostError):
            testruns.log_max_bytes()
        assert testruns.log_max_bytes_lenient() == testruns._LOG_MAX_DEFAULT
        assert "TESTS_LOG_MAX_BYTES" in capfd.readouterr().err


_SWEEP_DOCKER = r"""
dir="$FAKE_DOCKER_DIR"
cmd="$1"; shift
case "$cmd" in
  inspect)
    name=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -f|--format) shift 2 ;;
        *) name="$1"; shift ;;
      esac
    done
    if [ -e "$dir/missing-$name" ]; then
      printf 'Error: No such object: %s\n' "$name" >&2
      exit 1
    fi
    if [ -e "$dir/unknown-$name" ]; then
      printf 'Cannot connect to the Docker daemon\n' >&2
      exit 1
    fi
    if [ -e "$dir/running-$name" ]; then printf 'true\n'; else printf 'false\n'; fi
    ;;
  rm)
    name=""
    for arg in "$@"; do case "$arg" in -f|--force) ;; *) name="$arg" ;; esac; done
    printf '%s\n' "$*" >> "$dir/rm.log"
    rm -f "$dir/running-$name"
    : > "$dir/missing-$name"
    ;;
  exec)
    printf '%s\n' "$*" >> "$dir/exec.log"
    exit "${FAKE_EXEC_RC:-0}"
    ;;
  ps)
    cat "$dir/ps.txt" 2>/dev/null || true
    ;;
esac
"""


class _Docker:
    """A fake docker: per-name running/missing/unknown state files, a `rm` log and `ps` output.
    `rm -f` turns a running container into a missing one, as the real one removes it."""

    def __init__(self, base: Path) -> None:
        self.dir = base / "docker-state"
        self.dir.mkdir(exist_ok=True)

    def running(self, name: str) -> None:
        (self.dir / f"running-{name}").write_text("")

    def missing(self, name: str) -> None:
        (self.dir / f"missing-{name}").write_text("")

    def unknown(self, name: str) -> None:
        (self.dir / f"unknown-{name}").write_text("")

    def stopped(self, name: str) -> None:
        """A container that exists but does not run: a clean `false`."""
        for prefix in ("running", "missing", "unknown"):
            (self.dir / f"{prefix}-{name}").unlink(missing_ok=True)

    def strays(self, lines: list[str]) -> None:
        (self.dir / "ps.txt").write_text("\n".join(lines) + "\n")

    def rm_calls(self) -> list[str]:
        try:
            return (self.dir / "rm.log").read_text().splitlines()
        except OSError:
            return []

    def exec_calls(self) -> list[str]:
        try:
            return (self.dir / "exec.log").read_text().splitlines()
        except OSError:
            return []


@pytest.fixture
def docker(tmp_path: Path, monkeypatch) -> _Docker:
    _fakebin(tmp_path, monkeypatch, docker=_SWEEP_DOCKER)
    state = _Docker(tmp_path)
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(state.dir))
    return state


class TestSweep:
    """Design §5.9 and the §4.4 budget: finalize gone runs, stop overdue ones, cancel orphans,
    apply retention and remove strays, each run under a non-blocking lock and never fatally."""

    def test_a_gone_run_is_finalized(self, store, docker):
        run = _ended_run(store)
        docker.missing(run.container)
        testruns.sweep(budget=None)
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_run_with_an_unknown_probe_is_skipped_with_one_warning(self, store, docker, capfd):
        run = _ended_run(store)
        docker.unknown(run.container)
        testruns.sweep(budget=None)
        assert testruns.read_final(run) is None
        assert testruns.read_cancel(run) is None
        assert capfd.readouterr().err.count("docker inspect failed") == 1

    def test_an_overdue_running_run_is_cancelled_and_finalized(self, store, docker):
        run = _ended_run(store, max_runtime=600)
        meta = testruns.read_meta(run)
        meta["deadline"] = int(time.time()) - 1000
        testruns.write_meta(run, meta)
        docker.running(run.container)
        testruns.sweep(budget=None)
        assert testruns.read_cancel(run)["reason"] == "overdue"
        assert testruns.read_final(run)["state"] == testruns.STATE_TIMED_OUT
        assert any(run.container in call for call in docker.rm_calls())

    @pytest.mark.parametrize(("caller_kind", "session_state", "cancelled"), [
        pytest.param("ticket", "missing", True, id="session-removed"),
        pytest.param("ticket", "stopped", False, id="session-stopped"),
        pytest.param("ticket", "running", False, id="session-running"),
        pytest.param("ticket", "unknown", False, id="session-probe-unknown"),
        pytest.param("host", "missing", False, id="host-route-exempt"),
    ])
    def test_the_orphan_rule(self, store, docker, caller_kind, session_state, cancelled):
        run = _ended_run(store, caller_kind=caller_kind)
        docker.running(run.container)
        getattr(docker, session_state)(run.session)
        testruns.sweep(budget=None)
        if cancelled:
            assert testruns.read_cancel(run)["reason"] == "orphan"
            assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED
            assert any(run.container in call for call in docker.rm_calls())
        else:
            assert testruns.read_cancel(run) is None
            assert testruns.read_final(run) is None

    def test_retention_removes_only_old_finalized_runs(self, store, docker):
        old = _make_run(store, "260101-000001-aaaa")
        testruns.write_final(old, {"state": testruns.STATE_FINISHED, "exit": 0,
                                   "ended": int(time.time()) - 4 * 86400})
        new = _make_run(store, "260101-000002-bbbb")
        testruns.write_final(new, {"state": testruns.STATE_FINISHED, "exit": 0,
                                   "ended": int(time.time())})
        testruns.sweep(budget=None)
        assert not old.directory.exists()
        assert new.directory.exists()
        assert (store / "t.x").is_dir()

    def test_retention_without_an_argument_reads_keep_days(self, store):
        old = _make_run(store, "260101-000003-cccc")
        testruns.write_final(old, {"state": testruns.STATE_FINISHED, "exit": 0,
                                   "ended": int(time.time()) - 4 * 86400})
        new = _make_run(store, "260101-000004-dddd")
        testruns.write_final(new, {"state": testruns.STATE_FINISHED, "exit": 0,
                                   "ended": int(time.time())})
        assert testruns.retention(old) is True
        assert testruns.retention(new) is False
        assert not old.directory.exists()
        assert new.directory.exists()

    def test_a_busy_run_lock_is_skipped(self, store, docker):
        run = _ended_run(store)
        docker.missing(run.container)
        with open(run.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            testruns.sweep(budget=None)
        assert testruns.read_final(run) is None

    def test_a_run_being_started_is_not_swept(self, store, docker):
        run = _ended_run(store, launched=False, events="", exit_=None)
        docker.missing(run.container)
        with open(run.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            testruns.sweep(budget=None)
        assert testruns.read_final(run) is None

    def test_a_busy_sweep_lock_skips_the_whole_sweep(self, store, docker):
        run = _ended_run(store)
        docker.missing(run.container)
        with open(store / ".sweep.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            testruns.sweep(budget=None)
        assert testruns.read_final(run) is None

    @pytest.mark.parametrize(("present", "removed"), [
        pytest.param(False, True, id="run-dir-gone"),
        pytest.param(True, False, id="run-dir-present"),
    ])
    def test_a_stray_container_is_removed_when_its_run_dir_is_gone(self, store, docker, present, removed):
        stray_id = "260101-000000-abcd"
        if present:
            run = _ended_run(store, stray_id)  # finalizes as finished, so it is never removed
            docker.missing(run.container)
        docker.strays([f"t.x {stray_id} {testruns.runs_root_label(store)} cld_rt_t.x_{stray_id}"])
        testruns.sweep(budget=None)
        assert any(f"cld_rt_t.x_{stray_id}" in call for call in docker.rm_calls()) is removed

    def test_a_stray_container_of_another_runs_root_is_kept(self, store, docker):
        """F14: the label pins a stray to this broker's runs root."""
        stray_id = "260101-000000-abcd"
        docker.strays([f"t.x {stray_id} deadbeefdeadbeef cld_rt_t.x_{stray_id}"])
        testruns.sweep(budget=None)
        assert docker.rm_calls() == []

    def test_a_failing_docker_is_harmless(self, store, monkeypatch, capfd):
        run = _ended_run(store)

        def failing(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 1, b"", b"")

        monkeypatch.setattr(testruns.host, "capture", failing)
        testruns.sweep(budget=None)
        assert testruns.read_final(run) is None
        assert "docker inspect failed" in capfd.readouterr().err

    def test_the_sweep_starts_no_new_item_after_the_budget(self, store, docker, monkeypatch):
        first = _ended_run(store, "260101-000001-aaaa")
        second = _ended_run(store, "260101-000002-bbbb")
        docker.missing(first.container)
        docker.missing(second.container)
        ticks = [0, 0, 0, 0, 100]

        def clock() -> float:
            return ticks.pop(0) if ticks else 100.0

        monkeypatch.setattr(testruns.time, "monotonic", clock)
        testruns.sweep()
        assert testruns.read_final(first) is not None
        assert testruns.read_final(second) is None

    def test_announce_prints_one_line_per_reaped_item(self, store, docker, capfd):
        run = _ended_run(store)
        docker.missing(run.container)
        testruns.sweep(announce=True, budget=None)
        err = capfd.readouterr().err
        assert err.count(f"{run.session}/{run.id}") == 1
        assert "finalized" in err

    def test_the_sweep_removes_a_stale_staging_dir(self, store, docker):
        """#14: a `.new-<id>` older than a few minutes was left by a dead start; a fresh one is a
        start in progress and stays."""
        session = store / "t.x"
        session.mkdir(mode=0o700, exist_ok=True)
        stale = session / ".new-260101-000000-aaaa"
        stale.mkdir(mode=0o700)
        fresh = session / ".new-260101-000000-bbbb"
        fresh.mkdir(mode=0o700)
        old = time.time() - 3600
        os.utime(stale, (old, old))
        testruns.sweep(budget=None)
        assert not stale.exists() and fresh.exists()

    def test_a_user_cancel_is_not_overwritten_by_overdue(self, store, docker):
        """#6: the overdue backstop keeps an existing user `cancel.json`, so the run is
        `cancelled`, not `timed_out`."""
        run = _ended_run(store, max_runtime=600)
        meta = testruns.read_meta(run)
        meta["deadline"] = int(time.time()) - 1000
        testruns.write_meta(run, meta)
        testruns.write_cancel(run, {"requested_at": int(time.time()), "reason": "user"})
        docker.running(run.container)
        testruns.sweep(budget=None)
        assert testruns.read_cancel(run)["reason"] == "user"
        final = testruns.read_final(run)
        assert final["state"] == testruns.STATE_CANCELLED
        assert final["reason"] == "user"

    def test_another_sessions_messages_go_to_the_request_log(
            self, store, docker, tmp_path, conf, capfd):
        """#7: a message about another session's run names its id and host paths, so it goes to
        the request log; the caller's own run still prints on its stderr."""
        conf["REQUEST_LOG"] = str(tmp_path / "requests.log")
        other_repo = tmp_path / "other-repo"
        other_repo.mkdir()
        (other_repo / ".env").symlink_to(tmp_path / "missing.env")  # a link is refused
        long_line = b"y" * (testruns._RAW_LINE_MAX + 10) + b"\n"
        other = _ended_run(store, "260101-000001-aaaa", "t.other",
                           env_file=f"{other_repo}/.env", repo=str(other_repo))
        _write(other, "log", long_line)
        docker.missing(other.container)
        mine = _ended_run(store, "260101-000002-bbbb", "t.x")
        _write(mine, "log", long_line)
        docker.missing(mine.container)
        testruns.sweep(budget=None, caller="t.x")
        err = capfd.readouterr().err
        log = (tmp_path / "requests.log").read_text()
        assert "other-repo" not in err
        assert "other-repo" in log
        assert "line 1 cut at 1 MiB" in err  # the caller's own run stays on its stderr

    def test_the_host_route_prints_another_sessions_messages(self, store, docker, tmp_path, conf, capfd):
        """#6: `tests sweep` is the host route (caller None): no session boundary, so another
        session's warning goes to the operator's stderr, not to the request log."""
        conf["REQUEST_LOG"] = str(tmp_path / "requests.log")
        other = _ended_run(store, "260101-000001-aaaa", "t.other")
        docker.unknown(other.container)
        testruns.sweep(budget=None, caller=None)
        assert "docker inspect failed" in capfd.readouterr().err
        assert not (tmp_path / "requests.log").exists()

    @pytest.mark.parametrize(("launched", "events", "exit_", "expected", "removed"), [
        pytest.param(False, "", None, testruns.STATE_LOST, True, id="unlaunched-created"),
        pytest.param(True, "", None, testruns.STATE_LOST, True, id="launched-lost"),
        pytest.param(True, "pytest\n", "0", testruns.STATE_FINISHED, False, id="finished"),
    ])
    def test_finalize_removes_the_container_only_of_an_unlaunched_or_lost_run(
            self, store, docker, launched, events, exit_, expected, removed):
        """#10: a start that died in `docker run` leaves a `created` container the stray sweep
        skips (its run dir exists); finalize removes it, but never a finished run's container."""
        run = _ended_run(store, launched=launched, events=events, exit_=exit_)
        docker.stopped(run.container)
        testruns.sweep(budget=None)
        assert testruns.read_final(run)["state"] == expected
        assert any(run.container in call for call in docker.rm_calls()) is removed

    def test_the_sweep_leaves_a_large_finalize_that_does_not_fit_the_budget(
            self, store, docker, monkeypatch):
        """#15: a request's sweep skips a finalize that would overrun its remaining budget; the
        raw log stays for the next request."""
        run = _ended_run(store)
        _write(run, "log", b"y" * 8_000_000)  # 8 MiB at 256 KiB/s needs 32 s
        docker.missing(run.container)
        monkeypatch.setattr(testruns.time, "monotonic", lambda: 0.9)
        testruns.sweep(budget=1.0)
        assert testruns.read_final(run) is None
        assert (run.out / "log").exists()

    def test_the_host_route_never_skips_a_large_finalize(self, store, docker, monkeypatch):
        """#15: `tests sweep` has no budget, so it never leaves a finalize behind."""
        run = _ended_run(store)
        _write(run, "log", b"y" * 8_000_000)
        docker.missing(run.container)
        monkeypatch.setattr(testruns.time, "monotonic", lambda: 0.9)
        testruns.sweep(budget=None)
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    @pytest.mark.parametrize("reason", ["overdue", "orphan"])
    def test_a_cancel_path_removes_the_container_but_defers_a_finalize_that_does_not_fit(
            self, store, docker, reason):
        """#3: the overdue and orphan paths still `rm -f` at once, but a raw log too large for
        the budget is left for a later request's finalize."""
        run = _ended_run(store, max_runtime=600)
        _write(run, "log", b"y" * 8_000_000)  # 8 MiB needs 32 s at 256 KiB/s
        docker.running(run.container)
        if reason == "overdue":
            meta = testruns.read_meta(run)
            meta["deadline"] = int(time.time()) - 1000
            testruns.write_meta(run, meta)
        else:
            docker.missing(run.session)
        testruns.sweep(budget=0.5)
        assert testruns.read_cancel(run)["reason"] == reason
        assert any(run.container in call for call in docker.rm_calls())
        assert testruns.read_final(run) is None
        assert (run.out / "log").exists()


class TestSweepRobustness:
    """F7, F8, F15, F20, F23: a sweep and the retention path never abort the whole store."""

    def test_a_deep_tree_is_removed_without_recursion(self, store):
        run = _make_run(store)
        deep = run.out
        for _ in range(600):
            deep = deep / "d"
        os.makedirs(deep)
        assert testruns._remove_tree(run.out) is None
        assert not run.out.exists()

    def test_a_deep_tree_does_not_abort_the_sweep_for_other_runs(self, store, docker):
        deep_run = _ended_run(store, "260101-000001-aaaa")
        deep = deep_run.out
        for _ in range(600):
            deep = deep / "d"
        os.makedirs(deep)
        docker.missing(deep_run.container)
        other = _ended_run(store, "260101-000002-bbbb")
        docker.missing(other.container)
        testruns.sweep(budget=None)
        assert testruns.read_final(deep_run)["state"] == testruns.STATE_FINISHED
        assert testruns.read_final(other)["state"] == testruns.STATE_FINISHED

    def test_an_exception_in_one_run_does_not_abort_the_sweep(self, store, docker, monkeypatch):
        first = _ended_run(store, "260101-000001-aaaa")
        second = _ended_run(store, "260101-000002-bbbb")
        docker.missing(first.container)
        docker.missing(second.container)
        real = testruns._sweep_run

        def sweep_run(run, **kwargs):
            if run.id == first.id:
                raise RecursionError("a deep tree")
            return real(run, **kwargs)

        monkeypatch.setattr(testruns, "_sweep_run", sweep_run)
        testruns.sweep(budget=None)
        assert testruns.read_final(first) is None
        assert testruns.read_final(second)["state"] == testruns.STATE_FINISHED

    def test_an_exception_in_one_session_does_not_abort_the_sweep(self, store, docker, monkeypatch, capfd):
        (store / "bad").mkdir(mode=0o700)
        good = _ended_run(store)
        docker.missing(good.container)
        real = testruns.runs

        def runs(session, root=None):
            if session == "bad":
                raise RuntimeError("boom")
            return real(session, root)

        monkeypatch.setattr(testruns, "runs", runs)
        testruns.sweep(budget=None)
        assert "sweep bad: boom" in capfd.readouterr().err
        assert testruns.read_final(good)["state"] == testruns.STATE_FINISHED

    def test_a_dotdot_session_dir_is_not_a_session(self, store, docker):
        """F23: `_sessions` uses the same rule as `_session_dir`, so the sweep never sees it."""
        (store / "a..b").mkdir(mode=0o700)
        good = _ended_run(store)
        docker.missing(good.container)
        testruns.sweep(budget=None)
        assert "a..b" not in testruns._sessions(store)
        assert testruns.read_final(good)["state"] == testruns.STATE_FINISHED

    def test_request_stop_reports_whether_the_signal_was_delivered(self, store, docker, monkeypatch):
        run = _make_run(store)
        monkeypatch.setenv("FAKE_EXEC_RC", "0")
        assert testruns.request_stop(run) is True
        assert run.container in docker.exec_calls()[0]
        monkeypatch.setenv("FAKE_EXEC_RC", "1")
        assert testruns.request_stop(run) is False

    def test_a_stale_cancelling_run_is_retried_then_removed(self, store, docker):
        """F8: a sweep finishes a cancel whose client disappeared mid-way."""
        run = _ended_run(store)
        docker.running(run.container)
        requested = int(time.time()) - 10
        testruns.write_cancel(run, {"requested_at": requested, "reason": "user"})
        testruns.sweep(budget=None)
        assert len(docker.exec_calls()) == 1
        assert testruns.read_final(run) is None  # SIGINT delivered; still running
        requested = int(time.time()) - 100
        testruns.write_cancel(run, {"requested_at": requested, "reason": "user"})
        testruns.sweep(budget=None)
        assert any(run.container in call for call in docker.rm_calls())
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED

    def test_a_cancelling_run_is_sigint_retried_only_once(self, store, docker):
        """#13: `timeout` relays only the first SIGINT, so the sweep sends the retry once."""
        run = _ended_run(store)
        docker.running(run.container)
        testruns.write_cancel(run, {"requested_at": int(time.time()) - 10, "reason": "user"})
        testruns.sweep(budget=None)
        testruns.sweep(budget=None)
        assert len(docker.exec_calls()) == 1

    def test_a_cancelling_run_without_a_pid_is_removed_at_once(self, store, docker, monkeypatch):
        """#13: a SIGINT that cannot be delivered (no pid file, exec failed) removes the
        container at once instead of waiting out the grace."""
        run = _ended_run(store)
        docker.running(run.container)
        testruns.write_cancel(run, {"requested_at": int(time.time()) - 10, "reason": "user"})
        monkeypatch.setenv("FAKE_EXEC_RC", "1")
        testruns.sweep(budget=None)
        assert len(docker.exec_calls()) == 1
        assert any(run.container in call for call in docker.rm_calls())
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED

    def test_a_fresh_cancelling_run_is_left_alone(self, store, docker):
        run = _ended_run(store)
        docker.running(run.container)
        testruns.write_cancel(run, {"requested_at": int(time.time()), "reason": "user"})
        testruns.sweep(budget=None)
        assert docker.exec_calls() == [] and docker.rm_calls() == []
        assert testruns.read_final(run) is None

    def test_a_failed_rm_does_not_finalize_a_running_cancel(self, store, docker, monkeypatch, capfd):
        """F8: rm failed and the container still runs -- leave it `cancelling`."""
        run = _ended_run(store, caller_kind="ticket")
        docker.running(run.container)
        docker.missing(run.session)
        monkeypatch.setattr(testruns.host, "rm_container", lambda name: False)
        testruns.sweep(budget=None)
        assert testruns.read_final(run) is None
        assert testruns.read_cancel(run)["reason"] == "orphan"
        assert "still runs" in capfd.readouterr().err

    def test_keep_days_must_be_at_least_one(self, store, conf):
        """F15: retention below one day is a host config error."""
        conf["TESTS_KEEP_DAYS"] = "0"
        with pytest.raises(HostError):
            testruns.keep_days()
        conf["TESTS_KEEP_DAYS"] = "1"
        assert testruns.keep_days() == 1

    def test_cancel_grace_must_be_at_least_one(self, store, conf):
        """#13: a zero grace SIGKILLs at once and makes the sweep backstop immediate."""
        conf["TESTS_CANCEL_GRACE"] = "0"
        with pytest.raises(HostError):
            testruns.cancel_grace()
        conf["TESTS_CANCEL_GRACE"] = "1"
        assert testruns.cancel_grace() == 1

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
    def test_an_uncreatable_runs_root_is_a_host_error(self, tmp_path, conf, capfd):
        """#20: a runs root that cannot be created is a `HostError`, and a sweep that meets it
        warns instead of raising."""
        readonly = tmp_path / "ro"
        readonly.mkdir()
        readonly.chmod(0o500)
        try:
            conf["TESTS_RUNS_ROOT"] = str(readonly / "runs")
            with pytest.raises(HostError):
                testruns.runs_root()
            testruns.sweep()  # never raises
            assert "sweep" in capfd.readouterr().err
        finally:
            readonly.chmod(0o700)

    def test_two_json_writers_do_not_collide(self, store, monkeypatch):
        """F20: each writer uses its own temp file, so a nested write cannot corrupt the other."""
        run = _make_run(store)
        real_dump = testruns.json.dump
        calls = {"n": 0}

        def dump(data, file, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                testruns.write_cancel(run, {"requested_at": 2, "reason": "orphan"})
            return real_dump(data, file, *args, **kwargs)

        monkeypatch.setattr(testruns.json, "dump", dump)
        testruns.write_cancel(run, {"requested_at": 1, "reason": "user"})
        assert testruns.read_cancel(run) is not None
        assert list(run.directory.glob("cancel.json.*")) == []
