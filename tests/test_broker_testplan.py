"""Planning a test run: broker options, refused cache flags, runtime and env (design 7.4, 10.1)."""

from __future__ import annotations

import pytest

from cld_broker import settings, testplan
from cld_broker.contract import BadRequest
from tests.broker_fakes import conf  # noqa: F401 -- the autouse fixture isolates host.CONF


def _settings(*, project_dir: str = ".", timezone: str = "",
              install_args: tuple[str, ...] | list[str] = ("--all-extras", "--all-groups"),
              addopts: tuple[str, ...] | list[str] = ("--tb=short", "--disable-warnings", "-q",
                                                     "--maxfail=30"),
              max_runtime: int = 7200) -> settings.RepoSettings:
    return settings.RepoSettings("repo", {"broker": {
        "project_dir": project_dir,
        "timezone": timezone,
        "install_args": list(install_args),
        "tests": {
            "addopts": list(addopts),
            "max_runtime": max_runtime,
        },
    }})


def _plan(loaded: settings.RepoSettings, args: list[str], *, cap: int = 7200) -> testplan.TestPlan:
    return testplan.plan_run(loaded, args, cap)


class TestBrokerOptions:
    def test_both_forms_are_equivalent(self):
        space = _plan(_settings(), ["--max-runtime", "60", "-x"])
        equals = _plan(_settings(), ["--max-runtime=60", "-x"])
        assert (space.max_runtime, space.argv) == (60, ["-x"])
        assert (equals.max_runtime, equals.argv) == (60, ["-x"])

    def test_a_repeated_option_is_a_bad_request(self):
        with pytest.raises(BadRequest, match="given twice"):
            _plan(_settings(), ["--max-runtime=60", "--max-runtime", "60"])

    @pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5"], ids=["zero", "negative", "text", "float"])
    def test_max_runtime_must_be_a_positive_integer(self, value):
        with pytest.raises(BadRequest, match="positive integer"):
            _plan(_settings(), ["--max-runtime", value])

    def test_max_runtime_above_the_cap_is_a_bad_request(self):
        with pytest.raises(BadRequest, match="above TESTS_MAX_RUNTIME 60"):
            _plan(_settings(), ["--max-runtime=61"], cap=60)

    def test_options_end_at_the_first_other_token(self):
        plan = _plan(_settings(), ["-x", "--max-runtime=60"])
        assert plan.max_runtime == 7200
        assert plan.argv == ["-x", "--max-runtime=60"]

    def test_a_missing_option_value_is_a_bad_request(self):
        with pytest.raises(BadRequest, match="--max-runtime needs a value"):
            _plan(_settings(), ["--max-runtime"])

    def test_a_suite_option_is_no_longer_a_broker_option(self):
        args = ["--suite=unit", "--max-runtime=60"]
        plan = _plan(_settings(), args)
        assert plan.max_runtime == 7200
        assert plan.argv == args


