"""The repo store: runner mounts and host jj/git (docs/design-secrets-containment.md §3.1, §5).

The runner and server containers get only the jj/git store, never the checkout. The rows must
equal cld/docker.py:_store_rows (the broker cannot import cld; see TestStoreMountParity).
Nothing here creates a file or runs jj to repair a store.
"""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Iterator
from functools import cache
from typing import NamedTuple

from . import host
from .contract import Denied
from .secrets import SecretsRefused, csv_unsafe, read_repo_file

_ORIGIN_MOUNT_LABEL = "org.cld.origin-mount=store-v1"

# (id file, legacy config file the id guards), relative to the repo.
_JJ_IDS = (
    (".jj/repo/config-id", ".jj/repo/config.toml"),
    (".jj/workspace-config-id", ".jj/workspace-config.toml"),
)


class StoreLayout(NamedTuple):
    jj: bool
    git_dir: str  # relative to the repo


class StoreRefused(Denied):
    """A repo store the broker will not run jj on or mount; args[0] is the denial message."""


def _kind(path: str) -> str | None:
    """``dir``, ``file``, ``symlink`` or ``other`` by ``lstat``; None when missing.
    Raises StoreRefused when the path cannot be examined (ENOTDIR, EACCES, ...)."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError as e:
        raise StoreRefused(f"denied: cannot examine {path}: {e.strerror}") from None
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "dir"
    return "file" if stat.S_ISREG(mode) else "other"


def _not_prepared(repo: str) -> StoreRefused:
    return StoreRefused(f"denied: {repo} store is not prepared -- start a ticket on it once")


def _unsafe_store(repo: str, reason: str) -> StoreRefused:
    return StoreRefused(f"denied: repo {repo}: {reason} -- cannot mount its store safely")


def _require_kind(repo: str, rel: str, expected: str) -> None:
    kind = _kind(f"{repo}/{rel}")
    if kind != expected:
        raise _unsafe_store(repo, f"{rel} is {'missing' if kind is None else f'a {kind}'}, expected a {expected}")


# Both places a jj repo's git dir can be, and what the read-only `commondir` row holds: git and jj
# take their config and hooks from the folder that file names, "." being the git dir itself. These
# equal GIT_DIRS and COMMONDIR_PLACEHOLDER of cld/vcs/jj.py (TestStoreMountParity).
_GIT_DIRS = (".git", ".jj/repo/store/git")
_COMMONDIR_PLACEHOLDER = "."
# The key `extensions.worktreeConfig`, which makes host git read the `config.worktree` files the
# agent can write: WORKTREE_CONFIG_KEY of cld/vcs/git.py, with the same mini config parser below.
_WORKTREE_CONFIG_KEY = re.compile(rb"(?:^|\])[ \t\r]*worktreeconfig(?![\w-])", re.IGNORECASE | re.MULTILINE)
_BLANK = " \t\r"
_CONFIG_HEADER = re.compile(r'\[[ \t\r]*([^\]\s"]+)(?:[ \t\r]+"(?:[^"\\\n]|\\.)*")?[ \t\r]*\]')
_CONFIG_KEY = re.compile(r"([A-Za-z][A-Za-z0-9-]*)[ \t\r]*(?:=[ \t\r]*(.*))?$")
_ESCAPES = {"n": "\n", "t": "\t", "b": "\b"}
# In the environment of every host git command on a git store: the agent can write `refs/replace/*`
# and `<git dir>/info/grafts`, which show commit-tree and merge-base fake objects and parents.
# STORE_ENV of cld/vcs/git.py.
_STORE_GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": "/dev/null"}
# In front of every host git command on a git store: the agent can write `objects/info/commit-graph`,
# which git trusts for ancestry without reading the commits. STORE_GIT_FLAGS of cld/vcs/git.py.
_STORE_GIT_FLAGS = ("-c", "core.commitGraph=false")


def check_git_dir(repo: str, git_dir: str) -> None:
    """The launcher's cld/vcs/jj.py:check_git_dir. The git dir root is read-write for the agent: a
    `commondir` other than the placeholder moves the config and hooks host git and jj load to a
    folder it writes, and `modules/` holds submodule configs and hooks that no row protects.
    Raises StoreRefused."""
    commondir = f"{git_dir}/commondir"
    if _kind(f"{repo}/{commondir}") is not None:
        try:
            content = read_repo_file(repo, commondir, len(_COMMONDIR_PLACEHOLDER))
        except SecretsRefused:
            content = None
        if content != _COMMONDIR_PLACEHOLDER.encode():
            raise _unsafe_store(repo, f"{commondir} exists: git and jj would load their config and hooks "
                                      "from the folder it names. Check it, then delete it")
    if _kind(f"{repo}/{git_dir}/modules") is not None:
        raise _unsafe_store(repo, f"{git_dir}/modules exists: git submodules are not supported yet")


def _config_value(raw: str | None, lines: Iterator[str]) -> str:
    """A config value as git reads it: quotes and escapes resolved, an unquoted `#` or `;` starting a
    comment. A backslash at the end of the line (also before a CRLF) continues the value in the next
    of *lines*; a comment never continues."""
    value, quoted = "", False
    while raw is not None:
        chars = iter(raw.removesuffix("\r"))
        raw = None
        for char in chars:
            if char == "\\":
                if (escaped := next(chars, None)) is None:
                    raw = next(lines, None)
                else:
                    value += _ESCAPES.get(escaped, escaped)
            elif char == '"':
                quoted = not quoted
            elif char in "#;" and not quoted:
                break
            else:
                value += char
    return value.strip(_BLANK)


def config_include_paths(data: bytes) -> list[str]:
    """The values of `include.path` and `includeIf.<condition>.path` in the config *data*. A leading
    byte-order mark is skipped, as git does."""
    section, found = "", []
    lines = iter(data.decode(errors="surrogateescape").removeprefix("﻿").split("\n"))
    for line in lines:
        rest = line.lstrip(_BLANK)
        while rest and rest[0] not in "#;":
            if rest[0] == "[":
                if not (header := _CONFIG_HEADER.match(rest)):
                    break
                section = header[1].lower().split(".")[0]
                rest = rest[header.end():].lstrip(_BLANK)
                continue
            key = _CONFIG_KEY.match(rest)
            if key and key[2] is not None and key[1].lower() == "path" and section in ("include", "includeif"):
                found.append(_config_value(key[2], lines))
            break
    return found


def _include_inside_git_dir(git_dir: str, value: str) -> bool:
    """Whether the include path *value* of the config in *git_dir* names a file inside it. A relative
    path resolves against the folder of the including file: the git dir."""
    target = os.path.normpath(os.path.join(git_dir, os.path.expanduser(value)))
    roots = {os.path.normpath(git_dir), os.path.realpath(git_dir)}
    return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep)
               for path in {target, os.path.realpath(target)} for root in roots)


def _planted_worktree_configs(repo: str, git_dir: str) -> list[str]:
    """The `config.worktree` files of the git dir that exist, whatever the extension says: one
    becomes active once the host turns the extension on. Paths are relative to *repo*."""
    found = [f"{git_dir}/config.worktree"] if _kind(f"{repo}/{git_dir}/config.worktree") is not None else []
    if (kind := _kind(f"{repo}/{git_dir}/worktrees")) is None:
        return found
    if kind != "dir":
        return [*found, f"{git_dir}/worktrees (not a directory)"]
    try:
        with os.scandir(f"{repo}/{git_dir}/worktrees") as entries:
            return found + sorted(f"{git_dir}/worktrees/{entry.name}/config.worktree" for entry in entries
                                  if _kind(f"{entry.path}/config.worktree") is not None)
    except OSError as e:
        return [*found, f"{git_dir}/worktrees (cannot be read: {e.strerror})"]
    except StoreRefused:  # `_kind` of an entry
        return [*found, f"{git_dir}/worktrees (cannot be read: an entry cannot be examined)"]


def worktree_config_problem(repo: str, git_dir: str) -> str | None:
    """The launcher's cld/vcs/git.py:check_worktree_config: why host git must not run on the store with
    the git dir *git_dir* of *repo*, None when it may. The git dir is read-write for the agent, so
    `<git dir>/config` must not set `extensions.worktreeConfig` or include a file inside the git dir,
    and no `config.worktree` file may exist, or host git would read settings no row protects
    (hooks, fsmonitor, ssh command). Raises StoreRefused when a path cannot be examined."""
    config = f"{git_dir}/config"
    try:
        data = read_repo_file(repo, config)
    except SecretsRefused as e:
        return f"{config} cannot be read: {e}"
    if data is None:
        return None
    if _WORKTREE_CONFIG_KEY.search(data):
        return (f"{config} sets extensions.worktreeConfig: a container can plant config.worktree files that host git "
                "(status) and host jj (git fetch) act on, with core.sshCommand, core.fsmonitor or core.hooksPath. "
                "Check them, then run `git config --unset extensions.worktreeConfig` (once sparse-checkout is not needed)")
    if included := next((v for v in config_include_paths(data) if _include_inside_git_dir(f"{repo}/{git_dir}", v)), None):
        return (f"{config} includes '{included}', a file inside the git dir that the container can write "
                "(hooks, fsmonitor, ssh command). Check it, then remove the include")
    if planted := _planted_worktree_configs(repo, git_dir):
        return (f"{planted[0]} exists: the container can write it, and it becomes active once extensions.worktreeConfig "
                "is turned on (core.sshCommand, core.fsmonitor, core.hooksPath). Check it, then delete it")
    if _kind(f"{repo}/{git_dir}/shallow") is not None:
        return (f"{git_dir}/shallow exists: the container can write it, and it cuts the history host git sees "
                "(merge-base, for-each-ref --contains). Check it, then delete it; a truly shallow clone needs "
                "`git fetch --unshallow` first")
    return None


def check_worktree_config(repo: str, git_dir: str = ".git") -> None:
    """worktree_config_problem as a refusal, for a git-only repo, whose host git it would steer.
    Raises StoreRefused."""
    if problem := worktree_config_problem(repo, git_dir):
        raise _unsafe_store(repo, problem)


def check_jj_ids(repo: str) -> None:
    """Both jj ids of *repo* must be regular files, and neither git dir may fail check_git_dir.
    With an id missing any jj call would migrate a legacy config file, planted or not, into the
    host's jj config (design A10). Raises StoreRefused."""
    for rel, legacy in _JJ_IDS:
        if (kind := _kind(f"{repo}/{rel}")) is None:
            if _kind(f"{repo}/{legacy}") is not None:
                raise _unsafe_store(repo, f"unmigrated jj config {legacy}: check it, then run jj once on the host")
            raise _not_prepared(repo)
        if kind != "file":
            raise _unsafe_store(repo, f"{rel} is a {kind}, expected a file")
    for git_dir in _GIT_DIRS:
        check_git_dir(repo, git_dir)


