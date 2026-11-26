"""The run-tests and tests actions (design 10.1: TestDispatchRunTests, TestStartLocking, TestLastFailed,
TestTestsOps, plus the host-only sweep). Fake `docker` and `jj` live on PATH; every case drives
`core.handle` either over the host route or the ssh route.
"""

from __future__ import annotations

import io
import json
import os
import socket
import time
from pathlib import Path
from typing import NamedTuple

import pytest

from cld_broker import caller, contract, core, host, output, secrets, store, testplan, testruns
from cld_broker.actions import run_tests as run_tests_action
from cld_broker.actions.run_tests import ACTION as RUN_TESTS_ACTION
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _fakebin, _make_store, _mount_specs, _write_cld_config, conf, host_jj_version,
    runner_image_jj, stage,
)

REGISTRY = {action.name: action for action in RUN_TESTS_ACTION}

RUN_ID_A = "260101-000001-aaaa"
RUN_ID_B = "260101-000002-bbbb"
RUN_ID_C = "260101-000003-cccc"

META = {
    "caller_kind": "ticket", "repo": "/host/repo", "repo_name": "repo", "revision": "abc123",
    "argv": [], "lf_source": None, "max_runtime": 600,
    "env_file": "/host/repo/.env", "image_id": "sha256:img",
}

_DOCKER = r"""
dir="$FAKE_DOCKER_DIR"
cmd="$1"; shift
case "$cmd" in
  inspect)
    fmt=""; name=""
    while [ $# -gt 0 ]; do
      case "$1" in -f|--format) fmt="$2"; shift 2 ;; *) name="$1"; shift ;; esac
    done
    case "$fmt" in
      *org.cld.runtests-api*) printf '%s\n' "${FAKE_RUNTESTS_API:-2}"; exit 0 ;;
      *org.cld.jj-version*) printf '%s\n' "${FAKE_JJ_VERSION:-0.45.1}"; exit 0 ;;
      *org.cld.kind*) printf '%s\n' "${FAKE_KIND:-}"; exit 0 ;;
      *org.cld.repo-root*) printf '%s\n' "${FAKE_REPO_ROOT:-}"; exit 0 ;;
      *.Mounts*) printf '%s' "${FAKE_AGENT:-}"; exit 0 ;;
      *range*) printf '%s' "${FAKE_LABELS:-}"; exit 0 ;;
    esac
    if [ -e "$dir/missing-$name" ]; then printf 'Error: No such object: %s\n' "$name" >&2; exit 1; fi
    if [ -e "$dir/unknown-$name" ]; then printf 'Cannot connect to the Docker daemon\n' >&2; exit 1; fi
    if [ -e "$dir/running-$name" ]; then printf 'true\n'; else printf 'false\n'; fi
    ;;
  image)
    sub="$1"; [ $# -gt 0 ] && shift
    fmt=""; name=""
    while [ $# -gt 0 ]; do
      case "$1" in -f|--format) fmt="$2"; shift 2 ;; *) name="$1"; shift ;; esac
    done
    if [ "$sub" = "inspect" ]; then
      if [ -n "${FAKE_IMAGE_ERR:-}" ]; then
        printf '%s\n' "$FAKE_IMAGE_ERR" >&2; exit 1
      fi
      if [ -e "$dir/missing-image-$name" ]; then
        printf 'Error: No such image: %s\n' "$name" >&2; exit 1
      fi
      case "$fmt" in
        *org.cld.runtests-api*) printf '%s\n' "${FAKE_RUNTESTS_API:-2}" ;;
        *) printf '%s\n' "${FAKE_IMAGE_ID:-sha256:img123}" ;;
      esac
      exit 0
    fi
    printf '%s\n' "${FAKE_IMAGE_ID:-sha256:img123}"
    ;;
  run)
    printf '%s\n' "$@" >> "$dir/run.log"
    name=""; prev=""
    for arg in "$@"; do [ "$prev" = "--name" ] && name="$arg"; prev="$arg"; done
    : > "$dir/running-$name"
    if [ -n "${FAKE_LOCK_ROOT:-}" ]; then
      lock=$(ls -d "$FAKE_LOCK_ROOT"/*/*/*/.lock 2>/dev/null | head -1)
      if [ -n "$lock" ] && command -v flock >/dev/null && flock -n "$lock" true; then
        printf 'run lock was not held\n' >&2; exit 9
      fi
    fi
    [ -n "${FAKE_RUN_HOOK:-}" ] && eval "$FAKE_RUN_HOOK"
    [ -n "${FAKE_RUN_FAIL:-}" ] && exit 1
    echo containerid
    ;;
  rm)
    name=""
    for arg in "$@"; do case "$arg" in -f|--force) ;; *) name="$arg" ;; esac; done
    printf '%s\n' "$*" >> "$dir/rm.log"
    rm -f "$dir/running-$name"; : > "$dir/missing-$name"
    ;;
  exec)
    printf '%s\n' "$*" >> "$dir/exec.log"
    [ -n "${FAKE_EXEC_HOOK:-}" ] && eval "$FAKE_EXEC_HOOK"
    ;;
  ps) cat "$dir/ps.txt" 2>/dev/null || true ;;
esac
"""

_JJ = r"""
[ "${1:-}" != --version ] || { echo "jj 0.45.1"; exit 0; }
printf '%s\n' "$*" >> "${FAKE_JJ_LOG:-/dev/null}"
case " $* " in
  *"if(conflict"*) printf '%s' "${FAKE_JJ_CONFLICT:-}"; exit 0 ;;
esac
echo rev123
"""


