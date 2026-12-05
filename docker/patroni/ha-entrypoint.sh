#!/bin/sh
# 库入口容器:先用「没有后端」的配置起 HAProxy(1 号进程);confd 盯着 etcd 里 Patroni 的成员表,渲染配置并 USR2 平滑重载。
# 新机器部署后注册进 etcd,几秒内所有入口自动认识它。投票机和非投票机都用同一套节点证书去连 etcd。
# 读口端口、本机成员名、读口落后阈值(字节)、本机成员的库容器地址与它的库端口和选主组件端口(容器内)由编排文件传入,缺了就不启动。
set -eu
: "${ENTRY_PORT:=5000}" "${PT_SCOPE:=supabase-main}" "${PT_ETCD_HOSTS:?}" "${ENTRY_BACKUP:=}"
: "${ENTRY_READ_PORT:?}" "${ENTRY_LOCAL_MEMBER:?}" "${ENTRY_READ_LAG_BYTES:?}"
: "${ENTRY_LOCAL_ADDRESS:?}" "${ENTRY_LOCAL_DB_PORT:?}" "${ENTRY_LOCAL_API_PORT:?}"
for value in "$ENTRY_READ_PORT" "$ENTRY_READ_LAG_BYTES" "$ENTRY_LOCAL_DB_PORT" "$ENTRY_LOCAL_API_PORT"; do
  case "$value" in *[!0-9]*) echo "entry: ENTRY_READ_PORT / ENTRY_READ_LAG_BYTES / ENTRY_LOCAL_DB_PORT / ENTRY_LOCAL_API_PORT must be a whole number: $value" >&2; exit 1 ;; esac
done
case "$ENTRY_LOCAL_ADDRESS" in *[!0-9.]*|*..*|.*|*.) echo "entry: ENTRY_LOCAL_ADDRESS must be the database container's address on the fixed network: $ENTRY_LOCAL_ADDRESS" >&2; exit 1 ;; esac
export ENTRY_PORT ENTRY_BACKUP ENTRY_READ_PORT ENTRY_LOCAL_MEMBER ENTRY_READ_LAG_BYTES ENTRY_LOCAL_ADDRESS ENTRY_LOCAL_DB_PORT ENTRY_LOCAL_API_PORT
# 起步配置:模板去掉成员段与取地址的模板定义(confd 第一次渲染成功前入口没有后端,连接会被拒绝而不是乱转)
sed -e '/# BEGIN-SERVERS/,/# END-SERVERS/d' -e '/# BEGIN-TEMPLATE/,/# END-TEMPLATE/d' -e "s/{{getenv \"ENTRY_PORT\"}}/$ENTRY_PORT/" \
    -e "s/{{getenv \"ENTRY_READ_PORT\"}}/$ENTRY_READ_PORT/" \
    -e '/{{if getenv "ENTRY_BACKUP"}}/,/{{end}}/d' /etc/confd/templates/haproxy.tmpl > /tmp/haproxy.cfg
if [ -n "$ENTRY_BACKUP" ]; then
  # 迁移期旧主库只进写口(第一个 default-server 所在的 pg_primary)
  awk -v line="    server legacy $ENTRY_BACKUP backup" '{print} /default-server/ && !done {print line; done=1}' /tmp/haproxy.cfg > /tmp/haproxy.cfg.new && mv /tmp/haproxy.cfg.new /tmp/haproxy.cfg
fi
NODES=""
for h in $(echo "$PT_ETCD_HOSTS" | tr ',' ' '); do NODES="$NODES -node $h"; done
# haproxy 变成 1 号进程之后(exec)confd 才开始,避免它的 USR2 打到还是 shell 的 1 号进程
( sleep 2; while :; do
    confd -backend etcdv3 -watch -confdir /etc/confd -prefix "/one/$PT_SCOPE" $NODES -scheme https \
      -client-cert /tls/node.crt -client-key /tls/node.key -client-ca-keys /tls/ca.crt -log-level warn || true
    sleep 2
  done ) &
python3 /opt/ha/ha-startup-state.py /tmp/haproxy.cfg
exec haproxy -W -db -f /tmp/haproxy.cfg