@cache
def _host_jj_version() -> str:
    """Output of ``jj --version``, empty when jj is not installed. Asked once per broker
    process. cwd is away from any repo: even this call must not load a repo config."""
    return host.text(host.capture(["jj", "--version"], cwd="/"))


def require_host_jj() -> None:
    """The launcher's minimum (cld/docker.py:_check_jj_version) on the broker's own jj: its
    PATH comes from broker.conf, and a jj older than 0.38 also reads the agent-writable repo
    config files. Raises StoreRefused."""
    version = _host_jj_version()
    found = re.search(r"(\d+)\.(\d+)", version)
    if not found or (int(found[1]), int(found[2])) < _JJ_MIN_VERSION:
        raise StoreRefused(f"denied: host jj '{version or 'not found'}' is older than "
                           f"{'.'.join(map(str, _JJ_MIN_VERSION))}")


def host_jj(repo: str, *args: str, snapshot: bool = False) -> str | None:
    """stdout of host ``jj -R <repo> <args>``, None if it failed or *repo* has no jj store.
    Every host jj call on a repo goes through here: it runs after check_jj_ids, the git_target
    check and require_host_jj, and never without them. Without *snapshot* the call leaves the
    working copy alone. Raises StoreRefused."""
    if _kind(f"{repo}/.jj") is None:
        return None
    check_jj_ids(repo)
    _git_target_layout(repo)
    require_host_jj()
    return host.out("jj", "-R", repo, *(() if snapshot else ("--ignore-working-copy",)), *args)


