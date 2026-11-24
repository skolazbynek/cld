"""Host helpers: broker settings, subprocess capture, docker labels and the operator's config."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from .contract import Denied, HostError

# Broker settings: the process environment overlaid with broker.conf (load_conf).
CONF: dict[str, str] = {}

_DEFAULTS = {
    "RUNTESTS_IMAGE": "runtests:latest",
    "GRAPHQL_IMAGE": "graphqlserver:latest",
    # poetry install dominates a graphql start/restart on a venv cache miss (no
    # fast restart yet -- see docs/impl-graphql-broker-plan.md §11), so the
    # readiness budget has to cover it, not just a normal server boot.
    "GRAPHQL_START_TIMEOUT": "300",
    "GRAPHQL_QUERY_TIMEOUT": "30",
    "GRAPHQL_OUTPUT_MAX_BYTES": "65536",
    "SECRETS_STAGE_DIR": "~/.cld/broker-secrets",
    "TESTS_RUNS_ROOT": "~/.cld/runs",
    "REQUEST_LOG": "~/.cld/broker/requests.log",
    # GRAPHQL_URL_ALLOWLIST is deliberately left out here (see check_url_allowlisted):
    # empty means "no raw URLs at all", and that has to be the default, not a value
    # defaulted in code that's easy to lose track of.
}

_ASSIGNMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)


def setting(key: str) -> str:
    return CONF.get(key) or _DEFAULTS.get(key, "")


def parse_env_text(text: str) -> dict[str, str]:
    """`[export] KEY=VALUE` lines of a shell-style env file, with the shell's
    quoting rules. Nothing is expanded or executed: `$VAR` stays literal, and
    any other line is skipped."""
    values = {}
    for line in text.splitlines():
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        if tokens[:1] == ["export"]:
            tokens = tokens[1:]
        if tokens and (match := _ASSIGNMENT_RE.fullmatch(tokens[0])):
            values[match[1]] = match[2]
    return values


def parse_env_file(path: str) -> dict[str, str]:
    return parse_env_text(Path(path).read_text(errors="surrogateescape"))


def load_conf() -> None:
    """Overlay broker.conf on the environment. A conf assignment to a variable
    that is already exported (PATH above all) reaches child processes, the way
    sourcing it into a shell would; anything else stays broker-internal."""
    path = os.environ.get("CLD_BROKER_CONF") or "/etc/cld/broker.conf"
    try:
        parsed = parse_env_file(path)
    except OSError:
        parsed = {}
    CONF.update(os.environ, **parsed)
    os.environ.update({key: value for key, value in parsed.items() if key in os.environ})


def capture(argv: Sequence[str], stderr: int | None = subprocess.DEVNULL,
            cwd: str | None = None, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run *argv* with stdout captured, in the environment *env* (default: the broker's own).
    A missing binary is exit 127, as in a shell. ``stderr=None`` captures the child's stderr
    and relays it through ``sys.stderr``, which the core masks; letting the child inherit
    fd 2 would bypass masking."""
    relay = stderr is None
    try:
        result = subprocess.run(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if relay else stderr, cwd=cwd, env=env)
    except OSError as e:
        if relay:
            print(f"{argv[0]}: {e.strerror}", file=sys.stderr)
        return subprocess.CompletedProcess(argv, 127, b"")
    if relay and result.stderr:
        sys.stderr.write(os.fsdecode(result.stderr))
        sys.stderr.flush()
    return result


def text(result: subprocess.CompletedProcess[bytes]) -> str:
    # Trailing newlines stripped, like a shell command substitution.
    return os.fsdecode(result.stdout).rstrip("\n")


def out(*argv: str, env: Mapping[str, str] | None = None) -> str | None:
    """stdout of *argv*, stderr discarded; None if it failed."""
    result = capture(argv, env=env)
    return None if result.returncode else text(result)


def out_strict(*argv: str, stderr: int | None = subprocess.DEVNULL) -> str:
    """stdout of *argv*; raises HostError if the command failed."""
    result = capture(argv, stderr)
    if result.returncode:
        raise HostError(f"{argv[0]} exited with status {result.returncode}")
    return text(result)


def first_line(text_: str) -> str:
    return text_.split("\n", 1)[0]


def label(container: str, key: str) -> str | None:
    return out("docker", "inspect", container, "--format", f'{{{{index .Config.Labels "{key}"}}}}')


def is_repo(path: str) -> bool:
    return os.path.isdir(f"{path}/.jj") or os.path.isdir(f"{path}/.git")


def rm_container(name: str) -> None:
    capture(["docker", "rm", "-f", name])


def cld_conf_get(repo: str, key: str) -> str:
    """A single quoted-string key of a flat cld TOML config (<repo>/.cld/config.toml).
    Empty if the file or key is absent. Avoids a TOML parser in the broker."""
    # Local import: secrets owns the no-follow reader and imports this module.
    from .secrets import SecretsRefused, read_repo_file

    try:
        data = read_repo_file(repo, ".cld/config.toml")
    except SecretsRefused as e:
        raise Denied(f"denied: config file {repo}/.cld/config.toml: {e}") from e
    if data is None:
        return ""
    pattern = re.compile(rf'\s*{re.escape(key)}\s*=\s*"([^"]*)"')
    return next((match[1] for line in data.decode(errors="surrogateescape").splitlines()
                 if (match := pattern.match(line))), "")


def host_registry() -> dict[str, str]:
    """The host repo registry (`cld repos add`): name -> path of each [repos.<name>]
    table in the user config. {} when the file is absent or unparsable."""
    try:
        data = tomllib.loads((Path.home() / ".config" / "cld" / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return {}
    return {name: os.path.expanduser(entry["path"]) for name, entry in repos.items()
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]}
