"""库入口测试库组验收:四台「机器」(docker-in-docker,一主三从,三票 etcd)各跑一份平台标准部署,入口带证书检查真实 Patroni。
场景与采样在 fleet_drill.py(放进演练容器运行);这里只负责建镜像、起演练容器、按进度稿 docs/db-read-write-split-progress.md §5 判结果。

需要本机 docker(能跑特权容器)与外网(首次构建要装 Patroni、下载 confd),全部场景约二十分钟,默认跳过;运行:
PATRONI_FLEET_DRILL=1 python3 -m unittest -v scripts.tests.test_entry_fleet
只想跑部分场景:PATRONI_FLEET_SCENARIOS=primary_process_dead,local_replica。
建的对象全部以 rwdrill- 开头(镜像、容器、卷、网络),开始前与结束后按精确名字删除,不动其它 docker 对象;拉取的公共镜像保留。
"""
import json
import os
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'
DRILL = Path(__file__).with_name('fleet_drill.py')
RUNNER = 'rwdrill-runner'
IMAGES = {'rwdrill-patroni:test': ('Dockerfile', PATRONI), 'rwdrill-haproxy:test': ('Dockerfile.haproxy', PATRONI)}
RUNNER_IMAGE = 'rwdrill-runner:test'
PULLED = ('quay.io/coreos/etcd:v3.5.17', 'docker:29-dind')
SCENARIOS = os.environ.get('PATRONI_FLEET_SCENARIOS', 'probe_logging,primary_process_dead,local_replica,members_change,'
                           'primary_container_down,switchovers,forced_failovers,voters_down,local_rebuild,connection_limits')
PER_MEMBER_LIMIT = 270
ENTRIES = 4


def docker(*arguments, timeout_seconds=600, input_text=None):
    result = subprocess.run(['docker', *arguments], capture_output=True, text=True, input=input_text, timeout=timeout_seconds)
    if result.returncode != 0:
        raise RuntimeError(f'docker {" ".join(arguments[:3])} -> {result.returncode}: {result.stderr[-2000:]}')
    return result.stdout


def drill(*arguments, timeout_seconds=7200):
    return docker('exec', RUNNER, 'python3', '/drill/fleet_drill.py', *arguments, timeout_seconds=timeout_seconds)


def remove_everything():
    if subprocess.run(['docker', 'inspect', RUNNER], capture_output=True).returncode == 0:
        subprocess.run(['docker', 'exec', RUNNER, 'python3', '/drill/fleet_drill.py', 'down'], capture_output=True, timeout=600)
    subprocess.run(['docker', 'rm', '-f', RUNNER], capture_output=True)
    subprocess.run(['docker', 'rmi', RUNNER_IMAGE, *IMAGES], capture_output=True)