class Result(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


def _ssh(action: str, session: str, repo_selector: str, argv: list[str], capfd) -> Result:
    body = {"v": 1, "action": action, "repo": repo_selector, "args": argv}
    env = {"SSH_ORIGINAL_COMMAND": "request", "CLD_BROKER_SESSION": session}
    code = core.handle([], env, io.BytesIO(json.dumps(body).encode()))
    out, err = capfd.readouterr()
    return Result(code, out, err)


def _host(argv: list[str], capfd) -> Result:
    code = core.handle(argv, {}, io.BytesIO(b""))
    out, err = capfd.readouterr()
    return Result(code, out, err)


class Fake:
    """The fake docker's state: per-name running/missing/unknown files, logs and `ps` output."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "docker-state"
        self.dir.mkdir(exist_ok=True)
        self.runs_root = tmp_path / "runs"

    def running(self, name: str) -> None:
        (self.dir / f"running-{name}").write_text("")

    def missing(self, name: str) -> None:
        (self.dir / f"missing-{name}").write_text("")

    def unknown(self, name: str) -> None:
        (self.dir / f"unknown-{name}").write_text("")

    def missing_image(self, name: str) -> None:
        (self.dir / f"missing-image-{name}").write_text("")

    def _lines(self, name: str) -> list[str]:
        try:
            return (self.dir / name).read_text().splitlines()
        except OSError:
            return []

    def last_run(self) -> list[str]:
        lines = self._lines("run.log")
        start = max((index for index, line in enumerate(lines) if line == "--detach"), default=len(lines))
        return lines[start:]

    def rm_calls(self) -> list[str]:
        return self._lines("rm.log")

    def exec_calls(self) -> list[str]:
        return self._lines("exec.log")


def _broker(tmp_path: Path, monkeypatch, conf, *, kind: str = "task-agent",
            repo_root: str = "", labels: str = "", image_api: str = "2") -> Fake:
    conf.update({"REQUEST_LOG": str(tmp_path / "requests.log"),
                 "SECRETS_STAGE_DIR": str(tmp_path / "stage"),
                 "VENV_CACHE_ROOT": "",
                 "TESTS_RUNS_ROOT": str(tmp_path / "runs"),
                 "RUNTESTS_IMAGE": "runtests:latest"})
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(core, "REGISTRY", REGISTRY)
    monkeypatch.setattr(store, "_host_jj_version", lambda: "jj 0.45.1")
    monkeypatch.setenv("FAKE_KIND", kind)
    monkeypatch.setenv("FAKE_REPO_ROOT", repo_root)
    monkeypatch.setenv("FAKE_LABELS", labels)
    monkeypatch.setenv("FAKE_RUNTESTS_API", image_api)
    _fakebin(tmp_path, monkeypatch, docker=_DOCKER, jj=_JJ)
    fake = Fake(tmp_path)
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(fake.dir))
    monkeypatch.setenv("FAKE_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
    monkeypatch.setattr(caller, "container_state", lambda name: caller.ContainerState(
        True, os.environ.get("FAKE_KIND", ""), os.environ.get("FAKE_REPO_ROOT", "")))
    return fake


def _repo(tmp_path: Path, *, env: str | None = "TOKEN=supersecretvalue\n") -> Path:
    repo = _make_store(tmp_path / "repo")
    (repo / ".cld").mkdir()
    if env is not None:
        (repo / ".env").write_text(env)
    return repo


def _make_run(root: Path, run_id: str = RUN_ID_A, session: str = "t.x") -> testruns.Run:
    run = testruns.Run(session, run_id, root)
    run.directory.mkdir(parents=True, exist_ok=True)
    run.out.mkdir(exist_ok=True)
    return run


def _meta(**overrides: object) -> dict:
    return {"v": 1, "launched": True, "started": int(time.time()), "deadline": int(time.time()) + 600,
            **META, **overrides}


def _finalized(root: Path, run_id: str = RUN_ID_A, session: str = "t.x", *,
               state: str = testruns.STATE_FINISHED, exit_: int | None = 0, log: bytes = b"",
               summary: str = "", lastfailed: str | None = None, log_truncated: bool = False,
               cut_lines: list[int] | None = None, **meta) -> testruns.Run:
    run = _make_run(root, run_id, session)
    testruns.write_meta(run, _meta(**meta))
    if log:
        run.log_path.write_bytes(log)
    if lastfailed is not None:
        run.lastfailed_path.write_text(lastfailed)
    testruns.write_final(run, {
        "state": state, "exit": exit_, "ended": int(time.time()), "summary": summary,
        "reason": "", "log_bytes": len(log), "log_lines": log.count(b"\n"),
        "log_truncated": log_truncated, "cut_lines": cut_lines or [],
    })
    return run


def _live(fake: Fake, root: Path, run_id: str = RUN_ID_A, session: str = "t.x", *,
          events: str = "pytest\n", **meta) -> testruns.Run:
    run = _make_run(root, run_id, session)
    testruns.write_meta(run, _meta(**meta))
    (run.out / "events").write_text(events)
    fake.running(run.container)
    return run


def _request() -> contract.Request:
    """A bare `tests log` request for the log reader helpers (no store lookup, no settle)."""
    return contract.Request(
        caller=caller.CliCaller("cld_host_repo", "/r", "@"), action="tests", op="log",
        repo=None, revision=None, secrets=None, args=[], options={}, flags=frozenset(),
        masker=output.Masker(),
    )


class _Clock:
    """A monotonic clock that only moves when `sleep` is called, so `wait` polls deterministically."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestDispatchRunTests:
    """`run-tests` only starts: the detached `docker run` of design 5.3 and the start block of 4.3."""

    def test_start_returns_at_once_with_the_block(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        _write_cld_config(repo, '[broker]\ntimezone = "Europe/Prague"\n')
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "-x", "tests/unit"], capfd)
        assert result.returncode == 0, result.stderr
        run = testruns.runs("t.x")[-1]
        lines = result.stdout.splitlines()
        assert lines[0] == f"started: {run.id}"
        assert lines[1] == "pytest cwd: .  max runtime: 7200s  revision: rev123"
        assert lines[2] == "pytest args: -x tests/unit"
        assert lines[3] == f"next: cld broker tests wait {run.id}"
        argv = fake.last_run()
        assert argv[:5] == ["--detach", "--rm", "--init", "--name", run.container]
        assert f"org.cld.rt-session=t.x" in argv
        assert f"org.cld.rt-id={run.id}" in argv
        assert any(arg.startswith("org.cld.rt-deadline=") for arg in argv)
        assert f"{testruns.RUNS_ROOT_LABEL}={testruns.runs_root_label()}" in argv
        assert "org.cld.kind" not in " ".join(argv)
        assert f"type=bind,src={run.out},dst=/results" in argv
        assert f"type=bind,src={run.env_path},dst=/secrets/.env,readonly" in argv
        assert "CLD_RT_RESULTS_DIR=/results" in argv
        assert "REVISION=rev123" in argv
        assert argv[-2:] == ["-x", "tests/unit"]
        meta = testruns.read_meta(run)
        assert (meta["revision"], meta["env_file"], meta["launched"]) == ("rev123", f"{repo}/.env", True)
        assert meta["container"] == run.container and meta["image_id"] == "sha256:img123"
        assert "suite" not in meta and "suite_source" not in meta
        # The runner env of design 5.3 step 5, with the deadline matching max_runtime.
        assert "PYTEST_ADDOPTS=--tb=short --disable-warnings -q --maxfail=30" in argv
        assert "POETRY_INSTALL_ARGS=--all-extras --all-groups" in argv
        assert "TZ=Europe/Prague" in argv
        assert "PROJECT_SUBDIR=." in argv
        assert meta["deadline"] == meta["started"] + meta["max_runtime"] == meta["started"] + 7200
        assert f"CLD_RT_DEADLINE={meta['deadline']}" in argv
        assert "CLD_RT_KILL_GRACE=30" in argv
        assert f"CLD_RT_LOG_MAX_BYTES={testruns.log_max_bytes()}" in argv

    def test_the_ssh_route_resolves_the_mounted_repo(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf, kind="task-agent")
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_REPO_ROOT", str(repo))
        result = _ssh("run-tests", "a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        argv = Fake(tmp_path).last_run()
        assert f"type=bind,src={repo}/.jj,dst=/repo/.jj " in " ".join(argv) + " "
        assert f"{repo}:/repo" not in " ".join(argv)
        assert "REVISION=rev123" in argv
        assert argv[-2:] == ["-k", "login"]

    def test_a_ticket_needs_a_repo_selector_when_it_mounts_several(self, tmp_path, monkeypatch, conf, capfd):
        for name in ("lide-api", "diskuze-api"):
            _make_store(tmp_path / name)
        labels = (f"org.cld.repo.lide-api={tmp_path}/lide-api\n"
                  f"org.cld.repo.diskuze-api={tmp_path}/diskuze-api\n")
        _broker(tmp_path, monkeypatch, conf, kind="ticket", labels=labels)
        result = _ssh("run-tests", "t.x", "", [], capfd)
        assert result.returncode == 81
        assert "pass --repo" in result.stderr

    def test_the_venv_cache_is_wired_per_repo(self, tmp_path, monkeypatch, conf, capfd):
        cache = tmp_path / "cache"
        _broker(tmp_path, monkeypatch, conf, kind="task-agent")
        conf["VENV_CACHE_ROOT"] = str(cache)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_REPO_ROOT", str(repo))
        result = _ssh("run-tests", "a.t1.fix", "", [], capfd)
        assert result.returncode == 0, result.stderr
        own = run_tests_action.runner.venv_cache_dir(str(cache), str(repo))
        argv = Fake(tmp_path).last_run()
        assert f"{own}:/cache" in argv
        assert f"{cache}:/cache" not in argv
        assert "VENV_CACHE_IMAGE_ID=sha256:img123" in argv

    def test_the_callers_agent_is_mounted(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf, kind="task-agent")
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_REPO_ROOT", str(repo))
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(tmp_path / "agent.sock"))
            monkeypatch.setenv("FAKE_AGENT", str(tmp_path / "agent.sock"))
            result = _ssh("run-tests", "a.t1.fix", "", [], capfd)
        assert result.returncode == 0, result.stderr
        assert f"{tmp_path}/agent.sock:/run/ssh-agent.sock" in Fake(tmp_path).last_run()

    def test_no_env_means_no_secret_mount(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path, env=None)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 0, result.stderr
        assert "/secrets/.env" not in " ".join(Fake(tmp_path).last_run())

    def test_an_old_image_is_refused(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf, image_api="1")
        repo = _repo(tmp_path)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "predates background runs" in result.stderr
        assert testruns.runs("t.x") == []
        assert Fake(tmp_path).last_run() == []

    def test_a_missing_image_says_it_is_not_built(self, tmp_path, monkeypatch, conf, capfd):
        """A `docker image inspect` failure is a missing image, not an old one (design §8.3)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        fake.missing_image("runtests:latest")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "is not built on the host -- build it with runtests/build.sh" in result.stderr
        assert "predates" not in result.stderr
        assert testruns.runs("t.x") == []
        assert fake.last_run() == []

    def test_a_lowercase_missing_image_says_it_is_not_built(
            self, tmp_path, monkeypatch, conf, capfd):
        """Docker may print the image error in lower case; it still means "not built"."""
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_IMAGE_ERR", "error: no such image: runtests:latest")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "is not built on the host -- build it with runtests/build.sh" in result.stderr
        assert testruns.runs("t.x") == []

    def test_a_docker_failure_that_is_not_a_missing_image_is_a_host_error(
            self, tmp_path, monkeypatch, conf, capfd):
        """#15: only docker's "No such image" means "not built on the host"; a down daemon is a
        host error (82), not a denial (81)."""
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_IMAGE_ERR",
                           "Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 82
        assert "docker image inspect failed" in result.stderr
        assert "not built on the host" not in result.stderr
        assert testruns.runs("t.x") == []

    def test_a_conflicted_revision_is_refused(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_JJ_CONFLICT", "c")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "has conflicts" in result.stderr
        assert testruns.runs("t.x") == []

    @pytest.mark.parametrize("key", ["TESTS_LOG_MAX_BYTES", "TESTS_CANCEL_GRACE"])
    def test_a_bad_broker_conf_value_leaves_no_run_dir(self, tmp_path, monkeypatch, conf, capfd, key):
        _broker(tmp_path, monkeypatch, conf)
        conf[key] = "junk"
        repo = _repo(tmp_path)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 82
        assert key in result.stderr
        assert testruns.runs("t.x") == []
        assert Fake(tmp_path).last_run() == []

    def test_base_settings_warnings_print_once(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        (repo / ".cld" / "config.toml").write_text(
            "[broker]\nbogus = 1\n[broker.tests]\nalso = 2\n")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "-x"], capfd)
        assert result.returncode == 0, result.stderr
        assert result.stderr.count("unknown key bogus in [broker]") == 1
        assert result.stderr.count("unknown key also in [broker.tests]") == 1

    def test_a_refused_cache_flag_is_80_with_no_run_dir_and_no_docker_run(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "--ff"], capfd)
        assert result.returncode == 80
        assert "--ff" in result.stderr and "use --lf" in result.stderr
        assert testruns.runs("t.x") == []
        assert Fake(tmp_path).last_run() == []

    def test_the_cap_refuses_a_third_live_run(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        root = testruns.runs_root()
        live = [_live(fake, root, run_id, "t.x") for run_id in (RUN_ID_A, RUN_ID_B)]
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "2 active test runs" in result.stderr
        assert live[0].id in result.stderr and live[1].id in result.stderr
        assert len(testruns.runs("t.x")) == 2

    def test_a_path_argument_passes_through_and_is_printed(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        _write_cld_config(repo, '[broker]\nproject_dir = "api"\n')
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests",
                        "/workspace/current/api/tests/unit/test_a.py"], capfd)
        assert result.returncode == 0, result.stderr
        assert "pytest cwd: api" in result.stdout
        # The broker never rewrites a pytest argument (user decision 2026-11-27).
        assert "pytest args: /workspace/current/api/tests/unit/test_a.py" in result.stdout
        assert fake.last_run()[-1] == "/workspace/current/api/tests/unit/test_a.py"

    def test_a_ticket_prefix_uses_the_mounted_repo_name(self, tmp_path, monkeypatch, conf, capfd):
        """The workspace is /workspace/<ticket>/<mounted name>, not the host dir's basename."""
        store_dir = _make_store(tmp_path / "lide-repo")
        labels = f"org.cld.repo.lide-api={store_dir}\n"
        _broker(tmp_path, monkeypatch, conf, kind="ticket", labels=labels)
        result = _ssh("run-tests", "t.x", "lide-api",
                      ["/workspace/x/lide-api/tests/unit"], capfd)
        assert result.returncode == 0, result.stderr
        run = testruns.runs("t.x")[-1]
        assert testruns.read_meta(run)["repo_name"] == "lide-api"
        assert Fake(tmp_path).last_run()[-1] == "/workspace/x/lide-api/tests/unit"


