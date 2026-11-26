# Broker core rewrite: a small core, separate actions, sshd-proved callers

**Status:** design, not built. **Date:** 2026-11-24.
**Replaces:** the dispatch, caller and output parts of `broker/cld-broker.py`; amends
`docs/design-cld-broker.md`.
**Scope:** the host broker (`broker/`), the container client (`cld/broker.py`,
`cld/cli_container.py`), the launcher's key wiring (`cld/docker.py:stage_broker`), the operator
scripts (`cld-brokerctl.sh`, `keygen.sh`) and their docs. Compatibility is not kept: client and
server ship together.

## 1. Problem

1. **Caller identity is not authenticated.** One shared key sits in every container
   (`broker/sshd_cld_broker.conf:14-20`, `cld/docker.py:1440-1478`). The client sends its session
   name from its own environment (`cld/broker.py:118`) and the broker trusts it
   (`broker/cld-broker.py:2162-2175`, `838-847`). Any container can act as any session:
   `require_ticket` (`1283`), task-agent ownership (`1191-1194`) and job scoping (`1357`) can be
   faked.
2. **No action registry or contract.** `resolve_action` runs any global `action_*` function
   (`2154-2159`). Every action parses `--repo`, checks options and checks the caller kind on its
   own (`1096`, `1142-1194`, `1241-1280`, `2077`). No test pins the exposed set.
3. **The core loses control once an action runs.** Several actions `_exec` and replace the
   process (`238-245`; used at `1024`, `1194`, `1565`, `1598`, `1604`). Refusals use exit 2 and 3,
   which collide with child codes such as pytest's (`_out_strict`, `225-231`). Masking runs only on
   the graphql paths (`1887`, `1985`, `2103`). There is no top-level error handler and no request
   log. Test output, which can include the `.env` the runner sources
   (`runtests/entrypoint.sh:100-131`), returns unmasked.

Two client issues: a hand-written list of actions that snapshot first (`cld/broker.py:33-35`),
and a hard-coded login `"zet"` (`cld/broker.py:31`).

## 2. File layout

### 2.1 Deployment facts and the decision

- The broker runs as the sshd `ForceCommand` with the host's system `python3`, no venv
  (`broker/cld-broker.py:1`, `45-46`). It is installed by copying the single file:
  `broker-setup-home.md:33` copies it to `~/.cld/broker/cld-broker.py`, and `:65` points
  `ForceCommand` there. The older `/etc/cld` + `/opt/cld` variant (`broker/README.md:106-122`,
  `broker/sshd_cld_broker.conf:12-23`) is not what `cld-brokerctl.sh` assumes
  (`cld-brokerctl.sh:12`, default `~/.cld/broker`).
- The host `cld` is a poetry venv inside the operator's checkout (`README.md:17-24`). The broker
  only runs it as a subprocess (`broker/README.md:110-111`).
- Tests load the script from its file (`tests/test_broker_script.py:32-36`).

**Decision.** The broker stays stdlib-only and does not import `cld` (section 8, decision 1). It
becomes a package directory plus a thin entry script. `cld-brokerctl install` copies both into
`$CLD_BROKER_DIR` (default `~/.cld/broker`). The entry script's own directory is `sys.path[0]`, so
`import cld_broker` finds the installed copy. The install is a copy, never a symlink: Python
resolves a symlinked script to its real directory, which would run the live checkout. Only the
home layout is documented from now on.

### 2.2 Files

Core (all under `broker/`):

| File | Status | Holds |
|---|---|---|
| `cld-broker.py` | changed: shrinks to the entry | `from cld_broker.core import main; main()` |
| `cld_broker/__init__.py` | new | empty |
| `cld_broker/contract.py` | new | exit codes, `BrokerError` family, `Kind`, `OptionSpec`, `Op`, `Action`, `Caller` protocol, `Request`. Imports nothing from the package, so actions and core both import it without a cycle |
| `cld_broker/core.py` | new | `main`, `handle`, both routes, wire decoding, `parse_options`, the checks before an op, end handling, error handler, request log |
| `cld_broker/caller.py` | new, from `823-946`, `2143-2149` | `SESSION_ENV`, `session_ok`, `container_state`, `LabelCaller`, `CliCaller`, `identify_ssh` |
| `cld_broker/output.py` | new, from `1718-1757` | `Masker`, `masked_streams`, `run_child`, `cap_output` |
| `cld_broker/host.py` | new, from `74-271`, `793-821` | `CONF`, `load_conf`, `setting`, `parse_env_text`, capture helpers, `out_strict`, `label`, `is_repo`, `host_registry` |
| `cld_broker/settings.py` | new | the repo's `[broker]` settings from `<repo>/.cld/config.toml`, with the legacy flat keys (`docs/design-broker-test-jobs.md` §7) |
| `cld_broker/testplan.py` | new | pure run planning: the leading `--max-runtime`, refused cache flags, `tests.addopts` env, runtime (`docs/design-broker-test-jobs.md` §7.4) |
| `cld_broker/testruns.py` | new | the background run store: ids, locks, `meta.json`, state probe, finalize, sweep, retention (`docs/design-broker-test-jobs.md` §5) |
| `cld_broker/store.py` | new, from `414-791` | store validation, `host_jj`, `host_git`, `store_mounts`, `require_jj_image`, `forget_workspace`, `commit_id` |
| `cld_broker/secrets.py` | new, from `273-412`, `952-967` | `SecretsRefused`, `Secrets`, the resolver, the stage dir, `resolve_secrets_env_file` |
| `cld_broker/runner.py` | new, from `773-783`, `983-1020` | `docker run` arguments shared by run-tests and graphql: `store_container_args`, venv cache, ssh-agent mount |

Actions (under `broker/cld_broker/actions/`):

| File | Status | Action and ops |
|---|---|---|
| `__init__.py` | new | `REGISTRY`, built from an explicit tuple of the six modules' `ACTION` |
| `run_tests.py` | new, from `1023-1036` | `run-tests` (start a background run) and `tests` (status, log, wait, cancel, sweep) |
| `config.py` | new | `config`: the effective repo broker settings with their sources |
| `listing.py` | new, from `1039-1066` | `list-containers`, `list-repos` |
| `task_agent.py` | new, from `1069-1194` | `task-agent` start, status, logs, shutdown |
| `jobs.py` | new, from `1197-1625` | `run` and `chain`: start, status, cancel |
| `graphql.py` | new, from `1628-2114` | `graphql` start, stop, restart, status, logs, query, introspect, endpoints, sweep |

