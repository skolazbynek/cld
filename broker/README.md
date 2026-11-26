# cld host broker

The host-side glue that lets a cld ticket or task-agent container trigger a
fixed set of host-side actions -- run the target repo's tests, enumerate cld
containers and registered repos, launch task-agents, drive a GraphQL server,
start `cld run` / `cld chain` -- without ever seeing the secrets.

A container asks over SSH; a dedicated, single-purpose `sshd` answers with a
forced command (`cld-broker.py`), which dispatches to the `cld_broker` package.
Only the action list in `cld_broker/actions/` is reachable: there is no
discovery and no other command.

## Identity

Each session gets its own ed25519 key at launch. The key's
`authorized_keys` line fixes the session:

```
restrict,environment="CLD_BROKER_SESSION=t.lide-1" ssh-ed25519 AAAA... cld-broker:t.lide-1
```

sshd checks key possession and sets `CLD_BROKER_SESSION` from that line. The
broker reads only this variable, never the request, so a key can speak only
for its own session. The sshd config allows exactly that name
(`PermitUserEnvironment CLD_BROKER_SESSION`) and no `AcceptEnv`. The broker
also requires the session's container to be running and labeled `ticket` or
`task-agent`; a stopped container's key opens nothing.

## The request

The client sends a JSON body on stdin, with the ssh command fixed to
`request`:

```
ssh ... -- request
{"v": 1, "action": "run-tests", "repo": "", "args": ["-x", "tests/"]}
```

The body has exactly `v`, `action`, `repo` and `args`. It carries no session.
On the host, `cld-brokerctl run <action> [args...]` builds the same request
from its flags, with no key, no sshd and no container.

## Exit codes

| Code | Meaning |
|---|---|
| 0-79, 84-255 | the action's result; a child-running action returns the child's code |
| 80 | bad request: wire, unknown action or op, options, repo field |
| 81 | denied: identity, kind, repo, store, secrets, revision or state refused it |
| 82 | broker or host failed: unexpected error, missing binary, a command that must not fail |
| 83 | an action returned 80-83 (in practice a child did); the child's code is on stderr and in the log |
| 255 | ssh itself: the connection or the key failed before the broker ran |

pytest uses 0-5, docker 125-127, jj and typer 1-2, so 80-83 do not collide.
The client logs a hint on 255: the broker is down, or this container's key is
not registered.

Two actions carry their own codes on top of the table. `run-tests` returns 0
when it started the run; `tests wait` returns pytest's 0-5 for a `finished`
run, 86 for any other end and 124 while the run is still going (call it
again). 86 and 124 collide with neither pytest nor 80-83.

## Request log and masking

Every request appends one JSON line to `REQUEST_LOG` (default
`~/.cld/broker/requests.log`, mode 0600, rotated to `requests.log.1` past
5 MiB): `ts`, `ms`, `route`, `session`, `kind`, `action`, `op`, `repo`, `args`,
`exit`, `outcome`, `reason`, `traceback`. `cld-brokerctl requests [N]` tails it.

All broker output, including child output and error messages, is masked before
it reaches the client: the four secret patterns (also in `cld/log.py`) plus
every `.env` value of 8 or more characters, replaced with `<redacted:env>`.

## Files

| File | Role |
|---|---|
| `cld-broker.py` | the `ForceCommand` target; imports `cld_broker.core.main` |
| `cld_broker/contract.py` | exit codes, `BrokerError` family, `Action`, `Op`, `Request`, `Caller` |
| `cld_broker/core.py` | both routes, the checks before an op, masking, the request log, errors |
| `cld_broker/caller.py` | the ssh route (`LabelCaller`) and the host route (`CliCaller`) |
| `cld_broker/output.py` | masking streams, `run_child`, output caps |
| `cld_broker/host.py`, `store.py`, `secrets.py`, `runner.py` | host helpers, store checks, `.env` staging, shared `docker run` args |
| `cld_broker/settings.py` | the repo's `[broker]` settings from `<repo>/.cld/config.toml`, with the legacy flat keys |
| `cld_broker/testplan.py` | pure run planning: the leading `--max-runtime`, refused cache flags, `tests.addopts` env, runtime |
| `cld_broker/testruns.py` | the run store: ids, locks, `meta.json`, state probe, finalize, sweep, retention |
| `cld_broker/actions/` | `run_tests` (`run-tests`, `tests`), `config`, `listing`, `task_agent`, `jobs`, `graphql`; `REGISTRY` lists them |
| `broker.conf.sample` | broker-wide config (images, PATH, ssh-agent socket, `REQUEST_LOG`, the `TESTS_*` run settings) |
| `sshd_cld_broker.conf` | sample config for the dedicated `sshd` instance |
| `keygen.sh` | host key, empty `broker_authorized_keys`, `known_hosts` |
| `cld-brokerctl.sh` | install and operate the sshd; run an action from the host |

