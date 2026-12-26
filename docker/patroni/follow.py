"""每台入口一份。只跟随同一次多数读里的主库和成员,不参与选主。"""
from base64 import b64decode, b64encode
from http.client import HTTPException, HTTPSConnection
from ipaddress import ip_address
from itertools import chain
import json
import os
from pathlib import Path
import socket
import ssl
import time
from urllib.parse import urlsplit

STATE = Path('/var/lib/entry/state.json')
PORTS = Path('/opt/ha/ports.map')
READ_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError)


def request(connection, path, body):
    connection.request('POST', '/v3/' + path, json.dumps(body), {'Content-Type': 'application/json'})
    response = connection.getresponse()
    content = response.read()
    if response.status != 200:
        raise OSError(f'{path}: HTTP {response.status}')
    return json.loads(content)


def registry(scope, voters, seeds, context, clock):
    """每次读同一版本的 leader 和 members。复用连接,失败时轮换,成功后定期从投票组更新名单。"""
    prefix = f'/one/{scope}/'
    # members/ 的下一个前缀是 members0。缺省多数读,明确禁止本地旧读。
    bounds = {'key': b64encode((prefix + 'leader').encode()).decode(),
              'range_end': b64encode((prefix + 'members0').encode()).decode(), 'serializable': False}
    refresh_ns = 0
    connection = None
    preferred = []
    while True:
        for host in dict.fromkeys([*preferred, *voters, *seeds]):
            try:
                if connection is None:
                    connection = HTTPSConnection(host, context=context, timeout=0.45)
                result = request(connection, 'kv/range', bounds)
                records = registration(result.get('kvs', []), prefix.encode())
            except READ_ERRORS as error:
                print(f'entry: {host}: {error}')
                if connection:
                    connection.close()
                connection = None
                preferred = []
                refresh_ns = 0
                continue
            if clock() >= refresh_ns:
                try:
                    group = request(connection, 'cluster/member/list', {'linearizable': True})
                    addresses = [urlsplit(url).netloc for member in group['members'] if not member.get('isLearner')
                                 for url in member.get('clientURLs', []) if url.startswith('https://')]
                    if addresses:
                        voters = addresses
                        refresh_ns = clock() + 30_000_000_000
                        if host not in voters:
                            connection.close()
                            connection = None
                except READ_ERRORS as error:
                    print(f'entry: member list: {error}')
                    connection.close()
                    connection = None
            preferred = [host] if connection else []
            yield records, voters
            break
        else:
            yield {}, voters


def address(host, database_port, api_port):
    if not all(port and 0 < int(port) <= 65535 for port in (database_port, api_port)):
        raise ValueError('invalid member port')
    return [str(ip_address(host)), int(database_port), int(api_port)]


def registration(rows, prefix):
    """登记按成员解码。缺字段或地址无效只排除该成员,持锁者是否齐全由路由计算核对。"""
    members = {}
    leader = None
    for row in rows:
        try:
            key = b64decode(row['key']).removeprefix(prefix).decode()
            value = b64decode(row.get('value', ''))
            if key == 'leader':
                leader = value.decode()
            elif key.startswith('members/'):
                name = key.removeprefix('members/')
                member = json.loads(value)
                role = member['role']
                database = urlsplit(member['conn_url'])
                api = urlsplit(member['api_url'])
                if not isinstance(role, str) or not role or not api.hostname:
                    raise ValueError('incomplete member')
                members[name] = role, address(database.hostname, database.port, api.port)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            print(f"entry: invalid registration {row.get('key')}: {error}")
    return leader, members


def routes(records, local, local_address, positions, previous):
    """先保留原位置,新成员只填空位。主库不受读口容量限制。"""
    leader, registered = records
    # 缺少持锁者的完整登记时沿用上次结果。拿锁后仍在提升时先撤旧写口。
    role, _ = registered[leader]
    members = {name: local_address if name == local else endpoint for name, (_, endpoint) in registered.items()}
    slots = {'writer': [leader, *members[leader][:2]]} if role == 'primary' else {}
    if local in members:
        slots['local'] = [local, *members.pop(local)]
    for position in positions:
        name = previous.get(position, [None])[0]
        if name in members:
            slots[position] = [name, *members.pop(name)]
    free = (position for position in positions if position not in slots)
    for position, name in zip(free, sorted(members)):
        slots[position] = [name, *members[name]]
    return slots


