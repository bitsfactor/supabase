"""库入口测试库组:四台「机器」各跑一份平台标准部署(真 Patroni + 真 etcd + 真 Postgres + 本仓入口镜像,带证书)。

每台机器是一个 docker-in-docker 容器(自己的 dockerd、自己在外层网络上的地址),按平台标准部署的布局装在 /opt/patroni
(检出的 docker/patroni + .env),写配置、跑部署前与切换前钩子，再换容器;.env 的写入与部署钩子的调用都用平台(one)的同一段实现
(/drill/one/business/deployment_script_business.py,由 test_entry_fleet.py 从平台源码包拷进来);所以连法与线上相同:入口连本机库走库容器在固定网络上的地址,
连别的机器走登记的「机器地址:5433」(那台的发布端口)。m1-m3 是投票机,m4 不带 etcd。
在演练容器(rwdrill-runner,挂外层 docker 套接字)里运行:python3 fleet_drill.py up [old]|down|<场景>...;结果以一行 JSON 写到标准输出。
up old:四台先按旧清单装旧版(/drill/patroni-old 与 rwdrill-*:old 镜像),场景 upgrade 按发布顺序逐台升到新版。
所有对象名带 rwdrill- 前缀,只按精确名字删除;口令与证书现场生成,不碰任何线上密钥。
"""
import concurrent.futures
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import threading
import time

import psycopg2
import yaml

from one.business import deployment_script_business as platform
from one.model.deployment_manifest_info import parse_deploy_yaml

PREFIX = 'rwdrill'
NETWORK = f'{PREFIX}-wan'
SUBNET = '10.231.0.0/24'
MACHINES = {'m1': '10.231.0.11', 'm2': '10.231.0.12', 'm3': '10.231.0.13', 'm4': '10.231.0.14'}
VOTERS = ('m1', 'm2', 'm3')
# 机器镜像 = 演练容器镜像(docker-in-docker + python3,部署钩子在宿主上跑 python3,与线上机器相同)
DIND_IMAGE = 'rwdrill-runner:test'
RUNNER = f'{PREFIX}-runner'
RUNNER_ADDRESS = '10.231.0.100'
# 版本 -> (外层镜像名 -> 机器里的名字,与编排文件一致,所以编排文件原样使用、不构建;换版本 = 重新打这两个名字)
INNER_IMAGES = {version: {f'rwdrill-patroni:{version}': 'one-patroni-release:4.1.1' if version == 'test' else 'one-patroni:15.8.1.085-p4.1.1',
                          f'rwdrill-haproxy:{version}': 'one-patroni-haproxy:2.8'} for version in ('test', 'old')}
ETCD_IMAGE = 'quay.io/coreos/etcd:v3.5.17'
SOURCES = {'test': Path('/drill/patroni'), 'old': Path('/drill/patroni-old')}
STATE = Path(os.environ.get('FLEET_STATE', '/drill/state.json'))
INSTALL = '/opt/patroni'
COMPOSE_FILE = f'{INSTALL}/docker/patroni/service/docker-compose.yml'
SUBNET_FIXED = '10.254.240.0/28'
MANIFEST = parse_deploy_yaml(Path('/drill/deploy.patroni.yaml').read_text())
WRITE_PORT = 5000
READ_PORT = 5001
DB_PORT = 5433


def run(*arguments, input_bytes=None, timeout_seconds=120, check=True):
    result = subprocess.run(list(arguments), input=input_bytes, capture_output=True, timeout=timeout_seconds)
    if check and result.returncode != 0:
        raise RuntimeError(f'{arguments!r} -> {result.returncode}: {result.stderr.decode(errors="replace")[-2000:]}')
    return result.stdout.decode(errors='replace')


def machine_name(machine):
    return f'{PREFIX}-{machine}'


def on_machine(machine, *arguments, timeout_seconds=120, check=True):
    """在某台机器的 dockerd 上执行 docker 命令。"""
    return run('docker', 'exec', machine_name(machine), 'docker', *arguments, timeout_seconds=timeout_seconds, check=check)


def compose(machine, *arguments, timeout_seconds=600, check=True):
    """与平台部署相同的调用:安装目录的 .env、编排文件、项目名 patroni。"""
    return on_machine(machine, 'compose', '--env-file', f'{INSTALL}/.env', '-f', COMPOSE_FILE, '-p', 'patroni',
                      *arguments, timeout_seconds=timeout_seconds, check=check)


def platform_step(machine, block):
    """在机器的安装目录里执行平台部署脚本的一段。"""
    script = f'set -euo pipefail\nINSTALL_DIR={INSTALL}\ncd "$INSTALL_DIR"\numask 077\n{block}'
    return subprocess.run(['docker', 'exec', '-i', machine_name(machine), 'bash', '-s'], input=script, capture_output=True, text=True,
                          timeout=120)


def prepare_deployment(environment, manifest):
    return platform.render_env_file_block(environment) + '\n' + platform.render_hook_block(manifest, environment, 'pre_deploy')


def start_voter(machine, environment):
    platform_step(machine, prepare_deployment(environment, MANIFEST)).check_returncode()
    compose(machine, 'up', '-d', '--no-build', 'etcd')


def deploy(machine, environment, manifest=MANIFEST):
    """镜像就绪后按清单部署一台机器。失败时保留平台脚本的退出码和发布日志。"""
    return platform_step(machine, '\n'.join([prepare_deployment(environment, manifest),
        platform.render_hook_block(manifest, environment, 'pre_switch'),
        f'docker compose --env-file .env -f {COMPOSE_FILE} -p patroni up -d --no-build --remove-orphans']))


def load_state():
    return json.loads(STATE.read_text())


def generate_certificates():
    # 演练用的 OpenSSL 会自动补上线上节点证书没有的签发者标识。
    script = (SOURCES['test'] / 'tls/gen-certs.sh').read_text()
    extensions = 'basicConstraints=CA:FALSE'
    script = script.replace(extensions, extensions + r'\nauthorityKeyIdentifier=none')
    output = subprocess.run(
        ['bash', '-s'], input=script, capture_output=True, text=True, check=True, timeout=60,
        env={**os.environ, 'MACHINES': ' '.join(f'{name}={address}' for name, address in MACHINES.items())}).stdout
    certificates, machine = {}, None
    for line in output.splitlines():
        if line.startswith('# 每机配置: '):
            machine = line.split(': ', 1)[1]
            certificates[machine] = {}
        elif line.startswith('TLS_CA_B64='):
            authority = line.split('=', 1)[1]
        elif line.startswith(('TLS_CRT_B64=', 'TLS_KEY_B64=')) and machine:
            key, value = line.split('=', 1)
            certificates[machine][key] = value
    return authority, certificates


def password():
    return secrets.token_urlsafe(24)


def machine_environment(machine, authority, certificate, passwords):
    voters = ','.join(f'{name}=https://{MACHINES[name]}:2380' for name in VOTERS)
    lines = {
        'PT_NAME': machine, 'PT_HOST': MACHINES[machine],
        'PT_ETCD_HOSTS': ','.join(f'{MACHINES[name]}:2379' for name in VOTERS),
        'ETCD_NAME': machine, 'ETCD_IP': MACHINES[machine], 'ETCD_INITIAL_CLUSTER': voters,
        'TLS_CA_B64': authority, 'TLS_CRT_B64': certificate['TLS_CRT_B64'], 'TLS_KEY_B64': certificate['TLS_KEY_B64'],
        'PT_NETWORK_SUBNET': SUBNET_FIXED, **passwords,
    }
    if machine in VOTERS:
        lines['COMPOSE_PROFILES'] = 'etcd'
    return lines


def start_machine(machine):
    name = machine_name(machine)
    run('docker', 'run', '-d', '--privileged', '--name', name, '--hostname', machine, '--network', NETWORK,
        '--ip', MACHINES[machine], '-v', f'{name}-docker:/var/lib/docker', '-e', 'DOCKER_TLS_CERTDIR=', DIND_IMAGE,
        '--host=unix:///var/run/docker.sock')
    for _ in range(120):
        if subprocess.run(['docker', 'exec', name, 'docker', 'version'], capture_output=True, timeout=20).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError(f'{name}: dockerd did not start')


def load_images(machine, archive):
    with open(archive, 'rb') as handle:
        subprocess.run(['docker', 'exec', '-i', machine_name(machine), 'docker', 'load'], stdin=handle,
                       check=True, capture_output=True, timeout=1800)


def use_images(machine, version):
    """机器里编排文件用的镜像名指向这个版本(相当于平台部署的构建一步;在跑的容器不受影响)。"""
    for outer, inner in INNER_IMAGES[version].items():
        on_machine(machine, 'tag', outer, inner)


def install_service(machine, version):
    """检出这个版本的 docker/patroni 到安装目录。"""
    name = machine_name(machine)
    run('docker', 'exec', name, 'sh', '-c', f'mkdir -p {INSTALL}/docker && cd {INSTALL}/docker && '
        'if test -d patroni; then mv patroni "$(mktemp -d)/patroni"; fi')
    run('docker', 'cp', str(SOURCES[version]), f'{name}:{INSTALL}/docker/patroni')


def read_environment(machine):
    return run('docker', 'exec', machine_name(machine), 'cat', f'{INSTALL}/.env')


def patroni_members(machine):
    output = on_machine(machine, 'exec', '-u', 'postgres', 'pt-db', 'patronictl', '-c', '/etc/patroni/patroni.yml',
                        'list', '-f', 'json', check=False, timeout_seconds=30)
    return json.loads(output) if output.strip().startswith('[') else []


def wait_members(expected, timeout_seconds=600):
    """等到 expected 里的成员都健康:恰好一个主在跑,其余在流复制;任一台能答成员表即可(有的机器可能正被停着)。"""
    deadline = time.time() + timeout_seconds
    members = []
    while time.time() < deadline:
        for machine in expected:
            members = patroni_members(machine)
            if members:
                break
        states = {row['Member']: (row['Role'], row['State']) for row in members}
        leaders = [name for name, (role, state) in states.items() if role == 'Leader' and state == 'running']
        if len(leaders) == 1 and leaders[0] in expected and all(
                name in states and (name in leaders or states[name][1] == 'streaming') for name in expected):
            return members
        time.sleep(1)
    raise RuntimeError(f'members not ready: {members}')


def up(version='test'):
    run('docker', 'network', 'create', '--subnet', SUBNET, NETWORK)
    # 演练客户端所在的容器也接到这张网上(客户端从这里连各机器的写口、读口与库端口)
    run('docker', 'network', 'connect', '--ip', RUNNER_ADDRESS, NETWORK, RUNNER)
    with concurrent.futures.ThreadPoolExecutor(len(MACHINES)) as pool:
        list(pool.map(start_machine, MACHINES))
    archive = '/tmp/rwdrill-images.tar'
    versions = ('test', 'old') if version == 'old' else ('test',)
    # 只导出摘要会丢掉镜像的仓库名，内层编排无法按仓库和摘要找到镜像。
    database = yaml.safe_load((SOURCES['test'] / 'service/docker-compose.yml').read_text())['services']['db']['image']
    run('docker', 'save', '-o', archive, ETCD_IMAGE, database.partition('@')[0],
        *[image for name in versions for image in INNER_IMAGES[name]], timeout_seconds=1800)
    with concurrent.futures.ThreadPoolExecutor(len(MACHINES)) as pool:
        list(pool.map(lambda machine: load_images(machine, archive), MACHINES))
    os.remove(archive)
    authority, certificates = generate_certificates()
    passwords = {'PT_REST_PASSWORD': password(), 'PT_SUPERUSER_PASSWORD': password(), 'PT_REPL_PASSWORD': password()}
    environments = {machine: machine_environment(machine, authority, certificates[machine], passwords) for machine in MACHINES}
    for machine in MACHINES:
        use_images(machine, version)
        install_service(machine, version)
    STATE.write_text(json.dumps({'superuser_password': passwords['PT_SUPERUSER_PASSWORD'],
                                 'rest_password': passwords['PT_REST_PASSWORD'], 'environments': environments}))
    manifest = parse_deploy_yaml(Path('/drill/deploy-old.yaml').read_text()) if version == 'old' else MANIFEST
    with concurrent.futures.ThreadPoolExecutor(len(VOTERS)) as pool:
        list(pool.map(lambda m: start_voter(m, environments[m]), VOTERS))
        for result in pool.map(lambda m: deploy(m, environments[m], manifest), VOTERS):
            result.check_returncode()
    wait_members(VOTERS)
    deploy('m4', environments['m4'], manifest).check_returncode()
    return wait_members(list(MACHINES))