The commented `action_lint` template (`2117-2125`) is deleted; `broker/README.md` "Adding an
action" replaces it. There is no lint action today.

Container and launcher side:

| File | Status | Change |
|---|---|---|
| `cld/broker_keys.py` | new | per-session key registry (section 4) |
| `cld/docker.py` | changed | `stage_broker(cfg, session)` registers the key; call sites `783`, `928` |
| `cld/config.py`, `cld/config.default.toml` | changed | `broker_dir` replaces `broker_key` and `broker_known_hosts`; user-only key |
| `cld/ticket.py`, `cld/cli.py` | changed | `unregister` in `_stop_and_remove` (`ticket.py:357`) and `_stop_and_remove_container` (`cli.py:215`) |
| `cld/broker.py` | changed | client, section 5 |
| `cld/cli_container.py` | changed | `--repo` as a field, new error texts |

Operator side: `broker/cld-brokerctl.sh`, `broker/keygen.sh`, `broker/sshd_cld_broker.conf`,
`broker/broker.conf.sample` changed (section 4.6).

Docs and prompts: `broker/README.md`, `broker-setup-home.md`, `docs/design-cld-broker.md`
(pointer to this file), `MANUAL_TESTS.md`, skills `broker-run-tests`, `broker-graphql-server`,
`broker-run-chain` (exit-code and key rows), `imgs/claude-devcontainer/container-init.sh:9-12`
(comment naming the `zet` default), and the comments that name `broker/cld-broker.py` in
`cld/log.py:183-189`, `cld/names.py:7`, `cld/manifest.py:35`, `cld/config.py:94-105`,
`cld/vcs/jj.py`, `cld/vcs/git.py`.

Tests: section 6. `pyproject.toml` gains `pythonpath = ["broker"]` under
`[tool.pytest.ini_options]`, so tests `import cld_broker`.

Deleted: `tests/test_broker_script.py` (split, section 6.5), the shared `broker_key` files and the
config keys `broker_key`, `broker_known_hosts`.

## 3. Core contract

### 3.1 Registration

Each action module defines one module-level `ACTION`. `actions/__init__.py` lists the modules
explicitly; there is no discovery. Types in `contract.py`:

```python
Kind = Literal["ticket", "task-agent", "host"]          # "host" is the cld-brokerctl route
RepoNeed = Literal["none", "optional", "mounted", "registry"]
RevisionNeed = Literal["none", "optional", "required"]
SecretsNeed = Literal["none", "read", "staged"]

class OptionSpec(NamedTuple):
    values: Mapping[str, str]                # spelling -> field; takes a value
    flags: Mapping[str, str] = {}            # spelling -> field; takes none
    repeatable: frozenset[str] = frozenset() # fields that may repeat

@dataclass(frozen=True)
class Op:
    run: Callable[[Request], int]
    kinds: frozenset[Kind]
    repo: RepoNeed = "none"
    revision: RevisionNeed = "none"
    secrets: SecretsNeed = "none"
    options: OptionSpec | None = None        # None: args reach the op raw

@dataclass(frozen=True)
class Action:
    name: str
    ops: Mapping[str, Op]                    # key "" for an action without an op word
```

A `revision` or `secrets` need other than `"none"` requires a `repo` need of `"mounted"`.

### 3.2 The registry

`ALL = {"ticket", "task-agent", "host"}`. This table is the contract; a test pins it (6.2).

| Action | Op | Kinds | repo | revision | secrets | options |
|---|---|---|---|---|---|---|
| run-tests | | ALL | mounted | required | read | raw; own leading-option parse (`--max-runtime`) |
| tests | status | ALL | optional | none | none | raw, at most 1 |
| tests | log | ALL | optional | none | none | values `--tail --from` |
| tests | wait | ALL | optional | none | none | values `--timeout` |
| tests | cancel | ALL | optional | none | none | raw, exactly 1 |
| tests | sweep | host | none | none | none | raw, none |
| config | | ALL | mounted | none | read | raw, none |
| list-containers | | ALL | none | none | none | raw, at most 1 |
| list-repos | | ALL | none | none | none | raw, none |
| task-agent | start | ticket, host | registry | none | none | values `-n --name -p --prompt --branch -m --model -r --revision --peer` (peer repeatable), flag `--shared-anchor` |
| task-agent | status | ALL | none | none | none | raw, at most 1 |
| task-agent | logs | ALL | none | none | none | values `-n --tail` |
| task-agent | shutdown | ALL | none | none | none | flag `--all` |
| run, chain | start | ticket | mounted | none | none | values `-n --name -m --model -p --prompt -r --revision` |
| run, chain | status | ticket | optional | none | none | raw, at most 1 |
| run, chain | cancel | ticket | optional | none | none | raw, exactly 1 |
| graphql | start, restart | ALL | mounted | required | staged | raw, none |
| graphql | stop | ALL | mounted | none | none | raw, none |
| graphql | status | ALL | mounted | optional | none | raw, none |
| graphql | logs | ALL | mounted | none | read | raw, at most 1 |
| graphql | query, introspect, endpoints | ALL | mounted | none | read | raw |
| graphql | sweep | host | none | none | none | raw, none |

Kinds keep today's reach with one change: `task-agent start` is now for `ticket` and `host` only,
matching design D14 ("agents never spawn", `docs/design-task-agents.md:953`); a task-agent could
spawn before. `run`/`chain` stay ticket-only (`require_ticket`), and the sweep stays host-only
(`main_cli`, `2189`). `graphql logs` and `query` now read the `.env` so its values are masked; a
raw-URL query against a repo whose `.env` is refused is now denied too (accepted). Positional
rules that are domain rules stay in the op: `@ref` positionals, chain `@<name>`, job names, the
logs tail count, "a name or `--all`" for shutdown.

The `tests` ops find runs by session and id, so `repo` is `optional`: a leading `--repo` is
accepted and ignored, as for `run status` (`actions/jobs.py:408`). Every call still snapshots
(`cld/broker.py:126-128`), but only `run-tests` uses the result. `config` reads the repo's
`[broker]` settings with `secrets="read"` so a `.env` value inside a command stays masked.

### 3.3 Checks before the op runs

`core.handle` runs these in order and calls the op only if all pass:

1. **Route.** Non-empty argv selects the host route, empty argv the ssh route. sshd never passes
   arguments, so argv is a safe selector (as today, `2210-2218`).
