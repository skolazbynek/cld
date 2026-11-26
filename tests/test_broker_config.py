"""The read-only `config` action: every effective repo broker setting with its source
(docs/design-broker-test-jobs.md sections 7.5 and 10.1)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from cld_broker import caller, contract, core, output, settings
from cld_broker.actions import config
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _write_cld_config,
    conf,
    repo,
)


def _request(path: Path) -> contract.Request:
    return contract.Request(
        caller=caller.CliCaller("cld_host_repo", str(path), "@"), action="config", op="",
        repo=str(path), revision=None, secrets=None, args=[], options={}, flags=frozenset(),
        masker=output.Masker(),
    )


def _run(path: Path, capsys) -> tuple[int, str]:
    code = config.ACTION[0].ops[""].run(_request(path))
    return code, capsys.readouterr().out


def _line(out: str, key: str) -> str:
    return next(line for line in out.splitlines() if line.startswith(f"{key} = "))


@pytest.fixture
def run(tmp_path, monkeypatch, conf):
    """The request through core, so the exit code and the request-wide masking are real."""
    conf["REQUEST_LOG"] = str(tmp_path / "requests.log")
    conf["SECRETS_STAGE_DIR"] = str(tmp_path / "stage")
    conf["VENV_CACHE_ROOT"] = ""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def go(path: Path) -> int:
        return core.handle(["-C", str(path), "config"], {}, io.BytesIO(b""))
    return go


class TestConfigAction:
    def test_absent_file_lists_the_defaults(self, repo, capsys):
        code, out = _run(repo, capsys)
        assert code == 0
        assert out.splitlines()[0] == "file: .cld/config.toml (not found)"
        assert _line(out, "project_dir").endswith("# default")
        assert _line(out, "timezone").endswith("# default")
        assert _line(out, "tests.max_runtime").endswith("# broker.conf TESTS_MAX_RUNTIME")
        assert _line(out, "server.port").endswith("# default")

    def test_every_key_with_its_section_source(self, repo, capsys):
        _write_cld_config(repo, """
[broker]
project_dir = "api"
timezone = "Europe/Prague"
install_args = ["--only", "main"]

[broker.tests]
addopts = ["-x"]
max_runtime = 60

[broker.server]
command = "poetry run serve"
port = 9000
health_path = "/health"
note = "needs MariaDB"
""")
        code, out = _run(repo, capsys)
        assert code == 0
        assert out.splitlines()[0] == "file: .cld/config.toml (found)"
        assert _line(out, "project_dir").startswith('project_dir = "api"')
        assert _line(out, "project_dir").endswith("# [broker]")
        assert _line(out, "timezone").endswith("# [broker]")
        assert _line(out, "tests.addopts").endswith("# [broker.tests]")
        assert _line(out, "server.command").endswith("# [broker.server]")
        assert _line(out, "server.note").endswith("# [broker.server]")

    def test_legacy_keys_are_marked_with_a_move_hint(self, repo, capsys):
        _write_cld_config(repo, """
pyproject_dir = "api"
graphql_command = "serve"
graphql_port = "9000"
graphql_health_path = "/ready"
""")
        code, out = _run(repo, capsys)
        assert code == 0
        assert _line(out, "project_dir").endswith("# legacy pyproject_dir")
        assert _line(out, "server.command").endswith("# legacy graphql_command")
        assert _line(out, "server.port").endswith("# legacy graphql_port")
        assert _line(out, "server.health_path").endswith("# legacy graphql_health_path")
        assert "warning: legacy key graphql_command: move it to [broker.server] command" in out
        assert "warning: legacy key pyproject_dir: move it to [broker] project_dir" in out

    def test_a_broker_value_beats_legacy_and_only_settings_warns(self, repo, capsys):
        _write_cld_config(repo, 'graphql_command = "old"\n\n[broker.server]\ncommand = "new"\n')
        code, out = _run(repo, capsys)
        assert code == 0
        assert _line(out, "server.command").endswith("# [broker.server]")
        assert "warning: [broker] server.command overrides legacy key graphql_command" in out
        assert "move it to [broker.server] command" not in out

    def test_unknown_keys_warn_once_through_core(self, repo, run, capsys):
        _write_cld_config(repo, "[broker]\nmystery = 1\n[broker.tests]\nodd = 2\n")
        assert run(repo) == 0
        out, err = capsys.readouterr()
        # The core reports the base section for the request; the action reports only the rest.
        assert err.count("unknown key mystery in [broker]") == 1
        assert "unknown key mystery in [broker]" not in out
        assert out.count("unknown key odd in [broker.tests]") == 1

    def test_a_runtime_above_the_cap_is_shown_clamped(self, repo, conf, capsys):
        conf["TESTS_MAX_RUNTIME"] = "7200"
        _write_cld_config(repo, """
[broker.tests]
max_runtime = 99999
""")
        code, out = _run(repo, capsys)
        assert code == 0
        tests = _line(out, "tests.max_runtime")
        assert tests.startswith("tests.max_runtime = 7200")
        assert "clamped to broker.conf TESTS_MAX_RUNTIME" in tests

    def test_a_bad_tests_section_prints_in_place_and_still_lists_the_rest(self, repo, capsys):
        _write_cld_config(repo, '[broker.tests]\nmax_runtime = "soon"\n[broker.server]\nport = 9000\n')
        with pytest.raises(settings.SettingsError) as excinfo:
            config.ACTION[0].ops[""].run(_request(repo))
        out = capsys.readouterr().out
        assert "error: " in out
        assert "tests.max_runtime" in out
        assert _line(out, "server.port").endswith("# [broker.server]")
        assert "tests.max_runtime" in str(excinfo.value)

    def test_a_bad_tests_section_exits_81_through_core(self, repo, run, capsys):
        _write_cld_config(repo, '[broker.tests]\nmax_runtime = "soon"\n')
        assert run(repo) == contract.EXIT_DENIED
        out, err = capsys.readouterr()
        assert "tests.max_runtime" in out
        assert "server.port = 8000" in out
        assert "denied: " in err

    def test_a_legacy_suite_setting_is_an_unknown_key_warning(self, repo, capsys):
        _write_cld_config(repo, '[broker.tests]\ndefault_suite = "unit"\n')
        code, out = _run(repo, capsys)
        assert code == 0
        assert "tests.default_suite" not in out
        assert "unknown key default_suite in [broker.tests]" in out

    def test_a_base_error_fails_the_secrets_step_first(self, repo, run, capsys):
        _write_cld_config(repo, '[broker]\nproject_dir = "/etc"\n')
        assert run(repo) == contract.EXIT_DENIED
        out, err = capsys.readouterr()
        assert out == ""
        assert "project_dir" in err

    def test_env_values_in_the_listing_are_masked(self, repo, run, capsys):
        secret = "supersecretvalue"
        _write_cld_config(repo, f'[broker.server]\ncommand = "serve --token {secret}"\n')
        (repo / ".env").write_text(f"TOKEN={secret}\n")
        assert run(repo) == 0
        out = capsys.readouterr().out
        assert secret not in out
        assert "<redacted:env>" in out
