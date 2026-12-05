#!/bin/sh
# 测试替身:冒充 docker 命令,「docker network inspect」答 $FAKE_NETWORK 文件的内容,文件不在时答网络不存在。
[ -f "$FAKE_NETWORK" ] && exec cat "$FAKE_NETWORK"
echo "Error response from daemon: network patroni-fixed not found" >&2
exit 1
