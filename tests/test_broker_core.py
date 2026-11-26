"""Broker core cases 1-6, written from docs/design-broker-core.md section 6.2."""

import io
import json
import sys
from pathlib import Path

import pytest

from cld_broker import actions, caller, contract, core, host, output
from cld_broker.caller import ContainerState

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})
TICKET_ONLY = frozenset({"ticket"})
HOST_ONLY = frozenset({"host"})
TICKET_AND_HOST = frozenset({"ticket", "host"})

_ACTIONS_DIR = Path(__file__).resolve().parent.parent / "broker" / "cld_broker" / "actions"
_BANNED = (
    "sys.exit(",
    "os.exec",
    "os.chdir(",
    "os.environ[",
    "os.environ.update(",
    "os.environ.pop(",
)


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[contract.Request] = []

    def __call__(self, req: contract.Request) -> int:
        self.requests.append(req)
        return 0


def _body(action: str, *args: str, repo: str = "") -> dict:
    return {"v": 1, "action": action, "repo": repo, "args": list(args)}


def _action(name: str, run, *, kinds: frozenset = ALL_KINDS, **op) -> contract.Action:
    return contract.Action(name, {"": contract.Op(run=run, kinds=kinds, **op)})


def _ssh(body: dict, session: str | None = "t.x") -> int:
    env = {"SSH_ORIGINAL_COMMAND": "request"}
    if session is not None:
        env["CLD_BROKER_SESSION"] = session
    return core.handle([], env, io.BytesIO(json.dumps(body).encode()))


def _exit_child(code: int) -> int:
    return output.run_child([sys.executable, "-c", f"import sys; sys.exit({code})"])


@pytest.fixture(autouse=True)
def broker_env(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "CONF", {
        "REQUEST_LOG": str(tmp_path / "requests.log"),
        "SECRETS_STAGE_DIR": str(tmp_path / "stage"),
        "VENV_CACHE_ROOT": "",
    })
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture(autouse=True)
def running_ticket(monkeypatch):
    monkeypatch.setattr(caller, "container_state",
                        lambda name: ContainerState(True, "ticket", "/repo"))


@pytest.fixture
def install(monkeypatch):
    def _install(*acts: contract.Action) -> None:
        monkeypatch.setattr(core, "REGISTRY", {a.name: a for a in acts})

    return _install


@pytest.fixture
def recorder() -> _Recorder:
    return _Recorder()


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    (path / ".jj").mkdir(parents=True)
    (path / ".git").mkdir()
    return path


def test_registry_is_pinned():
    """Case 1: the action/op table of design section 3.2 is the contract."""
    expected = {
        ("run-tests", ""): (ALL_KINDS, "mounted", "required", "read", True),
        ("tests", "status"): (ALL_KINDS, "optional", "none", "none", True),
        ("tests", "log"): (ALL_KINDS, "optional", "none", "none", False),
        ("tests", "wait"): (ALL_KINDS, "optional", "none", "none", False),
        ("tests", "cancel"): (ALL_KINDS, "optional", "none", "none", True),
        ("tests", "sweep"): (HOST_ONLY, "none", "none", "none", True),
        ("list-containers", ""): (ALL_KINDS, "none", "none", "none", True),
        ("list-repos", ""): (ALL_KINDS, "none", "none", "none", True),
        ("task-agent", "start"): (TICKET_AND_HOST, "registry", "none", "none", False),
        ("task-agent", "status"): (ALL_KINDS, "none", "none", "none", True),
        ("task-agent", "logs"): (ALL_KINDS, "none", "none", "none", False),
        ("task-agent", "shutdown"): (ALL_KINDS, "none", "none", "none", False),
        ("run", "start"): (TICKET_ONLY, "mounted", "none", "none", False),
        ("run", "status"): (TICKET_ONLY, "optional", "none", "none", True),
        ("run", "cancel"): (TICKET_ONLY, "optional", "none", "none", True),
        ("chain", "start"): (TICKET_ONLY, "mounted", "none", "none", False),
        ("chain", "status"): (TICKET_ONLY, "optional", "none", "none", True),
        ("chain", "cancel"): (TICKET_ONLY, "optional", "none", "none", True),
        ("graphql", "start"): (ALL_KINDS, "mounted", "required", "staged", True),
        ("graphql", "restart"): (ALL_KINDS, "mounted", "required", "staged", True),
        ("graphql", "stop"): (ALL_KINDS, "mounted", "none", "none", True),
        ("graphql", "status"): (ALL_KINDS, "mounted", "optional", "none", True),
        ("graphql", "logs"): (ALL_KINDS, "mounted", "none", "read", True),
        ("graphql", "query"): (ALL_KINDS, "mounted", "none", "read", True),
        ("graphql", "introspect"): (ALL_KINDS, "mounted", "none", "read", True),
        ("graphql", "endpoints"): (ALL_KINDS, "mounted", "none", "read", True),
        ("graphql", "sweep"): (HOST_ONLY, "none", "none", "none", True),
        ("config", ""): (ALL_KINDS, "mounted", "none", "read", True),
    }
    actual = {
        (name, op_name): (op.kinds, op.repo, op.revision, op.secrets, op.options is None)
        for name, action in actions.REGISTRY.items()
        for op_name, op in action.ops.items()
    }
    assert actual == expected