@unittest.skipUnless(os.environ.get('PATRONI_FLEET_DRILL') == '1', '需要本机 docker 的测试库组验收,设 PATRONI_FLEET_DRILL=1 运行')
class EntryFleetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        remove_everything()
        for image in PULLED:
            if subprocess.run(['docker', 'image', 'inspect', image], capture_output=True).returncode != 0:
                docker('pull', image)
        for tag, (dockerfile, context) in IMAGES.items():
            docker('build', '-t', tag, '-f', str(context / dockerfile), str(context), timeout_seconds=1800)
        docker('build', '-t', RUNNER_IMAGE, '-', input_text=f'FROM {PULLED[1]}\nRUN apk add --no-cache python3 py3-psycopg2 bash\n')
        # 压连接上限时一个进程同时握着上千条连接
        docker('run', '-d', '--name', RUNNER, '--ulimit', 'nofile=65536:65536', '-v', '/var/run/docker.sock:/var/run/docker.sock', '--entrypoint', 'sleep',
               RUNNER_IMAGE, 'infinity')
        docker('exec', RUNNER, 'mkdir', '-p', '/drill')
        docker('cp', str(PATRONI), f'{RUNNER}:/drill/patroni')
        docker('cp', str(DRILL), f'{RUNNER}:/drill/fleet_drill.py')
        drill('up', timeout_seconds=1800)
        cls.results = json.loads(drill(*SCENARIOS.split(',')).strip().splitlines()[-1])
        print(json.dumps(cls.results, ensure_ascii=False))

    @classmethod
    def tearDownClass(cls):
        remove_everything()

    def scenario(self, name):
        if name not in self.results:
            self.skipTest(f'{name} 未在 PATRONI_FLEET_SCENARIOS 里')
        return self.results[name]

    def test_primary_process_dead_moves_reads_off_the_primary_machine(self):
        """只杀主库的数据库进程(选主组件仍持有主身份):主库那台的读口 5 秒内退到别的从库。"""
        result = self.scenario('primary_process_dead')
        self.assertIsNotNone(result['own']['first_other_member_ms'], result['evidence'])
        self.assertLessEqual(result['own']['first_other_member_ms'], 5000)
        for machine, row in result['others'].items():
            with self.subTest(machine=machine):
                self.assertEqual(row['failures'], 0)

    def test_local_replica_unfit_then_back(self):
        """本机从库停掉 / 落后超过阈值:5 秒内新读连接离开本机、本机旧连接被掐;恢复后回本机,备用成员上的旧连接不被掐。"""
        for case in self.scenario('local_replica')['cases']:
            with self.subTest(case=case['case']):
                self.assertIsNotNone(case['left_local_after_ms'])
                lag = (case['detail'] or {}).get('lag_crossed_threshold_ms') or 0
                self.assertLessEqual(case['left_local_after_ms'] - lag, 5000)
                self.assertTrue(all(cut is not None and cut - lag <= 5000 for cut in case['held_local_cut_ms']))
                self.assertIsNotNone(case['back_to_local_after_restore_ms'])
                self.assertEqual(case['held_backup_cut_after_recovery'], 0)

    def test_member_change_reaches_every_entry_together(self):
        """增删成员:各入口里写口后端、读口成员、读口检查后端同时出现/消失;入口内存在上限内。"""
        result = self.scenario('members_change')
        for phase in ('remove', 'add'):
            for machine, row in result[phase]['backends'].items():
                with self.subTest(phase=phase, machine=machine):
                    self.assertIsNotNone(row['ms'])
                    self.assertNotIn('partial_seen', row)
            self.assertLess(result[phase]['entry_memory_after'][1], 256 * 1024 * 1024)

    def test_primary_container_down_keeps_replica_reads(self):
        """主库容器停 60 秒:三台从库机器的读口 0 失败;主库那台 5 秒内退到别的从库。"""
        result = self.scenario('primary_container_down')
        self.assertLessEqual(result['own']['first_other_member_ms'], 5000)
        for machine, row in result['others'].items():
            with self.subTest(machine=machine):
                self.assertEqual(row['failures'], 0, row)

    def assert_switch_cycles(self, cycles, old_primary_window_ms):
        for number, cycle in enumerate(cycles, 1):
            for machine, row in cycle['read'].items():
                with self.subTest(cycle=number, machine=machine, kind='read'):
                    self.assertGreater(row['attempts'], 0)
                    if machine == cycle['old']:
                        self.assertTrue(row['failure_window_ms'] is None or row['failure_window_ms'][1] <= old_primary_window_ms, row)
                    else:
                        self.assertEqual(row['failures'], 0, row)
            for kind in ('write_new', 'write_pool'):
                for machine, row in cycle[kind].items():
                    with self.subTest(cycle=number, machine=machine, kind=kind):
                        self.assertEqual(row['landed_on_replica'], 0)
            for machine, row in cycle['replica_non_read_clients'].items():
                with self.subTest(cycle=number, machine=machine, kind='replica_clients'):
                    self.assertEqual(row['max'], 0, row)

    def test_planned_switchovers(self):
        """计划切主 20 次:非旧主机器读口 0 失败,旧主机器的失败只在切换后 5 秒内;写入不落从库;从库上没有没标「读」的客户连接。"""
        self.assert_switch_cycles(self.scenario('switchovers')['cycles'], 5000)

    def test_forced_failovers(self):
        """主库那台突然失联 3 次:其余机器同样的判据(失联那台本身连不上,不计)。"""
        cycles = self.scenario('forced_failovers')['cycles']
        for cycle in cycles:
            cycle['read'] = {machine: row for machine, row in cycle['read'].items() if machine != cycle['old']}
            for kind in ('write_new', 'write_pool'):
                cycle[kind] = {machine: row for machine, row in cycle[kind].items() if machine != cycle['old']}
        self.assert_switch_cycles(cycles, 5000)

    def test_voters_down_keeps_reads(self):
        for machine, row in self.scenario('voters_down')['read'].items():
            with self.subTest(machine=machine):
                self.assertEqual(row['failures'], 0, row)

    def test_local_rebuild_moves_reads(self):
        result = self.scenario('local_rebuild')
        self.assertIsNotNone(result['first_other_member_ms'])
        self.assertLessEqual(result['first_other_member_ms'], 5000)

    def test_connection_limits(self):
        """三台从库同时落后:主库上的读连接不超过 4 x 270;每台入口只放进 270 条,其余在入口约 3 秒后被关。"""
        result = self.scenario('connection_limits')
        self.assertIsNotNone(result['only_primary_after_ms'])
        self.assertLessEqual(result['read_sessions_on_primary'], ENTRIES * PER_MEMBER_LIMIT)
        for machine, row in result['entries'].items():
            with self.subTest(machine=machine):
                self.assertEqual(row['opened'], PER_MEMBER_LIMIT)
                self.assertGreaterEqual(row['refused_ms_range'][0], 2500)
                self.assertLessEqual(row['refused_ms_range'][1], 4500)

    def test_probes_leave_no_database_log(self):
        for machine, row in self.scenario('probe_logging')['lines'].items():
            with self.subTest(machine=machine):
                self.assertEqual(row['postgres_lines_from_entries_60s'], 0)
