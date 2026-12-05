"""库入口演练:真实 HAProxy 2.8 跑本仓入口模板 + 假成员。
写口:循环切主 20 次,没有一条连接落到非主成员。
读口:三台入口各自首选本机成员;本机落后超阈值或停掉、主库停 60 秒、主库数据库进程挂了而选主组件仍持有主身份(检查的头一步连库端口判它不合格)、
循环切主 20 次、三台从库同时落后。
入口配置由 confd 同款 Go 模板引擎渲染真实模板(entry_template_render.go)。

需要本机 docker(haproxy:2.8-alpine、python:3.13-alpine)与 go,写口约两分半钟、读口约五分钟,默认跳过;运行:
PATRONI_ENTRY_DRILL=1 python3 -m unittest -v scripts.tests.test_entry_switchover
容器只用下面四个固定名字,开始前和结束后按名字删除,不动其它 docker 对象。
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'
DRILL = Path(__file__).with_name('entry_switchover_drill.py')
READ_DRILL = Path(__file__).with_name('entry_read_drill.py')
RENDERER = Path(__file__).with_name('entry_template_render.go')
BACKEND_CONTAINER = 'entry-drill-backend'
ENTRY_CONTAINER = 'entry-drill-haproxy'
MEMBERS = [('m1', 15431, 18001), ('m2', 15432, 18002), ('m3', 15433, 18003)]
CYCLES = int(os.environ.get('PATRONI_ENTRY_DRILL_CYCLES', '20'))


READ_BACKEND_CONTAINER = 'entry-read-drill-backend'
READ_ENTRY_CONTAINER = 'entry-read-drill-haproxy'
LAG_THRESHOLD_BYTES = 16777216
PRIMARY_DOWN_SECONDS = int(os.environ.get('PATRONI_ENTRY_DRILL_PRIMARY_DOWN_SECONDS', '60'))


def entry_configuration(local='m1', write_port=5000, read_port=5001, stats_port=9999, state_path='/tmp/primary-startup.state'):
    """用 confd 同款 Go 模板引擎渲染真实入口模板(成员表与启动参数同入口容器);只去掉检查口的证书项(假成员不带 TLS),另开一个本机统计口供演练读状态。"""
    members = {name: {'conn_url': f'postgres://127.0.0.1:{port}/postgres', 'api_url': f'http://127.0.0.1:{check}/patroni'}
               for name, port, check in MEMBERS}
    # 假成员都在本机回环地址上,本机成员的「库容器地址与容器内端口」就是它自己的地址与端口
    _, local_port, local_check = next(member for member in MEMBERS if member[0] == local)
    environment = {**os.environ, 'ENTRY_PORT': str(write_port), 'ENTRY_READ_PORT': str(read_port),
                   'ENTRY_READ_LAG_BYTES': str(LAG_THRESHOLD_BYTES), 'ENTRY_LOCAL_MEMBER': local, 'ENTRY_BACKUP': '',
                   'ENTRY_LOCAL_ADDRESS': '127.0.0.1', 'ENTRY_LOCAL_DB_PORT': str(local_port), 'ENTRY_LOCAL_API_PORT': str(local_check)}
    configuration = subprocess.run(['go', 'run', str(RENDERER), str(PATRONI / 'confd/templates/haproxy.tmpl'), json.dumps(members)],
                                   check=True, capture_output=True, text=True, env=environment, timeout=300).stdout
    configuration = configuration.replace(' check-ssl verify required ca-file /tls/ca.crt crt /tls/node.pem', '')
    configuration = configuration.replace('server-state-file /tmp/primary-startup.state', f'server-state-file {state_path}')
    configuration = configuration.replace('stats socket /tmp/haproxy.sock', f'stats socket /tmp/haproxy-{stats_port}.sock')
    configuration = configuration.replace('global\n', f'global\n    stats socket ipv4@127.0.0.1:{stats_port} level admin\n', 1)
    if 'check-ssl' in configuration:
        raise ValueError('entry template changed; update the drill rendering')
    return configuration


def startup_state():
    specification = importlib.util.spec_from_file_location('entry_startup_state', PATRONI / 'ha-startup-state.py')
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def docker(*arguments, timeout_seconds=60):
    return subprocess.run(['docker', *arguments], check=True, capture_output=True, text=True,
                          timeout=timeout_seconds).stdout


def container_logs(name):
    result = subprocess.run(['docker', 'logs', name], capture_output=True, text=True, timeout=60)
    return result.stdout + result.stderr


def remove_containers():
    subprocess.run(['docker', 'rm', '-f', ENTRY_CONTAINER, BACKEND_CONTAINER], capture_output=True)


def remove_read_containers():
    subprocess.run(['docker', 'rm', '-f', READ_ENTRY_CONTAINER, READ_BACKEND_CONTAINER], capture_output=True)


@unittest.skipUnless(os.environ.get('PATRONI_ENTRY_DRILL') == '1', '需要本机 docker 的切主演练,设 PATRONI_ENTRY_DRILL=1 运行')
class EntrySwitchoverTests(unittest.TestCase):
    def test_no_connection_reaches_a_non_primary_member_across_switchovers(self):
        configuration = entry_configuration()
        remove_containers()
        self.addCleanup(remove_containers)
        with tempfile.TemporaryDirectory() as directory:
            configuration_path = Path(directory) / 'haproxy.cfg'
            state_path = Path(directory) / 'primary-startup.state'
            configuration_path.write_text(configuration)
            state_path.write_text(startup_state().render_state(configuration))
            docker('create', '--name', BACKEND_CONTAINER, '-e', f'DRILL_CYCLES={CYCLES}',
                   'python:3.13-alpine', 'python3', '-u', '/drill.py', timeout_seconds=300)
            docker('cp', str(DRILL), f'{BACKEND_CONTAINER}:/drill.py')
            docker('create', '--name', ENTRY_CONTAINER, '--network', f'container:{BACKEND_CONTAINER}',
                   'haproxy:2.8-alpine', 'haproxy', '-W', '-db', '-f', '/tmp/haproxy.cfg', timeout_seconds=300)
            docker('cp', str(configuration_path), f'{ENTRY_CONTAINER}:/tmp/haproxy.cfg')
            docker('cp', str(state_path), f'{ENTRY_CONTAINER}:/tmp/primary-startup.state')
        docker('start', BACKEND_CONTAINER)
        docker('start', ENTRY_CONTAINER)
        exit_code = docker('wait', BACKEND_CONTAINER, timeout_seconds=600).strip()
        output = docker('logs', BACKEND_CONTAINER)
        self.assertEqual(exit_code, '0', output + docker('logs', ENTRY_CONTAINER))
        cycles = json.loads(output.strip().splitlines()[-1])['cycles']
        for cycle in cycles:
            rejected = cycle['window_rejected_ms']
            print(f"{cycle['old']}->{cycle['new']} down+{cycle['old_down_after_ms']}ms up+{cycle['new_up_after_ms']}ms "
                  f"attempts={cycle['window_attempts']} rejected={len(rejected)} "
                  f"rejected_max={max(rejected, default=0)}ms unfinished={cycle['window_unfinished']} replica_accepts={cycle['replica_accepts']} "
                  f"residue={cycle['replica_residue']}")
        self.assertEqual(len(cycles), CYCLES)
        for number, cycle in enumerate(cycles, 1):
            with self.subTest(cycle=number):
                # 切换窗口里确有新连接,否则「零落到从库」不说明任何事。
                self.assertGreater(cycle['window_attempts'], 0)
                self.assertEqual(cycle['replica_accepts'], 0, cycle)
                self.assertEqual(cycle['replica_residue'], 0, cycle)


@unittest.skipUnless(os.environ.get('PATRONI_ENTRY_DRILL') == '1', '需要本机 docker 的读口演练,设 PATRONI_ENTRY_DRILL=1 运行')
class EntryReadTests(unittest.TestCase):
    def test_read_port_prefers_the_local_member_and_falls_back_without_judging_the_primary(self):
        remove_read_containers()
        self.addCleanup(remove_read_containers)
        launch = []
        with tempfile.TemporaryDirectory() as directory:
            # 压连接上限时同一进程里同时握着客户端与假成员两头的连接,文件句柄要够。
            docker('create', '--name', READ_BACKEND_CONTAINER, '--ulimit', 'nofile=65536:65536', '-e', f'DRILL_LAG_BYTES={LAG_THRESHOLD_BYTES}',
                   '-e', f'DRILL_CYCLES={CYCLES}', '-e', f'DRILL_PRIMARY_DOWN_SECONDS={PRIMARY_DOWN_SECONDS}',
                   'python:3.13-alpine', 'python3', '-u', '/drill.py', timeout_seconds=300)
            docker('cp', str(READ_DRILL), f'{READ_BACKEND_CONTAINER}:/drill.py')
            docker('create', '--name', READ_ENTRY_CONTAINER, '--network', f'container:{READ_BACKEND_CONTAINER}', '--entrypoint', 'sh',
                   'haproxy:2.8-alpine', '/tmp/entries.sh', timeout_seconds=300)
            for index, (name, _, _) in enumerate(MEMBERS):
                state = f'/tmp/entry-{name}.state'
                configuration = entry_configuration(local=name, write_port=5000 + 10 * index, read_port=5001 + 10 * index,
                                                    stats_port=9991 + index, state_path=state)
                rendered = startup_state().render_state(configuration)
                # 读口每个成员(含备用成员)的检查后端同样先判 DOWN 再由检查放行
                self.assertEqual(sorted(row.split()[1] for row in rendered.splitlines() if row.startswith('1 read_check_')),
                                 [f'read_check_{member}' for member, _, _ in MEMBERS])
                (Path(directory) / f'entry-{name}.cfg').write_text(configuration)
                (Path(directory) / f'entry-{name}.state').write_text(rendered)
                docker('cp', str(Path(directory) / f'entry-{name}.cfg'), f'{READ_ENTRY_CONTAINER}:/tmp/entry-{name}.cfg')
                docker('cp', str(Path(directory) / f'entry-{name}.state'), f'{READ_ENTRY_CONTAINER}:{state}')
                launch.append(f'haproxy -W -db -f /tmp/entry-{name}.cfg &')
            (Path(directory) / 'entries.sh').write_text('\n'.join(launch) + '\nwait\n')
            docker('cp', str(Path(directory) / 'entries.sh'), f'{READ_ENTRY_CONTAINER}:/tmp/entries.sh')
        docker('start', READ_BACKEND_CONTAINER)
        docker('start', READ_ENTRY_CONTAINER)
        exit_code = docker('wait', READ_BACKEND_CONTAINER, timeout_seconds=900).strip()
        output = docker('logs', READ_BACKEND_CONTAINER)
        self.assertEqual(exit_code, '0', container_logs(READ_BACKEND_CONTAINER) + container_logs(READ_ENTRY_CONTAINER))
        result = json.loads(output.strip().splitlines()[-1])
        print(json.dumps({key: value for key, value in result.items() if key != 'switchovers'}, ensure_ascii=False, indent=1))
        for row in result['switchovers']:
            print(row)
        self.assertEqual(result['lag_queries'], [LAG_THRESHOLD_BYTES])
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
