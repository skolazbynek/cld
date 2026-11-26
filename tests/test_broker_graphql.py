"""graphql action cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from cld_broker import caller, contract, core, host, output, secrets
from cld_broker.actions import graphql
from cld_broker.contract import BadRequest, Denied
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    _FAKE_JJ_VERSION, _break_commondir_redirect, _fakebin, _make_store, _mode, _mount_specs,
    _secrets_at, _write_cld_config, conf, host_jj_version, repo, runner_image_jj, stage,
)


def _request(repo: str, *, session: str = "a.t1.test", secrets_: secrets.Secrets | None = None,
             revision: str | None = None, args: list[str] | None = None,
             caller_: contract.Caller | None = None) -> contract.Request:
    """A graphql Request as the core hands it to an op; the op is called directly."""
    return contract.Request(
        caller=caller_ or caller.CliCaller(session, repo, "@"), action="graphql", op="",
        repo=repo, revision=revision, secrets=secrets_, args=args or [], options={},
        flags=frozenset(), masker=output.Masker(),
    )


_NO_SECRETS = secrets.Secrets("/none/.env", ".", None, None)


def _op(name: str):
    return graphql.ACTION[0].ops[name].run


@pytest.fixture
def docker_log(tmp_path, monkeypatch, conf) -> Path:
    """Fake docker for `graphql start`: the argv of its `docker run` lands in the returned file."""
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setattr(graphql, "sweep_gql_orphans", lambda *args, **kwargs: None)
    monkeypatch.setattr(graphql, "do_graphql_status", lambda req: 0)
    monkeypatch.setattr(graphql, "_probe", lambda url, timeout: True)
    monkeypatch.setattr(graphql.runner, "venv_cache_args", lambda repo, image: [])
    host.CONF["GRAPHQL_BIND"] = "127.0.0.1"
    _fakebin(tmp_path, monkeypatch, docker="""
case "$1" in
  run) printf '%s\n' "$@" > "$FAKE_DOCKER_LOG" ;;
  port) echo 127.0.0.1:4321 ;;
  inspect) [ "$2" != "--format" ] && [ "$3" != "--format" ] && exit 1; echo true ;;
