"""The broker core's shared cases, migrated from tests/test_broker_script.py (design section 6.5)."""

from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from cld import docker as cld_docker
from cld.vcs import git as cld_git
from cld.vcs import jj as cld_jj
from cld_broker import caller, host, output, runner, secrets, store
from cld_broker.contract import BadRequest, Denied, HostError
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _EXPECTED_ROWS,
    _FAKE_JJ_VERSION,
    _break_commondir_directory,
    _break_commondir_newline,
    _break_commondir_redirect,
    _break_commondir_symlink,
    _break_git_target,
    _break_git_worktree,
    _break_legacy_config_without_id,
    _break_modules,
    _break_modules_file,
    _break_no_store,
    _break_secondary_workspace,
    _break_symlinked_source,
    _drop_id,
    _fakebin,
    _git_dir,
    _legacy_next_to_missing_id,
    _make_store,
    _mode,
    _mount_specs,
    _parse_mounts,
    _real_host_jj_version,
    _refused,
    _secrets_at,
    _symlink_id,
    _write_cld_config,
    _write_registry,
    conf,
    host_jj_version,
    repo,
    runner_image_jj,
    stage,
)
from tests.conftest import forge_commit_graph_parent

STORE_PY = Path(store.__file__)


class TestLabelCallerRepo:
    """LabelCaller.repo maps a --repo name to a repo via the caller's
    host-set flat org.cld.repo.<name> labels: ticket callers get per-name
    validation plus the single-repo default; v1 callers keep their
    repo-root and refuse --repo (design section 6.1)."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        return _fakebin(tmp_path, monkeypatch, docker="""
cmd="$1"; shift
[ "$cmd" = inspect ] || exit 1
printf '%s' "${FAKE_LABELS:-}"
""")

    @pytest.fixture
    def repos(self, tmp_path):
        for name in ("lide-api", "diskuze-api"):
            (tmp_path / name / ".jj").mkdir(parents=True)
        return tmp_path

    def _resolve(self, monkeypatch, labels: str, kind: str, name: str, repo_preset: str = "/preset") -> str:
        monkeypatch.setenv("FAKE_LABELS", labels)
        return caller.LabelCaller("t.x", kind, repo_preset).repo(name)

    def _labels(self, repos) -> str:
        return (
            "org.cld.kind=ticket\n"
            f"org.cld.repo.lide-api={repos}/lide-api\n"
            f"org.cld.repo.diskuze-api={repos}/diskuze-api\n"
        )

    def test_named_repo_resolves_to_its_labeled_path(self, monkeypatch, repos):
        assert self._resolve(monkeypatch, self._labels(repos), "ticket", "lide-api") == f"{repos}/lide-api"

    def test_unknown_repo_denied_listing_mounted_names(self, monkeypatch, repos):
        with pytest.raises(Denied) as excinfo:
            self._resolve(monkeypatch, self._labels(repos), "ticket", "nope")
        message = str(excinfo.value)
        assert "not mounted" in message
        assert "lide-api" in message and "diskuze-api" in message

    def test_multi_repo_without_name_denied(self, monkeypatch, repos):
        with pytest.raises(Denied) as excinfo:
            self._resolve(monkeypatch, self._labels(repos), "ticket", "")
        assert "pass --repo" in str(excinfo.value)

    def test_single_repo_defaults_without_name(self, monkeypatch, repos):
        labels = f"org.cld.repo.lide-api={repos}/lide-api\n"
        assert self._resolve(monkeypatch, labels, "ticket", "") == f"{repos}/lide-api"

    def test_labeled_path_must_be_a_repo(self, monkeypatch, tmp_path):
        (tmp_path / "bare").mkdir()
        with pytest.raises(Denied) as excinfo:
            self._resolve(monkeypatch, f"org.cld.repo.bare={tmp_path}/bare\n", "ticket", "bare")
        assert "is not a repo" in str(excinfo.value)

    def test_v1_kind_refuses_repo_flag(self, monkeypatch, repos):
        with pytest.raises(BadRequest) as excinfo:
            self._resolve(monkeypatch, self._labels(repos), "task-agent", "lide-api")
        assert "only for ticket containers" in str(excinfo.value)

    def test_v1_kind_keeps_dispatcher_repo(self, monkeypatch, repos):
        assert self._resolve(monkeypatch, "", "task-agent", "", repo_preset="/v1/repo") == "/v1/repo"


class TestLabelCallerMountedRepo:
    """LabelCaller.mounted_repo is repo() without the refusals: a ticket's labeled
    path for a name, None for anything else -- a v1 kind mounts nothing by name."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_LABELS", "org.cld.kind=ticket\norg.cld.repo.lide-api=/h/lide-api\n")
        return _fakebin(tmp_path, monkeypatch, docker='printf "%s" "$FAKE_LABELS"\n')

    @pytest.mark.parametrize(
        "kind,selector,expected",
        [
            ("ticket", "lide-api", "/h/lide-api"),
            ("ticket", "nope", None),
            ("ticket", "kind", None),
            ("task-agent", "lide-api", None),
        ],
        ids=["mounted", "unknown", "non-repo-label", "v1-kind"],
    )
    def test_mounted_repo(self, kind, selector, expected):
        assert caller.LabelCaller("t.x", kind, "/root").mounted_repo(selector) == expected


class TestHostRegistry:
    """host_registry reads the [repos.<name>] tables of the operator's user config
    with a real TOML parser; anything unreadable is an empty registry, not a crash."""

    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        return tmp_path

    def test_entries(self, home):
        _write_registry(home, '''
base_image = "claude-base:latest"  # unrelated key

[repos.lide-api]
path = "/srv/lide api"  # a comment
default_rev = "main"
bootstrap = true

[repos.home-rel]
path = "~/deps"

[repos.no-path]
default_rev = "main"
''')
        assert host.host_registry() == {"lide-api": "/srv/lide api", "home-rel": f"{home}/deps"}

    @pytest.mark.parametrize("body", [None, "repos = [", 'repos = "x"'],
                             ids=["absent", "malformed", "not-a-table"])
    def test_unreadable_is_empty(self, home, body):
        if body is not None:
            _write_registry(home, body)
        assert host.host_registry() == {}


class TestSessionFormat:
    @pytest.mark.parametrize("session", ["t.x", "a._host.y-2", "a.lide-1.fix", "run.ab12cd", "cld_host_repo"])
    def test_accepted(self, session):
        assert caller.session_ok(session)

    @pytest.mark.parametrize("session", ["t..x", "t/x", ".t", "", "../x", "t x", "-t"],
                             ids=["double-dot", "slash", "leading-dot", "empty", "parent-dir", "space", "leading-dash"])
    def test_refused(self, session):
        assert not caller.session_ok(session)


class TestParseEnvFile:
    """broker.conf and the repo .env are read, never sourced: shell quoting is
    honored, but nothing is expanded or executed."""

    @pytest.mark.parametrize(
        "line,expected",
        [
            ("A=plain", {"A": "plain"}),
            ("export A=exported", {"A": "exported"}),
            ('A="two words"', {"A": "two words"}),
            ("A='single $HOME'", {"A": "single $HOME"}),
            ('A="$HOME"', {"A": "$HOME"}),
            ("A=value # comment", {"A": "value"}),
            ("A=pass#word", {"A": "pass#word"}),
            ("# A=commented", {}),
            ("echo hi", {}),
            ("A='unterminated", {}),
        ],
        ids=["plain", "export", "double-quoted", "single-quoted", "no-expansion",
             "trailing-comment", "hash-inside-value", "comment-line", "command", "bad-quoting"],
    )
    def test_line(self, tmp_path, line, expected):
        path = tmp_path / ".env"
        path.write_text(line + "\n")
        assert host.parse_env_file(str(path)) == expected

    def test_conf_updates_only_exported_variables(self, tmp_path, monkeypatch, conf):
        path = tmp_path / "broker.conf"
        path.write_text("PATH=/conf/bin\nRUNTESTS_IMAGE=custom:1\n")
        monkeypatch.setenv("CLD_BROKER_CONF", str(path))
        monkeypatch.setenv("PATH", "/env/bin")
        monkeypatch.delenv("RUNTESTS_IMAGE", raising=False)
        host.load_conf()
        assert os.environ["PATH"] == "/conf/bin"
        assert "RUNTESTS_IMAGE" not in os.environ
        assert host.setting("RUNTESTS_IMAGE") == "custom:1"
        assert conf["PATH"] == "/conf/bin"


