"""Masking, the broker's streams and child processes.

Masking is per complete line: a partial line is held until its newline, the end of the request,
or 1 MiB (then masked as a chunk; a value split across that boundary can leak, accepted).
"""

from __future__ import annotations

import errno
import io
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import IO, TextIO

from .contract import HostError

# Two host-side filters applied to everything logs/query/introspect return --
# nothing but run-tests bounds broker output today (docs/impl-graphql-broker-plan.md
# §6). Deliberately duplicates cld/log.py's mask_secrets() patterns
# (cross-reference: cld/log.py:_SECRET_KV_RE / _SECRET_PATH_RE / _SECRET_URL_RE) --
# the broker must not depend on `cld` being importable by the host's python3.
# Applied line by line, so no pattern ever matches across a newline.
_MASKS = (
    (re.compile(r"(TOKEN|KEY|SECRET|PASSWORD)=[^\s,'\"]+", re.IGNORECASE), r"\1=<redacted>"),
    (re.compile(r"/run/secrets/[A-Za-z0-9._/-]+"), "/run/secrets/<redacted>"),
    # The scheme repetition is bounded: test output is attacker-controlled, and an unbounded
    # `[A-Za-z0-9+.-]*` backtracks quadratically on a long run of scheme characters with no
    # `://` (a 1 MiB line stalled finalize for minutes). No URL scheme is this long.
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,31}://)[^/@\s]*@"), r"\1<redacted>@"),
    (re.compile(r'"(token|key|secret|password)"\s*:\s*"[^"]*"', re.IGNORECASE), r'"\1": "<redacted>"'),
)
_LITERAL_MARK = "<redacted:env>"
# A request's output is masked line by line; this bounds the held partial line.
_MAX_PENDING = 1 << 20


