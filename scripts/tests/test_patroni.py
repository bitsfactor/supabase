"""Patroni 离线安全契约；运行：python3 -m unittest discover -s scripts/tests。"""
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'


# 平台(one)写环境文件与跑部署钩子的实现;本仓是 one 的子模块,钩子的测试走平台的真实路径
PLATFORM_DEPLOY = Path(os.environ.get('ONE_PLATFORM_DEPLOY', ROOT.parents[1] / 'src/one/__init__.py'))


def load_platform():
    with patch.object(sys, 'path', [str(PLATFORM_DEPLOY.parent.parent), *sys.path]):
        from one.business import deployment_script_business
        from one.common.deployment_env_file import render_env_file
        from one.model.deployment_manifest_info import parse_deploy_yaml
        return deployment_script_business, parse_deploy_yaml, render_env_file


def load_module(name, path):
    specification = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def entry_configuration(members, lag='16777216', check_ports=None):
    """入口模板渲染结果的形状(写口、读口、读口检查三段成员)。members: 成员名 -> 地址:库端口。"""
    check_ports = check_ports or {}
    primary = ''.join(f'    server {name} {address} check port {check_ports.get(name, "8008")}\n' for name, address in members.items())
    read = ''.join(f'    server {name} {address} track read_check_{name}/{name}\n' for name, address in members.items())
    checks = ''.join(f'backend read_check_{name}\n    tcp-check connect port {address.split(":")[1]} linger\n'
                     f'    tcp-check send "GET /read-only?lag={lag} HTTP/1.0\\r\\n\\r\\n"\n'
                     f'    server {name} {address} check port {check_ports.get(name, "8008")} inter 1s\n'
                     for name, address in members.items())
    return (f'global\n    maxconn 4800\nlisten pg_primary\n    bind *:5000\n# BEGIN-SERVERS\n{primary}# END-SERVERS\n'
            f'listen pg_read\n    bind *:5001\n# BEGIN-SERVERS\n{read}# END-SERVERS\n# BEGIN-SERVERS\n{checks}# END-SERVERS\n')


# HAProxy 管理套接字与 1 号进程的替身:答 show info(工作进程号)与 show servers state(给定内容);
# 收到重载信号后工作进程号加一(前 failed_reloads 次不换,模拟新配置起不来);socket_after_reload 时重载后才开套接字。
FAKE_HAPROXY = r'''
import os, signal, socket, sys, threading
path, state_path, failed, late = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == '1'
pid, signals = [100], [0]
ready = threading.Event()
def serve():
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen(8)
    while True:
        connection, _ = listener.accept()
        command = connection.recv(1024).decode().strip()
        if command == 'show info':
            connection.sendall(f'Name: HAProxy\nPid: {pid[0]}\n'.encode())
        elif command == 'show servers state':
            connection.sendall(open(state_path).read().encode())
        connection.close()
def on_reload(*_):
    signals[0] += 1
    if signals[0] > failed:
        pid[0] += 1
        if late and not ready.is_set():
            ready.set()
            threading.Thread(target=serve, daemon=True).start()
signal.signal(signal.SIGUSR2, on_reload)
if not late:
    ready.set()
    threading.Thread(target=serve, daemon=True).start()
open(path + '.started', 'w').close()
while True:
    signal.pause()
'''


class EntryFixture:
    """一台入口的文件(目标配置、状态文件、副本)与替身进程;run() 从命令行调用入口脚本。"""

    def __init__(self, running, server_state, failed_reloads=0, socket_after_reload=False):
        self.directory = Path(tempfile.mkdtemp(prefix='ha', dir='/tmp'))
        self.destination, self.state, self.running = (self.directory / name for name in ('haproxy.cfg', 'state', 'running.cfg'))
        self.socket = self.directory / 's.sock'
        (self.directory / 'servers').write_text(server_state)
        if running is not None:
            self.running.write_text(running)
            self.destination.write_text(running)
            self.state.write_text('previous state\n')
        self.arguments = (str(self.socket), str(self.directory / 'servers'), str(failed_reloads), '1' if socket_after_reload else '0')

    def __enter__(self):
        self.process = subprocess.Popen([sys.executable, '-c', FAKE_HAPROXY, *self.arguments])
        started = Path(str(self.socket) + '.started')
        while not started.exists():
            self.assertAlive()
        self.initial_files = self.files()
        return self

    def __exit__(self, *_):
        self.process.kill()
        self.process.wait()
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    def assertAlive(self):
        if self.process.poll() is not None:
            raise RuntimeError('fake haproxy exited')

    def files(self):
        """入口脚本自己写的文件(目标配置由 confd 写,不在内)。"""
        return {path.name: path.read_text() for path in (self.state, self.running) if path.exists()}

    def run(self, configuration, reload=True):
        self.destination.write_text(configuration)
        return subprocess.run([sys.executable, str(PATRONI / 'ha-startup-state.py'), str(self.destination),
                               *(['--reload'] if reload else []), '--state', str(self.state), '--running', str(self.running),
                               '--socket', str(self.socket), '--master-pid', str(self.process.pid), '--reload-timeout-ms', '300'],
                              capture_output=True, text=True, timeout=10)

    def pid(self):
        if not self.socket.exists():
            return None
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(self.socket))
            connection.sendall(b'show info\n')
            return connection.recv(1024).decode().split('Pid: ')[1].split()[0]

    def state_rows(self):
        return [line.split() for line in self.state.read_text().splitlines()[2:]]