esac
""")
    return log


class TestCheckUrlAllowlisted:
    """C1: userinfo (user:pass@) must be stripped before the port, or
    'allowed.example:80@evil.com' passes the allowlist while the request
    actually connects to evil.com."""

    @pytest.fixture(autouse=True)
    def allowlist(self, conf):
        conf["GRAPHQL_URL_ALLOWLIST"] = "allowed.example"

    @pytest.mark.parametrize(
        "url,allowed",
        [
            ("http://allowed.example/graphql", True),
            ("http://evil.com/graphql", False),
            ("http://evilallowed.example/graphql", False),
            ("http://allowed.example:80@evil.com/", False),
            ("http://169.254.169.254/latest/meta-data/@allowed.example/", False),
            ("http:///graphql", False),
        ],
    )
    def test_allowlist_decision(self, url, allowed):
        if allowed:
            graphql.check_url_allowlisted(url)
            return
        with pytest.raises(Denied) as excinfo:
            graphql.check_url_allowlisted(url)
        assert "denied" in str(excinfo.value)

    def test_userinfo_bypass_resolves_to_real_host_not_allowlisted_prefix(self):
        """Regression pin for the exact C1 bug: prove the denial names the real
        connect target (evil.com), not the allowlisted-looking prefix."""
        with pytest.raises(Denied) as excinfo:
            graphql.check_url_allowlisted("http://allowed.example:80@evil.com/")
        err = str(excinfo.value)
        assert "evil.com" in err
        assert "allowed.example" not in err.split("not in")[0]


class TestGraphqlEndpoints:
    """M2: do_graphql_endpoints must return cleanly (no output) for a secrets
    file with zero CLD_GRAPHQL_URL_* aliases, or none at all."""

    def _endpoints(self, secrets_path: Path, capsys) -> str:
        graphql.do_graphql_endpoints(_request("/repo", secrets_=_secrets_at(secrets_path)))
        return capsys.readouterr().out

    def test_empty_aliases_returns_cleanly(self, tmp_path, capsys):
        secrets_path = tmp_path / ".env"
        secrets_path.write_text("SOME_OTHER_VAR=1\n")
        assert self._endpoints(secrets_path, capsys) == ""

    def test_missing_secrets_file_returns_cleanly(self, tmp_path, capsys):
        assert self._endpoints(tmp_path / "does-not-exist.env", capsys) == ""

    def test_lists_configured_aliases(self, tmp_path, capsys):
        secrets_path = tmp_path / ".env"
        secrets_path.write_text(
            "CLD_GRAPHQL_URL_DEV=http://dev.internal/graphql\n"
            "CLD_GRAPHQL_URL_STAGING_EU=http://staging.internal/graphql\n"
        )
        assert set(self._endpoints(secrets_path, capsys).split()) == {"dev", "staging-eu"}


class TestResolveTargetAlias:
    def test_alias_url_and_credentials_come_from_the_env_file(self, tmp_path):
        secrets_path = tmp_path / ".env"
        secrets_path.write_text(
            "CLD_GRAPHQL_URL_STAGING_EU=https://staging/graphql\n"
            "CLD_GRAPHQL_AUTH_STAGING_EU='Bearer abc'\n"
            'CLD_GRAPHQL_COOKIE_STAGING_EU="session=1; x=2"\n'
        )
        req = _request("/repo", secrets_=_secrets_at(secrets_path))
        assert graphql.resolve_target(req, "staging-eu") == ("https://staging/graphql", "Bearer abc", "session=1; x=2")

    def test_unknown_alias_denied(self, tmp_path):
        req = _request("/repo", secrets_=_secrets_at(tmp_path / ".env"))
        with pytest.raises(Denied) as excinfo:
            graphql.resolve_target(req, "nope")
        assert "CLD_GRAPHQL_URL_NOPE" in str(excinfo.value)


class TestResolveTargetLocal:
    """`local` is the session's own server, found via `docker port`; the
    operator's CLD_GRAPHQL_AUTH_LOCAL / CLD_GRAPHQL_COOKIE_LOCAL from the
    repo's .env ride along, so a signed-in query works without the container
    ever holding the credential."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        monkeypatch.setattr(graphql, "resolve_graphql_config",
                            lambda repo: graphql.GraphqlConfig("serve", 8000, "/graphql"))
        return _fakebin(tmp_path, monkeypatch, docker='[ "$1" = port ] && echo "172.17.0.1:32768"\n')

    def _resolve(self, secrets_path: Path) -> tuple[str, str, str]:
        req = _request("/repo", secrets_=_secrets_at(secrets_path))
        return graphql.resolve_target(req, "local")

    def test_credentials_come_from_the_env_file(self, tmp_path):
        secrets_path = tmp_path / ".env"
        secrets_path.write_text("CLD_GRAPHQL_AUTH_LOCAL='Bearer abc'\nCLD_GRAPHQL_COOKIE_LOCAL=sid=1\n")
        assert self._resolve(secrets_path) == ("http://172.17.0.1:32768/graphql", "Bearer abc", "sid=1")

    def test_anonymous_without_credentials(self, tmp_path):
        assert self._resolve(tmp_path / "missing.env") == ("http://172.17.0.1:32768/graphql", "", "")


class TestGraphqlStatusStale:
    """M5: do_graphql_status's 6th field (stale) compares the container's own
    served revision (REVISION env) against the caller's current jj tip, as
    LabelCaller.revision resolves it.
    The stubbed `docker port` returns nothing, keeping the server in the
    'starting' state -- still enough to exercise the stale computation, which
    happens before the port/probe branching."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        _make_store(tmp_path)
        return _fakebin(tmp_path, monkeypatch, docker="""
case "$1" in
  ps) exit 0 ;;
  inspect)
    shift; shift
    fmt=""
    while [ $# -gt 0 ]; do
      case "$1" in --format) fmt="$2"; shift 2 ;; *) shift ;; esac
    done
    if [ -z "$fmt" ]; then
      [ "${FAKE_CONTAINER_EXISTS:-1}" = 1 ] && exit 0 || exit 1
    fi
    case "$fmt" in
      '{{.State.Running}}') echo "${FAKE_RUNNING:-true}" ;;
      '{{range .Config.Env}}{{println .}}{{end}}') printf 'REVISION=%s\\n' "${FAKE_REV:-}" ;;
    esac
    ;;
  port) exit 0 ;;