def git_only(repo: str) -> bool:
    return os.path.isdir(f"{repo}/.git") and not os.path.lexists(f"{repo}/.jj")


def host_git(repo: str, *args: str) -> str | None:
    """stdout of host ``git --git-dir <repo>/.git <args>``, None if it failed. For a git-only repo
    (no ``.jj``) after the same store checks the runner mount makes, so git never loads the config
    or hooks of a git dir the container can write, and with replace refs, grafts and the commit-graph
    switched off (`_STORE_GIT_ENV`, `_STORE_GIT_FLAGS`). Raises StoreRefused."""
    layout = store_layout(repo)
    return host.out("git", *_STORE_GIT_FLAGS, "--git-dir", f"{repo}/{layout.git_dir}", *args,
                    env={**os.environ, **_STORE_GIT_ENV})


def git_branch_tip(repo: str, branch: str) -> str | None:
    """Commit id of ``refs/heads/<branch>`` in a git-only *repo*: committed work only, as a git
    worktree has no working-copy snapshot to read. None if the branch is missing."""
    return host_git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")


def store_rows(layout: StoreLayout) -> list[tuple[str, str, bool]]:
    """The eleven mount rows as ``(path, kind, readonly)``; the path is the same under the host
    repo and under the container root. The ``commondir`` row is a placeholder that keeps the
    agent from creating that file."""
    git = layout.git_dir
    rows = [
        (".jj", "dir", False),
        (".jj/working_copy", "dir", True),
        (".jj/repo", "dir", False),
        (".jj/repo/config-id", "file", True),
        (".jj/repo/store", "dir", False),
        (".jj/repo/store/git_target", "file", True),
    ] if layout.jj else []
    rows += [(git, "dir", False), (f"{git}/config", "file", True), (f"{git}/hooks", "dir", True),
             (f"{git}/commondir", "file", True)]
    if layout.jj:
        rows.append((".jj/workspace-config-id", "file", True))
    return rows