2. **Identity** (section 4.4). ssh: `caller.identify_ssh(env)`. Host: `CliCaller` from flags.
3. **Wire.** ssh: `SSH_ORIGINAL_COMMAND` must be exactly `request`; the body is read from stdin,
   at most 1 MiB, JSON with exactly the keys `v` (must be `1`), `action` (str), `repo` (str, `""`
   for none) and `args` (list of str). Host: the same fields from argparse.
4. **Lookup.** Unknown action: bad request. For an action with named ops, `args[0]` is the op;
   missing or unknown op: bad request.
5. **Kind.** `caller.kind` not in `op.kinds`: denied.
6. **Repo field.** A non-empty `repo` with need `none`: bad request.
7. **Options.** With an `OptionSpec`, `parse_options` splits `args`. Rules: `--` is refused; a
   listed value spelling takes the next token as its value whatever it looks like; a long
   spelling also takes `--name=value`; a listed flag takes nothing and refuses `=`; any other
   token starting with `-` is refused; anything else is a positional; a field given twice is
   refused unless repeatable. Every refusal is a bad request.
8. **Repo.** `none`: `None`. `optional`: `caller.repo(sel)` if a selector was given, else
   `None`. `mounted`: `caller.repo(sel)` (single-repo default, as `LabelCaller.repo` today).
   `registry`: mounted name first, then the host registry (`resolve_task_agent_repo`, `1114`).
9. **Revision.** `caller.revision(repo)`. `required` and `None`: denied.
10. **Secrets.** `load_settings(repo).base.project_dir` picks the directory; `staged`:
    `resolve_secrets_env_file(repo, project_dir)`. `read`: the same with
    `stage=False`. Every `.env` value of 8 or more characters becomes a mask literal.

Store validation stays where host jj and runner mounts need it (`host_jj`, `store_mounts`): the
op calls core functions that validate. `StoreRefused` and `SecretsRefused` subclass `Denied`, so
a refusal anywhere ends the same way.

### 3.4 What the op receives

```python
@dataclass(frozen=True)
class Request:
    caller: Caller              # name, kind, repo(), mounted_repo(), revision(), ssh_agent()
    action: str
    op: str
    repo: str | None            # resolved host path
    revision: str | None
    secrets: Secrets | None
    args: list[str]             # raw args, or the positionals when the op has an OptionSpec
    options: Mapping[str, list[str]]
    flags: frozenset[str]
    masker: Masker              # add_literals() for values the op itself learns
```

`Caller` gains `kind: Kind`. `LabelCaller.kind` is the container label; `CliCaller.kind` is
`"host"`.

### 3.5 Child processes and the end of an op

- An op returns an `int`: its result. It never calls `sys.exit`, `os.exec*`, `os.chdir`, and
  never writes `os.environ`. A test scans the action sources for these (6.2).
- `output.run_child(argv, *, cwd=None, env=None) -> int` replaces `_exec`. Stdin is
  `/dev/null`. Stdout and stderr are pipes, pumped line by line by two threads into the broker's
  masked `sys.stdout` and `sys.stderr`. It returns the child's code, `128 + N` for a signal. A
  missing or non-executable binary raises `HostError`.
- `cwd` replaces `os.chdir` (`1187`, `1561`, `1601`); `env` replaces the `os.environ` edit of
  `stage_agent_socket` (`1085`).
- Disconnect: on `SIGHUP`, `SIGTERM` or a broken pipe on the broker's own output, `run_child`
  sends `SIGTERM` to the child, waits 10 s, then `SIGKILL`. A signal is recorded by its handler,
  a broken pipe by the pump that saw it (`SIGPIPE`); either way the pumps drain and `run_child`
  raises `Disconnected` with `128 + N` (141 for a broken pipe). The request log records the
  outcome `disconnected`. `docker run` forwards `SIGTERM` to the runner; the detached chain
  runner has its own session (`cld/cli.py:987-999`) and survives.
- Captured lookups keep `host.capture` / `host.out`; their output never reaches the client.
  `_out_strict` becomes `host.out_strict`, which raises `HostError` instead of `sys.exit`.
- `_die(msg, 2)` becomes `raise BadRequest(msg)`, `_die(msg, 3)` becomes `raise Denied(msg)`.
  An op's own failure that is a result, not a refusal (graphql HTTP non-2xx, a server that died
  while starting), prints why and returns 1.

### 3.6 Exit codes

| Code | Meaning | Raised by |
|---|---|---|
| 0-79, 84-255 | the op's result; for a child-running op, the child's own code | op |
| 80 `EXIT_BAD_REQUEST` | malformed request: wire, unknown action or op, options, repo field | `BadRequest` |
| 81 `EXIT_DENIED` | a rule or precondition refused it: identity, kind, repo, store, secrets, revision, state (no server, job cap) | `Denied` and subclasses |
| 82 `EXIT_BROKER_ERROR` | broker or host failure: an unexpected exception, a missing binary, a host command that must not fail | `HostError`, any other exception |
| 83 `EXIT_RESERVED_CHILD` | the op returned 80-83 (in practice a child did); the original code is on stderr and in the log | core |

255 stays ssh's own (connection or key failure), never the broker's. pytest uses 0-5, docker
125-127, jj and typer 1-2, so 80-83 do not collide in practice; the remap makes it exact.

### 3.7 Masking

- `core.handle` wraps `sys.stdout` and `sys.stderr` for the whole request (`masked_streams`).
  Each is a `TextIOWrapper` over a binary masking writer, so `print`, `.buffer.write` and the
  `run_child` pumps all pass through it. Nothing else writes fds 1 and 2.
- Masking is per complete line. A partial line is held until its newline, the end of the
  request, or 1 MiB (then masked as a chunk; a value split across that boundary can leak,
  accepted).
- Patterns: today's four (`1727-1732`), unchanged, still duplicating `cld/log.py`.
- Literals: every `.env` value of 8+ characters (3.3 step 10) and whatever an op adds
  (`req.masker.add_literals`, e.g. the graphql alias auth and cookie values). Replaced longest
  first by one alternation, with `<redacted:env>`.
- Matching is done on the original text, so a literal equal to a keyword cannot disable a
  pattern and a literal URL is hidden whole, not just its userinfo. All ranges from the four
  patterns and the literals are collected. The leftmost span wins, and the longest one at the
  same start. Overlapping ranges merge into one ending at the furthest end; a merged range that
  contains any literal gets the literal marker, so no echoed group can print a secret and no
  tail of a secret survives.
