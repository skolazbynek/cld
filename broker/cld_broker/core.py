"""The broker's core: both routes, the checks before an op, masking, the request log and errors."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from . import caller as caller_mod
from . import host, output
from .actions import REGISTRY
from .contract import (EXIT_BAD_REQUEST, EXIT_BROKER_ERROR, EXIT_DENIED, EXIT_RESERVED_CHILD,
                       BadRequest, Denied, HostError, OptionSpec, Request)
from .secrets import resolve_secrets_env_file
from .settings import load_settings

_MAX_WIRE_BYTES = 1 << 20
_WIRE_KEYS = frozenset({"v", "action", "repo", "args"})
_LOG_FIELDS = ("ts", "ms", "route", "session", "kind", "action", "op", "repo", "args",
               "exit", "outcome", "reason", "traceback")
_LOG_MAX_BYTES = 5 << 20
_LOG_ARG_CHARS = 256
_LOG_ARGS_BYTES = 2 << 10


class _Done(Exception):
    """Argparse handled the request itself (-h); carry its exit code."""

    def __init__(self, code: int) -> None:
        self.code = code


def _warn(message: str) -> None:
    """Best effort stderr: a client that is gone must not mask the request's outcome."""
    try:
        print(message, file=sys.stderr)
    except (BrokenPipeError, OSError):
        pass


def _report_settings_warnings(warnings: list[str]) -> None:
    """Settings diagnostics belong to the request that read the section; never fatal."""
    for warning in warnings:
        _warn(f"cld-broker: warning: {warning}")


def main() -> None:
    host.load_conf()
    sys.exit(handle(sys.argv[1:], os.environ, sys.stdin.buffer))


def handle(argv: list[str], env: Mapping[str, str], stdin: BinaryIO) -> int:
    """One request: sshd route with an empty argv, host route otherwise. Never exits."""
    started = time.monotonic()
    masker = output.Masker()
    record: dict[str, object] = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ms": None, "route": "host" if argv else "ssh", "session": None, "kind": None,
        "action": None, "op": None, "repo": None, "args": None, "exit": None,
        "outcome": None, "reason": None, "traceback": None,
    }
    with output.masked_streams(masker):
        code = EXIT_BROKER_ERROR
        try:
            code = _dispatch(argv, env, stdin, record, masker)
            record["outcome"] = "ok" if code == 0 else "failed"
        except _Done as done:
            code = done.code
            record["outcome"] = "ok" if code == 0 else "bad_request"
        except BadRequest as e:
            _warn(f"cld-broker: bad request: {e}")
            code, record["outcome"], record["reason"] = EXIT_BAD_REQUEST, "bad_request", str(e)
        except Denied as e:
            _warn(f"cld-broker: denied: {e}")
            code, record["outcome"], record["reason"] = EXIT_DENIED, "denied", str(e)
        except HostError as e:
            _warn(f"cld-broker: error: {e}")
            code, record["outcome"], record["reason"] = EXIT_BROKER_ERROR, "error", str(e)
        except output.Disconnected as e:
            code, record["outcome"] = e.code, "disconnected"
        except BrokenPipeError:
            code, record["outcome"] = EXIT_BROKER_ERROR, "disconnected"
        except Exception as e:  # noqa: BLE001 -- the top-level handler; the trace goes to the log only
            _warn(f"cld-broker: internal error ({type(e).__name__}) -- see the request log")
            code, record["outcome"], record["reason"] = EXIT_BROKER_ERROR, "error", str(e)
            record["traceback"] = traceback.format_exc()
        finally:
            record["exit"] = code
            record["ms"] = int((time.monotonic() - started) * 1000)
            _write_log(record, masker)
    return code


