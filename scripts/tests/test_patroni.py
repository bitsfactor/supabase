"""Patroni 离线安全契约；运行：python3 -m unittest discover -s scripts/tests。"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'
RELEASE_ENVIRONMENT = {
    'PT_NAME': 'fixture', 'PT_HOST': '192.0.2.1', 'PT_ETCD_HOSTS': '192.0.2.2:2379',
    'PT_PG_PORT': '5433', 'PT_REST_PORT': '8008', 'PT_PG_LISTEN_PORT': '5432', 'PT_REST_LISTEN_PORT': '8008',
    'PT_REST_PASSWORD': 'fixture-auth-18-safe', 'PT_SUPERUSER_PASSWORD': 'fixture-auth-18-safe', 'PT_REPL_PASSWORD': 'fixture-auth-18-safe',
    'PT_MAX_CONNECTIONS': '100', 'PT_MAX_WAL_SENDERS': '10', 'PT_MAX_REPLICATION_SLOTS': '10', 'PT_MAX_WORKER_PROCESSES': '8',
    'PT_MAX_LOCKS_PER_TRANSACTION': '64', 'PT_MAX_PREPARED_TRANSACTIONS': '0',
    'TLS_CA_B64': 'Y2E=', 'TLS_CRT_B64': 'Y3J0', 'TLS_KEY_B64': 'a2V5',
}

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
        for password in ['Valid_Ascii-18.abc', '0123456789abcdef', 'fixture-auth-18-safe']:
            with self.subTest(password=password):
                configuration = yaml.safe_load(renderer.render_configuration((PATRONI/'patroni.yml').read_text(),
                    dict(RELEASE_ENVIRONMENT, PT_REST_PASSWORD=password, PT_SUPERUSER_PASSWORD=password, PT_REPL_PASSWORD=password)))
                self.assertEqual(configuration['restapi']['authentication']['password'], password)
                self.assertEqual(configuration['ctl']['authentication']['password'], password)
                self.assertEqual(configuration['postgresql']['authentication']['superuser']['password'], password)
                self.assertEqual(configuration['postgresql']['authentication']['replication']['password'], password)
                self.assertEqual(configuration['bootstrap']['dcs']['postgresql']['parameters']['max_connections'], 100)
                self.assertIs(configuration['tags']['nosync'], False)

    def test_migration_hba_preserves_the_original_postgres_replication_account(self):
        configuration = yaml.safe_load((PATRONI / 'patroni.yml').read_text())
        for rules in [configuration['bootstrap']['pg_hba'], configuration['bootstrap']['dcs']['postgresql']['pg_hba']]:
            self.assertIn('host replication postgres 0.0.0.0/0 scram-sha-256', rules)
            self.assertIn('host replication postgres ::/0 scram-sha-256', rules)

    def test_release_uses_database_image_and_management_port(self):
        compose = yaml.safe_load((PATRONI / 'service/docker-compose.yml').read_text())
        database, release = (compose['services'][name] for name in ('db', 'release'))
        self.assertEqual(release['build']['args']['DATABASE_IMAGE'], database['image'])
        self.assertNotIn('depends_on', release)
        self.assertEqual(release['volumes'], ['pt-releases:/releases'])
        self.assertLessEqual(compose['services']['tls-init']['environment'].items(), release['environment'].items())
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'tls'
            subprocess.run([PATRONI / 'tls-init.sh', target], check=True, env=RELEASE_ENVIRONMENT)
            self.assertEqual({file.name: file.read_bytes() for file in target.iterdir()},
                             {'ca.crt': b'ca', 'node.crt': b'crt', 'node.key': b'key', 'node.pem': b'crtkey'})
        for service in (database, release):
            self.assertEqual(service['environment']['PT_REST_LISTEN_PORT'], compose['x-api-container-port'])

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
        base = {'PT_NAME': 'fixture', 'PT_REST_PASSWORD': 'a"b\\c$d`e', 'MULTILINE': 'x\ry\n\nz',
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
                          + platform.render_env_file_block(environment) + platform.render_hook_block(manifest, environment, 'pre_deploy'))
                result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=10,
                                        env={'PATH': f'{root}/bin:{os.environ["PATH"]}', 'FAKE_NETWORK': str(root / 'network.json')})
                written = (root / '.env').read_bytes().decode()
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('fixed-address:', result.stderr)
                    self.assertEqual(written, render_env_file(environment))
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    digest = next(line for line in written.splitlines() if line.startswith('PT_SUPERVISOR_HASH='))
                    self.assertRegex(digest, '^PT_SUPERVISOR_HASH="[a-f0-9]{64}"$')
                    self.assertEqual(sorted(written.replace(digest + '\n', '').split('\n')),
                                     sorted(render_env_file({**environment, 'PT_DB_ADDRESS': expected}).split('\n')))

    def test_daily_release_preserves_the_database_container(self):
        command = ['docker', 'compose', '--env-file', 'scripts/tests/compose.env',
                   '-f', 'docker/patroni/service/docker-compose.yml', 'config', '--hash', 'db']
        environment = {'PATH': os.environ['PATH']}
        before = subprocess.check_output(command, cwd=ROOT, env=environment)
        after = subprocess.check_output(command, cwd=ROOT, env=dict(
            environment, PT_HOST='192.0.2.3', PT_ETCD_HOSTS='192.0.2.4:2379', PT_MAX_CONNECTIONS='501',
            PT_SUPERUSER_PASSWORD='fixture-rotated-secret', TLS_KEY_B64='YWJj'))
        self.assertTrue(before.startswith(b'db '))
        self.assertEqual(before, after)

        supervisor = load_module('supervise', PATRONI / 'supervise.py')
        for status, filename in [(3, 'postmaster.pid'), (4, 'partial-copy')]:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as data, patch.dict(os.environ, PGDATA=data), \
                    patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], status)) as command:
                (Path(data) / filename).write_text('999999\n')
                self.assertFalse(supervisor.database_running())
                supervisor.stop_database(None)
                self.assertEqual([call.args[0] for call in command.call_args_list], [['gosu', 'postgres', 'pg_ctl', 'status']] * 2)

    def test_pre_switch_checks_only_a_database_that_would_be_recreated(self):
        for plan, role, allowed in [('Running', 'unknown', True), ('Recreate', 'in production', False),
                                    ('Recreate', 'in archive recovery', True), ('Recreate', 'stopped', True),
                                    ('Recreate', 'in crash recovery', False), ('Recreate', 'unknown', False)]:
            with self.subTest(plan=plan, role=role), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'docker').symlink_to(ROOT / 'docker')
                (root / 'bin').mkdir()
                (root / 'bin/docker').symlink_to(Path(__file__).with_name('fake-docker.sh'))
                (root / '.env').touch()
                result = subprocess.run(['docker/patroni/service/pre-switch.sh'], cwd=root, text=True,
                                        capture_output=True, env={'PATH': f'{root}/bin:{os.environ["PATH"]}',
                                            'PT_NETWORK_SUBNET': '10.254.240.0/28', 'FAKE_NETWORK': 'absent',
                                            'FAKE_DATABASE': 'running', 'FAKE_PLAN': plan, 'FAKE_ROLE': role})
                self.assertEqual(result.returncode == 0, allowed, result.stderr)
                if role == 'in production':
                    self.assertIn('先换主库', result.stderr)

    def test_service_configuration_isolates_rehearsal_with_unchanged_defaults(self):
        manifest = yaml.safe_load((ROOT / '.deploy.patroni.yaml').read_text())
        fields = {item['key']: item for item in manifest['config_schema']}
        self.assertEqual(fields['PT_DATA_DIR']['default'], '/opt/supabase/docker/volumes/db/data')
        self.assertEqual(fields['ETCD_INITIAL_CLUSTER_STATE']['default'], 'new')
        self.assertEqual(fields['PT_NETWORK_SUBNET']['default'], '10.254.240.0/28')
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
        result = subprocess.run([sys.executable, str(PATRONI / 'render.py'), str(PATRONI / 'patroni.yml')],
                                env=RELEASE_ENVIRONMENT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        configuration = yaml.safe_load(result.stdout)
        settings = configuration['bootstrap']['dcs']
        self.assertIs(settings['synchronous_mode'], False)
        self.assertIs(settings['failsafe_mode'], True)
        self.assertEqual(settings['ttl'], 120)
        self.assertEqual(settings['maximum_lag_on_failover'], 128 * 1024 * 1024)
        self.assertEqual(configuration['restapi']['verify_client'], 'required')
        parameters = settings['postgresql']['parameters']
        self.assertEqual(parameters['wal_level'], 'logical')
        self.assertEqual(parameters['max_slot_wal_keep_size'], '64GB')
        self.assertEqual(parameters['wal_compression'], 'lz4')
        self.assertEqual(settings['member_slots_ttl'], '1d')
        self.assertEqual(configuration['postgresql']['basebackup'], [{'max-rate': '25M'}, 'compress=server-lz4'])
        result = subprocess.run([sys.executable, str(PATRONI / 'render.py'),
                                 str(PATRONI / 'patroni.yml')], env={}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('is required', result.stderr)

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
