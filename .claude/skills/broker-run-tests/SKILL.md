---
name: broker-run-tests
description: >
  Run the repo's pytest tests through the cld broker (`cld broker run-tests`)
  from inside a cld ticket or task-agent container. The broker starts the run
  in the background on the host, with the repo's real secrets (DB/Redis
  credentials etc.), against your latest edits, and prints its id; follow it
  with `cld broker tests wait`. Invoke whenever you need to run tests, run
  pytest, or check whether tests pass. A task-agent needs its parent's explicit
  go-ahead for the run first.
user-invocable: true
---

# Run tests through the cld broker

`cld broker run-tests` starts a run on the host and returns at once with the
run's id. The broker checks out your workspace's current state into a fresh
checkout, installs the repo's dependencies, sources the repo's host `.env` and
runs pytest there. The run and its full log stay on the host, so a lost client
loses nothing. This container never holds the secrets, so a database-backed
run in-container tests nothing real.

**Task-agent:** run it only when your parent asked for this run. Ask with
`send()` and wait otherwise.

## Start, then wait

```bash
cld broker run-tests [--repo <name>] [--max-runtime SEC] [pytest args...]
cld broker tests wait <id>
```

`run-tests` prints the id and returns:

```
started: 261125-143205-a3f9
pytest cwd: api  max runtime: 3600s  revision: 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b
pytest args: -x ./tests/unit/test_cursor.py
next: cld broker tests wait 261125-143205-a3f9
```

`pytest args` are your args exactly as pytest receives them; the broker
rewrites nothing.

Then block on it:

```bash
cld broker tests wait 261125-143205-a3f9
```

- Set the Bash tool's `timeout` to `600000` for `wait`, or run it with
  `run_in_background`.
- `wait` blocks on the host, at most 420 s (`--timeout SEC`, same maximum).
- Exit 124 means the run was still going when the wait budget ran out: call
  `wait` again with the same id. A killed `wait` loses nothing; the run
  continues on the host.
- Exit codes of `wait`: pytest's 0-5 when the run finished; **86** when it
  ended any other way (timed out, cancelled, log cap, setup failure, crashed,
  lost); **124** still running; **80** bad request; **81** denied (no such run,
  or `cancel` on a run that is not running).

Do not poll `status` in a loop; use `wait`.

## While it runs

```bash
cld broker tests status <id>          # one block: state, phase, progress, idle, log size
cld broker tests status               # one line per own run, oldest first (newest 50)
cld broker tests log <id> --tail 200  # last N lines (default 200, max 2000)
cld broker tests log <id> --from 401  # whole lines from line 401, at most 64 KiB
cld broker tests cancel <id>          # SIGINT, then docker rm -f after the grace
```

- `status` without an id lists the newest 50 own runs, oldest first. With more
  runs, a last line `showing 50 of N runs; use an id for details` follows.

- `status` shows `progress` (pytest's own `[ NN%]`), `idle` (seconds since the
  log last changed) and `deadline` while the run is live, and `summary` and
  `exit` once it ended.
- `log --from` ends with a stderr line naming the printed range and the next
  `--from`; page with it until no `next:` is printed. A line number names the
  same line before and after the run ends.
- `cancel` sends SIGINT, so pytest runs its teardown; the broker waits up to
  its `TESTS_CANCEL_GRACE` (30 s), then removes the container and records
  `cancelled`. Once `run-tests` has returned, a cancel always takes this path.

## Run options

- `--repo <name>` comes first, and only when the ticket mounts more than one
  repo. `cld repos` lists the names.
- `--max-runtime SEC` caps this run; never above the broker's
  `TESTS_MAX_RUNTIME`. It is the only broker option: write it as
  `--max-runtime SEC` or `--max-runtime=SEC`, and the first other token ends
  it.
- Everything after that goes to pytest unchanged, in your order. The broker
  rewrites no argument: it cleans up no path and translates no path.
- Paths are relative to the project folder, because pytest runs there: write
  `./tests/integration/test_user.py`, not a container path such as
  `/workspace/<ticket>/<repo>/tests/...` and not a repo-root path that
  includes the project folder (`api/tests/...` when the project dir is `api`).
  `cld broker config` prints `project_dir`; the start block prints it as
  `pytest cwd`. A wrong path reaches pytest unchanged and fails with exit 4.
- The repo's own pytest options (`tests.addopts`) load first, from
  `PYTEST_ADDOPTS`; your args come after and win for a single-value option
  (`--maxfail`, `--tb`, `-n`). Counting options add up: the default `-q` plus
  your `-v` cancels out. List options keep both (`-W error` and `-W ignore`).
  Unless the repo sets its own, they are `--tb=short --disable-warnings -q
  --maxfail=30`. Do not add `-q`: twice-quiet pytest drops the pass/fail
  count.
