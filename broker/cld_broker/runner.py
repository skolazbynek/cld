"""`docker run` arguments shared by run-tests and graphql: store mounts, venv cache, agent socket."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys

from . import host
from .store import _ORIGIN_MOUNT_LABEL, require_jj_image, store_mounts

# Where the runner images get the caller's ssh-agent.
_RUNNER_AGENT_SOCK = "/run/ssh-agent.sock"


def store_container_args(repo: str, image: str) -> list[str]:
    """What replaces ``-v <repo>:/repo`` in a runner or server ``docker run`` of *image*: the store
    at /repo, the label that keeps the launcher from warning about the container, and no
    capabilities and no new privileges, so code under test cannot remount the read-only rows.
    Raises Denied on a refused store or an image whose jj is too old."""
    mounts = store_mounts(repo, "/repo")
    require_jj_image(image)
    return [*mounts, "--label", _ORIGIN_MOUNT_LABEL, "--cap-drop=ALL", "--security-opt=no-new-privileges"]


def agent_mount(sock: str) -> list[str]:
    """The caller's ssh-agent for the runner images, which fetch `git+ssh://` dependencies with it
    (scripts/ssh-wrapper.sh). Never fatal: without a live socket the run goes on keyless."""
    if not sock:
        return []
    try:
        live = stat.S_ISSOCK(os.stat(sock).st_mode)
    except OSError:
        live = False
    if not live:
        print(f"[cld-broker] ssh-agent socket {sock} is not a live socket -- running without it",
              file=sys.stderr)
        return []
    return ["-v", f"{sock}:{_RUNNER_AGENT_SOCK}", "-e", f"SSH_AUTH_SOCK={_RUNNER_AGENT_SOCK}"]


def venv_cache_dir(root: str, repo: str) -> str:
    """The cache folder of one repo below *root*. Code under test writes it, and a venv or a
    downloaded wheel in it is later run or installed by a run of the same repo, with that repo's
    `.env`: the folder must not be shared with another repo. Named by the repo's real path."""
    real = os.path.realpath(repo)
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", os.path.basename(real))
    return f"{root}/repos/{name}-{hashlib.sha256(real.encode()).hexdigest()[:16]}"


def venv_cache_args(repo: str, image: str) -> list[str]:
    """The -v/-e args wiring *repo*'s own host-side venv + poetry download cache
    (scripts/venv-cache.sh) into a run of *image*; none when the cache is
    disabled. The image id is part of the cache key -- a container cannot read its own."""
    # Not setting(): VENV_CACHE_ROOT set empty in the conf disables the cache.
    if not (root := host.CONF.get("VENV_CACHE_ROOT", os.path.expanduser("~/.cld/cache"))):
        return []
    cache = venv_cache_dir(root, repo)
    for sub in ("venvs", "poetry", "locks"):
        os.makedirs(f"{cache}/{sub}", exist_ok=True)
    image_id = host.out_strict("docker", "image", "inspect", "--format", "{{.Id}}", image, stderr=None)
    return ["-v", f"{cache}:/cache", "-e", f"VENV_CACHE_IMAGE_ID={image_id}"]
