"""Shared helpers and fixtures for the broker tests (formerly in tests/test_broker_script.py)."""

from __future__ import annotations

import importlib
import os
import shutil
import stat
from pathlib import Path

import pytest

from cld_broker import caller, contract, core, host, output, runner, secrets, store

# First lines of a fake jj run by a full-script test: the broker asks `jj --version` once per process.
_FAKE_JJ_VERSION = '[ "${1:-}" != --version ] || { echo "jj 0.45.1"; exit 0; }\n'

_real_host_jj_version = store._host_jj_version


class LegacyBroker:
    """Maps the old single-module names of tests/test_broker_script.py onto the new package.

    The per-action module is imported lazily, so a test file collects before that action exists;
    its cases then fail on the missing module or on behaviour, as the plan allows."""

    _exec = staticmethod(output.run_child)  # the old `_exec` stub target
    _label = staticmethod(host.label)

    def __init__(self, action_module: str) -> None:
        object.__setattr__(self, "_action_module", action_module)
        object.__setattr__(self, "_module", None)

    def __getattr__(self, name: str):
        for module in (core, contract, caller, host, output, runner, secrets, store):
            if hasattr(module, name):
                return getattr(module, name)
        if self._module is None:
            object.__setattr__(self, "_module", importlib.import_module(self._action_module))
        return getattr(self._module, name)


