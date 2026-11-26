"""Tests for the shell glue of the runtests and graphqlserver images.

graphqlserver still materializes a jj workspace: that step must never snapshot
the mounted store's own working copy -- the host user's checkout, possibly
mid-edit -- and forgetting the workspace must leave no stray commit behind.
It rests on jj behaviour, so the real fragment runs against a real jj repo: a
jj upgrade that changes it fails here.

runtests checks a fixed commit out with git plumbing instead (docs/design-broker-test-jobs.md
8.1), and with `CLD_RT_RESULTS_DIR` writes the broker's `events`, `log` and `exit`.
Its tests run the whole entrypoint script with `poetry`, `pytest`, `venv-cache.sh`,
`seed-secure-config.sh` and (where the timing matters) `timeout` stubbed on `PATH`.

The ssh wrapper (scripts/ssh-wrapper.sh) runs with ssh, getent and mountpoint
stubbed.
"""

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUNTESTS = ROOT / "runtests" / "entrypoint.sh"
GRAPHQLSERVER = ROOT / "graphqlserver" / "entrypoint.sh"
# Only graphqlserver creates a jj workspace; runtests checks the commit out with git.
WORKSPACE_ENTRYPOINTS = [GRAPHQLSERVER]
WORKSPACE_IDS = ["graphqlserver"]
SCRIPTS = ROOT / "scripts"
SSH_WRAPPER = SCRIPTS / "ssh-wrapper.sh"


def _fragment(entrypoint: Path, repo: Path) -> str:
    """From `cd /repo` through the cd into the checked-out workspace, with the
    store mount point pointed at *repo*."""
    match = re.search(r'^cd /repo$.*?^cd "\$work/\$PROJECT_SUBDIR"$', entrypoint.read_text(),
                      re.MULTILINE | re.DOTALL)
    assert match, f"workspace fragment not found in {entrypoint}"
    return match.group(0).replace("/repo", str(repo))


def _jj_has_secure_config() -> bool:
    if shutil.which("jj") is None:
        return False
    found = re.search(r"(\d+)\.(\d+)", subprocess.run(["jj", "--version"], capture_output=True, text=True).stdout)
    return bool(found) and (int(found[1]), int(found[2])) >= (0, 38)


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "jj-config.toml"
    config.write_text('[user]\nname = "test"\nemail = "test@localhost"\n')
    (tmp_path / "home").mkdir()
    # Out of the runner's own workspace: see tests/test_docker.py:jj_home.
    monkeypatch.chdir(tmp_path)
    return {**os.environ, "PATH": f"{SCRIPTS}:{os.environ['PATH']}", "JJ_CONFIG": str(config),
            "HOME": str(tmp_path / "home"), "HOSTNAME": "abc123",
            "GQL_WORKSPACE": "gql-abc123", "PROJECT_SUBDIR": "."}


def _jj(env: dict, repo: Path, *args: str) -> str:
    return subprocess.run(["jj", "-R", str(repo), "--ignore-working-copy", *args], env=env,
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path, env):
    """A store whose working copy has an edit jj has not snapshotted yet."""
    repo = tmp_path / "repo"
    subprocess.run(["jj", "git", "init", str(repo)], env=env, capture_output=True, check=True)
    (repo / "tracked.txt").write_text("committed\n")
    subprocess.run(["jj", "-R", str(repo), "commit", "-m", "first"], env=env, capture_output=True, check=True)
    (repo / "host-edit.txt").write_text("in progress\n")
    return repo


def _run(entrypoint: Path, repo: Path, env: dict, revision: str, after: str = "") -> subprocess.CompletedProcess:
    script = "\n".join(["set -euo pipefail", _fragment(entrypoint, repo), after])
    return subprocess.run(["bash", "-c", script], env={**env, "REVISION": revision}, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("jj") is None, reason="needs jj")
@pytest.mark.parametrize("entrypoint", WORKSPACE_ENTRYPOINTS, ids=WORKSPACE_IDS)
class TestWorkspaceStep:
    def test_checks_out_the_revision_without_snapshotting_the_store(self, entrypoint, repo, env):
        result = _run(entrypoint, repo, env, "@-", after="cat tracked.txt; test ! -e host-edit.txt")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "committed\n"
        assert _jj(env, repo, "diff", "-r", "default@", "--name-only") == ""

    def test_forget_on_exit_leaves_no_stray_commit(self, entrypoint, repo, env):
        default_wc = _jj(env, repo, "log", "--no-graph", "-r", "default@", "-T", "commit_id")
        result = _run(entrypoint, repo, env, "@-", after="echo junk > byproduct.txt")
        assert result.returncode == 0, result.stderr
        assert _jj(env, repo, "workspace", "list", "-T", 'name ++ "\\n"') == "default\n"
        assert _jj(env, repo, "log", "--no-graph", "-r", "heads(all())", "-T", "commit_id") == default_wc

    def test_unknown_revision_fails_with_jj_error(self, entrypoint, repo, env):
        result = _run(entrypoint, repo, env, "no-such-rev")
        assert result.returncode != 0
        assert "no-such-rev" in result.stderr

    def test_workspace_add_failure_is_reported(self, entrypoint, repo, env):
        name = "runtests-abc123" if entrypoint.parent.name == "runtests" else "gql-abc123"
        subprocess.run(["jj", "-R", str(repo), "workspace", "add", "--name", name, str(repo.parent / "taken")],
                       env=env, capture_output=True, check=True)
        result = _run(entrypoint, repo, env, "@-")
        assert result.returncode != 0
        assert "already exists" in result.stderr

    def test_rewritten_revision_uses_the_current_commit(self, entrypoint, repo, env):
        """The caller snapshotted again after REVISION was resolved: its old
        commit is hidden, and building on it would revive it as a divergent twin."""
        old = _jj(env, repo, "log", "--no-graph", "-r", "@-", "-T", "commit_id")
        change = _jj(env, repo, "log", "--no-graph", "-r", "@-", "-T", "change_id")
        (repo / "tracked.txt").write_text("rewritten\n")
        subprocess.run(["jj", "-R", str(repo), "squash"], env=env, capture_output=True, check=True)
        result = _run(entrypoint, repo, env, old, after="cat tracked.txt")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "rewritten\n"
        assert _jj(env, repo, "log", "--no-graph", "-r", f"change_id({change})", "-T", 'commit_id ++ "\n"').count("\n") == 1