def _git_target_layout(repo: str) -> StoreLayout:
    """The layout of a jj repo, if ``git_target`` names the repo's own git dir."""
    try:
        raw = read_repo_file(repo, ".jj/repo/store/git_target", 4096)
    except SecretsRefused as e:
        raise _unsafe_store(repo, str(e)) from None
    store = f"{repo}/.jj/repo/store"
    target = os.path.normpath(os.path.join(store, (raw or b"").decode(errors="surrogateescape").strip()))
    bases = {os.path.normpath(repo), os.path.realpath(repo)}
    for git_dir in _GIT_DIRS:
        if target in {os.path.normpath(os.path.join(base, git_dir)) for base in bases}:
            return StoreLayout(jj=True, git_dir=git_dir)
    raise _unsafe_store(repo, f"git_target points to {target}, outside this repo's git dirs")


def store_layout(repo: str) -> StoreLayout:
    """The launcher preflight (cld/docker.py:prepare_store_mounts) without its repairs: it
    refuses where the launcher would create an id, ``hooks`` or the ``commondir`` placeholder.
    Raises StoreRefused."""
    if _kind(f"{repo}/.jj") is not None:
        _require_kind(repo, ".jj", "dir")
        if _kind(f"{repo}/.jj/repo") == "file":
            raise _unsafe_store(repo, "secondary jj workspace (.jj/repo is a file)")
        for rel, expected in ((".jj/repo", "dir"), (".jj/repo/store", "dir"), (".jj/repo/store/git_target", "file")):
            _require_kind(repo, rel, expected)
        check_jj_ids(repo)
        layout = _git_target_layout(repo)
    elif (git_kind := _kind(f"{repo}/.git")) == "file":
        raise _unsafe_store(repo, "git worktree (.git is a file)")
    elif git_kind is None:
        raise _unsafe_store(repo, "neither a .jj nor a .git directory")
    else:
        layout = StoreLayout(jj=False, git_dir=".git")
    check_git_dir(repo, layout.git_dir)
    for rel, expected, _ in store_rows(layout):
        if rel in (f"{layout.git_dir}/hooks", f"{layout.git_dir}/commondir") and _kind(f"{repo}/{rel}") is None:
            raise _not_prepared(repo)
        _require_kind(repo, rel, expected)
    if layout.jj:
        if problem := worktree_config_problem(repo, layout.git_dir):
            print(f"[cld-broker] repo {repo}: {problem}. A jj store is mounted anyway, so this is a warning only.",
                  file=sys.stderr)
    else:
        check_worktree_config(repo)
    return layout


def store_mounts(repo: str, root: str) -> list[str]:
    """``--mount`` arguments of the store rows, host repo at *repo*, container side at *root*.
    ``--mount`` instead of ``-v``: a missing source fails the run and is not created on the host."""
    if csv_unsafe(repo):
        raise _unsafe_store(repo, "its path contains a comma or a quote, which would split the --mount value")
    args: list[str] = []
    for rel, _, readonly in store_rows(store_layout(repo)):
        args += ["--mount", f"type=bind,src={repo}/{rel},dst={root}/{rel}" + (",readonly" if readonly else "")]
    return args


_JJ_VERSION_LABEL = "org.cld.jj-version"
_JJ_MIN_VERSION = (0, 38)


def require_jj_image(image: str) -> None:
    """Refuse unless *image* labels a jj of 0.38 or newer (set from the JJ_VERSION build arg).
    Older jj also reads the repo's own config files, which the container can write."""
    version = host.label(image, _JJ_VERSION_LABEL) or ""
    found = re.match(r"(\d+)\.(\d+)", version)
    if not found or (int(found[1]), int(found[2])) < _JJ_MIN_VERSION:
        raise Denied(f"denied: image {image} has no label {_JJ_VERSION_LABEL} of "
                     f"{'.'.join(map(str, _JJ_MIN_VERSION))} or newer (found '{version}') "
                     "-- rebuild it with its build.sh")


def commit_id(repo: str, revset: str, *, snapshot: bool = False) -> str | None:
    """The commit id of *revset* in *repo*, through host jj. Raises StoreRefused."""
    return host_jj(repo, "log", "--no-graph", "-n1", "-r", revset, "-T", "commit_id", snapshot=snapshot)


def forget_workspace(repo: str, workspace: str) -> None:
    try:
        host_jj(repo, "workspace", "forget", workspace)
    except StoreRefused as e:
        print(f"[cld-broker] workspace {workspace} not forgotten: {e}", file=sys.stderr)
