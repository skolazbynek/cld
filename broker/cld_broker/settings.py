"""The repo broker settings: the `[broker]` table of `<repo>/.cld/config.toml` plus legacy flat keys.

The file is host-local and operator-owned. It is read once and each section is validated on
first access, so a bad `tests` key never blocks the graphql action
(docs/design-broker-test-jobs.md section 7).
"""

from __future__ import annotations

import re
import tomllib
import urllib.parse
from dataclasses import dataclass

from . import host
from .contract import Denied, HostError
from .secrets import SecretsRefused, read_repo_file

CONFIG_PATH = ".cld/config.toml"

_TIMEZONE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")
# Refused in a relative path: a docker --mount value is CSV, and `=` splits a key.
_PATH_UNSAFE = ';,="'
# An install arg must survive the runner's whitespace split of POETRY_INSTALL_ARGS and never need
# shlex quoting (design section 7.2, user decision 28).
_INSTALL_ARG = re.compile(r"[A-Za-z0-9@%+=:,./_-]+")

_PROJECT_DIR_DEFAULT = "."
_INSTALL_ARGS_DEFAULT = ("--all-extras", "--all-groups")
_ADDOPTS_DEFAULT = ("--tb=short", "--disable-warnings", "-q", "--maxfail=30")

_BASE_KEYS = frozenset({"project_dir", "timezone", "install_args", "tests", "server"})
# Legacy suite keys are not listed: a config that still has them gets the unknown-key warning.
_TESTS_KEYS = frozenset({"addopts", "max_runtime"})
_SERVER_KEYS = frozenset({"command", "port", "health_path", "note"})


class SettingsError(Denied):
    """Bad settings in a repo's `.cld/config.toml`; args[0] names the file and the key."""


@dataclass(frozen=True)
class BaseSettings:
    project_dir: str
    timezone: str
    install_args: list[str]


@dataclass(frozen=True)
class TestsSettings:
    addopts: list[str]
    max_runtime: int


@dataclass(frozen=True)
class ServerSettings:
    command: str
    port: int
    health_path: str
    note: str


def max_runtime_cap() -> int:
    """The broker-wide TESTS_MAX_RUNTIME from broker.conf (design section 5.11)."""
    raw = host.setting("TESTS_MAX_RUNTIME")
    try:
        value = int(raw)
    except ValueError:
        raise HostError(f"broker.conf TESTS_MAX_RUNTIME is not an integer: {raw!r}") from None
    if not 60 <= value <= 86400:
        raise HostError(f"broker.conf TESTS_MAX_RUNTIME must be between 60 and 86400, got {value}")
    return value


def load_settings(repo: str) -> RepoSettings:
    """The repo's settings; a missing file gives the defaults, a bad one fails every section."""
    path = f"{repo}/{CONFIG_PATH}"
    try:
        raw = read_repo_file(repo, CONFIG_PATH)
    except SecretsRefused as e:
        raise SettingsError(f"denied: {path}: {e}") from e
    if raw is None:
        return RepoSettings(repo, {})
    try:
        data = tomllib.loads(raw.decode())
    except UnicodeDecodeError as e:
        raise SettingsError(f"denied: {path}: not valid UTF-8: {e.reason}") from e
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"denied: {path}: {e}") from e
    return RepoSettings(repo, data)


