#!/usr/bin/env bash
set -euo pipefail
# 编排只比较挂载路径。文件变更也须触发重建检查。
digest=$(cat docker/patroni/supervise.py docker/patroni/pgsodium-key.sh | sha256sum)
python3 docker/patroni/service/fixed-address.py prepare .env "PT_SUPERVISOR_HASH=${digest%% *}"