class PatroniTests(unittest.TestCase):
    def test_authentication_passwords_use_one_ascii_allowlist(self):
        renderer = load_module('patroni_password_allowlist', PATRONI / 'render.py')
        for field in ('PT_REST_PASSWORD', 'PT_SUPERUSER_PASSWORD', 'PT_REPL_PASSWORD'):
            for value in ['a'*15, 'unicode-中文-valid-length', 'unicode-é-valid-length', 'valid-length:colon', 'valid-length\\slash']:
                with self.subTest(field=field), self.assertRaises(ValueError):
                    renderer.render_configuration('bootstrap:\n  dcs: {}\n', {field:value})
            for value in ['A'*16, 'a'*32, 'Valid_Ascii-18.abc']:
                self.assertEqual(renderer.invalid_password_fields({field:value}), [])

    def test_invalid_passwords_are_rejected_by_the_full_generator(self):
        renderer = load_module('patroni_password_validation', PATRONI / 'render.py')
        for field in ('PT_REST_PASSWORD', 'PT_SUPERUSER_PASSWORD', 'PT_REPL_PASSWORD'):
            for password in ['bad\nline', 'bad\r', 'bad\0nul', 'bad\ttab', 'bad\x7f', 'bad\x85', 'bad\ud800', '']:
                with self.subTest(field=field, password=repr(password)):
                    with self.assertRaises(ValueError) as error:
                        renderer.render_configuration('bootstrap:\n  dcs: {}\n', {field:password})
                    self.assertIn(field, str(error.exception))
                    self.assertNotIn('bad', str(error.exception))

    def test_full_configuration_round_trips_yaml_password_values(self):
        renderer = load_module('patroni_full_render', PATRONI / 'render.py')
        values = {'PT_NAME':'fixture', 'PT_HOST':'192.0.2.1', 'PT_PG_PORT':'5433', 'PT_REST_PORT':'8008', 'PT_PG_LISTEN_PORT':'5432', 'PT_REST_LISTEN_PORT':'8008',
                  'PT_ETCD_HOSTS':'192.0.2.2:2379', 'PT_REST_PASSWORD':'fixture', 'PT_SUPERUSER_PASSWORD':'fixture',
                  'PT_REPL_PASSWORD':'fixture', 'PT_MAX_CONNECTIONS':'100', 'PT_MAX_WAL_SENDERS':'10',
                  'PT_MAX_REPLICATION_SLOTS':'10', 'PT_MAX_WORKER_PROCESSES':'8', 'PT_MAX_LOCKS_PER_TRANSACTION':'64',
                  'PT_MAX_PREPARED_TRANSACTIONS':'0'}
        for password in ['Valid_Ascii-18.abc', '0123456789abcdef', 'fixture-auth-18-safe']:
            with self.subTest(password=password):
                configuration = yaml.safe_load(renderer.render_configuration((PATRONI/'patroni.yml').read_text(),
                    dict(values, PT_REST_PASSWORD=password, PT_SUPERUSER_PASSWORD=password, PT_REPL_PASSWORD=password)))
                self.assertEqual(configuration['restapi']['authentication']['password'], password)
                self.assertEqual(configuration['ctl']['authentication']['password'], password)
                self.assertEqual(configuration['postgresql']['authentication']['superuser']['password'], password)
                self.assertEqual(configuration['postgresql']['authentication']['replication']['password'], password)
                self.assertEqual(configuration['bootstrap']['dcs']['postgresql']['parameters']['max_connections'], 100)
                self.assertIs(configuration['tags']['nosync'], False)

    def test_migration_slot_names_share_render_validation(self):
        renderer = load_module('patroni_render_slot_validation', PATRONI / 'render.py')
        self.assertEqual(renderer.parse_migration_slots(''), [])
        self.assertEqual(renderer.parse_migration_slots('old_slot,other_2'), ['old_slot','other_2'])
        for value in ['old_slot,', ',old_slot', 'old_slot,,other', 'Bad_slot', 'bad-slot', 'a'*64, 'old_slot, other']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                renderer.parse_migration_slots(value)

    def test_migration_hba_preserves_the_original_postgres_replication_account(self):
        configuration = yaml.safe_load((PATRONI / 'patroni.yml').read_text())
        for rules in [configuration['bootstrap']['pg_hba'], configuration['bootstrap']['dcs']['postgresql']['pg_hba']]:
            self.assertIn('host replication postgres 0.0.0.0/0 scram-sha-256', rules)
            self.assertIn('host replication postgres ::/0 scram-sha-256', rules)

    def test_entry_closes_legacy_sessions_when_new_primary_is_ready(self):
        template = (PATRONI / 'confd/templates/haproxy.tmpl').read_text()
        defaults = next(line for line in template.splitlines() if line.strip().startswith('default-server '))
        self.assertIn('on-marked-up shutdown-backup-sessions', defaults)
        self.assertIn('on-marked-down shutdown-sessions', defaults)
        self.assertIn('check-ssl verify required', defaults)
        # 行为由 test_entry_switchover 的切主演练验证(需 docker,默认跳过);这里守住配置不被改回。
        self.assertIn('\n    option redispatch 1\n', template)
        self.assertIn('server legacy {{getenv "ENTRY_BACKUP"}} backup', template)

    def test_database_and_entry_share_one_dead_peer_detection(self):
        services = yaml.safe_load((PATRONI / 'service/docker-compose.yml').read_text())['services']
        self.assertEqual(services['db']['sysctls'], services['ha']['sysctls'])
        self.assertEqual(set(services['db']['sysctls']), {
            'net.ipv4.tcp_keepalive_time', 'net.ipv4.tcp_keepalive_intvl', 'net.ipv4.tcp_keepalive_probes', 'net.ipv4.tcp_retries2'})

    def test_entry_refuses_to_start_without_its_read_parameters(self):
        names = ('ENTRY_READ_PORT', 'ENTRY_LOCAL_MEMBER', 'ENTRY_READ_LAG_BYTES', 'ENTRY_LOCAL_ADDRESS', 'ENTRY_LOCAL_DB_PORT',
                 'ENTRY_LOCAL_API_PORT')
        complete = {'PATH': os.environ['PATH'], 'PT_ETCD_HOSTS': '192.0.2.2:2379', 'ENTRY_READ_PORT': '5001',
                    'ENTRY_LOCAL_MEMBER': 'fixture', 'ENTRY_READ_LAG_BYTES': '16777216', 'ENTRY_LOCAL_ADDRESS': '10.254.240.14',
                    'ENTRY_LOCAL_DB_PORT': '5432', 'ENTRY_LOCAL_API_PORT': '8008'}
        cases = [{key: value for key, value in complete.items() if key != name} for name in names]
        cases += [{**complete, 'ENTRY_READ_LAG_BYTES': '16MB'}, {**complete, 'ENTRY_READ_PORT': '50o1'},
                  {**complete, 'ENTRY_LOCAL_MEMBER': ''}, {**complete, 'ENTRY_LOCAL_DB_PORT': '54x2'},
                  {**complete, 'ENTRY_LOCAL_ADDRESS': 'pt-db'}]
        for environment in cases:
            with self.subTest(environment=environment):
                result = subprocess.run(['sh', str(PATRONI / 'ha-entrypoint.sh')], env=environment,
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, '|'.join(names))

    def test_entry_reload_from_the_command_line(self):
        """入口脚本经命令行与管理套接字的替身(同一进程兼作 1 号进程:收到重载信号后换工作进程号)验证:
        不重载时不写任何文件、不发信号;重载时沿用已知状态、确认换到新工作进程后才写副本。"""
        running = entry_configuration({'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433', 'm3': '192.0.2.3:5433'})
        # 运行中:m1 写口在线、m2 写口下线、m3 写口在线;读口检查只给出 m1 在线
        server_state = ('1\n# be_id be_name ...\n'
                        '3 pg_primary 1 m1 10.254.240.14 2 0 1 1 120 15 3 4 6 0 0 0 - 5432 - 0 8008 - - 0\n'
                        '3 pg_primary 2 m2 192.0.2.2 0 0 1 1 7 15 1 0 6 0 0 0 - 5433 - 0 8008 - - 0\n'
                        '3 pg_primary 3 m3 192.0.2.3 2 0 1 1 9 15 3 4 6 0 0 0 - 5433 - 0 8008 - - 0\n'
                        '5 read_check_m1 1 m1 10.254.240.14 2 0 1 1 30 15 3 4 6 0 0 0 - 5432 - 0 8008 - - 0\n')
        both = {'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433'}
        cases = [
            # (用例, 新配置, 是否重载, 重载后在线的写口成员, 从下线起步的写口成员)
            ('identical', running, False, None, None),
            ('member_missing', entry_configuration({'m1': '10.254.240.14:5432', 'm3': '192.0.2.3:5433'}), False, None, None),
            ('all_others_missing', entry_configuration({'m1': '10.254.240.14:5432'}), False, None, None),
            ('member_added', entry_configuration({**both, 'm3': '192.0.2.3:5433', 'm4': '192.0.2.4:5433'}), True, {'m1', 'm3'},
             {'m4'}),
            ('one_missing_one_added', entry_configuration({**both, 'm4': '192.0.2.4:5433'}), True, {'m1'}, {'m4'}),
            ('address_changed', entry_configuration({**both, 'm3': '192.0.2.9:5433'}), True, {'m1'}, {'m3'}),
            ('check_port_changed', entry_configuration({**both, 'm3': '192.0.2.3:5433'}, check_ports={'m3': '8009'}), True, {'m1'},
             {'m3'}),
            ('parameter_changed', entry_configuration({**both, 'm3': '192.0.2.3:5433'}, lag='33554432'), True, {'m1', 'm3'}, set()),
            ('global_changed', running.replace('maxconn 4800', 'maxconn 5000'), True, {'m1', 'm3'}, set()),
        ]
        for name, configuration, reloads, online, fresh in cases:
            with self.subTest(case=name), EntryFixture(running, server_state) as fixture:
                result = fixture.run(configuration)
                self.assertEqual(result.returncode, 0, result.stderr)
                if not reloads:
                    self.assertIn('not reloading', result.stderr)
                    self.assertEqual(fixture.pid(), '100')
                    self.assertEqual(fixture.files(), fixture.initial_files)
                    continue
                self.assertEqual(fixture.pid(), '101')
                self.assertIn('the running backend states', result.stderr)
                self.assertEqual(fixture.running.read_text(), configuration)
                self.assertEqual({row[3] for row in fixture.state_rows() if row[1] == 'pg_primary' and row[5] == '2'}, online)
                # 新出现或地址、检查端口变了的后端从下线起步:健康计数零、检查启用;其余沿用运行中的状态行
                for row in fixture.state_rows():
                    if row[1] == 'pg_primary' and row[3] in fresh:
                        self.assertEqual(row[5:15], ['0', '0', '1', '1', '0', '1', '0', '0', '6', '0'])
                    elif row[1] == 'pg_primary':
                        self.assertIn(' '.join(row), server_state)

    def test_entry_first_render_after_startup(self):
        """起步配置(没有成员)写状态文件与副本;第一次渲染出成员时重载,成员全部从下线起步。"""
        startup = entry_configuration({}).replace('# BEGIN-SERVERS\n# END-SERVERS\n', '')
        rendered = entry_configuration({'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433'})
        with EntryFixture(None, '1\n# be_id\n') as fixture:
            started = fixture.run(startup, reload=False)
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertEqual(fixture.running.read_text(), startup)
            self.assertEqual(fixture.state_rows(), [])
            self.assertEqual(fixture.pid(), '100')
            result = fixture.run(rendered)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(fixture.pid(), '101')
            self.assertEqual(fixture.running.read_text(), rendered)
            self.assertEqual(sorted((row[1], row[3], row[5]) for row in fixture.state_rows()),
                             [('pg_primary', 'm1', '0'), ('pg_primary', 'm2', '0'),
                              ('read_check_m1', 'm1', '0'), ('read_check_m2', 'm2', '0')])

    def test_entry_reload_without_a_known_worker_does_not_reload(self):
        """重载前取不到当前工作进程号(管理套接字不在)时不发重载信号、算失败:退出码非零、副本不变、目标文件换回运行中的配置。"""
        running = entry_configuration({'m1': '10.254.240.14:5432'})
        added = entry_configuration({'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433'})
        with EntryFixture(running, '1\n# be_id\n', socket_after_reload=True) as fixture:
            result = fixture.run(added)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('current worker unknown before reload', result.stderr)
            self.assertIsNone(fixture.pid())
            self.assertEqual(fixture.running.read_text(), running)
            self.assertEqual(fixture.destination.read_text(), running)
            self.assertEqual(fixture.files(), fixture.initial_files)

    def test_entry_reload_failure_keeps_the_running_copy_and_retries(self):
        """重载信号发出后工作进程没换:副本不变、目标文件换回运行中的配置、退出码非零并记日志;下一次渲染再重载成功。"""
        running = entry_configuration({'m1': '10.254.240.14:5432'})
        added = entry_configuration({'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433'})
        with EntryFixture(running, '1\n# be_id\n', failed_reloads=1) as fixture:
            failed = fixture.run(added)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('reload not confirmed', failed.stderr)
            self.assertEqual(fixture.pid(), '100')
            self.assertEqual(fixture.running.read_text(), running)
            self.assertEqual(fixture.destination.read_text(), running)
            retried = fixture.run(added)
            self.assertEqual(retried.returncode, 0, retried.stderr)
            self.assertEqual(fixture.pid(), '101')
            self.assertEqual(fixture.running.read_text(), added)

    def test_deploy_hook_derives_the_database_address_before_any_container_is_touched(self):
        """部署钩子经平台的真实路径运行:.env 由平台的写函数生成,钩子由平台跑钩子的那一段调起(配置在钩子的环境里)。
        库容器固定地址 = 子网最后一个可用地址,按平台写法写进 .env(结果与平台把这个地址一并写进去完全相同);
        本机已有的固定网络子网不同、网关就是这个地址、地址被别的容器占着、子网不合法或太小时报错退出,.env 不动。docker 命令用替身。"""
        platform, parse_deploy_yaml, render_env_file = load_platform()
        manifest = parse_deploy_yaml((ROOT / '.deploy.patroni.yaml').read_text())
        def network(subnet, holders, gateway='10.254.240.1'):
            return json.dumps([{'Name': 'patroni-fixed', 'IPAM': {'Config': [{'Subnet': subnet, 'Gateway': gateway}]},
                                'Containers': {str(index): {'Name': name, 'IPv4Address': f'{address}/28'}
                                               for index, (name, address) in enumerate(holders.items())}}])
        cases = [
            ('no_network', '10.254.240.0/28', None, '10.254.240.14'),
            ('same_network_database_holds_it', '10.254.240.0/28', network('10.254.240.0/28', {'pt-db': '10.254.240.14',
                                                                                                'pt-ha': '10.254.240.3'}), '10.254.240.14'),
            ('other_subnet_size', '10.254.241.0/27', None, '10.254.241.30'),
            ('existing_network_differs', '10.254.241.0/28', network('10.254.240.0/28', {}), None),
            ('gateway_is_the_address', '10.254.240.0/28', network('10.254.240.0/28', {}, gateway='10.254.240.14'), None),
            ('address_held_by_another_container', '10.254.240.0/28', network('10.254.240.0/28', {'pt-ha': '10.254.240.14'}), None),
            ('not_a_subnet', '10.254.240.5/28', None, None),
            ('too_small', '10.254.240.0/30', None, None),
            ('missing', '', None, None),
        ]
        # 平台写法要转义的值、带回车与空行的值、残留的旧地址项,都要原样过钩子
        base = {'PT_NAME': 'fixture', 'PT_REST_PASSWORD': 'a"b\\c$d`e', 'PT_MIGRATION_SLOTS': 'x\ry\n\nz',
                'PT_DB_ADDRESS': '192.0.2.99'}
        for name, subnet, inspected, expected in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'bin').mkdir()
                (root / 'bin/docker').symlink_to(Path(__file__).with_name('fake-docker.sh'))
                (root / 'docker').symlink_to(ROOT / 'docker')
                if inspected:
                    (root / 'network.json').write_text(inspected)
                environment = {**base, 'PT_NETWORK_SUBNET': subnet} if subnet else dict(base)
                script = (f'set -euo pipefail\nINSTALL_DIR={directory}\ncd {directory}\n'
                          + platform.render_env_file_block(environment) + platform.render_pre_deploy_block(manifest, environment))
                result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=10,
                                        env={'PATH': f'{root}/bin:{os.environ["PATH"]}', 'FAKE_NETWORK': str(root / 'network.json')})
                written = (root / '.env').read_bytes().decode()
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('fixed-address:', result.stderr)
                    self.assertEqual(written, render_env_file(environment))
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(sorted(written.split('\n')),
                                     sorted(render_env_file({**environment, 'PT_DB_ADDRESS': expected}).split('\n')))

    def test_service_configuration_isolates_rehearsal_with_unchanged_defaults(self):
        manifest = yaml.safe_load((ROOT / '.deploy.patroni.yaml').read_text())
        fields = {item['key']: item for item in manifest['config_schema']}
        self.assertEqual(fields['PT_DATA_DIR']['default'], '/opt/supabase/docker/volumes/db/data')
        self.assertEqual(fields['PT_SYNC']['default'], '')
        self.assertEqual(fields['ETCD_INITIAL_CLUSTER_STATE']['default'], 'new')
        self.assertEqual(fields['PT_NETWORK_SUBNET']['default'], '10.254.240.0/28')
        self.assertEqual(fields['PT_MIGRATION_SLOTS']['default'], '')
        network = yaml.safe_load((PATRONI / 'service/docker-compose.yml').read_text())['networks']['default']
        self.assertEqual(network['name'], 'patroni-fixed')
        self.assertEqual(network['ipam']['config'], [{'subnet': '${PT_NETWORK_SUBNET:?set in .deploy.patroni.yaml}'}])
        compose = (PATRONI / 'service/docker-compose.yml').read_text()
        self.assertIn('--initial-cluster-state=${ETCD_INITIAL_CLUSTER_STATE:-new}', compose)
        for name, reference in [('PT_SUPERUSER_PASSWORD', 'system_config:supabase_postgres.password')]:
            self.assertEqual(fields[name]['default'], reference)
            self.assertEqual(fields[name]['type'], 'password')
            self.assertTrue(fields[name]['required'])
            self.assertFalse(any(item['env'] == name for item in manifest.get('secrets', [])))
        self.assertEqual(fields['PT_PGSODIUM_ROOT_KEY']['default'], '')
        self.assertFalse(fields['PT_PGSODIUM_ROOT_KEY'].get('required', False))

    def test_render(self):
        environment = {
            'PT_NAME': 'fixture', 'PT_HOST': '192.0.2.1',
            'PT_PG_PORT': '5433', 'PT_REST_PORT': '8008', 'PT_PG_LISTEN_PORT': '5432', 'PT_REST_LISTEN_PORT': '8008',
            'PT_ETCD_HOSTS': '192.0.2.2:2379',
            'PT_REST_PASSWORD': 'fixture-auth-18-safe', 'PT_SUPERUSER_PASSWORD': 'fixture-auth-18-safe',
            'PT_REPL_PASSWORD': 'fixture-auth-18-safe', 'PT_MAX_CONNECTIONS': '100',
            'PT_MAX_WAL_SENDERS': '10', 'PT_MAX_REPLICATION_SLOTS': '10',
            'PT_MAX_WORKER_PROCESSES': '8', 'PT_MAX_LOCKS_PER_TRANSACTION': '64',
            'PT_MAX_PREPARED_TRANSACTIONS': '0',
        }
        for extra, expected in [({}, 'quorum'), ({'PT_STANDBY_HOST': '192.0.2.3'}, False),
                                ({'PT_MIGRATION_SLOTS': 'old_cascade_slot'}, 'quorum'),
                                ({'PT_SYNC': 'false'}, False)]:
            with self.subTest(extra=extra):
                result = subprocess.run([sys.executable, str(PATRONI / 'render.py'),
                                         str(PATRONI / 'patroni.yml')], env={**environment, **extra},
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                configuration = yaml.safe_load(result.stdout)
                if extra.get('PT_MIGRATION_SLOTS'):
                    self.assertEqual(configuration['bootstrap']['dcs']['slots'], {'old_cascade_slot': {'type': 'physical'}})
                self.assertEqual(configuration['bootstrap']['dcs']['synchronous_mode'], expected)
                self.assertEqual(configuration['restapi']['verify_client'], 'required')
                self.assertEqual(configuration['bootstrap']['dcs']['postgresql']['parameters']['wal_level'], 'logical')
                # 从库落后时要能自己追上:流水保留上限远大于镜像自带的 4GB,整页内容压缩。
                self.assertEqual(configuration['bootstrap']['dcs']['postgresql']['parameters']['max_slot_wal_keep_size'], '64GB')
                self.assertEqual(configuration['bootstrap']['dcs']['postgresql']['parameters']['wal_compression'], 'lz4')
                # 整机离线一天内回来不用整库重拷。
                self.assertEqual(configuration['bootstrap']['dcs']['member_slots_ttl'], '1d')
                # 整库拷贝限速,不挤占来源机器的线上流量。
                self.assertEqual(configuration['postgresql']['basebackup'], [{'max-rate': '25M'}, 'compress=server-lz4'])
                if extra.get('PT_STANDBY_HOST'):
                    self.assertEqual(configuration['bootstrap']['dcs']['standby_cluster'],
                                     {'host': '192.0.2.3', 'port': 5433})
        result = subprocess.run([sys.executable, str(PATRONI / 'render.py'),
                                 str(PATRONI / 'patroni.yml')], env={}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('is required', result.stderr)
        result = subprocess.run([sys.executable, str(PATRONI / 'render.py'), str(PATRONI / 'patroni.yml')],
                                env={**environment, 'PT_MIGRATION_SLOTS': 'bad-slot'}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('invalid physical slot name', result.stderr)

    def test_key_install_preserves_unmanaged_files_and_refuses_explicit_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'root.key'
            environment = {'PATH': os.defpath, 'PGSODIUM_KEY_FILE': str(path), 'PGSODIUM_SKIP_CHOWN': '1'}
            def run(key):
                return subprocess.run(['bash', str(PATRONI / 'pgsodium-key.sh')],
                                      env={**environment, 'PT_PGSODIUM_ROOT_KEY': key},
                                      capture_output=True, text=True)
            self.assertEqual(run('').returncode, 0)
            self.assertFalse(path.exists())
            self.assertEqual(run('invalid').returncode, 79)
            self.assertFalse(path.exists())
            self.assertEqual(run('a' * 64).returncode, 0)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(run('a' * 64).returncode, 0)
            self.assertEqual(run('').returncode, 0)
            self.assertEqual(run('b' * 64).returncode, 79)
            self.assertEqual(path.read_text(), 'a' * 64)
            path.write_text('legacy-key-not-validated-when-unmanaged')
            path.chmod(0o640)
            before = path.stat()
            self.assertEqual(run('').returncode, 0)
            after = path.stat()
            self.assertEqual(path.read_text(), 'legacy-key-not-validated-when-unmanaged')
            self.assertEqual((after.st_ino, after.st_mode, after.st_mtime_ns),
                             (before.st_ino, before.st_mode, before.st_mtime_ns))

    def test_guard_state_and_failed_stop(self):
        guard = load_module('patroni_guard', PATRONI / 'guard.py')
        with tempfile.TemporaryDirectory() as directory, patch.object(guard, 'STATE', str(Path(directory) / 'state.json')), \
                patch.object(guard, 'LOCK', str(Path(directory) / 'state.lock')):
            self.assertEqual(guard.load(), {'targets': {}})
            with self.assertRaises(FileNotFoundError):
                guard.load(required=True)
            guard.update(lambda state: state['targets'].update(fixture={'probe': 'fixture', 'ssh': 'fixture'}))
            with patch.object(guard, 'reachable', return_value=False), patch.object(guard, 'stop_remote') as stop:
                guard.tick()
                stop.assert_not_called()
            with patch.object(guard, 'reachable', return_value=True), \
                    patch.object(guard.time, 'time', return_value=100), \
                    patch.object(guard, 'stop_remote', side_effect=OSError('fixture')):
                guard.tick()
            target = guard.load()['targets']['fixture']
            self.assertFalse(target['stopped'])
            self.assertEqual(target['attempts'], 1)
            with patch.object(guard, 'reachable', return_value=True), \
                    patch.object(guard.time, 'time', return_value=101), patch.object(guard, 'stop_remote') as stop:
                guard.tick()
                stop.assert_not_called()
            Path(guard.STATE).write_text(json.dumps({'targets': []}))
            with self.assertRaises(ValueError):
                guard.load()
