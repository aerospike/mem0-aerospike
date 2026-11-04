#!/bin/sh
# Provisions users for the opt-in TLS fixture. Runs inside the Compose tls
# profile against the aerospike-tls service address — the aerospike-server:dev
# image ships only `asd`, so provisioning and health detection live here.
#
# `tls-authenticate-client any` requires every connection to present a client
# certificate signed by the fixture CA, including the admin bootstrap. The
# client certificate's CN becomes the PKI Aerospike username; `nopassword`
# marks it as a PKI-only user. A second password-authenticated user covers the
# internal-auth path. Idempotent: users that already exist with the expected
# roles and auth mode are fine; drift or any other failure fails the script so
# a setup step can't silently skip provisioning.
#
# Tool flags verified against asadm/asinfo 5.0.2 (aerospike/aerospike-tools
# digest-pinned in docker-compose.yml). Recheck on any AEROSPIKE_TOOLS_IMAGE
# bump: `show users` must emit a `User|Roles|Auth Mode` table, and
# `asinfo --auth PKI` authenticates as the client certificate's CN with no
# --user flag.
set -eu

HOST="${AEROSPIKE_TLS_HOST:-aerospike-tls}"
PORT="${AEROSPIKE_TLS_PORT:-4333}"
CERTS="${AEROSPIKE_TLS_CERT_DIR:-/certs}"
PKI_USER="${AEROSPIKE_TLS_PKI_USER:-mem0-client}"
PW_USER="${AEROSPIKE_TLS_PW_USER:-mem0-pw-user}"
PW_PASS="${AEROSPIKE_TLS_PW_PASS:-mem0-pw-pass}"
ROLES="read-write sindex-admin"
EXPECTED_ROLES="read-write,sindex-admin"

fail() {
  echo "$*" >&2
  exit 1
}

asadm_tls() {
  timeout 15 asadm --no-config-file --no-color --single-node \
    --host "$HOST" --port "$PORT" --user admin --password admin \
    --tls-enable --tls-name aerospike-tls --tls-cafile "$CERTS/ca.crt" \
    --tls-certfile "$CERTS/client.crt" --tls-keyfile "$CERTS/client.key" \
    -e "$1"
}

asinfo_tls() {
  timeout 15 asinfo --no-config-file \
    --host "$HOST" --port "$PORT" \
    --tls-enable --tls-name aerospike-tls --tls-cafile "$CERTS/ca.crt" \
    --tls-certfile "$CERTS/client.crt" --tls-keyfile "$CERTS/client.key" \
    "$@" --value status
}

# The dev image has no healthcheck tooling, so the fixture's own health probe
# is an authenticated admin connection over TLS. Bounded retries surface a
# dead or unreachable server as a provisioning failure.
attempt=0
max_attempts="${AEROSPIKE_TLS_WAIT_ATTEMPTS:-90}"
delay="${AEROSPIKE_TLS_WAIT_DELAY:-2}"
case "$max_attempts" in ''|*[!0-9]*) fail "AEROSPIKE_TLS_WAIT_ATTEMPTS must be a positive integer: $max_attempts" ;; esac
case "$delay" in ''|*[!0-9]*) fail "AEROSPIKE_TLS_WAIT_DELAY must be a positive integer: $delay" ;; esac
[ "$max_attempts" -ge 1 ] || fail "AEROSPIKE_TLS_WAIT_ATTEMPTS must be a positive integer: $max_attempts"
until users=$(asadm_tls 'show users' 2>&1); do
  attempt=$((attempt + 1))
  [ "$attempt" -lt "$max_attempts" ] || fail "TLS server did not accept admin authentication: $users"
  sleep "$delay"
done

row() {
  printf '%s\n' "$users" | awk -F '|' -v user="$1" '
    { for (i=1;i<=NF;i++) gsub(/^[[:space:]]+|[[:space:]]+$/, "", $i) }
    NF == 3 && $1 == "User" && $2 == "Roles" && $3 == "Auth Mode" { table=1; next }
    NF != 3 { table=0 }
    table && $1 == user { print $2 "|" $3 }
  '
}

inspect() {
  users=$(asadm_tls 'show users' 2>&1) || fail "Cannot inspect fixture users: $users"
  headers=$(printf '%s\n' "$users" | awk -F '|' '
    { for (i=1;i<=NF;i++) gsub(/^[[:space:]]+|[[:space:]]+$/, "", $i) }
    NF == 3 && $1 == "User" && $2 == "Roles" && $3 == "Auth Mode" { count++ }
    END { print count+0 }
  ')
  [ "$headers" = 1 ] || fail "Unsupported asadm show users header; expected User|Roles|Auth Mode exactly once: $users"
  [ -n "$(row admin)" ] || fail "Admin user inspection failed: $users"
  [ -z "$(row not-a-provisioned-user)" ] || fail "Negative-test CN must remain unprovisioned."
}

inspect
if [ -z "$(row "$PKI_USER")" ]; then
  output=$(asadm_tls "enable; manage acl create user $PKI_USER password nopassword roles $ROLES" 2>&1) || fail "Failed to provision PKI user: $output"
  inspect
fi
if [ -z "$(row "$PW_USER")" ]; then
  output=$(asadm_tls "enable; manage acl create user $PW_USER password $PW_PASS roles $ROLES" 2>&1) || fail "Failed to provision password user: $output"
  inspect
fi
# Verify user state: roles compared as a set (asadm does not guarantee order),
# auth mode compared exactly. $1=user, $2=expected auth mode.
check_state() {
  entry=$(row "$1")
  auth=${entry##*|}
  roles=${entry%|*}
  [ "$auth" = "$2" ] || return 1
  [ "$(printf '%s' "$roles" | tr ',' '\n' | sort)" = "$(printf '%s' "$EXPECTED_ROLES" | tr ',' '\n' | sort)" ]
}

check_state "$PKI_USER" "PKI" || fail "PKI user must have exactly the $EXPECTED_ROLES roles and PKI-only authentication; found: $(row "$PKI_USER")"
check_state "$PW_USER" "password,PKI" || fail "Password user must have exactly the $EXPECTED_ROLES roles with password and PKI authentication; found: $(row "$PW_USER")"

status=$(asinfo_tls --auth PKI 2>&1) || fail "PKI authentication failed: $status"
[ "$status" = ok ] || fail "PKI authentication returned unexpected status: $status"
status=$(asinfo_tls --auth INTERNAL --user "$PW_USER" --password "$PW_PASS" 2>&1) || fail "Password authentication failed: $status"
[ "$status" = ok ] || fail "Password authentication returned unexpected status: $status"
echo "TLS fixture ready: PKI and password authentication with $EXPECTED_ROLES roles verified; run host pytest for record write/read verification."
