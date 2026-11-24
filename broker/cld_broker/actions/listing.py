"""The read-only listing actions: the caller-visible cld containers and the host repo registry."""

from __future__ import annotations

from .. import host
from ..contract import Action, BadRequest, Op, Request

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})


def list_containers(req: Request) -> int:
    """One tab-separated `name<TAB>kind<TAB>repo<TAB>raw-status` line per cld container,
    optionally filtered by a kind positional."""
    if len(req.args) > 1:
        raise BadRequest("list-containers takes at most one kind")
    kind = req.args[0] if req.args else ""
    label = f"label=org.cld.kind={kind}" if kind else "label=org.cld.kind"
    result = host.capture(["docker", "ps", "-a", "--filter", label, "--format", "{{.Names}}\t{{.Status}}"],
                          stderr=None)
    for line in host.text(result).splitlines():
        name, _, status = line.partition("\t")
        if not name:
            continue
        labels = host.out("docker", "inspect", name, "--format",
                          '{{index .Config.Labels "org.cld.kind"}}|{{index .Config.Labels "org.cld.repo-root"}}')
        if labels is None:
            continue
        ckind, _, repo = labels.partition("|")
        print(f"{name}\t{ckind}\t{repo}\t{status}")
    return result.returncode


def list_repos(req: Request) -> int:
    """One tab-separated `name<TAB>path<TAB>mounted` line per host registry entry, mounted
    being yes/no for the caller."""
    if req.args:
        raise BadRequest("list-repos takes no arguments")
    for name, path in host.host_registry().items():
        print(f"{name}\t{path}\t{'yes' if req.caller.mounted_repo(name) else 'no'}")
    return 0


ACTION = (Action("list-containers", {"": Op(run=list_containers, kinds=ALL_KINDS)}),
          Action("list-repos", {"": Op(run=list_repos, kinds=ALL_KINDS)}))
