"""graphql action cases (migrated from tests/test_broker_script.py; design section 6.5)."""

from __future__ import annotations

import base64
import errno
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import pytest

from cld import docker as cld_docker
from cld_broker import caller, contract, core, host, output, runner, secrets, store
from cld_broker.contract import BadRequest, Denied
from tests.broker_fakes import (  # noqa: F401 -- fixtures become visible to pytest here
    LegacyBroker, _FAKE_JJ_VERSION, _fakebin, _make_store, _mode, _mount_specs,
    _parse_mounts, _real_host_jj_version, _refused, _secrets_at, _write_cld_config,
    _write_registry, conf, host_jj_version, repo, runner_image_jj, stage,
)
from tests.conftest import forge_commit_graph_parent

BROKER_PY = Path(__file__).resolve().parent.parent / "broker" / "cld-broker.py"
broker = LegacyBroker("cld_broker.actions.graphql")


def _exit_code(excinfo) -> int:
    return excinfo.value.code


@pytest.fixture
def docker_log(tmp_path, monkeypatch) -> Path:
    """Fake docker for `graphql start`: the argv of its `docker run` lands in the returned file."""
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setattr(broker, "sweep_gql_orphans", lambda: None)
    monkeypatch.setattr(broker, "do_graphql_status", lambda scope, tip: None)
    monkeypatch.setattr(broker, "_probe", lambda url, timeout: True)
    monkeypatch.setattr(broker, "_venv_cache_args", lambda repo, image: [])
    broker.CONF["GRAPHQL_BIND"] = "127.0.0.1"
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
    def test_allowlist_decision(self, url, allowed, capsys):
        if allowed:
            broker.check_url_allowlisted(url)
            return
        with pytest.raises(SystemExit) as excinfo:
            broker.check_url_allowlisted(url)
        assert _exit_code(excinfo) != 0
        assert "denied" in capsys.readouterr().err

    def test_userinfo_bypass_resolves_to_real_host_not_allowlisted_prefix(self, capsys):
        """Regression pin for the exact C1 bug: prove the denial names the real
        connect target (evil.com), not the allowlisted-looking prefix."""
        with pytest.raises(SystemExit):
            broker.check_url_allowlisted("http://allowed.example:80@evil.com/")
        err = capsys.readouterr().err
        assert "evil.com" in err
        assert "allowed.example" not in err.split("not in")[0]


class TestGraphqlEndpoints:
    """M2: do_graphql_endpoints must return cleanly (no output) for a secrets
    file with zero CLD_GRAPHQL_URL_* aliases, or none at all."""

    def _endpoints(self, monkeypatch, secrets: Path, capsys) -> str:
        monkeypatch.setattr(broker, "resolve_secrets_env_file", lambda repo, stage: _secrets_at(secrets))
        broker.do_graphql_endpoints(broker.Scope("a.t1.test", "/repo"))
        return capsys.readouterr().out

    def test_empty_aliases_returns_cleanly(self, tmp_path, monkeypatch, capsys):
        secrets = tmp_path / ".env"
        secrets.write_text("SOME_OTHER_VAR=1\n")
        assert self._endpoints(monkeypatch, secrets, capsys) == ""

    def test_missing_secrets_file_returns_cleanly(self, tmp_path, monkeypatch, capsys):
        assert self._endpoints(monkeypatch, tmp_path / "does-not-exist.env", capsys) == ""

    def test_lists_configured_aliases(self, tmp_path, monkeypatch, capsys):
        secrets = tmp_path / ".env"
        secrets.write_text(
            "CLD_GRAPHQL_URL_DEV=http://dev.internal/graphql\n"
            "CLD_GRAPHQL_URL_STAGING_EU=http://staging.internal/graphql\n"
        )
        assert set(self._endpoints(monkeypatch, secrets, capsys).split()) == {"dev", "staging-eu"}


