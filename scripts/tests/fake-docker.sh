#!/bin/sh
# 本地部署钩子使用的容器与网络应答。
case "$1" in
  ps) echo "${FAKE_DATABASE:-}" ;;
  compose) echo "Container pt-db ${FAKE_PLAN:-Recreate}" ;;
  exec) echo "${FAKE_ROLE:-unknown}" ;;
  network)
    [ -f "$FAKE_NETWORK" ] && exec cat "$FAKE_NETWORK"
    echo "Error response from daemon: network patroni-fixed not found" >&2
    exit 1 ;;
  *) exit 1 ;;
esac
