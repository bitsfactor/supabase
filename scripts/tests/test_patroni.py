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
        values = {'PT_NAME':'fixture', 'PT_HOST':'192.0.2.1', 'PT_PG_PORT':'5433', 'PT_REST_PORT':'8008',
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

    def test_entry_reload_only_for_new_or_changed_members(self):
        entry = load_module('entry_startup_state_reload', PATRONI / 'ha-startup-state.py')

        def configuration(members, lag='16777216'):
            primary = ''.join(f'    server {name} {address} check port 8008\n' for name, address in members.items())
            read = ''.join(f'    server {name} {address} track read_check_{name}/{name}\n' for name, address in members.items())
            checks = ''.join(f'backend read_check_{name}\n    tcp-check connect port {address.split(":")[1]} linger\n'
                             f'    tcp-check send "GET /read-only?lag={lag} HTTP/1.0\\r\\n\\r\\n"\n'
                             f'    server {name} {address} check port 8008 inter 1s\n' for name, address in members.items())
            return (f'global\n    maxconn 4800\nlisten pg_primary\n    bind *:5000\n# BEGIN-SERVERS\n{primary}# END-SERVERS\n'
                    f'listen pg_read\n    bind *:5001\n# BEGIN-SERVERS\n{read}# END-SERVERS\n# BEGIN-SERVERS\n{checks}# END-SERVERS\n')

        running = configuration({'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433', 'm3': '192.0.2.3:5433'})
        cases = [
            ('identical', {'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433', 'm3': '192.0.2.3:5433'}, '16777216', False),
            ('member_missing', {'m1': '10.254.240.14:5432', 'm3': '192.0.2.3:5433'}, '16777216', False),
            ('all_others_missing', {'m1': '10.254.240.14:5432'}, '16777216', False),
            ('member_added', {'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433', 'm3': '192.0.2.3:5433',
                              'm4': '192.0.2.4:5433'}, '16777216', True),
            ('one_missing_one_added', {'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433', 'm4': '192.0.2.4:5433'},
             '16777216', True),
            ('address_changed', {'m1': '10.254.240.14:5432', 'm2': '192.0.2.9:5433', 'm3': '192.0.2.3:5433'}, '16777216', True),
            ('parameter_changed', {'m1': '10.254.240.14:5432', 'm2': '192.0.2.2:5433', 'm3': '192.0.2.3:5433'}, '33554432', True),
        ]
        for name, members, lag, expected in cases:
            with self.subTest(case=name):
                self.assertIs(entry.needs_reload(running, configuration(members, lag)), expected)
        self.assertTrue(entry.needs_reload(running, running.replace('maxconn 4800', 'maxconn 5000')))

    def test_entry_reload_keeps_known_backend_states(self):
        entry = load_module('entry_startup_state_carry', PATRONI / 'ha-startup-state.py')
        configuration = ('listen pg_primary\n    server m1 10.254.240.14:5432 check port 8008\n'
                         '    server m2 192.0.2.2:5433 check port 8008\n    server m4 192.0.2.4:5433 check port 8008\n'
                         'listen pg_read\n    server m1 10.254.240.14:5432 track read_check_m1/m1\n'
                         'backend read_check_m1\n    server m1 10.254.240.14:5432 check port 8008\n')
        # 运行中:m1 写口在线、m2 写口下线、m3 已从登记消失;m2 的地址在新配置里没变,m1 读口检查在线
        running = entry.running_rows(
            '1\n# be_id be_name ...\n'
            '3 pg_primary 1 m1 10.254.240.14 2 0 1 1 120 15 3 4 6 0 0 0 - 5432 - 0 8008 - - 0\n'
            '3 pg_primary 2 m2 192.0.2.2 0 0 1 1 7 15 1 0 6 0 0 0 - 5433 - 0 8008 - - 0\n'
            '3 pg_primary 3 m3 192.0.2.3 2 0 1 1 9 15 3 4 6 0 0 0 - 5433 - 0 8008 - - 0\n'
            '5 read_check_m1 1 m1 10.254.240.14 2 0 1 1 30 15 3 4 6 0 0 0 - 5432 - 0 8008 - - 0\n')
        rows = {tuple(row.split()[1:4:2]): row.split() for row in entry.render_state(configuration, running).splitlines()[2:]}
        self.assertEqual(sorted(rows), [('pg_primary', 'm1'), ('pg_primary', 'm2'), ('pg_primary', 'm4'), ('read_check_m1', 'm1')])
        self.assertEqual(rows[('pg_primary', 'm1')][5], '2')
        self.assertEqual(rows[('read_check_m1', 'm1')][5], '2')
        self.assertEqual(rows[('pg_primary', 'm2')][5], '0')
        # 新出现的成员从下线起步;地址变了的同名成员也一样
        self.assertEqual(rows[('pg_primary', 'm4')][5:15], ['0', '0', '1', '1', '0', '1', '0', '0', '6', '0'])
        moved = entry.render_state(configuration.replace('10.254.240.14:5432', '10.254.240.13:5432'), running)
        self.assertTrue(all(row.split()[5] == '0' for row in moved.splitlines()[2:] if row.split()[3] == 'm1'))
        # 首次启动(没有运行状态)全部下线起步
        self.assertTrue(all(row.split()[5] == '0' for row in entry.render_state(configuration).splitlines()[2:]))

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
        self.assertEqual(network['ipam']['config'], [{'subnet': '${PT_NETWORK_SUBNET:-10.254.240.0/28}'}])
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
            'PT_PG_PORT': '5433', 'PT_REST_PORT': '8008',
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
