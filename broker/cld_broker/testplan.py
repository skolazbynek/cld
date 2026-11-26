"""Pure planning of a test run: broker options, refused cache flags, runtime and env.

`plan_run` decides everything `run-tests` needs before it touches the run store
(docs/design-broker-test-jobs.md 7.4). The one store-dependent part, the `--lf` source cache,
stays with the action: when `TestPlan.lf` is set the action seeds the run's pytest cache and
records `lf_source`; this module never reads the store.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import dataclass

from .contract import BadRequest
from .settings import RepoSettings, TestsSettings

_LF_FLAGS = frozenset({"--lf", "--last-failed"})
_LFNF_FLAGS = frozenset({"--lfnf", "--last-failed-no-failures"})

# pytest reads its own cache from an earlier run for these; every run starts empty (7.4 step 1).
_REFUSED_FLAGS: tuple[tuple[str, str], ...] = (
    ("--ff", "orders the earlier run's failures first; there are none"),
    ("--failed-first", "orders the earlier run's failures first; there are none"),
    ("--nf", "orders by the files the earlier run saw; every file looks new"),
    ("--new-first", "orders by the files the earlier run saw; every file looks new"),
    ("--sw", "resumes after the earlier run's failing test; it always starts at the first test"),
    ("--stepwise", "resumes after the earlier run's failing test; it always starts at the first test"),
    ("--sw-skip", "turns on --stepwise"),
    ("--stepwise-skip", "turns on --stepwise"),
    ("--sw-reset", "turns on --stepwise; there is no state to reset"),
    ("--stepwise-reset", "turns on --stepwise; there is no state to reset"),
    ("--cache-show", "prints the cache and runs no tests; the cache is empty or only the seed"),
    ("--cache-clear", "deletes the cache at start; with --lf it deletes the seeded failures, else "
                      "it does nothing"),
    ("--lfnf", "pytest ignores it without --lf"),
    ("--last-failed-no-failures", "pytest ignores it without --lf"),
)

_CACHE_HINT = (" -- each run starts with an empty pytest cache; use --lf to rerun the last failures")


@dataclass(frozen=True)
class TestPlan:
    """What `run-tests` needs to start a run, before the store is touched (7.4)."""

    argv: list[str]
    env: dict[str, str]
    max_runtime: int
    lf: bool
    warnings: list[str]


def plan_run(settings: RepoSettings, args: Sequence[str], max_runtime_cap: int) -> TestPlan:
    """Plan one run from the repo settings and the caller's argv.

    The caller's args pass through unchanged; *max_runtime_cap* is the broker-wide
    ``TESTS_MAX_RUNTIME``.
    """
    tests = settings.tests
    base = settings.base
    warnings = list(settings.warnings)

    runtime_opt, pytest_args = _take_broker_options(args, max_runtime_cap)
    lf = _refuse_cache_flags(pytest_args)
    max_runtime = min(runtime_opt if runtime_opt is not None else tests.max_runtime,
                      max_runtime_cap)
    return TestPlan(
        argv=list(pytest_args),
        env=_env(tests, base.install_args, base.timezone, base.project_dir),
        max_runtime=max_runtime,
        lf=lf,
        warnings=warnings,
    )


def _take_broker_options(args: Sequence[str],
                         max_runtime_cap: int) -> tuple[int | None, list[str]]:
    """Leading `--max-runtime`, both spellings; the first other token ends it."""
    max_runtime: int | None = None
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--max-runtime":
            index += 1
            if index >= len(args):
                raise BadRequest("--max-runtime needs a value")
            value = args[index]
            index += 1
        elif token.startswith("--max-runtime="):
            value = token[len("--max-runtime="):]
            index += 1
        else:
            break
        if max_runtime is not None:
            raise BadRequest("--max-runtime is given twice")
        if not value.isascii() or not value.isdecimal() or int(value) < 1:
            raise BadRequest(f"--max-runtime must be a positive integer of seconds, got '{value}'")
        max_runtime = int(value)
        if max_runtime > max_runtime_cap:
            raise BadRequest(f"--max-runtime {max_runtime} is above TESTS_MAX_RUNTIME {max_runtime_cap}")
    return max_runtime, list(args[index:])


def _refuse_cache_flags(args: Sequence[str]) -> bool:
    """Refuse flags that need an earlier run's pytest cache; return whether `--lf` is present."""
    lf = any(token in _LF_FLAGS for token in args)
    for token in args:
        for flag, reason in _REFUSED_FLAGS:
            if token != flag and not token.startswith(flag + "="):
                continue
            if flag in _LFNF_FLAGS and lf:
                continue
            raise BadRequest(f"{flag}: {reason}{_CACHE_HINT}")
    return lf


def _env(tests: TestsSettings, install_args: Sequence[str], timezone: str,
         project_dir: str) -> dict[str, str]:
    env = {
        "PYTEST_ADDOPTS": shlex.join(tests.addopts),
        "POETRY_INSTALL_ARGS": shlex.join(install_args),
    }
    if timezone:
        env["TZ"] = timezone
    env["PROJECT_SUBDIR"] = project_dir
    return env