esac
""", jj="""
[ "${FAKE_TIP_FAILS:-0}" = 1 ] && exit 1
echo "${FAKE_TIP:-}"
""")

    def _status(self, monkeypatch, tmp_path, capsys, **env) -> list[str]:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        label_caller = caller.LabelCaller("a.t1.test", "task-agent", str(tmp_path))
        tip = label_caller.revision(str(tmp_path))
        req = _request(str(tmp_path), revision=tip, caller_=label_caller)
        assert graphql.do_graphql_status(req) == 0
        return capsys.readouterr().out.rstrip("\n").split("\t")

    def test_matching_revision_is_not_stale(self, monkeypatch, tmp_path, capsys):
        fields = self._status(monkeypatch, tmp_path, capsys, FAKE_REV="abc123", FAKE_TIP="abc123")
        assert fields[0] == "starting"
        assert fields[3] == "abc123"
        assert fields[5] == "false"

    def test_mismatched_revision_is_stale(self, monkeypatch, tmp_path, capsys):
        fields = self._status(monkeypatch, tmp_path, capsys, FAKE_REV="abc123", FAKE_TIP="def456")
        assert fields[0] == "starting"
        assert fields[5] == "true"

    def test_unresolvable_tip_leaves_stale_empty(self, monkeypatch, tmp_path, capsys):
        fields = self._status(monkeypatch, tmp_path, capsys, FAKE_REV="abc123", FAKE_TIP_FAILS="1")
        assert fields[0] == "starting"
        assert fields[5] == ""

    def test_not_started_stale_empty(self, monkeypatch, tmp_path, capsys):
        fields = self._status(monkeypatch, tmp_path, capsys, FAKE_CONTAINER_EXISTS="0")
        assert fields == ["not_started", "", "", "", "", ""]

    def test_exited(self, monkeypatch, tmp_path, capsys):
        fields = self._status(monkeypatch, tmp_path, capsys, FAKE_RUNNING="false")
        assert fields == ["exited", "", "", "", "cld_gql_a.t1.test", ""]


class TestGraphqlStartRepoMismatch:
    """do_graphql_start's idempotence is per repo: a server already running
    for repo A answering `graphql start --repo B` must refuse and name A --
    not hand a multi-repo ticket the wrong repo's endpoint. Same-repo (and
    pre-label, empty-label) reuse stays idempotent."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        monkeypatch.setattr(graphql, "sweep_gql_orphans", lambda *args, **kwargs: None)
        monkeypatch.setattr(graphql, "resolve_graphql_config",
                            lambda repo: graphql.GraphqlConfig("serve", 8000, "/graphql"))
        monkeypatch.setattr(graphql, "do_graphql_status", lambda req: print("STATUS_CALLED"))
        return _fakebin(tmp_path, monkeypatch, docker="""
[ "$1" = inspect ] || exit 1
shift
fmt=""
while [ $# -gt 0 ]; do
  case "$1" in --format) fmt="$2"; shift 2 ;; *) shift ;; esac
done
case "$fmt" in
  '') exit 0 ;;
  '{{.State.Running}}') echo true ;;
  *gql-repo*) printf '%s\\n' "${FAKE_GQL_REPO:-}" ;;
esac
""")

    def _start(self, monkeypatch, repo: str, gql_repo: str) -> None:
        monkeypatch.setenv("FAKE_GQL_REPO", gql_repo)
        req = _request(repo, session="t.x", revision="rev", secrets_=_NO_SECRETS)
        graphql.do_graphql_start(req)

    def test_cross_repo_reuse_refused_naming_the_running_repo(self, monkeypatch, capsys):
        with pytest.raises(Denied) as excinfo:
            self._start(monkeypatch, repo="/repos/b", gql_repo="/repos/a")
        out, err = capsys.readouterr()
        assert "/repos/a" in str(excinfo.value)
        assert "graphql stop" in str(excinfo.value)
        assert "STATUS_CALLED" not in out

    def test_same_repo_reuse_stays_idempotent(self, monkeypatch, capsys):
        self._start(monkeypatch, repo="/repos/a", gql_repo="/repos/a")
        assert "STATUS_CALLED" in capsys.readouterr().out

    def test_unlabeled_server_stays_idempotent(self, monkeypatch, capsys):
        # v1 / pre-label containers carry no org.cld.gql-repo label.
        self._start(monkeypatch, repo="/repos/a", gql_repo="")
        assert "STATUS_CALLED" in capsys.readouterr().out