- This covers run-tests output, all graphql paths, task-agent and job output, and the broker's
  own error messages.

### 3.8 Request log

- One JSON line per request, appended at the end of `handle` (in `finally`), to
  `setting("REQUEST_LOG")`, default `~/.cld/broker/requests.log`, created `0600`.
- Fields: `ts` (ISO 8601 UTC), `ms`, `route` (`ssh`/`host`), `session`, `kind`, `action`, `op`,
  `repo` (the selector), `args` (masked; each at most 256 chars, all at most 2 KiB), `exit`,
  `outcome` (`ok`, `failed`, `bad_request`, `denied`, `error`, `disconnected`), `reason` (masked
  message for a refusal or error), `traceback` (masked, `error` only). Fields not yet known are
  `null`. Denied identities are logged too.
- At open, a file over 5 MiB is renamed to `requests.log.1` (one generation).
- A log write failure prints one warning on stderr and never changes the exit code.

### 3.9 Error handling

```
handle():
    with masked_streams(masker):
        try: identity, wire, lookup, checks, op.run(req)
        except BadRequest / Denied / HostError as e: print "cld-broker: <label>: <e>" on stderr
        except Exception: print "cld-broker: internal error (<type>) -- see the request log";
                          traceback only to the log
        finally: remap 80-83, write the log line
    return code
```

`main()` = `host.load_conf()`, then `sys.exit(handle(sys.argv[1:], os.environ, sys.stdin.buffer))`.
`handle` itself never exits and never loads the config, so tests call it in-process. On the host
route an argparse `SystemExit` maps to 0 for `-h` and to 80 otherwise.

## 4. Caller identity

### 4.1 Mechanism

Each session gets its own ed25519 key. Its `authorized_keys` line fixes the session:

```
restrict,environment="CLD_BROKER_SESSION=t.lide-1" ssh-ed25519 AAAA... cld-broker:t.lide-1
```

sshd checks key possession and then sets `CLD_BROKER_SESSION` from the matched line. The sshd
config allows only that name: `PermitUserEnvironment CLD_BROKER_SESSION` (pattern-list form,
`sshd_config(5)`). `ForceCommand` stays; it overrides a key's `command=` anyway (`sshd(8)`:
"may be superseded by an sshd_config(5) ForceCommand directive"). `restrict` does not turn off
`environment=`. No `AcceptEnv`, so the client cannot send the variable.

Rejected: **`ExposeAuthInfo`** plus a broker-side key-to-session lookup: it works, but puts a
second reader of the registry format in the stdlib broker. **Per-key `command=`** without
`ForceCommand`: a line without it would give a shell. **`AuthorizedKeysCommand`**: needs a
root-owned program.

### 4.2 Generation and registration (launch)

`stage_broker(cfg, session)` (host-side, at every `docker run` of a ticket or task-agent) calls
`broker_keys.register(cfg, session) -> Path`:

1. `session` must match the broker's session format (`[A-Za-z0-9][A-Za-z0-9_.-]*`, no `..`);
   else `ValueError`.
2. `cfg.broker_dir` must exist with `broker_authorized_keys`. It must not lie inside
   `cfg.mailbox_root`, `~/.claude`, or any `home_mounts_always` / `home_mounts_devcontainer`
   entry: those reach containers, and another session's private key there is an impersonation.
   Else `BrokerKeyError`.
3. `sessions/<session>/` is created `0700`; old key files there are removed;
   `generate_key(path, "cld-broker:<session>")` runs `ssh-keygen -q -t ed25519 -N '' -C <comment>
   -f <path>` and returns `"<type> <base64>"`.
4. Under `flock` on `broker_authorized_keys.lock`: read the file; drop the managed line of this
   session (managed = last field `cld-broker:<name>`); sweep (4.3); append the new line; write a
   `0600` temp file in the same dir, `fsync`, `os.replace`. Operator lines are kept verbatim.
5. Return `sessions/<session>/key`.

`stage_broker` then mounts that key read-only at `/run/secrets/broker-key`,
`<broker_dir>/known_hosts` at `/run/secrets/broker-known-hosts`, and sets
`CLD_BROKER_ENDPOINT=<user>@<host>:<port>`: the configured `broker_endpoint`, with
`getpass.getuser()` prefixed when it has no `user@` (the sshd's `AllowUsers` is the operator who
runs cld). `BrokerKeyError` is logged as an error and the container launches without the broker,
as a missing key does today (`docker.py:1456-1458`).

`broker_dir` is a user-only key (`config.py:111`): a repo's `.cld/config.toml` is agent-writable
and must not name the directory whose files the launcher rewrites.

### 4.3 Removal and stale entries

- **Removal.** `broker_keys.unregister(cfg, session)` drops the line and deletes
  `sessions/<session>/`. Called from `ticket._stop_and_remove` and
  `cli._stop_and_remove_container`, the two helpers every shutdown, reap and recreate path uses.
- **Stop (pause) keeps the entry.** A warm start (`ticket.py:242`) re-runs the same container,
  whose bind mount needs the key file. The broker refuses any session whose container is not
  running (4.4), so a stopped container's key opens nothing.
- **Sweep.** Inside every `register`: `container_names()` (`docker ps -a --format {{.Names}}`).
  A managed line whose session has no container and whose key file is older than
  `SWEEP_GRACE_SECONDS = 600` is dropped with its directory. The grace protects a concurrent
  launch that registered but has not yet run `docker run`. A failing `docker ps` skips the sweep.
  Session directories without a line are removed by the same rule. This covers containers removed
  outside cld and host reboots; no separate sweep command.
- A relaunch with the same name replaces the line, so an old key of that name stops working.

### 4.4 Broker side

`caller.identify_ssh(env) -> LabelCaller`:

1. `env["CLD_BROKER_SESSION"]` missing: denied, "this key is not bound to a session -- restart the
   container". Not `session_ok`: denied.
2. `container_state(session) -> ContainerState | None` (one `docker inspect` returning running
   state, `org.cld.kind`, `org.cld.repo-root`). `None` or not running: denied. Kind not `ticket`
   or `task-agent`: denied. A task-agent's repo-root must be a repo (`845-846`).
3. The request body carries no session. A body with a `session` key is a bad request (3.3 step 3
   allows exactly four keys).

Everything that used the session now uses a proved one: `--parent` stamping, job records
(`~/.cld/broker-jobs/<session>/`), the `run`/`chain` kind check, graphql server names.

### 4.5 Host route

