"""task-agent action cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from cld_broker import caller, core, output
from cld_broker.actions import task_agent
from cld_broker.caller import ContainerState
from cld_broker.contract import Denied
from tests.broker_fakes import _fakebin, _write_registry, conf  # noqa: F401 -- fixture


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    monkeypatch.setattr(core, "REGISTRY", {action.name: action for action in task_agent.ACTION})


def _forwarded(out: str) -> list[str]:
    """The fake `cld` prints its cwd first, then its argv (which starts with the action)."""
    lines = out.splitlines()
    assert lines[0].startswith("CWD ")
    return lines[1:]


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
        return core.registry_repo(caller.LabelCaller("t.x", kind, "/v1/root"), selector)

    @pytest.mark.parametrize(
        "selector,expected",
        [("mounted", "mounted"), ("registered", "registered"), ("", "mounted")],
        ids=["mount-wins", "registry-fallback", "single-mount-default"],
    )
    def test_resolves(self, tmp_path, selector, expected):
        assert self._resolve(selector) == f"{tmp_path}/{expected}"

    def test_v1_kind_reaches_the_registry(self, tmp_path):
        assert self._resolve("registered", kind="task-agent") == f"{tmp_path}/registered"

    def test_neither_mounted_nor_registered_denied(self):
        with pytest.raises(Denied) as excinfo:
            self._resolve("nope")
        message = str(excinfo.value)
        assert "not one of t.x's mounted repos" in message
        assert "cld repos add nope" in message

    def test_registered_path_must_be_a_repo(self):
        with pytest.raises(Denied) as excinfo:
            self._resolve("bare")
        assert "is not a repo" in str(excinfo.value)

    def test_several_mounts_without_name_denied_listing_them(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_LABELS", f"org.cld.repo.a={tmp_path}/mounted\norg.cld.repo.b={tmp_path}/mounted\n")
        with pytest.raises(Denied) as excinfo:
            self._resolve("")
        assert "pass --repo <name> (mounted: a b)" in str(excinfo.value)


class TestDispatchTaskAgent:
    """The sshd route for the task-agent action from a ticket caller: start reaches a mounted
    or registry-only repo, and the other ops run with no repo at all."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        return _fakebin(tmp_path, monkeypatch, docker="""
cmd="$1"; shift
[ "$cmd" = inspect ] || exit 1
case "$*" in
  *range*) printf '%s' "${FAKE_LABELS:-}" ;;
esac
""", cld="""
printf 'CWD %s\\n' "$PWD"
printf '%s\\n' "$@"
""")

    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        for name in ("mounted", "registered"):
            (tmp_path / name / ".jj").mkdir(parents=True)
        _write_registry(tmp_path, f'''
[repos.registered]
path = "{tmp_path}/registered"
[repos.mounted]
path = "{tmp_path}/mounted"
''')
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("FAKE_LABELS", f"org.cld.repo.mounted={tmp_path}/mounted\n"
                                          f"org.cld.repo.other={tmp_path}/mounted\n")
        monkeypatch.setattr(caller, "container_state", lambda name: ContainerState(True, "ticket", ""))
        return tmp_path

    def _dispatch(self, action: str, argv: list[str], repo: str = "") -> int:
        body = {"v": 1, "action": action, "repo": repo, "args": argv}
        env = {"SSH_ORIGINAL_COMMAND": "request", "CLD_BROKER_SESSION": "t.x"}
        return core.handle([], env, io.BytesIO(json.dumps(body).encode()))

    @pytest.mark.parametrize("name", ["mounted", "registered"])
    def test_start_runs_in_the_selected_repo(self, home, capfd, name):
        code = self._dispatch("task-agent", ["start", "@task", "-n", "s"], repo=name)
        out, err = capfd.readouterr()
        assert code == 0, err
        assert out.splitlines() == [
            f"CWD {home}/{name}", "task-agent", "start", "--parent", "t.x", "--name", "s", "@task"]

    def test_start_on_a_git_repo_is_denied_before_cld_runs(self, home, capfd):
        (home / "gitrepo" / ".git").mkdir(parents=True)
        _write_registry(home, f"""
