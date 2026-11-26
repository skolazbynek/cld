"""The repo broker settings of `<repo>/.cld/config.toml` (design sections 7 and 10.1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cld_broker import settings
from cld_broker.contract import HostError
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _write_cld_config,
    conf,
    repo,
)


def _literal(value: str) -> str:
    """A TOML literal string; enough for the values these cases write."""
    return f"'{value}'"


def _section_error(repo: Path, body: str, section: str) -> str:
    _write_cld_config(repo, body)
    loaded = settings.load_settings(str(repo))
    with pytest.raises(settings.SettingsError) as excinfo:
        getattr(loaded, section)
    return str(excinfo.value)


class TestLoadSettings:
    def test_defaults_without_a_file(self, repo):
        loaded = settings.load_settings(str(repo))
        assert loaded.base == settings.BaseSettings(".", "", ["--all-extras", "--all-groups"])
        assert loaded.tests == settings.TestsSettings(
            ["--tb=short", "--disable-warnings", "-q", "--maxfail=30"], 7200)
        assert loaded.server == settings.ServerSettings("", 8000, "/graphql", "")
        assert loaded.warnings == []

    def test_an_empty_file_gives_the_defaults(self, repo):
        _write_cld_config(repo, "")
        assert settings.load_settings(str(repo)).server.port == 8000

    def test_every_key(self, repo):
        _write_cld_config(repo, """
[broker]
project_dir = "api"
timezone = "Europe/Prague"
install_args = ["--only", "main"]

[broker.tests]
addopts = ["-x"]
max_runtime = 60

