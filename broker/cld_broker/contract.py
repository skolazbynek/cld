"""The broker's contract: exit codes, request types and the exceptions shared by core and actions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol

if TYPE_CHECKING:
    from .output import Masker
    from .secrets import Secrets

EXIT_BAD_REQUEST = 80
EXIT_DENIED = 81
EXIT_BROKER_ERROR = 82
EXIT_RESERVED_CHILD = 83

Kind = Literal["ticket", "task-agent", "host"]
RepoNeed = Literal["none", "optional", "mounted", "registry"]
RevisionNeed = Literal["none", "optional", "required"]
SecretsNeed = Literal["none", "read", "staged"]


class BrokerError(Exception):
    """The broker's own refusal or failure; the subclass picks the exit code."""


class BadRequest(BrokerError):
    """A malformed request."""


class Denied(BrokerError):
    """A rule or a precondition refused the request."""


class HostError(BrokerError):
    """The broker or the host failed."""


class Caller(Protocol):
    """What a caller source tells an op. Methods are lazy: an op pays only for what it uses."""

    name: str
    kind: Kind

    def repo(self, selector: str) -> str:
        """The host repo to act on; *selector* is the `--repo` name, "" if absent."""
        ...

    def mounted_repo(self, selector: str) -> str | None:
        """The host repo mounted in the caller under the name *selector*, None if none."""
        ...

    def revision(self, repo: str) -> str | None:
        """The caller's current commit in *repo*; None if it cannot be resolved."""
        ...

    def ssh_agent(self) -> str:
        """Host ssh-agent socket the caller's runs may use, "" for none."""
        ...


class OptionSpec(NamedTuple):
    values: Mapping[str, str]
    flags: Mapping[str, str] = {}
    repeatable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Request:
    caller: Caller
    action: str
    op: str
    repo: str | None
    revision: str | None
    secrets: Secrets | None
    args: list[str]
    options: Mapping[str, list[str]]
    flags: frozenset[str]
    masker: Masker


@dataclass(frozen=True)
class Op:
    run: Callable[[Request], int]
    kinds: frozenset[Kind]
    repo: RepoNeed = "none"
    revision: RevisionNeed = "none"
    secrets: SecretsNeed = "none"
    options: OptionSpec | None = None


@dataclass(frozen=True)
class Action:
    name: str
    ops: Mapping[str, Op]