[repos.gitrepo]
path = "{home}/gitrepo"
""")
        code = self._dispatch("task-agent", ["start", "@task", "-n", "s"], repo="gitrepo")
        out, err = capfd.readouterr()
        assert code == 81
        assert "task-agents need a jj repo" in err
        assert out == ""

    def test_start_without_repo_on_several_mounts_denied(self, home, capfd):
        code = self._dispatch("task-agent", ["start", "@task", "-n", "s"])
        _out, err = capfd.readouterr()
        assert code == 81
        assert "pass --repo" in err

    def test_start_still_refuses_a_bare_path(self, home, capfd):
        code = self._dispatch("task-agent", ["start", "/etc/passwd"], repo="mounted")
        _out, err = capfd.readouterr()
        assert code == 80
        assert "must be an @ref" in err

    @pytest.mark.parametrize("arg", ["--force", "--parent=cld_other"])
    def test_spoofing_still_denied(self, home, capfd, arg):
        code = self._dispatch("task-agent", ["shutdown", "slug", arg])
        _out, err = capfd.readouterr()
        assert code == 80
        assert "denied" in err

    @pytest.mark.parametrize(
        "argv,forwarded",
        [
            (["status"], ["status", "--parent", "t.x"]),
            (["logs", "slug", "-n", "5"], ["logs", "--tail", "5", "slug"]),
            (["shutdown", "--all"], ["shutdown", "--parent", "t.x", "--all"]),
        ],
        ids=["status", "logs", "shutdown"],
    )
    def test_other_ops_need_no_repo(self, home, capfd, argv, forwarded):
        code = self._dispatch("task-agent", argv)
        out, err = capfd.readouterr()
        assert code == 0, err
        assert _forwarded(out) == ["task-agent", *forwarded]

    def test_a_task_agent_may_not_start(self, home, capfd, monkeypatch):
        monkeypatch.setattr(caller, "container_state",
                            lambda name: ContainerState(True, "task-agent", str(home / "mounted")))
        code = self._dispatch("task-agent", ["start", "@task", "-n", "s"], repo="mounted")
        out, _err = capfd.readouterr()
        assert (code, out) == (81, "")


class TestTaskAgentArgv:
    """A listed value option consumes the next token even when it is `--`, so the action
    refuses that value itself; a bare `--` stays a core option error. The broker's own
    --parent has to come before the caller's tokens."""

    @pytest.fixture(autouse=True)
    def repo(self, tmp_path, monkeypatch):
        (tmp_path / "repo" / ".jj").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(tmp_path))
        return tmp_path / "repo"

    def _handle(self, repo: Path, argv: list[str]) -> int:
        return core.handle(["-C", str(repo), "-s", "cld_cli", "task-agent", *argv], {}, io.BytesIO(b""))

    @pytest.mark.parametrize(
        "argv",
        [["start", "@task", "--", "/etc/passwd"], ["start", "--", "/etc/passwd"], ["start", "-p", "--"],
         ["status", "--"], ["logs", "slug", "--"], ["shutdown", "--", "--all"], ["shutdown", "slug", "--", "--force"]],
        ids=["start-after-ref", "start-first", "start-as-option-value", "status", "logs", "shutdown-all",
             "shutdown-force-behind"],
    )
    def test_double_dash_denied_for_every_op(self, repo, capfd, argv):
        assert self._handle(repo, argv) == 80
        assert "'--' is not accepted" in capfd.readouterr().err

    @pytest.mark.parametrize(
        "argv,forwarded",
        [(["start", "@task", "-n", "s"],
          ["cld", "task-agent", "start", "--parent", "cld_cli", "--name", "s", "@task"]),
         (["status", "slug"], ["cld", "task-agent", "status", "--parent", "cld_cli", "slug"]),
         (["shutdown", "--all"], ["cld", "task-agent", "shutdown", "--parent", "cld_cli", "--all"]),
         (["logs", "slug"], ["cld", "task-agent", "logs", "slug"])],
        ids=["start", "status", "shutdown", "logs-has-no-parent"],
    )
    def test_broker_parent_precedes_the_callers_tokens(self, repo, monkeypatch, argv, forwarded):
        calls = []

        def fake_run_child(argv, *, cwd=None, env=None):
            calls.append(argv)
            return 0

        monkeypatch.setattr(output, "run_child", fake_run_child)
        assert self._handle(repo, argv) == 0
        assert calls == [forwarded]
