#!/usr/bin/env bash
# 平台部署钩子(.deploy.patroni.yaml 的 pre_deploy):在 docker compose 动任何容器之前,由子网推导库容器固定地址并核对本机网络。
# 不过就退出,部署在这里停下,旧容器原样在跑。
set -euo pipefail
exec python3 docker/patroni/service/fixed-address.py prepare .env
