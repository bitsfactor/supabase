#!/usr/bin/env python3
"""库容器在固定网络上的地址:只有子网一项配置,地址按约定由子网推导(子网里最后一个可用地址)。

部署钩子(pre-deploy.sh)在 docker compose 动任何容器之前运行:
  fixed-address.py prepare <环境文件>
子网取自进程环境里的 PT_NETWORK_SUBNET(平台跑钩子时把本次部署的配置放进钩子的环境,与写进环境文件的是同一份取值;
本脚本不解析环境文件)。推导地址,对照本机已有的固定网络核对,通过后把 PT_DB_ADDRESS 写进环境文件
(编排文件里库容器的固定地址与入口连本机库的地址都取它)。任何一项不过就报错退出,编排文件不会被执行,旧容器原样在跑。
"""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys

NETWORK_NAME = 'patroni-fixed'
DATABASE_CONTAINER = 'pt-db'
SUBNET_KEY = 'PT_NETWORK_SUBNET'
ADDRESS_KEY = 'PT_DB_ADDRESS'
# 网关 + 证书落地、发布、投票成员、库、入口、盯守各一个地址
MINIMUM_USABLE_ADDRESSES = 7


class FixedAddressError(ValueError):
    """子网或本机网络不满足约定;消息直接给操作者看。"""


def database_address(subnet_text):
    """子网 -> 库容器的固定地址(最后一个可用地址)。"""
    try:
        subnet = ipaddress.IPv4Network(subnet_text, strict=True)
    except ValueError as error:
        raise FixedAddressError(f'{SUBNET_KEY}={subnet_text!r} is not an IPv4 subnet: {error}') from None
    if subnet.num_addresses - 2 < MINIMUM_USABLE_ADDRESSES:
        raise FixedAddressError(f'{SUBNET_KEY}={subnet_text} is too small: needs {MINIMUM_USABLE_ADDRESSES} usable addresses')
    return str(subnet.broadcast_address - 1)


def check_existing_network(subnet_text, address, network):
    """本机已有的固定网络(docker network inspect 的一项;没有这张网时为 None)必须就是这个子网,网关不是这个地址,
    且地址没被库容器以外的容器占用。子网不同时 compose 会先停掉旧库容器、再因地址不在网内建不起新的,所以必须在这里拦住。"""
    if network is None:
        return
    configurations = (network.get('IPAM') or {}).get('Config') or []
    subnets = [entry.get('Subnet') for entry in configurations]
    if subnets != [subnet_text]:
        raise FixedAddressError(f'network {NETWORK_NAME} already exists with subnet {subnets}, configured {SUBNET_KEY}={subnet_text}; '
                                'refusing before any container is touched')
    if configurations[0].get('Gateway') == address:
        raise FixedAddressError(f'address {address} is the gateway of {NETWORK_NAME}; refusing before any container is touched')
    for container in (network.get('Containers') or {}).values():
        holder = container.get('Name')
        if container.get('IPv4Address', '').split('/')[0] == address and holder != DATABASE_CONTAINER:
            raise FixedAddressError(f'address {address} on {NETWORK_NAME} is held by container {holder}; '
                                    'refusing before any container is touched')


def with_derived_values(environment_text, values):
    """环境文件中更新固定地址与看护文件摘要,其余行原样。
    行只按换行符拆分(值里的其它控制字符原样保留);新行用平台写环境文件的写法(KEY="值"),这两项里没有要转义的字符。"""
    body = environment_text[:-1] if environment_text.endswith('\n') else environment_text
    lines = [line for line in body.split('\n') if line.partition('=')[0] not in values] if body else []
    return '\n'.join(lines + [f'{key}="{value}"' for key, value in values.items()]) + '\n'


def inspect_network():
    result = subprocess.run(['docker', 'network', 'inspect', NETWORK_NAME], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        if 'not found' in result.stderr.lower() or 'no such network' in result.stderr.lower():
            return None
        raise FixedAddressError(f'docker network inspect {NETWORK_NAME} failed: {result.stderr.strip()}')
    return json.loads(result.stdout)[0]


def prepare(environment_path, subnet_text):
    if not subnet_text:
        raise FixedAddressError(f'{SUBNET_KEY} is missing from the deploy configuration')
    address = database_address(subnet_text)
    check_existing_network(subnet_text, address, inspect_network())
    temporary = environment_path.with_name(environment_path.name + '.fixed-address')
    # 按字节读写:文本方式读会把值里的回车当成换行
    # 编排只比较挂载路径，看护内容变更必须也经过重建检查。
    source = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for name in ('supervise.py', 'pgsodium-key.sh'):
        digest.update((source / name).read_bytes())
    values = {ADDRESS_KEY: address, 'PT_SUPERVISOR_HASH': digest.hexdigest()}
    temporary.write_bytes(with_derived_values(environment_path.read_bytes().decode(), values).encode())
    temporary.chmod(environment_path.stat().st_mode & 0o777)
    temporary.replace(environment_path)
    print(f'fixed-address: {SUBNET_KEY}={subnet_text} -> {ADDRESS_KEY}={address}')


def main(arguments):
    if len(arguments) != 2 or arguments[0] != 'prepare':
        sys.exit('usage: fixed-address.py prepare <environment file>')
    try:
        prepare(Path(arguments[1]), os.environ.get(SUBNET_KEY, ''))
    except FixedAddressError as error:
        sys.exit(f'fixed-address: {error}')


if __name__ == '__main__':
    main(sys.argv[1:])
