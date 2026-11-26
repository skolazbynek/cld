"""The read-only `config` action: each effective repo broker setting with the source it came from.

The listing is the operator's view of `<repo>/.cld/config.toml` (docs/design-broker-test-jobs.md
section 7.5). Each section is validated on first access, so an error is printed in place and the
request still lists the sections that load; any error makes the exit 81.
"""

from __future__ import annotations

import json
import os

from .. import settings
from ..contract import Action, Op, Request

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})

# (legacy flat key, section whose table replaces it, the key in that table). A value taken from
# a legacy key gets a move hint; a `[broker]` value that shadows one warns through settings.
_LEGACY = (
    ("pyproject_dir", "base", "project_dir", "[broker]"),
    ("graphql_command", "server", "command", "[broker.server]"),
    ("graphql_port", "server", "port", "[broker.server]"),
    ("graphql_health_path", "server", "health_path", "[broker.server]"),
)


def _value(value: object) -> str:
    """A TOML-ish rendering for the listing: strings quoted, lists and booleans as TOML."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    return str(value)


def _line(key: str, value: object, source: str) -> None:
    text = f"{key} = {_value(value)}"
    print(f"{text:<54} # {source}" if len(text) < 54 else f"{text} # {source}")


def _table(data: dict[str, object], *path: str) -> dict[str, object]:
    """The table at *path*, {} for an absent or malformed one (the section's own read reports it)."""
    table = data
    for key in path:
        value = table.get(key)
        if not isinstance(value, dict):
            return {}
        table = value
    return table


def _pick(table: dict[str, object], key: str, legacy: str, data: dict[str, object],
          section: str, default: str) -> str:
    if key in table:
        return section
    return f"legacy {legacy}" if legacy in data else default


def _print_base(base: settings.BaseSettings, broker: dict[str, object], data: dict[str, object]) -> None:
    _line("project_dir", base.project_dir,
          _pick(broker, "project_dir", "pyproject_dir", data, "[broker]", "default"))
    _line("timezone", base.timezone, "[broker]" if "timezone" in broker else "default")
    _line("install_args", base.install_args, "[broker]" if "install_args" in broker else "default")


def _clamped(value: int, cap: int, source: str) -> tuple[int, str]:
    """A runtime above ``TESTS_MAX_RUNTIME`` runs clamped; the listing says so and shows the cap."""
    if value > cap:
        return cap, f"{source} (clamped to broker.conf TESTS_MAX_RUNTIME {cap})"
    return value, source


def _print_tests(tests: settings.TestsSettings, broker: dict[str, object]) -> None:
    table = _table(broker, "tests")
    source = "[broker.tests]"
    cap = settings.max_runtime_cap()
    _line("tests.addopts", tests.addopts, source if "addopts" in table else "default")
    runtime, runtime_source = _clamped(
        tests.max_runtime, cap,
        source if "max_runtime" in table else "broker.conf TESTS_MAX_RUNTIME")
    _line("tests.max_runtime", runtime, runtime_source)


def _print_server(server: settings.ServerSettings, broker: dict[str, object], data: dict[str, object]) -> None:
    table = _table(broker, "server")
    _line("server.command", server.command,
          _pick(table, "command", "graphql_command", data, "[broker.server]", "default"))
    _line("server.port", server.port,
          _pick(table, "port", "graphql_port", data, "[broker.server]", "default"))
    _line("server.health_path", server.health_path,
          _pick(table, "health_path", "graphql_health_path", data, "[broker.server]", "default"))
    _line("server.note", server.note, "[broker.server]" if "note" in table else "default")


def config(req: Request) -> int:
    """Print every effective setting with its source, then the settings warnings."""
    loaded = settings.load_settings(req.repo)
    path = f"{req.repo}/{settings.CONFIG_PATH}"
    print(f"file: {settings.CONFIG_PATH} ({'found' if os.path.isfile(path) else 'not found'})")
    data = loaded.data
    broker = _table(data, "broker")
    errors: list[settings.SettingsError] = []
    base_loaded = False
    # Only reachable if config.toml changed between the core's base read and this one.
    try:
        base = loaded.base
    except settings.SettingsError as e:
        print(f"error: {e}")
        errors.append(e)
    else:
        base_loaded = True
        _print_base(base, broker, data)
    try:
        tests = loaded.tests
    except settings.SettingsError as e:
        print(f"error: {e}")
        errors.append(e)
    else:
        _print_tests(tests, broker)
    try:
        server = loaded.server
    except settings.SettingsError as e:
        print(f"error: {e}")
        errors.append(e)
    else:
        _print_server(server, broker, data)
    # The core already reported the base section's warnings for this request (design §7.1).
    reported = set(loaded.base_warnings) if base_loaded else set()
    for warning in loaded.warnings:
        if warning not in reported:
            print(f"warning: {warning}")
    sections = {"base": broker, "server": _table(broker, "server")}
    for legacy, section, key, table in _LEGACY:
        if legacy in data and key not in sections[section]:
            print(f"warning: legacy key {legacy}: move it to {table} {key}")
    if errors:
        raise errors[0]
    return 0


ACTION = (Action("config", {"": Op(run=config, kinds=ALL_KINDS, repo="mounted", secrets="read")}),)