def down():
    names = [machine_name(machine) for machine in MACHINES]
    run('docker', 'rm', '-f', *names, check=False)
    run('docker', 'volume', 'rm', *[f'{name}-docker' for name in names], check=False)
    run('docker', 'network', 'disconnect', '-f', NETWORK, RUNNER, check=False)
    run('docker', 'network', 'rm', NETWORK, check=False)


# ---------------- 演练客户端 ----------------

MONITOR = 'drill-monitor'
LAG_THRESHOLD_BYTES = 16777216
SAMPLE_INTERVAL_SECONDS = 0.1


class Fleet:
    """客户端视角:按机器地址连写口、读口与库端口;用库容器的主机名认出一次连接落在哪个成员。"""

    def __init__(self):
        self.password = load_state()['superuser_password']
        self.hostnames = {}
        self.lock = threading.Lock()

    def connect(self, machine, port, application, timeout_seconds=4):
        connection = psycopg2.connect(host=MACHINES[machine], port=port, user='supabase_admin', password=self.password,
                                      dbname='postgres', connect_timeout=timeout_seconds, application_name=application)
        connection.autocommit = True
        return connection

    def member_of(self, hostname):
        with self.lock:
            if hostname not in self.hostnames:
                for machine in MACHINES:
                    name = on_machine(machine, 'exec', 'pt-db', 'hostname', check=False, timeout_seconds=20).strip()
                    if name:
                        self.hostnames[name] = machine
            return self.hostnames.get(hostname, hostname)

    def sql(self, machine, query, parameters=None):
        """直连某台机器的库端口(不经入口)。"""
        connection = self.connect(machine, DB_PORT, MONITOR)
        try:
            cursor = connection.cursor()
            cursor.execute(query, parameters)
            return cursor.fetchall() if cursor.description else []
        finally:
            connection.close()

    def landing(self, connection):
        cursor = connection.cursor()
        cursor.execute("select pg_read_file('/etc/hostname'), pg_is_in_recovery()")
        hostname, in_recovery = cursor.fetchone()
        return self.member_of(hostname.strip()), in_recovery


def now():
    return time.monotonic()


def error_text(error):
    return str(error).strip().splitlines()[0][:120] if str(error).strip() else type(error).__name__


class Sampler(threading.Thread):
    """每 100 毫秒新建一条连接读一次(读口)或写一行(写口),记录落在哪个成员、是否失败。"""

    def __init__(self, fleet, machine, port, application, write=False):
        super().__init__(daemon=True)
        self.fleet, self.machine, self.port, self.application, self.write = fleet, machine, port, application, write
        self.records = []
        self.halt = threading.Event()

    def run(self):
        while not self.halt.is_set():
            started = now()
            member, in_recovery, error = None, None, None
            try:
                connection = self.fleet.connect(self.machine, self.port, self.application)
                try:
                    member, in_recovery = self.fleet.landing(connection)
                    if self.write:
                        connection.cursor().execute('insert into drill_writes(machine) values (%s)', (self.machine,))
                finally:
                    connection.close()
            except Exception as failure:
                error = error_text(failure)
            self.records.append({'t': started, 'completed': now(), 'member': member, 'in_recovery': in_recovery, 'error': error})
            self.halt.wait(max(0.0, SAMPLE_INTERVAL_SECONDS - (now() - started)))

    def stop(self):
        self.halt.set()
        self.join(10)
        self.fleet.samples[self.port].append(self.records)
        return self.records


class PoolWriter(threading.Thread):
    """模拟服务的写池:几条长连接每 100 毫秒写一行,出错就丢掉连接重连。记下落到从库的次数。"""

    def __init__(self, fleet, machine, connections=4):
        super().__init__(daemon=True)
        self.fleet, self.machine, self.size = fleet, machine, connections
        self.records = []
        self.halt = threading.Event()

    def run(self):
        pool = [None] * self.size
        while not self.halt.is_set():
            started = now()
            for index in range(self.size):
                error, member, in_recovery = None, None, None
                try:
                    if pool[index] is None:
                        pool[index] = self.fleet.connect(self.machine, WRITE_PORT, 'drill-write')
                    member, in_recovery = self.fleet.landing(pool[index])
                    pool[index].cursor().execute('insert into drill_writes(machine) values (%s)', (self.machine,))
                except Exception as failure:
                    error = error_text(failure)
                    try:
                        pool[index].close()
                    except Exception:
                        pass
                    pool[index] = None
                self.records.append({'t': started, 'completed': now(), 'member': member, 'in_recovery': in_recovery, 'error': error})
            self.halt.wait(max(0.0, SAMPLE_INTERVAL_SECONDS - (now() - started)))
        for connection in pool:
            if connection is not None:
                connection.close()

    def stop(self):
        self.halt.set()
        self.join(15)
        self.fleet.samples[WRITE_PORT].append(self.records)
        return self.records


class Held:
    """一条长连接:记下落在哪个成员;每 200 毫秒问一次,记下第一次失败(被掐)的时刻。"""

    def __init__(self, fleet, machine, port, application):
        self.connection = fleet.connect(machine, port, application)
        self.member, _ = fleet.landing(self.connection)
        self.cut_at = None
        self.halt = threading.Event()
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()

    def watch(self):
        while not self.halt.is_set() and self.cut_at is None:
            try:
                self.connection.cursor().execute('select 1')
            except Exception:
                self.cut_at = now()
            self.halt.wait(0.2)

    def close(self):
        self.halt.set()
        self.thread.join(5)
        try:
            self.connection.close()
        except Exception:
            pass


def hold(fleet, machine, port, count, application='drill-held-read'):
    with concurrent.futures.ThreadPoolExecutor(min(count, 64)) as pool:
        return list(pool.map(lambda _: Held(fleet, machine, port, application), range(count)))


def summarize(records, origin):
    """一组采样相对 origin 的统计:失败数、失败出现的时间窗、各成员落点次数。"""
    failures = [round((row['t'] - origin) * 1000) for row in records if row['error']]
    landed = {}
    for row in records:
        if row['member']:
            landed[row['member']] = landed.get(row['member'], 0) + 1
    return {'attempts': len(records), 'failures': len(failures),
            'failure_window_ms': [min(failures), max(failures)] if failures else None, 'landed': landed,
            'errors': sorted({row['error'] for row in records if row['error']})[:3]}


def first_after(records, origin, predicate):
    for row in records:
        if row['t'] >= origin and predicate(row):
            return round((row['t'] - origin) * 1000)
    return None


def patronictl(machine, *arguments, timeout_seconds=120):
    return on_machine(machine, 'exec', '-u', 'postgres', 'pt-db', 'patronictl', '-c', '/etc/patroni/patroni.yml',
                      *arguments, timeout_seconds=timeout_seconds)


def roles():
    members = wait_members(list(MACHINES))
    leader = next(row['Member'] for row in members if row['Role'] == 'Leader')
    return leader, [name for name in MACHINES if name != leader]


def kill_postmaster(machine):
    on_machine(machine, 'exec', 'pt-db', 'sh', '-c', 'kill -9 $(head -1 /var/lib/postgresql/data/postmaster.pid)')


def entry_state(machine):
    """入口统计:各后端里各成员的状态。"""
    script = """
import csv, json, socket
slots = json.load(open('/var/lib/entry/state.json'))['slots']
with socket.socket(socket.AF_UNIX) as connection:
    connection.connect('/tmp/haproxy.sock')
    connection.sendall(b'show stat\\n')
    for row in csv.DictReader(connection.makefile()):
        slot = slots.get(row['svname'])
        if slot:
            status = 'UP' if row['status'] == 'no check' else row['status'].split()[0]
            print(row['# pxname'], slot[0], status, row['scur'], row['addr'])
"""
    rows = on_machine(machine, 'exec', 'pt-ha', 'python3', '-c', script, check=False, timeout_seconds=20).splitlines()
    return [row.split() for row in rows if row.strip()]


def worker_pid(machine):
    """入口当前工作进程号(每次重载换一个);入口不在时为 None。"""
    script = ('import socket\ns=socket.socket(socket.AF_UNIX);s.connect("/tmp/haproxy.sock");s.sendall(b"show info\\n")\n'
              'd=b""\nwhile True:\n c=s.recv(65536)\n if not c: break\n d+=c\n'
              'print([x.split(": ")[1] for x in d.decode().splitlines() if x.startswith("Pid: ")][0])\n')
    return on_machine(machine, 'exec', 'pt-ha', 'python3', '-c', script, check=False, timeout_seconds=20).strip() or None


def entry_process(machine):
    """入口当前工作进程号与入口日志里至今的重载次数。"""
    pid = worker_pid(machine)
    logs = subprocess.run(['docker', 'exec', machine_name(machine), 'docker', 'logs', 'pt-ha'], capture_output=True, text=True,
                          timeout=60)
    text = logs.stdout + logs.stderr
    return {'pid': pid or None, 'reloads': text.count('entry: reloading') + text.count('entry: reloaded')}


def entry_processes():
    with concurrent.futures.ThreadPoolExecutor(len(MACHINES)) as pool:
        return dict(zip(MACHINES, pool.map(entry_process, MACHINES)))


def reload_report(before, after):
    """各入口在 before 与 after 之间的重载次数与进程号是否变了。"""
    return {machine: {'reloads': after[machine]['reloads'] - before[machine]['reloads'],
                      'pid_changed': after[machine]['pid'] != before[machine]['pid'],
                      'pid': [before[machine]['pid'], after[machine]['pid']]} for machine in MACHINES}


def etcd_members(*arguments):
    """在投票机 m1 上读写 Patroni 成员表(etcd 前缀 /one/supabase-main/members/)。"""
    return on_machine('m1', 'exec', 'pt-etcd', 'etcdctl', f'--endpoints=https://{MACHINES["m1"]}:2379', '--cacert=/tls/ca.crt',
                      '--cert=/tls/node.crt', '--key=/tls/node.key', *arguments, timeout_seconds=30)


GHOST_ADDRESS = '10.231.0.50'


def put_ghost_member(name, address):
    """登记一个新成员(地址上没有机器,检查会判它下线):各入口只改它的位置。"""
    value = json.dumps({'conn_url': f'postgres://{address}:{DB_PORT}/postgres',
                        'api_url': f'https://{address}:8008/patroni', 'state': 'running', 'role': 'replica'})
    etcd_members('put', f'/one/supabase-main/members/{name}', value)


def delete_ghost_member(name):
    etcd_members('del', f'/one/supabase-main/members/{name}')


def replica_lag_bytes(fleet, leader, member):
    """主库当前位置减去该从库已回放的位置(字节)。"""
    replayed = fleet.sql(member, 'select pg_last_wal_replay_lsn()::text')[0][0]
    return int(fleet.sql(leader, 'select pg_wal_lsn_diff(pg_current_wal_lsn(), %s::pg_lsn)::bigint', (replayed,))[0][0])


