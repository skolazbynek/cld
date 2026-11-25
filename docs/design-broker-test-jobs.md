# Background test runs and repo broker settings

**Status:** built (2026-11-26/27, revisions on the ticket branch). **Date:** 2026-11-27 (reviewed
2026-11-26; user decisions 17-36). **Ticket:** cld (CLD-001
Gap 1 and Gap 3). **Replaces:** the earlier versions of this file and `docs/design-broker-profile.md`
(except its identity hooks, see 7.9). **Builds on:** `docs/design-broker-core.md` (registry, contract,
masking, request log). Code cites are against the current tree.

## 1. Problem

Evidence: ticket notes `CLD-001/gaps.md` (Gap 1, Gap 3), `CLD-001/live-tests.md`.

**Test runs (Gap 1).**

- `run-tests` is one blocking ssh call. The op runs `docker run --rm` with no name, label or time
  limit through `output.run_child`, which waits for the end (`broker/cld_broker/actions/run_tests.py:13-24`,
  `broker/cld_broker/output.py:258-293`).
- A lost client loses the run: on SIGHUP, SIGTERM or a broken pipe the broker stops its child
  (`output.py:204-255`). The agent's shell tool stops after 2 min by default, 10 min at most. A full
  diskuze run took 106 min.
- The runner buffers install and pytest output and returns only the last 64 KiB
  (`runtests/entrypoint.sh:109-131`): 1.18 MB kept 4 of 29 tracebacks. Two marker lines in 106 min:
  slow and stuck look the same.
- Nothing can find, stop or sweep a runner: no name, no label.

**Repo settings (Gap 3).**

- The broker reads `<repo>/.cld/config.toml` with a regex that ignores unquoted values
  (`broker/cld_broker/host.py:132-146`): `graphql_port = 8000` is silently unset.
- pytest runs in `pyproject_dir`, so repo-relative paths fail with exit 4 (lide `api/tests/unit`).
- Repo rules are not applied: both AGENTS.md forbid `integration` and `json` in one run; lide wants
  `-n 5 --dist=loadscope`; the skill says `-n logical` (`.claude/skills/broker-run-tests/SKILL.md:44`).
- The runner is UTC: 4 diskuze unit tests fail by a 2-hour shift.
- The agent cannot see the effective settings.

## 2. Decisions

