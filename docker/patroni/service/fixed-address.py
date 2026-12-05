#!/usr/bin/env python3
"""库容器在固定网络上的地址:只有子网一项配置,地址按约定由子网推导(子网里最后一个可用地址)。

部署钩子(pre-deploy.sh)在 docker compose 动任何容器之前运行:
  fixed-address.py prepare <环境文件>
读环境文件里的 PT_NETWORK_SUBNET,推导地址,对照本机已有的固定网络核对,通过后把 PT_DB_ADDRESS 写进同一个环境文件
(编排文件里库容器的固定地址与入口连本机库的地址都取它)。任何一项不过就报错退出,编排文件不会被执行,旧容器原样在跑。
"""
import ipaddress
import json
from pathlib import Path
import subprocess
import sys

NETWORK_NAME = 'patroni-fixed'
DATABASE_CONTAINER = 'pt-db'
SUBNET_KEY = 'PT_NETWORK_SUBNET'
ADDRESS_KEY = 'PT_DB_ADDRESS'
# 网关 + 证书落地、投票成员、库、入口、盯守各一个地址
MINIMUM_USABLE_ADDRESSES = 6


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
    """本机已有的固定网络(docker network inspect 的一项;没有这张网时为 None)必须就是这个子网,且地址没被库容器以外的容器占用。
    子网不同时 compose 会先停掉旧库容器、再因地址不在网内建不起新的,所以必须在这里拦住。"""
    if network is None:
        return
    subnets = [entry.get('Subnet') for entry in (network.get('IPAM') or {}).get('Config') or []]
    if subnets != [subnet_text]:
        raise FixedAddressError(f'network {NETWORK_NAME} already exists with subnet {subnets}, configured {SUBNET_KEY}={subnet_text}; '
                                'refusing before any container is touched')
    for container in (network.get('Containers') or {}).values():
        holder = container.get('Name')
        if container.get('IPv4Address', '').split('/')[0] == address and holder != DATABASE_CONTAINER:
            raise FixedAddressError(f'address {address} on {NETWORK_NAME} is held by container {holder}; '
                                    'refusing before any container is touched')


def with_address(environment_text, address):
    """环境文件内容里 PT_DB_ADDRESS 换成(或补上)这个地址,其余行原样。"""
    lines = [line for line in environment_text.splitlines() if not line.startswith(f'{ADDRESS_KEY}=')]
    return '\n'.join(lines + [f'{ADDRESS_KEY}={address}']) + '\n'


def environment_value(environment_text, key):
    values = [line.split('=', 1)[1] for line in environment_text.splitlines() if line.startswith(f'{key}=')]
    if not values:
        raise FixedAddressError(f'{key} is missing from the environment file')
    return values[-1]


def inspect_network():
    result = subprocess.run(['docker', 'network', 'inspect', NETWORK_NAME], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        if 'not found' in result.stderr.lower() or 'no such network' in result.stderr.lower():
            return None
        raise FixedAddressError(f'docker network inspect {NETWORK_NAME} failed: {result.stderr.strip()}')
    return json.loads(result.stdout)[0]


def prepare(environment_path):
    environment_text = environment_path.read_text()
    subnet_text = environment_value(environment_text, SUBNET_KEY)
    address = database_address(subnet_text)
    check_existing_network(subnet_text, address, inspect_network())
    temporary = environment_path.with_name(environment_path.name + '.fixed-address')
    temporary.write_text(with_address(environment_text, address))
    temporary.chmod(environment_path.stat().st_mode & 0o777)
    temporary.replace(environment_path)
    print(f'fixed-address: {SUBNET_KEY}={subnet_text} -> {ADDRESS_KEY}={address}')


def main(arguments):
    if len(arguments) != 2 or arguments[0] != 'prepare':
        sys.exit('usage: fixed-address.py prepare <environment file>')
    try:
        prepare(Path(arguments[1]))
    except FixedAddressError as error:
        sys.exit(f'fixed-address: {error}')


if __name__ == '__main__':
    main(sys.argv[1:])