[broker.server]
command = "poetry run uvicorn app:app"
port = 9000
health_path = "/health"
note = "needs MariaDB"
""")
        loaded = settings.load_settings(str(repo))
        assert loaded.base == settings.BaseSettings("api", "Europe/Prague", ["--only", "main"])
        assert loaded.tests.addopts == ["-x"]
        assert loaded.tests.max_runtime == 60
        assert loaded.server == settings.ServerSettings(
            "poetry run uvicorn app:app", 9000, "/health", "needs MariaDB")
        assert loaded.warnings == []

    def test_tests_max_runtime_defaults_to_broker_conf(self, repo, conf):
        conf["TESTS_MAX_RUNTIME"] = "900"
        assert settings.load_settings(str(repo)).tests.max_runtime == 900
        assert settings.max_runtime_cap() == 900

    def test_an_explicit_tests_max_runtime_ignores_broker_conf(self, repo, conf):
        conf["TESTS_MAX_RUNTIME"] = "soon"
        _write_cld_config(repo, "[broker.tests]\nmax_runtime = 60\n")
        assert settings.load_settings(str(repo)).tests.max_runtime == 60

    @pytest.mark.parametrize("value", ["soon", "0", "86401"], ids=["not-an-int", "below", "above"])
    def test_a_bad_broker_max_runtime_is_a_host_error(self, conf, value):
        conf["TESTS_MAX_RUNTIME"] = value
        with pytest.raises(HostError):
            settings.max_runtime_cap()

    @pytest.mark.parametrize(
        "body, section, key",
        [
            ("[broker]\nproject_dir = 3\n", "base", "project_dir"),
            ("[broker]\ntimezone = 3\n", "base", "timezone"),
            ('[broker]\ninstall_args = "x"\n', "base", "install_args"),
            ("[broker]\ninstall_args = [1]\n", "base", "install_args"),
            ('[broker.tests]\naddopts = "x"\n', "tests", "tests.addopts"),
            ('[broker.tests]\nmax_runtime = "60"\n', "tests", "tests.max_runtime"),
            ('[broker.tests]\nmax_runtime = 0\n', "tests", "tests.max_runtime"),
            ("[broker.server]\ncommand = 3\n", "server", "server.command"),
            ('[broker.server]\nport = "9000"\n', "server", "server.port"),
            ("[broker.server]\nport = 0\n", "server", "server.port"),
            ("[broker.server]\nport = 65536\n", "server", "server.port"),
            ('[broker.server]\nhealth_path = "graphql"\n', "server", "server.health_path"),
            ('[broker.server]\nhealth_path = "http://host/graphql"\n', "server", "server.health_path"),
            ('[broker.server]\nnote = 3\n', "server", "server.note"),
        ],
        ids=["project-dir-type", "timezone-type", "install-args-type", "install-args-item-type",
             "addopts-type", "tests-max-runtime-type", "tests-max-runtime-zero",
             "command-type", "port-type", "port-zero",
             "port-above", "health-path-no-slash", "health-path-scheme", "note-type"],
    )
    def test_a_bad_value_names_the_file_and_key(self, repo, body, section, key):
        assert _section_error(repo, body, section).startswith(f"denied: {repo}/.cld/config.toml: {key}: ")

    @pytest.mark.parametrize(
        "value",
        ["/etc", "..", "a/../b", "a//b", "a;b", "a=b", "a,b", 'a"b', "", "./api", "api/./x", "a/./b"],
        ids=["absolute", "dotdot", "nested-dotdot", "empty-part", "semicolon", "equals", "comma", "quote",
             "empty", "leading-dot", "nested-dot", "middle-dot"],
    )
    def test_rel_path_rules(self, repo, value):
        body = f"[broker]\nproject_dir = {_literal(value)}\n"
        assert _section_error(repo, body, "base").startswith(
            f"denied: {repo}/.cld/config.toml: project_dir: must be a relative path")

    @pytest.mark.parametrize("value", [".", "api", "a/b-c_d.e"], ids=["dot", "plain", "nested"])
    def test_a_valid_rel_path_loads(self, repo, value):
        _write_cld_config(repo, f"[broker]\nproject_dir = {_literal(value)}\n")
        assert settings.load_settings(str(repo)).base.project_dir == value

    @pytest.mark.parametrize(
        "value",
        ["Europe/Prague", "UTC", "Etc/GMT+2", "America/Argentina/Buenos_Aires"],
        ids=["city", "utc", "gmt-plus", "deep"],
    )
    def test_a_valid_timezone_loads(self, repo, value):
        _write_cld_config(repo, f"[broker]\ntimezone = {_literal(value)}\n")
        assert settings.load_settings(str(repo)).base.timezone == value

    @pytest.mark.parametrize(
        "value",
        ["Europe Prague", "Europe//Prague", "Europe/", "../Prague", "/Prague"],
        ids=["space", "empty-part", "trailing-slash", "dotdot", "leading-slash"],
    )
    def test_a_bad_timezone_is_refused(self, repo, value):
        body = f"[broker]\ntimezone = {_literal(value)}\n"
        assert _section_error(repo, body, "base").startswith(
            f"denied: {repo}/.cld/config.toml: timezone: must be an IANA timezone name")

    def test_a_section_that_is_not_a_table(self, repo):
        _write_cld_config(repo, "[broker]\ntests = 5\n")
        loaded = settings.load_settings(str(repo))
        assert loaded.base.project_dir == "."
        with pytest.raises(settings.SettingsError) as excinfo:
            loaded.tests
        assert str(excinfo.value).startswith(f"denied: {repo}/.cld/config.toml: tests: must be a table")

    def test_broker_that_is_not_a_table(self, repo):
        _write_cld_config(repo, "broker = 5\n")
        with pytest.raises(settings.SettingsError) as excinfo:
            settings.load_settings(str(repo))
        assert str(excinfo.value).startswith(f"denied: {repo}/.cld/config.toml: broker: must be a table")

    def test_unknown_keys_warn_when_their_section_is_read(self, repo):
        _write_cld_config(repo, """
[broker]
mystery = 1

[broker.tests]
odd = 2

[broker.server]
strange = 4
""")
        loaded = settings.load_settings(str(repo))
        assert loaded.warnings == []
        loaded.base
        assert loaded.warnings == ["unknown key mystery in [broker]"]
        loaded.tests
        assert loaded.warnings == ["unknown key mystery in [broker]",
                                   "unknown key odd in [broker.tests]"]
        loaded.server
        assert loaded.warnings[-1] == "unknown key strange in [broker.server]"

    def test_suite_keys_are_unknown_keys_with_a_warning(self, repo):
        _write_cld_config(repo, """