class TestGraphqlLogs:
    """`logs` with no server is a clear broker message, not docker's raw
    "No such container" error."""

    def _logs(self, tmp_path, monkeypatch, exists: bool) -> int:
        _fakebin(tmp_path, monkeypatch, docker=f"""
case "$1" in
  inspect) exit {0 if exists else 1} ;;
  logs) echo "server line" ;;
esac
""")
        return _op("logs")(_request("/repo", args=["5"]))

    def test_no_server(self, tmp_path, monkeypatch, capsys):
        with pytest.raises(Denied) as excinfo:
            self._logs(tmp_path, monkeypatch, exists=False)
        assert "no graphql server for a.t1.test" in str(excinfo.value)
        assert capsys.readouterr().out == ""

    def test_running_server(self, tmp_path, monkeypatch, capsysbinary):
        assert self._logs(tmp_path, monkeypatch, exists=True) == 0
        assert capsysbinary.readouterr().out == b"server line"


class TestGraphqlQuery:
    """do_graphql_query builds the body with json.dumps and returns the
    response body followed by a newline; a non-2xx status returns 1."""

    @pytest.fixture
    def sent(self, monkeypatch):
        sent = {}

        def fake_post(url, body, headers, timeout):
            sent.update(url=url, body=body, headers=headers)
            return sent.get("status", 200), body

        monkeypatch.setattr(graphql, "resolve_target", lambda req, target: ("http://stub/graphql", "Bearer t", ""))
        monkeypatch.setattr(graphql, "http_post", fake_post)
        return sent

    def _query(self, query="{ __typename }", variables="") -> int:
        return graphql.do_graphql_query(_request("/repo"), "local", query, variables)

    def test_body_reaches_the_request_and_response_is_returned(self, sent, capsys):
        assert self._query() == 0
        out = capsys.readouterr().out
        assert out.endswith("\n")
        assert json.loads(out) == {"query": "{ __typename }", "variables": {}}
        assert sent["headers"] == {"Content-Type": "application/json", "Authorization": "Bearer t"}

    def test_variables_are_merged_into_the_body(self, sent, capsys):
        assert self._query("query T($n: String!) { __type(name: $n) { name } }", '{"n": "Query"}') == 0
        assert json.loads(capsys.readouterr().out)["variables"] == {"n": "Query"}

    def test_malformed_variables_denied(self, sent, capsys):
        with pytest.raises(BadRequest) as excinfo:
            self._query(variables="{nope")
        assert "malformed variables JSON" in str(excinfo.value)
        assert "bad variables JSON" in capsys.readouterr().err

    def test_non_2xx_returns_1_after_printing_the_body(self, sent, capsys):
        sent["status"] = 502
        assert self._query() == 1
        out, err = capsys.readouterr()
        assert json.loads(out)["query"] == "{ __typename }"
        assert "HTTP 502" in err


class TestHttpPost:
    """http_post keeps curl -sS's contract: any HTTP status is a response,
    redirects are not followed, URL userinfo becomes basic auth, and only a
    transport failure returns None."""

    @pytest.fixture
    def server(self):
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.update(path=self.path, body=body, auth=self.headers.get("Authorization"))
                status = {"/redirect": 302, "/fail": 500}.get(self.path, 200)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.end_headers()
                self.wfile.write(b"reply:" + body)

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"127.0.0.1:{httpd.server_address[1]}", seen
        httpd.shutdown()

    @pytest.mark.parametrize(
        "path,status",
        [("/graphql", 200), ("/redirect", 302), ("/fail", 500)],
        ids=["ok", "redirect-not-followed", "error-status"],
    )
    def test_status_and_body(self, server, path, status):
        address, seen = server
        assert graphql.http_post(f"http://{address}{path}", b"{}", {}, 5) == (status, b"reply:{}")
        assert seen["path"] == path

    def test_userinfo_becomes_basic_auth(self, server):
        address, seen = server
        graphql.http_post(f"http://user:p%40ss@{address}/graphql", b"{}", {}, 5)
        assert seen["auth"] == "Basic " + base64.b64encode(b"user:p@ss").decode()

    def test_transport_failure_is_none(self, capsys):
        assert graphql.http_post("http://127.0.0.1:1/graphql", b"{}", {}, 5) is None
        assert "graphql request failed" in capsys.readouterr().err


