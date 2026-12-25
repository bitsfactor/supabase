#!/usr/bin/env bash
# 先确定固定地址，再让同一套编排工具预演本次对库容器的操作。
set -euo pipefail
# 编排只比较挂载路径。文件变更也须触发重建检查。
digest=$(cat docker/patroni/supervise.py docker/patroni/pgsodium-key.sh | sha256sum)
python3 docker/patroni/service/fixed-address.py prepare .env "PT_SUPERVISOR_HASH=${digest%% *}"
running=$(docker ps -q --filter 'name=^/pt-db$')
[ -n "$running" ] || exit 0

# 卷的实际名字变了也会重建，单看服务配置哈希不够。预演时不拉镜像，库镜像按摘要固定。
if plan=$(docker compose --env-file .env -f docker/patroni/service/docker-compose.yml -p patroni \
    --dry-run --progress plain up -d --no-deps --no-build --pull never db 2>&1) &&
    grep -Eq 'Container pt-db +Running *$' <<<"$plan"; then
  exit 0
fi

# 管理程序可能正在重启，登记也可能过期。只读本机进程与控制文件。
role=$(docker exec -u postgres "$running" sh -ec '
  pg_ctl status >/dev/null || {
    [ "$?" -eq 3 ] && { echo stopped; exit 0; }
    exit 1
  }
  control=$(LC_ALL=C pg_controldata)
  printf "%s\n" "$control" | sed -n "s/^Database cluster state: *//p"
') || role=unknown
case "$role" in
  stopped|"in archive recovery") exit 0 ;;
  "in production") echo '本机是主库，拒绝重建数据库容器，请先换主库。' >&2 ;;
  *) echo '无法确认本机数据库身份，拒绝重建数据库容器。' >&2 ;;
esac
exit 1
