"""task-agent action cases (migrated from tests/test_broker_script.py; design section 6.5)."""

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
broker = LegacyBroker("cld_broker.actions.task_agent")


def _exit_code(excinfo) -> int:
    return excinfo.value.code

class TestResolveTaskAgentRepo:
    """task-agent start's --repo resolves mount-first, then the host registry --
    unlike Caller.repo, which stays mounted-only for run-tests/graphql."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        for name in ("mounted", "registered"):
            (tmp_path / name / ".jj").mkdir(parents=True)
        (tmp_path / "bare").mkdir()
        _write_registry(tmp_path, f'''
[repos.registered]
path = "{tmp_path}/registered"
[repos.bare]
path = "{tmp_path}/bare"
[repos.mounted]
path = "/registry/loses"
''')
        monkeypatch.setenv("FAKE_LABELS", f"org.cld.repo.mounted={tmp_path}/mounted\n")
        _fakebin(tmp_path, monkeypatch, docker='printf "%s" "$FAKE_LABELS"\n')

    def _resolve(self, selector: str, kind: str = "ticket") -> str:
        return broker.resolve_task_agent_repo(broker.LabelCaller("t.x", kind, "/v1/root"), selector)

    @pytest.mark.parametrize(
        "selector,expected",
        [("mounted", "mounted"), ("registered", "registered"), ("", "mounted")],
        ids=["mount-wins", "registry-fallback", "single-mount-default"],
    )
    def test_resolves(self, tmp_path, selector, expected):
        assert self._resolve(selector) == f"{tmp_path}/{expected}"

    def test_v1_kind_reaches_the_registry(self, tmp_path):
        assert self._resolve("registered", kind="task-agent") == f"{tmp_path}/registered"

    def test_neither_mounted_nor_registered_denied(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            self._resolve("nope")
        assert _exit_code(excinfo) == 3
        err = capsys.readouterr().err
        assert "not one of t.x's mounted repos" in err
        assert "cld repos add nope" in err

    def test_registered_path_must_be_a_repo(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            self._resolve("bare")
        assert _exit_code(excinfo) == 3
        assert "is not a repo" in capsys.readouterr().err

    def test_several_mounts_without_name_denied_listing_them(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("FAKE_LABELS", f"org.cld.repo.a={tmp_path}/mounted\norg.cld.repo.b={tmp_path}/mounted\n")
        with pytest.raises(SystemExit) as excinfo:
            self._resolve("")
        assert _exit_code(excinfo) == 3
        assert "pass --repo <name> (mounted: a b)" in capsys.readouterr().err



class TestDispatchTaskAgent:
    """Full-script sshd route for the task-agent and list-repos actions from a
    ticket caller: start reaches a mounted or registry-only repo, and the other
    ops run with no repo at all -- they used to be refused for every ticket."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        return _fakebin(tmp_path, monkeypatch, docker="""
cmd="$1"; shift
[ "$cmd" = inspect ] || exit 1
case "$*" in
  *org.cld.kind*) printf 'ticket\\n' ;;
  *range*)        printf '%s' "${FAKE_LABELS:-}" ;;
esac
""", cld="""
printf 'CWD %s\\n' "$PWD"
printf '%s\\n' "$@"
""")

    @pytest.fixture
    def home(self, tmp_path):
        for name in ("mounted", "registered"):
            (tmp_path / name / ".jj").mkdir(parents=True)
        _write_registry(tmp_path, f'''
[repos.registered]
path = "{tmp_path}/registered"
[repos.mounted]
path = "{tmp_path}/mounted"
''')
        return tmp_path

    def _dispatch(self, home: Path, action: str, argv: list) -> subprocess.CompletedProcess:
        payload = base64.b64encode(b"".join(a.encode() + b"\0" for a in argv)).decode()
        env = dict(os.environ, CLD_BROKER_CONF="/nonexistent", HOME=str(home),
                   SSH_ORIGINAL_COMMAND=f"{action} t.x {payload}",
                   FAKE_LABELS=f"org.cld.repo.mounted={home}/mounted\norg.cld.repo.other={home}/mounted\n")
        return subprocess.run([sys.executable, str(BROKER_PY)], capture_output=True, text=True, env=env, cwd=home)

    @pytest.mark.parametrize("name", ["mounted", "registered"])
    def test_start_runs_in_the_selected_repo(self, home, name):
        result = self._dispatch(home, "task-agent", ["start", "--repo", name, "@task", "-n", "s"])
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            f"CWD {home}/{name}", "task-agent", "start", "--parent", "t.x", "@task", "-n", "s"]

    def test_start_on_a_git_repo_is_denied_before_cld_runs(self, home):
        (home / "gitrepo" / ".git").mkdir(parents=True)
        _write_registry(home, f"""