class TestAliasNoFollow:
    """The alias lookup never follows a symlink below the repo: the core reads the caller's
    `.env` (stage=False for query/endpoints) before the op runs, and refuses the request."""

    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    @pytest.fixture
    def symlinked_env(self, repo, tmp_path) -> Path:
        (tmp_path / "outside.env").write_text("CLD_GRAPHQL_URL_DEV=http://stolen/graphql\n")
        (repo / ".env").symlink_to(tmp_path / "outside.env")
        return repo / ".env"

    def _read(self, repo: Path, subdir: str = ".") -> secrets.Secrets:
        return secrets.resolve_secrets_env_file(str(repo), subdir, stage=False)

    def test_alias_query_reads_a_regular_env_without_staging_it(self, repo, stage):
        (repo / ".env").write_text("CLD_GRAPHQL_URL_DEV=https://dev/graphql\nCLD_GRAPHQL_AUTH_DEV='Bearer abc'\n")
        read = self._read(repo)
        assert not stage.exists()
        assert graphql.resolve_target(_request(str(repo), secrets_=read), "dev") == (
            "https://dev/graphql", "Bearer abc", "")

    @pytest.mark.parametrize("target", ["dev", "local"], ids=["alias", "local"])
    def test_symlinked_env_denied_naming_the_source(self, repo, symlinked_env, target):
        with pytest.raises(Denied) as excinfo:
            self._read(repo)
        assert f"denied: secrets file {symlinked_env}: symlink at .env" in str(excinfo.value)

    def test_endpoints_denied_for_a_symlinked_env(self, repo, symlinked_env, capsys):
        with pytest.raises(Denied) as excinfo:
            self._read(repo)
        assert capsys.readouterr().out == ""
        assert f"denied: secrets file {symlinked_env}: symlink at .env" in str(excinfo.value)

    def test_endpoints_lists_aliases_of_a_regular_env(self, repo, capsys):
        (repo / ".env").write_text("CLD_GRAPHQL_URL_STAGING_EU=https://s/graphql\n")
        graphql.do_graphql_endpoints(_request(str(repo), secrets_=self._read(repo)))
        assert capsys.readouterr().out == "staging-eu\n"

    def test_endpoints_denied_for_a_symlinked_project_dir(self, repo, tmp_path):
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / ".env").write_text("CLD_GRAPHQL_URL_DEV=http://stolen/graphql\n")
        (repo / "api").symlink_to(tmp_path / "outside")
        with pytest.raises(Denied) as excinfo:
            self._read(repo, "api")
        assert f"denied: secrets file {repo}/api/.env: " in str(excinfo.value)

    def test_fifo_env_denied_without_blocking(self, repo):
        os.mkfifo(repo / ".env")
        outcome = []

        def run() -> None:
            try:
                self._read(repo)
            except Denied:
                outcome.append(True)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(5)
        assert outcome == [True]