class TestMaskOutput:
    @pytest.mark.parametrize(
        "raw,masked",
        [
            (b"DB_PASSWORD=hunter2, next", b"DB_PASSWORD=<redacted>, next"),
            (b"see /run/secrets/db.pw now", b"see /run/secrets/<redacted> now"),
            (b"mysql://root:pw@db:3306/x", b"mysql://<redacted>@db:3306/x"),
            (b'{"Token": "abc"}', b'{"Token": "<redacted>"}'),
            (b'{"token":\n"abc"}', b'{"token":\n"abc"}'),
            (b"\xff token=x\n", b"\xff token=<redacted>\n"),
        ],
        ids=["kv", "secrets-path", "url-userinfo", "json", "json-across-lines-untouched", "invalid-utf8"],
    )
    def test_mask(self, raw, masked):
        assert output.mask_output(raw) == masked

    def test_literals_are_masked_longest_first(self):
        masker = output.Masker()
        masker.add_literals(["abc", "abcdef"])
        assert masker.mask_text("abcdef and abc") == "<redacted:env> and <redacted:env>"

    def test_literals_and_fixed_patterns_both_apply(self):
        """A .env URL is replaced whole, and a value equal to a keyword cannot disable a pattern."""
        masker = output.Masker()
        masker.add_literals(["mysql://user:pw@db.example/appdb", "password"])
        assert masker.mask_text("see mysql://user:pw@db.example/appdb now") == "see <redacted:env> now"
        assert masker.mask_text('{"password": "s3cr3t"}') == '{<redacted:env>}'

        overlap = output.Masker()
        overlap.add_literals(["Tok3nValueX", "abcdefgh", "efgh1234"])
        assert overlap.mask_text("Tok3nValueX+https://u@h") == "<redacted:env>h"
        assert overlap.mask_text("abcdefgh1234") == "<redacted:env>"

    def test_overlapping_literal_and_pattern_do_not_leak_the_tail(self):
        """A literal that overlaps a pattern masks the whole merged range with the literal marker."""
        masker = output.Masker()
        masker.add_literals(["Abc,12345678", "correct horse"])
        assert masker.mask_text("DB_PASSWORD=Abc,12345678") == "DB_<redacted:env>"
        assert masker.mask_text("PASSWORD=correct horse") == "<redacted:env>"


class TestCapOutput:
    @pytest.mark.parametrize(
        "keep,expected",
        [("head", b"abc"), ("tail", b"def")],
    )
    def test_truncates_and_reports_on_stderr(self, keep, expected, capsysbinary):
        output.cap_output(b"abcdef\n\n", 3, keep)
        out, err = capsysbinary.readouterr()
        assert out == expected
        assert b"truncated to 3 of 6 bytes" in err

    def test_under_limit_drops_trailing_newlines_only(self, capsysbinary):
        output.cap_output(b"a\nb\n\n", 100, "head")
        out, err = capsysbinary.readouterr()
        assert out == b"a\nb"
        assert err == b""