## Setup (once, host-side)

Assumes the `runtests` image is built (`../runtests/build.sh`) and the docker
socket is **not** exposed to any container. The broker refuses a runner or
server image whose label `org.cld.jj-version` is missing or older than 0.38:
rebuild an image made before that label with its `build.sh`. `run-tests`
additionally refuses a runner image without `org.cld.runtests-api=2`, and the
graphql action warns once about a server image without `org.cld.tzdata=1` when
a repo sets a `timezone`.

```bash
BROKER="$HOME/.cld/broker"
mkdir -p "$BROKER" && chmod 700 "$BROKER"
./broker/keygen.sh "$BROKER"        # host key, empty authorized_keys, known_hosts
cp broker.conf.sample "$BROKER/broker.conf"   # set RUNTESTS_IMAGE, PATH, SSH_AUTH_SOCK
cld-brokerctl install               # copy cld-broker.py + cld_broker/ into $BROKER
```

`broker.conf` is found through `CLD_BROKER_CONF`, which the sshd config sets.
Nothing is per-repo: the repo and its secrets path are resolved per request.
Background test runs read their broker-wide limits from it too:
`TESTS_RUNS_ROOT` (default `~/.cld/runs`), `TESTS_MAX_RUNTIME`,
`TESTS_MAX_ACTIVE`, `TESTS_KEEP_DAYS`, `TESTS_LOG_MAX_BYTES` and
`TESTS_CANCEL_GRACE`.

Edit `sshd_cld_broker.conf` (`AllowUsers`, `ListenAddress`, `<broker-dir>`
paths). Keep `PermitUserEnvironment CLD_BROKER_SESSION` and add no `AcceptEnv`;
`cld-brokerctl start` refuses to start without it. Then:

```bash
cld-brokerctl start      # detached; PID file and log under $BROKER
```

`cld-brokerctl install` is a copy, never a symlink: Python resolves a
symlinked script to its real directory, which would run the live checkout.
There is no restart after `install`; each request is a new process. Run
`restart` after editing `broker.conf` or the sshd config.

## Operating

```
cld-brokerctl start | restart | shutdown | status | logs [N] | requests [N]
cld-brokerctl graphql-sweep      # run graphql sweep (after a host reboot)
cld-brokerctl sweep              # graphql sweep and tests sweep
cld-brokerctl run [-C <repo>] [-r <revset>] [-s <session>] [--repo <name>] <action> [args...]
```

`run` executes the installed `ForceCommand` with the config's `SetEnv` lines
and an otherwise cleared environment, so `broker.conf` and its `PATH` apply as
they do for a container. It supplies the `Caller` that labels supply on the
ssh route:

| Flag | Caller member | Default |
|---|---|---|
| `-C` | `repo` | the repo containing the current directory |
| `-r` | `revision` | `@`, your working copy (snapshotted first, so uncommitted edits count) |
| `-s` | `name` | `cld_host_<repo dir name>` |

An action's `--repo` selector picks a ticket container's mounted repo, so on
the host use `-C`; `task-agent start --repo <name>` is the exception and
resolves `<name>` in the host registry.

## Built-in actions

Kinds: `ticket`, `task-agent` and `host` (the `cld-brokerctl run` route).

- `run-tests` -- starts one background pytest run in the `runtests` container,
  at the caller's revision, with a private copy of the repo's `.env`, and
  returns at once with the run's id. The run survives the client: its state
  and full log live under `TESTS_RUNS_ROOT` on the host.