class TestResolveTargetAlias:
    def test_alias_url_and_credentials_come_from_the_env_file(self, tmp_path, monkeypatch):
        secrets = tmp_path / ".env"
        secrets.write_text(
            "CLD_GRAPHQL_URL_STAGING_EU=https://staging/graphql\n"
            "CLD_GRAPHQL_AUTH_STAGING_EU='Bearer abc'\n"
            'CLD_GRAPHQL_COOKIE_STAGING_EU="session=1; x=2"\n'
        )
        monkeypatch.setattr(broker, "resolve_secrets_env_file", lambda repo, stage: _secrets_at(secrets))
        ctx = broker.Scope("a.t1.test", "/repo")
        assert broker.resolve_target(ctx, "staging-eu") == ("https://staging/graphql", "Bearer abc", "session=1; x=2")

    def test_unknown_alias_denied(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(broker, "resolve_secrets_env_file",
                            lambda repo, stage: _secrets_at(tmp_path / ".env"))
        with pytest.raises(SystemExit) as excinfo:
            broker.resolve_target(broker.Scope("a.t1.test", "/repo"), "nope")
        assert _exit_code(excinfo) == 3
        assert "CLD_GRAPHQL_URL_NOPE" in capsys.readouterr().err


class TestResolveTargetLocal:
    """`local` is the session's own server, found via `docker port`; the
    operator's CLD_GRAPHQL_AUTH_LOCAL / CLD_GRAPHQL_COOKIE_LOCAL from the
    repo's .env ride along, so a signed-in query works without the container
    ever holding the credential."""

    @pytest.fixture(autouse=True)
    def fakebin(self, tmp_path, monkeypatch):
        monkeypatch.setattr(broker, "resolve_graphql_config", lambda repo: broker.GraphqlConfig("serve", "8000", "/graphql"))
        return _fakebin(tmp_path, monkeypatch, docker='[ "$1" = port ] && echo "172.17.0.1:32768"\n')

    def _resolve(self, monkeypatch, secrets: Path) -> tuple[str, str, str]:
        monkeypatch.setattr(broker, "resolve_secrets_env_file", lambda repo, stage: _secrets_at(secrets))
        return broker.resolve_target(broker.Scope("a.t1.test", "/repo"), "local")

    def test_credentials_come_from_the_env_file(self, tmp_path, monkeypatch):
        secrets = tmp_path / ".env"
        secrets.write_text("CLD_GRAPHQL_AUTH_LOCAL='Bearer abc'\nCLD_GRAPHQL_COOKIE_LOCAL=sid=1\n")
        assert self._resolve(monkeypatch, secrets) == ("http://172.17.0.1:32768/graphql", "Bearer abc", "sid=1")

    def test_anonymous_without_credentials(self, tmp_path, monkeypatch):
        assert self._resolve(monkeypatch, tmp_path / "missing.env") == ("http://172.17.0.1:32768/graphql", "", "")


class TestGraphqlStatusStale:
    """M5: do_graphql_status's 6th field (stale) compares the container's own
    served revision (REVISION env) against the session's current jj tip, as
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

    def _status(self, monkeypatch, tmp_path, capsys, **env) -> list:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        tip = broker.LabelCaller("a.t1.test", "task-agent", str(tmp_path)).revision(str(tmp_path))
        broker.do_graphql_status(broker.Scope("a.t1.test", str(tmp_path)), tip)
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
        monkeypatch.setattr(broker, "sweep_gql_orphans", lambda: None)
        monkeypatch.setattr(broker, "resolve_graphql_context", lambda repo: (
            broker.Secrets("/none/.env", ".", None, None), broker.GraphqlConfig("serve", "8000", "/graphql")))
        monkeypatch.setattr(broker, "do_graphql_status", lambda scope, tip: print("STATUS_CALLED"))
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
        broker.do_graphql_start(broker.Scope("t.x", repo), "rev", "")

    def test_cross_repo_reuse_refused_naming_the_running_repo(self, monkeypatch, capsys):
        with pytest.raises(SystemExit) as excinfo:
            self._start(monkeypatch, repo="/repos/b", gql_repo="/repos/a")
        assert _exit_code(excinfo) == 3
        out, err = capsys.readouterr()
        assert "denied" in err
        assert "/repos/a" in err
        assert "graphql stop" in err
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

    def _logs(self, tmp_path, monkeypatch, exists: bool) -> None:
        _fakebin(tmp_path, monkeypatch, docker=f"""
case "$1" in
  inspect) exit {0 if exists else 1} ;;
  logs) echo "server line" ;;