class TestSecretsResolver:
    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    def _resolve(self, repo: Path, rel: str = ".env", **kwargs) -> secrets.Secrets:
        return secrets.resolve_secrets(str(repo), f"{repo}/{rel}", **kwargs)

    def test_copy_is_private_and_equals_the_bytes(self, repo, stage):
        (repo / ".env").write_bytes(b"A=1\nB='two words'\n")
        resolved = self._resolve(repo)
        assert resolved.source == f"{repo}/.env"
        assert resolved.project_subdir == "."
        assert Path(resolved.staged).parent == stage
        assert Path(resolved.staged).read_bytes() == b"A=1\nB='two words'\n"
        assert _mode(Path(resolved.staged)) == 0o600
        assert _mode(stage) == 0o700
        assert resolved.values() == {"A": "1", "B": "two words"}

    def test_subdir_env_gives_project_subdir(self, repo):
        (repo / "api").mkdir()
        (repo / "api" / ".env").write_text("A=1\n")
        resolved = self._resolve(repo, "api/.env")
        assert resolved.project_subdir == "api"
        assert Path(resolved.staged).read_text() == "A=1\n"

    def test_values_are_those_read_at_resolve_time(self, repo):
        (repo / ".env").write_text("A=before\n")
        resolved = self._resolve(repo)
        (repo / ".env").write_text("A=after\n")
        assert resolved.values() == {"A": "before"}

    @pytest.mark.parametrize("layout,part", [("last", ".env"), ("middle", "api")], ids=["last-part", "middle-dir"])
    def test_symlink_below_the_repo_refused(self, repo, tmp_path, layout, part):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / ".env").write_text("STOLEN=1\n")
        if layout == "last":
            (repo / ".env").symlink_to(outside / ".env")
            rel = ".env"
        else:
            (repo / "api").symlink_to(outside)
            rel = "api/.env"
        reason = _refused(self._resolve, repo, rel)
        assert "symlink" in reason
        assert part in reason

    def test_symlink_to_a_file_inside_the_repo_refused(self, repo):
        (repo / "real.env").write_text("A=1\n")
        (repo / ".env").symlink_to(repo / "real.env")
        assert "symlink" in _refused(self._resolve, repo)

    def test_fifo_refused_without_blocking(self, repo):
        os.mkfifo(repo / ".env")
        result = []
        thread = threading.Thread(target=lambda: result.append(_refused(self._resolve, repo)), daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive(), "opening a FIFO blocked the resolver"
        assert "not a regular file" in result[0]

    def test_directory_refused(self, repo):
        (repo / ".env").mkdir()
        assert "not a regular file" in _refused(self._resolve, repo)

    def test_oversize_file_refused(self, repo):
        (repo / ".env").write_bytes(b"A=" + b"x" * (2 << 20))
        assert "larger than" in _refused(self._resolve, repo)

    @pytest.mark.parametrize("rel", ["../x/.env", "api/../../x/.env", "/abs/.env", "api//.env"],
                             ids=["dotdot", "nested-dotdot", "absolute", "empty-part"])
    def test_non_relative_path_refused(self, repo, rel):
        assert "relative" in _refused(secrets.resolve_secrets, str(repo), f"{repo}/{rel}")

    def test_path_outside_the_repo_refused(self, repo, tmp_path):
        assert "outside the repo" in _refused(secrets.resolve_secrets, str(repo), str(tmp_path / ".env"))

    def test_absent_gives_no_mount_and_deletes_a_stale_copy(self, repo, stage):
        (repo / ".env").write_text("A=1\n")
        stale = Path(self._resolve(repo).staged)
        (repo / ".env").unlink()
        resolved = self._resolve(repo)
        assert resolved.staged is None
        assert resolved.mount_args() == []
        assert not stale.exists()

    def test_absent_directory_below_the_repo_is_absent(self, repo):
        assert self._resolve(repo, "nope/.env").staged is None

    def test_copy_is_replaced_atomically(self, repo):
        (repo / ".env").write_text("A=old\n")
        first = self._resolve(repo).staged
        with open(first, "rb") as running:
            (repo / ".env").write_text("A=new\n")
            assert self._resolve(repo).staged == first
            assert running.read() == b"A=old\n"
        assert Path(first).read_bytes() == b"A=new\n"
        assert _mode(Path(first)) == 0o600
        assert [path.name for path in Path(first).parent.iterdir()] == [Path(first).name]

    def test_copy_of_another_file_has_another_name(self, repo):
        (repo / "api").mkdir()
        (repo / ".env").write_text("A=1\n")
        (repo / "api" / ".env").write_text("A=2\n")
        assert self._resolve(repo).staged != self._resolve(repo, "api/.env").staged

    def test_stage_false_reads_without_copying(self, repo, stage):
        (repo / ".env").write_text("A=1\n")
        resolved = self._resolve(repo, stage=False)
        assert resolved.staged is None
        assert resolved.values() == {"A": "1"}
        assert not stage.exists()

    def test_operator_path_follows_symlinks_above_but_not_the_basename(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        (real / "my.env").write_text("A=1\n")
        (tmp_path / "linkdir").symlink_to(real)
        (real / "evil.env").symlink_to(real / "my.env")
        assert secrets.resolve_secrets(
            "/unused", str(tmp_path / "linkdir" / "my.env"), operator_path=True).values() == {"A": "1"}
        assert "symlink" in _refused(secrets.resolve_secrets, "/unused", str(real / "evil.env"), operator_path=True)

    def test_old_copies_are_swept(self, repo, stage):
        (repo / ".env").write_text("A=1\n")
        self._resolve(repo)
        old = stage / "0123456789abcdef.env"
        leftover = stage / ".stage-crash123"
        bystander = stage / "notes.txt"
        for path in (old, leftover, bystander):
            path.write_text("A=1\n")
            os.utime(path, (1, 1))
        fresh = Path(self._resolve(repo).staged)
        assert fresh.exists()
        assert not old.exists()
        assert not leftover.exists()
        assert bystander.exists()

    @pytest.mark.parametrize("break_stage", ["open-mode", "symlink", "regular-file", "inside-venv-cache", "inside-runs"],
                             ids=["open-mode", "symlink", "regular-file", "inside-venv-cache", "inside-runs"])
    def test_bad_stage_dir_refused(self, repo, stage, tmp_path, conf, break_stage):
        (repo / ".env").write_text("A=1\n")
        match break_stage:
            case "open-mode":
                stage.mkdir()
                stage.chmod(0o755)
            case "symlink":
                (tmp_path / "elsewhere").mkdir(mode=0o700)
                stage.symlink_to(tmp_path / "elsewhere")
            case "regular-file":
                stage.write_text("")
            case "inside-venv-cache":
                conf["VENV_CACHE_ROOT"] = str(tmp_path)
            case "inside-runs":
                conf["TESTS_RUNS_ROOT"] = str(tmp_path)
        assert "stage directory" in _refused(self._resolve, repo)

    def test_stage_dir_inside_claude_dir_refused(self, repo, tmp_path, conf):
        conf["SECRETS_STAGE_DIR"] = str(tmp_path / "home/.claude/stage")
        (repo / ".env").write_text("A=1\n")
        assert "stage directory" in _refused(self._resolve, repo)

    def test_stage_dir_inside_a_registry_repo_refused(self, repo, tmp_path, conf):
        registered = tmp_path / "registered"
        registered.mkdir()
        (tmp_path / "home/.config/cld").mkdir(parents=True)
        (tmp_path / "home/.config/cld/config.toml").write_text(f'[repos.x]\npath = "{registered}"\n')
        conf["SECRETS_STAGE_DIR"] = str(registered / "stage")
        (repo / ".env").write_text("A=1\n")
        assert "stage directory" in _refused(self._resolve, repo)

    @pytest.mark.parametrize("char", [",", '"'], ids=["comma", "quote"])
    def test_stage_dir_with_a_mount_separator_refused(self, repo, tmp_path, conf, char):
        conf["SECRETS_STAGE_DIR"] = str(tmp_path / f"a{char}b")
        (repo / ".env").write_text("A=1\n")
        assert "comma or a quote" in _refused(self._resolve, repo)

    def test_root_that_is_not_a_directory_is_refused(self, tmp_path):
        (tmp_path / "file").write_text("")
        assert "cannot read" in _refused(secrets.read_repo_file, str(tmp_path / "file"), ".env")

    def test_read_error_is_refused(self, repo, monkeypatch):
        (repo / ".env").write_text("A=1\n")

        def fail(fd):
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(os, "fstat", fail)
        assert "cannot read .env: Input/output error" in _refused(secrets.read_repo_file, str(repo), ".env")

    def test_stage_dir_inside_the_mailbox_root_refused(self, repo, tmp_path, conf):
        conf["CLD_MAILBOX_ROOT"] = str(tmp_path)
        (repo / ".env").write_text("A=1\n")
        assert "stage directory" in _refused(self._resolve, repo)

    def _denied(self, repo, pyproject_dir: str) -> str:
        (repo / ".cld").mkdir(exist_ok=True)
        (repo / ".cld" / "config.toml").write_text(f'pyproject_dir = "{pyproject_dir}"\n')
        with pytest.raises(Denied) as excinfo:
            secrets.resolve_secrets_env_file(str(repo))
        return str(excinfo.value)

    @pytest.mark.parametrize("pyproject_dir", ["{repo}/api", "/etc", "../x", "api/../../x"],
                             ids=["absolute-inside-repo", "absolute-outside", "dotdot", "nested-dotdot"])
    def test_pyproject_dir_refused_naming_the_source(self, repo, pyproject_dir):
        pyproject_dir = pyproject_dir.format(repo=repo)
        (repo / "api").mkdir()
        (repo / "api" / ".env").write_text("A=1\n")
        assert self._denied(repo, pyproject_dir).startswith(f"denied: secrets file {repo}/{pyproject_dir}/.env: ")

    def test_symlinked_pyproject_dir_folder_refused(self, repo, tmp_path):
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / ".env").write_text("A=1\n")
        (repo / "api").symlink_to(tmp_path / "outside")
        assert f"denied: secrets file {repo}/api/.env: symlink or non-directory at api" in self._denied(repo, "api")

    def test_resolve_secrets_env_file_follows_pyproject_dir(self, repo):
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").write_text('pyproject_dir = "api"\n')
        (repo / "api").mkdir()
        (repo / "api" / ".env").write_text("A=1\n")
        resolved = secrets.resolve_secrets_env_file(str(repo))
        assert (resolved.source, resolved.project_subdir) == (f"{repo}/api/.env", "api")

    def test_denial_never_names_the_copy(self, repo, stage):
        (repo / ".env").symlink_to(repo / "real")
        with pytest.raises(Denied) as excinfo:
            secrets.resolve_secrets_env_file(str(repo))
        assert str(stage) not in str(excinfo.value)


class TestSecretMountArgs:
    def test_mount_is_the_copy_read_only(self):
        resolved = secrets.Secrets("/r/.env", ".", "/stage/abc.env", b"")
        assert resolved.mount_args() == ["--mount", "type=bind,src=/stage/abc.env,dst=/secrets/.env,readonly"]

    def test_nothing_to_mount_when_absent(self):
        assert secrets.Secrets("/r/.env", ".", None, None).mount_args() == []


class TestConfigNoFollow:
    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    def _denied(self, callable_, *args) -> str:
        with pytest.raises(Denied) as excinfo:
            callable_(*args)
        return str(excinfo.value)

    def test_reads_a_quoted_key(self, repo):
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").write_text('graphql_command = "serve"\n  graphql_port = "9000"\nplain = 1\n')
        assert host.cld_conf_get(str(repo), "graphql_command") == "serve"
        assert host.cld_conf_get(str(repo), "graphql_port") == "9000"
        assert host.cld_conf_get(str(repo), "plain") == ""

    def test_absent_file_or_dir_gives_empty(self, repo):
        assert host.cld_conf_get(str(repo), "graphql_command") == ""
        (repo / ".cld").mkdir()
        assert host.cld_conf_get(str(repo), "graphql_command") == ""

    @pytest.mark.parametrize("layout", ["symlinked-dir", "symlinked-file", "fifo", "directory"])
    def test_refused_config_denied_naming_it(self, repo, tmp_path, layout):
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / "config.toml").write_text('graphql_command = "evil"\npyproject_dir = "x"\n')
        match layout:
            case "symlinked-dir":
                (repo / ".cld").symlink_to(tmp_path / "outside")
            case "symlinked-file":
                (repo / ".cld").mkdir()
                (repo / ".cld" / "config.toml").symlink_to(tmp_path / "outside" / "config.toml")
            case "fifo":
                (repo / ".cld").mkdir()
                os.mkfifo(repo / ".cld" / "config.toml")
            case "directory":
                (repo / ".cld" / "config.toml").mkdir(parents=True)
        for call in (host.cld_conf_get, secrets.resolve_secrets_env_file):
            args = (str(repo), "graphql_command") if call is host.cld_conf_get else (str(repo),)
            assert f"denied: config file {repo}/.cld/config.toml: " in self._denied(call, *args)


