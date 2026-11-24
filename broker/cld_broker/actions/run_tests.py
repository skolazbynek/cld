"""The run-tests action: the caller's pytest suite in the runtests image."""

from __future__ import annotations

import os

from .. import host, output, runner
from ..contract import Action, Op, Request

ALL_KINDS = frozenset({"ticket", "task-agent", "host"})


def run_tests(req: Request) -> int:
    """`docker run` the runtests image on the caller's revision, mounting only the store rows,
    the broker's staged `.env` copy and, when live, the caller's ssh-agent."""
    image = host.setting("RUNTESTS_IMAGE")
    return output.run_child([
        "docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
        *runner.store_container_args(req.repo, image), *req.secrets.mount_args(),
        *runner.agent_mount(req.caller.ssh_agent()),
        *runner.venv_cache_args(req.repo, image),
        "-e", f"REVISION={req.revision}", "-e", f"PROJECT_SUBDIR={req.secrets.project_subdir}",
        image, *req.args,
    ])


ACTION = (Action("run-tests", {"": Op(run=run_tests, kinds=ALL_KINDS, repo="mounted",
                                      revision="required", secrets="staged")}),)