| # | Decision | Rejected alternatives |
|---|---|---|
| D1 | **The runner container is the job.** `docker run -d --rm --init`; state is files plus labels. No host daemon. | Forked host supervisor: a second process kind to find and sweep. `systemd-run --user`: absent on WSL. |
| D2 | **`run-tests` only starts a run** and prints its id. Results come from the new `tests` action: `status`, `log`, `wait`, `cancel`, `sweep` (host). (User decision 3.) | Attached follow mode: still bound by the tool limit. Ops inside `run-tests`: ambiguous with pytest args. MCP Tasks: experimental. |
| D3 | **`wait` blocks on the broker side**, one ssh call, at most 420 s from request start (4.4). | Client-side polling as `cld run wait` (`cld/cli_container.py:352-372`): one ssh call, one snapshot and a broker process every 15 s, and new client commands. |
| D4 | **The revision is the commit id the core resolves at start** (`core.py:121`, `caller.py:145-148`, after the client snapshot at `cld/broker.py:126-128`). The runner checks out exactly that commit. A conflicted commit is refused. (User decision 4.) | Re-resolving at runner start (`entrypoint.sh:80-87` takes the change's newest commit): later edits would leak in. |
| D5 | **The runner checks out the commit with git plumbing from the store's git dir**, for jj and git stores, with replace refs and grafts off. No jj workspace, no commit, nothing to forget. | A jj workspace on the fixed commit: if the commit is hidden by then, `jj new` on it revives it as a divergent twin. jj workspace at `root()` plus `jj restore`: leaves a non-empty commit to abandon. |
| D6 | **Broker-owned and runner-writable state are split.** Only `<run>/out/` is mounted read-write (`/results`). The run's `.env` copy is broker-owned (`<run>/env`). The broker reads `out/` without following links. | One shared dir: code under test could plant links the broker follows. The copy in the stage dir: its 24 h age sweep can delete it before finalize (6.2). |
| D7 | **The full log is kept, masked at rest after the run.** During the run each page masks whole raw lines before it is cut. At the end the broker writes a masked copy line for line and deletes the raw one. Paging is by line number, the same before and after finalize. (User decision 5.) | Masking inside the runner: a third copy of the patterns, and test code writes `/results` directly anyway. Byte offsets: they change when finalize masks. |
| D8 | **Log cap by a pipe:** output goes through `head -c <cap>`. At the cap the writer gets EPIPE and the run ends as `log_limit`. | Watchdog loop in the runner: more shell, test code can kill it. `--ulimit fsize`: per file, also hits the venv cache. |
| D9 | **One GNU `timeout -s INT -k <grace>` wraps the run body** (checkout, install, pytest). Its pid goes to `/tmp/rt-timeout.pid`. Cancel and max runtime both send SIGINT to it; `timeout` relays it to its process group, pytest runs teardown. The outer script marks a reached deadline in `events`; the state comes from that mark, not from the exit code. | `docker stop`: SIGTERM, bash PID 1 does not relay, no teardown. tini group mode: `timeout` sits in its own group. Exit 124 as the mark: `-k` gives 137 (5.6). |
| D10 | **No pytest-reportlog.** Progress is pytest's own `[ NN%]`; the summary is pytest's last summary line; `--lf` uses pytest's own cache (D11). | reportlog wheel baked in and pip-installed per run, plus a JSON parser for untrusted lines. |
| D11 | **`--lf` is pytest's own flag with a per-run cache.** Each run writes its pytest cache to `/results`. At the end the broker keeps the `lastfailed` file. A run with `--lf` gets the newest earlier `finished` run's file (same repo) seeded into its own cache. Other flags that read an earlier run's cache are refused (7.4 step 2). | Shared cache: concurrent runs overwrite it. Broker-built node-id lists: needs reportlog and an option parser for ids. |
| D12 | **Repo broker settings are a `[broker]` table in `<repo>/.cld/config.toml`**, read by the broker with `tomllib`. Two layers: defaults < that table (with today's flat keys as legacy). (User decision 2.) | A user-config layer `[repos.<name>.broker]`: was needed only while the file was agent-writable. A new file or a reviewed revision: excluded by the user. |
| D13 | **Bad settings refuse the request** that needs them, naming the file and key. Validation is per section (base, `tests`, `server`): a request refuses only for the sections it reads. Unknown keys warn. | Fall back with warnings: a silent wrong project dir is worse than a clear refusal. One whole-file check: a bad `tests` key would block graphql. |
| D14 | **The broker always passes `PYTEST_ADDOPTS`, `POETRY_INSTALL_ARGS` and `TZ`** (when set). Both images gain `tzdata`. `PYTEST_ADDOPTS` carries `tests.addopts`; pytest reads it before the command line, so the agent's args override it (7.4 step 5, user decision 30). | Implicit image defaults: `cld broker config` could not show the real value. |
| D15 | *Superseded by D25 (user decision 29):* suites with a one-suite rule. | |
| D16 | **`cld broker config` is a read-only action** printing each effective setting with its source. | Client-side read: the container never sees the host file. |
| D17 | **Lazy sweep** on every `run-tests` and `tests` call, time-bounded, plus host-only `tests sweep`. | cron or a systemd timer: host setup we do not own. |
| D18 | **Log past the cap is cut, not dropped.** Only the first `TESTS_LOG_MAX_BYTES` (32 MiB) is kept and masked, a single line over 1 MiB is cut, and `status` and `log` say `log passed the cap`. (User decision 17.) | Dropping the log at the cap: loses the summary at the end. Keeping long lines whole: finalize masks up to 32 MiB of one line. |
| D19 | **Broker settings win over `.env`.** The images save the broker-set variables and their own control values before sourcing `.env` and restore the ones that were set before sourcing; a variable the broker did not set (e.g. `TZ`) may come from `.env`. (User decisions 18, 27.) | `.env` last: test code could redirect the results dir or override the operator's addopts. |
| D20 | **A `wait --timeout` of 15 s or less keeps a third of it as the end reserve**, and the reply prints the real elapsed time. (User decision 19.) | A fixed 15 s reserve: a 10 s wait would end before the run could be finalized. |
| D21 | **`TESTS_KEEP_DAYS` is at least 1.** (User decision 20.) | 0: the next call deletes a run before the agent reads it. |
| D22 | **Runner containers carry an `org.cld.rt-runs-root` label**; the stray sweep removes only containers matching this broker's root. (User decision 21.) | A label-free sweep: two `TESTS_RUNS_ROOT` values would reap each other's runs. |
| D23 | **`timed_out` means the time limit stopped the run:** `timeout`'s codes 124/137 at or past the deadline, or the past-deadline skip. A natural end after the deadline is `finished`; results mode without a deadline is a setup failure. (User decision 22.) | Marking on time alone: a run that ended before SIGINT arrived was reported as a timeout. |
| D24 | *Superseded by D25 (user decisions 29, 31):* suite-path tokens as selections. | |
| D25 | **pytest args pass through untouched.** No suites, no selection detection, no path rewriting. pytest runs in the project dir; agents write paths relative to it (the skill says so; `cld broker config` and the start output show the dir). Rules such as "never `integration` and `json` in one run" live in each repo's agent instructions and the skill. (User decisions 29, 31.) | Suites with inference, a one-suite rule and path cleanup: finding paths in pytest args needs a full option parser (`-k foo`, `-W error::X`, plugin options), which was never complete. |

## 3. What changes from the two old designs

Rows that only say "kept" are left out: the old test-jobs D1, D4, D8, D9, D11 and the old profile
D2 (`tomllib`, replaces `cld_conf_get`) and D7 (explicit env, `tzdata`) stay as they were.

| Old item | Now | Why |
|---|---|---|
| Jobs D2 id; "verbs default to the latest run" | id kept; default **dropped** | `run-tests` prints the id; an implicit pick can hit the wrong run. |
| Jobs D3 name `cld_rt_<session>_<id>`, labels | kept; **dropped** `org.cld.rt-repo` | It only served the workspace forget (D5 removes it). |
| Jobs D5 split state | kept; dirs are per session | Scoping is a directory, like `~/.cld/broker-jobs/<session>/` (`actions/jobs.py:154-155`). |
| Jobs D6/D7 `report.jsonl`, reportlog wheel; D14 progress from it | **dropped** (D10); progress is `[ NN%]` plus log idle time | No parser for untrusted JSON. |
| Jobs D10 log watchdog loop | **changed** to the `head -c` pipe (D8) | No loop to kill. |
| Jobs D12 `--lf` through plan selections, `--lf=<id>` | **changed** (D11); `--lf=<id>` **dropped** | pytest does the selection. |
| Jobs D13 `tests start` plus attached `run-tests` | **dropped** (user decision 3) | No synchronous path at all. |
| Verbs `result`, `list`, `log --follow`, `cancel --all`, `--json`, `result --test` | **dropped**; `list` is `status` without id | `wait` prints the status and the log tail; `log` pages the rest. |
| Workspace `rt-<id>` and its forget | **dropped** | D5. |
| `TESTS_KEEP_BYTES`, `TESTS_OUTPUT_MAX_BYTES`, `TESTS_PROGRESS_INTERVAL`, `REPORTLOG_VERSION` | **dropped** | Per-run log cap plus day-based retention; fixed 64 KiB page. |
| `TESTS_MAX_ACTIVE` 3, `TESTS_KEEP_DAYS` 7, `TESTS_LOG_MAX_BYTES` 256 MiB | **changed** to 2, 3, 32 MiB | Matches the run/chain cap; "a few days"; the 106-min run wrote 1.18 MB, and finalize masks the whole file. |
| Unified `cld-broker.py --sweep` with the identity cache | **dropped**; `tests sweep` op plus `cld-brokerctl sweep` | Identities are out of scope; the op pattern exists (`graphql sweep`). |
| Client `_needs_snapshot`, click `--` fix | **dropped** | Every call snapshots (`docs/design-broker-core.md` §8.2). Broker options lead, so no `--` is needed. |
| "Before/after containment" security text | **dropped** | Containment shipped: store-only mounts (`broker/cld_broker/runner.py:18-25`). |
| Profile D1 `.cld-broker.toml`, D3 reviewed revision, trust filter, key classes, `trust.*`, `-P` | **dropped** (user decision 2) | Operator-owned file, invisible to containers. |
| Profile D4 four layers; D10 fall back with warnings | **changed** to two layers (D12); refuse (D13) | Operator-owned file. |
| Profile D6 one suite per run; 6.2 path normalisation | **dropped** (D25, user decisions 29, 31) | No complete way to find paths in pytest args. |
| Profile leading broker options | kept, only `--max-runtime` | `--suite` went with the suites. |
| Profile D8 `server.enabled` | **dropped**; `server.note` kept | An empty command plus a note says the same. |
| Profile D9 `config` action | kept; `--json` and `--as-profile` **dropped** | No reader for them. |
| Keys `version`, `runner.env`, suites, `secrets.env_file`, `identities.*` | **dropped** | `.env` covers plain variables; one project dir per repo; D25; identities out of scope. |
| graphql labels for port, health path, profile revision | **dropped** | No observed need; status re-reads settings as today. |
| `ticket_repo_bootstrap` reading `.cld-broker.toml` | **changed**: reads `[broker] project_dir`, then legacy `pyproject_dir` | One file. |

## 4. Interfaces

### 4.1 Verbs

```
cld broker run-tests [--repo N] [--max-runtime SEC] [pytest args...]   start, print id
cld broker tests status [ID]                  no ID: the newest 50 own runs; ID: detail block
cld broker tests log ID [--tail N | --from LINE]
cld broker tests wait ID [--timeout SEC]      block until the run ends, at most SEC (default and max 420)
cld broker tests cancel ID
cld broker config [--repo N]                  effective repo broker settings
cld-brokerctl run [-C repo] tests sweep       host only; also `cld-brokerctl sweep`
```

- The client is unchanged: `cld broker <action> [--repo N] args...` forwards argv
  (`cld/cli_container.py:477-506`); only its help text (`:482`) lists `tests` and `config`.
- `--max-runtime` must lead (after `--repo`), as `--max-runtime SEC` or `--max-runtime=SEC`. The
  first other token ends it. The rest goes to pytest unchanged, in its order (D25). Paths are
  relative to the project dir (`pytest cwd` in the start output, `project_dir` in `cld broker
  config`). pytest's own `--lf`/`--last-failed` anywhere in the args triggers 7.4 step 3. Flags that
  need pytest's cache from an earlier run (`--ff`, `--sw` and others, 7.4 step 2) are refused with 80.
- `ID` matches `[0-9]{6}-[0-9]{6}-[0-9a-f]{4}`; a malformed id is 80, an unknown or foreign id is
  "no run", 81.
- `log`: default the last 200 lines. `--tail N` (1-2000). `--from L` prints whole lines from line L
  (1-based) up to 64 KiB and ends with a stderr line `[cld-broker] lines L-M of T; next: --from M+1`.
  A run whose log hit the cap also ends every page with
  `[cld-broker] log passed the cap -- only the first 33554432 bytes were kept`. The notice follows
  the runner's `log_limit` mark (or, before finalize, an `out/log` of at least the cap, 5.8):
  `head -c` never lets `out/log` exceed the cap, so a size comparison alone would miss a run that
  wrote exactly the cap.
  `T` counts complete lines and grows while the run writes. A line number names the same line before
  and after finalize (D7). Every reply is capped at 64 KiB; masking and cuts follow 6.3.
- `wait` polls the run state every 5 s on the host.

### 4.2 Exit codes

| Verb | Codes |
|---|---|
| `run-tests` | 0 started; 80 bad request (bad `--max-runtime`, a pytest flag that needs an earlier run's cache); 81 denied (cap, settings, old image, conflicted revision, no `--lf` source, cancelled before or right after launch); 82 a docker command failed (`docker run`, or `docker image inspect` other than `No such image`) |
| `tests status`, `log`, `cancel`, `config` | 0; 80; 81 (no such run, not running for `cancel`, bad settings for `config`) |
| `tests wait` | the pytest code 0-5 when the state is `finished`; **86** for any other end (`timed_out`, `cancelled`, `log_limit`, `setup_failed`, `crashed`, `lost`); **124** still running when the wait ran out (call it again; as `cld run wait`, `cli_container.py:273`); 80/81 |

86 and 124 do not collide with pytest (0-5) or the broker's 80-83 (`broker/cld_broker/contract.py:13-16`).

### 4.3 Output formats

`run-tests`:

```
started: 261125-143205-a3f9
pytest cwd: api  max runtime: 3600s  revision: 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b
pytest args: -x tests/unit/test_cursor.py
next: cld broker tests wait 261125-143205-a3f9
```

`pytest args` are the caller's, as passed to pytest (no rewriting).

`tests status ID`: one `key: value` line each, like `actions/jobs.py:284-318`, absent keys omitted,
in this order: `id`, `state`, `phase` (`pytest`), `repo`, `revision`, `started` (UTC ISO),
`elapsed` (`12m04s`), `deadline` (`47m56s left`), `progress` (`45%`), `idle` (`4s`), `log`
(`1.2 MB`), `capped` (`log passed the cap`: the `log_limit` mark, or, before finalize, an
`out/log` of at least `TESTS_LOG_MAX_BYTES`; 5.8),
and for ended runs `summary` (`2 failed, 549 passed in 22.80s`) and `exit`.

`tests status` without id: the newest 50 own runs, one tab-separated line each, oldest first:
`id  state  repo  started  exit` (`-` for none). With more than 50 runs a last line
`showing 50 of N runs; use an id for details` follows (user decision 36).

`tests wait`: the status block, a line `--- last 60 log lines ---`, then those lines (capped 16 KiB,
masked per line before the cut). On timeout: the status block and
`[cld-broker] still running after 37s (asked for 420s) -- run wait again` on stderr, where 37 is
the real elapsed time.

### 4.4 `wait` and the agent's 10-minute tool limit

The shell tool stops at 600 s. Before the broker starts, the client snapshots each mounted repo,
one after the other, up to 30 s each (`cld/broker.py:70`, `:93-96`), then ssh connects. So the
broker counts its budget from request start and stays well under 600 s:

| Part | Bound |
|---|---|
| Sweep at the top of the request | starts no new item after `min(20, timeout − reserve)` s and skips a finalize that would not fit (5.9) |
| Poll loop | last poll at request start + `timeout` − reserve |
| End reserve | `min(15, timeout / 3)` s, whole seconds down: a `--timeout` of 15 s or less keeps a third of it; masking runs at about 3.6 MiB/s for typical logs and 0.39 MiB/s for hostile one-byte lines (review measurement), so 32 MiB took ~8.7 s typically |
| Broker total | ≤ `timeout` ≤ 420 s |
| Client before the broker | 30 s per repo plus ssh: 5 repos leave ~25 s spare |

The reply's timeout notice prints the real elapsed time (4.3), not the requested `--timeout`.

The skill says: set the Bash tool `timeout` to 600000 for `wait`, or use `run_in_background`; on
124 call it again. A killed `wait` loses nothing: the run and its log stay on the host. Its broker
process sleeps on until its timeout (sshd sends no SIGHUP without a tty), then exits.

## 5. Run lifecycle

### 5.1 Host layout

```
<TESTS_RUNS_ROOT>/                 default ~/.cld/runs (host.py:29), 0700
  .sweep.lock                      flock, LOCK_NB: one sweep at a time
  <session>/                       0700; never removed
    .lock                          flock: active-limit check and run dir creation
    <id>/                          0700, broker-owned
      .lock                        flock: held by start until launched; finalize, retention (LOCK_NB)
      meta.json                    broker, written at start (5.3)
      env                          broker, 0600: the run's .env copy, mounted read-only (6.2)
      cancel.json                  broker: requested_at, reason (user | orphan | overdue)
      final.json                   broker: state, exit, ended, summary, reason, log_bytes, log_lines,
                                  log_truncated, cut_lines
      log                          broker: the masked full log, after finalize
      lastfailed                   broker: copied from out/ at finalize, for --lf
      out/                         0700, mounted read-write at /results; runner-writable
        log  events  exit  pytest-cache/
```

`meta.json`: `v` (1), `id`, `session`, `caller_kind`, `repo` (host path), `repo_name`, `revision`,
`argv`, `lf_source`, `max_runtime`, `started`, `deadline`, `container`, `image_id`, `env_file` (host
path of the `.env` read at start, `req.secrets.source`), `launched` (false until `docker run`
returned 0). Written atomically (tmp, `os.replace`), as `_job_write` does (`actions/jobs.py:169-175`).
Records written before user decision 29 may still carry `suite` and `suite_source`; readers ignore
them.

`TESTS_RUNS_ROOT` is checked like the stage dir (`secrets.py:124-142`): owned by the broker user,
no group or other bits, and neither inside nor containing the mailbox root, `VENV_CACHE_ROOT`,
`~/.claude` or a registry repo. A path with a comma or quote is refused (`secrets.py:52-54`):
`out/` and `env` go into `--mount`. All reads under `out/` open it relative to a dir fd without
following symlinks (5.5). Session dirs stay, as `broker-jobs/<session>/` does: removing one would
unlink its `.lock` while a parallel start waits on it, and two starts could then both pass the cap.

### 5.2 Ids, name, labels

- Id: UTC `YYMMDD-HHMMSS` plus 4 random hex. A clash with an existing dir retries.
- Container `cld_rt_<session>_<id>`. Labels `org.cld.rt-session`, `org.cld.rt-id`,
  `org.cld.rt-deadline` (epoch), `org.cld.rt-runs-root` (the first 12 hex of the sha256 of
  `TESTS_RUNS_ROOT`, so the sweep only reaps its own root's containers, 5.9 step 5), plus
  `org.cld.origin-mount` from `store_container_args` (`runner.py:25`). **Never `org.cld.kind`**:
  `LabelCaller.from_session` and `list-containers` key on it (`caller.py:92-93`).

### 5.3 Start (`run-tests`)

1. Sweep (5.9). Load the base and `tests` settings (7.1), plan the run (7.4). Refuse an image
   without label `org.cld.runtests-api=2` (8.3). On a jj store refuse a conflicted revision (81,
   `denied: revision <id> has conflicts -- resolve them first`): `store.host_jj` (`store.py:250`)
   `log --no-graph -r <commit> -T 'if(conflict, "c")'` is non-empty, as `commit_id` calls it
   (`store.py:376-378`). A conflicted commit's git tree holds `.jjconflict-*` dirs, not the files.
2. Under the session `.lock`: count own runs in `starting`, `running` or `cancelling`; at
   `TESTS_MAX_ACTIVE` refuse, naming them. Create `<id>/` and `out/` (0700), open and `flock`
   `<id>/.lock` (held until step 7), write `meta.json`. Release the session lock.
3. Write `env` (0600, `O_CREAT | O_EXCL | O_NOFOLLOW`) from `req.secrets.data` when `.env` exists.
   Seed `out/pytest-cache` for `--lf` (7.4).
4. If `cancel.json` exists: finalize as `cancelled`, 81 `denied: run <id> was cancelled before launch`.
5. `docker run -d --rm --init --name cld_rt_<session>_<id>`, the labels, `--user uid:gid -e HOME=/tmp`,
   `store_container_args`, `--mount type=bind,src=<run>/env,dst=/secrets/.env,readonly` (when
   present), `agent_mount`, `venv_cache_args` (as today, `run_tests.py:18-21`),
   `--mount type=bind,src=<run>/out,dst=/results`. Env: `REVISION`, `PROJECT_SUBDIR`,
   `PYTEST_ADDOPTS`, `POETRY_INSTALL_ARGS`, `TZ` (if set), `CLD_RT_RESULTS_DIR=/results`,
   `CLD_RT_DEADLINE`, `CLD_RT_KILL_GRACE=<TESTS_CANCEL_GRACE>`, `CLD_RT_LOG_MAX_BYTES`. Argv: the
   plan's. Run with `host.capture(..., stderr=subprocess.PIPE)`, never `run_child`.
6. Failure: `docker rm -f <name>` (a failed `run -d` can leave a created container), finalize as
   `setup_failed` with docker's stderr (masked) as `reason`, raise `HostError` (82).
7. Success: set `launched`. If `cancel.json` appeared meanwhile: `docker rm -f` at once (no SIGINT,
   no grace wait), finalize `cancelled`, 81 as in step 4 (user decision 34). Else release the run
   lock, print 4.3, return 0.

The run lock held from step 2 to step 7 keeps cancel, sweep and finalize off a run being launched.
A broker killed in between releases the lock with its process; the next finalize sees the run gone,
not launched and unlocked, and records `lost`. No launch grace is needed.

### 5.4 States

From `final.json` if present. Otherwise the container probe, then `out/exit`, `out/events`,
`cancel.json`. Top row that matches wins.

**Container probe:** `host.capture(["docker", "inspect", "-f", "{{.State.Running}}", <name>],
stderr=subprocess.PIPE)`. `true` is running, `false` is gone. Exit ≠ 0 with `No such object` or
`No such container` in stderr is gone. Any other failure is **unknown**: never finalize, cancel or
orphan-reap on it; report `running` (launched) or `starting`, with one `[cld-broker] docker inspect
failed: <first line>` warning; the sweep skips the run this pass. `host.out` is not used: it
returns None on any failure (`host.py:102-105`).

| Container | Files | State |
|---|---|---|
| running | no `cancel.json` | `running` (phase: last of `checkout`, `install`, `pytest` in `events`) |
| running | `cancel.json` | `cancelling` |
| gone, not `launched` | run lock busy | `starting` |
| gone | `cancel.json` reason `user` or `orphan` | `cancelled` (a user cancel wins over a later `deadline` mark) |
| gone | `deadline` in `events`, or `cancel.json` reason `overdue` | `timed_out` |
| gone | `cancel.json` (any other reason) | `cancelled` |
| gone | `log_limit` in `events` | `log_limit` |
| gone | no `exit` (`rm -f`, dockerd restart, host reboot, start died) | `lost` |
| gone | `exit` present, no `pytest` in `events` | `setup_failed` |
| gone | `exit` 0-5, `pytest` in `events` | `finished` (`exit` is pytest's code) |
| gone | any other `exit` (137 OOM kill, 141, 125-127, ...) | `crashed` |

### 5.5 Finalize

Runs under the run `.lock` taken with `LOCK_NB`; busy means another process is starting or
finalizing the run, so the caller skips and reports the computed state. Inside, `final.json`
present means done. Finalize never loads repo settings: a settings error cannot block it.

1. Build a `Masker` (`output.py:58-111`) with every value of 8+ characters from `<id>/env` and from
   the current `.env` at `meta.env_file` (no-follow read as `read_repo_file`, `secrets.py:110-113`;
   any failure: copy only, one warning), as core does (`core.py:125-127`).
2. Stream `out/log` line by line; mask each whole line into `log.tmp`, cutting a line over 1 MiB at
   1 MiB with `[cld-broker] line N cut at 1 MiB`; rename to `log`. One masked line per raw line, so
   line numbers stay (D7). The runner kept only the first `TESTS_LOG_MAX_BYTES` (5.8), so the raw
   log is bounded; masking can make the masked log bigger (6.3). An unreadable `out/log` counts as
   absent.
3. Copy `out/pytest-cache/v/cache/lastfailed` to `lastfailed` if it is a JSON object of at most 1 MiB.
4. Summary: in the last 16 KiB of `log`, the last line of at most 512 characters that, after
   stripping `=` and spaces at both ends, `fullmatch`es
   `(?:\d+ [a-z]+(?:, \d+ [a-z]+)*|no tests ran) in \d+(?:\.\d+)?s(?: \(\S+\))?` (pytest's summary,
   including `no tests ran in <t>s`). One anchored match per line and no nested optional group:
   linear time. (The old pattern took 25 s on 16 numbers.)
5. Write `final.json` once the masked log exists (step 2). Then delete the raw `out/log`, then
   `<id>/env`, in that order (dir-fd `unlink`; on `EACCES` `chmod` the dir to 0700 and retry). A
   finalize that finds `final.json` already present still deletes a leftover `env` copy and `out/`.
6. Remove `out/`: `shutil.rmtree(out/)` (does not follow links) with an error handler that `chmod`s
   the failing path's parent dir to 0700 and retries once. Test code runs as the broker uid
   (`actions/run_tests.py:18`) and can `chmod 000` dirs in `out/`; the broker owns them and can undo
   it. A remaining error is a warning; retention removes the rest.

All reads in `out/` go through one helper: open relative to a dir fd of `out/` with
`O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, `fstat` must say regular, read at most the cap; the walk of
`secrets._walk_read` (`secrets.py:64-107`) plus offset reads. A link, dir, FIFO or unreadable file
is treated as absent. No path is built from file content.

### 5.6 Deadline and max runtime

`deadline = started + max_runtime` (7.4). The outer script (8.1) computes `left = deadline - now`
when the body starts; at zero or below it skips the body, marks `deadline` and exits 124. Otherwise
the body runs under `timeout -s INT -k <grace> <left>` (D9): SIGINT at the deadline, SIGKILL `grace`
later. `timeout` exits 124 after SIGINT, 137 after the SIGKILL (coreutils 9.7, review experiment),
so the exit code alone cannot tell. After the body the outer script appends `deadline` to `events`
only when the time limit stopped the body: the body's exit code is 124 or 137 and `now >= deadline`,
or the past-deadline skip. A body that ends on its own past the deadline gets no mark, and 5.4 reads
it as `finished`. Results mode without a deadline (`CLD_RT_DEADLINE` unset or 0) is a setup failure:
`events` gets `start` and `done 2`, `exit` holds 2, the script exits 2 with a message, and no body
runs. Backstop: the sweep removes a container still running `2 × TESTS_CANCEL_GRACE` past its
`org.cld.rt-deadline` label (reason `overdue`).

### 5.7 Cancel

1. Compute the state. Refuse (81) unless `starting`, `running` or `cancelling`. Write `cancel.json`
   (atomic; no lock needed: `final.json` wins over it).
2. `starting`: the start holds the run lock and checks `cancel.json` before and after `docker run`
   (5.3 steps 4 and 7; after `docker run` it removes the container at once). Print
   `cancel requested` and the status block; return 0.
3. Running: `docker exec <c> sh -c 'kill -INT "$(cat /tmp/rt-timeout.pid)"'` (fixed text, runs as
   the container's own user). Probe each second up to `TESTS_CANCEL_GRACE + 5` s.
4. Still running, or no pid file yet: `docker rm -f`. Finalize (`LOCK_NB`). Print the status block.

### 5.8 Log cap

The outer script pipes the body through `head -c $cap > /results/log`. At the cap `head` exits; the
next write gets EPIPE and poetry or pytest stop. After the body the outer script appends `log_limit`
to `events` when the log reached the cap. Only the first `TESTS_LOG_MAX_BYTES` (32 MiB) is kept and
masked (5.5), and a single line over 1 MiB is cut at 1 MiB (6.3). Such a run's `status` carries
`capped: log passed the cap` and its `log` pages end with the same notice (4.3). The notice follows
the `log_limit` mark (or, before finalize, an `out/log` of at least the cap), never `final.json`'s
`log_bytes`: `head -c` keeps `out/log` at most the cap, so a run that wrote exactly the cap still hit
the limit, while masking can make `log_bytes` larger (6.3). Test code that writes elsewhere in
`/results` is not capped; the deadline bounds it, as it bounds writes to the container layer today.

### 5.9 Sweep

At the top of every `run-tests` and `tests` op, under `.sweep.lock` with `LOCK_NB` (busy: skip).
Never fails the request; errors print one `[cld-broker]` warning. Each run is handled under its own
`.lock` with `LOCK_NB` (busy: skip). A run whose container probe is unknown (5.4) is skipped.

Budget: inside a request the sweep starts no new item after 20 s (`wait`: `min(20, timeout −
reserve)` s, 4.4). It also skips a finalize whose raw log would not fit the time left, estimated at
the conservative floor of 256 KiB/s of raw log (`_FINALIZE_BYTES_PER_SEC`; measured about 3.6 MiB/s
for typical logs and 0.39 MiB/s for a hostile one-byte-per-line log); a later call finalizes it
(user decision 33). A 20 s request budget therefore covers only about 5 MiB, so a larger raw log is
finalized when its owner calls `tests status ID`, `log` or `wait`, or by the host sweep
(`cld-brokerctl sweep`). `tests sweep` has no budget and never skips a finalize.

1. **Finalize** every run that is gone (5.4).
2. **Overdue** (5.6): cancel with reason `overdue`, `docker rm -f`, finalize.
3. **Orphans:** a running run whose session container is gone by the same probe rule (`No such`
   only): cancel, reason `orphan`. A stopped session keeps its runs, as `sweep_gql_orphans` keeps
   servers (`actions/graphql.py:86-91`). Host-route runs (`caller_kind` host) are exempt.
4. **Retention:** delete finalized runs ended more than `TESTS_KEEP_DAYS` ago (rmtree with the
   handler of 5.5 step 6). The setting is at least 1 (5.11), so retention never deletes the run that
   just ended. Session dirs stay (5.1).
5. **Strays:** `docker ps -a --filter label=org.cld.rt-runs-root=<this root>`: a container of this
   broker's runs root whose run dir is gone is removed. Containers of another `TESTS_RUNS_ROOT` are
   left alone (the label is the first 12 hex of the root's sha256, 5.2).

A lazy sweep inside a caller's request prints item lines about that caller's own runs on stderr;
items of other sessions go to the broker request log. `tests sweep` (host only) runs with no caller
(`caller=None`) and prints every item to the operator (user decision 35). `cld-brokerctl sweep`
runs `graphql sweep` and `tests sweep`; `graphql-sweep` stays.

### 5.10 Broker restart, client disconnect, host reboot

- One broker process per request (`docs/design-broker-core.md` §2.1): nothing to restart.
  `cld-brokerctl install` mid-run is safe: `meta.json` carries `v`.
- Client gone during `run-tests`: the op never calls `run_child`, so `Disconnected` cannot fire.
  If SIGHUP kills the process before `docker run` returns, the lock goes with it; the record becomes `lost`.
- Client gone during `wait`/`log`: only that request ends. dockerd restart or host reboot: the
  `--rm` containers are gone; runs become `lost` at the next call or `cld-brokerctl sweep`.

### 5.11 Broker-wide settings (`broker.conf`)

| Setting | Default | Meaning |
|---|---|---|
| `TESTS_RUNS_ROOT` | `~/.cld/runs` | exists (`host.py:29`) |
| `TESTS_MAX_RUNTIME` | `7200` | hard cap, seconds; must be 60-86400 |
| `TESTS_MAX_ACTIVE` | `2` | live runs per session |
| `TESTS_KEEP_DAYS` | `3` | retention of finished runs, days; at least 1 |
| `TESTS_LOG_MAX_BYTES` | `33554432` | log cap per run |
| `TESTS_CANCEL_GRACE` | `30` | SIGINT to SIGKILL, seconds |

All integers, read through `host.setting` (`host.py:39-40`); a bad value is `HostError` (82).
`TESTS_KEEP_DAYS` below 1 is refused (user decision 20): 0 would delete a finished run on the next
call, before the agent reads it. `TESTS_CANCEL_GRACE` is at least 1 (user decision 28): 0 would
SIGKILL without a SIGINT teardown.

## 6. Revision, secrets, masking, paths

### 6.1 Revision fixed at start

- The client snapshots every workspace before each call (`cld/broker.py:126-128`). The core then
  resolves `<session>@` to a commit id without snapshotting (`caller.py:145-148`); the host route
  snapshots its own `@` (`caller.py:186-187`); a git repo uses the session branch tip
  (`caller.py:146-147`). This commit id goes into `meta.json` and `REVISION`.
- The runner checks out that commit only (8.1). jj's git backend stores every commit, hidden ones
  included, as a git commit with the same id, kept until `jj util gc`. Later snapshots hide the
  commit but do not remove it. A conflicted commit is refused at start (5.3 step 1).
- Unchanged rule for git repos: committed work only.

### 6.2 Secrets for a background run

- `run-tests` declares `secrets="read"`: the core reads `.env` without a copy and adds its values as
  literals (`core.py:124-127`).
- The op writes the run's own copy to `<id>/env` (5.3 step 3) and mounts it read-only at
  `/secrets/.env`. It lives exactly from start to finalize, which deletes it (5.5 step 5).
- Why not the stage dir: every staged request deletes stage-dir copies older than 24 h by mtime
  (`secrets.py:26`, `:143-146`), finalize is lazy, and finalize needs the run's own values to mask
  its log. The shared copy (`secrets.py:165`) is also replaced by the next staged call on the repo.
  `<id>/` is broker-owned and never mounted; only its `out/` child is (D6). `secrets.py` gains no
  run code.
- The runner sources `/secrets/.env` and then unsets `CLD_GRAPHQL_*`, as today (8.1). Before
  sourcing it saves the broker-set variables (`PYTEST_ADDOPTS`, `POETRY_INSTALL_ARGS`, `TZ`,
  `PROJECT_SUBDIR`, `REVISION`), the `CLD_RT_*` control values and its own locals, and restores the
  ones that were set before sourcing: broker settings win over `.env` (user decision 18). A variable
  the broker did not set (e.g. `TZ` when the settings set no timezone) may come from `.env` (user
  decision 27); the `CLD_RT_*` values and the runner's own locals are always restored, so `.env`
  cannot set them.

### 6.3 Masking

The core masks op output line by line after the op writes (`output.py:114-142`). A cut made by the
op before that would split a secret across two writes. So `log` and `wait` mask in the op, then cut:

- **Live run:** read complete raw lines only (a trailing partial line waits). Add the literals of
  `<id>/env` to `req.masker`. Mask each whole line, then fill the page (64 KiB for `log`, 16 KiB for
  `wait`). A masked line longer than the page prints its first part and
  `[cld-broker] line N cut at 64 KiB`. A raw line over 1 MiB (the core's `_MAX_PENDING`,
  `output.py:36`) is not read live: `[cld-broker] line N: X bytes, shown after the run ends`.
  Paging always advances at least one line.
- **Finalized run:** `log` is masked at rest (5.5); a line over 1 MiB is cut at 1 MiB with
  `[cld-broker] line N cut at 1 MiB`, every such line is recorded as its number in `cut_lines` in
  `final.json` (at most `ceil(cap / 1 MiB)` of them), and the notice is shown on `log` pages that
  include the line. The masked log can exceed
  `TESTS_LOG_MAX_BYTES`: masking expands a line (the fixed patterns grow a match up to about 3x,
  review measurement). Readers bound their reads by `final.json`'s `log_bytes` and `log_lines`, not
  by the cap. The core's own masking then runs on already masked text, which is harmless.
- **Reader invariant:** a reader reads `final.json` first; if it is absent, it reads the `env` copy,
  then the raw log; if the `env` copy is gone it re-reads `final.json`. Finalize writes `final.json`
  before it deletes the `env` copy, so the reader always has one of the two to mask with (5.5
  step 5).
- Remaining limit: test code can print a secret in a changed form (encoded, split); masking is best
  effort, as today. The raw log lives in `out/` (0700, broker user) until finalize, which deletes
  it after `final.json` (5.5 step 5).

### 6.4 Paths

- The broker rewrites no pytest argument (user decision 31). pytest runs in the project dir, so
  paths are relative to it (`./tests/integration/test_user.py`); the skill says so.
- The broker builds no host path from any argument or file content; run ids and session names are
  regex-checked first.
- `out/` is untrusted (5.5).

## 7. Repo broker settings

### 7.1 Where and how it is read

`<repo>/.cld/config.toml`, table `[broker]`. The file is host-local, gitignored and the operator's
(`cld/config.py:143-155`); containers mount only the store (`CLAUDE.md`, Workspace files).

- The broker: new `broker/cld_broker/settings.py`, `load_settings(repo) -> RepoSettings`. It reads
  the file with `read_repo_file` (no symlinks, 1 MiB cap, `secrets.py:110-113`) and parses it with
  `tomllib`; a read or parse error fails every section. Each section is validated on first access:
  `base` (`project_dir`, `timezone`, `install_args`), `tests`, `server`. Errors raise
  `SettingsError(Denied)`: 81 with `denied: <repo>/.cld/config.toml: <key>: <reason>`.
- Readers: the core reads `base` for every op with secrets (`core.py:124-127`); graphql reads `base`
  and `server` (`actions/graphql.py:274-275`); `run-tests` reads `base` and `tests`; `config` reads
  all. So a bad `[broker.tests]` value never blocks graphql. Unknown keys warn on the request that
  reads their section and in `config`; old suite keys (`default_suite`, `one_suite_per_run`,
  `suites`) are unknown keys now.
- cld itself (`cld/config.py`): `broker` joins `_TOML_KEYS` (`:68-105`), so the repo layer does not
  warn. cld reads none of it except `project_dir` for the ticket bootstrap (7.7). In the user
  config `[broker]` is ignored with a warning: "repo broker settings live in `<repo>/.cld/config.toml`".
- Layering: defaults < `[broker]` table. Flat legacy keys sit between them: a `[broker]` value wins,
  with a warning. No `CLD_*` environment layer: the broker's environment is `broker.conf`.

### 7.2 Schema

`list` is a list of strings. "rel path": relative, no `.` or `..` part (a bare `.` is allowed), no
empty part, no `;`, `=`, `,` or `"`.

| Key | Section | Type | Default | Read by |
|---|---|---|---|---|
| `project_dir` | base | rel path | `"."` | `.env` location, `PROJECT_SUBDIR` (pytest cwd), cld bootstrap |
| `timezone` | base | IANA name (`[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*`) | `""` (UTC) | `TZ` in runner and server |
| `install_args` | base | list | `["--all-extras", "--all-groups"]` | `POETRY_INSTALL_ARGS` (runner and server) |
| `tests.addopts` | tests | list | `["--tb=short", "--disable-warnings", "-q", "--maxfail=30"]` | `PYTEST_ADDOPTS` |
| `tests.max_runtime` | tests | int s | `TESTS_MAX_RUNTIME` | run cap, clamped to `TESTS_MAX_RUNTIME` |
| `server.command` | server | str | `""` | graphql `start`/`restart` |
| `server.port` | server | int 1-65535 | `8000` | graphql |
| `server.health_path` | server | str starting with `/`, no scheme or host | `"/graphql"` | graphql |
| `server.note` | server | str | `""` | shown when `command` is empty |

Defaults equal today's image defaults (`entrypoint.sh:33`, `:37`), so a repo without a `[broker]`
table behaves as today.

Each `install_args` value may contain only shlex-safe characters: `[A-Za-z0-9@%+=:,./_-]`. The
broker joins the list with spaces; the runner splits `POETRY_INSTALL_ARGS` on whitespace (8.1). A
value outside that set is a bad setting (81).

Legacy flat keys (`cld/config.py:97-104`): `pyproject_dir` → `project_dir`, `graphql_command` →
`server.command`, `graphql_port` (string or int) → `server.port`, `graphql_health_path` →
`server.health_path`. `config` marks them `legacy` with a move hint. A legacy `pyproject_dir` with
`.` parts (`./api`, `api/./x`) has them dropped with a warning; the other rel-path rules still
apply. `[broker] project_dir` stays strict (user decision 32).

Example (lide, facts to confirm with its owner):

```toml
[broker]
project_dir = "api"
timezone = "Europe/Prague"

[broker.tests]
addopts = ["--tb=short", "-q", "--maxfail=30", "-n", "5", "--dist=loadscope"]
max_runtime = 3600
```

### 7.3 Replacing `cld_conf_get`

- Delete `host.cld_conf_get` (`host.py:132-146`).
- `secrets.resolve_secrets_env_file(repo, subdir, *, stage)` takes the project dir
  (`secrets.py:180-190`); the core passes `load_settings(repo).base.project_dir` (`core.py:126`). No
  import cycle: `settings` imports `secrets`, not the reverse.
- `graphql.resolve_graphql_config` (`actions/graphql.py:42-55`) reads `settings.server`; its port
  and path checks move into the settings validation. The "quotes required" hint (`:331-334`) goes.

### 7.4 Planning a run (`broker/cld_broker/testplan.py`, pure functions)

`plan_run(settings, args, max_runtime_cap) -> TestPlan(argv, env, max_runtime, lf, warnings)`.

1. **Broker option.** Take a leading `--max-runtime SEC` or `--max-runtime=SEC`; the first other
   token ends it. A repeated one is 80. The value must be a positive integer not above the
   effective cap (step 4), else 80. Every later token, `--suite` included, is a pytest arg.
2. **Refused cache flags.** Refuse (80) pytest flags that read pytest's cache from an earlier run:
   each run starts with an empty cache, seeded only for `--lf` (step 3), so they would silently do
   nothing or the wrong thing. A caller token equal to a listed flag, or starting with it plus `=`
   (whole-token compare), anywhere in the pytest args is refused with `bad request: <flag>:
   <reason> -- each run starts with an empty pytest cache; use --lf to rerun the last failures`.
   The list (pytest 9.2, `_pytest/cacheprovider.py`, `_pytest/stepwise.py`):
   - `--ff`, `--failed-first`: orders the earlier run's failures first; there are none.
   - `--nf`, `--new-first`: orders by the files the earlier run saw (`cache/nodeids`); every file
     looks new, and all mtimes are the checkout time.
   - `--sw`, `--stepwise`: resumes after the earlier run's failing test (`cache/stepwise`); it
     always starts at the first test.
   - `--sw-skip`, `--stepwise-skip`: turns on `--stepwise`.
   - `--sw-reset`, `--stepwise-reset`: turns on `--stepwise`; there is no state to reset.
   - `--cache-show`: prints the cache and runs no tests; the cache is empty or only the seed.
   - `--cache-clear`: deletes the cache at start; with `--lf` it deletes the seeded failures, else
     it does nothing.
   - `--lfnf`, `--last-failed-no-failures` without `--lf`/`--last-failed`: pytest ignores it without
     `--lf`. With `--lf` it passes.

   pytest parses options with `allow_abbrev=False`, so no shortened spellings exist. Only the
   caller's args are checked: `tests.addopts` is the operator's. An `@file` argument is not opened.
3. **`--lf` source.** If a token is `--lf` or `--last-failed`: walk the caller's runs of the same
   repo, newest first. Finalize an ended, unfinalized one on the spot (`LOCK_NB`; busy: skip it).
   The source is the first in state `finished`; runs in any other state are skipped. It must have a
   non-empty `lastfailed` (81: `no earlier finished run with failures -- run it without --lf
   first`). The op copies it to `out/pytest-cache/v/cache/lastfailed` and records `lf_source`. The
   flag reaches pytest unchanged, and so does `--lfnf`/`--last-failed-no-failures` next to it.
4. **Max runtime:** `--max-runtime`, else `tests.max_runtime`, never above `TESTS_MAX_RUNTIME`.
5. **Build.** Argv: the caller's pytest args, unchanged and in order. Env: `PYTEST_ADDOPTS`
   (`shlex.join` of `tests.addopts`), `POETRY_INSTALL_ARGS`, `TZ` if set, `PROJECT_SUBDIR`. pytest
   reads `PYTEST_ADDOPTS` before the command line (user decision 30; pytest 9.2): for a
   single-value option the agent's value wins (`--maxfail=5 --tb=short` then `--maxfail=1
   --tb=long` gives 1 and long; `-x` then `--maxfail=3` gives 3); counting options add up (`-q`
   then `-v` is verbosity 0); list options keep both (`-W error` and `-W ignore`). xdist `-n` is a
   single-value option (not verified here).

### 7.5 `cld broker config`

Op: kinds all, repo `mounted`, secrets `read` (so a `.env` value inside a command is masked). Prints:

```
file: .cld/config.toml (found)
project_dir = "api"                                   # [broker]
timezone = ""                                         # default
tests.addopts = ["--tb=short", "-q", "-n", "5", "--dist=loadscope"]   # [broker.tests]
tests.max_runtime = 7200                              # broker.conf TESTS_MAX_RUNTIME
server.command = "poetry run uvicorn ..."             # legacy graphql_command
warning: legacy key graphql_command: move it to [broker.server] command
```

A section with an error prints the error in its place; any error makes the exit 81. A `base` error
fails the core's secrets step first, so `config` then shows only that error.

### 7.6 graphql action

`start` and `restart` add `-e TZ=` (when set) and `-e POETRY_INSTALL_ARGS=` to the `docker run`
(`actions/graphql.py:361-375`); `PROJECT_SUBDIR` comes from the core's secrets resolution as today.
No command: 81, `denied: no server command for <repo> -- [broker.server] command in its
.cld/config.toml is empty` plus `: <note>` when set. A timezone with an image lacking label
`org.cld.tzdata` warns once ("rebuild graphqlserver") and continues.

### 7.7 Migration

- Nothing breaks: legacy keys keep working, unquoted values now too.
- cld bootstrap (`cld/docker.py:817-841`): read `broker.project_dir`, else `pyproject_dir`, else `.`;
  `_bootstrap_subdir_ok` unchanged.
- Operator steps per repo: upgrade cld, rebuild both images, `cld-brokerctl install`; run
  `cld broker config` from a ticket; move legacy keys into `[broker]`; add `timezone` and
  `tests.addopts`. diskuze and lide values are the operator's (out of scope here).

### 7.8 Trust

The file is operator-owned and never mounted. Every key acts only inside a runner or server
container, which already runs the agent's code with the repo's `.env`, so no key widens reach.
Residual path (as for every repo-layer key today, `cld/config.py:108-111`): an agent commit that
force-tracks `.cld/config.toml` lands in the host checkout when the operator checks it out.

### 7.9 Identities (out of scope)

The identity design plugs in later as `[broker.server.identities]` (hook, timeout, roles) read by
`settings.py`, and an `--as-user` option on `graphql query`. Nothing here blocks it.

## 8. Runner images

### 8.1 `runtests/entrypoint.sh`

Without `CLD_RT_RESULTS_DIR` (standalone use) the output behaviour stays as today. With it:

- **Control values.** All `CLD_RT_*` are copied into shell locals at the top and only the locals
  are read. The body reads them before it sources `.env`.
- **Broker settings win over `.env`.** Before sourcing `/secrets/.env` the body saves
  `PYTEST_ADDOPTS`, `POETRY_INSTALL_ARGS`, `TZ`, `PROJECT_SUBDIR`, `REVISION`, the `CLD_RT_*` values
  and its own locals, and restores value and export state after (user decision 18). Only variables
  set before sourcing are restored; a variable the broker did not set (e.g. `TZ` with no configured
  timezone) may come from `.env`, while the `CLD_RT_*` values and the body's own locals are always
  restored (user decision 27). `PYTEST_ADDOPTS` and `POETRY_INSTALL_ARGS` default only when unset,
  so an empty broker value stays empty (F13). `POETRY_INSTALL_ARGS` is still split on whitespace
  (7.2).
- **Outer script.** The top `set -euo pipefail` (`entrypoint.sh:28`) would end it at a failing
  pipeline before `PIPESTATUS` is read, and `|| true` resets `PIPESTATUS`. So the outer part runs
  `set +e +o pipefail` and an `EXIT` trap. The trap appends `deadline` only when the time limit
  stopped the body (exit 124 or 137 at or past the deadline, or the past-deadline skip; 5.6),
  `log_limit` (5.8) and `done <rc>` to `events` and writes `exit` (tmp, `mv`); `rc` defaults to the
  script's own status. Every outer path, the past-deadline one included, ends through it. Steps:
  `events` gets `<epoch> start`; a deadline that is unset or 0: `rc=2`, a message, exit 2 (a setup
  failure, 5.6); `left` from the deadline; `left <= 0`: `rc=124`, exit. Else:

  ```
  run_bounded() {
      CLD_RT_BODY=1 setsid -w sh -c 'echo $$ >/tmp/rt-timeout.pid; g=$1 l=$2; shift 2; exec timeout -s INT -k "$g" "$l" "$@"' \
          rt-timeout "$grace" "$left" "$0" "$@" &
      wait "$!"; rc=$?
      [ -s /tmp/rt-timeout.pid ] && kill -KILL -- "-$(cat /tmp/rt-timeout.pid)" 2>/dev/null
      return "$rc"
  }
  run_bounded | head -c "$cap" > /results/log
  ps=("${PIPESTATUS[@]}"); rc=${ps[0]}
  ```

  `grace` and `left` are unexported locals, so they go in as positional arguments (read inside the
  quoted text, the child saw them empty and `timeout` exited 125, review experiment). The outer
  part writes nothing to its own stdout: docker keeps that log too. The body runs in the
  background so that its process group can be killed before `head` sees the end of its input:
  `setsid` gives the body its own session and `timeout` makes itself the leader of that session's
  process group (coreutils `setpgid(0,0)` on itself), so the pid in `/tmp/rt-timeout.pid` is the
  group's pid as well. A process a test left behind (a server still holding the log pipe) would
  otherwise keep `head` waiting after `timeout` returned, and the run would hang without writing
  `exit` until the broker's overdue sweep (5.9) and read as `timed_out`. The kill names the body's
  process group, so a process that started its own session (`setsid`) escapes it and can still hold
  the log pipe; the run then waits until the overdue sweep removes the container, which is the
  backstop.
- **Body** (`CLD_RT_BODY=1`, under the top `set -euo pipefail`): appends `checkout`, `install`,
  `pytest` to `events` as it goes; checkout (below); sources `.env` (restore above); `venv-cache.sh`,
  `poetry install`; then `poetry run pytest -o cache_dir=/results/pytest-cache "$@"`.
- **Checkout, both modes, both store kinds** (D5): resolve `REVISION` to a commit (a 40-hex id is
  used as is; else `jj --ignore-working-copy log -r` on a jj store, `git rev-parse` on a git store);
  pick the git dir (`/repo/.git`, else `/repo/.jj/repo/store/git`, as `_GIT_DIRS`, `store.py:73`);
  then `GIT_INDEX_FILE=$HOME/rt-index git -c core.commitGraph=false --git-dir=<dir> --work-tree=$work
  read-tree <commit>` and `checkout-index -a -f`. Every git call has `GIT_NO_REPLACE_OBJECTS=1` and
  `GIT_GRAFT_FILE=/dev/null`, as host git on a store (`store.py:85`, `:88`): the agent can write
  `refs/replace/*` and grafts, and a replace ref swaps the commit read-tree sees. These variables
  are set per call, never exported: the pytest process must not inherit a checkout-only git
  environment. Nothing is written to the store; no trap, no forget. The hidden-commit fallback
  (`entrypoint.sh:80-87`) and the jj workspace go.
- `seed-secure-config.sh` stays before any jj call.

The checkout has no `.jj` and no `.git` (today it has `.jj`, or a `.git` file for git stores).
Tests that call jj or git on the checkout fail; a test that creates its own git repository (git
init, add, commit) works.

### 8.2 Dockerfiles

- `runtests/Dockerfile`, `graphqlserver/Dockerfile`: add `tzdata` to the apt list
  (`runtests/Dockerfile:15-29`, `graphqlserver/Dockerfile:20-34`). `debian:stable-slim` may lack it.
- The apt `RUN` that installs `tzdata` sets `DEBIAN_FRONTEND=noninteractive` for that command only
  (a `RUN` prefix, not a persistent `ENV`), so a rebuild does not stop on its question.
- `runtests`: `LABEL org.cld.runtests-api="2" org.cld.tzdata="1"`. `graphqlserver`: `LABEL org.cld.tzdata="1"`.
- `graphqlserver/entrypoint.sh` uses the runner's unset-only default for `POETRY_INSTALL_ARGS` and
  the same save/restore rule for `.env`: broker-set values win, a variable the broker did not set
  (e.g. `TZ`) may come from `.env`, and the server's own `GQL_*` controls are always restored (user
  decision 27).
- `runtests/README.md`: results mode, the env table.

### 8.3 Old image

`run-tests` inspects the runner image's `org.cld.runtests-api` label (as `require_jj_image`,
`store.py:365-373`). Only a failed `docker image inspect` whose stderr says `No such image` means
the image is not built on the host: 81 `denied: image <image> is not built on the host -- build it
with runtests/build.sh`. Any other `docker image inspect` failure is a broker error (82). A built
image whose label is not `2` is refused: `denied: image runtests:latest predates background runs --
rebuild it with runtests/build.sh`. There is no fallback.

## 9. Contract and registry

| Action | Op | Kinds | repo | revision | secrets | options |
|---|---|---|---|---|---|---|
| run-tests | | ALL | mounted | required | **read** (was staged) | raw; own leading-option parse (7.4) |
| tests | status | ALL | optional | none | none | raw, at most 1 |
| tests | log | ALL | optional | none | none | values `--tail --from` |
| tests | wait | ALL | optional | none | none | values `--timeout` |
| tests | cancel | ALL | optional | none | none | raw, exactly 1 |
| tests | sweep | host | none | none | none | raw, none |
| config | | ALL | mounted | none | read | raw, none |

- `repo` is `optional` for `tests` ops, as for `run status` (`actions/jobs.py:408`): a leading
  `--repo` is accepted and ignored; runs are found by session and id.
- Kinds keep today's reach: task-agents may run tests (`run_tests.py:10`). Every call still
  snapshots (`cld/broker.py:126-128`); only `run-tests` uses the result.
- Modules: `actions/run_tests.py` (both actions), `actions/config.py`, `settings.py`, `testplan.py`,
  `testruns.py` (store, probe, state, finalize, sweep). `actions/__init__.py:9` lists `config`.
- `docs/design-broker-core.md` §2.2 and §3.2 tables and the pin `tests/test_broker_core.py:95-101` follow this table.

## 10. Test plan

### 10.1 Automated (through `cld broker run-tests`)

Patterns: in-process `core.handle` with `_ssh`/`_host` helpers, fake `docker` and `jj` on `PATH` via
`_fakebin`, `conf` and `stage` fixtures, `caller.container_state` patched
(`tests/broker_fakes.py:43-231`, `tests/test_broker_run_tests.py:32-75`, `tests/test_broker_jobs.py:57-150`).
Time-dependent cases patch `time.time`. Parametrize with `ids`.

| File | Class | Covers |
|---|---|---|
| `tests/test_broker_settings.py` (new) | `TestLoadSettings` | defaults; every key; types; rel-path rules; timezone regex; port and health path checks; unknown key warning (old suite keys included); parse error is `SettingsError` naming the file; symlinked file refused |
| | `TestSections` | a bad `tests` key: `base` and `server` still load, `tests` raises; a bad `server` key does not block `tests` |
| | `TestLegacyKeys` | each flat key; unquoted port; `[broker]` beats legacy with a warning; legacy `pyproject_dir = "./api"` gives `api` with a warning; `[broker] project_dir = "./api"` refused |
| `tests/test_broker_testplan.py` (new) | `TestBrokerOptions` | both forms; repeated; `--max-runtime` above the cap; the option ends at the first other token; a later `--max-runtime` or `--suite` goes to pytest |
| | `TestRefusedFlags` | every flag of 7.4 step 2 in every spelling, bare and with `=value` (`--lfnf=none`, `--cache-show=x`), at the start, middle and end of the args: 80 naming the flag; `--lfnf none` without `--lf` refused, with `--lf` or `--last-failed` passed; `--lf` alone passes; a refused flag only inside `tests.addopts` is not refused; a `-k` value or a path that merely contains `ff` passes |
| | `TestBuild` | args pass unchanged and in order (absolute paths, `..` parts, `-k`/`-W` values); `PYTEST_ADDOPTS` is the `shlex.join` of `tests.addopts`; env values; max runtime pick |
| `tests/test_broker_testruns.py` (new) | `TestRunStore` | id format; dirs 0700; `env` 0600; `meta.json` fields incl. `env_file`, no `suite`; active limit counts `starting`/`running`/`cancelling` only; two parallel starts cannot pass the cap (as `test_two_parallel_starts_cannot_both_pass_the_cap`); session dirs are never removed |
| | `TestRunState` | every row of 5.4; `deadline` mark with exit 124 and with 137 is `timed_out`; exit 137, 141, 125 after `pytest` are `crashed`; not launched with the lock held is `starting`, unlocked is `lost` |
| | `TestContainerProbe` | `No such object`/`No such container` is gone; another docker error on a live run: state `running`, no finalize, no orphan cancel, sweep skips it, one warning |
| | `TestFinalize` | log masked with `env` and the current `.env`; a run whose `env` has an mtime older than 24 h, after a staged request, is still masked with it; `final.json` written before the raw log and `env` are deleted; a `chmod 000` dir in `out/`: everything removed, `final.json` written; a broken `.cld/config.toml` does not block finalize; `lastfailed` kept; summary line; adversarial 16 KiB summary-like line done in under 1 s; line count equal before and after; busy lock skipped |
| | `TestUntrustedOut` | symlinked, directory and FIFO `log`/`exit`/`lastfailed` (no hang); oversized `lastfailed`; unreadable `log` |
| | `TestSweep` | each step of 5.9; busy lock skipped; host-route exempt; failing docker harmless; 20 s budget (patched clock); a large raw log is left unfinalized when the time left is short, finalized by `tests sweep`; `tests sweep` prints items of every session |
| `tests/test_broker_run_tests.py` (rewrite) | `TestDispatchRunTests` | `docker run -d --rm --init`, name, three labels, `/results` mount, the `<run>/env` mount, env values, plan argv; start output has no `suite:` line; old-image refusal; conflicted revision refused; a refused cache flag is 80 with no run dir and no `docker run`; existing repo/agent/venv cases kept |
| | `TestStartLocking` | the fake `docker run` finds the run lock held; cancel during start writes `cancel.json` and start ends `cancelled` (81), before and after `docker run`; after `docker run` the container is removed at once with no `docker exec`; failed `docker run` calls `docker rm -f`; sweep skips the locked run |
| | `TestTestsOps` | `status` list and detail; list of 51 runs shows the newest 50 and `showing 50 of 51`; `log` tail and `--from` paging; a secret across a 64 KiB page edge is fully masked; a 100 KiB line is cut and paging advances; a 2 MiB live line gives the notice; the same `--from` gives the same line before and after finalize; partial last line hidden live; `wait` exit 0-5, 86, 124 (patched clock, budget from request start); `cancel` exec argv, `rm -f` after the grace, not-running refused; foreign id refused |
| | `TestLastFailed` | source pick by repo; cancelled and timed-out runs skipped; unfinalized ended run finalized on demand; seeded file; no source refused |
| `tests/test_broker_config.py` (new) | `TestConfigAction` | sources, legacy marks, warnings, per-section errors, masking, error exit 81 |
| `tests/test_broker_core.py` | registry pin | the 9 table |
| `tests/test_broker_shared.py` | | `cld_conf_get` cases (`:544-570`) move to settings; `resolve_secrets_env_file` takes the subdir |
| `tests/test_broker_graphql.py` | | config cases on `[broker.server]` and legacy keys; a bad `[broker.tests]` value does not block `status` or `start`; `TZ` and `POETRY_INSTALL_ARGS` in the start argv; note in the denial |
| `tests/test_runner_entrypoints_sh.py` | | runtests split from graphqlserver: git checkout of a commit id, of a hidden commit, on a git store; a replace ref does not swap the commit; nothing written to the store; no checkout-only git environment reaches pytest (a temp `git init`/`add`/`commit` in a test works); results mode writes `events`, `log`, `exit`; a failing body's code lands in `exit` (not lost to `set -e`); a fake `timeout` receives grace and left; past deadline writes `deadline`, `done 124` and `exit`; deadline hit with a fake `timeout` exiting 137 writes `deadline`; a natural end after the deadline writes none; results mode without a deadline is a setup failure (`events` = `start`, `done 2`); `.env` setting `CLD_RT_*`, `PYTEST_ADDOPTS`, `POETRY_INSTALL_ARGS` or `rt_results_dir` changes nothing; an empty `PYTEST_ADDOPTS` stays empty; `.env` may set `TZ` when the broker did not, broker-set values still win, in runtests and in the graphqlserver entrypoint; SIGINT via the pid file stops a sleeping fake pytest and `exit` is written; log cap gives `log_limit`; standalone output unchanged |
| `tests/test_config.py`, `tests/test_docker.py` | | no warning for `[broker]` in the repo layer, warning in the user layer; bootstrap reads `broker.project_dir`, then `pyproject_dir` |

### 10.2 Manual host checks (`MANUAL_TESTS.md`, new section)

1. `docker run --rm --entrypoint date -e TZ=Europe/Prague runtests:latest` prints CET or CEST.
2. lide (`project_dir = "api"`): `run-tests --repo lide tests/unit -x` returns an id within seconds;
   `wait` ends `finished`, exit 0.
3. Edit a file right after `run-tests`: the run tests the old content (`log` shows it).
4. `jj log` in the ticket shows no runner commit during or after the run; `jj workspace list` on
   the host shows no runner workspace.
5. diskuze long run: `status` shows `progress` and `idle`; `log --from` pages the whole log;
   `wait` returns 124 and again until the end, each call under 600 s wall time.
6. `cancel` during pytest: gone within the grace, DB teardown ran, state `cancelled`. During install: same.
7. `--max-runtime 60` on a long run: `timed_out`, `wait` exit 86.
8. Kill the client during `wait`: `status` still works, the run continues.
9. `--lf` after a failing run reruns only the failures; after a clean run it is refused. `--ff` and
   `--sw` are refused with exit 80 and the `--lf` hint.
10. Old image: `run-tests` refused with the rebuild hint.
11. A test symlinking `/results/log` to a host file: `log` shows nothing of it.
12. `TESTS_LOG_MAX_BYTES=1048576` and a test that prints forever, run with `-s` (pytest captures
    test output otherwise, so the cap would not fire): `log_limit`.
13. Remove the session container mid-run: the next call cancels the run as `orphan`.
14. A `.env` value printed by a test is `<redacted:env>` in `log` during the run and in `<run>/log` after.
15. `cld broker config` in a repo with only legacy keys shows them marked `legacy`.

## 11. Implementation packages

| # | Package | Files | Depends on | Exit criterion |
|---|---|---|---|---|
| 1 | **Settings model** (per-section) | `broker/cld_broker/settings.py` (new), `tests/test_broker_settings.py` (new) | none | `test_broker_settings.py` passes |
| 2 | **Runner images** | `runtests/entrypoint.sh`, `runtests/Dockerfile`, `runtests/README.md`, `graphqlserver/Dockerfile`, `tests/test_runner_entrypoints_sh.py` | none | entrypoint tests pass; `bash -n` clean |
| 3 | **cld side** | `cld/config.py`, `cld/docker.py` (bootstrap), `cld/cli_container.py` (help text), `tests/test_config.py`, `tests/test_docker.py` | none | those tests pass |
| 4 | **Run store, part 1**: ids, layout, locks, meta, `env` copy, active limit, untrusted reads, container probe, state | `broker/cld_broker/testruns.py` (new), `tests/test_broker_testruns.py` (new) | none | `TestRunStore`, `TestRunState`, `TestContainerProbe`, `TestUntrustedOut` pass |
| 5 | **Test planning** | `broker/cld_broker/testplan.py` (new), `tests/test_broker_testplan.py` (new) | 1 | `test_broker_testplan.py` passes |
| 6 | **Run store, part 2**: finalize (`.env` path from `meta.json`, no settings), sweep, retention | `broker/cld_broker/testruns.py`, `tests/test_broker_testruns.py` | 4 | `TestFinalize`, `TestSweep` pass |
| 7 | **Settings wiring and `config`**: delete `cld_conf_get`, `resolve_secrets_env_file(subdir)`, core step 10, graphql settings and env, `config` action | `host.py`, `secrets.py`, `core.py`, `actions/graphql.py`, `actions/config.py` (new), `actions/__init__.py`, `tests/test_broker_shared.py`, `tests/test_broker_graphql.py`, `tests/test_broker_config.py` (new), `tests/test_broker_core.py` | 1 | those files pass; no `cld_conf_get` left (`grep`) |
| 8 | **Actions `run-tests` and `tests`** | `actions/run_tests.py`, `actions/__init__.py`, `tests/test_broker_run_tests.py`, `tests/test_broker_core.py`, `broker/cld-brokerctl.sh` (`sweep`), `broker/broker.conf.sample` (5.11) | 2 (contract), 5, 6, 7 | those files and the whole suite pass |
| 9 | **Docs and skills** | `broker/README.md`, `docs/design-broker-core.md` (§2.2, §3.2), `docs/design-cld-broker.md:349-363`, `.claude/skills/broker-run-tests/SKILL.md` (rewrite: start, `wait`, timeout advice, paths relative to the project dir (shown by `cld broker config`), no argument rewriting, `tests.addopts` come first and the agent's args override them (7.4 step 5), follow the repo's own rules such as never `integration` and `json` in one run, `--lf`, the refused cache flags of 7.4 step 2 (exit 80; use `--lf` instead), `log --from`, exit codes, no `-n logical`), `.claude/skills/broker-graphql-server/SKILL.md:78`, `.claude/skills/code-checks/SKILL.md:157`, `CLAUDE.md` (Broker line), `MANUAL_TESTS.md` (10.2; update `:75`, 7.4, 9.x, 10.8, 11.1 `run-tests` lines), `README.md:426,446`, `broker-setup-home.md:107,134`, `docs/graphql-mcp.md:38-53`, `docs/quick-start-graphql-mcp.md:40-58`, `graphqlserver/README.md:66`, `cld/mcp/graphql.py:99` docstring, `imgs/claude-devcontainer/container-init.sh:20,119`, `prompts/personas/task-agent.md:77-83`, `prompts/personas/agent.md:15`, `cld/config.default.toml:48`, `cld/cli.py:783` (help text) | 8, 2 | no doc presents `pyproject_dir`/`graphql_command` as the main form, `run-tests` as blocking, or suites/`--suite` (`grep`) |
| 10 | **Host verification** (operator) | none | 9 | every 10.2 check recorded in the ticket notes |

Parallel: 1, 2, 3 and 4 together. Then 5 and 7 (after 1) and 6 (after 4) together. Then 8.
Sizes: 4 and 8 are the largest; each reads this doc, `actions/jobs.py` and its own files only.

## 12. Resolved questions (user answers, 2026-11-26 and 2026-11-27)

1. `wait` exit codes: pytest's 0-5 for `finished`, 86 for other ends, 124 still running.
2. `wait` blocks on the broker side in one ssh call, not client polling.
3. `TESTS_MAX_RUNTIME` default stays 7200 s. ("Suites shorten runs" superseded by 29:
   `tests.max_runtime` and `--max-runtime` do.)
4. `TESTS_MAX_ACTIVE` is 2 per session.
5. Retention 3 days, log cap 32 MiB, no total-size cap.
6. Bad settings refuse the request (D13); no fallback.
7. The runner checkout has no `.jj`/`.git` (D5); tests lose VCS metadata.
8. Runs are cancelled only when their session container is removed, not when it stops.
9. Legacy flat keys keep working, with a `config` warning.
10. `wait` maximum is 420 s.
11. `log` pages by line (`--from LINE`), not by byte offset.
12. A pytest exit outside 0-5 ends as `crashed`, `wait` 86.
13. *Superseded by 31:* plugin path options written `--opt=value`; no argument is rewritten.
14. **Changed by the user:** `--ff`, `--sw` and the other flags that read an earlier run's pytest
    cache are refused with 80 (list in 7.4 step 2), not passed through with a warning. `--lf` stays.
15. A conflicted revision is refused (81).
16. A live line over 1 MiB is not shown live; after the run it is cut at 1 MiB (17).
17. Log past the cap: keep and mask only the first `TESTS_LOG_MAX_BYTES` (32 MiB), cut any single
    line over 1 MiB, show a notice "log passed the cap" in `status` and `log`.
18. `.env` cannot override broker-set variables or the runner's internal values; broker settings win.
19. `wait --timeout` <= 15: the end reserve shrinks to a third of the timeout; the reply prints the
    real elapsed time.
20. `TESTS_KEEP_DAYS` minimum 1.
21. Runner containers carry a label identifying the broker's runs root; the stray sweep removes only
    matching containers.
22. `timed_out` only when the time limit stopped the run; a natural end after the deadline is
    `finished`; results mode without a deadline is a setup failure.
23. *Superseded by 29:* suite-path tokens as selections.
24. *Superseded by 31* for pytest args (no `..` refusal, no `./` cleanup). Still valid: settings
    paths refuse `.` and `..` parts, except a bare `.` (legacy `pyproject_dir`: see 32).
25. A user cancel wins over a later overdue cleanup: the run stays `cancelled` even when a `deadline`
    mark is present (5.4).
26. A caller sees sweep messages only about its own runs; other runs' messages go to the broker
    request log. The 1 MiB line-cut notice is stored in `final.json` and shown on `log` pages (5.9,
    6.3).
27. `.env` may set a variable the broker did not set (e.g. `TZ` when the settings set no timezone);
    broker-set values still win; the same rules apply in the server image (6.2, 8.1, 8.2).
28. `TESTS_CANCEL_GRACE` is at least 1 (5.11). `install_args` values allow only shlex-safe characters
    `[A-Za-z0-9@%+=:,./_-]` (7.2).
29. No suites: no `[broker.tests.suites.*]`, `default_suite`, `one_suite_per_run`, `--suite`,
    inference, selection detection or "outside suite" refusal. Rules such as never mixing
    `integration` and `json` go to each repo's agent instructions and the skill (D25).
30. `tests.addopts` are the default pytest options, passed as `PYTEST_ADDOPTS`; the agent's args
    follow untouched and override single-value options (7.4 step 5).
31. No path cleanup: the broker rewrites no argument; paths are relative to the project dir, which
    the skill explains and `cld broker config` shows (6.4).
32. A legacy flat `pyproject_dir` with `.` parts is normalised with a warning; `[broker]
    project_dir` stays strict (7.2).
33. A request's sweep skips finalizing a run whose raw log would not fit the time left in its
    budget, estimated at the conservative 256 KiB/s floor (measured about 3.6 MiB/s typical, 0.39
    MiB/s hostile; a 20 s budget covers about 5 MiB), so a larger run is finalized by its owner's
    `tests status ID`/`log`/`wait` or the host sweep (5.9).
34. A cancel seen by `run-tests` right after `docker run` removes the container at once and records
    `cancelled`, with no graceful wait (5.3 step 7).
35. The host `tests sweep` runs with no caller and prints every message to the operator (5.9).
36. `tests status` without an id shows the newest 50 runs plus a `showing 50 of N` line (4.3).
