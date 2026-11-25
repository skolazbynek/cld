"""Per-session broker keys: generation, registration, sweep and removal.

The host broker authenticates a caller by the ssh key it presents: every
``authorized_keys`` line managed here is both ``restrict``-ed and bound with
``environment="CLD_BROKER_SESSION=<session>"``, so sshd proves the session name
instead of the client claiming it. See docs/design-broker-core.md section 4.
"""

import fcntl
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from cld.config import Config
from cld.log import get_logger

log = get_logger(__name__)

# Format the broker accepts for a session name (duplicated in the stdlib-only
# broker, which cannot import cld; see cld/names.py).
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

# A managed line whose container is gone waits this long before the sweep drops
# it: a concurrent launch may have registered but not yet run `docker run`.
SWEEP_GRACE_SECONDS = 600

AUTHORIZED_KEYS = "broker_authorized_keys"
MANAGED_PREFIX = "cld-broker:"


class BrokerKeyError(Exception):
    """The broker key directory is missing or must not hold a private key."""


def _session_ok(session: str) -> bool:
    return bool(SESSION_RE.fullmatch(session)) and ".." not in session


def _check_session(session: str) -> None:
    if not _session_ok(session):
        raise ValueError(f"invalid broker session name {session!r}")


def _broker_paths(cfg: Config) -> tuple[Path, Path]:
    """Return ``(broker_dir, authorized_keys)``, refusing unsafe directories."""
    if not cfg.broker_dir:
        raise BrokerKeyError("broker_dir is not set")
    broker_dir = Path(cfg.broker_dir).expanduser()
    authorized = broker_dir / AUTHORIZED_KEYS
    if not broker_dir.is_dir() or not authorized.is_file():
        raise BrokerKeyError(
            f"broker_dir {broker_dir} is not set up: expected {AUTHORIZED_KEYS} there"
        )
    candidates = [
        Path.home() / ".claude",
        *(Path.home() / rel for rel in (*cfg.home_mounts_always, *cfg.home_mounts_devcontainer)),
    ]
    if cfg.mailbox_root:
        candidates.append(Path(cfg.mailbox_root))
    real = broker_dir.resolve()
    for candidate in candidates:
        if real.is_relative_to(candidate.expanduser().resolve()):
            raise BrokerKeyError(
                f"broker_dir {broker_dir} is reachable from containers ({candidate}); "
                "another session's private key there would allow impersonation"
            )
    return broker_dir, authorized


def generate_key(path: Path, comment: str) -> str:
    """Create an ed25519 keypair at *path* and return ``"<type> <base64>"``."""
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)],
        check=True,
        capture_output=True,
    )
    public = path.with_name(f"{path.name}.pub").read_text().split()
    return " ".join(public[:2])


def container_names() -> set[str] | None:
    """Names of every docker container, or ``None`` when ``docker ps`` fails."""
    try:
        result = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as e:
        log.warning("cannot list containers, skipping the broker key sweep: %s", e)
        return None
    return set(result.stdout.split())


def _managed_session(line: str) -> str | None:
    last = line.rsplit(" ", 1)[-1]
    return last.removeprefix(MANAGED_PREFIX) if last.startswith(MANAGED_PREFIX) else None


def _managed_line(session: str, public_key: str) -> str:
    return (
        f'restrict,environment="CLD_BROKER_SESSION={session}" '
        f"{public_key} {MANAGED_PREFIX}{session}"
    )


def _stale(broker_dir: Path, session: str) -> bool:
    session_dir = broker_dir / "sessions" / session
    key = session_dir / "key"
    try:
        mtime = key.stat().st_mtime
    except FileNotFoundError:
        try:
            mtime = session_dir.stat().st_mtime
        except FileNotFoundError:
            return True
    return time.time() - mtime > SWEEP_GRACE_SECONDS


def _sweep(
    broker_dir: Path, managed: dict[str, str], names: set[str] | None,
) -> dict[str, str]:
    """Drop managed lines and session dirs whose container is gone and are old."""
    if names is None:
        return managed
    kept = {
        session: line for session, line in managed.items()
        if session in names or not _stale(broker_dir, session)
    }
    for session in set(managed) - set(kept):
        shutil.rmtree(broker_dir / "sessions" / session, ignore_errors=True)
    sessions_dir = broker_dir / "sessions"
    if sessions_dir.is_dir():
        for child in list(sessions_dir.iterdir()):
            if not child.is_dir() or child.name in managed or child.name in names:
                continue
            if _stale(broker_dir, child.name):
                shutil.rmtree(child, ignore_errors=True)
    return kept


def _write_authorized(authorized: Path, lines: list[str]) -> None:
    fd, tmp = tempfile.mkstemp(dir=authorized.parent, prefix=f".{AUTHORIZED_KEYS}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, authorized)
    except BaseException:
        os.unlink(tmp)
        raise


def _read_authorized(authorized: Path) -> list[str]:
    try:
        return [line for line in authorized.read_text(encoding="utf-8").splitlines() if line]
    except UnicodeDecodeError as e:
        raise BrokerKeyError(f"cannot read {authorized}: not UTF-8 ({e})") from e


def register(cfg: Config, session: str) -> Path:
    """Generate this session's key and replace its managed authorized_keys line.

    ``ssh-keygen`` failures and filesystem errors surface as ``BrokerKeyError``, so the
    launch can log them and continue without the broker; a bad session name stays a
    ``ValueError``.
    """
    _check_session(session)
    try:
        return _register(cfg, session)
    except BrokerKeyError:
        raise
    except (subprocess.CalledProcessError, OSError) as e:
        raise BrokerKeyError(f"cannot register a broker key for {session}: {e}") from e


def _register(cfg: Config, session: str) -> Path:
    broker_dir, authorized = _broker_paths(cfg)
    session_dir = broker_dir / "sessions" / session
    session_dir.mkdir(parents=True, exist_ok=True)
    session_dir.chmod(0o700)
    for old in session_dir.iterdir():
        if old.is_file():
            old.unlink()
    key_path = session_dir / "key"
    public_key = generate_key(key_path, f"{MANAGED_PREFIX}{session}")

    with open(f"{authorized}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = _read_authorized(authorized)
        operator = [line for line in lines if _managed_session(line) is None]
        managed = {
            name: line for line in lines if (name := _managed_session(line)) is not None
        }
        managed.pop(session, None)
        managed = _sweep(broker_dir, managed, container_names())
        _write_authorized(authorized, [*operator, *managed.values(), _managed_line(session, public_key)])
    return key_path


def unregister(cfg: Config, session: str) -> None:
    """Drop this session's managed line and delete its key directory. Idempotent."""
    _check_session(session)
    if not cfg.broker_dir:
        return
    broker_dir = Path(cfg.broker_dir).expanduser()
    authorized = broker_dir / AUTHORIZED_KEYS
    try:
        if authorized.is_file():
            with open(f"{authorized}.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    lines = _read_authorized(authorized)
                except BrokerKeyError as e:
                    log.warning("cannot drop the broker key line for %s: %s", session, e)
                else:
                    kept = [line for line in lines if _managed_session(line) != session]
                    if kept != lines:
                        _write_authorized(authorized, kept)
    except OSError as e:
        log.warning("cannot drop the broker key line for %s: %s", session, e)
    finally:
        shutil.rmtree(broker_dir / "sessions" / session, ignore_errors=True)