def _read_only(path: Path) -> None:
    """chmod -R a-w, the stand-in for a `readonly` bind mount."""
    for entry in [path, *(path.rglob("*") if path.is_dir() else [])]:
        entry.chmod(entry.stat().st_mode & ~0o222)


@pytest.fixture
def store_only(repo, env):
    """*repo* as the broker mounts it into a runner: only `.jj` and the git dir, no checkout, and the
    read-only rows of the mount set write-protected. Read-only binds are simulated with
    chmod, which root ignores."""
    for entry in repo.iterdir():
        if entry.name not in (".jj", ".git"):
            entry.unlink()
    for scope in ("--repo", "--workspace"):  # the launcher preflight creates the ids this way
        subprocess.run(["jj", "-R", str(repo), "--ignore-working-copy", "config", "path", scope], env=env,
                       capture_output=True, check=True)
    git = repo / ".git" if (repo / ".git").is_dir() else repo / ".jj/repo/store/git"
    (git / "hooks").mkdir(exist_ok=True)
    protected = [repo / ".jj/working_copy", repo / ".jj/repo/config-id", repo / ".jj/repo/store/git_target",
                 repo / ".jj/workspace-config-id", git / "config", git / "hooks"]
    for path in protected:
        _read_only(path)
    yield repo
    for entry in [repo, *repo.rglob("*")]:
        if not entry.is_symlink():
            entry.chmod(entry.stat().st_mode | 0o200)


@pytest.mark.skipif(not _jj_has_secure_config(), reason="needs jj 0.38+ (the jj ids exist)")
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores read-only modes")
@pytest.mark.parametrize("entrypoint", WORKSPACE_ENTRYPOINTS, ids=WORKSPACE_IDS)
class TestStoreOnlyRepo:
    """The broker mounts only the jj/git store at /repo (docs/design-secrets-containment.md
    section 5): the workspace step must work with nothing but `.jj` there, with the
    protected rows read-only, and never touch the default workspace."""

    def _tree(self, repo: Path) -> dict[str, tuple[int, int, bytes]]:
        return {str(p): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(repo.rglob("*")) if p.is_file() and not p.is_symlink()
                and any(part in p.parts for part in ("working_copy", "config-id", "git_target", "workspace-config-id"))}

    def test_checks_out_the_revision_from_the_store_alone(self, entrypoint, store_only, env):
        default_wc = _jj(env, store_only, "log", "--no-graph", "-r", "default@", "-T", "commit_id")
        protected = self._tree(store_only)
        result = _run(entrypoint, store_only, env, "@-", after="cat tracked.txt")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "committed\n"
        assert {p.name for p in store_only.iterdir()} <= {".jj", ".git"}
        assert _jj(env, store_only, "log", "--no-graph", "-r", "default@", "-T", "commit_id") == default_wc
        assert _jj(env, store_only, "workspace", "list", "-T", 'name ++ "\\n"') == "default\n"
        assert self._tree(store_only) == protected

    def test_fresh_home_leaves_the_config_ids_alone(self, entrypoint, store_only, env, tmp_path):
        """The broker runs the images with an empty $HOME. Without a config record there, jj rewrites
        each config id by rename, which the read-only bind over it refuses (EBUSY)."""
        (tmp_path / "fresh").mkdir()
        protected = self._tree(store_only)
        result = _run(entrypoint, store_only, {**env, "HOME": str(tmp_path / "fresh")}, "@-", after="cat tracked.txt")
        assert result.returncode == 0, result.stderr
        assert self._tree(store_only) == protected


@pytest.mark.parametrize("entrypoint", WORKSPACE_ENTRYPOINTS, ids=WORKSPACE_IDS)
def test_every_jj_call_in_the_store_ignores_its_working_copy(entrypoint, tmp_path):
    """Static: every jj call before the `cd` into the new workspace. /repo holds no checkout,
    so a plain jj there would snapshot every file as deleted (or fail on the read-only rows)."""
    fragment = _fragment(entrypoint, tmp_path).split("\nelse\n")[1].split('\n    cd "$work"\n')[0]
    calls = re.findall(r"\bjj\b[^\n]*", re.sub(r"^\s*#.*$", "", fragment, flags=re.MULTILINE))
    assert len(calls) >= 4
    assert all("--ignore-working-copy" in call for call in calls)