class RepoSettings:
    """One repo's settings: `base`, `tests` and `server`, each validated on first access.

    `warnings` holds what a reader should print: unknown keys of a section it read and a
    `[broker]` value that overrides a legacy flat key. `data` is the parsed TOML document, so
    the `config` action can name each value's source.
    """

    def __init__(self, repo: str, data: dict[str, object]) -> None:
        self.repo = repo
        self.data = data
        self.warnings: list[str] = []
        broker = data.get("broker", {})
        if not isinstance(broker, dict):
            raise self._fail("broker", "must be a table")
        self._broker: dict[str, object] = broker
        self._base: BaseSettings | None = None
        self._tests: TestsSettings | None = None
        self._server: ServerSettings | None = None
        self._base_warnings: list[str] = []

    @property
    def base(self) -> BaseSettings:
        if self._base is None:
            before = len(self.warnings)
            self._base = self._load_base()
            self._base_warnings = list(self.warnings[before:])
        return self._base

    @property
    def base_warnings(self) -> list[str]:
        """The warnings the base section produced. The core reads base for every op with secrets
        and reports them already, so `run-tests` and `config` print only the other warnings."""
        self.base
        return self._base_warnings

    @property
    def tests(self) -> TestsSettings:
        if self._tests is None:
            self._tests = self._load_tests()
        return self._tests

    @property
    def server(self) -> ServerSettings:
        if self._server is None:
            self._server = self._load_server()
        return self._server

    def _load_base(self) -> BaseSettings:
        self._check_keys(self._broker, "broker", _BASE_KEYS)
        value, key, legacy = self._pick(self._broker, "project_dir", "project_dir",
                                        "pyproject_dir", _PROJECT_DIR_DEFAULT)
        return BaseSettings(
            project_dir=self._rel_path(key, value, legacy=legacy),
            timezone=self._timezone("timezone", self._broker.get("timezone", "")),
            install_args=self._install_args("install_args",
                                            self._broker.get("install_args", _INSTALL_ARGS_DEFAULT)),
        )

    def _load_tests(self) -> TestsSettings:
        table = self._table("tests", self._broker.get("tests"))
        self._check_keys(table, "broker.tests", _TESTS_KEYS)
        max_runtime = (self._positive_int("tests.max_runtime", table["max_runtime"])
                       if "max_runtime" in table else max_runtime_cap())
        return TestsSettings(
            addopts=self._str_list("tests.addopts", table.get("addopts", _ADDOPTS_DEFAULT)),
            max_runtime=max_runtime,
        )

    def _load_server(self) -> ServerSettings:
        table = self._table("server", self._broker.get("server"))
        self._check_keys(table, "broker.server", _SERVER_KEYS)
        value, key, _ = self._pick(table, "command", "server.command", "graphql_command", "")
        command = self._str(key, value)
        value, key, legacy = self._pick(table, "port", "server.port", "graphql_port", 8000)
        port = self._port(key, value, string_ok=legacy)
        value, key, _ = self._pick(table, "health_path", "server.health_path", "graphql_health_path", "/graphql")
        return ServerSettings(
            command=command,
            port=port,
            health_path=self._health_path(key, value),
            note=self._str("server.note", table.get("note", "")),
        )

    def _pick(self, table: dict[str, object], key: str, dotted: str, legacy: str,
              default: object) -> tuple[object, str, bool]:
        """(value, the key it came from, whether a legacy flat key supplied it)."""
        if key in table:
            if legacy in self.data:
                self.warnings.append(f"[broker] {dotted} overrides legacy key {legacy}")
            return table[key], dotted, False
        if legacy in self.data:
            return self.data[legacy], legacy, True
        return default, dotted, False

    def _str(self, key: str, value: object) -> str:
        if not isinstance(value, str):
            raise self._fail(key, "must be a string")
        return value

    def _str_list(self, key: str, value: object) -> list[str]:
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
            raise self._fail(key, "must be a list of strings")
        return list(value)

    def _install_args(self, key: str, value: object) -> list[str]:
        """Each value must survive the runner's whitespace split unchanged (design section 7.2)."""
        args = self._str_list(key, value)
        for item in args:
            if not _INSTALL_ARG.fullmatch(item):
                raise self._fail(key, f"'{item}' would need shell quoting; the runner splits "
                                      "POETRY_INSTALL_ARGS on whitespace")
        return args

    def _positive_int(self, key: str, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise self._fail(key, "must be a positive integer")
        return value

    def _port(self, key: str, value: object, *, string_ok: bool) -> int:
        if string_ok and isinstance(value, str) and value.isascii() and value.isdecimal():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            raise self._fail(key, "must be an integer between 1 and 65535")
        return value

    def _rel_path(self, key: str, value: object, *, legacy: bool = False) -> str:
        """A relative path for a `--mount` value: no `.` or `..` part, except a bare `.`
        (user decision 24). A legacy flat ``pyproject_dir`` keeps its old leniency for `.`
        parts, normalised with a warning."""
        path = self._str(key, value)
        if legacy and path != ".":
            normalised = "/".join(part for part in path.split("/") if part != ".")
            if normalised != path:
                self.warnings.append(f"legacy key {key}: normalised '{path}' to '{normalised or '.'}'")
                path = normalised or "."
        if path == ".":
            return path
        parts = path.split("/")
        if (path.startswith("/") or "" in parts or "." in parts or ".." in parts
                or any(char in path for char in _PATH_UNSAFE)):
            raise self._fail(key, "must be a relative path, without '.', '..', empty parts, "
                                  "';', '=', ',' or '\"'")
        return path

    def _timezone(self, key: str, value: object) -> str:
        name = self._str(key, value)
        if name and not _TIMEZONE.fullmatch(name):
            raise self._fail(key, "must be an IANA timezone name like Europe/Prague")
        return name

    def _health_path(self, key: str, value: object) -> str:
        path = self._str(key, value)
        parts = urllib.parse.urlsplit(path)
        if not path.startswith("/") or parts.scheme or parts.netloc:
            raise self._fail(key, "must be a path starting with '/' with no scheme or host")
        return path

    def _table(self, key: str, value: object) -> dict[str, object]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise self._fail(key, "must be a table")
        return value

    def _check_keys(self, table: dict[str, object], section: str, known: frozenset[str]) -> None:
        self.warnings.extend(f"unknown key {key} in [{section}]" for key in table if key not in known)

    def _fail(self, key: str, reason: str) -> SettingsError:
        return SettingsError(f"denied: {self.repo}/{CONFIG_PATH}: {key}: {reason}")