def fill_wal(fleet, leader, megabytes):
    """在主库写入约 megabytes 兆字节(表在每个场景结束时清空)。"""
    fleet.sql(leader, "insert into drill_fill(pad) select repeat(md5(random()::text), 32) from generate_series(1, %s)",
              (megabytes * 1024,))


def block_replication(machine, leader, blocked):
    """在 machine 这台机器上断开(或恢复)它的库到主库库端口的流量:复制收不到新日志,从而落后。入口自己的连接不受影响。"""
    address = on_machine(machine, 'inspect', 'pt-db', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}').strip()
    rule = ['-s', address, '-d', MACHINES[leader], '-p', 'tcp', '--dport', str(DB_PORT), '-j', 'REJECT', '--reject-with', 'tcp-reset']
    run('docker', 'exec', machine_name(machine), 'iptables', '-I' if blocked else '-D', 'DOCKER-USER', *rule)
    if blocked:
        # 已建立的复制连接也要断,否则它照常收日志
        Fleet().sql(leader, 'select pg_terminate_backend(pid) from pg_stat_replication where application_name = %s', (machine,))


def running_leaders(machine):
    return [row['Member'] for row in patroni_members(machine) if row['Role'] == 'Leader' and row['State'] == 'running']


def prepare(fleet):
    leader, _ = roles()
    fleet.sql(leader, 'create table if not exists drill_writes(id bigserial primary key, at timestamptz default now(), machine text)')
    fleet.sql(leader, 'create table if not exists drill_fill(id bigserial primary key, pad text)')
    fleet.sql(leader, 'truncate drill_fill')


def samplers(fleet, port=READ_PORT, application='drill-sampler-read', write=False, machines=MACHINES):
    threads = {machine: Sampler(fleet, machine, port, application, write) for machine in machines}
    for thread in threads.values():
        thread.start()
    return threads


def stop_all(threads):
    return {machine: thread.stop() for machine, thread in threads.items()}


# ---------------- 场景 ----------------

def database_process(machine):
    return on_machine(machine, 'exec', 'pt-db', 'head', '-1', '/var/lib/postgresql/data/postmaster.pid').strip()


def versions(machine):
    paths = on_machine(machine, 'exec', 'pt-db', 'readlink', '-f', '/releases/current', '/releases/accepted', '/etc/patroni')
    return [Path(path).name for path in paths.splitlines()]


def publish(machine, changes):
    return deploy(machine, {**load_state()['environments'][machine], **changes})


def scenario_nofailover(fleet):
    """禁止一台投票从库接主，停掉原主整机，恢复后再放开竞选。"""
    leader, replicas = roles()
    target = next(name for name in replicas if name in VOTERS)

    def tags():
        member = next(row for row in wait_members(list(MACHINES)) if row['Member'] == target)
        return member.get('Tags', {})

    started = fleet.sql(target, 'select pg_postmaster_start_time()')
    monitor = Poller(lambda: fleet.sql(target, 'select pg_is_in_recovery()')[0][0], SAMPLE_INTERVAL_SECONDS)
    monitor.start()
    try:
        publish(target, {'PT_NOFAILOVER': 'true'}).check_returncode()
        enabled = tags()
        run('docker', 'stop', machine_name(leader))
        try:
            members = wait_members(replicas)
            elected = next(row['Member'] for row in members if row['Role'] == 'Leader')
        finally:
            run('docker', 'start', machine_name(leader))
            wait_members(list(MACHINES))
    finally:
        publish(target, {'PT_NOFAILOVER': 'false'}).check_returncode()
        samples = monitor.stop()
    return {'old': leader, 'new': elected, 'target': target, 'tags': enabled, 'restored_tags': tags(),
            'restarted': fleet.sql(target, 'select pg_postmaster_start_time()') != started,
            'checks': len(samples), 'replica_only': all(value is True for _, value in samples)}