class TestStartLocking:
    """The run lock from start to launch, cancel during start, a failed `docker run`, sweep."""

    def test_docker_run_finds_the_run_lock_held(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_LOCK_ROOT", str(tmp_path / "runs"))
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 0, result.stderr

    def test_cancel_before_docker_run_ends_cancelled(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setattr(testruns, "read_cancel", lambda run: {"requested_at": 0, "reason": "user"})
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "cancelled before launch" in result.stderr
        assert fake.last_run() == []
        run = testruns.runs("t.x")[-1]
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED

    def test_cancel_after_docker_run_removes_and_ends_cancelled(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_RUN_HOOK",
                           'printf "{}" > "$(ls -dt "$FAKE_RUNS"/*/*/ | head -1)cancel.json"')
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert "cancelled after launch" in result.stderr
        run = testruns.runs("t.x")[-1]
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED
        # User decision 13: `docker rm -f` at once; no graceful SIGINT/grace dance.
        assert fake.exec_calls() == []
        assert any(run.container in line for line in fake.rm_calls())

    def test_a_failed_docker_run_removes_the_container_and_ends_setup_failed(
            self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_RUN_FAIL", "1")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 82
        run = testruns.runs("t.x")[-1]
        assert testruns.read_final(run)["state"] == testruns.STATE_SETUP_FAILED
        assert any(run.container in line for line in fake.rm_calls())

    def test_a_failed_docker_run_masks_the_whole_stderr_before_the_cut(
            self, tmp_path, monkeypatch, conf, capfd):
        """#8: masking runs on the full stderr, then the 500-character cut: a secret crossing the
        cut must not leave its first characters in `final.json` or the error."""
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)  # .env holds TOKEN=supersecretvalue
        payload = "A" * 490 + "supersecretvalue" + "B" * 100
        monkeypatch.setenv("FAKE_RUN_HOOK", f"printf '%s' '{payload}' >&2")
        monkeypatch.setenv("FAKE_RUN_FAIL", "1")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 82
        run = testruns.runs("t.x")[-1]
        reason = testruns.read_final(run)["reason"]
        assert "supersecre" not in reason and "<redacted:" in reason
        assert "supersecre" not in result.stderr
        assert any(run.container in line for line in fake.rm_calls())

    def test_a_sweep_between_the_failure_and_its_finalize_keeps_the_reason(
            self, tmp_path, monkeypatch, conf, capfd):
        """#4: the start releases the run lock before its blocking finalize, so another request's
        sweep can finalize the run as `lost`; the reason written under the lock survives."""
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        monkeypatch.setenv("FAKE_RUN_HOOK", 'echo "docker: bad mount" >&2; exit 1')
        real_finalize = testruns.finalize

        def finalize_after_a_sweep(run, **kwargs):
            if kwargs.get("blocking"):
                real_finalize(run, caller="other")  # what another request's sweep does first
            return real_finalize(run, **kwargs)

        monkeypatch.setattr(testruns, "finalize", finalize_after_a_sweep)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 82, result.stderr
        run = testruns.runs("t.x")[-1]
        assert testruns.read_final(run)["reason"] == "docker: bad mount"
        assert any(run.container in line for line in fake.rm_calls())

    def test_sweep_skips_a_run_being_started(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, {"launched": False})
        (run.out / "events").write_text("")
        fake.missing(run.container)
        with open(run.lock_path, "a") as lock:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = _host(["tests", "sweep"], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_final(run) is None


    def test_a_cancel_written_after_the_last_check_is_still_acted_on(
            self, tmp_path, monkeypatch, conf, capfd):
        """The last check inside start_run can miss a cancel written right after it."""
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        calls = {"n": 0}
        real_read = testruns.read_cancel

        def read_cancel(run):
            calls["n"] += 1
            # The start's two checks see nothing; the re-check after leaving its lock does.
            return None if calls["n"] < 3 else {"requested_at": 0, "reason": "user"}

        monkeypatch.setattr(testruns, "read_cancel", read_cancel)
        monkeypatch.setenv("FAKE_EXEC_HOOK", "exit 1")
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests"], capfd)
        monkeypatch.setattr(testruns, "read_cancel", real_read)
        assert result.returncode == 81, result.stderr
        assert "cancelled after launch" in result.stderr
        run = testruns.runs("t.x")[-1]
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED
        assert any(run.container in line for line in fake.rm_calls())


class TestConflictedRevision:
    """A jj store whose conflict check fails must not pass silently (design §5.3)."""

    def test_a_failed_jj_check_on_a_jj_store_is_a_host_error(self, tmp_path, monkeypatch):
        repo = str(_repo(tmp_path))
        monkeypatch.setattr(run_tests_action.store, "git_only", lambda path: False)
        monkeypatch.setattr(run_tests_action.store, "host_jj", lambda *args, **kwargs: None)
        with pytest.raises(contract.HostError, match="cannot check revision"):
            run_tests_action._refuse_conflicted(repo, "abc123")

    def test_a_git_only_store_needs_no_conflict_check(self, tmp_path, monkeypatch):
        repo = str(_repo(tmp_path))
        monkeypatch.setattr(run_tests_action.store, "git_only", lambda path: True)
        monkeypatch.setattr(run_tests_action.store, "host_jj", lambda *args, **kwargs: None)
        run_tests_action._refuse_conflicted(repo, "abc123")

    def test_a_conflicted_revision_is_refused(self, tmp_path, monkeypatch):
        repo = str(_repo(tmp_path))
        monkeypatch.setattr(run_tests_action.store, "git_only", lambda path: False)
        monkeypatch.setattr(run_tests_action.store, "host_jj", lambda *args, **kwargs: "c")
        with pytest.raises(contract.Denied, match="has conflicts"):
            run_tests_action._refuse_conflicted(repo, "abc123")


class TestLastFailed:
    """`--lf` seeding from the newest finished run of the same repo (design 7.4 step 6)."""

    def _source(self, root: Path, run_id: str, session: str = "t.lf", **meta) -> testruns.Run:
        return _finalized(root, run_id, session, lastfailed='{"tests/a.py::t": true}', **meta)

    def test_the_newest_finished_run_of_the_same_repo_is_the_source(
            self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        root = testruns.runs_root()
        source = self._source(root, RUN_ID_A, repo=str(repo))
        _finalized(root, RUN_ID_B, repo=str(repo),
                   state=testruns.STATE_CANCELLED, exit_=None)
        _finalized(root, RUN_ID_C, repo="/other/repo")
        result = _host(["-s", "t.lf", "-C", str(repo), "run-tests", "--lf"], capfd)
        assert result.returncode == 0, result.stderr
        run = testruns.runs("t.lf")[-1]
        seeded = run.out / "pytest-cache" / "v" / "cache" / "lastfailed"
        assert seeded.read_text() == '{"tests/a.py::t": true}'
        assert testruns.read_meta(run)["lf_source"] == source.id

    def test_cancelled_and_timed_out_runs_are_skipped(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        root = testruns.runs_root()
        source = self._source(root, RUN_ID_A, repo=str(repo))
        _finalized(root, RUN_ID_B, repo=str(repo), state=testruns.STATE_TIMED_OUT, exit_=None)
        _finalized(root, RUN_ID_C, repo=str(repo), state=testruns.STATE_CANCELLED, exit_=None,
                   lastfailed='{"tests/b.py::t": true}')
        result = _host(["-s", "t.lf", "-C", str(repo), "run-tests", "--lf"], capfd)
        assert result.returncode == 0, result.stderr
        run = testruns.runs("t.lf")[-1]
        assert testruns.read_meta(run)["lf_source"] == source.id

    def test_an_unfinalized_ended_run_is_finalized_on_demand(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        root = testruns.runs_root()
        run = _make_run(root, RUN_ID_A)
        testruns.write_meta(run, _meta(repo=str(repo)))
        (run.out / "events").write_text("pytest\n")
        (run.out / "exit").write_text("1")
        cache = run.out / "pytest-cache" / "v" / "cache"
        cache.mkdir(parents=True)
        (cache / "lastfailed").write_text('{"tests/a.py::t": true}')
        fake.missing(run.container)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "--lf"], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED
        started = testruns.runs("t.x")[-1]
        assert testruns.read_meta(started)["lf_source"] == run.id
        assert (started.out / "pytest-cache" / "v" / "cache" / "lastfailed").exists()

    def test_a_busy_ended_run_is_skipped_for_an_older_source(self, tmp_path, monkeypatch, conf, capfd):
        """A run another process is finalizing has no `lastfailed` yet; try an older run."""
        fake = _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        root = testruns.runs_root()
        source = self._source(root, RUN_ID_A, "t.x", repo=str(repo))
        busy = _make_run(root, RUN_ID_B)
        testruns.write_meta(busy, _meta(repo=str(repo)))
        (busy.out / "events").write_text("pytest\n")
        (busy.out / "exit").write_text("1")
        cache = busy.out / "pytest-cache" / "v" / "cache"
        cache.mkdir(parents=True)
        (cache / "lastfailed").write_text('{"tests/b.py::t": true}')
        fake.missing(busy.container)
        import fcntl
        with testruns.run_lock(busy, blocking=True):
            result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "--lf"], capfd)
        assert result.returncode == 0, result.stderr
        started = testruns.runs("t.x")[-1]
        assert testruns.read_meta(started)["lf_source"] == source.id

    def test_no_source_is_refused(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "--lf"], capfd)
        assert result.returncode == 81
        assert "no earlier finished run" in result.stderr
        assert testruns.runs("t.x") == []

    @pytest.mark.parametrize("lastfailed", ["{}", "not json", "[1, 2]"],
                             ids=["empty-object", "malformed", "not-an-object"])
    def test_a_passing_or_broken_lastfailed_is_no_source(
            self, tmp_path, monkeypatch, conf, capfd, lastfailed):
        """pytest writes `{}` after a passing `--lf` run; it names no failure (design §7.4 step 6)."""
        _broker(tmp_path, monkeypatch, conf)
        repo = _repo(tmp_path)
        root = testruns.runs_root()
        _finalized(root, RUN_ID_A, "t.x", repo=str(repo), lastfailed=lastfailed)
        result = _host(["-s", "t.x", "-C", str(repo), "run-tests", "--lf"], capfd)
        assert result.returncode == 81
        assert "no earlier finished run" in result.stderr
        assert [run.id for run in testruns.runs("t.x")] == [RUN_ID_A]

    def test_the_seed_is_read_once_so_retention_cannot_empty_it(self, tmp_path, monkeypatch, conf):
        """The bytes come from `_lf_source`; a retention pass before the seed cannot empty them."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        source = _finalized(root, RUN_ID_A, "t.x", repo="/host/repo",
                            lastfailed='{"tests/a.py::t": true}')
        req = contract.Request(
            caller=caller.CliCaller("t.x", "/r", "@"), action="tests", op="log",
            repo="/host/repo", revision=None, secrets=None, args=[], options={},
            flags=frozenset(), masker=output.Masker(),
        )
        plan = testplan.TestPlan(argv=[], env={}, max_runtime=60, lf=True, warnings=[])
        found, seed = run_tests_action._lf_source(req)
        assert found.id == source.id
        source.lastfailed_path.unlink()  # retention removed the run before the seed
        target = _make_run(root, RUN_ID_B)
        run_tests_action._seed_lastfailed(target, seed)
        seeded = target.out / "pytest-cache" / "v" / "cache" / "lastfailed"
        assert seeded.read_bytes() == b'{"tests/a.py::t": true}'


class TestTestsOps:
    """`tests status|log|wait|cancel`: ownership, paging and masking (design 4.1-4.3, 6.3)."""

    def test_status_detail(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"x\n", exit_=3, summary="2 failed, 5 passed in 1.00s")
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[:3] == [
            f"id: {run.id}", "state: finished", "repo: repo"]
        assert "elapsed: " in result.stdout
        assert "summary: 2 failed, 5 passed in 1.00s" in result.stdout
        assert "exit: 3" in result.stdout

    def test_status_lists_only_own_runs_oldest_first(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        first = _finalized(root, RUN_ID_A, exit_=0)
        second = _finalized(root, RUN_ID_B, exit_=1)
        _finalized(root, RUN_ID_C, session="t.other")
        result = _host(["-s", "t.x", "tests", "status"], capfd)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert [line.split("\t")[0] for line in lines] == [first.id, second.id]
        assert lines[0].split("\t")[1] == "finished"
        assert lines[0].split("\t")[-1] == "0"
        assert lines[1].split("\t")[-1] == "1"

    def test_status_without_an_id_shows_the_newest_50(self, tmp_path, monkeypatch, conf, capfd):
        """The list is capped at the newest 50 runs; an id gives the details (decision 14)."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        ids = [f"260101-{index:06d}-aaaa" for index in range(51)]
        for run_id in ids:
            _finalized(root, run_id, exit_=0)
        result = _host(["-s", "t.x", "tests", "status"], capfd)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert lines[-1] == "showing 50 of 51 runs; use an id for details"
        assert [line.split("\t")[0] for line in lines[:-1]] == ids[1:]

    def test_status_list_defers_a_finalize_that_does_not_fit_the_budget(
            self, tmp_path, monkeypatch, conf, capfd):
        """#16: the list shares the request budget, so a run whose raw log would not fit shows
        its derived state and stays raw for a later request."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 0\n")
        (run.out / "exit").write_text("0\n")
        (run.out / "log").write_bytes(b"x\n" * (4 << 20))  # 8 MiB: 32 s at 256 KiB/s
        fake.missing(run.container)
        result = _host(["-s", "t.x", "tests", "status"], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_final(run) is None
        assert "finished" in result.stdout

    def test_status_of_an_id_still_finalizes_its_own_run(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 0\n")
        (run.out / "exit").write_text("0\n")
        (run.out / "log").write_text("x\n")
        fake.missing(run.container)
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_status_list_shows_the_raw_exit_when_finalize_is_skipped(
            self, tmp_path, monkeypatch, conf, capfd):
        """#9: no `final.json` (the finalize did not fit the budget): the list still shows the
        exit, read from the raw `out/exit`."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 4\n")
        (run.out / "exit").write_text("4\n")
        (run.out / "log").write_bytes((b"y" * 1023 + b"\n") * 8192)  # 8 MiB: 32 s at 256 KiB/s
        fake.missing(run.container)
        result = _host(["-s", "t.x", "tests", "status"], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_final(run) is None
        fields = result.stdout.splitlines()[0].split("\t")
        assert fields[0] == run.id and fields[1] == "finished"
        assert fields[-1] == "4"

    def test_status_detail_shows_the_raw_exit_while_the_lock_is_busy(
            self, tmp_path, monkeypatch, conf, capfd):
        """#9: a busy run lock leaves no `final.json`; the detail block still shows the exit."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 3\n")
        (run.out / "exit").write_text("3\n")
        (run.out / "log").write_text("x\n")
        fake.missing(run.container)
        with testruns.run_lock(run, blocking=True):
            result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "state: finished" in result.stdout
        assert "exit: 3" in result.stdout
        assert testruns.read_final(run) is None

    def test_a_bad_log_max_bytes_does_not_break_the_read_paths(
            self, tmp_path, monkeypatch, conf, capfd):
        """#2: a bad TESTS_LOG_MAX_BYTES is lenient in `log` and `wait`; the strict check stays
        where a run starts."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"hello\n", exit_=0)
        conf["TESTS_LOG_MAX_BYTES"] = "abc"
        result = _host(["-s", "t.x", "tests", "log", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "hello" in result.stdout
        result = _host(["-s", "t.x", "tests", "wait", run.id], capfd)
        assert result.returncode == 0, result.stderr

    def test_an_unknown_or_foreign_id_is_81(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        _finalized(root, RUN_ID_A, session="t.other")
        for session, run_id in (("t.x", RUN_ID_A), ("t.x", RUN_ID_B)):
            result = _host(["-s", session, "tests", "status", run_id], capfd)
            assert result.returncode == 81, (session, run_id)
            assert "cld-broker: denied: no test run" in result.stderr
            assert "denied: denied:" not in result.stderr

    def test_a_malformed_id_is_80_without_a_denied_prefix(
            self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        result = _host(["-s", "t.x", "tests", "status", "nope"], capfd)
        assert result.returncode == 80
        assert "bad request: 'nope' is not a run id" in result.stderr
        assert "denied:" not in result.stderr

    def test_log_tail_keeps_the_last_lines(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"one\ntwo\nthree\nfour\n")
        result = _host(["-s", "t.x", "tests", "log", run.id, "--tail", "2"], capfd)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "three\nfour\n"

    def test_log_from_pages_by_line(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"one\ntwo\nthree\n")
        result = _host(["-s", "t.x", "tests", "log", run.id, "--from", "2"], capfd)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "two\nthree\n"
        assert "lines 2-3 of 3" in result.stderr

    def test_from_stops_before_a_line_that_does_not_fit(self, tmp_path, monkeypatch, conf, capfd):
        """A full page ends before the next line, so no text is lost and the next page starts
        at it (design §4.1)."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        log = b"".join((b"%04d" % i) + b"x" * 995 + b"\n" for i in range(1, 71))
        run = _finalized(root, log=log)
        first = _host(["-s", "t.x", "tests", "log", run.id, "--from", "1"], capfd)
        assert first.returncode == 0, first.stderr
        assert "cut at" not in first.stderr
        assert "lines 1-65 of 70; next: --from 66" in first.stderr
        second = _host(["-s", "t.x", "tests", "log", run.id, "--from", "66"], capfd)
        assert second.returncode == 0, second.stderr
        assert (first.stdout + second.stdout).encode() == log

    def test_env_literals_are_read_before_the_raw_log(self, tmp_path, monkeypatch, conf):
        """A finalize that deletes the env copy after the raw read must not leak the secret."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta(env_file="/nonexistent/.env"))
        testruns.write_env(run, b"TOKEN=supersecretvalue\n")
        (run.out / "events").write_text("pytest\n")
        (run.out / "log").write_bytes(b"token is supersecretvalue\n")
        original = run_tests_action._raw_log_head

        def raw_log_head(target, cap):
            data = original(target, cap)
            testruns._delete(target.env_path)  # the finalizer reaches its last step
            return data

        monkeypatch.setattr(run_tests_action, "_raw_log_head", raw_log_head)
        req = _request()
        lines, live = run_tests_action._log_lines(req, run)
        masked = b"\n".join(req.masker.mask_bytes(line) for line in lines)
        assert live
        assert b"supersecretvalue" not in masked
        assert b"<redacted:env>" in masked

    def test_switches_to_the_masked_log_when_the_env_copy_goes(self, tmp_path, monkeypatch, conf):
        """An env read that finds the copy gone re-reads final.json and uses the masked log."""
        _broker(tmp_path, monkeypatch, conf)
        fake = Fake(tmp_path)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta(env_file="/nonexistent/.env"))
        testruns.write_env(run, b"TOKEN=supersecretvalue\n")
        (run.out / "events").write_text("pytest\n")
        (run.out / "exit").write_text("0")
        (run.out / "log").write_bytes(b"token is supersecretvalue\n")
        fake.missing(run.container)

        real_read_env = testruns.read_env
        marker = {"finalizing": False}

        def read_env(target):
            if marker["finalizing"]:
                return real_read_env(target)
            marker["finalizing"] = True
            testruns.finalize(target, state_=testruns.State(testruns.STATE_FINISHED))
            return None

        monkeypatch.setattr(testruns, "read_env", read_env)
        req = _request()
        lines, live = run_tests_action._log_lines(req, run)
        masked = b"\n".join(req.masker.mask_bytes(line) for line in lines)
        assert not live
        assert b"supersecretvalue" not in masked
        assert b"<redacted:env>" in masked

    def test_a_live_log_at_the_cap_shows_its_first_bytes(self, tmp_path, monkeypatch, conf, capfd):
        """`head -c` leaves the log exactly at the cap and marks `log_limit` (decision 17)."""
        _broker(tmp_path, monkeypatch, conf)
        conf["TESTS_LOG_MAX_BYTES"] = "100"
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root, events="1 start\n2 pytest\n3 log_limit\n")
        (run.out / "log").write_bytes(b"line\n" * 20)  # exactly the cap
        result = _host(["-s", "t.x", "tests", "log", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "line\n" * 20
        assert "log passed the cap" in result.stderr

    def test_a_live_log_below_the_cap_without_the_mark_is_not_capped(
            self, tmp_path, monkeypatch, conf, capfd):
        """Only the `log_limit` mark or a log of at least the cap flags a cut (5.8)."""
        _broker(tmp_path, monkeypatch, conf)
        conf["TESTS_LOG_MAX_BYTES"] = "100"
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root, events="1 start\n2 pytest\n")
        (run.out / "log").write_bytes(b"line\n" * 19)  # one byte below the cap
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "capped:" not in result.stdout

    def test_status_marks_a_finalized_capped_run(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"x\n", log_truncated=True)
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "capped: log passed the cap" in result.stdout

    def test_status_marks_a_live_log_at_the_cap(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        conf["TESTS_LOG_MAX_BYTES"] = "10"
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root, events="1 start\n2 pytest\n3 log_limit\n")
        (run.out / "log").write_bytes(b"x" * 10)  # exactly the cap
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "capped: log passed the cap" in result.stdout

    def test_a_run_that_hit_the_cap_is_recorded_capped(
            self, tmp_path, monkeypatch, conf, capfd):
        """`head -c` leaves exactly the cap and marks `log_limit`; finalize records the cut."""
        fake = _broker(tmp_path, monkeypatch, conf)
        conf["TESTS_LOG_MAX_BYTES"] = "10"
        root = testruns.runs_root()
        run = _live(fake, root, events="pytest\n")
        (run.out / "log").write_bytes(b"x" * 10)
        (run.out / "events").write_text("pytest\nlog_limit\n")
        (run.out / "exit").write_text("141\n")
        fake.missing(run.container)
        status = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert status.returncode == 0, status.stderr
        assert "state: log_limit" in status.stdout
        assert "capped: log passed the cap" in status.stdout
        assert testruns.read_final(run)["log_truncated"] is True
        log = _host(["-s", "t.x", "tests", "log", run.id], capfd)
        assert log.returncode == 0, log.stderr
        assert "passed the cap" in log.stderr

    def test_progress_reads_only_the_tail_of_a_live_log(
            self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root)
        (run.out / "log").write_bytes(b"[  1%]" + b"x" * (20 * 1024) + b"\n[ 97%]\n")

        def boom(*args, **kwargs):
            raise AssertionError("_progress must not read the whole log")

        monkeypatch.setattr(run_tests_action, "_log_source", boom)
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "progress: 97%" in result.stdout

    def test_an_ended_run_has_no_progress(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"[ 97%]\n")
        result = _host(["-s", "t.x", "tests", "status", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "progress:" not in result.stdout

    def test_the_masked_log_is_read_up_to_its_recorded_size(
            self, tmp_path, monkeypatch, conf, capfd):
        """Masking expands lines, so the masked log can pass 2x the raw cap (design 6.3)."""
        _broker(tmp_path, monkeypatch, conf)
        conf["TESTS_LOG_MAX_BYTES"] = "100"
        root = testruns.runs_root()
        log = b"line\n" * 100  # 500 bytes, well past 2x the small cap
        run = _finalized(root, log=log)
        assert run_tests_action._masked_log(run, dict(testruns.read_final(run), log_bytes=200)) \
            == log[:200]
        result = _host(["-s", "t.x", "tests", "log", run.id, "--tail", "2000"], capfd)
        assert result.returncode == 0, result.stderr
        assert result.stdout.encode() == log

    def test_a_missing_log_bytes_is_read_bounded(self, tmp_path, monkeypatch, conf, capfd):
        """#18: no usable `log_bytes` in `final.json` must not mean an unbounded read."""
        _broker(tmp_path, monkeypatch, conf)
        conf["TESTS_LOG_MAX_BYTES"] = "100"
        root = testruns.runs_root()
        run = _make_run(root)
        run.log_path.write_bytes(b"x" * 1000)
        assert run_tests_action._masked_log(run, {}) == b"x" * 400
        assert run_tests_action._masked_log(run, {"log_bytes": "bad"}) == b"x" * 400

    def test_a_finalized_cut_line_is_noticed_on_its_page(self, tmp_path, monkeypatch, conf, capfd):
        """`cut_lines` from final.json marks the 1 MiB cut on the pages that show it (decision 26)."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"one\ntwo\nthree\n", cut_lines=[2])
        page = _host(["-s", "t.x", "tests", "log", run.id, "--tail", "2"], capfd)
        assert page.returncode == 0, page.stderr
        assert "line 2 cut at 1 MiB" in page.stderr
        other = _host(["-s", "t.x", "tests", "log", run.id, "--from", "3"], capfd)
        assert other.returncode == 0, other.stderr
        assert "cut at 1 MiB" not in other.stderr

    def test_a_cut_line_past_the_sixteenth_is_noticed(self, tmp_path, monkeypatch, conf, capfd):
        """#6: the list is not capped at 16, so a page showing line 18 still gets its notice."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"x\n" * 20, cut_lines=list(range(1, 21)))
        page = _host(["-s", "t.x", "tests", "log", run.id, "--from", "18"], capfd)
        assert page.returncode == 0, page.stderr
        assert "line 18 cut at 1 MiB" in page.stderr

    def test_a_secret_across_the_page_edge_is_masked(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root, env_file="/host/repo/.env")
        testruns.write_env(run, b"TOKEN=supersecretvalue\n")
        secret = "supersecretvalue"
        line = "a" * (64 * 1024 - 5) + secret + " tail\n"
        (run.out / "log").write_text(line)
        result = _host(["-s", "t.x", "tests", "log", run.id, "--from", "1"], capfd)
        assert result.returncode == 0, result.stderr
        # Masked whole before the cut: no prefix of the secret reaches the page.
        assert secret not in result.stdout and "super" not in result.stdout
        assert "cut at 64 KiB" in result.stderr

    def test_a_100_kib_line_is_cut_and_paging_advances(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root)
        (run.out / "log").write_text("a" * (100 * 1024) + "\nnext\n")
        result = _host(["-s", "t.x", "tests", "log", run.id, "--from", "1"], capfd)
        assert result.returncode == 0, result.stderr
        assert len(result.stdout.encode()) == 64 * 1024
        assert "cut at 64 KiB" in result.stderr
        assert "--from 2" in result.stderr

    def test_a_live_line_over_1_mib_is_shown_only_after_the_run(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(Fake(tmp_path), root)
        (run.out / "log").write_text("a" * ((1 << 20) + 1) + "\nafter\n")
        result = _host(["-s", "t.x", "tests", "log", run.id, "--from", "1"], capfd)
        assert result.returncode == 0, result.stderr
        assert "shown after the run ends" in result.stderr
        assert "after" in result.stdout

    def test_the_same_from_gives_the_same_line_before_and_after_finalize(
            self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        fake = Fake(tmp_path)
        run = _live(fake, root)
        (run.out / "log").write_text("one\ntwo\nthree\n")
        live = _host(["-s", "t.x", "tests", "log", run.id, "--from", "2"], capfd).stdout
        (run.out / "exit").write_text("0")
        fake.missing(run.container)
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        after = _host(["-s", "t.x", "tests", "log", run.id, "--from", "2"], capfd).stdout
        assert live == after == "two\nthree\n"

    def test_a_partial_last_line_is_hidden_while_live(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        fake = Fake(tmp_path)
        run = _live(fake, root)
        (run.out / "log").write_text("done\npartial")
        live = _host(["-s", "t.x", "tests", "log", run.id, "--tail", "10"], capfd)
        assert live.stdout == "done\n"
        (run.out / "exit").write_text("0")
        fake.missing(run.container)  # finalize leaves a live run alone
        testruns.finalize(run, state_=testruns.State(testruns.STATE_FINISHED))
        after = _host(["-s", "t.x", "tests", "log", run.id, "--tail", "10"], capfd)
        assert after.stdout == "done\npartial\n"

    @pytest.mark.parametrize("exit_", [0, 1, 5])
    def test_wait_returns_the_pytest_code(self, tmp_path, monkeypatch, conf, capfd, exit_):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"=== 1 failed in 0.1s ===\n", exit_=exit_)
        result = _host(["-s", "t.x", "tests", "wait", run.id], capfd)
        assert result.returncode == exit_, result.stderr
        assert "state: finished" in result.stdout
        assert "--- last 60 log lines ---" in result.stdout

    def test_wait_returns_86_for_another_end(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, state=testruns.STATE_CRASHED, exit_=137)
        result = _host(["-s", "t.x", "tests", "wait", run.id], capfd)
        assert result.returncode == 86

    def test_wait_rereads_final_json_when_a_finalize_races_it(
            self, tmp_path, monkeypatch, conf, capfd):
        """#7: our own finalize can skip a busy lock while another process completes the run and
        removes `out/`; the wait then reads the exit from `final.json` instead of returning 86."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 1\n")
        (run.out / "exit").write_text("1\n")
        (run.out / "log").write_text("1 failed in 0.1s\n")
        fake.missing(run.container)
        monkeypatch.setattr(testruns, "sweep", lambda **kwargs: None)
        real_finalize = testruns.finalize
        calls = {"n": 0}

        def busy_first(r, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return kwargs.get("state_") or testruns.state(r)  # lock busy: skipped
            return real_finalize(r, **kwargs)

        monkeypatch.setattr(testruns, "finalize", busy_first)
        real_raw_exit = run_tests_action._raw_exit

        def racing_raw_exit(r):
            real_finalize(testruns.Run(r.session, r.id, r.root))  # the other process completes
            return real_raw_exit(r)

        monkeypatch.setattr(run_tests_action, "_raw_exit", racing_raw_exit)
        result = _host(["-s", "t.x", "tests", "wait", run.id, "--timeout", "30"], capfd)
        assert result.returncode == 1
        assert testruns.read_final(run)["exit"] == 1

    def test_wait_does_not_block_a_finalize_that_does_not_fit(
            self, tmp_path, monkeypatch, conf, capfd):
        """#3: the per-poll finalize gets the time left before the wait deadline. When the raw log
        would not fit it, the derived state and the raw exit are reported (the exit contract
        holds) and a later call finalizes."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 2\n")
        (run.out / "exit").write_text("2\n")
        (run.out / "log").write_bytes((b"y" * 1023 + b"\n") * 8192)  # 8 MiB: 32 s at 256 KiB/s
        fake.missing(run.container)
        clock = _Clock()
        monkeypatch.setattr(time, "monotonic", clock.monotonic)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        result = _host(["-s", "t.x", "tests", "wait", run.id, "--timeout", "15"], capfd)
        assert result.returncode == 2, result.stderr
        assert "state: finished" in result.stdout
        assert "exit: 2" in result.stdout
        assert testruns.read_final(run) is None

    def test_wait_returns_124_after_the_poll_loop(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        clock = _Clock()
        monkeypatch.setattr(time, "monotonic", clock.monotonic)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        result = _host(["-s", "t.x", "tests", "wait", run.id, "--timeout", "15"], capfd)
        assert result.returncode == 124
        # reserve = min(15, 15 // 3) = 5 s; polls are capped at 5 s and at the deadline.
        assert clock.sleeps == [5, 5]
        assert "still running after 10s (asked for 15s)" in result.stderr

    def test_wait_reserve_shrinks_for_a_short_timeout(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        clock = _Clock()
        monkeypatch.setattr(time, "monotonic", clock.monotonic)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        result = _host(["-s", "t.x", "tests", "wait", run.id, "--timeout", "6"], capfd)
        assert result.returncode == 124
        # reserve = min(15, 6 // 3) = 2 s, and the single poll stops at the deadline.
        assert clock.sleeps == [4]
        assert "still running after 4s (asked for 6s)" in result.stderr

    def test_wait_refuses_a_timeout_above_420(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        result = _host(["-s", "t.x", "tests", "wait", RUN_ID_A, "--timeout", "421"], capfd)
        assert result.returncode == 80

    def test_wait_reports_an_unknown_probe_once(self, tmp_path, monkeypatch, conf, capfd):
        """A warning is printed once per request, not once per poll (design 5.4)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        fake.unknown(run.container)
        monkeypatch.setattr(testruns, "sweep", lambda **_kwargs: None)  # isolate the action
        clock = _Clock()
        monkeypatch.setattr(time, "monotonic", clock.monotonic)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        result = _host(["-s", "t.x", "tests", "wait", run.id], capfd)
        assert result.returncode == 124
        assert result.stderr.count("docker inspect failed") == 1

    def test_wait_budgets_the_sweep_from_the_requested_timeout(
            self, tmp_path, monkeypatch, conf, capfd):
        """The sweep may spend only what the poll loop does not need (design 4.4)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        clock = _Clock()
        monkeypatch.setattr(time, "monotonic", clock.monotonic)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        seen = {}

        def sweep(*, budget=None, **_kwargs):
            seen["budget"] = budget
            clock.now += budget  # a sweep that uses its whole budget

        monkeypatch.setattr(testruns, "sweep", sweep)
        result = _host(["-s", "t.x", "tests", "wait", run.id, "--timeout", "15"], capfd)
        assert result.returncode == 124
        assert seen["budget"] == 10  # 15 s minus the 5 s end reserve
        # The whole request ends at the deadline, within the requested 15 s.
        assert clock.now == 1010
        assert "still running after 10s (asked for 15s)" in result.stderr

    @pytest.mark.parametrize("op, spelling", [
        ("status", "space"), ("log", "space"), ("wait", "space"), ("cancel", "space"),
        ("status", "equals"), ("log", "equals"), ("wait", "equals"), ("cancel", "equals"),
    ], ids=["status-space", "log-space", "wait-space", "cancel-space",
            "status-equals", "log-equals", "wait-equals", "cancel-equals"])
    def test_a_leading_repo_is_accepted_and_ignored_for_every_tests_op(
            self, tmp_path, monkeypatch, conf, capfd, op, spelling):
        """Runs are found by session and id, so `--repo` is a no-op (design 9)."""
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root, log=b"x\n")
        repo_args = ["--repo", "cld"] if spelling == "space" else ["--repo=cld"]
        result = _host(["-s", "t.x", "tests", op, *repo_args, run.id], capfd)
        assert result.returncode != 80, result.stderr

    def test_cancel_sends_sigint_and_waits_for_the_container(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        monkeypatch.setenv("FAKE_EXEC_HOOK", 'rm -f "$dir/running-$1"; : > "$dir/missing-$1"')
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        exec_call = fake.exec_calls()[0]
        assert run.container in exec_call and "/tmp/rt-timeout.pid" in exec_call
        assert testruns.read_cancel(run)["reason"] == "user"
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED

    def test_cancel_keeps_an_existing_cancel_request(self, tmp_path, monkeypatch, conf, capfd):
        """#6: a second cancel must not overwrite the first's `requested_at`, reason or `retried`."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        existing = {"requested_at": int(time.time()), "reason": "orphan", "retried": True}
        testruns.write_cancel(run, existing)
        monkeypatch.setenv("FAKE_EXEC_HOOK", 'rm -f "$dir/running-$1"; : > "$dir/missing-$1"')
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_cancel(run) == existing

    def test_cancel_removes_a_container_that_ignores_the_signal(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        monkeypatch.setattr(run_tests_action, "_wait_gone", lambda target: False)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert any(run.container in line for line in fake.rm_calls())

    def test_cancel_of_a_starting_run_only_requests(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, {"launched": False})
        (run.out / "events").write_text("")
        import fcntl
        with open(run.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "cancel requested" in result.stdout
        assert fake.exec_calls() == [] and fake.rm_calls() == []

    def test_cancel_of_a_starting_run_with_an_unknown_probe_is_refused(
            self, tmp_path, monkeypatch, conf, capfd):
        """A fallback `starting` from a failed inspect must never be acted on (design §5.4)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, {"launched": False})
        (run.out / "events").write_text("")
        fake.unknown(run.container)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 81
        assert "docker inspect failed" in result.stderr
        assert testruns.read_cancel(run) is None
        assert fake.exec_calls() == [] and fake.rm_calls() == []

    def test_cancel_rederives_the_state_after_the_write(self, tmp_path, monkeypatch, conf, capfd):
        """A start that launches the container while cancel writes must still be stopped."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta(launched=False))
        (run.out / "events").write_text("")
        import fcntl
        lock = open(run.lock_path, "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        fake.missing(run.container)
        real_write = testruns.write_cancel

        def write_cancel(target, cancel):
            os.unlink(fake.dir / f"missing-{target.container}")
            fake.running(target.container)
            testruns.mark_launched(target)
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            return real_write(target, cancel)

        monkeypatch.setattr(testruns, "write_cancel", write_cancel)
        monkeypatch.setenv("FAKE_EXEC_HOOK", 'rm -f "$dir/running-$1"; : > "$dir/missing-$1"')
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert fake.exec_calls() and run.container in fake.exec_calls()[0]
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED

    def test_cancel_stays_pending_while_the_container_runs(
            self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        monkeypatch.setattr(run_tests_action, "_wait_gone", lambda target: False)
        monkeypatch.setattr(run_tests_action.host, "rm_container", lambda name: False)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "cancel pending" in result.stdout and "the sweep will stop it" in result.stdout
        assert testruns.read_cancel(run)["reason"] == "user"
        assert testruns.read_final(run) is None

    def test_cancel_of_a_live_run_with_an_unknown_probe_is_refused(
            self, tmp_path, monkeypatch, conf, capfd):
        """Any fallback state from a failed inspect must never be acted on (design §5.4)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        fake.unknown(run.container)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 81
        assert "docker inspect failed" in result.stderr
        assert testruns.read_cancel(run) is None
        assert fake.exec_calls() == [] and fake.rm_calls() == []

    def test_a_run_that_ends_naturally_before_the_cancel_wins(
            self, tmp_path, monkeypatch, conf, capfd):
        """The run ended on its own while cancel.json was written; its natural end wins."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        real_write = testruns.write_cancel

        def write_cancel(target, cancel):
            os.unlink(fake.dir / f"running-{target.container}")
            (target.out / "events").write_text("pytest\ndone 0\n")
            (target.out / "exit").write_text("0\n")
            return real_write(target, cancel)

        monkeypatch.setattr(testruns, "write_cancel", write_cancel)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        final = testruns.read_final(run)
        assert (final["state"], final["exit"]) == (testruns.STATE_FINISHED, 0)
        assert testruns.read_cancel(run) is None
        assert fake.exec_calls() == [] and fake.rm_calls() == []

    def test_a_second_cancel_does_not_call_the_earlier_stop_natural(
            self, tmp_path, monkeypatch, conf, capfd):
        """A run stopped by an earlier user cancel is `cancelled`, never a natural finish (#5)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        testruns.write_cancel(run, {"requested_at": int(time.time()), "reason": "user"})
        real_write = testruns.write_cancel

        def write_cancel(target, cancel):
            # The earlier cancel's stop takes effect while this second call writes its own.
            os.unlink(fake.dir / f"running-{target.container}")
            (target.out / "events").write_text("pytest\n")
            (target.out / "exit").write_text("0\n")
            return real_write(target, cancel)

        monkeypatch.setattr(testruns, "write_cancel", write_cancel)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 0, result.stderr
        final = testruns.read_final(run)
        assert final["state"] == testruns.STATE_CANCELLED
        assert final["exit"] == 0
        assert testruns.read_cancel(run) is not None

    def test_cancel_of_an_ended_run_is_refused(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _finalized(root)
        result = _host(["-s", "t.x", "tests", "cancel", run.id], capfd)
        assert result.returncode == 81
        assert "is not running" in result.stderr

    def test_log_of_a_gone_ended_run_is_finalized_first(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        (run.out / "log").write_text("hello secretvalue\n")
        (run.out / "exit").write_text("0")
        fake.missing(run.container)
        result = _host(["-s", "t.x", "tests", "log", run.id], capfd)
        assert result.returncode == 0, result.stderr
        assert "hello secretvalue" in result.stdout
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED


class TestSweep:
    """The host-only `tests sweep` op (design 5.9)."""

    def test_sweep_passes_no_caller_so_the_operator_sees_every_message(
            self, tmp_path, monkeypatch, conf, capfd):
        """The host route has no session boundary: every message prints on the operator's stderr (#6)."""
        _broker(tmp_path, monkeypatch, conf)
        seen = {}

        def sweep(**kwargs):
            seen.update(kwargs)

        monkeypatch.setattr(testruns, "sweep", sweep)
        result = _host(["tests", "sweep"], capfd)
        assert result.returncode == 0, result.stderr
        assert seen["caller"] is None
        assert seen["announce"] is True and seen["budget"] is None

    def test_sweep_reaps_a_gone_run(self, tmp_path, monkeypatch, conf, capfd):
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        (run.out / "log").write_text("x\n")
        (run.out / "exit").write_text("0")
        fake.missing(run.container)
        result = _host(["tests", "sweep"], capfd)
        assert result.returncode == 0, result.stderr
        assert f"finalized t.x/{run.id}" in result.stderr
        assert testruns.read_final(run)["state"] == testruns.STATE_FINISHED

    def test_a_lazy_sweep_announces_the_callers_own_run_on_stderr(
            self, tmp_path, monkeypatch, conf, capfd):
        """#11 (decision 26): an item about the caller's own run prints on its stderr, not stdout."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _make_run(root)
        testruns.write_meta(run, _meta())
        (run.out / "events").write_text("1 start\n2 pytest\n3 done 0\n")
        (run.out / "exit").write_text("0\n")
        (run.out / "log").write_text("x\n")
        fake.missing(run.container)
        result = _host(["-s", "t.x", "tests", "status"], capfd)
        assert result.returncode == 0, result.stderr
        assert f"finalized t.x/{run.id}" in result.stderr
        assert "finalized" not in result.stdout
        assert testruns.read_final(run) is not None

    def test_a_lazy_sweep_sends_another_sessions_items_to_the_request_log(
            self, tmp_path, monkeypatch, conf, capfd):
        """#11: a lazy sweep's line about another session names its id and paths, so it goes to
        the request log, never the caller's stderr."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        other = _make_run(root, RUN_ID_B, session="t.other")
        testruns.write_meta(other, _meta())
        (other.out / "events").write_text("1 start\n2 pytest\n3 done 0\n")
        (other.out / "exit").write_text("0\n")
        (other.out / "log").write_text("x\n")
        fake.missing(other.container)
        result = _host(["-s", "t.x", "tests", "status"], capfd)
        assert result.returncode == 0, result.stderr
        log = (tmp_path / "requests.log").read_text()
        assert f"finalized t.other/{other.id}" in log
        assert "t.other" not in result.stderr

    def test_sweep_is_host_only(self, tmp_path, monkeypatch, conf, capfd):
        _broker(tmp_path, monkeypatch, conf, kind="ticket")
        result = _ssh("tests", "t.x", "", ["sweep"], capfd)
        assert result.returncode == 81
        assert "not available" in result.stderr

    def test_sweep_finishes_a_cancel_whose_stop_was_lost(
            self, tmp_path, monkeypatch, conf, capfd):
        """A cancel that replied `pending` is completed by the next sweep (design 5.7)."""
        fake = _broker(tmp_path, monkeypatch, conf)
        root = testruns.runs_root()
        run = _live(fake, root)
        testruns.write_cancel(run, {"requested_at": int(time.time()) - 3600, "reason": "user"})
        result = _host(["tests", "sweep"], capfd)
        assert result.returncode == 0, result.stderr
        assert testruns.read_final(run)["state"] == testruns.STATE_CANCELLED
        assert any(run.container in line for line in fake.rm_calls())