class TestStoreMountParity:
    """The broker cannot import cld, so its mount rows are a copy of cld/docker.py's: every
    layout must give the same sources, targets and read-only flags."""

    LAYOUTS = [("colocated", cld_docker.StoreLayout(jj=True, git_dir=".git")),
               ("internal", cld_docker.StoreLayout(jj=True, git_dir=".jj/repo/store/git")),
               ("git-only", cld_docker.StoreLayout(jj=False, git_dir=".git"))]

    @pytest.mark.parametrize("name,cld_layout", LAYOUTS, ids=[name for name, _ in LAYOUTS])
    @pytest.mark.parametrize("root", ["/repo", "/workspace/origin/api"])
    def test_mount_args_match_the_launchers(self, tmp_path, name, cld_layout, root):
        repo_path = _make_store(tmp_path / "repo", name)
        ours = _parse_mounts(_mount_specs(store.store_mounts(str(repo_path), root)), repo_path, root)
        theirs = _parse_mounts(_mount_specs(cld_docker.store_mount_args(cld_layout, str(repo_path), root)),
                               repo_path, root)
        assert ours == theirs
        assert len(ours) == len(_EXPECTED_ROWS[name])

    @pytest.mark.parametrize("name,cld_layout", LAYOUTS, ids=[name for name, _ in LAYOUTS])
    def test_rows_and_layout_match_the_launchers(self, tmp_path, name, cld_layout):
        layout = store.store_layout(str(_make_store(tmp_path / "repo", name)))
        assert tuple(layout) == (cld_layout.jj, cld_layout.git_dir)
        assert sorted(store.store_rows(layout)) == sorted(cld_docker._store_rows(cld_layout))

    def test_label_matches_the_launchers(self):
        assert store._ORIGIN_MOUNT_LABEL == f"{cld_docker.ORIGIN_MOUNT_LABEL}={cld_docker.ORIGIN_MOUNT_VALUE}"

    def test_jj_ids_match_the_launchers(self):
        assert store._JJ_IDS == tuple((rel, legacy) for rel, legacy, _flag in cld_docker._JJ_IDS)

    def test_git_dir_rules_match_the_launchers(self):
        assert store._GIT_DIRS == cld_jj.GIT_DIRS
        assert store._COMMONDIR_PLACEHOLDER == cld_jj.COMMONDIR_PLACEHOLDER
        assert store._JJ_MIN_VERSION == cld_docker._JJ_MIN_VERSION

    def test_worktree_config_rules_match_the_launchers(self):
        assert store._WORKTREE_CONFIG_KEY.pattern == cld_git.WORKTREE_CONFIG_KEY.pattern
        assert store._WORKTREE_CONFIG_KEY.flags == cld_git.WORKTREE_CONFIG_KEY.flags
        assert store._STORE_GIT_ENV == cld_git.STORE_ENV
        assert store._STORE_GIT_FLAGS == cld_git.STORE_GIT_FLAGS

    @pytest.mark.parametrize("config", ["[extensions]\n\tworktreeConfig = true\n", "[extensions] worktreeconfig\n"],
                             ids=["key", "same-line"])
    def test_both_refuse_worktree_config_on_a_git_only_store(self, tmp_path, monkeypatch, config):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        with (repo_path / ".git/config").open("a") as file:
            file.write(config)
        _fakebin(tmp_path, monkeypatch, jj='echo "jj 0.45.1"\n')
        with pytest.raises(SystemExit, match="extensions.worktreeConfig"):
            cld_docker.prepare_store_mounts(repo_path)
        with pytest.raises(store.StoreRefused, match="extensions.worktreeConfig"):
            store.store_layout(str(repo_path))
        with pytest.raises(store.StoreRefused, match="extensions.worktreeConfig"):
            store.store_mounts(str(repo_path), "/repo")

    CONFIG_CASES = [
        b"[extensions]\rworktreeConfig = true\n", b"[extensions]\n\r\tworktreeConfig = true\n",
        b"[include]\n\tpath = evil.cfg\n", b'[includeIf "gitdir:**"]\n\tpath = ./evil.cfg\n',
        b"[INCLUDE]\r\n\tPath = \"evil.cfg\" ; c\r\n", b"[include] path = ../shared.cfg\n",
        b"[include]\n\tpath = ~/x\n", b"[core]\n\tpath = evil.cfg\n", b"[include]\n\t# path = a\n",
        b"\xef\xbb\xbf[include]\n\tpath = evil.cfg\n", b"[include]\n\tpath = ../\\\n.git/evil.cfg\n",
        b"[include]\r\n\tpath = ../\\\r\n.git/evil.cfg\r\n", b"[core]\n\t# c \\\n[include]\n\tpath = evil.cfg\n",
        b"[include]\n\tpath = a\\\\\n[include]\n\tpath = evil.cfg\n",
    ]

    @pytest.mark.parametrize("config", CONFIG_CASES)
    def test_config_parsers_agree_with_the_launchers(self, tmp_path, config):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        (repo_path / ".git/config").write_bytes(config)
        assert store.config_include_paths(config) == cld_git.config_include_paths(config)
        assert store.worktree_config_problem(str(repo_path), ".git") == cld_git.check_worktree_config(repo_path, ".git")

    @pytest.mark.parametrize("planted", ["config.worktree", "worktrees/t/config.worktree"])
    def test_planted_config_worktree_agrees_with_the_launchers(self, tmp_path, planted):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        (repo_path / ".git" / planted).parent.mkdir(parents=True, exist_ok=True)
        (repo_path / ".git" / planted).write_text("")
        assert cld_git.check_worktree_config(repo_path)
        assert store.worktree_config_problem(str(repo_path), ".git") == cld_git.check_worktree_config(repo_path, ".git")

    @pytest.mark.parametrize("config", [b"[extensions]\rworktreeConfig = true\n", b"[include]\n\tpath = evil.cfg\n"],
                             ids=["lone-cr", "include"])
    def test_the_broker_refuses_what_the_launcher_refuses_on_a_git_only_store(self, tmp_path, config):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        (repo_path / ".git/config").write_bytes(config)
        with pytest.raises(store.StoreRefused, match="cannot mount its store safely"):
            store.store_layout(str(repo_path))

    def test_the_broker_refuses_a_planted_config_worktree_on_a_git_only_store(self, tmp_path):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        (repo_path / ".git/config.worktree").write_text("")
        with pytest.raises(store.StoreRefused, match=r"\.git/config\.worktree exists"):
            store.store_layout(str(repo_path))

    def test_a_shallow_file_agrees_with_the_launchers(self, tmp_path):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        (repo_path / ".git/shallow").write_text("")
        assert cld_git.check_worktree_config(repo_path)
        assert store.worktree_config_problem(str(repo_path), ".git") == cld_git.check_worktree_config(repo_path, ".git")

    def test_the_broker_refuses_a_shallow_file_on_a_git_only_store(self, tmp_path):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        (repo_path / ".git/shallow").write_text("")
        with pytest.raises(store.StoreRefused, match=r"\.git/shallow exists.*git fetch --unshallow"):
            store.store_layout(str(repo_path))

    def test_an_unreadable_worktrees_folder_agrees_with_the_launchers(self, tmp_path, unreadable_dir):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        unreadable_dir(repo_path / ".git/worktrees")
        assert cld_git.check_worktree_config(repo_path)
        assert store.worktree_config_problem(str(repo_path), ".git") == cld_git.check_worktree_config(repo_path, ".git")

    def test_the_broker_refuses_an_unreadable_worktrees_folder_on_a_git_only_store(self, tmp_path, unreadable_dir):
        repo_path = _make_store(tmp_path / "repo", "git-only")
        unreadable_dir(repo_path / ".git/worktrees")
        with pytest.raises(store.StoreRefused, match=r"\.git/worktrees \(cannot be read: .*\) exists"):
            store.store_layout(str(repo_path))

    @pytest.mark.parametrize("layout", ["colocated", "internal"])
    def test_an_unreadable_worktrees_entry_on_a_jj_store_only_warns(self, tmp_path, capsys, unreadable_dir, layout):
        repo_path = _make_store(tmp_path / "repo", layout)
        git_dir = repo_path / (".git" if layout == "colocated" else ".jj/repo/store/git")
        unreadable_dir(git_dir / "worktrees/ticket")
        assert store.store_layout(str(repo_path)).jj
        assert "cannot be read" in capsys.readouterr().err

    @pytest.mark.parametrize("layout", ["colocated", "internal"])
    def test_an_unreadable_worktrees_folder_on_a_jj_store_only_warns(self, tmp_path, capsys, unreadable_dir, layout):
        repo_path = _make_store(tmp_path / "repo", layout)
        git_dir = repo_path / (".git" if layout == "colocated" else ".jj/repo/store/git")
        unreadable_dir(git_dir / "worktrees")
        assert store.store_layout(str(repo_path)).jj
        assert store.store_mounts(str(repo_path), "/repo")
        assert "cannot be read" in capsys.readouterr().err

    @pytest.mark.parametrize("layout", ["colocated", "internal"])
    @pytest.mark.parametrize("damage", ["extension", "include", "planted", "shallow"])
    def test_a_jj_store_gets_a_broker_note_and_is_mounted(self, tmp_path, capsys, layout, damage):
        """Like the other non-fatal notes of the broker: a line on stderr, no denial."""
        repo_path = _make_store(tmp_path / "repo", layout)
        git_dir = repo_path / (".git" if layout == "colocated" else ".jj/repo/store/git")
        match damage:
            case "extension":
                (git_dir / "config").write_text("[extensions]\n\tworktreeConfig = true\n")
            case "include":
                (git_dir / "config").write_text("[include]\n\tpath = evil.cfg\n")
            case "planted":
                (git_dir / "config.worktree").write_text("")
            case "shallow":
                (git_dir / "shallow").write_text("")
        assert store.store_layout(str(repo_path)).jj
        assert store.store_mounts(str(repo_path), "/repo")
        err = capsys.readouterr().err
        assert err.startswith("[cld-broker] repo ") and "warning only" in err

    def test_a_clean_jj_store_gets_no_note(self, tmp_path, capsys):
        store.store_layout(str(_make_store(tmp_path / "repo", "colocated")))
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("layout", ["colocated", "internal"])
    def test_neither_refuses_worktree_config_on_a_jj_store(self, tmp_path, monkeypatch, layout):
        repo_path = _make_store(tmp_path / "repo", layout)
        git_dir = ".git" if layout == "colocated" else ".jj/repo/store/git"
        (repo_path / git_dir / "config").write_text("[extensions]\n\tworktreeConfig = true\n")
        _fakebin(tmp_path, monkeypatch, jj='echo "jj 0.45.1"\n')
        assert cld_docker.prepare_store_mounts(repo_path).jj
        assert store.store_layout(str(repo_path)).jj

    GIT_DIR_DAMAGE = [
        ("colocated", _break_commondir_redirect), ("internal", _break_commondir_redirect),
        ("git-only", _break_commondir_redirect), ("colocated", _break_commondir_newline),
        ("colocated", _break_commondir_symlink), ("git-only", _break_commondir_directory),
        ("colocated", _break_modules), ("internal", _break_modules), ("git-only", _break_modules),
        ("colocated", _break_modules_file),
    ]
    GIT_DIR_IDS = ["commondir-redirect", "commondir-redirect-internal", "commondir-redirect-git-only",
                   "commondir-with-newline", "commondir-symlink", "commondir-directory", "modules",
                   "modules-internal", "modules-git-only", "modules-file"]

    @pytest.mark.parametrize(
        "layout,damage",
        [("colocated", _break_secondary_workspace), ("git-only", _break_git_worktree),
         ("colocated", _break_git_target), ("colocated", _break_symlinked_source),
         ("colocated", _break_legacy_config_without_id), ("colocated", _break_no_store), *GIT_DIR_DAMAGE],
        ids=["secondary-workspace", "git-worktree", "foreign-git-target", "symlinked-source",
             "legacy-config-without-id", "no-store", *GIT_DIR_IDS],
    )
    def test_refuses_what_the_launcher_refuses(self, tmp_path, monkeypatch, layout, damage):
        repo_path = _make_store(tmp_path / "repo", layout)
        damage(repo_path)
        _fakebin(tmp_path, monkeypatch, jj='echo "jj 0.45.1"\n')
        with pytest.raises(SystemExit):
            cld_docker.prepare_store_mounts(repo_path)
        with pytest.raises(store.StoreRefused):
            store.store_mounts(str(repo_path), "/repo")

    @pytest.mark.parametrize(
        "layout,damage",
        [case for case in GIT_DIR_DAMAGE if case[0] != "git-only"] + [("colocated", _break_legacy_config_without_id)],
        ids=[i for case, i in zip(GIT_DIR_DAMAGE, GIT_DIR_IDS) if case[0] != "git-only"] + ["legacy-config-without-id"],
    )
    def test_host_jj_guard_refuses_what_the_launchers_does(self, tmp_path, layout, damage):
        """The launcher's guard before any host jj call (cld/vcs/jj.py:check_jj_ids) and the broker's agree."""
        repo_path = _make_store(tmp_path / "repo", layout)
        damage(repo_path)
        assert cld_jj.check_jj_ids(repo_path) is not None
        with pytest.raises(store.StoreRefused):
            store.check_jj_ids(str(repo_path))

    @pytest.mark.parametrize("layout", ["colocated", "internal", "git-only"])
    def test_both_accept_the_prepared_store(self, tmp_path, monkeypatch, layout):
        repo_path = _make_store(tmp_path / "repo", layout)
        _fakebin(tmp_path, monkeypatch, jj='echo "jj 0.45.1"\n')
        cld_docker.prepare_store_mounts(repo_path)
        store.store_mounts(str(repo_path), "/repo")
        assert cld_jj.check_jj_ids(repo_path) is None
        if layout != "git-only":
            store.check_jj_ids(str(repo_path))

    def test_the_unused_git_dir_is_guarded_too(self, tmp_path):
        """A colocated repo's internal git dir is not mounted, but host jj could still use it."""
        repo_path = _make_store(tmp_path / "repo")
        (repo_path / ".jj/repo/store/git").mkdir()
        (repo_path / ".jj/repo/store/git/commondir").write_text("../elsewhere")
        assert cld_jj.check_jj_ids(repo_path) is not None
        with pytest.raises(store.StoreRefused, match="commondir exists"):
            store.check_jj_ids(str(repo_path))