def _git(env: dict, repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                          env=env, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def git_repo(tmp_path, env):
    """A git store with one committed file, a later uncommitted edit and an untracked file."""
    repo = tmp_path / "git-repo"
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
    (repo / "tracked.txt").write_text("committed\n")
    _git(env, repo, "add", "tracked.txt")
    _git(env, repo, "commit", "-q", "-m", "first")
    (repo / "tracked.txt").write_text("edited, not committed\n")
    (repo / "host-edit.txt").write_text("in progress\n")
    return repo


@pytest.mark.parametrize("entrypoint", WORKSPACE_ENTRYPOINTS, ids=WORKSPACE_IDS)
class TestGitWorkspaceStep:
    """A store with no .jj is checked out through a detached git worktree at the commit the broker resolved."""

    def test_checks_out_the_committed_revision_only(self, entrypoint, git_repo, env):
        rev = _git(env, git_repo, "rev-parse", "HEAD").strip()
        result = _run(entrypoint, git_repo, env, rev, after="cat tracked.txt; test ! -e host-edit.txt")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "committed\n"

    def test_the_worktree_is_removed_on_exit(self, entrypoint, git_repo, env):
        rev = _git(env, git_repo, "rev-parse", "HEAD").strip()
        result = _run(entrypoint, git_repo, env, rev, after="echo junk > byproduct.txt")
        assert result.returncode == 0, result.stderr
        assert _git(env, git_repo, "worktree", "list", "--porcelain").count("worktree ") == 1
        assert _git(env, git_repo, "status", "--porcelain").splitlines() == [" M tracked.txt", "?? host-edit.txt"]

    def test_unknown_revision_fails_with_a_message(self, entrypoint, git_repo, env):
        result = _run(entrypoint, git_repo, env, "no-such-rev")
        assert result.returncode != 0
        assert "cannot resolve no-such-rev in the git store" in result.stderr

    def test_a_hook_of_the_store_never_runs(self, entrypoint, git_repo, env, tmp_path):
        """The runner images have no hooks setting of their own, and a failing post-checkout
        would fail `git worktree add`; a working one would run host code."""
        marker = tmp_path / "hook-ran"
        hook = git_repo / ".git/hooks/post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        hook.chmod(0o755)
        rev = _git(env, git_repo, "rev-parse", "HEAD").strip()
        result = _run(entrypoint, git_repo, env, rev, after="cat tracked.txt")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "committed\n"
        assert not marker.exists()


def test_graphqlserver_takes_over_the_registration_a_killed_server_left(git_repo, env):
    """docker rm -f skips the exit trap: the registration of the old container's worktree stays."""
    rev = _git(env, git_repo, "rev-parse", "HEAD").strip()
    stale = Path(env["HOME"]) / "gql-abc123"
    _git(env, git_repo, "worktree", "add", "--detach", str(stale), rev)
    shutil.rmtree(stale)
    result = _run(GRAPHQLSERVER, git_repo, env, rev, after="cat tracked.txt")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "committed\n"


class TestSshWrapper:
    """The broker runs the images as the host uid, which has no passwd entry
    there; ssh refuses to run without one, so the wrapper supplies it through
    nss_wrapper. It also never prompts, and trusts a new host key on first use."""

    def _run(self, tmp_path, passwd_entry: bool, cache_mounted: bool) -> dict:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        stubs = {
            "getent": f"exit {0 if passwd_entry else 2}\n",
            "mountpoint": f"exit {0 if cache_mounted else 1}\n",
            "fake-ssh": 'printf "%s\\n" "$@" > "$OUT.argv"; env > "$OUT.env"; '
                        '[ -z "${NSS_WRAPPER_PASSWD:-}" ] || tail -n1 "$NSS_WRAPPER_PASSWD" > "$OUT.passwd"\n',
        }
        for name, body in stubs.items():
            (bindir / name).write_text("#!/bin/sh\n" + body)
            (bindir / name).chmod(0o755)
        cache = tmp_path / "cache"
        wrapper = tmp_path / "ssh"
        wrapper.write_text(SSH_WRAPPER.read_text().replace("/usr/bin/ssh", str(bindir / "fake-ssh"))
                           .replace("/cache", str(cache)))
        wrapper.chmod(0o755)
        home = tmp_path / "home"
        home.mkdir()
        out = tmp_path / "out"
        env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "USER": "runtests", "OUT": str(out)}
        result = subprocess.run([str(wrapper), "git@gitlab.example", "git-upload-pack 'g/p.git'"],
                                env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        env_lines = Path(f"{out}.env").read_text().splitlines()
        return {
            "argv": Path(f"{out}.argv").read_text().splitlines(),
            "env": dict(line.partition("=")[::2] for line in env_lines),
            "passwd": Path(f"{out}.passwd").read_text() if Path(f"{out}.passwd").exists() else None,
            "home": home, "cache": cache,
        }

    def test_supplies_a_passwd_entry_for_an_unknown_uid(self, tmp_path):
        run = self._run(tmp_path, passwd_entry=False, cache_mounted=False)
        assert run["env"]["LD_PRELOAD"] == "libnss_wrapper.so"
        assert run["env"]["NSS_WRAPPER_GROUP"] == "/etc/group"
        assert run["passwd"] == f"runtests:x:{os.getuid()}:{os.getgid()}::{run['home']}:/bin/sh\n"

    def test_known_uid_runs_ssh_unwrapped(self, tmp_path):
        run = self._run(tmp_path, passwd_entry=True, cache_mounted=False)
        assert "LD_PRELOAD" not in run["env"]
        assert run["passwd"] is None

    def test_never_prompts_and_trusts_on_first_use(self, tmp_path):
        run = self._run(tmp_path, passwd_entry=True, cache_mounted=False)
        assert run["argv"] == ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                               "-o", f"UserKnownHostsFile={run['home']}/.ssh/known_hosts",
                               "git@gitlab.example", "git-upload-pack 'g/p.git'"]

    def test_learned_host_keys_persist_in_the_cache_mount(self, tmp_path):
        run = self._run(tmp_path, passwd_entry=True, cache_mounted=True)
        assert f"UserKnownHostsFile={run['cache']}/ssh/known_hosts" in run["argv"]
        assert (run["cache"] / "ssh").is_dir()


