"""用真实入口镜像、带证书的单票登记和假库演练。仅测试时在共享网络里错开健康口,开放回环统计口。
PATRONI_ENTRY_DRILL=1 python3 -m unittest -v scripts.tests.test_entry_switchover
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.tests.entry_read_drill import MEMBERS

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'
DRILL = Path(__file__).with_name('entry_switchover_drill.py')
READ_DRILL = Path(__file__).with_name('entry_read_drill.py')
CYCLES = int(os.environ.get('PATRONI_ENTRY_DRILL_CYCLES', '20'))
LAG_THRESHOLD_BYTES = 16777216
PRIMARY_DOWN_SECONDS = int(os.environ.get('PATRONI_ENTRY_DRILL_PRIMARY_DOWN_SECONDS', '60'))


def docker(*arguments, timeout_seconds=60):
    result = subprocess.run(['docker', *arguments], capture_output=True, text=True, timeout=timeout_seconds)
    if result.returncode:
        raise RuntimeError(result.stderr[-2000:])
    return result.stdout


def run_drill(case, script, entries):
    temporary = tempfile.TemporaryDirectory(dir=ROOT)
    case.addCleanup(temporary.cleanup)
    directory = Path(temporary.name)
    prefix = 'ptrel-' + directory.name.replace('_', '-') + '-entry'
    voter = f'{prefix}-voter'
    image = f'{prefix}:test'
    docker('build', '-t', image, '-f', str(PATRONI / 'Dockerfile.haproxy'), str(PATRONI), timeout_seconds=300)
    case.addCleanup(docker, 'image', 'rm', image)
    subprocess.run(['openssl', 'req', '-x509', '-nodes', '-newkey', 'rsa:2048', '-keyout', 'node.key', '-out', 'node.crt',
                    '-days', '1', '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost',
                    '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,digitalSignature,keyCertSign,keyEncipherment'],
                   cwd=directory, capture_output=True, check=True)
    certificate = (directory / 'node.crt').read_bytes()
    (directory / 'ca.crt').write_bytes(certificate)
    (directory / 'node.pem').write_bytes(certificate + (directory / 'node.key').read_bytes())

    def launch(name, *arguments):
        docker('create', '--name', name, '-v', f'{directory}:/tls:ro', *arguments)
        case.addCleanup(docker, 'rm', '-f', name)
        docker('start', name)

    launch(voter, 'quay.io/coreos/etcd:v3.5.17', 'etcd', '--listen-client-urls=https://127.0.0.1:2379',
           '--advertise-client-urls=https://127.0.0.1:2379', '--cert-file=/tls/node.crt', '--key-file=/tls/node.key',
           '--trusted-ca-file=/tls/ca.crt', '--client-cert-auth')
    client = ['exec', voter, 'etcdctl', '--endpoints=https://127.0.0.1:2379', '--cacert=/tls/ca.crt',
              '--cert=/tls/node.crt', '--key=/tls/node.key', 'put']
    # 各成员的角色都允许写,哪个能接写连接只由 leader 决定。
    for name, port, api in MEMBERS:
        docker(*client, f'/one/supabase-main/members/{name}', json.dumps({
            'conn_url': f'postgres://127.0.0.1:{port}', 'api_url': f'https://127.0.0.1:{api}', 'role': 'primary'}))
    docker(*client, '/one/supabase-main/leader', MEMBERS[0][0])
    network = f'container:{voter}'
    configuration = (PATRONI / 'haproxy.cfg').read_text()
    for index, (name, port, api) in enumerate(entries):
        stats = 9991 + index
        path = directory / f'{name}.cfg'
        path.write_text(configuration.replace('*:8009', f'*:{8009 + index}').replace(
            'global\n', f'global\n    stats socket ipv4@127.0.0.1:{stats} level admin\n', 1))
        launch(f'{prefix}-{name}', '--network', network, '-v', f'{path}:/opt/ha/haproxy.cfg:ro',
               '-e', 'PT_ETCD_HOSTS=127.0.0.1:2379', '-e', f'ENTRY_LOCAL_MEMBER={name}', '-e', 'ENTRY_LOCAL_ADDRESS=127.0.0.1',
               '-e', f'ENTRY_LOCAL_DB_PORT={port}', '-e', f'ENTRY_LOCAL_API_PORT={api}', '-e', f'ENTRY_READ_LAG_BYTES={LAG_THRESHOLD_BYTES}',
               '-e', f'ENTRY_PORT={5000 + 10 * index}', '-e', f'ENTRY_READ_PORT={5001 + 10 * index}', image)
    backend = f'{prefix}-backend'
    launch(backend, '--ulimit', 'nofile=65536:65536', '--network', network, '-v', f'{script}:/drill.py:ro',
           '-e', f'DRILL_CYCLES={CYCLES}', '-e', f'DRILL_PRIMARY_DOWN_SECONDS={PRIMARY_DOWN_SECONDS}',
           '-e', f'DRILL_LAG_BYTES={LAG_THRESHOLD_BYTES}', 'python:3.13-alpine', 'python3', '-u', '/drill.py')
    result = docker('wait', backend, timeout_seconds=900)
    logs = subprocess.run(['docker', 'logs', backend], capture_output=True, text=True)
    case.assertEqual(result.strip(), '0', logs.stdout + logs.stderr)
    return json.loads(logs.stdout.strip().splitlines()[-1])


@unittest.skipUnless(os.environ.get('PATRONI_ENTRY_DRILL') == '1', '需要本机 docker 的切主演练,设 PATRONI_ENTRY_DRILL=1 运行')
class EntrySwitchoverTests(unittest.TestCase):
    def test_no_connection_reaches_a_non_primary_member_across_switchovers(self):
        result = run_drill(self, DRILL, MEMBERS[:1])
        print('pending connection ms', result['pending_ms'], 'target', result['pending_target'] or 'closed')
        self.assertLessEqual(result['pending_ms'], 15000)
        cycles = result['cycles']
        for cycle in cycles:
            rejected = cycle['window_rejected_ms']
            print(f"{cycle['old']}->{cycle['new']} up+{cycle['new_up_after_ms']}ms "
                  f"attempts={cycle['window_attempts']} rejected={len(rejected)} "
                  f"rejected_max={max(rejected, default=0)}ms unfinished={cycle['window_unfinished']} replica_accepts={cycle['replica_accepts']} "
                  f"residue={cycle['replica_residue']}")
        self.assertEqual(len(cycles), CYCLES)
        for number, cycle in enumerate(cycles, 1):
            with self.subTest(cycle=number):
                # 切换窗口里确有新连接,否则「零落到从库」不说明任何事。
                self.assertGreater(cycle['window_attempts'], 0)
                self.assertLessEqual(cycle['new_up_after_ms'], 3000)
                self.assertEqual(cycle['replica_accepts'], 0, cycle)
                self.assertEqual(cycle['replica_residue'], 0, cycle)


@unittest.skipUnless(os.environ.get('PATRONI_ENTRY_DRILL') == '1', '需要本机 docker 的读口演练,设 PATRONI_ENTRY_DRILL=1 运行')
class EntryReadTests(unittest.TestCase):
    def test_read_port_prefers_the_local_member_and_falls_back_without_judging_the_primary(self):
        result = run_drill(self, READ_DRILL, MEMBERS)
        print(json.dumps({key: value for key, value in result.items() if key != 'switchovers'}, ensure_ascii=False, indent=1))
        for row in result['switchovers']:
            print(row)
        self.assertEqual(result['lag_queries'], [LAG_THRESHOLD_BYTES])
        self.assertEqual(result['brief_failure_open'], result['brief_failure_held'])
        for name, row in result['baseline'].items():
            with self.subTest(baseline=name):
                self.assertGreater(row['attempts'], 0)
                self.assertEqual((row['failures'], list(row['landed'])), (0, [row['local']]))
        for scenario in ('local_lagging', 'local_stopped', 'primary_process_dead'):
            row = result[scenario]
            local = row['degraded']['local']
            with self.subTest(scenario=scenario):
                self.assertEqual(set(row['held_local_landed']), {local})
                self.assertEqual(row['held_local_open'], 0)
                self.assertLessEqual(max(row['held_local_cut_ms']), 5000)
                self.assertLessEqual(row['left_local_after_ms'], 5000)
                # 退到备用时在全部合格的备用成员间分摊
                self.assertEqual(len(set(row['held_backup_landed'])), len(MEMBERS) - 1)
                self.assertNotIn(local, row['held_backup_landed'])
                self.assertEqual(row['held_backup_open_after_recovery'], len(row['held_backup_landed']))
                self.assertLessEqual(row['back_to_local_after_ms'], 5000)
                self.assertEqual(row['recovered']['failures'], 0)
        for name, row in result['primary_down'].items():
            with self.subTest(primary_down=name):
                if row['local'] == 'm1':
                    self.assertLessEqual(row['on_stopped_primary_after_ms'], 5000)
                    self.assertEqual(row['failures_after_5s'], 0)
                else:
                    self.assertEqual(row['failures'], 0)
                    self.assertEqual(list(row['landed']), [row['local']])
        # 主库数据库进程挂了而选主组件仍持有主身份:主库那台的读口按上面「本机不合格」的同一组判据退走;其余机器的读口照常。
        for name, row in result['primary_process_dead']['others'].items():
            with self.subTest(primary_process_dead=name):
                self.assertGreater(row['attempts'], 0)
                self.assertEqual((row['failures'], list(row['landed'])), (0, [row['local']]))
        for number, row in enumerate(result['switchovers'], 1):
            for entry in ('e1', 'e2', 'e3'):
                with self.subTest(cycle=number, entry=entry):
                    self.assertGreater(row[entry]['attempts'], 0)
                    if row[entry]['old_primary_machine']:
                        self.assertLessEqual(row[entry]['last_failure_ms'], 5000)
                    else:
                        self.assertEqual(row[entry]['failures'], 0)
        # 三台从库同时落后:每台入口对主库恰好压满每成员上限,多出来的在入口排队,三台合计不超过 3 x 270。
        limits = result['all_replicas_lag']
        self.assertEqual(limits['sessions_on_replicas'], 0)
        self.assertGreater(limits['opened'], limits['per_member_limit'] * len(MEMBERS))
        self.assertEqual(limits['sessions_on_primary_after_each_entry'],
                         [limits['per_member_limit'] * count for count in range(1, len(MEMBERS) + 1)])