def test_identity_comes_from_sshd_not_the_request(install, recorder):
    """Case 2: the session comes from the sshd environment, never the body."""
    install(_action("demo", recorder))
    assert _ssh(_body("demo")) == 0
    assert [req.caller.name for req in recorder.requests] == ["t.x"]

    recorder.requests.clear()
    assert _ssh({**_body("demo"), "session": "t.other"}) == contract.EXIT_BAD_REQUEST
    assert recorder.requests == []


def test_checks_run_before_the_op(install, recorder, repo, monkeypatch):
    """Case 3: kind, revision and options are checked before the op runs."""
    install(_action("demo", recorder, kinds=TICKET_ONLY))
    monkeypatch.setattr(caller, "container_state",
                        lambda name: ContainerState(True, "task-agent", str(repo)))
    assert _ssh(_body("demo")) == contract.EXIT_DENIED

    install(_action("demo", recorder, kinds=HOST_ONLY,
                    repo="mounted", revision="required"))
    monkeypatch.setattr(caller.CliCaller, "revision", lambda self, repo: None)
    assert core.handle(["-C", str(repo), "demo"], {}, io.BytesIO(b"")) == contract.EXIT_DENIED

    install(_action("demo", recorder, options=contract.OptionSpec(values={"-n": "name"})))
    assert _ssh(_body("demo", "--force")) == contract.EXIT_BAD_REQUEST
    assert recorder.requests == []


def test_exit_code_scheme(install, capfd):
    """Case 4: child codes pass through, 80-83 are the broker's own."""
    install(_action("demo", lambda req: _exit_child(2)))
    assert _ssh(_body("demo")) == 2

    install(_action("demo", lambda req: _exit_child(81)))
    assert _ssh(_body("demo")) == contract.EXIT_RESERVED_CHILD
    assert "81" in capfd.readouterr().err

    assert _ssh(_body("nope")) == contract.EXIT_BAD_REQUEST

    def boom(req):
        raise RuntimeError("boom")

    install(_action("boom", boom))
    assert _ssh(_body("boom")) == contract.EXIT_BROKER_ERROR
    err = capfd.readouterr().err
    assert "internal error" in err
    assert "boom" not in err


def test_child_output_is_masked(install, repo, monkeypatch, capfd):
    """Case 5: a .env value is masked on the child's stdout and stderr."""
    (repo / ".env").write_text("DB_HOST=db-internal-host-9\n")
    monkeypatch.setattr(caller.CliCaller, "revision", lambda self, repo: "rev1")

    def run(req):
        return output.run_child([
            sys.executable, "-c",
            "import sys; print('db-internal-host-9'); "
            "print('db-internal-host-9', file=sys.stderr)",
        ])

    install(_action("demo", run, repo="mounted", revision="required", secrets="staged"))
    assert core.handle(["-C", str(repo), "demo"], {}, io.BytesIO(b"")) == 0
    out, err = capfd.readouterr()
    assert "db-internal-host-9" not in out + err
    assert "<redacted:env>" in out
    assert "<redacted:env>" in err


def test_actions_never_take_over_the_process():
    """Case 6: no action calls exit, exec, chdir or writes os.environ."""
    sources = list(_ACTIONS_DIR.rglob("*.py"))
    assert sources, f"no action sources under {_ACTIONS_DIR}"
    for path in sources:
        text = path.read_text()
        for token in _BANNED:
            assert token not in text, f"{path.relative_to(_ACTIONS_DIR)} contains {token}"