[repos.gitrepo]
path = "{home}/gitrepo"
""")
        result = self._dispatch(home, "task-agent", ["start", "--repo", "gitrepo", "@task", "-n", "s"])
        assert result.returncode == 3
        assert "task-agents need a jj repo" in result.stderr
        assert result.stdout == ""

    def test_start_without_repo_on_several_mounts_denied(self, home):
        result = self._dispatch(home, "task-agent", ["start", "@task", "-n", "s"])
        assert result.returncode == 3
        assert "pass --repo" in result.stderr

    def test_start_still_refuses_a_bare_path(self, home):
        result = self._dispatch(home, "task-agent", ["start", "--repo", "mounted", "/etc/passwd"])
        assert result.returncode == 2
        assert "must be an @ref" in result.stderr

    @pytest.mark.parametrize("arg", ["--force", "--parent=cld_other"])
    def test_spoofing_still_denied(self, home, arg):
        result = self._dispatch(home, "task-agent", ["shutdown", "slug", arg])
        assert result.returncode == 2
        assert "denied" in result.stderr

    @pytest.mark.parametrize(
        "argv,forwarded",
        [
            (["status"], ["status", "--parent", "t.x"]),
            (["logs", "slug", "-n", "5"], ["logs", "slug", "-n", "5"]),
            (["shutdown", "--all"], ["shutdown", "--parent", "t.x", "--all"]),
        ],
        ids=["status", "logs", "shutdown"],
    )
    def test_other_ops_need_no_repo(self, home, argv, forwarded):
        result = self._dispatch(home, "task-agent", argv)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [f"CWD {home}", "task-agent", *forwarded]


class TestTaskAgentArgv:
    """`--` ends option parsing on the host, so a token after it would be a bare positional that
    skips the @ref check; the broker's own --parent has to come before the caller's tokens."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        (tmp_path / "repo").mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(broker, "stage_agent_socket", lambda: None)
        monkeypatch.setattr(broker, "_exec", lambda argv: pytest.fail(f"exec {argv}"))
        return tmp_path

    def _denied(self, capsys, argv: list[str]) -> str:
        with pytest.raises(SystemExit) as excinfo:
            broker.action_task_agent(broker.CliCaller("cld_cli", "/nonexistent", "@"), argv)
        assert _exit_code(excinfo) == 2
        return capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [["start", "@task", "--", "/etc/passwd"], ["start", "--", "/etc/passwd"], ["start", "-p", "--"],
         ["status", "--"], ["logs", "slug", "--"], ["shutdown", "--", "--all"], ["shutdown", "slug", "--", "--force"]],
        ids=["start-after-ref", "start-first", "start-as-option-value", "status", "logs", "shutdown-all",
             "shutdown-force-behind"],
    )
    def test_double_dash_denied_for_every_op(self, capsys, argv):
        assert "'--' is not accepted" in self._denied(capsys, argv)

    @pytest.mark.parametrize(
        "argv,forwarded",
        [(["start", "@task", "-n", "s"], ["start", "--parent", "cld_cli", "@task", "-n", "s"]),
         (["status", "slug"], ["status", "--parent", "cld_cli", "slug"]),
         (["shutdown", "--all"], ["shutdown", "--parent", "cld_cli", "--all"]),
         (["logs", "slug"], ["logs", "slug"])],
        ids=["start", "status", "shutdown", "logs-has-no-parent"],
    )
    def test_broker_parent_precedes_the_callers_tokens(self, tmp_path, monkeypatch, argv, forwarded):
        calls = []
        monkeypatch.setattr(broker, "_exec", calls.append)
        broker.action_task_agent(broker.CliCaller("cld_cli", str(tmp_path / "repo"), "@"), argv)
        assert calls == [["cld", "task-agent", *forwarded]]

