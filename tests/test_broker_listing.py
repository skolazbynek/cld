"""list-containers and list-repos cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import io
import json

import pytest

from cld_broker import caller, core
from cld_broker.actions import listing
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _fakebin, _write_registry, conf, host_jj_version, repo, runner_image_jj, stage,
)


@pytest.fixture(autouse=True)
def broker_env(tmp_path, monkeypatch, conf):
    """In-process dispatch: the request log and stage dir stay in the test's temp tree, and the
    registry holds only this module's actions."""
    conf.update({"REQUEST_LOG": str(tmp_path / "requests.log"),
                 "SECRETS_STAGE_DIR": str(tmp_path / "stage"), "VENV_CACHE_ROOT": ""})
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(core, "REGISTRY", {action.name: action for action in listing.ACTION})


@pytest.fixture(autouse=True)
def running_ticket(monkeypatch):
    monkeypatch.setattr(caller, "container_state",
                        lambda name: caller.ContainerState(True, "ticket", "/repo"))


def _ssh(action: str, args: list[str]) -> int:
    body = {"v": 1, "action": action, "repo": "", "args": args}
    env = {"SSH_ORIGINAL_COMMAND": "request", "CLD_BROKER_SESSION": "t.x"}
    return core.handle([], env, io.BytesIO(json.dumps(body).encode()))


class TestListRepos:
    """The ssh route for list-repos: one tab-separated line per registry entry, marked with
    whether the caller has it mounted."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        return _fakebin(tmp_path, monkeypatch, docker="""
cmd="$1"; shift
[ "$cmd" = inspect ] || exit 1
case "$*" in
  *org.cld.kind*) printf 'true|ticket|\\n' ;;
  *range*)        printf '%s' "${FAKE_LABELS:-}" ;;
esac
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
        return tmp_path

    def test_list_repos_marks_the_callers_mounts(self, home, monkeypatch, capfd):
        monkeypatch.setenv("FAKE_LABELS", f"org.cld.repo.mounted={home}/mounted\n")
        assert _ssh("list-repos", []) == 0
        out, _ = capfd.readouterr()
        assert out.splitlines() == [
            f"registered\t{home}/registered\tno", f"mounted\t{home}/mounted\tyes"]

    def test_list_repos_empty_registry(self, tmp_path, monkeypatch, capfd):
        monkeypatch.setenv("HOME", str(tmp_path))
        assert _ssh("list-repos", []) == 0
        assert capfd.readouterr().out == ""