class TestGraphqlConfigChecks:
    """server.port and server.health_path end up in a URL, `-p`, `docker port` and an env var. The
    old quoted-string reader's checks now live in the per-section settings; a legacy flat key
    still supplies the value."""

    @pytest.mark.parametrize("body", [
        '[broker.server]\nhealth_path = "{path}"\n',
        'graphql_health_path = "{path}"\n',
    ], ids=["broker-table", "legacy-key"])
    @pytest.mark.parametrize("path", ["graphql", "//evil.example/graphql", "http://evil.example/x", "@evil.example",
                                      ":80/x", "evil.example/x", "?x=1"],
                             ids=["no-slash", "authority", "absolute-url", "userinfo", "port", "host", "query-only"])
    def test_health_path_must_be_a_path_from_the_root(self, repo, body, path):
        _write_cld_config(repo, body.format(path=path))
        with pytest.raises(Denied) as excinfo:
            graphql.resolve_graphql_config(str(repo))
        assert "health_path" in str(excinfo.value)

    @pytest.mark.parametrize("body", [
        '[broker.server]\nhealth_path = "{path}"\n',
        'graphql_health_path = "{path}"\n',
    ], ids=["broker-table", "legacy-key"])
    @pytest.mark.parametrize("path", ["/graphql", "/", "/a/b?x=1", "/health/"])
    def test_plain_health_paths_are_accepted(self, repo, body, path):
        _write_cld_config(repo, body.format(path=path))
        assert graphql.resolve_graphql_config(str(repo)).health_path == path

    @pytest.mark.parametrize("port", ["0", "65536", "-1"], ids=["zero", "too-big", "negative"])
    def test_a_broker_server_port_out_of_range_is_refused(self, repo, port):
        _write_cld_config(repo, f"[broker.server]\nport = {port}\n")
        with pytest.raises(Denied) as excinfo:
            graphql.resolve_graphql_config(str(repo))
        assert "server.port" in str(excinfo.value)

    @pytest.mark.parametrize("port", ["80;x", "8000 -p 22:22", "8 0", "٨٠", "0x50", "1e3"],
                             ids=["semicolon", "extra-flag", "space", "arabic-digits", "hex", "float"])
    def test_a_legacy_port_that_is_not_a_decimal_string_is_refused(self, repo, port):
        _write_cld_config(repo, f'graphql_port = "{port}"\n')
        with pytest.raises(Denied) as excinfo:
            graphql.resolve_graphql_config(str(repo))
        assert "graphql_port" in str(excinfo.value)

    @pytest.mark.parametrize("body", ['[broker.server]\nport = {port}\n', 'graphql_port = "{port}"\n',
                                      "graphql_port = {port}\n"],
                             ids=["broker-table", "legacy-quoted", "legacy-unquoted"])
    @pytest.mark.parametrize("port", ["1", "8000", "65535"])
    def test_ports_in_range_are_accepted(self, repo, body, port):
        _write_cld_config(repo, body.format(port=port))
        assert graphql.resolve_graphql_config(str(repo)).port == int(port)

    def test_a_bad_tests_section_does_not_block_server_settings(self, repo):
        _write_cld_config(repo, '[broker.tests]\nmax_runtime = "soon"\n[broker.server]\nport = 9000\n')
        assert graphql.resolve_graphql_config(str(repo)).port == 9000

    def test_base_warnings_are_not_printed_again(self, repo, capsys):
        """The core already reports base warnings for the request (design 7.1)."""
        _write_cld_config(repo, "[broker]\nmystery = 1\n[broker.server]\nstrange = 2\n")
        graphql.resolve_graphql_config(str(repo))
        err = capsys.readouterr().err
        assert "mystery" not in err
        assert "strange" in err

    def test_a_bad_tests_section_does_not_block_status(self, repo, monkeypatch):
        _write_cld_config(repo, '[broker.tests]\nmax_runtime = "soon"\n')
        monkeypatch.setattr(graphql, "sweep_gql_orphans", lambda *args, **kwargs: None)
        monkeypatch.setattr(graphql.host, "capture", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, b""))
        assert graphql.do_graphql_status(_request(str(repo))) == 0

    def test_a_bad_tests_section_does_not_block_start(self, repo, docker_log):
        _write_cld_config(repo, '[broker.tests]\nmax_runtime = "soon"\n[broker.server]\ncommand = "serve"\n')
        (repo / ".env").write_text("A=1\n")
        read = secrets.resolve_secrets_env_file(str(repo))
        assert graphql.do_graphql_start(_request(str(repo), session="t.x", revision="rev", secrets_=read)) == 0

    def test_start_env_carries_timezone_and_install_args(self, repo, docker_log):
        _write_cld_config(repo, """
[broker]
timezone = "Europe/Prague"
install_args = ["--only", "main"]

[broker.server]
command = "serve"
""")
        (repo / ".env").write_text("A=1\n")
        read = secrets.resolve_secrets_env_file(str(repo))
        graphql.do_graphql_start(_request(str(repo), session="t.x", revision="rev", secrets_=read))
        args = docker_log.read_text().splitlines()
        assert "TZ=Europe/Prague" in args
        assert "POETRY_INSTALL_ARGS=--only main" in args

    def test_no_command_denial_carries_the_note(self, repo, monkeypatch):
        _write_cld_config(repo, '[broker.server]\nnote = "needs MariaDB"\n')
        monkeypatch.setattr(graphql, "sweep_gql_orphans", lambda *args, **kwargs: None)
        with pytest.raises(Denied) as excinfo:
            graphql.do_graphql_start(_request(str(repo), session="t.x", revision="rev", secrets_=_NO_SECRETS))
        err = str(excinfo.value)
        assert f"no server command for {repo}" in err
        assert err.endswith(": needs MariaDB")

    def test_a_bad_health_path_stops_local_before_any_request(self, repo, monkeypatch):
        _write_cld_config(repo, 'graphql_health_path = "//evil.example/x"\n')
        monkeypatch.setattr(graphql, "http_post", lambda *args: pytest.fail("a request was sent"))
        with pytest.raises(Denied):
            graphql.resolve_target(_request(str(repo), secrets_=_NO_SECRETS), "local")

    @pytest.mark.parametrize(
        "path,url",
        [("/graphql", "http://127.0.0.1:9/graphql"), ("/h?a=1#frag", "http://127.0.0.1:9/h?a=1"),
         ("//evil.example/x", "http://127.0.0.1:9/x"), ("@evil.example/x", "http://127.0.0.1:9/@evil.example/x"),
         ("http://evil.example/x", "http://127.0.0.1:9/x")],
        ids=["plain", "query-kept-fragment-dropped", "authority-ignored", "userinfo-is-path", "url-ignored"],
    )
    def test_the_url_keeps_its_host_whatever_the_path_is(self, path, url):
        assert graphql.local_url("127.0.0.1:9", path) == url