def _dispatch(argv: list[str], env: Mapping[str, str], stdin: BinaryIO,
              record: dict[str, object], masker: output.Masker) -> int:
    if argv:
        caller, action_name, repo_field, args = _host_request(argv)
    else:
        caller = caller_mod.identify_ssh(dict(env))
        action_name, repo_field, args = _ssh_request(env, stdin)
    record.update(session=caller.name, kind=caller.kind, action=action_name, repo=repo_field)

    action = REGISTRY.get(action_name)
    if action is None:
        raise BadRequest(f"unknown action '{action_name}'")
    op_name, args = _select_op(action, args)
    record["op"] = op_name
    op = action.ops[op_name]

    if caller.kind not in op.kinds:
        raise Denied(f"{action_name} is not available to a {caller.kind} caller")
    if repo_field and op.repo == "none":
        raise BadRequest(f"{action_name} takes no repo")
    if op.options is not None:
        args, options, flags = parse_options(args, op.options)
    else:
        options, flags = {}, frozenset()
    record["args"] = args

    repo = _resolve_repo(caller, op.repo, repo_field)
    revision = caller.revision(repo) if repo is not None and op.revision != "none" else None
    if op.revision == "required" and revision is None:
        raise Denied(f"cannot resolve revision for workspace {caller.name} in {repo}")
    secrets = None
    if op.secrets != "none":
        # The core reads only `base`: the `.env` lives in the settings' project dir. Each
        # action reads the sections it needs itself, so a bad `tests` key never blocks
        # graphql (design section 7.1, D13).
        loaded = load_settings(repo)
        project_dir = loaded.base.project_dir
        _report_settings_warnings(loaded.warnings)
        secrets = resolve_secrets_env_file(repo, project_dir, stage=op.secrets == "staged")
        masker.add_literals(value for value in secrets.values().values() if len(value) >= 8)

    request = Request(caller=caller, action=action_name, op=op_name, repo=repo, revision=revision,
                      secrets=secrets, args=args, options=options, flags=flags, masker=masker)
    code = op.run(request)
    if EXIT_BAD_REQUEST <= code <= EXIT_RESERVED_CHILD:
        _warn(f"cld-broker: the child exited with reserved code {code}")
        return EXIT_RESERVED_CHILD
    return code


def _select_op(action, args: list[str]) -> tuple[str, list[str]]:
    if "" in action.ops:
        return "", args
    if not args:
        raise BadRequest(f"{action.name} needs an op")
    op_name, rest = args[0], args[1:]
    if op_name not in action.ops:
        raise BadRequest(f"bad {action.name} op '{op_name}'")
    return op_name, rest


def registry_repo(caller: caller_mod.LabelCaller | caller_mod.CliCaller, selector: str) -> str:
    """task-agent start's repo: the caller's own mount by name, else the host registry.
    Broader than Caller.repo on purpose -- a new container needs no mount in the caller,
    only a path the operator registered."""
    if not selector:
        return caller.repo("")
    repo = caller.mounted_repo(selector) or host.host_registry().get(selector)
    if not repo:
        raise Denied(f"'{selector}' is not one of {caller.name}'s mounted repos and is not registered on the "
                     f"host either -- `cld repos add {selector} <path>` on the host first, or pick a mounted name")
    if not host.is_repo(repo):
        raise Denied(f"repo '{selector}' at '{repo}' is not a repo")
    return repo


def _resolve_repo(caller: caller_mod.LabelCaller | caller_mod.CliCaller, need: str, selector: str) -> str | None:
    if need == "none":
        return None
    if need == "optional":
        return caller.repo(selector) if selector else None
    if need == "mounted":
        return caller.repo(selector)
    return registry_repo(caller, selector)


def _host_request(argv: list[str]) -> tuple[caller_mod.CliCaller, str, str, list[str]]:
    parser = argparse.ArgumentParser(prog="cld-brokerctl run",
                                     description="Run one broker action as the host operator.")
    parser.add_argument("-C", dest="repo", default=".", help="repo to act on (default: the one containing cwd)")
    parser.add_argument("-r", dest="revset", default="@", help="jj revset to act on (default: @, your working copy)")
    parser.add_argument("-s", dest="session", help="session name for the caller's own resources "
                                                   "(default: cld_host_<repo dir>)")
    parser.add_argument("--repo", dest="repo_name", default="", help="a mounted or registered repo name")
    parser.add_argument("action")
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    try:
        parsed = parser.parse_args(argv)
    except SystemExit as e:
        if e.code == 0:
            raise _Done(0) from None
        raise BadRequest("bad host arguments") from None
    session = parsed.session or caller_mod.default_session(parsed.repo)
    if not caller_mod.session_ok(session):
        raise BadRequest(f"denied: bad session id '{session}'")
    return (caller_mod.CliCaller(session, parsed.repo, parsed.revset),
            parsed.action, parsed.repo_name, list(parsed.argv))