class Disconnected(Exception):
    """SIGHUP, SIGTERM or a broken pipe stopped the request; the log records `disconnected`."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def mask_line(line: str) -> str:
    for pattern, replacement in _MASKS:
        line = pattern.sub(replacement, line)
    return line


def mask_output(data: bytes) -> bytes:
    text = data.decode(errors="surrogateescape")
    return "\n".join(map(mask_line, text.split("\n"))).encode(errors="surrogateescape")


class Masker:
    """The fixed patterns plus every literal a request learns; longest literal first."""

    def __init__(self) -> None:
        self._literals: set[str] = set()
        self._pattern: re.Pattern[str] | None = None

    def add_literals(self, literals: Iterable[str]) -> None:
        new = {literal for literal in literals if literal}
        if new - self._literals:
            self._literals |= new
            self._pattern = None

    def _literal_pattern(self) -> re.Pattern[str]:
        if self._pattern is None:
            ordered = sorted(self._literals, key=len, reverse=True)
            # A lookahead finds a literal at every start position, so two literals that
            # overlap are both seen. Longest first picks the longest match at one start.
            self._pattern = (re.compile(f"(?=({'|'.join(re.escape(literal) for literal in ordered)}))")
                             if ordered else re.compile(r"(?!)"))
        return self._pattern

    def mask_text(self, text: str) -> str:
        # Spans are matched on the original text: replacing literals first hides a .env
        # value equal to a keyword from the fixed patterns, while replacing patterns
        # first rewrites only a .env URL's userinfo and leaves its host and database
        # name visible. The leftmost span wins, and the longest one at the same start.
        # Overlapping spans merge into one ending at the furthest end; a merged range
        # that contains any literal gets the literal marker, so no echoed group and no
        # tail of a secret survives.
        spans = [(match.start(), match.end(), match.expand(replacement), False)
                 for pattern, replacement in _MASKS for match in pattern.finditer(text)]
        spans.extend((match.start(1), match.end(1), _LITERAL_MARK, True)
                     for match in self._literal_pattern().finditer(text))
        spans.sort(key=lambda span: (span[0], span[0] - span[1]))
        merged: list[tuple[int, int, str, bool]] = []
        for start, end, replacement, is_literal in spans:
            if merged and start < merged[-1][1]:
                first_start, first_end, first_replacement, first_is_literal = merged[-1]
                merged[-1] = (first_start, max(first_end, end), first_replacement,
                              first_is_literal or is_literal)
            else:
                merged.append((start, end, replacement, is_literal))
        parts: list[str] = []
        cursor = 0
        for start, end, replacement, is_literal in merged:
            parts.append(text[cursor:start])
            parts.append(_LITERAL_MARK if is_literal else replacement)
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    def mask_bytes(self, data: bytes) -> bytes:
        return self.mask_text(data.decode(errors="surrogateescape")).encode(errors="surrogateescape")


class _MaskingBuffer:
    """A binary sink that masks complete lines before forwarding them to *target*."""

    def __init__(self, target: IO[bytes], masker: Masker) -> None:
        self._target = target
        self._masker = masker
        self._pending = b""

    def write(self, data: bytes) -> int:
        self._pending += data
        while (index := self._pending.find(b"\n")) >= 0:
            self._emit(self._pending[:index + 1])
            self._pending = self._pending[index + 1:]
        if len(self._pending) > _MAX_PENDING:
            self._emit(self._pending)
            self._pending = b""
        return len(data)

    def flush(self) -> None:
        if self._pending:
            self._emit(self._pending)
            self._pending = b""
        self._target.flush()

    def fileno(self) -> int:
        return self._target.fileno()

    def _emit(self, data: bytes) -> None:
        self._target.write(self._masker.mask_bytes(data))


class _MaskedText(io.TextIOBase):
    """A text stream over a masking buffer; `.buffer` serves `print`, `.buffer.write` and the pumps."""

    encoding = "utf-8"
    errors = "surrogateescape"

    def __init__(self, target: IO[bytes], masker: Masker) -> None:
        super().__init__()
        self.buffer = _MaskingBuffer(target, masker)

    def write(self, text: str) -> int:
        self.buffer.write(text.encode("utf-8", "surrogateescape"))
        return len(text)

    def flush(self) -> None:
        self.buffer.flush()

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self.buffer.fileno()


@contextmanager
def masked_streams(masker: Masker) -> Iterator[None]:
    """Wrap sys.stdout and sys.stderr for the whole request; nothing else writes fds 1 and 2."""
    original_out, original_err = sys.stdout, sys.stderr
    sys.stdout = _MaskedText(original_out.buffer, masker)
    sys.stderr = _MaskedText(original_err.buffer, masker)
    try:
        yield
    finally:
        try:
            for stream in (sys.stdout, sys.stderr):
                stream.flush()
        except (BrokenPipeError, OSError):
            pass  # the client is gone; handle must still return and restore the streams
        sys.stdout, sys.stderr = original_out, original_err


def emit(data: bytes, stream: TextIO) -> None:
    stream.flush()
    stream.buffer.write(data)
    stream.buffer.flush()


def cap_output(data: bytes, max_bytes: int, keep: str) -> None:
    """Cap output to *max_bytes*. `keep`=head for query (the response starts with `data`),
    `keep`=tail for logs (recent lines matter most). Trailing newlines are dropped before
    measuring. Truncation notice goes to stderr, never mixed into the capped stdout."""
    data = data.rstrip(b"\n")
    if len(data) > max_bytes:
        print(f"[cld-broker] graphql output truncated to {max_bytes} of {len(data)} bytes "
              "(raise GRAPHQL_OUTPUT_MAX_BYTES for more)", file=sys.stderr)
        data = data[:max_bytes] if keep == "head" else data[-max_bytes:]
    emit(data, sys.stdout)


def _stop_child(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _pump(proc: subprocess.Popen[bytes], stream: IO[bytes], out, received: list[int]) -> None:
    try:
        while line := stream.readline():
            try:
                out.write(line)
                out.flush()
            except OSError as e:
                if isinstance(e, BrokenPipeError) or e.errno == errno.EPIPE:
                    received.append(signal.SIGPIPE)  # the client is gone, like a SIGHUP
                _stop_child(proc)
                return
    finally:
        stream.close()


def _install_signals(proc: subprocess.Popen[bytes], timers: list[threading.Timer],
                     received: list[int]) -> dict[int, object]:
    """Stop the child on SIGHUP/SIGTERM; only the main thread may install handlers.

    The handler only signals: it runs on the main thread, which is inside Popen.wait()
    holding the waitpid lock, so waiting here would deadlock. A daemon timer escalates
    to SIGKILL if the child ignores SIGTERM, and the main wait then writes the request log.
    A signal after the child is reaped stops the request too: `run_child` raises
    `Disconnected` once the pumps have drained."""
    if threading.current_thread() is not threading.main_thread():
        return {}
    previous: dict[int, object] = {}

    def stopping(signum: int, frame: object) -> None:
        received.append(signum)
        if proc.returncode is not None:
            return
        proc.terminate()
        timer = threading.Timer(10, proc.kill)
        timer.daemon = True
        timer.start()
        timers.append(timer)

    for signal_number in (signal.SIGHUP, signal.SIGTERM):
        previous[signal_number] = signal.signal(signal_number, stopping)
    return previous


def run_child(argv: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None) -> int:
    """Run *argv* as the broker, pumping its output through the (masked) broker streams.

    Stdin is /dev/null. Returns the child's code, 128 + N for a signal. A missing or
    non-executable binary raises HostError. A SIGHUP/SIGTERM to the broker, or a broken
    pipe on the broker's own output, raises `Disconnected` with 128 + N (SIGPIPE for the
    pipe)."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=env)
    except OSError as e:
        raise HostError(f"{argv[0]}: {e.strerror}") from e
    assert proc.stdout is not None and proc.stderr is not None
    timers: list[threading.Timer] = []
    received: list[int] = []
    pumps = [threading.Thread(target=_pump, args=(proc, proc.stdout, sys.stdout.buffer, received),
                              daemon=True),
             threading.Thread(target=_pump, args=(proc, proc.stderr, sys.stderr.buffer, received),
                              daemon=True)]
    previous = _install_signals(proc, timers, received)
    try:
        for pump in pumps:
            pump.start()
        code = proc.wait()
        for timer in timers:
            timer.cancel()  # the child is reaped; a late SIGKILL is not wanted
        for pump in pumps:
            pump.join()
    finally:
        for timer in timers:
            timer.cancel()
        for signal_number, handler in previous.items():
            signal.signal(signal_number, handler)  # type: ignore[arg-type]
    if received:
        raise Disconnected(128 + received[0])
    return 128 - code if code < 0 else code