- `tests` -- `status`, `log`, `wait` and `cancel` for the caller's own runs;
  `sweep` is host-only. `wait` blocks at most 420 s and returns pytest's 0-5
  for a finished run, 86 for any other end and 124 while it still runs.
- `config` -- read-only: every effective repo broker setting from
  `<repo>/.cld/config.toml`, with the source of each value.
- `list-containers`, `list-repos` -- read-only enumeration for the messenger,
  `cld task-agent status` and `cld repos`.
- `task-agent` -- `start` (ticket and host only), `status`, `logs`, `shutdown`.
  `start` resolves `--repo` from the caller's mounts, then the host registry.
- `run`, `chain` -- `start`, `status`, `cancel`; ticket callers start a job on
  a committed change in their own tree, at most two live jobs per ticket.
- `graphql` -- `start`, `stop`, `restart`, `status`, `logs`, `query`,
  `introspect`, `endpoints` for the caller's own server or a credentialed
  alias; `sweep` is host-only. Credentials are attached host-side.

`run-tests` and `graphql start`/`restart` resolve the session's revision
first. On a jj repo that is the workspace tip, `<session>@`, so uncommitted
edits are part of the run. On a git repo it is the commit of
`refs/heads/<session>`: **only committed work is tested or served**. The host
route takes a jj revset and works on jj repos only.

`run-tests` refuses a conflicted jj revision (exit 81) and a runner image
without the label `org.cld.runtests-api=2`: an image from before background
runs must be rebuilt with `runtests/build.sh`.

The runner and the graphql server are separate actions: `cld broker run-tests`
only starts a run, and `cld broker tests` follows it.
The run's full log and state stay on the host under `TESTS_RUNS_ROOT`, so a
lost client loses nothing.

`task-agent start` polices its argv: `--force` and a caller-supplied
`--parent` are denied (`--parent` is set by the broker), a prompt ref must be
an `@ref`, and `--` is refused in both options and positionals.

## Adding an action

Each action module defines one module-level `ACTION` (`Action`, with its ops).
Add the module to `_MODULES` in `cld_broker/actions/__init__.py`; nothing is
discovered. An op receives the `Request` and returns an `int`:

```python
def lint(req: Request) -> int:
    image = host.setting("LINT_IMAGE") or "runlint:latest"
    return output.run_child(["docker", "run", "--rm", *runner.store_container_args(req.repo, image),
                             *req.secrets.mount_args(), image, *req.args])

ACTION = (Action("lint", {"": Op(run=lint, kinds=frozenset({"ticket", "host"}),
                             repo="mounted", revision="required",
                             secrets="staged")}),)
```

An op never calls `sys.exit`, `os.exec*`, `os.chdir` or writes `os.environ`;
`run_child` and `cwd`/`env` replace those. `Op` declares the caller kinds,
what repo, revision and secrets it needs, and its `OptionSpec` (or `None` to
pass args through raw). Core enforces all of it before the op runs. See
`cld_broker/contract.py` and `docs/design-broker-core.md` section 3.

## Security notes

- **Scoped, not dynamic.** The action set and `ForceCommand` are fixed
  host-side. The caller controls only the request body and argv.
- **Identity from the key.** The session comes from the matched
  `authorized_keys` line, not the request, and its container must be running.
  A container cannot act as another session.
- **No injection.** Args are JSON strings, never `eval`'d; they can only
  become argv to the action's command.
- **Blast radius.** A leaked session key unlocks the actions for that one
  session's repo, for as long as its container runs. With `SSH_AUTH_SOCK`
  configured that includes launching an agent that holds your forwarded
  ssh-agent; leave it unset to keep launched agents unable to push.
- **Network scope.** Bind the instance to the docker bridge gateway so only
  containers on the bridge can reach it.
- **ssh-agent in runs.** `run-tests` and `graphql start` mount the caller's own
  forwarded ssh-agent (if it has one) so `git+ssh://` dependencies install.
  The code under test can then use the key for the whole run -- exactly what
  the caller container can already do. On the host route it is broker.conf's
  `SSH_AUTH_SOCK`.
