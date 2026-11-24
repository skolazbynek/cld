#!/usr/bin/env bash
# Prepare the dedicated broker sshd directory: generate the instance host key,
# an empty operator-owned authorized_keys file, and the container-side
# known_hosts. There is no shared client key: each container gets its own key
# and its own authorized_keys line at launch. Needs no root; writes everything
# under a dir you control (default: ./broker-keys).
set -euo pipefail
OUT="${1:-./broker-keys}"
mkdir -p "$OUT"

[ -f "$OUT/broker_ssh_host_ed25519_key" ] || \
    ssh-keygen -t ed25519 -N '' -C 'cld-broker-host' -f "$OUT/broker_ssh_host_ed25519_key"

# Operator lines are kept verbatim; cld appends and sweeps its own
# `cld-broker:<session>` lines here at each container launch.
[ -f "$OUT/broker_authorized_keys" ] || install -m 600 /dev/null "$OUT/broker_authorized_keys"
chmod 600 "$OUT/broker_authorized_keys"

hostpub=$(awk '{print $1, $2}' "$OUT/broker_ssh_host_ed25519_key.pub")
printf '[host.docker.internal]:2222 %s\n' "$hostpub" > "$OUT/known_hosts"

cat <<EOF

Keys written to $OUT/
  broker_authorized_keys        -> AuthorizedKeysFile (sshd_cld_broker.conf);
                                   starts empty, cld manages its lines
  broker_ssh_host_ed25519_key   -> HostKey for the dedicated sshd instance
  known_hosts                   -> mounted into cld containers (cld broker_dir)

Fix the host:port in known_hosts if you changed the listen address or port.
EOF