`cld-brokerctl run [-C repo] [-r revset] [-s session] [--repo name] <action> [args...]` runs the
installed `ForceCommand` with arguments and a cleared environment, as today
(`cld-brokerctl.sh:63-74`). Arguments select the host route; no key, no sshd and no
`CLD_BROKER_SESSION` are involved. `CliCaller` has kind `host`; `-s` names its resources
(default `cld_host_<repo dir>`). `-C` is resolved lazily, only when the op needs a repo, so
`run graphql sweep` works anywhere. `--repo` is accepted only by `registry` ops (task-agent
start); for `mounted` ops `-C` is the repo, as today (`926-930`). Ops whose kinds lack `host`
(run, chain) are denied, as today.

### 4.6 Operator setup

- `keygen.sh <dir>`: host key (unchanged), an empty `broker_authorized_keys` (`0600`), and
  `known_hosts` written to `<dir>/known_hosts` instead of printed. No client key.
- `sshd_cld_broker.conf`: home-layout sample with placeholders, plus
  `PermitUserEnvironment CLD_BROKER_SESSION`, `ForceCommand <dir>/cld-broker.py`,
  `SetEnv CLD_BROKER_CONF=<dir>/broker.conf`, `PidFile`, `UsePAM no` (as in
  `broker-setup-home.md:56-74`).
- `cld-brokerctl.sh`:
  - `install`: copies `broker/cld-broker.py` and `broker/cld_broker/` (source found through
    `readlink -f` of the script itself) into `$BROKER` via a temp dir and `mv`, replacing the old
    copy. No restart needed: each request is a new process.
  - `start` refuses when the config lacks `PermitUserEnvironment CLD_BROKER_SESSION`, or when
    `~/.ssh/environment` or a `SetEnv` line sets `CLD_BROKER_SESSION` (both are operator-owned
    and would override or forge the binding).
  - `graphql-sweep` runs `run graphql sweep`.
  - `requests [N]` tails `$BROKER/requests.log`.
  - The usage line drops the non-existent `-t target` (`cld-brokerctl.sh:6`).
- `broker.conf.sample`: `REQUEST_LOG` documented.
- Migration: run `install`, update the sshd config, `restart`; delete the old `broker_key*`
  files; set `broker_dir` in the user config; recreate running containers (`cld restart`,
  task-agents re-spawned). A warm start of an old container fails, because its mounted shared key
  is gone.

## 5. Client changes

`cld/broker.py`:

- `run_action(action: str, *args: str, repo: str = "", capture: bool = False)
  -> CompletedProcess`. It sends `ssh ... <user>@<host> -- request` with the body
  `{"v": 1, "action": ..., "repo": ..., "args": [...]}` as `input` on stdin (stdin stays
  closed to the caller's own stdin, which the MCP server needs). No session is sent; the
  `SESSION_NAME` read goes.
- `_DEFAULT_USER` goes. `_endpoint()` returns the user from `CLD_BROKER_ENDPOINT`;
  `broker_available()` also requires the `user@` part.
- `_REVISION_ACTIONS` goes. Every `run_action` snapshots first (section 8, decision 2).
- `graphql_op`, `_broker_job_op`, `broker_task_agent_op(op, extra_args, repo="")` pass `repo=`
  instead of a leading `--repo`.
- Constants `EXIT_BAD_REQUEST = 80`, `EXIT_DENIED = 81`, `EXIT_BROKER_ERROR = 82`,
  `EXIT_RESERVED_CHILD = 83`, kept equal to `contract.py` by hand. On 255 the client logs a hint:
  broker down, or this container's key is not registered (restart it).

`cld/cli_container.py`:

- `cld broker <action> [--repo <name>] [args...]`: a leading `--repo <name>` / `--repo=<name>`
  becomes the `repo` field; the rest goes as args. The help lists all seven actions.
- `_task_agent_start_argv` no longer prepends `--repo`; `task_agent_start` passes `repo=`.
- The four "Set `broker_key` (and `broker_known_hosts`)" messages say "set `broker_dir` in the
  host cld config and recreate this container".

`cld/mcp/graphql.py` keeps its calls (`graphql_op` keeps its signature).

## 6. Test plan

Tests run with pytest on the host through the broker's `run-tests` action (the `runtests` image;
background runs are `docs/design-broker-test-jobs.md`).
`pyproject.toml` adds `pythonpath = ["broker"]` so `cld_broker` imports. No test needs real
docker, sshd or ssh-keygen. One case per guarantee; no variations.

### 6.1 Files

| File | Written by | Covers |
|---|---|---|
| `tests/test_broker_core.py` | test-first agent | cases 1-6: registry, identity binding, checks, exit codes, masking, no takeover |
| `tests/test_broker_keys.py` | test-first agent | cases 7-8: key registration, sweep and removal |
| `tests/test_broker.py` | test-first agent adds case 9; client task replaces old ones | client wire and endpoint |

### 6.2 `tests/test_broker_core.py`

Public surface used:

- `cld_broker.core.handle(argv: list[str], env: Mapping[str, str], stdin: BinaryIO) -> int`
- `cld_broker.core.REGISTRY` (read at call time; tests `monkeypatch.setattr` it)
- `cld_broker.actions.REGISTRY: Mapping[str, Action]`
- `cld_broker.contract`: `Action`, `Op`, `OptionSpec`, `Request`, `EXIT_BAD_REQUEST`,
  `EXIT_DENIED`, `EXIT_BROKER_ERROR`, `EXIT_RESERVED_CHILD`
- `cld_broker.caller.container_state(name: str) -> ContainerState | None`, with
  `ContainerState(running: bool, kind: str, repo_root: str)`; `LabelCaller.from_session` looks it
  up as a module global, so tests patch it
- `cld_broker.caller.CliCaller.revision` (patched)
- `cld_broker.output.run_child`
- `cld_broker.host.CONF` (a dict; tests replace it)

Fixtures: an autouse fixture sets `host.CONF` to `{"REQUEST_LOG": tmp/requests.log,
"SECRETS_STAGE_DIR": tmp/stage, "VENV_CACHE_ROOT": ""}` and `HOME` to a temp dir. A helper
`ssh(body: dict, session: str | None = "t.x")` calls `handle([], env, io.BytesIO(json))` with
`SSH_ORIGINAL_COMMAND=request` and `CLD_BROKER_SESSION` in `env`; `container_state` is patched to
a running `ticket`. A fake registry has one action `demo` with op `""` whose `run` records the
`Request` it got. Output via `capfd`.

