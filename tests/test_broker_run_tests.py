"""run-tests action cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import base64
import errno
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import pytest

from cld import docker as cld_docker
from cld_broker import caller, contract, core, host, output, runner, secrets, store
from cld_broker.contract import BadRequest, Denied
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    LegacyBroker, _FAKE_JJ_VERSION, _fakebin, _make_store, _mode, _mount_specs,
    _parse_mounts, _real_host_jj_version, _refused, _secrets_at, _write_cld_config,
    _write_registry, conf, host_jj_version, repo, runner_image_jj, stage,
)
from tests.conftest import forge_commit_graph_parent

BROKER_PY = Path(__file__).resolve().parent.parent / "broker" / "cld-broker.py"
broker = LegacyBroker("cld_broker.actions.run_tests")


def _exit_code(excinfo) -> int:
    return excinfo.value.code

class TestDispatchRunTests:
    """Full-script dispatch: SSH_ORIGINAL_COMMAND in, `docker run` argv out --
    proves the dispatcher's kind branch, LabelCaller.repo and the --repo
    argv consumption compose for both ticket and v1 callers."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SECRETS_STAGE_DIR", str(tmp_path / "stage"))
        return _fakebin(tmp_path, monkeypatch, docker="""
cmd="$1"; shift
case "$cmd" in
  inspect)
    fmt=""
    while [ $# -gt 0 ]; do
      case "$1" in --format) fmt="$2"; shift 2 ;; *) shift ;; esac
    done
    case "$fmt" in
      *org.cld.jj-version*) printf '%s\\n' "${FAKE_JJ_VERSION-0.45.1}" ;;
      *org.cld.kind*)      printf '%s\\n' "${FAKE_KIND:-}" ;;
      *org.cld.repo-root*) printf '%s\\n' "${FAKE_REPO_ROOT:-}" ;;
      *.Mounts*)           printf '%s' "${FAKE_AGENT:-}" ;;
      *range*)             printf '%s' "${FAKE_LABELS:-}" ;;
    esac
    ;;
  image) echo sha256:img123 ;;
  run) echo "DOCKER_RUN $*" ;;
esac
""", jj=_FAKE_JJ_VERSION + "echo rev123\n")

    @pytest.fixture
    def repos(self, tmp_path):
        for name in ("lide-api", "diskuze-api"):
            _make_store(tmp_path / name)
        return tmp_path

    def _dispatch(self, session: str, argv: list, env_overrides: dict) -> subprocess.CompletedProcess:
        payload = base64.b64encode(b"".join(a.encode() + b"\0" for a in argv)).decode()
        env = dict(os.environ)
        env["CLD_BROKER_CONF"] = "/nonexistent"
        env["SSH_ORIGINAL_COMMAND"] = f"run-tests {session} {payload}"
        env["VENV_CACHE_ROOT"] = ""
        env.update(env_overrides)
        return subprocess.run([sys.executable, str(BROKER_PY)], capture_output=True, text=True, env=env)

    def test_ticket_caller_with_repo_flag(self, repos):
        labels = (
            f"org.cld.repo.lide-api={repos}/lide-api\n"
            f"org.cld.repo.diskuze-api={repos}/diskuze-api\n"
        )
        result = self._dispatch(
            "t.x", ["--repo", "diskuze-api", "-k", "login"],
            {"FAKE_KIND": "ticket", "FAKE_LABELS": labels},
        )
        assert result.returncode == 0, result.stderr
        assert f"--mount type=bind,src={repos}/diskuze-api/.jj,dst=/repo/.jj " in result.stdout
        assert f"{repos}/diskuze-api:/repo" not in result.stdout
        assert "-e REVISION=rev123" in result.stdout
        assert result.stdout.rstrip().endswith("runtests:latest -k login")
        assert "--repo" not in result.stdout

    def test_ticket_caller_multi_repo_without_flag_denied(self, repos):
        labels = (
            f"org.cld.repo.lide-api={repos}/lide-api\n"
            f"org.cld.repo.diskuze-api={repos}/diskuze-api\n"
        )
        result = self._dispatch(
            "t.x", ["-k", "login"],
            {"FAKE_KIND": "ticket", "FAKE_LABELS": labels},
        )
        assert result.returncode == 3
        assert "pass --repo" in result.stderr

    def test_v1_caller_unchanged(self, repos):
        result = self._dispatch(
            "a.t1.fix", ["-k", "login"],
            {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api"},
        )
        assert result.returncode == 0, result.stderr
        assert f"--mount type=bind,src={repos}/lide-api/.jj,dst=/repo/.jj " in result.stdout
        assert f"{repos}/lide-api:/repo" not in result.stdout
        assert result.stdout.rstrip().endswith("runtests:latest -k login")

    @pytest.mark.parametrize("version", ["0.37.0", ""], ids=["old-jj", "no-label"])
    def test_runner_image_with_an_old_jj_denied(self, repos, version):
        result = self._dispatch(
            "a.t1.fix", ["-k", "login"],
            {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api", "FAKE_JJ_VERSION": version},
        )
        assert result.returncode == 3
        assert "org.cld.jj-version" in result.stderr
        assert "DOCKER_RUN" not in result.stdout

    def test_venv_cache_wired(self, repos, tmp_path):
        cache = tmp_path / "cache"
        result = self._dispatch(
            "a.t1.fix", ["-k", "login"],
            {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api",
             "VENV_CACHE_ROOT": str(cache)},
        )
        assert result.returncode == 0, result.stderr
        own = broker.venv_cache_dir(str(cache), str(repos / "lide-api"))
        assert f"-v {own}:/cache" in result.stdout
        assert f"-v {cache}:/cache" not in result.stdout
        assert "-e VENV_CACHE_IMAGE_ID=sha256:img123" in result.stdout
        assert all((Path(own) / d).is_dir() for d in ("venvs", "poetry", "locks"))
        assert not any((cache / d).exists() for d in ("venvs", "poetry", "locks"))

    def test_venv_cache_disabled(self, repos):
        result = self._dispatch(
            "a.t1.fix", ["-k", "login"],
            {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api"},
        )
        assert result.returncode == 0, result.stderr
        assert ":/cache" not in result.stdout
        assert "VENV_CACHE_IMAGE_ID" not in result.stdout

    def test_callers_agent_mounted(self, repos, tmp_path):
        """The run gets the ssh-agent socket already mounted into the caller."""
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(tmp_path / "agent.sock"))
            result = self._dispatch(
                "a.t1.fix", ["-k", "login"],
                {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api",
                 "FAKE_AGENT": str(tmp_path / "agent.sock")},
            )
        assert result.returncode == 0, result.stderr
        assert f"-v {tmp_path}/agent.sock:/run/ssh-agent.sock -e SSH_AUTH_SOCK=/run/ssh-agent.sock" in result.stdout

    @pytest.mark.parametrize("agent,warned", [("", False), ("/gone/agent.sock", True)],
                             ids=["caller-has-none", "dead-socket"])
    def test_no_usable_agent_runs_keyless(self, repos, agent, warned):
        result = self._dispatch(
            "a.t1.fix", ["-k", "login"],
            {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api", "FAKE_AGENT": agent},
        )
        assert result.returncode == 0, result.stderr
        assert "SSH_AUTH_SOCK" not in result.stdout
        assert ("not a live socket" in result.stderr) == warned

    def test_v1_caller_repo_flag_denied(self, repos):
        result = self._dispatch(
            "a.t1.fix", ["--repo", "lide-api", "-k", "login"],
            {"FAKE_KIND": "task-agent", "FAKE_REPO_ROOT": f"{repos}/lide-api"},
        )
        assert result.returncode == 2
        assert "only for ticket containers" in result.stderr


class TestDispatchCli:
    """Full-script host route (`cld-brokerctl run`): arguments on the script's own
    command line select CliCaller, so the caller's repo, revision, session and
    targets come from flags and cwd, with no container or docker label read."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SECRETS_STAGE_DIR", str(tmp_path / "stage"))
        return _fakebin(tmp_path, monkeypatch, docker="""
case "$1" in
  inspect) printf '%s\\n' "${FAKE_JJ_VERSION-0.45.1}" ;;
  run) printf 'DOCKER_RUN\\n'; printf '%s\\n' "$@" ;;
esac
""", jj=_FAKE_JJ_VERSION + """
printf '%s\\n' "$*" >> "$FAKE_JJ_LOG"
echo rev123
""", cld="""
printf '%s\\n' "$@"
""")

    @pytest.fixture
    def repo(self, tmp_path):
        _make_store(tmp_path / "my.repo")
        (tmp_path / "my.repo" / "sub").mkdir()
        return tmp_path / "my.repo"

    def _run(self, tmp_path, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, CLD_BROKER_CONF="/nonexistent", FAKE_JJ_LOG=str(tmp_path / "jj.log"),
                   VENV_CACHE_ROOT="")
        env.pop("SSH_ORIGINAL_COMMAND", None)
        return subprocess.run([sys.executable, str(BROKER_PY), *args], cwd=cwd,
                              capture_output=True, text=True, env=env)

    def test_run_tests_defaults_from_cwd(self, tmp_path, repo):
        result = self._run(tmp_path, repo / "sub", "run-tests", "-k", "two words", "-r", "x")
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert f"type=bind,src={repo}/.jj,dst=/repo/.jj" in lines
        assert f"{repo}:/repo" not in lines
        assert "REVISION=rev123" in lines
        assert lines[-5:] == ["runtests:latest", "-k", "two words", "-r", "x"]
        assert (tmp_path / "jj.log").read_text().splitlines() == [
            f"-R {repo} log --no-graph -n1 -r @ -T commit_id"]

    def test_revset_and_repo_flags(self, tmp_path, repo):
        result = self._run(tmp_path, tmp_path, "-C", str(repo), "-r", "main", "run-tests")
        assert result.returncode == 0, result.stderr
        assert "-r main" in (tmp_path / "jj.log").read_text()

    def test_ticket_repo_selector_denied(self, tmp_path, repo):
        result = self._run(tmp_path, repo, "run-tests", "--repo", "lide-api")
        assert result.returncode == 2
        assert "pass -C <path>" in result.stderr

    def test_no_repo_above_cwd(self, tmp_path):
        result = self._run(tmp_path, tmp_path, "list-containers")
        assert result.returncode == 3
        assert "no repo at or above" in result.stderr

    @pytest.mark.parametrize(
        "flags,parent",
        [([], "cld_host_my-repo"), (["-s", "cld_mine"], "cld_mine")],
        ids=["default-session-sanitized", "explicit-session"],
    )
    def test_session_becomes_task_agent_parent(self, tmp_path, repo, flags, parent):
        result = self._run(tmp_path, repo, *flags, "task-agent", "status")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["task-agent", "status", "--parent", parent]

    def test_start_reaches_a_registered_repo(self, tmp_path, repo, monkeypatch):
        (tmp_path / "other" / ".jj").mkdir(parents=True)
        _write_registry(tmp_path, f'[repos.other]\npath = "{tmp_path}/other"\n')
        monkeypatch.setenv("HOME", str(tmp_path))
        result = self._run(tmp_path, repo, "task-agent", "start", "--repo", "other", "@task")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[:5] == ["task-agent", "start", "--parent", "cld_host_my-repo", "@task"]

    def test_bad_session_denied(self, tmp_path, repo):
        result = self._run(tmp_path, repo, "-s", "../x", "list-containers")
        assert result.returncode == 2
        assert "bad session id" in result.stderr


class TestSecretCopyMounts:
    """run-tests mounts only the broker's staged copy of `.env`, never the source."""

    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    def _run_tests(self, repo_path, monkeypatch, pytest_argv):
        """The `docker run` argv of run_tests, with the child stub."""
        calls = []
        monkeypatch.setattr(broker, "run_child", calls.append)
        monkeypatch.setattr(broker, "_venv_cache_args", lambda repo, image: [])
        broker.run_tests(str(repo_path), "rev", broker.resolve_secrets_env_file(str(repo_path)), "", pytest_argv)
        return calls[0]

    def test_run_tests_mounts_only_the_copy(self, repo, stage, monkeypatch):
        (repo / ".env").write_text("A=1\n")
        argv = self._run_tests(repo, monkeypatch, ["-k", "x"])
        mount = next(spec for spec in _mount_specs(argv) if "dst=/secrets/.env" in spec)
        copy = mount.split(",")[1].removeprefix("src=")
        assert mount == f"type=bind,src={copy},dst=/secrets/.env,readonly"
        assert Path(copy).parent == stage
        assert _mode(Path(copy)) == 0o600
        assert not any(str(repo / ".env") in arg for arg in argv)

    def test_run_tests_without_env_mounts_nothing(self, repo, monkeypatch):
        argv = self._run_tests(repo, monkeypatch, [])
        assert "/secrets/.env" not in " ".join(argv)

    def test_run_tests_dispatch_refuses_a_symlinked_env(self, repo, tmp_path, monkeypatch):
        (tmp_path / "outside.env").write_text("A=1\n")
        (repo / ".env").symlink_to(tmp_path / "outside.env")
        monkeypatch.setattr(broker, "run_child", lambda argv: pytest.fail("docker run reached"))
        monkeypatch.setattr(broker, "_venv_cache_args", lambda repo, image: [])
        monkeypatch.setattr(broker.CliCaller, "revision", lambda self, repo: "rev")
        with pytest.raises(Denied) as excinfo:
            broker.action_run_tests(broker.CliCaller("cld_cli", str(repo), "@"), [])
        assert f"denied: secrets file {repo}/.env: symlink at .env" in str(excinfo.value)

    def test_dispatch_mounts_no_checkout_file(self, repo, monkeypatch):
        (repo / ".env").write_text("A=1\n")
        (repo / "checkout-file.txt").write_text("x")
        calls = []
        monkeypatch.setattr(broker, "run_child", calls.append)
        monkeypatch.setattr(broker, "_venv_cache_args", lambda repo, image: [])
        monkeypatch.setattr(broker.CliCaller, "revision", lambda self, repo: "rev")
        broker.action_run_tests(broker.CliCaller("cld_cli", str(repo), "@"), ["-k", "x"])
        assert not any(str(repo / ".env") in arg or str(repo / "checkout-file.txt") in arg for arg in calls[0])
        assert calls[0][-2:] == ["-k", "x"]

    def test_the_secrets_copy_is_mounted_beside_the_rows(self, repo, monkeypatch):
        (repo / ".env").write_text("A=1\n")
        argv = self._run_tests(repo, monkeypatch, [])
        specs = _mount_specs(argv)
        assert len(specs) == 12
        assert sum("dst=/secrets/.env,readonly" in spec for spec in specs) == 1
