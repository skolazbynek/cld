"""run-tests action cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import io
import json
import os
import socket
from pathlib import Path
from typing import NamedTuple

import pytest

from cld_broker import caller, contract, core, host, output, runner, secrets, store
from cld_broker.actions.run_tests import ACTION as RUN_TESTS_ACTION
from cld_broker.actions.run_tests import run_tests
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _FAKE_JJ_VERSION, _fakebin, _make_store, _mode, _mount_specs, _write_registry,
    conf, host_jj_version, repo, runner_image_jj, stage,
)

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})
REGISTRY = {action.name: action for action in RUN_TESTS_ACTION}


class Result(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


def _ssh(session: str, repo_selector: str, argv: list[str], capfd) -> Result:
    body = {"v": 1, "action": "run-tests", "repo": repo_selector, "args": argv}
    env = {"SSH_ORIGINAL_COMMAND": "request", "CLD_BROKER_SESSION": session}
    code = core.handle([], env, io.BytesIO(json.dumps(body).encode()))
    out, err = capfd.readouterr()
    return Result(code, out, err)


def _host(argv: list[str], capfd) -> Result:
    code = core.handle(argv, {}, io.BytesIO(b""))
    out, err = capfd.readouterr()
    return Result(code, out, err)


class TestDispatchRunTests:
    """The ssh route for run-tests: container labels select the caller, its repo, revision and
    `.env`, and `docker run` gets only the store rows plus the broker's staged secret copy."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch, conf):
        conf.update({"REQUEST_LOG": str(tmp_path / "requests.log"),
                     "SECRETS_STAGE_DIR": str(tmp_path / "stage"), "VENV_CACHE_ROOT": ""})
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(core, "REGISTRY", REGISTRY)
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

    @pytest.fixture(autouse=True)
    def running_container(self, monkeypatch):
        """The ssh route's container labels come from the fake `docker inspect` env."""
        monkeypatch.setattr(caller, "container_state", lambda name: caller.ContainerState(
            True, os.environ.get("FAKE_KIND", ""), os.environ.get("FAKE_REPO_ROOT", "")))

    @pytest.fixture
    def repos(self, tmp_path):
        for name in ("lide-api", "diskuze-api"):
            _make_store(tmp_path / name)
        return tmp_path

    def test_ticket_caller_with_repo_flag(self, repos, monkeypatch, capfd):
        labels = (
            f"org.cld.repo.lide-api={repos}/lide-api\n"
            f"org.cld.repo.diskuze-api={repos}/diskuze-api\n"
        )
        monkeypatch.setenv("FAKE_KIND", "ticket")
        monkeypatch.setenv("FAKE_LABELS", labels)
        result = _ssh("t.x", "diskuze-api", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        assert f"--mount type=bind,src={repos}/diskuze-api/.jj,dst=/repo/.jj " in result.stdout
        assert f"{repos}/diskuze-api:/repo" not in result.stdout
        assert "-e REVISION=rev123" in result.stdout
        assert result.stdout.rstrip().endswith("runtests:latest -k login")
        assert "--repo" not in result.stdout

    def test_ticket_caller_multi_repo_without_flag_denied(self, repos, monkeypatch, capfd):
        labels = (
            f"org.cld.repo.lide-api={repos}/lide-api\n"
            f"org.cld.repo.diskuze-api={repos}/diskuze-api\n"
        )
        monkeypatch.setenv("FAKE_KIND", "ticket")
        monkeypatch.setenv("FAKE_LABELS", labels)
        result = _ssh("t.x", "", ["-k", "login"], capfd)
        assert result.returncode == 81
        assert "pass --repo" in result.stderr

    def test_v1_caller_unchanged(self, repos, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        result = _ssh("a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        assert f"--mount type=bind,src={repos}/lide-api/.jj,dst=/repo/.jj " in result.stdout
        assert f"{repos}/lide-api:/repo" not in result.stdout
        assert result.stdout.rstrip().endswith("runtests:latest -k login")

    @pytest.mark.parametrize("version", ["0.37.0", ""], ids=["old-jj", "no-label"])
    def test_runner_image_with_an_old_jj_denied(self, repos, version, monkeypatch, capfd):
        monkeypatch.setattr(host, "label",
                            lambda container, key: version if key == store._JJ_VERSION_LABEL else "")
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        result = _ssh("a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 81
        assert "org.cld.jj-version" in result.stderr
        assert "DOCKER_RUN" not in result.stdout

    def test_venv_cache_wired(self, repos, tmp_path, monkeypatch, capfd, conf):
        cache = tmp_path / "cache"
        conf["VENV_CACHE_ROOT"] = str(cache)
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        result = _ssh("a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        own = runner.venv_cache_dir(str(cache), str(repos / "lide-api"))
        assert f"-v {own}:/cache" in result.stdout
        assert f"-v {cache}:/cache" not in result.stdout
        assert "-e VENV_CACHE_IMAGE_ID=sha256:img123" in result.stdout
        assert all((Path(own) / d).is_dir() for d in ("venvs", "poetry", "locks"))
        assert not any((cache / d).exists() for d in ("venvs", "poetry", "locks"))

    def test_venv_cache_disabled(self, repos, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        result = _ssh("a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        assert ":/cache" not in result.stdout
        assert "VENV_CACHE_IMAGE_ID" not in result.stdout

    def test_callers_agent_mounted(self, repos, tmp_path, monkeypatch, capfd):
        """The run gets the ssh-agent socket already mounted into the caller."""
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(tmp_path / "agent.sock"))
            monkeypatch.setenv("FAKE_AGENT", str(tmp_path / "agent.sock"))
            result = _ssh("a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        assert f"-v {tmp_path}/agent.sock:/run/ssh-agent.sock -e SSH_AUTH_SOCK=/run/ssh-agent.sock" in result.stdout

    @pytest.mark.parametrize("agent,warned", [("", False), ("/gone/agent.sock", True)],
                             ids=["caller-has-none", "dead-socket"])
    def test_no_usable_agent_runs_keyless(self, repos, agent, warned, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        monkeypatch.setenv("FAKE_AGENT", agent)
        result = _ssh("a.t1.fix", "", ["-k", "login"], capfd)
        assert result.returncode == 0, result.stderr
        assert "SSH_AUTH_SOCK" not in result.stdout
        assert ("not a live socket" in result.stderr) == warned

    def test_v1_caller_repo_flag_denied(self, repos, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_KIND", "task-agent")
        monkeypatch.setenv("FAKE_REPO_ROOT", f"{repos}/lide-api")
        result = _ssh("a.t1.fix", "lide-api", ["-k", "login"], capfd)
        assert result.returncode == 80
        assert "only for ticket containers" in result.stderr


class TestDispatchCli:
    """The host route (`cld-brokerctl run`): arguments select CliCaller, so the caller's repo,
    revision and session come from flags and cwd, with no container or docker label read."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch, conf):
        conf.update({"REQUEST_LOG": str(tmp_path / "requests.log"),
                     "SECRETS_STAGE_DIR": str(tmp_path / "stage"), "VENV_CACHE_ROOT": ""})
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(core, "REGISTRY", REGISTRY)
        return _fakebin(tmp_path, monkeypatch, docker="""
case "$1" in
  inspect) printf '%s\\n' "${FAKE_JJ_VERSION-0.45.1}" ;;
  run) printf 'DOCKER_RUN\\n'; printf '%s\\n' "$@" ;;
esac
""", jj=_FAKE_JJ_VERSION + """
printf '%s\\n' "$*" >> "$FAKE_JJ_LOG"
echo rev123
""")

    @pytest.fixture
    def repo(self, tmp_path):
        _make_store(tmp_path / "my.repo")
        (tmp_path / "my.repo" / "sub").mkdir()
        return tmp_path / "my.repo"

    def test_run_tests_defaults_from_cwd(self, tmp_path, repo, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
        monkeypatch.chdir(repo / "sub")
        result = _host(["run-tests", "-k", "two words", "-r", "x"], capfd)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert f"type=bind,src={repo}/.jj,dst=/repo/.jj" in lines
        assert f"{repo}:/repo" not in lines
        assert "REVISION=rev123" in lines
        assert lines[-5:] == ["runtests:latest", "-k", "two words", "-r", "x"]
        assert (tmp_path / "jj.log").read_text().splitlines() == [
            f"-R {repo} log --no-graph -n1 -r @ -T commit_id"]

    def test_revset_and_repo_flags(self, tmp_path, repo, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
        result = _host(["-C", str(repo), "-r", "main", "run-tests"], capfd)
        assert result.returncode == 0, result.stderr
        assert "-r main" in (tmp_path / "jj.log").read_text()

    def test_ticket_repo_selector_denied(self, repo, capfd):
        result = _host(["--repo", "lide-api", "-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 80
        assert "pass -C <path>" in result.stderr

    def test_no_repo_above_cwd(self, tmp_path, monkeypatch, capfd):
        monkeypatch.chdir(tmp_path)
        result = _host(["run-tests"], capfd)
        assert result.returncode == 81
        assert "no repo at or above" in result.stderr

    @pytest.mark.parametrize(
        "flags,parent",
        [([], "cld_host_my-repo"), (["-s", "cld_mine"], "cld_mine")],
        ids=["default-session-sanitized", "explicit-session"],
    )
    def test_session_becomes_task_agent_parent(self, tmp_path, repo, flags, parent, monkeypatch, capfd):
        seen = []
        action = contract.Action("task-agent", {"status": contract.Op(
            run=lambda req: seen.append(req.caller.name) or 0, kinds=ALL_KINDS)})
        monkeypatch.setattr(core, "REGISTRY", {"task-agent": action})
        result = _host([*flags, "-C", str(repo), "task-agent", "status"], capfd)
        assert result.returncode == 0, result.stderr
        assert seen == [parent]

    def test_start_reaches_a_registered_repo(self, tmp_path, repo, monkeypatch, capfd):
        (tmp_path / "other" / ".jj").mkdir(parents=True)
        _write_registry(tmp_path, f'[repos.other]\npath = "{tmp_path}/other"\n')
        monkeypatch.setenv("HOME", str(tmp_path))
        seen = []
        action = contract.Action("task-agent", {"start": contract.Op(
            run=lambda req: seen.append(req.repo) or 0, kinds=ALL_KINDS, repo="registry")})
        monkeypatch.setattr(core, "REGISTRY", {"task-agent": action})
        result = _host(["--repo", "other", "-C", str(repo), "task-agent", "start", "@task"], capfd)
        assert result.returncode == 0, result.stderr
        assert seen == [str(tmp_path / "other")]

    def test_bad_session_denied(self, repo, capfd):
        result = _host(["-s", "../x", "-C", str(repo), "list-containers"], capfd)
        assert result.returncode == 80
        assert "bad session id" in result.stderr


class TestSecretCopyMounts:
    """run-tests mounts only the broker's staged copy of `.env`, never the source."""

    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    @pytest.fixture(autouse=True)
    def registry(self, monkeypatch):
        monkeypatch.setattr(core, "REGISTRY", REGISTRY)

    def _request(self, repo_path, args: list[str]) -> contract.Request:
        return contract.Request(
            caller=caller.CliCaller("cld_cli", str(repo_path), "@"), action="run-tests", op="",
            repo=str(repo_path), revision="rev", secrets=secrets.resolve_secrets_env_file(str(repo_path)),
            args=args, options={}, flags=frozenset(), masker=output.Masker())

    def _run_tests(self, repo_path, monkeypatch, pytest_argv):
        """The `docker run` argv of run_tests, with the child stub."""
        calls = []
        monkeypatch.setattr(output, "run_child", lambda argv: calls.append(argv) or 0)
        run_tests(self._request(repo_path, pytest_argv))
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

    def test_run_tests_dispatch_refuses_a_symlinked_env(self, repo, tmp_path, monkeypatch, capfd):
        (tmp_path / "outside.env").write_text("A=1\n")
        (repo / ".env").symlink_to(tmp_path / "outside.env")
        monkeypatch.setattr(output, "run_child", lambda argv: pytest.fail("docker run reached"))
        monkeypatch.setattr(caller.CliCaller, "revision", lambda self, repo: "rev")
        result = _host(["-C", str(repo), "run-tests"], capfd)
        assert result.returncode == 81
        assert f"denied: secrets file {repo}/.env: symlink at .env" in result.stderr

    def test_dispatch_mounts_no_checkout_file(self, repo, monkeypatch, capfd):
        (repo / ".env").write_text("A=1\n")
        (repo / "checkout-file.txt").write_text("x")
        calls = []
        monkeypatch.setattr(output, "run_child", lambda argv: calls.append(argv) or 0)
        monkeypatch.setattr(caller.CliCaller, "revision", lambda self, repo: "rev")
        result = _host(["-C", str(repo), "run-tests", "-k", "x"], capfd)
        assert result.returncode == 0, result.stderr
        assert not any(str(repo / ".env") in arg or str(repo / "checkout-file.txt") in arg for arg in calls[0])
        assert calls[0][-2:] == ["-k", "x"]

    def test_the_secrets_copy_is_mounted_beside_the_rows(self, repo, monkeypatch):
        (repo / ".env").write_text("A=1\n")
        argv = self._run_tests(repo, monkeypatch, [])
        specs = _mount_specs(argv)
        assert len(specs) == 12
        assert sum("dst=/secrets/.env,readonly" in spec for spec in specs) == 1