[broker.tests]
default_suite = "unit"
one_suite_per_run = true

[broker.tests.suites.unit]
paths = ["tests/unit"]
""")
        loaded = settings.load_settings(str(repo))
        assert loaded.tests.addopts  # the section still loads
        assert loaded.warnings == [
            "unknown key default_suite in [broker.tests]",
            "unknown key one_suite_per_run in [broker.tests]",
            "unknown key suites in [broker.tests]",
        ]

    def test_a_parse_error_is_refused_naming_the_file(self, repo):
        _write_cld_config(repo, "not = [valid\n")
        with pytest.raises(settings.SettingsError) as excinfo:
            settings.load_settings(str(repo))
        assert str(excinfo.value).startswith(f"denied: {repo}/.cld/config.toml: ")

    def test_a_symlinked_file_is_refused(self, repo, tmp_path):
        outside = tmp_path / "outside.toml"
        outside.write_text('[broker]\nproject_dir = "api"\n')
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").symlink_to(outside)
        with pytest.raises(settings.SettingsError) as excinfo:
            settings.load_settings(str(repo))
        assert str(excinfo.value).startswith(f"denied: {repo}/.cld/config.toml: ")


class TestInstallArgs:
    """The runner splits POETRY_INSTALL_ARGS on whitespace, so a value needing shell quoting is
    a bad setting (design section 7.2)."""

    @pytest.mark.parametrize(
        "value",
        ["--only two words", '--x="q"', "--x='q'", "--x=*", "--x=$HOME", "--x=`id`", "--x=a;b",
         "--x=a|b", "--x=a&b", "--x=(a)", "--x=<a>", "--x=a?b", "--x=[a]", "--x={a}", "--x=~a",
         "--x=!a", "--x=#a", "--x=a\\b", "--extras=é", "--with=a^b"],
        ids=["space", "double-quote", "single-quote", "star", "dollar", "backtick", "semicolon",
             "pipe", "ampersand", "parens", "angles", "question", "brackets", "braces", "tilde",
             "bang", "hash", "backslash", "non-ascii", "caret"],
    )
    def test_a_value_that_needs_shell_quoting_is_refused(self, repo, value):
        body = f"[broker]\ninstall_args = [{json.dumps(value)}]\n"
        assert _section_error(repo, body, "base").startswith(
            f"denied: {repo}/.cld/config.toml: install_args: ")

    @pytest.mark.parametrize("value", ["--only", "-p", "no:cacheprovider", "--with=foo", "--x=@1,./-"],
                             ids=["plain", "short", "colon", "equals", "safe-symbols"])
    def test_a_plain_value_loads(self, repo, value):
        _write_cld_config(repo, f"[broker]\ninstall_args = [{json.dumps(value)}]\n")
        assert settings.load_settings(str(repo)).base.install_args == [value]


class TestSections:
    """A request refuses only for the sections it reads (design D13)."""

    def test_a_bad_base_key_leaves_tests_and_server(self, repo):
        _write_cld_config(repo, "[broker]\nproject_dir = '/etc'\n")
        loaded = settings.load_settings(str(repo))
        assert loaded.tests.max_runtime == 7200
        assert loaded.server.port == 8000
        with pytest.raises(settings.SettingsError) as excinfo:
            loaded.base
        assert "project_dir" in str(excinfo.value)

    def test_a_bad_tests_key_leaves_base_and_server(self, repo):
        _write_cld_config(repo, '[broker.tests]\nmax_runtime = "soon"\n')
        loaded = settings.load_settings(str(repo))
        assert loaded.base.project_dir == "."
        assert loaded.server.port == 8000
        with pytest.raises(settings.SettingsError) as excinfo:
            loaded.tests
        assert str(excinfo.value).startswith(f"denied: {repo}/.cld/config.toml: tests.max_runtime: ")

    def test_a_bad_server_key_does_not_block_tests(self, repo):
        _write_cld_config(repo, "[broker.server]\nport = 0\n")
        loaded = settings.load_settings(str(repo))
        assert loaded.tests.max_runtime == 7200
        with pytest.raises(settings.SettingsError) as excinfo:
            loaded.server
        assert str(excinfo.value).startswith(f"denied: {repo}/.cld/config.toml: server.port: ")


class TestLegacyKeys:
    @pytest.mark.parametrize(
        "body, section, attribute, expected",
        [
            ('pyproject_dir = "api"\n', "base", "project_dir", "api"),
            ('graphql_command = "poetry run serve"\n', "server", "command", "poetry run serve"),
            ('graphql_port = "9000"\n', "server", "port", 9000),
            ("graphql_port = 9000\n", "server", "port", 9000),
            ('graphql_health_path = "/ready"\n', "server", "health_path", "/ready"),
        ],
        ids=["pyproject-dir", "command", "port-quoted", "port-unquoted", "health-path"],
    )
    def test_each_flat_key(self, repo, body, section, attribute, expected):
        _write_cld_config(repo, body)
        loaded = settings.load_settings(str(repo))
        assert getattr(getattr(loaded, section), attribute) == expected
        assert loaded.warnings == []

    @pytest.mark.parametrize(
        "value, expected",
        [("./api", "api"), ("api/./x", "api/x"), ("./.", ".")],
        ids=["leading-dot", "middle-dot", "only-dots"],
    )
    def test_a_legacy_pyproject_dir_with_dot_parts_is_normalised(self, repo, value, expected):
        """The base revision accepted `./api`; the new `[broker] project_dir` stays strict."""
        _write_cld_config(repo, f"pyproject_dir = {_literal(value)}\n")
        loaded = settings.load_settings(str(repo))
        assert loaded.base.project_dir == expected
        assert any("normalised" in warning and "pyproject_dir" in warning
                   for warning in loaded.warnings)

    def test_a_legacy_pyproject_dir_with_a_dotdot_part_is_still_refused(self, repo):
        _write_cld_config(repo, "pyproject_dir = 'a/../b'\n")
        assert _section_error(repo, "pyproject_dir = 'a/../b'\n", "base").startswith(
            f"denied: {repo}/.cld/config.toml: pyproject_dir: must be a relative path")

    @pytest.mark.parametrize(
        "body, section, key",
        [
            ('pyproject_dir = "/etc"\n', "base", "pyproject_dir"),
            ("graphql_command = 3\n", "server", "graphql_command"),
            ('graphql_port = "http"\n', "server", "graphql_port"),
            ('graphql_health_path = "ready"\n', "server", "graphql_health_path"),
        ],
        ids=["pyproject-dir", "command", "port", "health-path"],
    )
    def test_a_bad_flat_key_is_refused_naming_it(self, repo, body, section, key):
        assert _section_error(repo, body, section).startswith(f"denied: {repo}/.cld/config.toml: {key}: ")

    @pytest.mark.parametrize(
        "body, section, attribute, expected",
        [
            ('pyproject_dir = "api"\n[broker]\nproject_dir = "svc"\n', "base", "project_dir", "svc"),
            ('graphql_command = "old"\n[broker.server]\ncommand = "new"\n', "server", "command", "new"),
            ('graphql_port = "9000"\n[broker.server]\nport = 9100\n', "server", "port", 9100),
            ('graphql_health_path = "/old"\n[broker.server]\nhealth_path = "/new"\n',
             "server", "health_path", "/new"),
        ],
        ids=["project-dir", "command", "port", "health-path"],
    )
    def test_broker_beats_legacy_with_a_warning(self, repo, body, section, attribute, expected):
        _write_cld_config(repo, body)
        loaded = settings.load_settings(str(repo))
        assert getattr(getattr(loaded, section), attribute) == expected
        assert any("overrides legacy key" in warning for warning in loaded.warnings)