def scenario_lagging_release(fleet):
    leader, replicas = roles()
    target = replicas[0]
    before = versions(target)
    maximum = yaml.safe_load(patronictl(leader, 'show-config'))['maximum_lag_on_failover']
    load = traffic(fleet)
    start_pools(load)
    block_replication(target, leader, True)
    try:
        fill_wal(fleet, leader, maximum // 1048576 + 16)
        lag = replica_lag_bytes(fleet, leader, target)
        result = publish(target, {'PT_MAX_CONNECTIONS': '2013'}).returncode
        return {'exit': result, 'before': before, 'after': versions(target), 'maximum': maximum,
                'lag': lag, 'remaining': replica_lag_bytes(fleet, leader, target)}
    finally:
        stop_traffic(load)
        block_replication(target, leader, False)
        fleet.sql(leader, 'truncate drill_fill')
        wait_members(list(MACHINES))


def failed_release(machine):
    # 只在真库的数据目录放阻塞标记。试启动无数据卷，重发时用同一个镜像。
    run('docker', 'exec', '-i', machine_name(machine), 'docker', 'build', '-t', 'one-patroni-release:4.1.1', '-',
        input_bytes=b"""FROM rwdrill-patroni:test
RUN sed -i '2i if [ -e "$PGDATA/drill-hold" ]; then exec sleep 90; fi' /bundle/entrypoint.sh
""")
    on_machine(machine, 'exec', 'pt-db', 'touch', '/var/lib/postgresql/data/drill-hold')
    previous = versions(machine)[1]
    started = now()
    result = publish(machine, {})
    elapsed = round((now() - started) * 1000)
    message = result.stdout + result.stderr
    failed = versions(machine)
    timestamps = [datetime.fromisoformat(line.split()[0].replace('Z', '+00:00'))
                  for line in on_machine(machine, 'logs', '--timestamps', 'pt-db').splitlines()
                  if f'starting {failed[0]}' in line or f'{failed[0]} failed takeover' in line]
    return {'exit': result.returncode, 'deployment_ms': elapsed, 'message': message.strip(), 'previous': previous, 'failed': failed,
            'rollback_ms': round((timestamps[-1] - timestamps[-2]).total_seconds() * 1000)}


def scenario_rejected_restart(fleet):
    _, replicas = roles()
    target = replicas[-1]
    load = traffic(fleet)
    start_pools(load)
    result = failed_release(target)
    # 首行输出可能早于 Docker 记录 StartedAt，只比较重启前后新增的启动行。
    previous = on_machine(target, 'logs', 'pt-db').splitlines()
    on_machine(target, 'restart', 'pt-db')
    started = now()
    try:
        wait_members(list(MACHINES), timeout_seconds=90)
        fleet.sql(target, 'select 1')
        result['startup_ms'] = round((now() - started) * 1000)
        added = on_machine(target, 'logs', 'pt-db').splitlines()[len(previous):]
        result['starts'] = [line.split()[1] for line in added if line.startswith('starting ')]
        result['after'] = versions(target)
        return result
    finally:
        on_machine(target, 'exec', 'pt-db', 'unlink', '/var/lib/postgresql/data/drill-hold')
        stop_traffic(load)
        use_images(target, 'test')


def scenario_live_release(fleet):
    """同一主库连续换五次版本。管理程序每次都要换，数据库和长读连接保留。"""
    leader, _ = roles()
    held = [connection for machine in MACHINES for connection in hold(fleet, machine, READ_PORT, 2)]
    load = traffic(fleet)
    start_pools(load)
    started = now()
    history = [versions(leader)[1]]
    processes = [database_process(leader)]
    try:
        current = on_machine(leader, 'exec', 'pt-db', 'readlink', '/releases/current')
        refused = publish(leader, {'PT_DB_CONFIG_VOLUME': 'drill-other-config', 'PT_NOSYNC': 'true'})
        assert refused.returncode and '先换主库' in refused.stderr, refused.stderr
        assert on_machine(leader, 'exec', 'pt-db', 'readlink', '/releases/current') == current
        for _ in range(5):
            publish(leader, {'PT_NOSYNC': 'true' if len(history) % 2 else 'false'}).check_returncode()
            history.append(versions(leader)[1])
            processes.append(database_process(leader))
        return {'versions': history, 'processes': processes, 'held': held_cut_summary(held, started)}
    finally:
        stop_traffic(load)
        for connection in held:
            connection.close()


def scenario_failed_release(fleet):
    leader, _ = roles()
    load = traffic(fleet)
    start_pools(load)
    before = database_process(leader)
    try:
        result = failed_release(leader)
        on_machine(leader, 'exec', 'pt-db', 'unlink', '/var/lib/postgresql/data/drill-hold')
        result['retry_exit'] = publish(leader, {}).returncode
        result['after'] = versions(leader)
        result['processes'] = [before, database_process(leader)]
        return result
    finally:
        stop_traffic(load)
        use_images(leader, 'test')


def scenario_rejected_key(fleet):
    leader, _ = roles()
    previous = versions(leader)[1]
    before = database_process(leader)
    load = traffic(fleet)
    start_pools(load)
    try:
        result = publish(leader, {'PT_PGSODIUM_ROOT_KEY': 'invalid'}).returncode
        failed = versions(leader)
        logs = on_machine(leader, 'logs', 'pt-db')
        return {'exit': result, 'previous': previous, 'failed': failed,
                'rejections': logs.count(f'{failed[0]} root key rejected'),
                'processes': [before, database_process(leader)]}
    finally:
        stop_traffic(load)
        publish(leader, {}).check_returncode()


def scenario_clock_jump(fleet):
    leader, _ = roles()
    before = database_process(leader)
    load = traffic(fleet)
    start_pools(load)
    try:
        manager = on_machine(leader, 'exec', 'pt-db', 'pgrep', '-f', '/etc/patroni/bin/patroni patroni.yml$').strip()
        on_machine(leader, 'exec', '-u', 'postgres', 'pt-db', 'python3', '-c', """
from pathlib import Path
import os, signal, sys
path = Path(os.environ['PGDATA']) / 'postmaster.pid'
lines = path.read_text().splitlines()
lines[2] = str(int(lines[2]) - 10)
path.write_text('\\n'.join(lines) + '\\n')
os.kill(int(sys.argv[1]), signal.SIGKILL)
""", manager)
        # 由刚重启的管理程序回答，不使用可能还没过期的登记。
        on_machine(leader, 'exec', 'pt-db', 'python3', '-c', """
import os, sys, time
sys.path.insert(0, '/opt')
from supervise import probe
for _ in range(30):
    if probe(os.environ['PT_REST_LISTEN_PORT'], 'health') is None:
        break
    time.sleep(1)
else:
    sys.exit('database not recognized')
""")
        current = on_machine(leader, 'exec', 'pt-db', 'pgrep', '-f', '/etc/patroni/bin/patroni patroni.yml$').strip()
        return {'managers': [manager, current], 'processes': [before, database_process(leader)]}
    finally:
        stop_traffic(load)


def scenario_paused_stop(fleet):
    leader, replicas = roles()
    target = replicas[0]
    image = on_machine(target, 'inspect', '-f', '{{.Config.Image}}', 'pt-db').strip()
    patronictl(leader, 'pause', '--wait', 'supabase-main')
    load = traffic(fleet)
    start_pools(load)
    try:
        on_machine(target, 'stop', 'pt-db', timeout_seconds=150)
        status = on_machine(target, 'inspect', '-f', '{{.State.ExitCode}}', 'pt-db').strip()
        control = on_machine(target, 'run', '--rm', '--volumes-from', 'pt-db:ro', '-e', 'LC_ALL=C',
                             '--entrypoint', 'pg_controldata', image)
        return {'exit': status, 'state': next(line.split(':', 1)[1].strip() for line in control.splitlines()
                                              if line.startswith('Database cluster state:'))}
    finally:
        stop_traffic(load)
        on_machine(target, 'start', 'pt-db')
        patronictl(leader, 'resume', '--wait', 'supabase-main')
        wait_members(list(MACHINES))


def scenario_isolated_primary(fleet):
    """只留下演练客户。先让新主当选，只恢复成员互访，投票组仍不可达。"""
    leader, replicas = roles()
    ttl = yaml.safe_load(patronictl(leader, 'show-config'))['ttl']
    process = database_process(leader)
    rules = ['OUTPUT -p tcp --dport 2379 -j REJECT']
    for address in MACHINES.values():
        rules.extend([f'OUTPUT -d {address} -j REJECT', f'INPUT -s {address} -j REJECT'])

    def firewall(action, changes):
        commands = ' && '.join(f'iptables {action} {rule}' for rule in changes)
        on_machine(leader, 'run', '--rm', '--network', 'container:pt-db', '--cap-add', 'NET_ADMIN',
                   '--entrypoint', 'sh', 'one-patroni-haproxy:2.8', '-ec', commands)

    firewall('-I', rules)
    started = now()
    writes = []
    try:
        while now() - started < ttl + 60:
            fleet.sql(leader, "insert into drill_writes(machine) values ('isolated')")
            if database_process(leader) != process:
                raise RuntimeError('database restarted during isolation')
            writes.append(round((now() - started) * 1000))
            time.sleep(2)
        elected = running_leaders(replicas[0])
        firewall('-D', rules[1:])
        rules = rules[:1]
        restored = now()
        while now() - restored < 60:
            logs = run('docker', 'exec', machine_name(leader), 'sh', '-c', 'docker logs --tail 300 pt-db 2>&1')
            if 'demoted self because DCS is not accessible' in logs:
                break
            time.sleep(1)
        reply = logs.find(f'Got response from {elected[0]} ') if elected else -1
        return {'ttl': ttl, 'writes': len(writes), 'first_ms': writes[0], 'last_ms': writes[-1], 'elected': elected,
                'leader_reply': reply >= 0 and 'Running as a leader' in logs[reply:].splitlines()[0],
                'demoted_after_reply': logs.find('demoted self because DCS is not accessible') > reply >= 0,
                'demotion_ms': round((now() - restored) * 1000)}
    finally:
        firewall('-D', rules)
        wait_members(list(MACHINES))


def scenario_primary_process_dead(fleet):
    """只杀主库进程，计到本机读口第一次成功读取，本机恢复和转到从库都算。"""
    leader, _ = roles()
    held = hold(fleet, leader, READ_PORT, 4)
    threads = samplers(fleet)
    time.sleep(3)
    killed = now()
    kill_postmaster(leader)
    confirmed = now()
    evidence = []
    for _ in range(6):
        time.sleep(1)
        evidence.append({'after_ms': round((now() - killed) * 1000),
                         'db_port_via_host_address': on_machine(leader, 'exec', 'pt-ha', 'sh', '-c',
                                                                f'timeout 2 nc -z {MACHINES[leader]} {DB_PORT} && echo open || echo closed',
                                                                check=False).strip(),
                         'postgres_ready': on_machine(leader, 'exec', 'pt-db', 'sh', '-c', 'pg_isready -h 127.0.0.1 -p 5432 >/dev/null && echo yes || echo no',
                                                      check=False).strip(),
                         'read_check': [row for row in entry_state(leader) if row[:2] == ['pg_read', leader]]})
    time.sleep(14)
    records = stop_all(threads)
    for connection in held:
        connection.close()
    restarted = wait_members(list(MACHINES))
    own = records[leader]
    recovered = next((row for row in own if row['t'] >= confirmed and not row['error']), None)
    return {'leader': leader, 'evidence': evidence,
            'own': {**summarize(own, killed),
                    'first_read_ms': round((recovered['completed'] - killed) * 1000) if recovered else None,
                    'first_read_member': recovered and recovered['member']},
            'others': {machine: summarize(rows, killed) for machine, rows in records.items() if machine != leader},
            'held_cut_ms': [round((row.cut_at - killed) * 1000) if row.cut_at else None for row in held],
            'leader_after': next(row['Member'] for row in restarted if row['Role'] == 'Leader')}


def recovery_case(fleet, local, degrade, restore, ready, description):
    """本机从库不合格 -> 恢复:新读连接何时离开 / 回到本机;本机上的旧读连接是否被掐;恢复后备用成员上的旧连接是否留着。"""
    held_local = hold(fleet, local, READ_PORT, 6)
    sampler = Sampler(fleet, local, READ_PORT, 'drill-sampler-read')
    sampler.start()
    time.sleep(2)
    degraded_at = now()
    detail = degrade(sampler)
    left_ms = None
    while now() - degraded_at < 60:
        left_ms = first_after(sampler.records, degraded_at, lambda row: row['member'] not in (None, local))
        if left_ms is not None:
            break
        time.sleep(0.2)
    time.sleep(3)
    held_backup = hold(fleet, local, READ_PORT, 6) if left_ms is not None else []
    restored_at = now()
    restore()
    ready()
    back_ms = None
    while now() - restored_at < 120:
        back_ms = first_after(sampler.records, restored_at, lambda row: row['member'] == local)
        if back_ms is not None:
            break
        time.sleep(0.2)
    time.sleep(10)
    records = sampler.stop()
    result = {'case': description, 'detail': detail, 'left_local_after_ms': left_ms,
              'held_local_landed': sorted({row.member for row in held_local}),
              'held_local_cut_ms': [round((row.cut_at - degraded_at) * 1000) if row.cut_at else None for row in held_local],
              'held_backup_landed': sorted(row.member for row in held_backup),
              'held_backup_cut_after_recovery': sum(1 for row in held_backup if row.cut_at and row.cut_at >= restored_at),
              'back_to_local_after_restore_ms': back_ms,
              'during': summarize([row for row in records if degraded_at <= row['t'] < restored_at], degraded_at),
              'after_restore': summarize([row for row in records if row['t'] >= restored_at], restored_at)}
    for connection in held_local + held_backup:
        connection.close()
    return result


def scenario_local_replica(fleet):
    """3. 本机从库:停容器;暂停回放 + 持续写入;断开复制 + 持续写入。"""
    leader, replicas = roles()
    local = replicas[0]
    results = []
    results.append(recovery_case(
        fleet, local, lambda sampler: on_machine(local, 'stop', 'pt-db', timeout_seconds=120) and None,
        lambda: on_machine(local, 'start', 'pt-db'), lambda: wait_members(list(MACHINES)), 'stop_local_replica_container'))

    def lag_until(blocking):
        def degrade(sampler):
            if blocking:
                block_replication(local, leader, True)
            else:
                fleet.sql(local, 'select pg_wal_replay_pause()')
                pause_deadline = now() + 5
                pause_query = 'select pg_get_wal_replay_pause_state()'
                while (state := fleet.sql(local, pause_query)[0][0]) != 'paused' and now() < pause_deadline:
                    time.sleep(0.1)
                if state != 'paused':
                    raise RuntimeError(f'{local}: WAL replay pause did not take effect ({state})')
            crossed = None
            started = now()
            # 先写到超过阈值(每次 4 兆字节,总量有上限),之后每 0.5 秒写 1 兆字节保持主库位置前进,最多再等 40 秒
            while crossed is None and now() - started < 120:
                fill_wal(fleet, leader, 4)
                if replica_lag_bytes(fleet, leader, local) > LAG_THRESHOLD_BYTES:
                    crossed = round((now() - started) * 1000)
            while crossed is not None and now() - started < crossed / 1000 + 40:
                if first_after(sampler.records, started, lambda row: row['member'] not in (None, local)) is not None:
                    break
                fill_wal(fleet, leader, 1)
                time.sleep(0.5)
            return {'lag_crossed_threshold_ms': crossed, 'lag_bytes_last': replica_lag_bytes(fleet, leader, local)}
        return degrade

    def lag_restore(blocking):
        def restore():
            if blocking:
                block_replication(local, leader, False)
            else:
                fleet.sql(local, 'select pg_wal_replay_resume()')
            fleet.sql(leader, 'truncate drill_fill')
        return restore

    for blocking, name in ((False, 'pause_replay_and_write'), (True, 'block_replication_and_write')):
        if wait_caught_up(fleet, leader, local, timeout_seconds=60) is None:
            raise RuntimeError(f'{local}: replica did not catch up before {name}')
        # 集群未暂停时，管理程序会在下一轮自动恢复回放。
        if not blocking:
            patronictl(leader, 'pause', '--wait', 'supabase-main')
        try:
            results.append(recovery_case(fleet, local, lag_until(blocking), lag_restore(blocking),
                                         lambda: wait_members(list(MACHINES)), name))
        finally:
            if not blocking:
                patronictl(leader, 'resume', '--wait', 'supabase-main')
    return {'leader': leader, 'local': local, 'cases': results}


def cgroup_memory(machine):
    """入口容器的内存:当前值与峰值(字节)。"""
    values = on_machine(machine, 'exec', 'pt-ha', 'sh', '-c', 'cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.peak',
                        check=False).split()
    return [int(value) for value in values]


def held_cut_summary(held, origin):
    cut = [round((row.cut_at - origin) * 1000) for row in held if row.cut_at]
    return {'held': len(held), 'cut': len(cut), 'cut_ms_range': [min(cut), max(cut)] if cut else None}


def wait_address(member, address):
    """等所有入口读口都采用新地址。空地址表示已移除。"""
    started = now()
    while now() - started < 15:
        entries = [entry_state(machine) for machine in MACHINES]
        if all(rows and [row[4] for row in rows if row[:2] == ['pg_read', member]] == address for rows in entries):
            return
        time.sleep(0.3)
    raise TimeoutError(f'{member}: expected {address}, got {entries}')


def backends_of(member):
    """各入口里 member 的后端:后端名 -> 状态。"""
    return {machine: {row[0]: row[2] for row in entry_state(machine) if row[1] == member} for machine in MACHINES}


def scenario_members_change(fleet):
    """从库离开、回来以及登记新增、换地址、移除时持续读写,记录进程号与长连接。"""
    leader, replicas = roles()
    member = 'm4' if 'm4' != leader else replicas[0]
    watcher = next(machine for machine in MACHINES if machine not in (member, leader))
    results = {'member': member, 'held_on': watcher}

    def observe(phase, action, settle):
        held = hold(fleet, watcher, READ_PORT, 50) + hold(fleet, watcher, WRITE_PORT, 50, 'drill-held-write')
        load = {'read': samplers(fleet), 'write': samplers(fleet, WRITE_PORT, 'drill-write', write=True)}
        time.sleep(2)
        before, memory_before = entry_processes(), cgroup_memory(watcher)
        started = now()
        detail = action()
        time.sleep(settle)
        records = {kind: stop_all(threads) for kind, threads in load.items()}
        results[phase] = {**detail, 'entries': reload_report(before, entry_processes()),
                          'read': {machine: summarize([row for row in rows if row['t'] >= started], started)
                                   for machine, rows in records['read'].items()},
                          'write': {machine: summarize([row for row in rows if row['t'] >= started], started)
                                    for machine, rows in records['write'].items()},
                          'held_cut': {name: held_cut_summary([row for row in held if row.member == name], started)
                                       for name in MACHINES},
                          'entry_memory_before': memory_before, 'entry_memory_after': cgroup_memory(watcher)}
        for connection in held:
            connection.close()

    def lose():
        on_machine(member, 'stop', 'pt-db', timeout_seconds=120)
        started = now()
        while now() - started < 120:
            rows = patroni_members(watcher)
            if rows and not any(row['Member'] == member for row in rows):
                break
            time.sleep(1)
        wait_address(member, [])
        return {'unregistered_after_ms': round((now() - started) * 1000)}

    def come_back():
        on_machine(member, 'start', 'pt-db')
        wait_members(list(MACHINES))
        time.sleep(5)
        return {'backends_after_back': backends_of(member)}

    ghost = f'{PREFIX}-ghost'

    def change(address):
        put_ghost_member(ghost, address)
        wait_address(ghost, [f'{address}:{DB_PORT}'])
        return {}

    def remove():
        delete_ghost_member(ghost)
        wait_address(ghost, [])
        return {}

    observe('lost', lose, 10)
    observe('back', come_back, 5)
    observe('added', lambda: change(GHOST_ADDRESS), 5)
    observe('changed', lambda: change('10.231.0.51'), 5)
    observe('removed', remove, 2)
    wait_members(list(MACHINES))
    return results


def scenario_entry_without_local_db(fleet):
    """本机库不在时也能启动入口并接受新成员。"""
    _, replicas = roles()
    local = replicas[0]
    on_machine(local, 'kill', 'pt-db', timeout_seconds=60)
    still_registered = any(row['Member'] == local for row in patroni_members(next(m for m in MACHINES if m != local)))
    on_machine(local, 'restart', 'pt-ha', timeout_seconds=60)
    started, ready_ms = now(), None
    while now() - started < 60 and ready_ms is None:
        if entry_process(local)['pid']:
            ready_ms = round((now() - started) * 1000)
        time.sleep(0.5)
    time.sleep(3)
    restarted = {'entry_ready_ms': ready_ms, 'local_backends': backends_of(local)[local],
                 'ha_running': on_machine(local, 'inspect', 'pt-ha', '--format', '{{.State.Running}}').strip()}
    before = entry_processes()
    ghost = f'{PREFIX}-ghost'
    put_ghost_member(ghost, GHOST_ADDRESS)
    wait_address(ghost, [f'{GHOST_ADDRESS}:{DB_PORT}'])
    changes = reload_report(before, entry_processes())
    delete_ghost_member(ghost)
    on_machine(local, 'start', 'pt-db')
    wait_members(list(MACHINES))
    return {'local': local, 'registered_when_entry_restarted': still_registered, 'restarted': restarted, 'entries': changes}


def scenario_primary_container_down(fleet):
    """4. 主库整个容器停 60 秒:各组读口的失败;主库那组读口多少秒退到别的从库。"""
    leader, _ = roles()
    threads = samplers(fleet)
    time.sleep(3)
    stopped = now()
    on_machine(leader, 'stop', 'pt-db', timeout_seconds=120)
    time.sleep(max(0.0, 60 - (now() - stopped)))
    records = stop_all(threads)
    new_leader = next(row['Member'] for row in wait_members([name for name in MACHINES if name != leader])
                      if row['Role'] == 'Leader')
    on_machine(leader, 'start', 'pt-db')
    wait_members(list(MACHINES))
    own = records[leader]
    return {'leader': leader, 'new_leader': new_leader,
            'own': {**summarize(own, stopped),
                    'first_other_member_ms': first_after(own, stopped, lambda row: row['member'] not in (None, leader))},
            'others': {machine: summarize(rows, stopped) for machine, rows in records.items() if machine != leader}}


NON_READ_CLIENTS = ("select coalesce(array_agg(application_name), '{}') from pg_stat_activity where backend_type = 'client backend' "
                    "and pid <> pg_backend_pid() and application_name not like '%%-read' and application_name not like 'Patroni%%' "
                    "and application_name <> %s")


def replica_non_read_clients(fleet, replicas, seconds=10):
    """切换后 seconds 秒内,每 0.5 秒数一次各从库上没标「读」的客户连接;返回每台的最大数与见到的连接名。"""
    worst = {machine: {'max': 0, 'names': []} for machine in replicas}
    started = now()
    while now() - started < seconds:
        for machine in replicas:
            try:
                names = fleet.sql(machine, NON_READ_CLIENTS, (MONITOR,))[0][0]
            except Exception as failure:
                worst[machine]['error'] = error_text(failure)
                continue
            if len(names) > worst[machine]['max']:
                worst[machine] = {'max': len(names), 'names': sorted(set(names))}
        time.sleep(0.5)
    return worst


def traffic(fleet):
    return {'read': samplers(fleet), 'write_new': samplers(fleet, WRITE_PORT, 'drill-write', write=True),
            'write_pool': {machine: PoolWriter(fleet, machine) for machine in MACHINES}}


def start_pools(load):
    for thread in load['write_pool'].values():
        thread.start()


def stop_traffic(load):
    return {'read': stop_all(load['read']), 'write_new': stop_all(load['write_new']),
            'write_pool': {machine: thread.stop() for machine, thread in load['write_pool'].items()}}


def cycle_report(records, windows):
    """按每次切换的时间窗切分采样:每台机器的读失败数与失败时间窗;写入落到从库的次数与写失败。"""
    cycles = []
    for index, window in enumerate(windows):
        begin, end = window['t'], windows[index + 1]['t'] if index + 1 < len(windows) else float('inf')
        row = {key: value for key, value in window.items() if key != 't'}
        for kind in ('read', 'write_new', 'write_pool'):
            row[kind] = {}
            for machine, rows in records[kind].items():
                part = [record for record in rows if begin <= record['t'] < end]
                summary = summarize(part, begin)
                summary['landed_on_replica'] = sum(1 for record in part if record['in_recovery'])
                row[kind][machine] = {key: summary[key] for key in ('attempts', 'failures', 'failure_window_ms', 'landed_on_replica', 'errors')}
                if 'command_ms' in window and kind != 'read':
                    returned = begin + window['command_ms'] / 1000
                    row[kind][machine]['writable_ms'] = next(
                        (round((record['completed'] - returned) * 1000) for record in part
                         if record['t'] >= returned and record['member'] == window['new'] and not record['error']), None)
        cycles.append(row)
    return cycles


def scenario_switchovers(fleet, cycles=5):
    """5a. 计划切主期间，读口每 100 毫秒一读，写口持续新建连接加写池长连接。切换后 10 秒内统计各从库没标「读」的客户连接数。"""
    load = traffic(fleet)
    start_pools(load)
    time.sleep(3)
    windows = []
    for _ in range(cycles):
        leader, replicas = roles()
        candidate = replicas[len(windows) % len(replicas)]
        started = now()
        output = patronictl(candidate, 'switchover', '--leader', leader, '--candidate', candidate, '--force')
        returned_ms = round((now() - started) * 1000)
        clients = replica_non_read_clients(fleet, [name for name in MACHINES if name != candidate])
        windows.append({'t': started, 'old': leader, 'new': candidate, 'command_ms': returned_ms,
                        'command_ok': 'Successfully switched' in output, 'replica_non_read_clients': clients})
        wait_members(list(MACHINES))
        time.sleep(2)
    time.sleep(3)
    return {'cycles': cycle_report(stop_traffic(load), windows)}


def scenario_forced_failovers(fleet, cycles=1):
    """5b. 强制切换:主库那台机器突然从网络上消失(进程都还在),等新主产生,10 秒后接回。"""
    load = traffic(fleet)
    start_pools(load)
    time.sleep(3)
    windows = []
    for _ in range(cycles):
        leader, _ = roles()
        # 整机失联也可能触发 etcd 换主。投票组恢复多数后，原租约还能保留一整个有效期。
        election_timeout = 2 * yaml.safe_load(patronictl(leader, 'show-config'))['ttl'] + 30
        before = entry_processes()
        started = now()
        run('docker', 'network', 'disconnect', NETWORK, machine_name(leader))
        new_leader = elected_ms = dropped_ms = None
        watcher = next(name for name in MACHINES if name != leader)
        while now() - started < election_timeout and (new_leader is None or dropped_ms is None):
            rows = patroni_members(watcher)
            elapsed_ms = round((now() - started) * 1000)
            if rows and dropped_ms is None and all(row['Member'] != leader for row in rows):
                dropped_ms = elapsed_ms
            for row in rows:
                if new_leader is None and row['Member'] != leader and row['Role'] == 'Leader' and row['State'] == 'running':
                    new_leader, elected_ms = row['Member'], elapsed_ms
            time.sleep(0.5)
        clients = replica_non_read_clients(fleet, [name for name in MACHINES if name not in (leader, new_leader)])
        run('docker', 'network', 'connect', '--ip', MACHINES[leader], NETWORK, machine_name(leader))
        rejoined = now()
        wait_members(list(MACHINES))
        old_clients = replica_non_read_clients(fleet, [leader], seconds=5)
        windows.append({'t': started, 'old': leader, 'new': new_leader, 'elected_ms': elected_ms, 'unregistered_ms': dropped_ms,
                        'entries': reload_report(before, entry_processes()),
                        'old_rejoined_ms': round((now() - rejoined) * 1000),
                        'replica_non_read_clients': clients, 'old_primary_non_read_clients_after_rejoin': old_clients})
        time.sleep(3)
    time.sleep(3)
    return {'cycles': cycle_report(stop_traffic(load), windows)}


def scenario_voters_down(fleet):
    """主库续期等答复时正常关停最后一票，三票全停 60 秒。"""
    leader, _ = roles()
    # 保留主库正在使用的票，避免先断开它的监听连接，整轮都在重读成员表。
    selected = run('docker', 'exec', machine_name(leader), 'sh', '-c',
                   'docker logs pt-db 2>&1 | grep "Selected new etcd server" | tail -1')
    last = next(machine for machine in VOTERS if f'https://{MACHINES[machine]}:2379' in selected)
    threads = samplers(fleet)
    write = samplers(fleet, WRITE_PORT, 'drill-write', write=True)
    time.sleep(3)
    stopped = now()
    try:
        for machine in set(VOTERS) - {last}:
            on_machine(machine, 'stop', 'pt-etcd')
        # 主库读完本轮集群状态后才续期。最后一票失去多数，已收到续期但还没答复。
        pending = on_machine(leader, 'exec', 'pt-ha', 'timeout', '25', 'python3', '-c', """
import json, ssl, sys, time, urllib.request
context = ssl.create_default_context(cafile='/tls/ca.crt')
# 与入口跟随程序一致，允许节点证书省略签发者标识。
context.verify_flags &= ~ssl.VERIFY_X509_STRICT
context.load_cert_chain('/tls/node.crt', '/tls/node.key')
def read(address):
    with urllib.request.urlopen('https://' + address, context=context, timeout=2) as response:
        return response.read()
primary, voter = sys.argv[1:]
previous = json.loads(read(primary))['dcs_last_seen']
while json.loads(read(primary))['dcs_last_seen'] == previous:
    time.sleep(0.1)
while True:
    metrics = [line for line in read(voter).decode().splitlines() if 'grpc_method="LeaseKeepAlive"' in line]
    pending = sum(int(line.split()[-1]) for line in metrics if line.startswith('grpc_server_started_total')) - sum(
        int(line.split()[-1]) for line in metrics if line.startswith('grpc_server_handled_total'))
    if pending > 0:
        print(int(pending))
        break
    time.sleep(0.1)
""", f'{MACHINES[leader]}:8008/patroni', f'{MACHINES[last]}:2379/metrics')
        on_machine(last, 'stop', 'pt-etcd')
        all_down = now()
        time.sleep(60)
    finally:
        started = now()
        for machine in VOTERS:
            on_machine(machine, 'start', 'pt-etcd')
    time.sleep(15)
    read, written = stop_all(threads), stop_all(write)
    wait_members(list(MACHINES))
    return {'leader': leader, 'last_voter': last, 'pending': int(pending), 'down_seconds': round(started - all_down),
            'read': {machine: summarize([row for row in rows if row['t'] < started], stopped) for machine, rows in read.items()},
            'write': {machine: summarize([row for row in rows if row['t'] < started], stopped) for machine, rows in written.items()},
            'read_after_restart': {machine: summarize([row for row in rows if row['t'] >= started], started)
                                   for machine, rows in read.items()}}


def scenario_transaction_partition(fleet):
    """从库机器的写口到主库双向丢包，分别观察行锁和客户端。"""
    leader, replicas = roles()
    machine = replicas[0]
    results = []
    for seconds in (9, 60):
        restored = threading.Event()
        ids = [row[0] for row in fleet.sql(leader, "insert into drill_writes(machine) values ('idle'), ('busy') returning id")]
        unlocked = 'select id from drill_writes where id = any(%s) for update skip locked'

        def transact(connection, key, sleep_seconds):
            try:
                connection.cursor().execute("update drill_writes set machine = 'committed' where id = %s returning pg_sleep(%s)",
                                            (key, sleep_seconds))
                # 不发心跳，空闲连接只收入口主动关闭的通知。
                while not restored.is_set():
                    if select.select([connection], [], [], 0.1)[0]:
                        connection.poll()
                connection.commit()
                return 'committed', now()
            except psycopg2.OperationalError:
                return 'disconnected', now()

        released = {}
        with ExitStack() as clients, concurrent.futures.ThreadPoolExecutor(2) as pool:
            jobs = []
            try:
                for key, sleep_seconds in zip(ids, (0, 20)):
                    connection = fleet.connect(machine, WRITE_PORT, 'drill-transaction')
                    clients.callback(connection.close)
                    connection.autocommit = False
                    jobs.append(pool.submit(transact, connection, key, sleep_seconds))
                deadline = now() + 5
                while sorted(fleet.sql(leader, "select state, coalesce(wait_event, '') from pg_stat_activity "
                                       "where application_name = 'drill-transaction'")) != [('active', 'PgSleep'), ('idle in transaction', 'ClientRead')]:
                    if now() >= deadline:
                        raise RuntimeError('transactions not idle and sleeping')
                    time.sleep(0.05)
                assert not fleet.sql(leader, unlocked, (ids,))
                with ExitStack() as rules:
                    command = ['docker', 'exec', machine_name(machine), 'iptables', '-t', 'mangle']
                    for chain, direction in [('PREROUTING', '-s'), ('POSTROUTING', '-d')]:
                        rule = [chain, direction, MACHINES[leader], '-j', 'DROP']
                        run(*command, '-I', *rule)
                        rules.callback(run, *command, '-D', *rule)
                    started = now()
                    while now() - started < seconds:
                        for key, in fleet.sql(leader, unlocked, (ids,)):
                            released.setdefault(key, round((now() - started) * 1000))
                        time.sleep(0.1)
            finally:
                restored.set()
            outcomes = [job.result() for job in jobs]
        values = dict(fleet.sql(leader, 'select id, machine from drill_writes where id = any(%s)', (ids,)))
        results.append({'seconds': seconds, 'transactions': [
            {'state': state, 'client_ms': round((completed - started) * 1000), 'unlocked_ms': released.get(key), 'value': values[key]}
            for key, (state, completed) in zip(ids, outcomes)]})
    return {'leader': leader, 'entry': machine, 'cases': results}


def scenario_local_rebuild(fleet):
    """6b. 本机库重建(reinit)期间:本机读口退到别的成员否。"""
    _, replicas = roles()
    local = replicas[-1]
    sampler = Sampler(fleet, local, READ_PORT, 'drill-sampler-read')
    sampler.start()
    time.sleep(3)
    started = now()
    patronictl(local, 'reinit', 'supabase-main', local, '--force', '--wait', timeout_seconds=600)
    finished = now()
    time.sleep(10)
    records = sampler.stop()
    wait_members(list(MACHINES))
    during = [row for row in records if started <= row['t'] < finished]
    return {'local': local, 'rebuild_ms': round((finished - started) * 1000), 'during': summarize(during, started),
            'first_other_member_ms': first_after(records, started, lambda row: row['member'] not in (None, local)),
            'after': summarize([row for row in records if row['t'] >= finished], finished)}


def scenario_new_replica_while_paused(fleet, megabytes=100):
    """6c. 自动切换暂停时加一台空的、不投票的机器:部署后它原地等着,不自己拷;发起重拷后按限速从主库拷完并跟上。
    全程别的机器写口持续写入,主库不换、不重启。"""
    target = next(name for name in MACHINES if name not in VOTERS)
    leader, _ = roles()
    if leader == target:
        patronictl(target, 'switchover', '--leader', target, '--candidate', VOTERS[0], '--force')
        leader, _ = roles()
    previous = versions(target)[1]
    compose(target, 'down')
    run('docker', 'exec', machine_name(target), 'sh', '-c', 'cd /opt/supabase/docker/volumes/db && mv data "$(mktemp -d ./retired.XXXXXX)/data"')
    # 压不动的随机内容,拷贝时间才由限速决定
    fleet.sql(leader, "insert into drill_fill(pad) select (select string_agg(md5(random()::text || g || i), '') from generate_series(1, 32) i) "
                      "from generate_series(1, %s) g", (megabytes * 1024,))
    # 先清理造数表，避免拷贝期间自动清理产生的整页日志同时发往三台从库，混进主机流量。
    fleet.sql(leader, 'vacuum (freeze, analyze) drill_fill')
    patronictl(leader, 'pause', '--wait', 'supabase-main')
    started_before = str(fleet.sql(leader, 'select pg_postmaster_start_time()')[0][0])
    writers = samplers(fleet, WRITE_PORT, 'drill-write', write=True, machines=[name for name in MACHINES if name != target])
    publish(target, {'PT_MAX_CONNECTIONS': '2012'}).check_returncode()
    time.sleep(35)
    current, accepted, running = versions(target)
    assert previous != current == accepted == running, (previous, current, accepted, running)
    waiting = next((row['State'] for row in patroni_members(leader) if row['Member'] == target), None)
    # Patroni 的日志走标准错误,并进标准输出才读得到
    idle = 'running with empty data directory' in run('docker', 'exec', machine_name(target), 'sh', '-c', 'docker logs --tail 20 pt-db 2>&1')
    on_machine(target, 'exec', 'pt-db', 'test', '!', '-e', '/var/lib/postgresql/data/postmaster.pid')
    publish(target, {}).check_returncode()
    restored, accepted, running = versions(target)
    assert current != restored == accepted == running, (current, restored, accepted, running)
    sent = ('docker', 'exec', machine_name(leader), 'cat', '/sys/class/net/eth0/statistics/tx_bytes')
    sent_before, started = int(run(*sent)), now()
    answer = patronictl(leader, 'reinit', 'supabase-main', target, '--force')
    command, state = '', None
    while state != 'streaming' and now() - started < 600:
        time.sleep(1)
        if not command:
            command = on_machine(target, 'exec', 'pt-db', 'sh', '-c', 'cat /proc/[0-9]*/cmdline | tr "\\0" " " | grep -o "pg_basebackup .*"',
                                 check=False).strip()
            if command:      # 拷贝先等一次平缓的检查点(线上几分钟);演练里催它立刻做完
                fleet.sql(leader, 'checkpoint')
        state = next((row['State'] for row in patroni_members(leader) if row['Member'] == target), None)
    sent_bytes, elapsed_seconds = int(run(*sent)) - sent_before, now() - started
    time.sleep(10)
    records = stop_all(writers)
    entries = {name: {row[0]: row[2] for row in entry_state(name) if row[1] == target} for name in MACHINES}
    result = {'leader': leader, 'target': target, 'waiting_state': waiting, 'waits_for_the_copy_command': idle,
              'copy_requested': 'Success' in answer, 'copy_limited': '--max-rate=25M' in command, 'copy_compressed': '--compress=server-lz4' in command,
              'state': state, 'copied_ms': round(elapsed_seconds * 1000), 'entries': entries,
              'leader_sent_bytes_per_second_avg': round(sent_bytes / elapsed_seconds),
              'leader_after': running_leaders(leader), 'primary_restarted': str(fleet.sql(leader, 'select pg_postmaster_start_time()')[0][0]) != started_before,
              'writes': {name: summarize(rows, started) for name, rows in records.items()}}
    patronictl(leader, 'resume', '--wait', 'supabase-main')
    fleet.sql(leader, 'truncate drill_fill')
    wait_members(list(MACHINES))
    return result


def scenario_connection_limits(fleet, per_entry=400):
    """7. 三台从库同时落后,四台入口的读口都退到主库:主库上的读连接不超过 4 x 270;超出的连接在入口排队约 3 秒后被关。"""
    leader, replicas = roles()
    for machine in replicas:
        block_replication(machine, leader, True)
    started = now()
    while now() - started < 120:
        fill_wal(fleet, leader, 1)
        if all(replica_lag_bytes(fleet, leader, machine) > LAG_THRESHOLD_BYTES for machine in replicas):
            break
    only_primary_ms = None
    while now() - started < 120:
        fill_wal(fleet, leader, 1)
        states = {machine: {row[1] for row in entry_state(machine) if row[0] == 'pg_read' and row[2] == 'UP'} for machine in MACHINES}
        if all(members == {leader} for members in states.values()):
            only_primary_ms = round((now() - started) * 1000)
            break
        time.sleep(0.5)
    outcomes = {machine: [] for machine in MACHINES}
    opened = []
    lock = threading.Lock()

    def attempt(machine):
        begun = now()
        try:
            connection = fleet.connect(machine, READ_PORT, 'drill-limit-read', timeout_seconds=15)
            member, _ = fleet.landing(connection)
            with lock:
                opened.append(connection)
            return machine, {'ok': True, 'member': member, 'ms': round((now() - begun) * 1000)}
        except Exception as failure:
            return machine, {'ok': False, 'ms': round((now() - begun) * 1000), 'error': error_text(failure)}

    with concurrent.futures.ThreadPoolExecutor(len(MACHINES) * per_entry) as pool:
        for machine, outcome in pool.map(attempt, [machine for machine in MACHINES for _ in range(per_entry)]):
            outcomes[machine].append(outcome)
    on_primary = fleet.sql(leader, "select count(*) from pg_stat_activity where application_name = 'drill-limit-read'")[0][0]
    total_on_primary = fleet.sql(leader, "select count(*) from pg_stat_activity where backend_type = 'client backend'")[0][0]
    for connection in opened:
        connection.close()
    for machine in replicas:
        block_replication(machine, leader, False)
    fleet.sql(leader, 'truncate drill_fill')
    wait_members(list(MACHINES))
    report = {}
    for machine, rows in outcomes.items():
        refused = sorted(row['ms'] for row in rows if not row['ok'])
        report[machine] = {'opened': sum(1 for row in rows if row['ok']),
                           'landed': sorted({row['member'] for row in rows if row['ok']}),
                           'refused': len(refused), 'refused_ms_range': [refused[0], refused[-1]] if refused else None,
                           'refused_errors': sorted({row['error'] for row in rows if not row['ok']})[:2]}
    return {'leader': leader, 'only_primary_after_ms': only_primary_ms, 'per_entry_attempts': per_entry,
            'read_sessions_on_primary': on_primary, 'client_sessions_on_primary': total_on_primary, 'entries': report}


def scenario_probe_logging(fleet):
    """8. 线上同款日志设置下(本仓 patroni.yml 的值)，统计观察期间四台入口的探活在每份库的日志里产生多少行。
    库日志走容器标准错误;按行首的来源地址分:入口探活来自机器地址(别的机器的入口)、本机入口容器在固定网络上的地址,
    或本机网桥网关(经端口转发程序的连接)。"""
    names = ('log_min_messages', 'log_connections', 'log_disconnections', 'logging_collector', 'log_destination')
    settings = {machine: dict(fleet.sql(machine, 'select name, setting from pg_settings where name = any(%s)', (list(names),)))
                for machine in MACHINES}
    since = {machine: on_machine(machine, 'exec', 'pt-db', 'date', '-u', '+%Y-%m-%dT%H:%M:%SZ').strip() for machine in MACHINES}
    time.sleep(20)
    entry_sources = set(MACHINES.values())
    lines = {}
    for machine in MACHINES:
        gateway = on_machine(machine, 'network', 'inspect', 'patroni-fixed', '--format', '{{(index .IPAM.Config 0).Gateway}}').strip()
        local_entry = on_machine(machine, 'inspect', 'pt-ha', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}').strip()
        # 容器重启过之后,这里的 dockerd 读日志(--since / 大 --tail)会漏掉重启后的行,所以直接读容器的日志文件
        path = on_machine(machine, 'inspect', 'pt-db', '--format', '{{.LogPath}}').strip()
        entries, broken = [], 0
        for line in run('docker', 'exec', machine_name(machine), 'tail', '-n', '20000', path).splitlines():
            try:
                entries.append(json.loads(line))
            except ValueError:
                broken += 1
        window = [entry['log'].rstrip('\n') for entry in entries if entry['time'][:19] >= since[machine][:19]]
        postgres = [line for line in window if ' UTC [' in line]
        from_entries = [line for line in postgres if line.split(' ', 1)[0] in entry_sources | {gateway, local_entry}]
        lines[machine] = {'container_log_lines': len(window), 'unreadable_log_records': broken, 'postgres_lines': len(postgres),
                          'postgres_lines_from_entries': len(from_entries), 'samples_from_entries': from_entries[:3],
                          'other_postgres_samples': sorted({line.split('] ', 1)[-1] for line in postgres if line not in from_entries})[:3]}
    return {'settings': settings, 'lines': lines}


# ---------------- 旧版升新版 ----------------

REGISTRATION_TTL_SECONDS = 30
SETTLE_SECONDS = 40      # 每步之后再看 40 秒:旧版入口重载后,旧工作进程 30 秒后掐断旧连接
WRONG_SUBNET = '10.254.241.0/28'
PROGRESS = Path('/drill/upgrade-progress.json')      # 每步写一次,场景中途失败时已量到的数字不丢


def wall_to_monotonic(wall):
    return wall - time.time() + now()


CONTAINER_ACTIONS = ('create', 'start', 'kill', 'die', 'stop', 'destroy', 'rename')


class EventStream(threading.Thread):
    """一台机器上容器生命周期事件的实时流(docker 只在内存里留最近几百条事件,演练的 exec 采样会把它们挤掉,所以边发生边记)。"""

    def __init__(self, machine):
        super().__init__(daemon=True)
        self.machine = machine
        self.rows = []
        filters = [argument for action in CONTAINER_ACTIONS for argument in ('--filter', f'event={action}')]
        self.process = subprocess.Popen(['docker', 'exec', machine_name(machine), 'docker', 'events', '--filter', 'type=container',
                                         *filters, '--format', '{{json .}}'], stdout=subprocess.PIPE, text=True)

    def run(self):
        for line in self.process.stdout:
            event = json.loads(line)
            attributes = event.get('Actor', {}).get('Attributes', {})
            name = attributes.get('name', '')
            if any(name.endswith(suffix) for suffix in ('pt-db', 'pt-ha', 'pt-etcd', 'pt-tls-init')):
                self.rows.append({'t': wall_to_monotonic(event['timeNano'] / 1e9), 'name': name, 'id': event['Actor']['ID'][:12],
                                  'action': event['Action'].split(':')[0], 'signal': attributes.get('signal'),
                                  'exit_code': attributes.get('exitCode')})

    def between(self, begin, end):
        return sorted((row for row in list(self.rows) if begin <= row['t'] < end), key=lambda row: row['t'])

    def stop(self):
        self.process.kill()
        self.join(10)


def container_state(machine, name):
    output = on_machine(machine, 'inspect', name, '--format', '{{.Id}} {{.State.Status}} {{or (index .Config "StopTimeout") "default-10"}}', check=False).split()
    return {'id': output[0][:12], 'status': output[1], 'stop_timeout': output[2]} if output else None


def member_records():
    """etcd 里的成员登记:成员名 -> (状态, 角色)。依次借一台投票机上的 etcd 容器执行(正在升级的那台可能不在)。"""
    output = []
    for voter in VOTERS:
        result = subprocess.run(['docker', 'exec', machine_name(voter), 'docker', 'exec', 'pt-etcd', 'etcdctl',
                                 f'--endpoints={",".join(f"https://{MACHINES[name]}:2379" for name in VOTERS)}', '--cacert=/tls/ca.crt',
                                 '--cert=/tls/node.crt', '--key=/tls/node.key', 'get', '--prefix', '/one/supabase-main/members/'],
                                capture_output=True, text=True, timeout=20)
        if result.returncode == 0:
            output = result.stdout.splitlines()
            break
    else:
        raise RuntimeError('no voter answered')
    members = {}
    for key, value in zip(output[0::2], output[1::2]):
        try:
            record = json.loads(value)
        except ValueError:
            continue
        members[key.rsplit('/', 1)[1]] = (record.get('state'), record.get('role'))
    return members


class Poller(threading.Thread):
    """每 interval 秒调一次 probe,记下 (时刻, 结果)。"""

    def __init__(self, probe, interval_seconds):
        super().__init__(daemon=True)
        self.probe, self.interval_seconds = probe, interval_seconds
        self.records = []
        self.halt = threading.Event()

    def run(self):
        while not self.halt.is_set():
            started = now()
            try:
                value = self.probe()
            except Exception as failure:
                value = {'error': error_text(failure)}
            self.records.append((started, value))
            self.halt.wait(max(0.0, self.interval_seconds - (now() - started)))

    def stop(self):
        self.halt.set()
        self.join(30)
        return self.records


def reloads_between(records, begin, end):
    """入口工作进程号在 [begin, end) 内换了几次(入口容器重建造成的空档不算重载)、各次的时刻。"""
    changes, previous = [], None
    for at, pid in records:
        if pid is None or isinstance(pid, dict):
            continue
        if previous is not None and pid != previous and begin <= at < end:
            changes.append(round((at - begin) * 1000))
        previous = pid
    return changes


def apply_cluster_config(changes):
    run('docker', 'exec', '-i', machine_name('m1'), 'docker', 'exec', '-i', '-u', 'postgres', 'pt-db', 'patronictl', '-c',
        '/etc/patroni/patroni.yml', 'edit-config', '--apply', '-', '--force', input_bytes=json.dumps(changes).encode())


def apply_hardened_hba(fleet, rows):
    """保留本地、复制、回环规则，放行每台库机器、演练客户端和本机网段。"""
    rules = [row for row in rows if row.split()[0] == 'local' or row.split()[1] == 'replication' or row.split()[3] in ('127.0.0.1/32', '::1/128')]
    rules.extend(f'host all all {address}/32 scram-sha-256' for address in [*MACHINES.values(), RUNNER_ADDRESS])
    rules.append('host all all samenet scram-sha-256')
    apply_cluster_config({'postgresql': {'pg_hba': rules}})
    started = now()
    while now() - started < 120:
        try:
            if all(fleet.sql(machine, "select count(*) from pg_hba_file_rules where address = 'samenet'")[0][0] == 1 and
                   fleet.sql(machine, "select count(*) from pg_hba_file_rules where address = '0.0.0.0' and database <> '{replication}'")[0][0] == 0 for machine in MACHINES):
                return rules
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError('hardened pg_hba not applied')


def client_address(fleet, machine, port):
    """经某台机器的某个口连进去,库看到的来源地址与落在哪个成员。"""
    connection = fleet.connect(machine, port, 'drill-source')
    try:
        cursor = connection.cursor()
        cursor.execute('select inet_client_addr()::text')
        address = cursor.fetchone()[0]
        member, _ = fleet.landing(connection)
        return {'member': member, 'source': address.split('/')[0]}
    finally:
        connection.close()


def entry_container_address(machine):
    return on_machine(machine, 'inspect', 'pt-ha', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}').strip()


def caught_up(fleet, leader, member):
    """先取主库当前位置,再看从库已回放到哪:回放位置不小于它,就算追平。"""
    target = fleet.sql(leader, 'select pg_current_wal_lsn()::text')[0][0]
    return fleet.sql(member, 'select pg_last_wal_replay_lsn() >= %s::pg_lsn', (target,))[0][0]


def wait_caught_up(fleet, leader, member, timeout_seconds=600):
    started = now()
    while now() - started < timeout_seconds:
        try:
            if caught_up(fleet, leader, member):
                return now()
        except Exception:
            pass
        time.sleep(0.2)
    return None


def upgrade_step(fleet, machine, environments, monitors):
    """按平台标准部署升级一台:换检出与 .env、构建(此处为换镜像名)、部署钩子、compose up。量库容器重建与重新登记、复制追平。"""
    leader = next(name for name, (_, role) in member_records().items() if role in ('master', 'primary'))
    install_service(machine, 'test')
    use_images(machine, 'test')
    old_database = container_state(machine, 'pt-db')['id']
    begin = now()
    deployment = deploy(machine, environments[machine])
    deployment.check_returncode()
    up_done = now()
    members = wait_members(list(MACHINES))
    caught = wait_caught_up(fleet, next(row['Member'] for row in members if row['Role'] == 'Leader'), machine) if machine != leader else None
    time.sleep(SETTLE_SECONDS)
    end = now()
    events = monitors['events'][machine].between(begin - 1, now())
    database = [row for row in events if row['name'].endswith('pt-db')]
    old_kill = next((row for row in database if row['action'] == 'kill' and row['id'] == old_database), None)
    old_die = next((row for row in database if row['action'] == 'die' and row['id'] == old_database), None)
    new_create = next((row for row in database if row['action'] == 'create' and row['id'] != old_database), None)
    new_start = next((row for row in database if row['action'] == 'start' and row['id'] != old_database), None)
    stopped_at = old_die['t'] if old_die else None
    # 登记:从旧库停下起,etcd 里这台的成员登记什么时候消失、什么时候以 running 重新出现
    member_rows = [(at, value.get(machine) if isinstance(value, dict) and 'error' not in value else 'unknown')
                   for at, value in monitors['members'].records if at >= begin]
    gone = next((at for at, value in member_rows if value is None), None)
    registered = next((at for at, value in member_rows if new_start and at >= new_start['t'] and value not in (None, 'unknown')
                       and value[0] in ('running', 'streaming')), None)
    report = {'machine': machine, 'leader_at_step': machine == leader, 'old_database_id': old_database, 'hook_and_up_ms': round((up_done - begin) * 1000),
              'compose_output_tail': deployment.stderr[-300:],
              'events': [{key: row[key] for key in ('name', 'id', 'action', 'signal', 'exit_code')} | {'ms': round((row['t'] - begin) * 1000)}
                         for row in events],
              'old_database_stop_signal_to_exit_ms': round((old_die['t'] - old_kill['t']) * 1000) if old_kill and old_die else None,
              'old_database_exit_code': old_die and old_die['exit_code'],
              'old_stopped_before_new_created': bool(old_die and new_create and old_die['t'] <= new_create['t']),
              'stopped_to_new_started_ms': round((new_start['t'] - stopped_at) * 1000) if new_start and stopped_at else None,
              'member_unregistered_after_stop_ms': round((gone - stopped_at) * 1000) if gone and stopped_at else None,
              'stopped_to_registered_ms': round((registered - stopped_at) * 1000) if registered and stopped_at else None,
              'stopped_to_caught_up_ms': round((caught - stopped_at) * 1000) if caught and stopped_at else None,
              'database_container': container_state(machine, 'pt-db')}
    report['registered_within_ttl'] = (report['stopped_to_registered_ms'] is not None
                                       and report['stopped_to_registered_ms'] < REGISTRATION_TTL_SECONDS * 1000
                                       and report['member_unregistered_after_stop_ms'] is None)
    return report, begin, end


def window_report(load, monitors, begin, end, upgraded, skip=()):
    """[begin, end) 内:每台写口新连接、写池长连接的失败与时间窗;已升级机器的读口;其它机器入口的重载。"""
    def part(rows):
        return summarize([row for row in rows if begin <= row['t'] < end], begin)
    return {'write_new': {machine: part(thread.records) for machine, thread in load['write_new'].items()},
            'write_pool': {machine: part(thread.records) for machine, thread in load['write_pool'].items()},
            'read_upgraded': {machine: part(thread.records) for machine, thread in load['read'].items() if machine in upgraded},
            'entry_reloads_ms': {machine: reloads_between(monitors['pids'][machine].records, begin, end)
                                 for machine in MACHINES if machine not in skip}}


def bypass_case(fleet, machine, environments, extra, description, events):
    """不跑部署钩子、把错误的地址/子网写进 .env 直接 compose up:旧库容器会不会先被停掉。之后按正确步骤恢复。"""
    before = container_state(machine, 'pt-db')
    platform_step(machine, platform.render_env_file_block({**environments[machine], **extra})).check_returncode()
    begin = now()
    result = subprocess.run(['docker', 'exec', machine_name(machine), 'docker', 'compose', '--env-file', f'{INSTALL}/.env', '-f',
                             COMPOSE_FILE, '-p', 'patroni', 'up', '-d', '--no-build', '--remove-orphans'],
                            capture_output=True, text=True, timeout=600)
    after = {name: container_state(machine, name) for name in ('pt-db', 'pt-ha', 'pt-etcd')}
    renamed = [line for line in on_machine(machine, 'ps', '-a', '--format', '{{.Names}} {{.Status}}').splitlines() if 'pt-db' in line]
    network = on_machine(machine, 'network', 'inspect', 'patroni-fixed', '--format', '{{json .IPAM.Config}}', check=False).strip()
    events = events.between(begin - 1, now())
    report = {'case': description, 'compose_exit': result.returncode, 'compose_error': (result.stderr or '').strip().splitlines()[-3:],
              'database_before': before, 'containers_after': after, 'database_containers_after': renamed, 'network_after': network,
              'events': [{key: row[key] for key in ('name', 'action', 'signal', 'exit_code')} | {'ms': round((row['t'] - begin) * 1000)}
                         for row in events]}
    # 恢复:网络若被改成了错误的子网,先停掉这台的容器、按精确名删掉这张网,再按正确步骤部署
    if network and SUBNET_FIXED not in network:
        compose(machine, 'down', check=False)
        on_machine(machine, 'network', 'rm', 'patroni-fixed', check=False)
    recovered_from = now()
    deploy(machine, environments[machine]).check_returncode()
    wait_members(list(MACHINES))
    report['recovered_ms'] = round((now() - recovered_from) * 1000)
    return report


def scenario_upgrade(fleet):
    """旧版升新版(进度稿 §4 第 1 步):四台先跑旧版,按「三台从库逐台 → 计划切主到已升级的从库 → 原主库那台」升级。
    全程每台写口(新连接每 100 毫秒、写池长连接)与已升级机器的读口持续采样;etcd 成员登记、各入口工作进程号每 0.5 秒采样。"""
    state = load_state()
    environments = state['environments']
    leader, replicas = roles()
    bootstrap = yaml.safe_load((SOURCES['test'] / 'patroni.yml').read_text())['bootstrap']
    result = {'order': [*replicas, leader], 'hba': apply_hardened_hba(fleet, bootstrap['pg_hba'])}
    result['old_local_entry_source'] = client_address(fleet, leader, WRITE_PORT)
    result['old_local_entry_gateway'] = on_machine(leader, 'network', 'inspect', 'patroni-fixed', '--format',
                                                   '{{(index .IPAM.Config 0).Gateway}}').strip()
    # 部署钩子拦截:子网配成与本机固定网络不同,钩子报错退出、旧库容器原样在跑
    first = next(machine for machine in replicas if machine in VOTERS)
    before = container_state(first, 'pt-db')
    wrong = {**environments[first], 'PT_NETWORK_SUBNET': WRONG_SUBNET}
    install_service(first, 'test')
    refused = deploy(first, wrong)
    result['hook_refusal'] = {'exit': refused.returncode, 'error': refused.stderr.strip().splitlines()[-1:], 'database_before': before,
                              'database_after': container_state(first, 'pt-db')}

    # 旧库和投票服务都需要重建，坏证书必须在触碰本机容器和共用卷之前被拒。
    use_images(first, 'test')
    inspect = ('inspect', '--format', '{{.Id}} {{.State.StartedAt}}', 'pt-db', 'pt-ha', 'pt-etcd', 'pt-tls-init')
    certificates = ('exec', 'pt-ha', 'sh', '-c', 'sha256sum /tls/*')
    before, digests = on_machine(first, *inspect), on_machine(first, *certificates)
    started = fleet.sql(first, 'select pg_postmaster_start_time()')
    failed = deploy(first, {**environments[first], 'TLS_CA_B64': 'YmFk', 'ETCD_INITIAL_CLUSTER_STATE': 'existing'})
    assert failed.returncode and 'candidate cannot read registration' in failed.stderr, failed.stderr
    assert on_machine(first, *inspect) == before, before
    assert on_machine(first, *certificates) == digests
    assert fleet.sql(first, 'select pg_postmaster_start_time()') == started

    load = traffic(fleet)
    start_pools(load)
    monitors = {'members': Poller(member_records, 0.5), 'pids': {machine: Poller(lambda machine=machine: worker_pid(machine), 0.5)
                                                                  for machine in MACHINES},
                'events': {machine: EventStream(machine) for machine in MACHINES}}
    for stream in monitors['events'].values():
        stream.start()
    monitors['members'].start()
    for poller in monitors['pids'].values():
        poller.start()
    time.sleep(3)
    steps, upgraded = [], set()
    for machine in replicas:
        report, begin, end = upgrade_step(fleet, machine, environments, monitors)
        steps.append({**report, **window_report(load, monitors, begin, end, set(upgraded), skip=(machine,))})
        upgraded.add(machine)
        PROGRESS.write_text(json.dumps({**result, 'steps': steps}, ensure_ascii=False))
    # 计划切主到第一台已升级的从库
    candidate = replicas[0]
    begin = now()
    output = patronictl(candidate, 'switchover', '--leader', leader, '--candidate', candidate, '--force')
    wait_members(list(MACHINES))
    time.sleep(SETTLE_SECONDS)
    steps.append({'machine': 'switchover', 'old': leader, 'new': candidate, 'command_ok': 'Successfully switched' in output,
                  **window_report(load, monitors, begin, now(), upgraded)})
    report, begin, end = upgrade_step(fleet, leader, environments, monitors)
    steps.append({**report, **window_report(load, monitors, begin, end, set(upgraded), skip=(leader,))})
    upgraded.add(leader)
    settings = {key: bootstrap['dcs'][key] for key in ('member_slots_ttl', 'ttl', 'maximum_lag_on_failover', 'synchronous_mode')}
    apply_cluster_config(settings)
    current = yaml.safe_load(patronictl(candidate, 'show-config'))
    result['settings'] = {key: current[key] for key in settings}
    assert result['settings'] == settings, (result['settings'], settings)
    PROGRESS.write_text(json.dumps({**result, 'steps': steps}, ensure_ascii=False))
    records = stop_traffic(load)
    monitors['members'].stop()
    for poller in monitors['pids'].values():
        poller.stop()
    result['steps'] = steps
    result['new_local_entry'] = {machine: {**client_address(fleet, machine, READ_PORT), 'entry_container': entry_container_address(machine)}
                                 for machine in MACHINES}
    result['new_primary_entry'] = client_address(fleet, candidate, WRITE_PORT)
    result['writes_total'] = {machine: summarize(rows, rows[0]['t'] if rows else 0) for machine, rows in records['write_new'].items()}

    # 绕过部署钩子:错误地址 / 错误子网直接 compose up(在一台不是主库、最好不带投票成员的机器上)
    new_leader, new_replicas = roles()
    target = 'm4' if 'm4' in new_replicas else new_replicas[-1]
    result['bypass'] = [
        bypass_case(fleet, target, environments, {'PT_NETWORK_SUBNET': SUBNET_FIXED, 'PT_DB_ADDRESS': '10.254.241.14'},
                    'address_outside_subnet', monitors['events'][target]),
        bypass_case(fleet, target, environments, {'PT_NETWORK_SUBNET': WRONG_SUBNET, 'PT_DB_ADDRESS': '10.254.241.14'},
                    'subnet_changed', monitors['events'][target]),
    ]
    PROGRESS.write_text(json.dumps(result, ensure_ascii=False))
    # 主库那台停库容器(按编排文件的停止等待时间):先写入约 256 兆字节让关库要写的脏页多一些
    fill_wal(fleet, new_leader, 256)
    begin = now()
    on_machine(new_leader, 'stop', 'pt-db', timeout_seconds=900)
    time.sleep(1)
    events = [row for row in monitors['events'][new_leader].between(begin - 1, now()) if row['name'] == 'pt-db']
    kill = next((row for row in events if row['action'] == 'kill'), None)
    die = next((row for row in events if row['action'] == 'die'), None)
    result['primary_container_stop'] = {'leader': new_leader, 'stop_timeout': container_state(new_leader, 'pt-db')['stop_timeout'],
                                        'signal_to_exit_ms': round((die['t'] - kill['t']) * 1000) if kill and die else None,
                                        'exit_code': die and die['exit_code'], 'signals': [row['signal'] for row in events if row['action'] == 'kill']}
    on_machine(new_leader, 'start', 'pt-db')
    fleet.sql(roles()[0], 'truncate drill_fill')
    wait_members(list(MACHINES))
    for stream in monitors['events'].values():
        stream.stop()
    return result

SCENARIOS = {
    'nofailover': scenario_nofailover,
    'live_release': scenario_live_release,
    'failed_release': scenario_failed_release,
    'rejected_key': scenario_rejected_key,
    'clock_jump': scenario_clock_jump,
    'paused_stop': scenario_paused_stop,
    'isolated_primary': scenario_isolated_primary,
    'lagging_release': scenario_lagging_release,
    'rejected_restart': scenario_rejected_restart,
    'primary_process_dead': scenario_primary_process_dead,
    'local_replica': scenario_local_replica,
    'members_change': scenario_members_change,
    'entry_without_local_db': scenario_entry_without_local_db,
    'primary_container_down': scenario_primary_container_down,
    'switchovers': scenario_switchovers,
    'forced_failovers': scenario_forced_failovers,
    'voters_down': scenario_voters_down,
    'transaction_partition': scenario_transaction_partition,
    'local_rebuild': scenario_local_rebuild,
    'new_replica_while_paused': scenario_new_replica_while_paused,
    'connection_limits': scenario_connection_limits,
    'probe_logging': scenario_probe_logging,
    'upgrade': scenario_upgrade,
}


def main():
    command = sys.argv[1]
    if command == 'up':
        print(json.dumps(up(*sys.argv[2:3])))
    elif command == 'down':
        down()
    elif command == 'members':
        print(json.dumps(patroni_members(sys.argv[2] if len(sys.argv) > 2 else 'm1')))
    else:
        fleet = Fleet()
        prepare(fleet)
        results = {}
        for name in sys.argv[1:]:
            fleet.samples = {READ_PORT: [], WRITE_PORT: []}
            started = now()
            result = SCENARIOS[name](fleet)
            result['elapsed_ms'] = round((now() - started) * 1000)
            result['samples'] = {label: summarize([row for group in fleet.samples[port] for row in group], started)
                                 for label, port in [('read', READ_PORT), ('write', WRITE_PORT)]}
            results[name] = result
        print(json.dumps(results, ensure_ascii=False))


if __name__ == '__main__':
    main()