1. **Registry is pinned.** The set of `(action, op)` pairs in `actions.REGISTRY` equals the 22
   pairs of 3.2, and each op's `(kinds, repo, revision, secrets, options is None)` equals the
   table (task-agent start: `{"ticket", "host"}`).
2. **Identity comes from sshd, not the request.** `ssh({"v":1,"action":"demo","repo":"",
   "args":[]})` with `CLD_BROKER_SESSION=t.x`: exit 0 and the op got `req.caller.name == "t.x"`.
   The same body plus `"session": "t.other"`: exit 80, op not called.
3. **Checks run before the op.** Three requests, op never called in any: `demo` with
   `kinds={"ticket"}` and `container_state` returning kind `task-agent`: 81. Host route
   `handle(["-C", repo, "demo"], ...)` with `kinds={"host"}`, `repo="mounted"`,
   `revision="required"`, `CliCaller.revision` patched to `None`: 81. `demo` with
   `OptionSpec(values={"-n": "name"})` and args `["--force"]`: 80.
4. **Exit-code scheme.** Op returns `output.run_child([sys.executable, "-c",
   "import sys; sys.exit(N)"])`: N=2 gives 2, N=81 gives 83. Action `nope` gives 80. An op that
   raises `RuntimeError("boom")` gives 82, and stderr has `internal error` without `boom`.
5. **Child output is masked.** Host route as in case 3 but with `revision` patched to `"rev1"`
   and `secrets="staged"`; the repo's `.env` holds `DB_HOST=db-internal-host-9`. The op runs a
   child that echoes `db-internal-host-9` on stdout and stderr. The value appears nowhere in the
   `capfd` output; `<redacted:env>` appears on both streams.
6. **Actions never take over the process.** No file under `broker/cld_broker/actions/` contains
   `sys.exit(`, `os.exec`, `os.chdir(`, `os.environ[`, `os.environ.update(`, `os.environ.pop(`.
   Source scan.

### 6.3 `tests/test_broker_keys.py`

Surface: `cld.broker_keys.register(cfg, session) -> Path`, `unregister(cfg, session) -> None`,
`generate_key(path: Path, comment: str) -> str`, `container_names() -> set[str]`.
`Config(broker_dir=..., mailbox_root=...)`. `generate_key` is patched to write `key` and
`key.pub` and return `"ssh-ed25519 AAAA<n>"`; `container_names` is patched. `broker_dir` holds a
`broker_authorized_keys` with one operator line.

7. **Register binds the session.** `register(cfg, "t.x")` twice. It returns
   `<dir>/sessions/t.x/key`; the file has the operator line unchanged and exactly one managed line,
   `restrict,environment="CLD_BROKER_SESSION=t.x" ssh-ed25519 AAAA2 cld-broker:t.x`; mode `0600`.
8. **Sweep and removal.** Managed lines for `t.gone` (key file mtime 1 h ago) and `t.young` (now);
   `container_names` returns `set()`. `register(cfg, "t.new")` drops `t.gone` and its directory and
   keeps `t.young`. `unregister(cfg, "t.new")` drops its line and directory.

### 6.4 `tests/test_broker.py` (client)

9. **Wire and endpoint.** With the existing `configured` fixture and
   `CLD_BROKER_ENDPOINT=me@host:2222`, `run_action("graphql", "start", repo="lide")` runs
   `ssh ... -p 2222 me@host -- request` with `input` JSON
   `{"v": 1, "action": "graphql", "repo": "lide", "args": ["start"]}`; neither argv nor input
   holds the value of `SESSION_NAME`. With `CLD_BROKER_ENDPOINT=host:2222`, `broker_available()`
   is `False`.

### 6.5 Existing tests: deleted, replaced, migrated

`tests/test_broker.py`:

- Replaced: `TestEndpoint` (default user) and `TestRunAction.test_argv_never_becomes_a_command`
  by case 9; `TestSnapshotBeforeRevisionActions` becomes "every action snapshots" (its
  `test_other_actions_do_not_snapshot` is deleted); `TestGraphqlOp.test_repo_becomes_a_leading_repo_flag`,
  `test_no_repo_keeps_v1_argv`, `TestBrokerJobOps.test_repo_leads_the_op` assert the `repo` field.
- Kept: the rest.

`tests/test_broker_script.py` is deleted. Its classes:

- **Deleted, superseded by 6.2:** `TestParseRepoArg`, `TestDecodeArgv`,
  `TestDispatchRunTests.test_malformed_command_denied`,
  `TestJobCallerAndRepo.test_only_a_ticket_may_call`,
  `TestJobStartArgv.test_op_is_required_and_listed`,
  `TestDispatchTaskAgent.test_spoofing_still_denied`, `TestDispatchCli.test_bad_session_denied`.
- **Migrated** (same assertions; new module paths; `SystemExit` code 2 becomes
  `pytest.raises(BadRequest)`, code 3 becomes `pytest.raises(Denied)`; the `_exec` stub becomes a
  `run_child` stub; full-script dispatch uses the new wire with `CLD_BROKER_SESSION` and a
  patched `container_state`; `action_x(caller, argv)` calls become `handle` calls or direct op
  calls with a `Request`). Shared helpers (`_fakebin`, `_make_store`, `_FAKE_JJ_VERSION`,
  `_write_registry`, fixtures `conf`, `runner_image_jj`, `host_jj_version`, `stage`, `repo`) move
  to `tests/broker_fakes.py`. Destination files:
  - `tests/test_broker_shared.py`: `TestLabelCallerRepo`, `TestLabelCallerMountedRepo`,
    `TestHostRegistry`, `TestSessionFormat`, `TestParseEnvFile`, `TestMaskOutput`,
    `TestCapOutput`, `TestSecretsResolver`, `TestSecretMountArgs`, `TestConfigNoFollow`,
    `TestStoreMountParity`, `TestRunnerStoreMounts`, `TestHostJjNeedsIds`, `TestGitTicketRevision`,
    `TestVenvCachePerRepo`, `TestHostJjVersion`, `TestHostJjStoreChecks`.
  - `tests/test_broker_run_tests.py`: the rest of `TestDispatchRunTests`, and
    `TestDispatchCli` (host route; it drives run-tests and task-agent).
  - `tests/test_broker_task_agent.py`: `TestResolveTaskAgentRepo`, the rest of
    `TestDispatchTaskAgent` (its `list-repos` cases go to `tests/test_broker_listing.py`),
    `TestTaskAgentArgv`. A task-agent caller of `start` now gets 81.
  - `tests/test_broker_jobs.py`: `_JobHost`, `_Tree` and every `TestJob*` class left.
  - `tests/test_broker_graphql.py`: `TestCheckUrlAllowlisted`, `TestGraphqlEndpoints`,
    `TestResolveTargetAlias`, `TestResolveTargetLocal`, `TestGraphqlStatusStale`,
    `TestGraphqlStartRepoMismatch`, `TestGraphqlLogs`, `TestGraphqlQuery`, `TestHttpPost`,
    `TestAliasNoFollow`, `TestGraphqlConfigChecks`, `TestGraphqlFailureMessages`,
    `TestGraphqlSweepRoute` (now `run graphql sweep`), `TestGraphqlStartLeftover`.