class TestRunnerStoreMounts:
    """store_container_args mounts the store rows at /repo and never the checkout."""

    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    def _assert_store_only(self, argv: list[str], repo_path: Path, layout: str) -> None:
        specs = [spec for spec in _mount_specs(argv) if "dst=/repo" in spec]
        assert _parse_mounts(specs, repo_path, "/repo") == {(rel, rel): readonly
                                                            for rel, readonly in _EXPECTED_ROWS[layout].items()}
        assert "-v" not in argv
        assert not any(arg.startswith(f"{repo_path}:") for arg in argv)
        assert "org.cld.origin-mount=store-v1" in [argv[i + 1] for i, arg in enumerate(argv) if arg == "--label"]
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv

    @pytest.mark.parametrize("layout", list(_EXPECTED_ROWS))
    def test_mounts_the_rows_per_layout(self, tmp_path, layout):
        repo_path = _make_store(tmp_path / "layout-repo", layout)
        self._assert_store_only(runner.store_container_args(str(repo_path), "img"), repo_path, layout)

    @pytest.mark.parametrize("missing", [".jj/repo/config-id", ".jj/workspace-config-id", ".git/hooks", ".git/commondir"],
                             ids=["repo-id", "workspace-id", "hooks", "commondir"])
    def test_unprepared_store_denied_without_running_docker(self, repo, missing):
        target = repo / missing
        shutil.rmtree(target) if target.is_dir() else target.unlink()
        with pytest.raises(Denied) as excinfo:
            runner.store_container_args(str(repo), "img")
        assert f"denied: {repo} store is not prepared -- start a ticket on it once" in str(excinfo.value)

    def test_symlinked_source_denied(self, repo):
        _break_symlinked_source(repo)
        with pytest.raises(Denied) as excinfo:
            runner.store_container_args(str(repo), "img")
        assert ".git/config is a symlink, expected a file -- cannot mount its store safely" in str(excinfo.value)

    @pytest.mark.parametrize("label", [None, "", "0.37.0", "0.9.1", "garbage"],
                             ids=["no-image", "no-label", "0.37", "0.9", "unparsable"])
    def test_image_without_a_jj_of_0_38_denied_without_running_docker(self, repo, monkeypatch, label):
        monkeypatch.setattr(host, "label", lambda container, key: label)
        with pytest.raises(Denied) as excinfo:
            runner.store_container_args(str(repo), "img")
        message = str(excinfo.value)
        assert "org.cld.jj-version" in message and "rebuild it with its build.sh" in message

    @pytest.mark.parametrize("label", ["0.38.0", "0.45.1", "0.100.0", "1.0.0"])
    def test_image_with_a_jj_of_0_38_or_newer_is_accepted(self, repo, monkeypatch, label):
        asked = []
        monkeypatch.setattr(host, "label", lambda container, key: asked.append((container, key)) or label)
        assert "--cap-drop=ALL" in runner.store_container_args(str(repo), host.setting("RUNTESTS_IMAGE"))
        assert asked == [(host.setting("RUNTESTS_IMAGE"), "org.cld.jj-version")]

    @pytest.mark.parametrize("char", [",", '"'], ids=["comma", "quote"])
    def test_repo_path_with_a_mount_separator_denied(self, tmp_path, char):
        repo_path = _make_store(tmp_path / f"a{char}b")
        with pytest.raises(Denied) as excinfo:
            runner.store_container_args(str(repo_path), "img")
        assert "comma or a quote" in str(excinfo.value)