class TestRefusedFlags:
    FLAGS = ("--ff", "--failed-first", "--nf", "--new-first", "--sw", "--stepwise", "--sw-skip",
             "--stepwise-skip", "--sw-reset", "--stepwise-reset", "--cache-show", "--cache-clear",
             "--lfnf", "--last-failed-no-failures")

    @pytest.mark.parametrize("where", ["start", "middle", "end"])
    @pytest.mark.parametrize("spelling", ["bare", "value"], ids=["bare", "value"])
    @pytest.mark.parametrize("flag", FLAGS)
    def test_every_flag_is_refused_naming_it(self, flag, spelling, where):
        value = "none" if flag in ("--lfnf", "--last-failed-no-failures") else "x"
        token = flag if spelling == "bare" else f"{flag}={value}"
        args = {"start": [token, "-x", "tests/unit"],
                "middle": ["-x", token, "tests/unit"],
                "end": ["-x", "tests/unit", token]}[where]
        with pytest.raises(BadRequest) as excinfo:
            _plan(_settings(), args)
        message = str(excinfo.value)
        assert flag in message
        assert "empty pytest cache" in message
        assert "use --lf" in message

    @pytest.mark.parametrize("flag", ["--lfnf", "--last-failed-no-failures"])
    def test_lfnf_without_lf_is_refused_in_the_space_form(self, flag):
        with pytest.raises(BadRequest) as excinfo:
            _plan(_settings(), [flag, "none", "-x"])
        assert flag in str(excinfo.value)

    @pytest.mark.parametrize("lf", ["--lf", "--last-failed"])
    @pytest.mark.parametrize("flag", ["--lfnf", "--last-failed-no-failures"])
    @pytest.mark.parametrize("spelling", ["space", "value"], ids=["space", "value"])
    def test_lfnf_passes_next_to_lf(self, flag, lf, spelling):
        args = [lf, flag, "none"] if spelling == "space" else [lf, f"{flag}=none"]
        plan = _plan(_settings(), args)
        assert plan.lf is True

    @pytest.mark.parametrize("flag", ["--lf", "--last-failed"])
    def test_lf_alone_passes(self, flag):
        plan = _plan(_settings(), [flag, "-x"])
        assert plan.lf is True
        assert plan.argv == [flag, "-x"]

    def test_lf_is_reported(self):
        assert _plan(_settings(), ["--lf"]).lf is True
        assert _plan(_settings(), ["--last-failed"]).lf is True
        assert _plan(_settings(), []).lf is False

    def test_a_refused_flag_only_in_addopts_is_not_refused(self):
        loaded = _settings(addopts=["--ff"])
        plan = _plan(loaded, ["-x"])
        assert plan.argv == ["-x"]
        assert plan.env["PYTEST_ADDOPTS"] == "--ff"

    @pytest.mark.parametrize(
        "args",
        [["-k", "ff"], ["tests/test_ff.py"], ["-k", "ff", "tests/test_ff.py"]],
        ids=["value", "selection", "both"],
    )
    def test_a_value_or_selection_with_ff_passes(self, args):
        assert _plan(_settings(), args).argv == args


class TestArgsPassThrough:
    @pytest.mark.parametrize("args", [
        ["-k", "foo"],
        ["-W", "error::X"],
        ["/workspace/t.x/lide-api/tests/unit/test_a.py"],
        [".."],
        ["../x"],
        ["./tests/unit"],
        ["tests/./unit//test_a.py"],
        ["--rootdir=/tmp/x", "-q"],
        ["-x", "tests/unit", "-k", "login", "-q"],
    ], ids=["k", "warning", "container-path", "dotdot", "dotdot-leading", "dot-slash",
            "dot-parts", "outside-rootdir", "order"])
    def test_args_pass_through_unchanged(self, args):
        assert _plan(_settings(project_dir="api"), args).argv == args


class TestEnvAndRuntime:
    def test_argv_and_env(self):
        loaded = _settings(project_dir="api", timezone="Europe/Prague",
                           install_args=["--only", "main"], addopts=["-x", "-q"])
        plan = _plan(loaded, ["-k", "login"])
        assert plan.argv == ["-k", "login"]
        assert plan.env == {
            "PYTEST_ADDOPTS": "-x -q",
            "POETRY_INSTALL_ARGS": "--only main",
            "TZ": "Europe/Prague",
            "PROJECT_SUBDIR": "api",
        }

    def test_no_tz_when_the_timezone_is_empty(self):
        plan = _plan(_settings(timezone=""), [])
        assert "TZ" not in plan.env
        assert plan.env["PROJECT_SUBDIR"] == "."

    def test_max_runtime_defaults_to_tests_and_clamps(self):
        assert _plan(_settings(max_runtime=300), []).max_runtime == 300
        assert _plan(_settings(max_runtime=500), [], cap=200).max_runtime == 200

    def test_the_option_beats_tests_max_runtime(self):
        assert _plan(_settings(max_runtime=300), ["--max-runtime=60"]).max_runtime == 60

    def test_unknown_key_warnings_are_returned(self):
        loaded = settings.RepoSettings("repo", {"broker": {"tests": {"odd": 2, "max_runtime": 60}}})
        plan = testplan.plan_run(loaded, [], 7200)
        assert plan.warnings == ["unknown key odd in [broker.tests]"]