def exchange(line):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(1)
        connection.connect('/tmp/haproxy.sock')
        connection.sendall(line.encode() + b'\n')
        with connection.makefile() as stream:
            return stream.read()


def command(line):
    reply = exchange(line)
    # 地址更新会回显变化,其余成功命令只返回换行。
    if not reply or (reply.strip() and not reply.startswith(('IP changed from ', 'no need to change the addr'))):
        raise OSError(f'{line}: {reply!r}')


def apply(slots, active):
    for position in dict.fromkeys(['writer', *slots, *active]):
        target = slots.get(position)
        if active.get(position) == target:
            continue
        backend = 'pg_primary' if position == 'writer' else 'pg_read'
        change = f'set server {backend}/{position} '
        print(f'entry: {position} {active.get(position)} -> {target}')
        # 停用会关闭这个位置的旧会话。只有地址和两步检查端口都写成功才放行。
        command(change + 'state maint')
        active.pop(position, None)
        if target:
            command(change + f'addr {target[1]} port {target[2]}')
            if backend == 'pg_read':
                command(f'set map {PORTS} {position} {target[3]}')
                # 2.8 离开维护时默认合格。先禁止分流,清零检查结果,再交给检查。
                command(change + 'state drain')
                command(change + 'health down')
            command(change + 'state ready')
            active[position] = target


def main(environment, clock):
    scope, local = environment['PT_SCOPE'], environment['ENTRY_LOCAL_MEMBER']
    local_address = address(environment['ENTRY_LOCAL_ADDRESS'], environment['ENTRY_LOCAL_DB_PORT'], environment['ENTRY_LOCAL_API_PORT'])
    positions = None
    context = ssl.create_default_context(cafile='/tls/ca.crt')
    # Python 3.13 起默认启用严格校验，现有节点证书缺少严格校验要求的签发者密钥标识。
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    context.load_cert_chain('/tls/node.crt', '/tls/node.key')
    saved = {}
    if STATE.exists():
        try:
            saved = json.loads(STATE.read_text())
        except (ValueError, OSError) as error:
            print(f'entry: snapshot: {error}')
    identity = {'scope': scope, 'local': local}
    if any(saved.get(key) != value for key, value in identity.items()):
        saved = {}
    slots = saved.get('slots', {})
    voters = saved.get('voters', [])
    seeds = [host.strip() for host in environment['PT_ETCD_HOSTS'].split(',')]
    updates = registry(scope, voters, seeds, context, clock)
    active = {}
    next_ns = clock()
    for records, voters in chain([({}, voters)], updates):
        if positions is None:
            try:
                rows = exchange('show servers state pg_read').splitlines()
                names = [fields[3] for fields in map(str.split, rows) if len(fields) >= 4 and fields[1] == 'pg_read']
                if 'local' not in names:
                    raise OSError('pg_read: missing local server')
                command(f'clear map {PORTS}')
                for name in names:
                    command(f'add map {PORTS} {name} 1')
                positions = [name for name in names if name != 'local']
                slots = {name: slot for name, slot in slots.items() if name in names or name == 'writer'}
            except OSError as error:
                print(f'entry: positions: {error}')
                time.sleep(1)
                continue
        if records:
            try:
                slots = routes(records, local, local_address, positions, slots)
            except READ_ERRORS as error:
                print(f'entry: incomplete registration: {error}')
        try:
            apply(slots, active)
            state = {**identity, 'slots': slots, 'voters': voters}
            if state != saved:
                temporary = STATE.with_suffix('.tmp')
                temporary.write_text(json.dumps(state))
                temporary.replace(STATE)
                saved = state
        except OSError as error:
            print(f'entry: update: {error}')
        time.sleep(max(0, next_ns - clock()) / 1_000_000_000)
        next_ns = clock() + 1_000_000_000


if __name__ == '__main__':
    main(os.environ, time.monotonic_ns)
