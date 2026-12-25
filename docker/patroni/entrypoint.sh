#!/bin/bash
# 在本版目录中以 postgres 身份执行。复制连接必须用自己的口令。
set -euo pipefail
unset PGPASSWORD PGPASSFILE
if [ -f "$PGDATA/PG_VERSION" ]; then
  state=$(/usr/bin/python3 /etc/patroni/dcs_initialized.py)
  if [ "$state" != initialized ]; then
    echo "existing data directory, refusing to start without cluster initialization" >&2
    exit 78
  fi
fi
exec /etc/patroni/bin/patroni patroni.yml
