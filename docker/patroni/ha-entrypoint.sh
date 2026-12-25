#!/bin/sh
set -eu
: "${ENTRY_PORT:=5000}" "${PT_SCOPE:=supabase-main}" "${PT_ETCD_HOSTS:?}"
: "${ENTRY_READ_PORT:?}" "${ENTRY_LOCAL_MEMBER:?}" "${ENTRY_READ_LAG_BYTES:?}"
: "${ENTRY_LOCAL_ADDRESS:?}" "${ENTRY_LOCAL_DB_PORT:?}" "${ENTRY_LOCAL_API_PORT:?}"
for value in "$ENTRY_READ_PORT" "$ENTRY_READ_LAG_BYTES" "$ENTRY_LOCAL_DB_PORT" "$ENTRY_LOCAL_API_PORT"; do
  case "$value" in *[!0-9]*) echo "entry: ENTRY_READ_PORT / ENTRY_READ_LAG_BYTES / ENTRY_LOCAL_DB_PORT / ENTRY_LOCAL_API_PORT must be a whole number: $value" >&2; exit 1 ;; esac
done
case "$ENTRY_LOCAL_ADDRESS" in *[!0-9.]*|*..*|.*|*.) echo "entry: ENTRY_LOCAL_ADDRESS must be the database container's address on the fixed network: $ENTRY_LOCAL_ADDRESS" >&2; exit 1 ;; esac
export ENTRY_PORT PT_SCOPE
exec haproxy -W -db -f /opt/ha/haproxy.cfg