esac
""")
        broker.action_graphql(broker.CliCaller("a.t1.test", "/repo", "@"), ["logs", "5"])

    def test_no_server(self, tmp_path, monkeypatch, capsys):
        with pytest.raises(SystemExit) as excinfo:
            self._logs(tmp_path, monkeypatch, exists=False)
        assert _exit_code(excinfo) == 3
        out, err = capsys.readouterr()
        assert "no graphql server for a.t1.test" in err
        assert out == ""

    def test_running_server(self, tmp_path, monkeypatch, capsysbinary):
        with pytest.raises(SystemExit) as excinfo:
            self._logs(tmp_path, monkeypatch, exists=True)
        assert _exit_code(excinfo) == 0
        assert capsysbinary.readouterr().out == b"server line"


class TestGraphqlQuery:
    """do_graphql_query builds the body with json.dumps and returns the
    response body followed by a newline; a non-2xx status exits 1."""

    @pytest.fixture
    def sent(self, monkeypatch):
        sent = {}

        def fake_post(url, body, headers, timeout):
            sent.update(url=url, body=body, headers=headers)
            return sent.get("status", 200), body

        monkeypatch.setattr(broker, "resolve_target", lambda scope, target: ("http://stub/graphql", "Bearer t", ""))
        monkeypatch.setattr(broker, "http_post", fake_post)
        return sent

    def _query(self, query="{ __typename }", variables=""):
        broker.do_graphql_query(broker.Scope("a.t1.test", "/repo"), "local", query, variables)

    def test_body_reaches_the_request_and_response_is_returned(self, sent, capsys):
        self._query()
        out = capsys.readouterr().out
        assert out.endswith("\n")
        assert json.loads(out) == {"query": "{ __typename }", "variables": {}}
        assert sent["headers"] == {"Content-Type": "application/json", "Authorization": "Bearer t"}

    def test_variables_are_merged_into_the_body(self, sent, capsys):
        self._query("query T($n: String!) { __type(name: $n) { name } }", '{"n": "Query"}')
        assert json.loads(capsys.readouterr().out)["variables"] == {"n": "Query"}

    def test_malformed_variables_denied(self, sent, capsys):
        with pytest.raises(SystemExit) as excinfo:
            self._query(variables="{nope")
        assert _exit_code(excinfo) == 2
        assert "malformed variables JSON" in capsys.readouterr().err

    def test_non_2xx_exits_1_after_printing_the_body(self, sent, capsys):
        sent["status"] = 502
        with pytest.raises(SystemExit) as excinfo:
            self._query()
        assert _exit_code(excinfo) == 1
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
        assert broker.http_post(f"http://{address}{path}", b"{}", {}, 5) == (status, b"reply:{}")
        assert seen["path"] == path

    def test_userinfo_becomes_basic_auth(self, server):
        address, seen = server
        broker.http_post(f"http://user:p%40ss@{address}/graphql", b"{}", {}, 5)
        assert seen["auth"] == "Basic " + base64.b64encode(b"user:p@ss").decode()

    def test_transport_failure_is_none(self, capsys):
        assert broker.http_post("http://127.0.0.1:1/graphql", b"{}", {}, 5) is None
        assert "graphql request failed" in capsys.readouterr().err


class TestAliasNoFollow:
    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    @pytest.fixture
    def scope(self, repo) -> "broker.Scope":
        return broker.Scope("a.t1.test", str(repo))

    @pytest.fixture
    def symlinked_env(self, repo, tmp_path) -> Path:
        (tmp_path / "outside.env").write_text("CLD_GRAPHQL_URL_DEV=http://stolen/graphql\n")
        (repo / ".env").symlink_to(tmp_path / "outside.env")
        return repo / ".env"

    def test_alias_query_reads_a_regular_env_without_staging_it(self, repo, scope, stage):
        (repo / ".env").write_text("CLD_GRAPHQL_URL_DEV=https://dev/graphql\nCLD_GRAPHQL_AUTH_DEV='Bearer abc'\n")
        assert broker.resolve_target(scope, "dev") == ("https://dev/graphql", "Bearer abc", "")
        assert not stage.exists()

    @pytest.mark.parametrize("target", ["dev", "local"], ids=["alias", "local"])
    def test_symlinked_env_denied_naming_the_source(self, tmp_path, scope, symlinked_env, monkeypatch, capsys, target):
        monkeypatch.setattr(broker, "resolve_graphql_config", lambda repo: broker.GraphqlConfig("serve", "8000", "/graphql"))
        _fakebin(tmp_path, monkeypatch, docker='[ "$1" = port ] && echo "172.17.0.1:32768"\n')
        with pytest.raises(SystemExit) as excinfo:
            broker.resolve_target(scope, target)
        assert _exit_code(excinfo) == 3
        assert f"denied: secrets file {symlinked_env}: symlink at .env" in capsys.readouterr().err

    def test_endpoints_denied_for_a_symlinked_env(self, scope, symlinked_env, capsys):
        with pytest.raises(SystemExit) as excinfo:
            broker.do_graphql_endpoints(scope)
        assert _exit_code(excinfo) == 3
        captured = capsys.readouterr()
        assert captured.out == ""
        assert f"denied: secrets file {symlinked_env}: symlink at .env" in captured.err

    def test_endpoints_lists_aliases_of_a_regular_env(self, repo, scope, capsys):
        (repo / ".env").write_text("CLD_GRAPHQL_URL_STAGING_EU=https://s/graphql\n")
        broker.do_graphql_endpoints(scope)
        assert capsys.readouterr().out == "staging-eu\n"

    def test_endpoints_denied_for_a_symlinked_pyproject_dir(self, repo, scope, tmp_path, capsys):
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / ".env").write_text("CLD_GRAPHQL_URL_DEV=http://stolen/graphql\n")
        (repo / "api").symlink_to(tmp_path / "outside")
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").write_text('pyproject_dir = "api"\n')
        with pytest.raises(SystemExit) as excinfo:
            broker.do_graphql_endpoints(scope)
        assert _exit_code(excinfo) == 3
        assert f"denied: secrets file {repo}/api/.env: " in capsys.readouterr().err

    def test_fifo_env_denied_without_blocking(self, repo, scope):
        os.mkfifo(repo / ".env")
        outcome = []

        def run() -> None:
            try:
                broker.resolve_target(scope, "dev")
            except SystemExit as e:
                outcome.append(e.code)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(5)
        assert outcome == [3]


class TestGraphqlConfigChecks:
    """graphql_port and graphql_health_path are written by the agent and end up in a URL, `-p`,
    `docker port` and an env var. A health path that is not a plain path could move the URL to
    another host, where `local` would send the alias credentials."""

    @pytest.mark.parametrize("path", ["graphql", "//evil.example/graphql", "http://evil.example/x", "@evil.example",
                                      ":80/x", "evil.example/x", "?x=1"],
                             ids=["no-slash", "authority", "absolute-url", "userinfo", "port", "host", "query-only"])
    def test_health_path_must_be_a_path_from_the_root(self, repo, capsys, path):
        _write_cld_config(repo, f'graphql_health_path = "{path}"\n')
        with pytest.raises(SystemExit) as excinfo:
            broker.resolve_graphql_config(str(repo))
        assert _exit_code(excinfo) == 3
        assert "graphql_health_path" in capsys.readouterr().err

    @pytest.mark.parametrize("path", ["/graphql", "/", "/a/b?x=1", "/health/"])
    def test_plain_health_paths_are_accepted(self, repo, path):
        _write_cld_config(repo, f'graphql_health_path = "{path}"\n')
        assert broker.resolve_graphql_config(str(repo)).health_path == path

    @pytest.mark.parametrize("port", ["0", "65536", "-1", "80;x", "8000 -p 22:22", "8 0", "\u0668\u0660", "0x50", "1e3"],
                             ids=["zero", "too-big", "negative", "semicolon", "extra-flag", "space", "arabic-digits",
                                  "hex", "float"])
    def test_port_must_be_a_number_in_range(self, repo, capsys, port):
        _write_cld_config(repo, f'graphql_port = "{port}"\n')
        with pytest.raises(SystemExit) as excinfo:
            broker.resolve_graphql_config(str(repo))
        assert _exit_code(excinfo) == 3
        assert "graphql_port" in capsys.readouterr().err

    @pytest.mark.parametrize("port", ["1", "8000", "65535"])
    def test_ports_in_range_are_accepted(self, repo, port):
        _write_cld_config(repo, f'graphql_port = "{port}"\n')
        assert broker.resolve_graphql_config(str(repo)).port == port

    def test_a_bad_health_path_stops_local_before_any_request(self, repo, monkeypatch, capsys):
        _write_cld_config(repo, 'graphql_health_path = "//evil.example/x"\n')
        monkeypatch.setattr(broker, "http_post", lambda *args: pytest.fail("a request was sent"))
        with pytest.raises(SystemExit) as excinfo:
            broker.resolve_target(broker.Scope("a.t1.test", str(repo)), "local")
        assert _exit_code(excinfo) == 3

    @pytest.mark.parametrize(
        "path,url",
        [("/graphql", "http://127.0.0.1:9/graphql"), ("/h?a=1#frag", "http://127.0.0.1:9/h?a=1"),
         ("//evil.example/x", "http://127.0.0.1:9/x"), ("@evil.example/x", "http://127.0.0.1:9/@evil.example/x"),
         ("http://evil.example/x", "http://127.0.0.1:9/x")],
        ids=["plain", "query-kept-fragment-dropped", "authority-ignored", "userinfo-is-path", "url-ignored"],
    )
    def test_the_url_keeps_its_host_whatever_the_path_is(self, path, url):
        assert broker.local_url("127.0.0.1:9", path) == url


class TestGraphqlFailureMessages:
    """A failed request never prints the URL an alias resolved to: it can carry userinfo from the .env."""

    ALIAS_URL = "https://deploy:hunter2@api.example/graphql"

    def _query(self, monkeypatch, target: str, url: str) -> None:
        monkeypatch.setattr(broker, "resolve_target", lambda scope, t: (url, "", ""))
        broker.do_graphql_query(broker.Scope("a.t1.test", "/repo"), target, "{ __typename }")

    @pytest.mark.parametrize("target,shown", [("prod", "'prod'"), ("local", "'local'"),
                                              ("https://u:pw@dev.example:8443/g?x=1", "'https://dev.example'")],
                             ids=["alias", "local", "raw-url"])
    def test_connection_failure_names_the_target_without_userinfo(self, monkeypatch, capsys, target, shown):
        monkeypatch.setattr(broker, "http_post", lambda *args: None)
        with pytest.raises(SystemExit) as excinfo:
            self._query(monkeypatch, target, self.ALIAS_URL)
        assert _exit_code(excinfo) == 3
        err = capsys.readouterr().err
        assert f"graphql request to {shown} failed (connection error)" in err
        assert not any(secret in err for secret in ("hunter2", "deploy", "api.example", "pw@"))

    @pytest.mark.parametrize("url", ["https://deploy:hunter2@127.0.0.1:1/graphql",
                                     "https://deploy:hunter2@127.0.0.1:notaport/x", "gopher://deploy:hunter2@127.0.0.1/x"],
                             ids=["refused", "bad-port", "bad-scheme"])
    def test_transport_error_text_never_quotes_the_url(self, capsys, url):
        assert broker.http_post(url, b"{}", {}, 2) is None
        err = capsys.readouterr().err
        assert err.startswith("[cld-broker] graphql request failed: ")
        assert not any(secret in err for secret in ("hunter2", "deploy", "notaport", "gopher"))


class TestGraphqlSweepRoute:
    """`cld-brokerctl.sh graphql-sweep` runs the broker's own sweep, so a repo whose store fails the
    host jj guard is not touched by it."""

    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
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

        def go(repo: Path) -> subprocess.CompletedProcess:
            env = dict(os.environ, CLD_BROKER_CONF="/nonexistent", FAKE_GQL_REPO=str(repo))
            env.pop("SSH_ORIGINAL_COMMAND", None)
            return subprocess.run([sys.executable, str(BROKER_PY), "graphql-sweep"], capture_output=True, text=True,
                                  env=env, cwd=tmp_path)
        return go

    def test_reaps_and_forgets_through_the_guarded_jj(self, tmp_path, repo, run):
        result = run(repo)
        assert result.returncode == 0, result.stderr
        assert "reaping orphaned graphql server cld_gql_cld_gone (session cld_gone gone)" in result.stdout
        assert (tmp_path / "docker.log").read_text() == "rm -f cld_gql_cld_gone\n"
        assert (tmp_path / "jj.log").read_text().splitlines() == [
            f"-R {repo} --ignore-working-copy workspace forget gql-cld_gone"]

    def test_a_refused_store_is_reaped_but_never_given_to_jj(self, tmp_path, repo, run):
        _break_commondir_redirect(repo)
        result = run(repo)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "docker.log").exists()
        assert "workspace gql-cld_gone not forgotten: denied: " in result.stderr
        assert not (tmp_path / "jj.log").exists()

    def test_the_default_sweep_is_silent(self, monkeypatch, capsys):
        monkeypatch.setattr(broker, "_capture", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, b""))
        broker.sweep_gql_orphans()
        assert capsys.readouterr().out == ""


class TestGraphqlStartLeftover:
    """A stopped server left by an earlier start is cleaned up in the repo it was started for."""

    def test_the_workspace_is_forgotten_in_the_label_repo(self, tmp_path, monkeypatch):
        forgotten = []
        monkeypatch.setattr(broker, "sweep_gql_orphans", lambda: None)
        monkeypatch.setattr(broker, "resolve_graphql_context", lambda repo: (
            broker.Secrets("/none/.env", ".", None, None), broker.GraphqlConfig("serve", "8000", "/graphql")))
        monkeypatch.setattr(broker, "_forget_workspace", lambda repo, workspace: forgotten.append((repo, workspace)))
        monkeypatch.setattr(broker, "_label", lambda container, key: "/repos/a")
        monkeypatch.setattr(broker, "_rm_container", lambda name: None)
        monkeypatch.setattr(broker, "resolve_graphql_bind", lambda: "127.0.0.1")
        monkeypatch.setattr(broker, "_out_strict", lambda *argv, **kwargs: "false" if "{{.State.Running}}" in argv else "")
        _fakebin(tmp_path, monkeypatch, docker="exit 0\n")
        with pytest.raises(SystemExit):
            broker.do_graphql_start(broker.Scope("t.x", "/repos/b"), "rev", "")
        assert forgotten == [("/repos/a", "gql-t.x")]


class TestGraphqlSecretMounts:
    """graphql start mounts only the broker's staged copy of `.env`, never the source."""

    @pytest.fixture(autouse=True)
    def _stage(self, stage):
        return stage

    def test_graphql_start_mounts_only_the_copy(self, repo, stage, docker_log):
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").write_text('graphql_command = "serve"\n')
        (repo / ".env").write_text("A=1\n")
        broker.do_graphql_start(broker.Scope("t.x", str(repo)), "rev", "")
        args = docker_log.read_text().splitlines()
        mount = next(spec for spec in _mount_specs(args) if "dst=/secrets/.env" in spec)
        copy = Path(mount.split(",")[1].removeprefix("src="))
        assert mount == f"type=bind,src={copy},dst=/secrets/.env,readonly"
        assert copy.parent == stage
        assert _mode(copy) == 0o600
        assert not any(str(repo / ".env") in arg for arg in args)

    def test_graphql_start_refuses_a_symlinked_env_before_docker_run(self, repo, tmp_path, docker_log):
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").write_text('graphql_command = "serve"\n')
        (tmp_path / "outside.env").write_text("A=1\n")
        (repo / ".env").symlink_to(tmp_path / "outside.env")
        with pytest.raises(Denied) as excinfo:
            broker.do_graphql_start(broker.Scope("t.x", str(repo)), "rev", "")
        assert "denied: secrets file" in str(excinfo.value)
        assert not docker_log.exists()


class TestGraphqlStoreRefusal:
    """A refused store stops graphql start before docker run."""

    def test_refused_before_docker_run(self, repo, stage, docker_log):
        (repo / ".cld").mkdir()
        (repo / ".cld" / "config.toml").write_text('graphql_command = "serve"\n')
        (repo / ".git" / "commondir").write_text("../elsewhere")
        with pytest.raises(Denied):
            broker.do_graphql_start(broker.Scope("t.x", str(repo)), "rev", "")
        assert not docker_log.exists()