def _fakebin(tmp_path: Path, monkeypatch, **scripts: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in scripts.items():
        (bindir / name).write_text("#!/usr/bin/env bash\n" + body)
        (bindir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return bindir


def _make_store(path: Path, layout: str = "colocated") -> Path:
    """*path* holding exactly the files the store mount rows name, as a jj repo
    (`colocated` git dir or `internal` one) or a git-only repo. Nothing runs jj."""
    git = {"colocated": ".git", "internal": ".jj/repo/store/git", "git-only": ".git"}[layout]
    (path / git / "hooks").mkdir(parents=True)
    (path / git / "config").write_text("")
    (path / git / "commondir").write_text(".")
    if layout != "git-only":
        (path / ".jj/working_copy").mkdir(parents=True)
        (path / ".jj/repo/store").mkdir(parents=True, exist_ok=True)
        (path / ".jj/repo/config-id").write_text("id")
        (path / ".jj/workspace-config-id").write_text("id")
        (path / ".jj/repo/store/git_target").write_text("../../../.git" if layout == "colocated" else "git")
    return path


def _write_registry(home: Path, body: str) -> None:
    (home / ".config" / "cld").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "cld" / "config.toml").write_text(body)


def _secrets_at(path: Path) -> secrets.Secrets:
    """The Secrets a resolve of *path* gives, for tests that stub the resolver."""
    return secrets.Secrets(str(path), ".", None, path.read_bytes() if path.exists() else None)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _refused(callable_, *args, **kwargs) -> str:
    with pytest.raises(secrets.SecretsRefused) as excinfo:
        callable_(*args, **kwargs)
    return str(excinfo.value)


# What each layout's mount set must be, written out here rather than derived from either
# builder (design section 3.1): path -> read-only.
_EXPECTED_ROWS = {
    "colocated": {".jj": False, ".jj/working_copy": True, ".jj/repo": False, ".jj/repo/config-id": True,
                  ".jj/repo/store": False, ".jj/repo/store/git_target": True, ".git": False,
                  ".git/config": True, ".git/hooks": True, ".git/commondir": True, ".jj/workspace-config-id": True},
    "internal": {".jj": False, ".jj/working_copy": True, ".jj/repo": False, ".jj/repo/config-id": True,
                 ".jj/repo/store": False, ".jj/repo/store/git_target": True, ".jj/repo/store/git": False,
                 ".jj/repo/store/git/config": True, ".jj/repo/store/git/hooks": True,
                 ".jj/repo/store/git/commondir": True, ".jj/workspace-config-id": True},
    "git-only": {".git": False, ".git/config": True, ".git/hooks": True, ".git/commondir": True},
}


def _mount_specs(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]


def _parse_mounts(specs: list[str], host_repo: Path, root: str) -> dict[tuple[str, str], bool]:
    """{(source relative to the repo, target relative to the root): read-only} of --mount specs."""
    mounts = {}
    for spec in specs:
        kind, src, dst, *flags = spec.split(",")
        assert kind == "type=bind" and src.startswith("src=") and dst.startswith("dst=")
        assert flags in ([], ["readonly"])
        mounts[(os.path.relpath(src.removeprefix("src="), host_repo),
                os.path.relpath(dst.removeprefix("dst="), root))] = bool(flags)
    return mounts


def _write_cld_config(repo: Path, body: str) -> None:
    (repo / ".cld").mkdir(exist_ok=True)
    (repo / ".cld" / "config.toml").write_text(body)


def _break_secondary_workspace(repo: Path) -> None:
    shutil.rmtree(repo / ".jj/repo")
    (repo / ".jj/repo").write_text("../../main/.jj/repo")


def _break_git_worktree(repo: Path) -> None:
    shutil.rmtree(repo / ".git")
    (repo / ".git").write_text("gitdir: /elsewhere")


def _break_git_target(repo: Path) -> None:
    (repo / ".jj/repo/store/git_target").write_text("/elsewhere/.git")


def _break_symlinked_source(repo: Path) -> None:
    (repo / ".git/config").unlink()
    (repo / ".git/config").symlink_to("/etc/hostname")


def _break_legacy_config_without_id(repo: Path) -> None:
    (repo / ".jj/workspace-config-id").unlink()
    (repo / ".jj/workspace-config.toml").write_text('[revset-aliases]\n"trunk()" = "@"\n')


def _break_no_store(repo: Path) -> None:
    shutil.rmtree(repo / ".jj")
    shutil.rmtree(repo / ".git")


def _git_dir(repo: Path) -> Path:
    return repo / ".git" if (repo / ".git" / "hooks").is_dir() else repo / ".jj/repo/store/git"


def _break_commondir_redirect(repo: Path) -> None:
    (_git_dir(repo) / "commondir").write_text("../elsewhere")


def _break_commondir_newline(repo: Path) -> None:
    (_git_dir(repo) / "commondir").write_text(".\n")


def _break_commondir_symlink(repo: Path) -> None:
    (_git_dir(repo) / "commondir").unlink()
    (_git_dir(repo) / "commondir").symlink_to(".")


def _break_commondir_directory(repo: Path) -> None:
    (_git_dir(repo) / "commondir").unlink()
    (_git_dir(repo) / "commondir").mkdir()


def _break_modules(repo: Path) -> None:
    (_git_dir(repo) / "modules").mkdir()


def _break_modules_file(repo: Path) -> None:
    (_git_dir(repo) / "modules").write_text("")


def _drop_id(repo: Path, rel: str) -> None:
    (repo / rel).unlink()


def _symlink_id(repo: Path, rel: str) -> None:
    (repo / rel).unlink()
    (repo / rel).symlink_to("/etc/hostname")


def _legacy_next_to_missing_id(repo: Path, rel: str) -> None:
    (repo / rel).unlink()
    (repo / dict(store._JJ_IDS)[rel]).write_text("")


@pytest.fixture(autouse=True)
def conf(monkeypatch):
    settings = {}
    monkeypatch.setattr(host, "CONF", settings)
    return settings


@pytest.fixture(autouse=True)
def runner_image_jj(monkeypatch):
    """Runner and server images label a new enough jj. Tests of other labels still reach the stubbed docker."""
    real_label = host.label
    monkeypatch.setattr(
        host, "label",
        lambda container, key: "0.45.1" if key == store._JJ_VERSION_LABEL else real_label(container, key),
    )


@pytest.fixture(autouse=True)
def host_jj_version(monkeypatch):
    """The host jj is new enough. Tests of the version check itself put _real_host_jj_version back."""
    monkeypatch.setattr(store, "_host_jj_version", lambda: "jj 0.45.1")


@pytest.fixture
def stage(tmp_path, monkeypatch, conf) -> Path:
    """A valid secrets stage dir, with HOME away from the operator's real config."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    conf["SECRETS_STAGE_DIR"] = str(tmp_path / "stage")
    conf["VENV_CACHE_ROOT"] = ""
    return tmp_path / "stage"


@pytest.fixture
def repo(tmp_path) -> Path:
    return _make_store(tmp_path / "repo")