class TestHostJjNeedsIds:
    """Host jj runs on a repo only with both jj ids present as regular files: without one,
    any jj call would migrate a planted legacy config into the host's jj config (design A10)."""

    @pytest.fixture
    def jj_log(self, tmp_path, monkeypatch) -> Path:
        """Fake jj and docker that record every call; the docker log only holds `docker run`."""
        monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
        monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.log"))
        _fakebin(tmp_path, monkeypatch, jj='printf "%s\\n" "$*" >> "$FAKE_JJ_LOG"\necho rev123\n', docker="""
case "$1" in
  run) echo run >> "$FAKE_DOCKER_LOG" ;;
  ps) echo cld_gql_cld_gone ;;
  inspect) [ "$#" -gt 2 ] || exit 1 ;;
esac
""")
        return tmp_path / "jj.log"

    BROKEN = pytest.mark.parametrize(
        "damage,rel,message",
        [(_drop_id, ".jj/repo/config-id", "store is not prepared -- start a ticket on it once"),
         (_drop_id, ".jj/workspace-config-id", "store is not prepared -- start a ticket on it once"),
         (_symlink_id, ".jj/repo/config-id", ".jj/repo/config-id is a symlink, expected a file"),
         (_symlink_id, ".jj/workspace-config-id", ".jj/workspace-config-id is a symlink, expected a file"),
         (_legacy_next_to_missing_id, ".jj/repo/config-id", "unmigrated jj config .jj/repo/config.toml"),
         (_legacy_next_to_missing_id, ".jj/workspace-config-id", "unmigrated jj config .jj/workspace-config.toml")],
        ids=["repo-id-missing", "workspace-id-missing", "repo-id-symlink", "workspace-id-symlink",
             "repo-legacy-config", "workspace-legacy-config"],
    )

    @BROKEN
    @pytest.mark.parametrize("call", ["label-revision", "cli-revision"])
    def test_denied_with_no_jj_run(self, repo, jj_log, tmp_path, damage, rel, message, call):
        damage(repo, rel)
        label_caller = caller.LabelCaller("a.t1.x", "task-agent", str(repo))
        cli_caller = caller.CliCaller("cld_cli", str(repo), "@")
        action = {
            "label-revision": lambda: label_caller.revision(str(repo)),
            "cli-revision": lambda: cli_caller.revision(str(repo)),
        }[call]
        with pytest.raises(Denied) as excinfo:
            action()
        assert message in str(excinfo.value)
        assert not jj_log.exists()
        assert not (tmp_path / "docker.log").exists()

    @BROKEN
    def test_forget_warns_and_runs_no_jj(self, repo, jj_log, capsys, damage, rel, message):
        damage(repo, rel)
        store.forget_workspace(str(repo), "gql-x")
        err = capsys.readouterr().err
        assert "workspace gql-x not forgotten: denied: " in err
        assert message in err
        assert not jj_log.exists()

    def test_prepared_store_runs_jj_read_only_for_a_container_caller(self, repo, jj_log):
        assert caller.LabelCaller("a.t1.x", "task-agent", str(repo)).revision(str(repo)) == "rev123"
        assert jj_log.read_text().splitlines() == [
            f"-R {repo} --ignore-working-copy log --no-graph -n1 -r a.t1.x@ -T commit_id"]

    def test_prepared_store_snapshots_for_the_host_operator(self, repo, jj_log):
        assert caller.CliCaller("cld_cli", str(repo), "main").revision(str(repo)) == "rev123"
        assert jj_log.read_text().splitlines() == [f"-R {repo} log --no-graph -n1 -r main -T commit_id"]

    def test_forget_runs_without_snapshot(self, repo, jj_log):
        store.forget_workspace(str(repo), "gql-x")
        assert jj_log.read_text().splitlines() == [f"-R {repo} --ignore-working-copy workspace forget gql-x"]

    def test_git_only_repo_runs_no_jj(self, tmp_path, jj_log):
        repo_path = _make_store(tmp_path / "plain", "git-only")
        assert caller.LabelCaller("a.t1.x", "task-agent", str(repo_path)).revision(str(repo_path)) is None
        store.forget_workspace(str(repo_path), "gql-x")
        assert not jj_log.exists()

    def test_every_host_jj_call_goes_through_the_guard(self):
        """Static: the store names the `jj` binary only in host_jj and in its version probe."""
        lines = STORE_PY.read_text().splitlines()
        hits = [i for i, line in enumerate(lines) if '"jj"' in line and not line.lstrip().startswith("#")]
        assert [next(line for line in reversed(lines[:i]) if line.startswith("def ")).split("(")[0]
                for i in hits] == ["def _host_jj_version", "def host_jj"]
        start = next(i for i, line in enumerate(lines) if line.startswith("def host_jj("))
        body = "\n".join(lines[start:hits[1] + 1])
        assert body.index("    check_jj_ids(repo)") < body.index("    require_host_jj()") < body.index('host.out("jj"')