# --- runtests: git-plumbing checkout and results mode (design 8.1) -------------

POETRY_STUB = """#!/bin/sh
case "$1" in
    install) exit "${STUB_INSTALL_RC:-0}" ;;
    run) shift; exec "$@" ;;
    *) exit 0 ;;
esac
"""

PYTEST_STUB = """#!/bin/bash
echo "pytest args: $*"
if [ -n "${STUB_PYTEST_HOLD_PIPE:-}" ]; then
    # What a test-started server looks like: a child that outlives pytest and keeps
    # the log pipe's write end open.
    sleep "$STUB_PYTEST_HOLD_PIPE" &
fi
if [ -n "${STUB_PYTEST_SLEEP:-}" ]; then
    date +%s > "$STUB_PYTEST_INT.started"
    trap 'date +%s > "$STUB_PYTEST_INT"; exit 130' INT
    # Detached from the log pipe: this test is about the signal, not about cleanup.
    sleep "$STUB_PYTEST_SLEEP" >/dev/null 2>&1 3>&- &
    wait $!
fi
[ -z "${STUB_PYTEST_OUT:-}" ] || printf '%s\\n' "$STUB_PYTEST_OUT"
exit "${STUB_PYTEST_RC:-0}"
"""

FAKE_TIMEOUT_STUB = """#!/bin/sh
# timeout -s INT -k <grace> <left> cmd...
[ "$1" = "-s" ] && shift 2
grace=
[ "$1" = "-k" ] && { grace=$2; shift 2; }
left=$1
shift
printf '%s %s\\n' "$grace" "$left" > "$STUB_TIMEOUT_ARGS"
[ -z "${STUB_TIMEOUT_SLEEP:-}" ] || sleep "$STUB_TIMEOUT_SLEEP"
exit "${STUB_TIMEOUT_RC:-0}"
"""


