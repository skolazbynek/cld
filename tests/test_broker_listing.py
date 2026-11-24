"""list-containers and list-repos cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cld_broker import caller
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _fakebin, _write_registry, conf, host_jj_version, repo, runner_image_jj, stage,
)

BROKER_PY = Path(__file__).resolve().parent.parent / "broker" / "cld-broker.py"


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
        body = {"v": 1, "action": action, "repo": "", "args": argv}
        env = dict(os.environ, CLD_BROKER_CONF="/nonexistent", HOME=str(home),
                   SSH_ORIGINAL_COMMAND="request", CLD_BROKER_SESSION="t.x",
                   FAKE_LABELS=f"org.cld.repo.mounted={home}/mounted\n")
        return subprocess.run([sys.executable, str(BROKER_PY)], input=json.dumps(body),
                              capture_output=True, text=True, env=env, cwd=home)

    def test_list_repos_marks_the_callers_mounts(self, home):
        result = self._dispatch(home, "list-repos", [])
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            f"registered\t{home}/registered\tno", f"mounted\t{home}/mounted\tyes"]

    def test_list_repos_empty_registry(self, tmp_path):
        result = self._dispatch(tmp_path, "list-repos", [])
        assert (result.returncode, result.stdout) == (0, "")