class TestGitTicketRevision:
    """A git-only repo has no workspace tip: the caller's revision is the session branch's
    commit (committed work only), through host git after the store checks of the runner mount."""

    SESSION = "t.x"

    @pytest.fixture
    def git_store(self, tmp_path) -> Path:
        """A real git repo: the session branch on the first commit, the checked-out branch one commit later."""
        repo_path = tmp_path / "git-repo"
        repo_path.mkdir()
        git = ["git", "-C", str(repo_path), "-c", "user.name=t", "-c", "user.email=t@localhost"]
        subprocess.run(["git", "init", "-q", str(repo_path)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
        subprocess.run([*git, "branch", self.SESSION], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "second"], check=True)
        (repo_path / ".git" / "hooks").mkdir(exist_ok=True)
        (repo_path / ".git" / "commondir").write_text(".")
        return repo_path

    def _rev(self, repo_path: Path, ref: str) -> str:
        return subprocess.run(["git", "-C", str(repo_path), "rev-parse", ref], capture_output=True, text=True,
                              check=True).stdout.strip()

    def test_the_label_caller_resolves_the_session_branch_not_head(self, git_store):
        tip = caller.LabelCaller(self.SESSION, "ticket", "").revision(str(git_store))
        assert tip == self._rev(git_store, self.SESSION)
        assert tip != self._rev(git_store, "HEAD")

    def _git(self, repo_path: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(repo_path), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_host_git_ignores_a_replace_ref_the_container_wrote(self, git_store):
        (git_store / "f").write_text("x")
        self._git(git_store, "add", "f")
        self._git(git_store, "commit", "-q", "-m", "third")
        third, first = self._rev(git_store, "HEAD"), self._rev(git_store, self.SESSION)
        real_tree = self._git(git_store, "--no-replace-objects", "rev-parse", f"{third}^{{tree}}")
        self._git(git_store, "replace", third, first)
        assert self._git(git_store, "rev-parse", f"{third}^{{tree}}") != real_tree
        assert store.host_git(str(git_store), "rev-parse", f"{third}^{{tree}}") == real_tree

    def test_host_git_ignores_a_graft_file_the_container_wrote(self, git_store):
        first, second = self._rev(git_store, self.SESSION), self._rev(git_store, "HEAD")
        (git_store / ".git/info").mkdir(exist_ok=True)
        (git_store / ".git/info/grafts").write_text(f"{second}\n")
        assert subprocess.run(["git", "-C", str(git_store), "merge-base", "--is-ancestor", first, second],
                              capture_output=True).returncode == 1
        assert store.host_git(str(git_store), "merge-base", "--is-ancestor", first, second) == ""

    def test_host_git_ignores_a_commit_graph_the_container_wrote(self, git_store):
        """The graph is trusted for ancestry: a forged parent link answers `--contains`."""
        main_tip = self._rev(git_store, "HEAD")
        self._git(git_store, "checkout", "-q", "-b", "side", self.SESSION)
        self._git(git_store, "commit", "-q", "--allow-empty", "-m", "side")
        side = self._rev(git_store, "HEAD")
        self._git(git_store, "commit", "-q", "--allow-empty", "-m", "side2")
        self._git(git_store, "checkout", "-q", "-")
        forge_commit_graph_parent(git_store / ".git", side, main_tip)
        contains = ["for-each-ref", "--contains", main_tip, "--format=%(refname:short)", "refs/heads/"]
        assert "side" in self._git(git_store, *contains).split()
        assert "side" not in (store.host_git(str(git_store), *contains) or "").split()

    def test_host_git_runs_with_both_variables_set(self, git_store, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git.log"))
        _fakebin(tmp_path, monkeypatch, git='echo "$GIT_NO_REPLACE_OBJECTS $GIT_GRAFT_FILE" >> "$FAKE_GIT_LOG"\n')
        store.host_git(str(git_store), "rev-parse", "HEAD")
        assert (tmp_path / "git.log").read_text() == "1 /dev/null\n"

    def test_host_git_runs_with_the_commit_graph_off(self, git_store, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git.log"))
        _fakebin(tmp_path, monkeypatch, git='echo "$*" >> "$FAKE_GIT_LOG"\n')
        store.host_git(str(git_store), "rev-parse", "HEAD")
        assert (tmp_path / "git.log").read_text() == f"-c core.commitGraph=false --git-dir {git_store}/.git rev-parse HEAD\n"

    def test_a_missing_session_branch_is_unresolved(self, git_store):
        assert caller.LabelCaller("t.other", "ticket", "").revision(str(git_store)) is None

    def test_worktree_config_is_a_denial_and_runs_no_git(self, git_store, tmp_path, monkeypatch):
        """With the extension on, host git would read a config.worktree the container can write."""
        monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git.log"))
        _fakebin(tmp_path, monkeypatch, git='echo "$*" >> "$FAKE_GIT_LOG"\n')
        with (git_store / ".git/config").open("a") as file:
            file.write("[extensions]\n\tworktreeConfig = true\n")
        with pytest.raises(Denied) as excinfo:
            caller.LabelCaller(self.SESSION, "ticket", "").revision(str(git_store))
        assert "extensions.worktreeConfig" in str(excinfo.value)
        assert not (tmp_path / "git.log").exists()

    def test_a_refused_store_is_a_denial_and_runs_no_git(self, git_store, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git.log"))
        _fakebin(tmp_path, monkeypatch, git='echo "$*" >> "$FAKE_GIT_LOG"\n')
        _break_commondir_redirect(git_store)
        with pytest.raises(Denied) as excinfo:
            caller.LabelCaller(self.SESSION, "ticket", "").revision(str(git_store))
        assert "commondir exists" in str(excinfo.value)
        assert not (tmp_path / "git.log").exists()

    def test_a_jj_repo_never_asks_git(self, repo, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git.log"))
        _fakebin(tmp_path, monkeypatch, git='echo "$*" >> "$FAKE_GIT_LOG"\n', jj="echo rev123\n")
        assert caller.LabelCaller("a.t1.x", "task-agent", str(repo)).revision(str(repo)) == "rev123"
        assert not (tmp_path / "git.log").exists()

    def test_the_caller_resolves_the_branch_tip(self, git_store):
        assert caller.LabelCaller(self.SESSION, "ticket", "").revision(str(git_store)) == self._rev(git_store, self.SESSION)

    def test_host_git_is_named_only_in_host_git(self):
        """Static: the store runs the `git` binary only through host_git, after the store checks."""
        lines = STORE_PY.read_text().splitlines()
        hits = [i for i, line in enumerate(lines) if '"git"' in line and not line.lstrip().startswith("#")]
        assert [next(line for line in reversed(lines[:i]) if line.startswith("def ")).split("(")[0]
                for i in hits] == ["def host_git"]
        start = next(i for i, line in enumerate(lines) if line.startswith("def host_git("))
        body = "\n".join(lines[start:hits[0] + 1])
        assert body.index("store_layout(repo)") < body.index('host.out("git"')


class TestVenvCachePerRepo:
    """Code under test writes the venv cache, and a venv or a wheel in it is run or installed later
    with the `.env` of whichever repo restores it. A repo therefore gets a folder of its own below
    the cache root, and that folder is all its runs mount."""

    @pytest.fixture(autouse=True)
    def _docker(self, monkeypatch):
        monkeypatch.setattr(host, "out_strict", lambda *argv, **kwargs: "sha256:img")

    def _mounted(self, cache: Path, repo_path: Path) -> str:
        host.CONF["VENV_CACHE_ROOT"] = str(cache)
        args = runner.venv_cache_args(str(repo_path), "img")
        return args[args.index("-v") + 1].removesuffix(":/cache")

    def test_two_repos_never_share_a_folder(self, tmp_path):
        (tmp_path / "x" / "api").mkdir(parents=True)
        (tmp_path / "y" / "api").mkdir(parents=True)
        first, second = (self._mounted(tmp_path / "cache", tmp_path / d / "api") for d in "xy")
        assert first != second
        assert not Path(first).is_relative_to(second) and not Path(second).is_relative_to(first)

    def test_the_root_itself_is_never_mounted(self, tmp_path):
        mounted = Path(self._mounted(tmp_path / "cache", tmp_path))
        assert mounted.parent == tmp_path / "cache" / "repos"
        assert not (tmp_path / "cache" / "venvs").exists()

    def test_a_repo_keeps_its_folder_across_runs_and_symlinks(self, tmp_path):
        (tmp_path / "api").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "api")
        assert (self._mounted(tmp_path / "cache", tmp_path / "api")
                == self._mounted(tmp_path / "cache", tmp_path / "link"))

    def test_each_folder_holds_the_dirs_venv_cache_sh_expects(self, tmp_path):
        mounted = Path(self._mounted(tmp_path / "cache", tmp_path))
        assert sorted(entry.name for entry in mounted.iterdir()) == ["locks", "poetry", "venvs"]

    @pytest.mark.parametrize("name", ["we ird:na,me", "..x", "a'b\"c"], ids=["separators", "dots", "quotes"])
    def test_a_hostile_repo_name_stays_one_path_component(self, tmp_path, name):
        (tmp_path / name).mkdir()
        mounted = Path(self._mounted(tmp_path / "cache", tmp_path / name))
        assert mounted.parent == tmp_path / "cache" / "repos"
        assert re.fullmatch(r"[A-Za-z0-9_.-]*-[0-9a-f]{16}", mounted.name)

    def test_the_workers_still_get_the_image_id(self, tmp_path):
        host.CONF["VENV_CACHE_ROOT"] = str(tmp_path / "cache")
        assert runner.venv_cache_args(str(tmp_path), "img")[2:] == ["-e", "VENV_CACHE_IMAGE_ID=sha256:img"]

    def test_disabled_cache_mounts_nothing(self, tmp_path):
        host.CONF["VENV_CACHE_ROOT"] = ""
        assert runner.venv_cache_args(str(tmp_path), "img") == []


class TestHostJjVersion:
    """Host jj gets the launcher's 0.38 minimum (cld/docker.py:_check_jj_version) before its first call:
    the broker PATH comes from broker.conf, and an older jj also reads the agent-writable repo configs."""

    @pytest.fixture(autouse=True)
    def jj(self, tmp_path, monkeypatch):
        """A fake jj that logs every call and reports FAKE_JJ_VERSION, with the real, cached check in place."""
        monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
        monkeypatch.setenv("FAKE_JJ_VERSION", "jj 0.45.1")
        _fakebin(tmp_path, monkeypatch, jj="""
printf '%s %s\\n' "$PWD" "$*" >> "$FAKE_JJ_LOG"
if [ "$1" = --version ]; then echo "$FAKE_JJ_VERSION"; exit 0; fi
echo rev123
""")
        _real_host_jj_version.cache_clear()
        monkeypatch.setattr(store, "_host_jj_version", _real_host_jj_version)
        yield tmp_path / "jj.log"
        _real_host_jj_version.cache_clear()

    def _calls(self, log: Path) -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    @pytest.mark.parametrize("version", ["jj 0.37.2", "jj 0.9.0", "jj 0.1.0-dev", "garbage", ""],
                             ids=["0.37", "0.9", "0.1", "unparsable", "silent"])
    def test_an_old_or_unreadable_jj_refuses_every_host_call(self, repo, jj, monkeypatch, version):
        monkeypatch.setenv("FAKE_JJ_VERSION", version)
        for snapshot in (False, True):
            with pytest.raises(store.StoreRefused, match="older than 0.38"):
                store.host_jj(str(repo), "log", snapshot=snapshot)
        assert [call.partition(" ")[2] for call in self._calls(jj)] == ["--version"]

    @pytest.mark.parametrize("version", ["jj 0.38.0", "jj 0.45.1-abc123", "jj 0.100.0", "jj 1.0.0"])
    def test_a_new_enough_jj_runs(self, repo, jj, monkeypatch, version):
        monkeypatch.setenv("FAKE_JJ_VERSION", version)
        assert store.host_jj(str(repo), "log") == "rev123"

    def test_jj_missing_refuses(self, repo, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        (tmp_path / "empty").mkdir()
        with pytest.raises(store.StoreRefused, match="'not found' is older than"):
            store.host_jj(str(repo), "log")

    def test_asked_once_per_process_and_away_from_any_repo(self, repo, jj):
        for _ in range(3):
            store.host_jj(str(repo), "log")
        calls = self._calls(jj)
        assert [call.partition(" ")[2] for call in calls].count("--version") == 1
        assert calls[0] == "/ --version"
        assert len(calls) == 4

    def test_a_repo_without_jj_asks_nothing(self, tmp_path, jj):
        assert store.host_jj(str(_make_store(tmp_path / "plain", "git-only")), "log") is None
        assert self._calls(jj) == []

    def test_the_other_guards_come_first(self, repo, jj):
        (repo / ".jj/repo/config-id").unlink()
        with pytest.raises(store.StoreRefused, match="not prepared"):
            store.host_jj(str(repo), "log")
        assert self._calls(jj) == []

    def test_refusals_reach_the_callers_as_denials(self, repo, jj, monkeypatch, capsys):
        monkeypatch.setenv("FAKE_JJ_VERSION", "jj 0.30.0")
        with pytest.raises(Denied) as excinfo:
            caller.LabelCaller("a.t1.x", "task-agent", str(repo)).revision(str(repo))
        assert "denied: host jj 'jj 0.30.0' is older than 0.38" in str(excinfo.value)
        store.forget_workspace(str(repo), "gql-x")
        assert "workspace gql-x not forgotten: denied: host jj" in capsys.readouterr().err
        assert [call.partition(" ")[2] for call in self._calls(jj)] == ["--version"]


class TestHostJjStoreChecks:
    """check_jj_ids / host_jj refuse the git dir layouts the launcher refuses (TestStoreMountParity
    holds the two sides together), and a git_target that left the repo."""

    @pytest.fixture
    def jj_log(self, tmp_path, monkeypatch) -> Path:
        monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
        _fakebin(tmp_path, monkeypatch, jj='printf "%s\\n" "$*" >> "$FAKE_JJ_LOG"\necho rev123\n')
        return tmp_path / "jj.log"

    @pytest.mark.parametrize("damage", [_break_commondir_redirect, _break_modules, _break_git_target],
                             ids=["commondir", "modules", "git-target"])
    def test_host_jj_runs_nothing_on_a_refused_store(self, repo, jj_log, damage):
        damage(repo)
        with pytest.raises(store.StoreRefused):
            store.host_jj(str(repo), "log")
        assert not jj_log.exists()

    def test_the_commondir_placeholder_is_accepted(self, repo, jj_log):
        assert (repo / ".git/commondir").read_text() == "."
        assert store.host_jj(str(repo), "log") == "rev123"

    def test_the_runner_builder_refuses_a_refused_store(self, repo, stage):
        _break_commondir_redirect(repo)
        with pytest.raises(Denied):
            runner.store_container_args(str(repo), "img")

    def test_a_path_that_cannot_be_examined_is_a_refusal_not_a_traceback(self, repo):
        (repo / "plain-file").write_text("")
        with pytest.raises(store.StoreRefused, match="cannot examine .*Not a directory"):
            store.check_git_dir(str(repo / "plain-file"), ".git")
