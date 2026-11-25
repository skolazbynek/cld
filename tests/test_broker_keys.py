"""Broker key registration and sweep cases 7-8, from docs/design-broker-core.md 6.3."""

import os
import stat
import time
from pathlib import Path

import pytest

from cld import broker_keys
from cld.config import Config

OPERATOR_LINE = "ssh-ed25519 AAAAB3Nza operator@workstation"


def _managed(session: str, key: str = "AAAAmanaged") -> str:
    return (f'restrict,environment="CLD_BROKER_SESSION={session}" '
            f"ssh-ed25519 {key} cld-broker:{session}")


def _managed_names(lines: list[str]) -> set[str]:
    names = {line.rsplit(" ", 1)[-1] for line in lines}
    return {name for name in names if name.startswith("cld-broker:")}


@pytest.fixture
def broker_dir(tmp_path) -> Path:
    directory = tmp_path / "broker"
    directory.mkdir()
    (directory / "broker_authorized_keys").write_text(OPERATOR_LINE + "\n")
    return directory


@pytest.fixture
def cfg(broker_dir, tmp_path) -> Config:
    return Config(broker_dir=str(broker_dir), mailbox_root=str(tmp_path / "mailboxes"))


@pytest.fixture
def fake_generate_key(monkeypatch):
    """Write key and key.pub and return "ssh-ed25519 AAAA<n>", counting calls."""
    count = {"n": 0}

    def generate_key(path: Path, comment: str) -> str:
        count["n"] += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private\n")
        (path.parent / f"{path.name}.pub").write_text(
            f"ssh-ed25519 AAAA{count['n']} {comment}\n")
        return f"ssh-ed25519 AAAA{count['n']}"

    monkeypatch.setattr(broker_keys, "generate_key", generate_key)
    return count


def test_register_binds_the_session(cfg, broker_dir, fake_generate_key):
    """Case 7: a second register replaces the one managed line of that session."""
    path = broker_keys.register(cfg, "t.x")
    assert path == broker_dir / "sessions" / "t.x" / "key"
    assert broker_keys.register(cfg, "t.x") == path

    authorized = broker_dir / "broker_authorized_keys"
    lines = authorized.read_text().splitlines()
    assert lines[0] == OPERATOR_LINE
    assert [line for line in lines if line.rsplit(" ", 1)[-1] == "cld-broker:t.x"] == [
        'restrict,environment="CLD_BROKER_SESSION=t.x" '
        "ssh-ed25519 AAAA2 cld-broker:t.x",
    ]
    assert stat.S_IMODE(authorized.stat().st_mode) == 0o600


def test_sweep_and_removal(cfg, broker_dir, fake_generate_key, monkeypatch):
    """Case 8: stale sessions are swept on register, unregister drops one."""
    sessions = broker_dir / "sessions"
    for session, age in (("t.gone", 3600), ("t.young", 0)):
        key = sessions / session / "key"
        key.parent.mkdir(parents=True)
        key.write_text("old\n")
        stamp = time.time() - age
        os.utime(key, (stamp, stamp))

    authorized = broker_dir / "broker_authorized_keys"
    authorized.write_text("\n".join([
        OPERATOR_LINE,
        _managed("t.gone", "AAAAgone"),
        _managed("t.young"),
    ]) + "\n")
    monkeypatch.setattr(broker_keys, "container_names", lambda: set())

    broker_keys.register(cfg, "t.new")

    lines = authorized.read_text().splitlines()
    assert lines[0] == OPERATOR_LINE
    assert _managed_names(lines) == {"cld-broker:t.young", "cld-broker:t.new"}
    assert not (sessions / "t.gone").exists()
    assert (sessions / "t.young").exists()

    broker_keys.unregister(cfg, "t.new")

    assert _managed_names(authorized.read_text().splitlines()) == {"cld-broker:t.young"}
    assert not (sessions / "t.new").exists()


def test_unregister_survives_a_broken_keys_file(cfg, broker_dir, caplog):
    """A keys file that is not UTF-8 must not block the session folder removal."""
    session_dir = broker_dir / "sessions" / "t.x"
    session_dir.mkdir(parents=True)
    (broker_dir / "broker_authorized_keys").write_bytes(b"\xff not utf-8\n")

    broker_keys.unregister(cfg, "t.x")

    assert not session_dir.exists()
    assert "not UTF-8" in caplog.text