def _ssh_request(env: Mapping[str, str], stdin: BinaryIO) -> tuple[str, str, list[str]]:
    command = host.first_line(env.get("SSH_ORIGINAL_COMMAND", "")).strip(" \t")
    if command != "request":
        raise BadRequest("SSH_ORIGINAL_COMMAND must be 'request'")
    body = _read_wire(stdin)
    return body["action"], body["repo"], body["args"]


def _read_wire(stdin: BinaryIO) -> dict:
    data = stdin.read(_MAX_WIRE_BYTES + 1)
    if len(data) > _MAX_WIRE_BYTES:
        raise BadRequest("request body is larger than 1 MiB")
    try:
        body = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise BadRequest("request body is not JSON") from None
    if not isinstance(body, dict) or set(body) != _WIRE_KEYS:
        raise BadRequest("request body must have exactly v, action, repo and args")
    if body["v"] != 1 or isinstance(body["v"], bool):
        raise BadRequest("unsupported request version")
    if not isinstance(body["action"], str) or not isinstance(body["repo"], str):
        raise BadRequest("action and repo must be strings")
    if not isinstance(body["args"], list) or not all(isinstance(arg, str) for arg in body["args"]):
        raise BadRequest("args must be a list of strings")
    return body


def parse_options(args: list[str], spec: OptionSpec) -> tuple[list[str], dict[str, list[str]], frozenset[str]]:
    """Split *args* by *spec*. `--` is refused; a listed value spelling takes the next token as its
    value whatever it looks like; a long spelling also takes `--name=value`; a listed flag takes
    nothing and refuses `=`; any other token starting with `-` is refused."""
    values: dict[str, list[str]] = {}
    flags: set[str] = set()
    positionals: list[str] = []
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            raise BadRequest("denied: '--' is not accepted")
        if token.startswith("--") and "=" in token:
            spelling, _, inline = token.partition("=")
            if spelling in spec.values:
                _add_value(values, spec, spec.values[spelling], inline)
                continue
            if spelling in spec.flags:
                raise BadRequest(f"denied: option '{spelling}' takes no value")
            raise BadRequest(f"denied: option '{token}' is not accepted")
        if token in spec.values:
            value = next(tokens, None)
            if value is None:
                raise BadRequest(f"denied: {token} needs a value")
            _add_value(values, spec, spec.values[token], value)
            continue
        if token in spec.flags:
            flags.add(spec.flags[token])
            continue
        if token.startswith("-"):
            raise BadRequest(f"denied: option '{token}' is not accepted")
        positionals.append(token)
    return positionals, values, frozenset(flags)


def _add_value(values: dict[str, list[str]], spec: OptionSpec, field: str, value: str) -> None:
    if value == "--":
        raise BadRequest("denied: '--' is not accepted")
    if field in values and field not in spec.repeatable:
        raise BadRequest(f"denied: {field} is given twice")
    values.setdefault(field, []).append(value)


def _write_log(record: dict[str, object], masker: output.Masker) -> None:
    """One JSON line per request; a failure here warns and never changes the exit code."""
    path = Path(os.path.expanduser(host.setting("REQUEST_LOG")))
    line = {key: record.get(key) for key in _LOG_FIELDS}
    line["args"] = _log_args(record.get("args"), masker)
    line["reason"] = _mask(masker, record.get("reason"))
    line["traceback"] = _mask(masker, record.get("traceback"))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_log(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(json.dumps(line) + "\n")
    except OSError as e:
        _warn(f"[cld-broker] cannot write the request log: {e.strerror}")


def _rotate_log(path: Path) -> None:
    try:
        if path.stat().st_size > _LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass


def log_notice(message: str) -> None:
    """Append one broker-generated notice to the request log. The sweep's messages about another
    session's run name its id and host `.env` paths, so they never reach a caller's stderr
    (design §5.9). Best effort: a log that cannot be written is nothing."""
    path = Path(os.path.expanduser(host.setting("REQUEST_LOG")))
    line = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "route": "notice", "reason": message}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_log(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(json.dumps(line) + "\n")
    except OSError:
        pass


def _mask(masker: output.Masker, value: object) -> str | None:
    return None if value is None else masker.mask_text(str(value))


def _log_args(args: object, masker: output.Masker) -> list[str] | None:
    if not isinstance(args, list):
        return None
    masked: list[str] = []
    budget = _LOG_ARGS_BYTES
    for arg in args:
        item = masker.mask_text(str(arg))[:_LOG_ARG_CHARS]
        if len(item) > budget:
            break
        masked.append(item)
        budget -= len(item)
    return masked