@pytest.fixture
def stubs(tmp_path):
    """What the image provides: poetry, pytest, venv-cache.sh and seed-secure-config.sh."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "poetry": POETRY_STUB,
        "pytest": PYTEST_STUB,
        "venv-cache.sh": "#!/bin/sh\necho venv-cache ran\nexit 0\n",
        "seed-secure-config.sh": "#!/bin/sh\nexit 0\n",
    }.items():
        path = bindir / name
        path.write_text(body)
        path.chmod(0o755)
    return bindir


@pytest.fixture
def secrets_file(tmp_path):
    path = tmp_path / "run.env"
    path.write_text("RUN_SECRET=value\n")
    return path


def _runtests_script(tmp_path: Path, repo: Path) -> Path:
    """The runtests entrypoint with its absolute paths pointed at the test dirs."""
    script = tmp_path / "runtests-entrypoint.sh"
    script.write_text(RUNTESTS.read_text()
                      .replace("/repo", str(repo))
                      .replace("/tmp/rt-timeout.pid", str(tmp_path / "rt-timeout.pid"))
                      .replace("/tmp/runtests.out", str(tmp_path / "runtests.out"))
                      .replace("/tmp/jj-config.toml", str(tmp_path / "jj-config.toml")))
    script.chmod(0o755)
    return script


def _script_env(env: dict, bins: list[Path], secrets: Path, *, unset: tuple[str, ...] = (),
                **extra) -> dict:
    # A CLD_RT_* value in the test runner's own environment must not leak in.
    run_env = {k: v for k, v in env.items() if not k.startswith("CLD_RT_") and k not in unset}
    run_env["PATH"] = ":".join([*(str(bin_) for bin_ in bins), env["PATH"]])
    run_env["SECRETS_FILE"] = str(secrets)
    run_env.update({k: str(v) for k, v in extra.items()})
    return run_env


def _env_dump_pytest(tmp_path: Path, after: str = "") -> Path:
    """A pytest stub that dumps its environment (to `$PYTEST_ENV_DUMP`) and runs *after*; it
    shadows the standard stub on PATH."""
    bindir = tmp_path / "env-pytest"
    bindir.mkdir()
    path = bindir / "pytest"
    path.write_text("#!/bin/bash\nenv > \"$PYTEST_ENV_DUMP\"\n" + (after + "\n" if after else ""))
    path.chmod(0o755)
    return bindir


def _env_dump(path: Path) -> dict[str, str]:
    return dict(line.partition("=")[::2] for line in path.read_text().splitlines())


def _graphqlserver_script(tmp_path: Path, repo: Path) -> Path:
    """The graphqlserver entrypoint with its absolute paths pointed at the test dirs."""
    script = tmp_path / "graphqlserver-entrypoint.sh"
    script.write_text(GRAPHQLSERVER.read_text()
                      .replace("/repo", str(repo))
                      .replace("/tmp/jj-config.toml", str(tmp_path / "jj-config.toml")))
    script.chmod(0o755)
    return script


def _run_graphqlserver(tmp_path: Path, repo: Path, env: dict, bins: list[Path], secrets: Path,
                       revision: str, *, unset_env: tuple[str, ...] = (), **extra):
    script = _graphqlserver_script(tmp_path, repo)
    run_env = _script_env(env, bins, secrets, unset=unset_env, REVISION=str(revision), **extra)
    return subprocess.run(["bash", str(script)], env=run_env, capture_output=True, text=True)


def _fake_timeout(tmp_path: Path) -> Path:
    bindir = tmp_path / "fake-timeout"
    bindir.mkdir()
    path = bindir / "timeout"
    path.write_text(FAKE_TIMEOUT_STUB)
    path.chmod(0o755)
    return bindir


def _commit(env: dict, repo: Path, rev: str = "@-") -> str:
    return _jj(env, repo, "log", "--no-graph", "-n1", "-r", rev, "-T", "commit_id").strip()


def _run_runtests(tmp_path: Path, repo: Path, env: dict, bins: list[Path], secrets: Path,
                  revision: str, *, deadline: int | None = None, unset_env: tuple[str, ...] = (),
                  timeout: float | None = None, **extra):
    script = _runtests_script(tmp_path, repo)
    results = tmp_path / "results"
    results.mkdir(exist_ok=True)
    if deadline is None:
        deadline = int(time.time()) + 600
    run_env = _script_env(env, bins, secrets, unset=unset_env, REVISION=str(revision),
                          CLD_RT_RESULTS_DIR=str(results), CLD_RT_DEADLINE=str(deadline), **extra)
    return subprocess.run(["bash", str(script), "tests/unit"], env=run_env,
                          capture_output=True, text=True, timeout=timeout), results


def _event_names(results: Path) -> list[str]:
    return [line.split(" ", 1)[1] for line in (results / "events").read_text().splitlines()]


def _tree_snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    return {str(path.relative_to(root)): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()}


def _wait_for(predicate, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(f"condition not met within {seconds}s")


@pytest.mark.skipif(shutil.which("jj") is None, reason="needs jj")
class TestRuntestsCheckout:
    """The fixed commit is checked out with git plumbing from the store's git dir, no jj workspace."""

    def _checked_out(self, env: dict) -> Path:
        return Path(env["HOME"]) / "rt-workspace"

    def test_checks_out_a_commit_id(self, tmp_path, repo, env, stubs, secrets_file):
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo))
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "tracked.txt").read_text() == "committed\n"
        assert not (self._checked_out(env) / ".jj").exists()
        assert not (self._checked_out(env) / ".git").exists()
        assert _event_names(results)[-1] == "done 0"

    def test_checkout_leaves_no_git_environment_for_pytest(self, tmp_path, repo, env, stubs,
                                                           secrets_file):
        """The checkout's GIT_INDEX_FILE (and the other checkout-only git variables) must not
        reach pytest: a test that creates its own git repo would use the runner's index."""
        dump = tmp_path / "pytest.env"
        bins = _env_dump_pytest(tmp_path, after=f"""
repo={tmp_path / "temp-repo"}
git init -q "$repo"
echo built > "$repo/file.txt"
git -C "$repo" add file.txt
git -C "$repo" -c user.name=t -c user.email=t@localhost commit -q -m first
""")
        result, results = _run_runtests(tmp_path, repo, env, [bins, stubs], secrets_file,
                                        _commit(env, repo), PYTEST_ENV_DUMP=dump)
        assert result.returncode == 0, result.stderr
        assert _event_names(results)[-1] == "done 0"
        pytest_env = _env_dump(dump)
        for name in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE",
                     "GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE"):
            assert name not in pytest_env

    def test_resolves_a_revset_without_snapshotting_the_store(self, tmp_path, repo, env, stubs, secrets_file):
        result, _ = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, "@-")
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "tracked.txt").read_text() == "committed\n"
        assert _jj(env, repo, "diff", "-r", "default@", "--name-only") == ""

    def test_checks_out_a_hidden_commit(self, tmp_path, repo, env, stubs, secrets_file):
        """The broker resolves the commit before later snapshots hide it; its git object stays."""
        old = _commit(env, repo)
        (repo / "tracked.txt").write_text("rewritten\n")
        subprocess.run(["jj", "-R", str(repo), "squash"], env=env, capture_output=True, check=True)
        result, _ = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, old)
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "tracked.txt").read_text() == "committed\n"

    def test_checks_out_a_git_store(self, tmp_path, git_repo, env, stubs, secrets_file):
        rev = _git(env, git_repo, "rev-parse", "HEAD").strip()
        result, _ = _run_runtests(tmp_path, git_repo, env, [stubs], secrets_file, rev)
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "tracked.txt").read_text() == "committed\n"
        assert not (self._checked_out(env) / "host-edit.txt").exists()

    def test_resolves_a_ref_on_a_git_store(self, tmp_path, git_repo, env, stubs, secrets_file):
        result, _ = _run_runtests(tmp_path, git_repo, env, [stubs], secrets_file, "HEAD")
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "tracked.txt").read_text() == "committed\n"

    def test_a_replace_ref_does_not_swap_the_commit(self, tmp_path, env, stubs, secrets_file):
        repo = tmp_path / "poisoned"
        subprocess.run(["jj", "git", "init", str(repo)], env=env, capture_output=True, check=True)
        (repo / "a.txt").write_text("real\n")
        subprocess.run(["jj", "-R", str(repo), "commit", "-m", "real"], env=env, capture_output=True, check=True)
        real = _commit(env, repo)
        (repo / "a.txt").write_text("swapped\n")
        subprocess.run(["jj", "-R", str(repo), "commit", "-m", "swapped"], env=env, capture_output=True, check=True)
        swapped = _commit(env, repo)
        subprocess.run(["git", "--git-dir", str(repo / ".git"), "update-ref",
                        f"refs/replace/{real}", swapped], check=True)
        result, _ = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, real)
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "a.txt").read_text() == "real\n"

    def test_writes_nothing_to_the_store(self, tmp_path, repo, env, stubs, secrets_file):
        before = _tree_snapshot(repo)
        result, _ = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo))
        assert result.returncode == 0, result.stderr
        assert _tree_snapshot(repo) == before

    @pytest.mark.skipif(not _jj_has_secure_config(), reason="needs jj 0.38+ (the jj ids exist)")
    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores read-only modes")
    def test_checks_out_from_the_store_alone(self, tmp_path, store_only, env, stubs, secrets_file):
        result, _ = _run_runtests(tmp_path, store_only, env, [stubs], secrets_file, _commit(env, store_only))
        assert result.returncode == 0, result.stderr
        assert (self._checked_out(env) / "tracked.txt").read_text() == "committed\n"