class TestGraphqlFailureMessages:
    """A failed request never prints the URL an alias resolved to: it can carry userinfo from the .env."""

    ALIAS_URL = "https://deploy:hunter2@api.example/graphql"

    def _query(self, target: str) -> int:
        return graphql.do_graphql_query(_request("/repo"), target, "{ __typename }")

    @pytest.mark.parametrize("target,shown", [("prod", "'prod'"), ("local", "'local'"),
                                              ("https://u:pw@dev.example:8443/g?x=1", "'https://dev.example'")],
                             ids=["alias", "local", "raw-url"])
    def test_connection_failure_names_the_target_without_userinfo(self, monkeypatch, target, shown):
        monkeypatch.setattr(graphql, "resolve_target", lambda req, t: (self.ALIAS_URL, "", ""))
        monkeypatch.setattr(graphql, "http_post", lambda *args: None)
        with pytest.raises(Denied) as excinfo:
            self._query(target)
        err = str(excinfo.value)
        assert f"graphql request to {shown} failed (connection error)" in err
        assert not any(secret in err for secret in ("hunter2", "deploy", "api.example", "pw@"))

    @pytest.mark.parametrize("url", ["https://deploy:hunter2@127.0.0.1:1/graphql",
                                     "https://deploy:hunter2@127.0.0.1:notaport/x", "gopher://deploy:hunter2@127.0.0.1/x"],
                             ids=["refused", "bad-port", "bad-scheme"])
    def test_transport_error_text_never_quotes_the_url(self, capsys, url):
        assert graphql.http_post(url, b"{}", {}, 2) is None
        err = capsys.readouterr().err
        assert err.startswith("[cld-broker] graphql request failed: ")
        assert not any(secret in err for secret in ("hunter2", "deploy", "notaport", "gopher"))


class TestGraphqlSweepRoute:
    """`graphql sweep` is the host-only op `cld-brokerctl.sh graphql-sweep` runs, so a repo whose
    store fails the host jj guard is not touched by it."""

    @pytest.fixture
    def run(self, tmp_path, monkeypatch, conf):
        conf["REQUEST_LOG"] = str(tmp_path / "requests.log")
        monkeypatch.setattr(core, "REGISTRY", {"graphql": graphql.ACTION[0]})
        monkeypatch.setenv("FAKE_JJ_LOG", str(tmp_path / "jj.log"))
        monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.log"))
        _fakebin(tmp_path, monkeypatch, jj=_FAKE_JJ_VERSION + 'printf "%s\\n" "$*" >> "$FAKE_JJ_LOG"\n', docker="""
case "$1" in
  ps) echo cld_gql_cld_gone ;;
  inspect)
    case "$*" in
      *org.cld.gql-session*) echo cld_gone ;;
      *org.cld.gql-repo*) echo "$FAKE_GQL_REPO" ;;
      *) exit 1 ;;
    esac ;;
  rm) echo "$*" >> "$FAKE_DOCKER_LOG" ;;
esac
""")
        monkeypatch.setenv("FAKE_GQL_REPO", str(tmp_path / "repo"))

        def go(repo: Path) -> int:
            return core.handle(["-C", str(repo), "graphql", "sweep"], {}, io.BytesIO(b""))
        return go

    def test_reaps_and_forgets_through_the_guarded_jj(self, tmp_path, repo, run, capsys):
        assert run(repo) == 0
        assert "reaping orphaned graphql server cld_gql_cld_gone (session cld_gone gone)" in capsys.readouterr().out
        assert (tmp_path / "docker.log").read_text() == "rm -f cld_gql_cld_gone\n"
        assert (tmp_path / "jj.log").read_text().splitlines() == [
            f"-R {repo} --ignore-working-copy workspace forget gql-cld_gone"]

    def test_a_refused_store_is_reaped_but_never_given_to_jj(self, tmp_path, repo, run, capsys):
        _break_commondir_redirect(repo)
        assert run(repo) == 0
        err = capsys.readouterr().err
        assert (tmp_path / "docker.log").exists()
        assert "workspace gql-cld_gone not forgotten: denied: " in err
        assert not (tmp_path / "jj.log").exists()

    def test_the_default_sweep_is_silent(self, monkeypatch, capsys):
        monkeypatch.setattr(host, "capture", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, b""))
        graphql.sweep_gql_orphans()
        assert capsys.readouterr().out == ""


