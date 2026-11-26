# runtests

A standalone, single-job container: run a project's **pytest** tests against a
specific **jujutsu (jj)** commit in a plain checkout, without disturbing the
origin repo's current change (`@`).

It has no dependency on any other tooling — it knows only a jj/git store, a
revision, a secrets file, and pytest arguments.

## How it works

The repo whose jj store holds the change is mounted at `/repo`. The broker mounts only
the jj/git store there (the eleven rows of `docs/design-secrets-containment.md` section 3.1,
with the settings and the default workspace's `working_copy` read-only), never the
checkout, so the entrypoint reads nothing from `/repo` but the store. The
entrypoint resolves `REVISION` to a commit id (a 40-hex id is used as is) and
checks it out with git plumbing from the store's own git dir:

```
git -c core.commitGraph=false --git-dir=<store git dir> --work-tree=$HOME/rt-workspace read-tree <commit>
git ... checkout-index -a -f
```

The result is an **independent** plain checkout under `$HOME` (no `.jj`, no
`.git`) holding exactly that commit. Nothing is written to the store: the
index lives in `$HOME/rt-index` and is passed to the two git plumbing calls
only, never exported, so a test that creates its own git repo does not use it.
Every git call runs with `GIT_NO_REPLACE_OBJECTS=1` and
`GIT_GRAFT_FILE=/dev/null`, so a replace ref or a graft the agent wrote into
the store cannot swap the commit. There is no jj workspace and no commit to
forget; a hidden commit still checks out, because its git object stays in the
store. `--ignore-working-copy` on the jj call that resolves a revset keeps jj
from snapshotting `/repo`'s own working copy -- the user's checkout, possibly
mid-edit.

Secrets (DB hosts/passwords etc.) are read from a mounted env file and sourced
into pytest's environment only.

## Interface

| Input | Via | Default | Meaning |
|---|---|---|---|
| jj store | `--mount` rows at `/repo` (the broker) or `-v <repo>:/repo` (standalone) | — | repo whose store holds the change; only `.jj` and the git dir are needed |
| `REVISION` | `-e` | `@` | commit id, or a jj revset / git ref to resolve; a revset is read without a snapshot, so `@` is `/repo`'s last snapshot |
| secrets | `--mount` of the broker's private 0600 copy (the broker) or `-v <file>:/secrets/.env:ro` (standalone) | — | env file, sourced into pytest env; the broker never mounts the repo's own `.env` |
| `SECRETS_FILE` | `-e` | `/secrets/.env` | override secrets path |
| `PROJECT_SUBDIR` | `-e` | `.` | dir holding `pyproject.toml` |
| ssh-agent | `-v <socket>:/run/ssh-agent.sock -e SSH_AUTH_SOCK=/run/ssh-agent.sock` | — | key for `git+ssh://` dependencies; see [git+ssh dependencies](#gitssh-dependencies) |
| `POETRY_INSTALL_ARGS` | `-e` | `--all-extras --all-groups` | `poetry install` flags (installs test deps however declared); set e.g. `--no-root` or `--with dev` to narrow |
| `PYTEST_ADDOPTS` | `-e` | `--tb=short --disable-warnings -q --maxfail=30` | default pytest opts; explicit argv still overrides them |
| `OUTPUT_MAX_BYTES` | `-e` | `65536` | standalone mode: cap on returned output; only the last N bytes (the summary) are emitted |
| `CLD_RT_RESULTS_DIR` | `-e` | — | results mode: dir mounted at `/results`; the run writes `events`, `log`, `exit` there |
| `CLD_RT_DEADLINE` | `-e` | — | results mode: epoch seconds, required; the body is skipped (exit 124) when already past |
| `CLD_RT_KILL_GRACE` | `-e` | `30` | results mode: seconds between SIGINT and SIGKILL at the deadline |
| `CLD_RT_LOG_MAX_BYTES` | `-e` | `33554432` | results mode: cap on `log` (via `head -c`) |
| venv cache | `-v <dir>:/cache` (rw) | — | the repo's own host cache folder holding `venvs/`, `poetry/`, `locks/`; see [Venv cache](#venv-cache) |
| `VENV_CACHE_IMAGE_ID` | `-e` | — | image id, part of the cache key; the cache is skipped without it |
| `VENV_CACHE` | `-e` | `on` | `on`, `off`, or `rebuild` (rebuild this key's venv) |
| `VENV_CACHE_KEEP` | `-e` | `10` | most recently used venvs kept in the cache |
| pytest args | container **argv** | none | passed straight to `pytest`, override `PYTEST_ADDOPTS` |

Requires **Poetry 2.x** (the image ships 2.5.1): it reads PEP 621 `[project]`
metadata, which Poetry 1.x does not.

The container exits with pytest's exit code.

## Results mode

The broker's background runs set `CLD_RT_RESULTS_DIR` (`/results`, the run's
`out/` dir). The entrypoint then runs the body -- checkout, install, pytest --
under one `timeout -s INT -k $CLD_RT_KILL_GRACE $left`, with `left` counted
from `CLD_RT_DEADLINE`, and writes everything into the results dir instead of
returning output:

| File | Contents |
|---|---|
| `log` | body stdout+stderr, capped by `head -c $CLD_RT_LOG_MAX_BYTES` |
| `events` | one `<epoch> <name>` line per step: `start`, `checkout`, `install`, `pytest`, then `deadline` (when the time limit stopped the run), `log_limit` (if `log` hit the cap), `done <rc>` |
| `exit` | the run's exit code (written tmp, then renamed) |
| `pytest-cache/` | pytest's cache, so the broker can keep `lastfailed` for `--lf` |

The timeout's pid is written to `/tmp/rt-timeout.pid`; the broker's `tests
cancel` sends it SIGINT, which `timeout` relays, so pytest runs its teardown.
The body runs in its own session, and its process group is killed with SIGKILL
once `timeout` returns: a process a test left behind (a server holding the log
pipe) cannot keep the run from finishing. The kill names the body's process
group, so a process that started its own session (`setsid`) escapes it and can
still hold the log pipe; the run then waits until the broker's overdue sweep
removes the container, which is the backstop.
`deadline` means the time limit stopped the body: `timeout`'s own codes 124 and
137 at or past the deadline, or the past-deadline skip. A body that ends on its
own after the deadline gets no mark. A run that starts already past its deadline
skips the body and still writes `deadline`, `done 124` and `exit` through the
outer script's EXIT trap. Results mode without a deadline (`CLD_RT_DEADLINE`
unset or 0) is a setup failure: `events` gets `start` and `done 2`, `exit` is
written and the script exits 2 with a message, because a run with no bound
cannot be told from a timeout.

`CLD_RT_*` values, the broker-set `PYTEST_ADDOPTS`, `POETRY_INSTALL_ARGS`, `TZ`,
`PROJECT_SUBDIR` and `REVISION`, and the script's own values are saved before
`.env` is sourced and restored after: broker settings win over `.env`. Only
variables set before sourcing are restored, so a variable the broker did not
set (e.g. `TZ` when the settings set no timezone) may come from `.env`; the
`CLD_RT_*` values and the script's own locals are always restored, so `.env`
cannot set them. Without `CLD_RT_RESULTS_DIR` the output behaviour is the
standalone one described above.

## git+ssh dependencies

A `git+ssh://` dependency (e.g. a package pinned to a GitLab repo) is fetched
by git or poetry's dulwich, both of which run `ssh` from `PATH`. The image's
`/usr/local/bin/ssh` is a wrapper (`../scripts/ssh-wrapper.sh`) that:

- gives the `--user` uid a passwd entry through nss_wrapper -- without one,
  ssh exits `No user exists for uid N`;
- never prompts (`BatchMode=yes`);
- trusts a new host key on first use, and keeps learned keys in
  `/cache/ssh/known_hosts` when the venv cache is mounted, so a host key that
  later changes fails the run.

The key comes from an ssh-agent socket at `$SSH_AUTH_SOCK`; the broker mounts
the calling container's own agent. Without one, the fetch fails with
`Permission denied (publickey)`.

## Build

```
./build.sh                     # -> runtests:latest
RUNTESTS_IMAGE=runtests:dev ./build.sh
```

The image carries the label `org.cld.jj-version`, set from the `JJ_VERSION` build
argument. The broker refuses an image whose label is missing or older than 0.38.
It also carries `org.cld.runtests-api="2"`, required for background runs;
`run-tests` refuses an older image and asks for a rebuild.

`build.sh` passes `../scripts` as the extra build context `scripts` (for
`venv-cache.sh`), which needs BuildKit (the default builder since Docker 23).

## Venv cache

Before `poetry install`, `venv-cache.sh` seeds the venv at `/opt/venv` from a
host cache mounted at `/cache`. The broker mounts one folder per repo, `~/.cld/cache/repos/<repo name>-<hash of
its real path>`, never the cache root: code under test writes the folder, and a venv or a wheel in it is later
run or installed with the `.env` of whichever repo restores it, so repos must not share one. The same repo's
runs share it (the same `.env`). Everything below, the download cache and the learned ssh host keys included,
is per repo, and so is the `VENV_CACHE_KEEP` limit. A cache root from before this layout (`venvs/`, `poetry/`,
`locks/`, `ssh/` directly in it) is no longer used: delete it.

- The key hashes `pyproject.toml`, `poetry.lock`, `POETRY_INSTALL_ARGS`, the
  Python and Poetry versions and `VENV_CACHE_IMAGE_ID`.
- **Hit:** `venvs/<key>` is copied to `/opt/venv`. A venv only works at the
  absolute path it was built at, so every venv is built and used at `/opt/venv`.
- **Miss:** the dependencies (not the project) are installed into `/opt/venv`,
  which is then published to `venvs/<key>`. One build runs at a time across all
  keys; the least recently used venvs beyond `VENV_CACHE_KEEP` are evicted.
- `poetry install` still runs afterwards: it installs the project itself and
  repairs any drift, taking seconds when the venv already matches.
- Any cache error falls back to a normal install. Without the mount, a
  lock file or the image id, the cache is skipped.

Poetry's download cache lives at `/cache/poetry`, so a miss downloads only new
packages. It is split per repo with the rest: poetry installs a cached wheel as it
is, so a download cache shared between repos would be as open to poisoning as the
venvs.

## Run

```
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v /path/to/repo:/repo \
  -v /path/to/repo/.env:/secrets/.env:ro \
  -e REVISION=@ \
  runtests:latest -k login -x tests/unit
```

Run all tests by passing no pytest args. `--user "$(id -u):$(id -g)"`
keeps the run's files owned by the host user; `HOME=/tmp` because that uid
may not exist in the image's `/etc/passwd`. For the same reason the entrypoint
defaults `USER`/`LOGNAME` to `runtests` if unset -- tools that call
`getpwuid()` on a passwd-less uid (e.g. Python's `getpass.getuser()`) would
otherwise fail.

## Notes

- The image bakes internal CA certs into the system trust store so TLS to the
  databases and PyPI works without a host mount.
- Non-root `pyproject.toml`? Set `PROJECT_SUBDIR`.
- Reading the revision while another process (e.g. an interactive session)
  writes the same store concurrently is supported by jj's op-log; a
  store-reading caller may lag the latest edit by a snapshot interval.