- Do not hard-code `-n`. If the repo wants parallel workers, its
  `tests.addopts` sets them.
- Follow the repo's own test rules, such as its `AGENTS.md`: for example,
  never run integration and json tests in one call when the repo says so. The
  broker no longer enforces such rules; keep runs scoped as the repo asks.
- Use `--lf` to rerun the last failures of the newest finished run of the same
  repo. Flags that read pytest's cache from an earlier run -- `--ff`,
  `--failed-first`, `--nf`, `--new-first`, `--sw`, `--stepwise`, `--sw-skip`,
  `--stepwise-skip`, `--sw-reset`, `--stepwise-reset`, `--cache-show`,
  `--cache-clear`, and `--lfnf`/`--last-failed-no-failures` without `--lf` --
  are refused with exit 80: every run starts with an empty cache. Use `--lf`
  instead.

## Repo settings and `cld broker config`

The repo's broker settings live in the `[broker]` table of
`<repo>/.cld/config.toml` on the host: `project_dir`, `timezone`,
`install_args`, `tests.addopts`, `tests.max_runtime` and `server.*`. They are
the user's host configuration: never edit them yourself. `cld broker config`
prints every effective value with its source. A bad value refuses the request
that needs it and names the file and key.

## What is tested

- The revision the broker resolves at start: your workspace tip, uncommitted
  edits included (the client snapshots first), or, on a git repo, the tip of
  your session branch (`t.<ticket>`) -- commit first, working-tree edits are
  not seen. Edits made after `run-tests` returned are not part of the run.
- Only files under version control. The checkout has no `.jj` and no `.git`,
  so tests that call jj or git fail.
- Runs are independent: several can run at the same time, up to the broker's
  `TESTS_MAX_ACTIVE` per session.

## Reading the log

- Only the first `TESTS_LOG_MAX_BYTES` (32 MiB) of the log is kept, masked. During the run, `log`
  and `wait` mask each line before any cut; after the run the broker keeps a masked copy.
- `[runtests] ...` lines are progress markers; pytest's `[ NN%]` lines show
  progress. The install log comes before pytest's output.
- The first run after a dependency change installs every package (minutes).
  Later runs reuse a cached environment and install only the project.
- `[runtests] WARN: secrets file /secrets/.env not found` means the repo has
  no `.env` on the host. Tests needing a database or other services will fail
  on configuration. Tell the user.
- A `.env` value printed by a test shows as `<redacted:env>`.
- `git+ssh://` dependencies (e.g. pinned to GitLab) install with your
  container's own forwarded ssh-agent. Errors from that step are in the table
  below.

## Broker-level failures

| Message | What to do |
|---|---|
| `the cld broker is not configured for this container` | Not wired for this container. Tell the user and stop. Do not fall back to in-container runs for tests that need secrets. |
| `denied: ... mounts N repos -- pass --repo <name>` | Add `--repo <name>` as the first argument. |
| `denied: repo '<x>' is not mounted` | Use a name from `cld repos`. |
| `denied: --repo is only for ticket containers` | Drop `--repo`; a task-agent has one repo. |
| `cannot resolve revision for workspace ...` | This workspace is gone, or (git repo) the session branch `t.<ticket>` does not exist. Tell the user. |
| `no cld container for session ...` | Host-side state problem. Tell the user. |
| `denied: revision <id> has conflicts -- resolve them first` | Resolve the conflicts, then start again. |
| `denied: image <image> predates background runs -- rebuild it with runtests/build.sh` | Ask the user to rebuild the runner image. |
| `denied: image <image> is not built on the host -- build it with runtests/build.sh` | Ask the user to build the runner image. |
| `bad request: --ff: ... -- each run starts with an empty pytest cache; use --lf to rerun the last failures` | Drop the cache flag; use `--lf` when you want to rerun the last failures. |
| `denied: no earlier finished run with failures -- run it without --lf first` | Run it without `--lf` first. |
| `denied: no test run '<id>' for ...` | Wrong id, or another session's run. `cld broker tests status` lists your own runs. |
| `still running after Ns -- run wait again` | Call `cld broker tests wait <id>` again. |
| ssh `Connection refused` / `timed out` | The broker is not running on the host. Ask the user to run `cld-brokerctl start`. |
| ssh `Host key verification failed` | The pinned broker host key does not match. Tell the user. |
| `No user exists for uid N`, or `ssh: not found` while installing a git dependency | The host image predates ssh support. Ask the user to rebuild it (`runtests/build.sh`). |
| `Permission denied (publickey)` while installing a git dependency | This container has no ssh-agent, or its key cannot read that repo. Check `ssh-add -l` here; tell the user. |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` / `Host key verification failed` | The git host's key differs from the one learned earlier. Possibly an attack: tell the user, do not work around it. |

Never hand-build an `ssh` call to the broker, and never try to fix the broker
from inside the container: it is host infrastructure the user operates.