@pytest.mark.skipif(shutil.which("jj") is None, reason="needs jj")
class TestRuntestsResultsMode:
    """`CLD_RT_*` contract the broker reads (design 5.4, 5.6, 5.8)."""

    def test_writes_events_log_and_exit(self, tmp_path, repo, env, stubs, secrets_file):
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo))
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""  # the outer part writes nothing to its stdout
        assert _event_names(results) == ["start", "checkout", "install", "pytest", "done 0"]
        assert (results / "exit").read_text() == "0\n"
        assert "pytest args:" in (results / "log").read_text()

    def test_failing_pytest_code_lands_in_exit(self, tmp_path, repo, env, stubs, secrets_file):
        """A failing body must not be cut short by `set -e` before `exit` is written."""
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo),
                                        STUB_PYTEST_RC=3)
        assert result.returncode == 3
        assert (results / "exit").read_text().strip() == "3"
        assert "pytest" in _event_names(results)
        assert _event_names(results)[-1] == "done 3"

    def test_fake_timeout_receives_grace_and_left(self, tmp_path, repo, env, stubs, secrets_file):
        fake = _fake_timeout(tmp_path)
        args = tmp_path / "timeout.args"
        deadline = int(time.time()) + 123
        _run_runtests(tmp_path, repo, env, [fake, stubs], secrets_file, _commit(env, repo),
                      deadline=deadline, CLD_RT_KILL_GRACE=17, STUB_TIMEOUT_ARGS=args)
        grace, left = args.read_text().split()
        assert grace == "17"
        assert 100 < int(left) <= 123

    def test_past_deadline_skips_the_body(self, tmp_path, repo, env, stubs, secrets_file):
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo),
                                        deadline=int(time.time()) - 10)
        assert result.returncode == 124
        assert _event_names(results) == ["start", "deadline", "done 124"]
        assert (results / "exit").read_text().strip() == "124"
        assert not (results / "log").exists()

    def test_deadline_hit_records_the_mark(self, tmp_path, repo, env, stubs, secrets_file):
        """`timeout -k` exits 137; the state comes from the `deadline` mark, not the code."""
        fake = _fake_timeout(tmp_path)
        result, results = _run_runtests(tmp_path, repo, env, [fake, stubs], secrets_file, _commit(env, repo),
                                        deadline=int(time.time()) + 2, STUB_TIMEOUT_ARGS=tmp_path / "t.args",
                                        STUB_TIMEOUT_SLEEP=3, STUB_TIMEOUT_RC=137)
        assert result.returncode == 137
        assert "deadline" in _event_names(results)
        assert _event_names(results)[-1] == "done 137"
        assert (results / "exit").read_text().strip() == "137"

    def test_a_natural_end_after_the_deadline_is_not_timed_out(self, tmp_path, repo, env, stubs, secrets_file):
        """Only the time limit stopping the run marks `deadline`; a body that ends on its own
        past the deadline stays `finished` (design 5.6)."""
        fake = _fake_timeout(tmp_path)
        result, results = _run_runtests(tmp_path, repo, env, [fake, stubs], secrets_file, _commit(env, repo),
                                        deadline=int(time.time()) + 2, STUB_TIMEOUT_ARGS=tmp_path / "t.args",
                                        STUB_TIMEOUT_SLEEP=3, STUB_TIMEOUT_RC=0)
        assert result.returncode == 0
        assert "deadline" not in _event_names(results)
        assert _event_names(results)[-1] == "done 0"

    @pytest.mark.parametrize("deadline", [None, "0"], ids=["unset", "zero"])
    def test_results_mode_without_a_deadline_is_a_setup_failure(self, tmp_path, repo, env, stubs, secrets_file,
                                                               deadline):
        """Results mode is the broker's, and it always passes a deadline; without one the
        run is unbounded, so it is refused instead of marked `timed_out`."""
        script = _runtests_script(tmp_path, repo)
        results = tmp_path / "results"
        results.mkdir()
        extra = {} if deadline is None else {"CLD_RT_DEADLINE": deadline}
        run_env = _script_env(env, [stubs], secrets_file, REVISION=_commit(env, repo),
                              CLD_RT_RESULTS_DIR=str(results), **extra)
        result = subprocess.run(["bash", str(script), "tests/unit"], env=run_env,
                                capture_output=True, text=True)
        assert result.returncode != 0
        assert _event_names(results) == ["start", "done 2"]
        assert (results / "exit").read_text().strip() == "2"
        assert "CLD_RT_DEADLINE" in result.stderr

    def test_env_cannot_override_the_broker_settings(self, tmp_path, repo, env, stubs):
        """Broker settings win over `.env`, and `.env` cannot touch the runner's own
        values either (design 6.2; user decision 18)."""
        secrets = tmp_path / "override.env"
        secrets.write_text("PYTEST_ADDOPTS=-x\nPOETRY_INSTALL_ARGS=--no-root\nTZ=Pacific/Auckland\n"
                           "REVISION=no-such-rev\nPROJECT_SUBDIR=nope\nrt_results_dir=\n")
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets, _commit(env, repo),
                                        PYTEST_ADDOPTS="--tb=long")
        assert result.returncode == 0, result.stderr
        log = (results / "log").read_text()
        assert "(PYTEST_ADDOPTS=--tb=long)" in log
        assert "poetry install --all-extras --all-groups" in log
        assert "pytest" in _event_names(results)
        assert (results / "exit").read_text().strip() == "0"

    def test_empty_pytest_addopts_stays_empty(self, tmp_path, repo, env, stubs, secrets_file):
        """An empty broker value is kept: the default applies only to an unset variable."""
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo),
                                        PYTEST_ADDOPTS="")
        assert result.returncode == 0, result.stderr
        assert "(PYTEST_ADDOPTS=)" in (results / "log").read_text()

    def test_env_may_set_a_variable_the_broker_did_not(self, tmp_path, repo, env, stubs):
        """With no broker TZ, `.env` may set it (user decision 27)."""
        secrets = tmp_path / "tz.env"
        secrets.write_text("TZ=Europe/Prague\n")
        dump = tmp_path / "pytest.env"
        result, _ = _run_runtests(tmp_path, repo, env, [_env_dump_pytest(tmp_path), stubs], secrets,
                                  _commit(env, repo), PYTEST_ENV_DUMP=dump, unset_env=("TZ",))
        assert result.returncode == 0, result.stderr
        assert _env_dump(dump)["TZ"] == "Europe/Prague"

    def test_a_broker_set_value_still_wins_over_env(self, tmp_path, repo, env, stubs):
        """A broker-set TZ overrides the `.env` one (user decisions 18, 27)."""
        secrets = tmp_path / "tz.env"
        secrets.write_text("TZ=Europe/Prague\n")
        dump = tmp_path / "pytest.env"
        result, _ = _run_runtests(tmp_path, repo, env, [_env_dump_pytest(tmp_path), stubs], secrets,
                                  _commit(env, repo), PYTEST_ENV_DUMP=dump, unset_env=("TZ",),
                                  TZ="UTC")
        assert result.returncode == 0, result.stderr
        assert _env_dump(dump)["TZ"] == "UTC"

    def test_env_cannot_change_the_control_values(self, tmp_path, repo, env, stubs):
        secrets = tmp_path / "override.env"
        secrets.write_text("CLD_RT_RESULTS_DIR=/nonexistent\nCLD_RT_LOG_MAX_BYTES=1\nCLD_RT_DEADLINE=1\n")
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets, _commit(env, repo))
        assert result.returncode == 0, result.stderr
        assert "pytest" in _event_names(results)
        assert (results / "log").stat().st_size > 1  # not the .env cap
        assert not Path("/nonexistent").exists()

    def test_sigint_via_the_pid_file_stops_pytest(self, tmp_path, repo, env, stubs, secrets_file):
        script = _runtests_script(tmp_path, repo)
        results = tmp_path / "results"
        results.mkdir()
        pid_file = tmp_path / "rt-timeout.pid"
        marker = tmp_path / "pytest-int"
        run_env = _script_env(env, [stubs], secrets_file, REVISION=_commit(env, repo),
                              CLD_RT_RESULTS_DIR=str(results),
                              CLD_RT_DEADLINE=str(int(time.time()) + 120),
                              STUB_PYTEST_SLEEP=30, STUB_PYTEST_INT=str(marker))
        proc = subprocess.Popen(["bash", str(script)], env=run_env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            _wait_for(lambda: Path(f"{marker}.started").exists(), 20)
            _wait_for(lambda: pid_file.exists() and pid_file.read_text().strip(), 20)
            os.kill(int(pid_file.read_text()), signal.SIGINT)
            assert proc.wait(timeout=20) == 130
        finally:
            proc.kill()
        assert marker.exists()
        assert (results / "exit").read_text().strip() == "130"
        assert _event_names(results)[-1] == "done 130"

    def test_a_leftover_holding_the_log_pipe_does_not_hang_the_run(self, tmp_path, repo, env, stubs,
                                                                  secrets_file):
        """A process that outlives pytest (a server a test started) keeps the log pipe open.
        The outer part kills the body's process group when `timeout` returns, so the run ends
        with the body's code and writes `exit` instead of waiting for the overdue sweep."""
        started = time.monotonic()
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo),
                                        STUB_PYTEST_HOLD_PIPE=30, STUB_PYTEST_RC=5, timeout=20)
        assert time.monotonic() - started < 15
        assert result.returncode == 5
        assert (results / "exit").read_text().strip() == "5"
        assert _event_names(results)[-1] == "done 5"

    def test_log_cap_records_log_limit(self, tmp_path, repo, env, stubs, secrets_file):
        result, results = _run_runtests(tmp_path, repo, env, [stubs], secrets_file, _commit(env, repo),
                                        CLD_RT_LOG_MAX_BYTES=2000, STUB_PYTEST_OUT="x" * 5000)
        assert result.returncode == 0
        assert "log_limit" in _event_names(results)
        assert (results / "log").stat().st_size == 2000

    def test_standalone_output_is_unchanged(self, tmp_path, repo, env, stubs, secrets_file):
        script = _runtests_script(tmp_path, repo)
        run_env = _script_env(env, [stubs], secrets_file, STUB_PYTEST_OUT="hello-from-pytest")
        result = subprocess.run(["bash", str(script), "tests/unit"], env=run_env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert "venv-cache ran" in result.stdout
        assert "hello-from-pytest" in result.stdout
        assert "[runtests] running: pytest" in result.stderr  # markers stay live
        assert not (tmp_path / "results").exists()

    def test_a_failing_install_skips_pytest_in_standalone(
            self, tmp_path, repo, env, stubs, secrets_file):
        """#1: `run_body` is called in an `||` list in standalone mode, which turns set -e off
        inside it; its steps return explicitly, so a failed install does not run pytest."""
        script = _runtests_script(tmp_path, repo)
        run_env = _script_env(env, [stubs], secrets_file, STUB_INSTALL_RC=1)
        result = subprocess.run(["bash", str(script), "tests/unit"], env=run_env,
                                capture_output=True, text=True)
        assert result.returncode == 1
        assert "venv-cache ran" in result.stdout
        assert "pytest args:" not in result.stdout
        assert "[runtests] running: pytest" not in result.stderr


@pytest.mark.skipif(shutil.which("jj") is None, reason="needs jj")
class TestGraphqlserverSecrets:
    """The server image applies the runner's `.env` rule (design 6.2, 8.1; user decision 27).
    The whole entrypoint runs: the workspace step, the install (stubbed) and the server command,
    which dumps its environment."""

    def test_env_may_set_a_variable_the_broker_did_not(self, tmp_path, repo, env, stubs):
        secrets = tmp_path / "server.env"
        secrets.write_text("TZ=Europe/Prague\n")
        dump = tmp_path / "server-env"
        result = _run_graphqlserver(tmp_path, repo, env, [stubs], secrets, "@-",
                                    unset_env=("TZ",), GQL_COMMAND=f"env > {dump}")
        assert result.returncode == 0, result.stderr
        assert _env_dump(dump)["TZ"] == "Europe/Prague"

    def test_broker_values_win_and_an_empty_install_args_stays_empty(self, tmp_path, repo, env, stubs):
        """Broker-set values win over `.env`, and `POETRY_INSTALL_ARGS` defaults only when
        unset, so an empty broker value stays empty."""
        secrets = tmp_path / "server.env"
        secrets.write_text("POETRY_INSTALL_ARGS=--no-root\nTZ=Europe/Prague\n"
                           "REVISION=no-such-rev\nPROJECT_SUBDIR=nope\nGQL_PORT=1\n")
        dump = tmp_path / "server-env"
        result = _run_graphqlserver(tmp_path, repo, env, [stubs], secrets, "@-",
                                    unset_env=("TZ",), POETRY_INSTALL_ARGS="", TZ="UTC",
                                    GQL_PORT="9999", GQL_COMMAND=f"env > {dump}")
        assert result.returncode == 0, result.stderr
        server_env = _env_dump(dump)
        assert server_env["POETRY_INSTALL_ARGS"] == ""
        assert server_env["TZ"] == "UTC"
        assert server_env["GQL_PORT"] == server_env["PORT"] == "9999"