class TestGraphqlStartLeftover:
    """A stopped server left by an earlier start is cleaned up in the repo it was started for."""

    def test_the_workspace_is_forgotten_in_the_label_repo(self, tmp_path, monkeypatch):
        forgotten = []
        monkeypatch.setattr(graphql, "sweep_gql_orphans", lambda *args, **kwargs: None)
        monkeypatch.setattr(graphql, "resolve_graphql_config",
                            lambda repo: graphql.GraphqlConfig("serve", 8000, "/graphql"))
        monkeypatch.setattr(graphql.store, "forget_workspace", lambda repo, workspace: forgotten.append((repo, workspace)))
        monkeypatch.setattr(graphql.host, "label", lambda container, key: "/repos/a")
        monkeypatch.setattr(graphql.host, "rm_container", lambda name: None)
        monkeypatch.setattr(graphql, "resolve_graphql_bind", lambda: "127.0.0.1")
        monkeypatch.setattr(graphql.host, "out_strict",
                            lambda *argv, **kwargs: "false" if "{{.State.Running}}" in argv else "")
        _fakebin(tmp_path, monkeypatch, docker="exit 0\n")
        with pytest.raises(Denied):
            graphql.do_graphql_start(_request("/repos/b", session="t.x", revision="rev", secrets_=_NO_SECRETS))
        assert forgotten == [("/repos/a", "gql-t.x")]


class TestGraphqlSecretMounts:
    """graphql start mounts only the broker's staged copy of `.env`, never the source."""

    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    def test_graphql_start_mounts_only_the_copy(self, repo, stage, docker_log):
        _write_cld_config(repo, 'graphql_command = "serve"\n')
        (repo / ".env").write_text("A=1\n")
        read = secrets.resolve_secrets_env_file(str(repo))
        graphql.do_graphql_start(_request(str(repo), session="t.x", revision="rev", secrets_=read))
        args = docker_log.read_text().splitlines()
        mount = next(spec for spec in _mount_specs(args) if "dst=/secrets/.env" in spec)
        copy = Path(mount.split(",")[1].removeprefix("src="))
        assert mount == f"type=bind,src={copy},dst=/secrets/.env,readonly"
        assert copy.parent == stage
        assert _mode(copy) == 0o600
        assert not any(str(repo / ".env") in arg for arg in args)

    def test_graphql_start_refuses_a_symlinked_env_before_docker_run(self, repo, tmp_path, docker_log):
        _write_cld_config(repo, 'graphql_command = "serve"\n')
        (tmp_path / "outside.env").write_text("A=1\n")
        (repo / ".env").symlink_to(tmp_path / "outside.env")
        with pytest.raises(Denied) as excinfo:
            secrets.resolve_secrets_env_file(str(repo))
        assert "denied: secrets file" in str(excinfo.value)
        assert not docker_log.exists()


class TestGraphqlStoreRefusal:
    """A refused store stops graphql start before docker run."""

    def test_refused_before_docker_run(self, repo, stage, docker_log):
        _write_cld_config(repo, 'graphql_command = "serve"\n')
        (repo / ".git" / "commondir").write_text("../elsewhere")
        read = secrets.resolve_secrets_env_file(str(repo))
        with pytest.raises(Denied):
            graphql.do_graphql_start(_request(str(repo), session="t.x", revision="rev", secrets_=read))
        assert not docker_log.exists()

