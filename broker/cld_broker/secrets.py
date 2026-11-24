"""The secrets resolver: a repo's `.env` and `.cld/config.toml`, read without following a symlink.

The repo is the agent's to write, so every read walks the path one component at a time with
O_NOFOLLOW and refuses a symlink anywhere below the repo. Symlinks above the repo are the
operator's (docs/design-secrets-containment.md §6).
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import tempfile
import time
import tomllib
from pathlib import Path
from typing import NamedTuple

from . import host
from .contract import Denied

_SECRETS_MAX_BYTES = 1 << 20
# A staged copy is replaced on each use; one this old belongs to a run that is gone.
_STAGE_MAX_AGE = 24 * 3600
# What the stage dir holds: a copy named after its source, or a tempfile of an interrupted copy.
_STAGE_PREFIX = ".stage-"
_STAGE_NAME_RE = re.compile(rf"[0-9a-f]{{16}}\.env|{re.escape(_STAGE_PREFIX)}\w{{8}}")


class SecretsRefused(Denied):
    """A secrets or config file the broker will not read or mount; args[0] is the reason."""


class Secrets(NamedTuple):
    """A repo's `.env` as read at resolve time. *staged* is the private copy the
    containers mount (None when absent or not staged), *data* the bytes read."""

    source: str
    project_subdir: str
    staged: str | None
    data: bytes | None

    def mount_args(self) -> list[str]:
        return [] if self.staged is None else ["--mount", f"type=bind,src={self.staged},dst=/secrets/.env,readonly"]

    def values(self) -> dict[str, str]:
        return {} if self.data is None else host.parse_env_text(self.data.decode(errors="surrogateescape"))


def csv_unsafe(value: str) -> bool:
    """Docker parses a --mount value as CSV: a comma or a quote in a path adds or ends a field."""
    return "," in value or '"' in value


def _below_repo_parts(rel: str) -> list[str]:
    parts = [part for part in rel.split("/") if part != "."]
    if rel.startswith("/") or ".." in parts or "" in parts:
        raise SecretsRefused("path below the repo must be relative, without '..' or empty parts")
    return parts


def _walk_read(root: str, parts: list[str], max_bytes: int) -> bytes | None:
    """Bytes of the regular file at *parts* below the open-able directory *root*, None if
    absent. Raises SecretsRefused on a symlink, a non-regular file or an oversize file."""
    try:
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SecretsRefused(f"cannot read {root}: {e.strerror}") from None
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise SecretsRefused(f"symlink or non-directory at {part}") from None
                raise SecretsRefused(f"cannot read {part}: {e.strerror}") from None
            os.close(dir_fd)
            dir_fd = next_fd
        # O_NONBLOCK keeps a FIFO planted in place of the file from blocking the open.
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise SecretsRefused(f"symlink at {parts[-1]}") from None
            raise SecretsRefused(f"cannot read {parts[-1]}: {e.strerror}") from None
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SecretsRefused(f"{parts[-1]} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(max_bytes + 1)
    except OSError as e:
        raise SecretsRefused(f"cannot read {parts[-1]}: {e.strerror}") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise SecretsRefused(f"{parts[-1]} is larger than {max_bytes // 1024} KiB")
    return data


def read_repo_file(repo: str, rel: str, max_bytes: int = _SECRETS_MAX_BYTES) -> bytes | None:
    """Bytes of the regular file *rel* in *repo*, None if absent; the walk of
    resolve_secrets without the copy. Raises SecretsRefused."""
    return _walk_read(repo, _below_repo_parts(rel), max_bytes)


def _mailbox_root() -> str:
    try:
        data = tomllib.loads((Path.home() / ".config" / "cld" / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    return os.path.expanduser(host.CONF.get("CLD_MAILBOX_ROOT") or data.get("mailbox_root") or "~/.cld/mailboxes")


def _stage_dir() -> str:
    """The checked directory holding the private copies. Creates it 0700 on first use and
    removes the copies a crashed run left behind."""
    path = os.path.expanduser(host.setting("SECRETS_STAGE_DIR"))
    if csv_unsafe(path):
        raise SecretsRefused("the secrets stage directory path contains a comma or a quote")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass  # checked below
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SecretsRefused("the secrets stage directory is not a private directory of the broker user")
    real = Path(path).resolve()
    forbidden = (_mailbox_root(), host.CONF.get("VENV_CACHE_ROOT", "~/.cld/cache"), host.setting("TESTS_RUNS_ROOT"),
                 "~/.claude", *host.host_registry().values())
    if any(root and real.is_relative_to(Path(os.path.expanduser(root)).resolve()) for root in forbidden):
        raise SecretsRefused("the secrets stage directory is inside a directory the containers write")
    for entry in os.scandir(path):
        if (_STAGE_NAME_RE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
                and time.time() - entry.stat(follow_symlinks=False).st_mtime > _STAGE_MAX_AGE):
            Path(entry.path).unlink(missing_ok=True)
    return path


def resolve_secrets(repo: str, env_file: str, *, operator_path: bool = False, stage: bool = True) -> Secrets:
    """Read *env_file* without following a symlink below *repo* and, with *stage*, copy the
    bytes into a 0600 file of the broker's own. Only that copy is ever mounted. With
    *operator_path* the file is the operator's own, outside the repo: only its basename is
    not followed. Raises SecretsRefused."""
    if operator_path:
        root, parts = os.path.realpath(os.path.dirname(env_file)), [os.path.basename(env_file)]
    elif env_file.startswith(f"{repo}/"):
        root, parts = repo, _below_repo_parts(env_file.removeprefix(f"{repo}/"))
    else:
        raise SecretsRefused("path is outside the repo")
    subdir = "/".join(parts[:-1]) or "."
    data = _walk_read(root, parts, _SECRETS_MAX_BYTES)
    if not stage:
        return Secrets(env_file, subdir, None, data)
    staged = f"{_stage_dir()}/{hashlib.sha256(env_file.encode()).hexdigest()[:16]}.env"
    if data is None:
        Path(staged).unlink(missing_ok=True)
        return Secrets(env_file, subdir, None, None)
    fd, tmp = tempfile.mkstemp(prefix=_STAGE_PREFIX, dir=os.path.dirname(staged))  # 0600
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.replace(tmp, staged)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Secrets(env_file, subdir, staged, data)


def resolve_secrets_env_file(repo: str, *, stage: bool = True) -> Secrets:
    """The project's own .env, following pyproject_dir the same way PROJECT_SUBDIR does for
    run-tests -- pyproject.toml and .env are assumed to share a directory."""
    subdir = host.cld_conf_get(repo, "pyproject_dir") or "."
    source = f"{repo}/.env" if subdir == "." else f"{repo}/{subdir}/.env"
    try:
        return resolve_secrets(repo, source, stage=stage)
    except SecretsRefused as e:
        raise Denied(f"denied: secrets file {source}: {e}") from e
    except OSError as e:
        raise Denied(f"denied: secrets file {source}: cannot stage a copy: {e.strerror}") from e
