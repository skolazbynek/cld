# Host broker -- home-directory setup (scratch note, safe to delete)

Everything lives under `~/.cld/broker/`. No `/etc`, no `/opt`. Replace the
paths below with your real ones.

Prereq: `runtests:latest` is built (`runtests/build.sh`).

```bash
BROKER="$HOME/.cld/broker"
```

## 1. Directory + keys

```bash
mkdir -p "$BROKER" && chmod 700 "$BROKER"
broker/keygen.sh "$BROKER"
```

Writes into `$BROKER/`: `broker_ssh_host_ed25519_key(.pub)`, an empty
`broker_authorized_keys` (0600), and `known_hosts`. There is no shared client
key: cld generates one key per session at launch and writes that session's
line into `broker_authorized_keys`.

## 2. Broker config + control script

```bash
cp broker/broker.conf.sample "$BROKER/broker.conf"
${EDITOR:-nano} "$BROKER/broker.conf"
cld-brokerctl install
```

Set in `broker.conf` (broker-wide only -- the repo and its `.env` are resolved
per request, so nothing per-repo goes here):

```sh
RUNTESTS_IMAGE=runtests:latest
# The forced command runs with a minimal PATH; make jj + docker reachable.
# Write your home out: the broker reads this file, it does not expand $HOME.
PATH=/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
```

`install` copies `cld-broker.py` and the `cld_broker/` package into `$BROKER`.
It is a copy, never a symlink, and needs no restart.

Put `broker/cld-brokerctl.sh` on PATH as `cld-brokerctl` if you like.

## 3. sshd config (home paths)

```bash
GW=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')  # usually 172.17.0.1
cat > "$BROKER/sshd_cld_broker.conf" <<EOF
ListenAddress $GW
Port 2222
HostKey $BROKER/broker_ssh_host_ed25519_key
AllowUsers $USER
AuthorizedKeysFile $BROKER/broker_authorized_keys
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitUserEnvironment CLD_BROKER_SESSION
ForceCommand $BROKER/cld-broker.py
SetEnv CLD_BROKER_CONF=$BROKER/broker.conf
PermitTTY no
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
UsePAM no
PidFile $BROKER/sshd.pid
EOF
```

`PermitUserEnvironment CLD_BROKER_SESSION` is what lets sshd set the session
from the matched key line. Keep `AcceptEnv` out: the client must not send it.
`SetEnv CLD_BROKER_CONF=...` is what lets the broker find its config in home
(its built-in default is `/etc/cld/broker.conf`).

## 4. Operate it with `cld-brokerctl`

Setup is done. From here operation is seamless -- `cld-brokerctl` launches sshd
detached (no `-D`, so closing the shell won't kill it), tracks it by PID file,
and logs to `$BROKER/sshd.log`:

```bash
cld-brokerctl start      # start (idempotent; no-op if already running)
cld-brokerctl status     # running/stopped + listen address
cld-brokerctl restart    # after editing config, or to pick up a new runtests image
cld-brokerctl shutdown   # stop
cld-brokerctl logs 50    # tail the sshd log
cld-brokerctl requests   # tail the broker request log
```

`start` refuses a config without `PermitUserEnvironment CLD_BROKER_SESSION`, or
one where `~/.ssh/environment` or a `SetEnv` line sets it. Port 2222 (>1024)
needs no root. If `start` reports `/run/sshd`, create that dir once
(`sudo mkdir -p /run/sshd`) and retry; the broker still runs as `$USER` via
`AllowUsers`, so it owns your repos + docker. `cld-brokerctl` reads
`$CLD_BROKER_DIR` (default `~/.cld/broker`).

## 5. Smoke test (host -> broker, no container)

`run` runs the installed `ForceCommand` with a cleared environment and the
sshd config's `SetEnv` lines. It needs a repo and a `-s` session name whose
container state the broker does not check:

```bash
cld-brokerctl run -C /abs/path/to/lide-api -s cld_host_smoke run-tests -q -x
```

`run-tests` starts a background run and prints its id; follow it with the
same session:

```bash
cld-brokerctl run -C /abs/path/to/lide-api -s cld_host_smoke tests wait <id>
```

`tests wait` returns pytest's 0-5 for a finished run, 86 for any other end and
124 while the run still goes (run it again).

To exercise the real ssh route, a session key and a running container are
needed -- see the host check in `MANUAL_TESTS.md`, "Broker core".

## 6. Wire the container

In `~/.config/cld/config.toml` (user config only: a repo's `.cld/config.toml`
value of `broker_dir` is ignored with a warning):

```toml
broker_dir = "~/.cld/broker"
```

`broker_endpoint` may go in the user config or the project `.cld/config.toml`:

```toml
broker_endpoint = "host.docker.internal:2222"
```

`broker_dir` must hold `broker_authorized_keys` and `known_hosts`, and must not
be reachable from containers (not under `~/.claude`, the mailbox root or a
home mount): cld writes session private keys there. `broker_endpoint` is
`[user@]host:port`; without `user@` the launcher prefixes the operator's login
user. Recreate the container so it gets its own key mount.

Then from inside it: `cld broker run-tests -k login -x tests/`, then
`cld broker tests wait <id>` with the Bash tool's `timeout` set to `600000`
(or run it in the background). The repo's `[broker]` settings in its
`.cld/config.toml` shape both actions; `cld broker config` prints them.