Other test files: `tests/test_docker.py` `stage_broker` cases (`700-735`, `910-961`, `1708-1711`)
move to `broker_dir` with `generate_key` and `container_names` patched;
`tests/test_cli_container.py:174`, `:386` assert `broker_dir`.

## 7. Implementation tasks

Order and parallelism. Parallel tasks touch disjoint files.

| # | Task | Owns | Depends on | Exit criterion |
|---|---|---|---|---|
| 1 | **Tests first** | `tests/test_broker_core.py`, `tests/test_broker_keys.py`, case 9 in `tests/test_broker.py` | this plan | the files collect; their cases fail only on missing modules or behaviour |
| 2 | **Broker core** | `broker/cld-broker.py`, `broker/cld_broker/{__init__,contract,core,caller,output,host,store,secrets,runner}.py`, `broker/cld_broker/actions/__init__.py` (an empty `REGISTRY`, so the core imports before any action exists), `pyproject.toml`, `tests/broker_fakes.py`, `tests/test_broker_shared.py`, the five per-action test files with their classes copied unchanged, delete `tests/test_broker_script.py` | 1 | `tests/test_broker_core.py` cases 2-6, and `tests/test_broker_shared.py`, pass |
| 3a | **run-tests and listing actions** | `actions/run_tests.py`, `actions/listing.py`, `tests/test_broker_run_tests.py`, `tests/test_broker_listing.py` | 2 | both test files pass, with `core.REGISTRY` patched to the action under test |
| 3b | **task-agent action** | `actions/task_agent.py`, `tests/test_broker_task_agent.py` | 2 | file passes, same way |
| 3c | **run and chain actions** | `actions/jobs.py`, `tests/test_broker_jobs.py` | 2 | file passes, same way |
| 3d | **graphql action** | `actions/graphql.py`, `tests/test_broker_graphql.py` | 2 | file passes, same way |
| 4 | **Host identity** | `cld/broker_keys.py`, `cld/docker.py`, `cld/config.py`, `cld/config.default.toml`, `cld/ticket.py`, `cld/cli.py`, `tests/test_docker.py` | 1 | `tests/test_broker_keys.py` (cases 7-8) and `tests/test_docker.py` pass |
| 5 | **Client** | `cld/broker.py`, `cld/cli_container.py`, `tests/test_broker.py` (replacements), `tests/test_cli_container.py` | 1 | `tests/test_broker.py` (case 9 included), `tests/test_cli_container.py`, `tests/test_mailbox.py`, `tests/test_graphql_mcp.py` pass |
| 6 | **Operator scripts** | `broker/cld-brokerctl.sh`, `broker/keygen.sh`, `broker/sshd_cld_broker.conf`, `broker/broker.conf.sample` | this plan | `bash -n` clean; `install` into a temp `CLD_BROKER_DIR` gives a tree where `python3 <dir>/cld-broker.py graphql sweep` runs from another cwd |
| 7 | **Registry wired, full test run** | `broker/cld_broker/actions/__init__.py` (lists the six modules' `ACTION`) | 3a-3d, 4, 5 | `tests/test_broker_core.py` case 1, and the whole test run, pass |
| 8 | **Docs and prompts** | `broker/README.md`, `broker-setup-home.md`, `docs/design-cld-broker.md`, `MANUAL_TESTS.md`, the three skills, `imgs/claude-devcontainer/container-init.sh`, comment paths in `cld/log.py`, `cld/names.py`, `cld/manifest.py`, `cld/vcs/jj.py`, `cld/vcs/git.py` | 2-7 | no reference to `broker_key`, `_DEFAULT_USER`, exit 2/3 refusals or the single-file install remains (`grep`) |
| 9 | **Host check (manual, operator)** | none | 4-8 | `MANUAL_TESTS.md` broker section: install, start, run-tests from a ticket; a ticket's key used with a body naming another session gets 80; a stopped container's key gets 81; `requests.log` shows the three |

Parallel groups: 3a, 3b, 3c and 3d together after 2. 4, 5 and 6 together after 1, alongside 2
and 3. 7 after 3a-3d, 4 and 5. Task 2 keeps the moved code's behaviour except for the contract
changes of section 3; the action tasks do the same for their code (exceptions, `run_child`,
`cwd`, `env`, `Request`), and 3b applies the narrowed `task-agent start` kinds.
`cld/config.py` comments are task 4's; task 8 does not touch that file.

## 8. Decisions (all resolved)

1. **Stdlib-only broker, or import `cld`?** Resolved: stdlib-only, installed as a copied package
   (2.1). Importing `cld` would end the parity copies (`cld-broker.py:415-417`, `1290-1291`,
   `cld/log.py:183-189`), but would run the broker from the operator's live checkout and add every
   `cld` dependency to the ForceCommand's trust base.
2. **Snapshot before every call, or only where a revision is used?** Resolved: always snapshot
   (section 5). Only the server knows the needs and the client cannot import the registry; the
   cost is one `jj status` per workspace, bounded at 30 s (`cld/broker.py:63`).
3. **Who may call `task-agent start`?** Resolved: `ticket` and `host` only, per D14
   (`docs/design-task-agents.md:953`); status, logs and shutdown keep all kinds (3.2).
4. **Key lifetime on stop.** Resolved: the entry stays while a container is stopped, because a
   warm start needs the mounted key file; the broker's running check makes it useless meanwhile
   (4.3).
5. **Unbuilt broker designs** (`design-broker-profile.md`, `design-broker-test-jobs.md`,
   `design-broker-identities.md`). Resolved: left alone; each is updated when it is built.

## 9. Repo `.env` and user-only config

**Problem.** `Config.from_env` loads `<cwd>/.env` into `os.environ` (`cld/config.py:344`, reader
`:198-217`) before it finds the user config through `Path.home()` (`:346`, `:121-122`). The broker
starts `cld` with the repo as cwd (`actions/task_agent.py:64,78`, `actions/jobs.py:368`), and an
agent can write that `.env`. It can set `HOME` (the "user" layer then comes from a repo-chosen
file, so `_USER_ONLY_KEYS` no longer holds), any `CLD_*` variable, and in a container
`CLD_BROKER_ENDPOINT` (`cld/broker.py:51,63`). Separately, a repo's `.cld/config.toml` may set
`mailbox_root` (`config.py:84,111,377`); `~/.cld` is then mounted read-write (`docker.py:1428`)
with the other sessions' keys in `~/.cld/broker/sessions/`.

**Change.**
1. `from_env` reads no `.env`. `_load_dotenv`, `_ENV_USER_ONLY_KEYS` and the `dotenv` parameter
   go. Order: defaults < user TOML < repo `.cld/config.toml` < `CLD_*` from the real environment.
2. `mailbox_root` joins `_USER_ONLY_KEYS`; a repo value is ignored with the existing warning.
   `CLD_MAILBOX_ROOT` from the real environment still works, as `CLD_BROKER_DIR` does.
3. Dropped (user decision): `stage_mailbox` no longer refuses a mailbox root that contains
   `broker_dir`. A mailbox root that holds `broker_dir` can now come only from the operator's own
   user config; cld does not guard against that misconfiguration. `_broker_paths`
   (`broker_keys.py:62-70`) still refuses the key, but `stage_broker` only logs it.

Unchanged: the broker reads the repo `.env` as test and GraphQL secrets (`secrets.py`). Its own
`_mailbox_root` (`secrets.py:116-121`) already reads only the user config and `broker.conf`.

**Callers.** All go through `from_env`; nothing else reads `.env` into `os.environ`.

| Caller | Gets from `.env` today | After |
|---|---|---|
| Host commands: `cli.py:148`-`:1211`, `ticket.py:365` | `CLD_*` settings; `HOME`, `HUB_MODE`/`AGENT_MODE` (`cli.py:106`, `docker.py:259`), `CLD_LOG_*` (`log.py:81,106`); any variable for the `docker`, `jj`, `git`, `ssh-keygen` children | user config, repo `.cld/config.toml`, or `CLD_*` exported in the shell |
| Broker-started `cld task-agent`, `run`, `chain` | the same, chosen by the repo | the broker's environment and `broker.conf` (`task_agent.py:26-42`) |
| Detached chain runner (`cli.py:974-998`, `:1012`) | a copy, then a reload | the parent's real environment |
| Container side: `cli_container.py:197`-`:553`, `mcp/messenger.py:69,184`, `mcp/graphql.py:268`, `messenger/agent_loop.py:431`, `messenger/identity.py:31`, `messenger/send.py:20` | an agent-written `.env` in the cwd overrides the launcher's `CLD_BROKER_ENDPOINT`, `CLD_PATH_MAP`, `CLD_HOST_*`, `CLD_TICKET_MANIFEST` | nothing; the launcher's `-e` values stand. No host checkout file reaches a container, so nothing legitimate is lost |

**What breaks for users.** A `CLD_*` key (or `HOME`, `DOCKER_HOST`, ...) kept in a repo `.env` for
cld stops working; it moves to the user config, the repo `.cld/config.toml` or the shell.
`mailbox_root` in a repo `.cld/config.toml` is ignored with a warning; it moves to the user
config. No documented feature puts `CLD_*` keys in `.env` for cld: the `CLD_GRAPHQL_*`,
`CLD_HOOK_*`, `CLD_RT_*`, `CLD_IDENTITY_*` names there are read by the broker and runners from
the staged copy, and stay. Only the config order documents `.env`.

**Docs.** `README.md:395-403`: drop step 4; one line says a repo `.env` is only the broker's
secrets file. `README.md:408`: user-only keys are `home_mounts_always`,
`home_mounts_devcontainer`, `broker_dir`, `mailbox_root`, `ssl_certs_path` and `ssh_auth_sock`.
`README.md:436`: `mailbox_root` row says "user config only". `CLAUDE.md:18`: order without
`.env`. `cld/config.default.toml:60`: "user config only". `cld/config.py:113-115`, `:343`
comments: task 1. Not changed: `docs/design-agent-messaging.md:498` (`CLD_MAILBOX_ROOT` still
works), `MANUAL_TESTS.md`.

**Tests.** Deleted: `TestLoadDotenv` (4 cases) and the `_load_dotenv` import in
`tests/test_docker.py`. Mechanical: `TestMessengerConfig.test_toml_overrides` moves
`mailbox_root` into a user TOML.
1. `test_cwd_dotenv_is_not_loaded` (replaces `test_dotenv_overrides_toml`): cwd is a temp dir
   whose `.env` holds `CLD_BASE_IMAGE=dotenv-base` and `HOME=<tmp>/fake`; repo TOML
   `base_image = "p"`. Expect `cfg.base_image == "p"`, no `CLD_BASE_IMAGE` in `os.environ`,
   `HOME` unchanged.
2. `test_user_only_key_ignored_in_repo_config` (replaces `test_broker_dir_is_user_only`,
   parametrized, `ids=["broker-dir", "mailbox-root", "ssl-certs-path", "ssh-auth-sock"]`): user
   TOML sets the key to `/user/x`, repo TOML to `/repo/x`. Expect `/user/x` and the "is ignored"
   warning on stderr.
3. Dropped (user decision): a mailbox root that contains `broker_dir` can now come only from the
   operator's own user config; cld does not guard against that misconfiguration.

**Tasks.** None touches `broker/cld_broker/output.py`, `broker/cld_broker/core.py` or
`cld/broker_keys.py`.

| # | Task | Owns | Depends on | Exit criterion |
|---|---|---|---|---|
| 1 | **No `.env`, user-only `mailbox_root`** | `cld/config.py`, `tests/test_config.py` | this section | tests 1-2 and `tests/test_config.py` pass |
| 2 | **Docs** | `README.md`, `CLAUDE.md`, `cld/config.default.toml` | none | no config-order row names `.env` (`grep`) |

**Resolved.** `ssl_certs_path` and `ssh_auth_sock` are user-only too (user decision): a repo could
point the first at any host directory mounted at `/etc/ssl/certs` (`docker.py:1392-1402`) and the
second at any host socket (`docker.py:1373-1380`), for example the docker socket.
