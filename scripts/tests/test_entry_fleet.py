"""库入口测试库组验收:四台「机器」(docker-in-docker,一主三从,三票 etcd)各跑一份平台标准部署,入口带证书检查真实 Patroni。
场景与采样在 fleet_drill.py(放进演练容器运行);这里只负责建镜像、起演练容器、按进度稿 docs/db-read-write-split-progress.md §5 判结果。

需要本机 docker(能跑特权容器)与外网(首次构建要装 Patroni)，默认跳过。运行命令如下
PATRONI_FLEET_DRILL=1 python3 -m unittest -v scripts.tests.test_entry_fleet
只想跑部分场景:PATRONI_FLEET_SCENARIOS=primary_process_dead,local_replica。
旧版升新版:PATRONI_FLEET_FROM_REVISION=<线上现版本的提交> —— 四台先跑那个提交的 docker/patroni(镜像同样由它构建),
先跑场景 upgrade(按进度稿 §4 的顺序逐台升到当前工作区版本),再跑其余场景。
建的对象全部以 rwdrill- 开头(镜像、容器、卷、网络),开始前与结束后按精确名字删除,不动其它 docker 对象;拉取的公共镜像保留。
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'
DRILL = Path(__file__).with_name('fleet_drill.py')
# 平台(one)写 .env 与跑部署钩子的实现;本仓是 one 的子模块。演练里装机用它,与线上部署脚本同一段
PLATFORM_DEPLOY = Path(os.environ.get('ONE_PLATFORM_DEPLOY', ROOT.parents[1] / 'src/one/__init__.py'))
RUNNER = 'rwdrill-runner'
IMAGES = {'rwdrill-patroni:test': ('Dockerfile', PATRONI), 'rwdrill-haproxy:test': ('Dockerfile.haproxy', PATRONI)}
FROM_REVISION = os.environ.get('PATRONI_FLEET_FROM_REVISION', '')
OLD_IMAGES = {'rwdrill-patroni:old': 'Dockerfile', 'rwdrill-haproxy:old': 'Dockerfile.haproxy'}
RUNNER_IMAGE = 'rwdrill-runner:test'
DATABASE_IMAGE = yaml.safe_load((PATRONI / 'service/docker-compose.yml').read_text())['services']['db']['image']
PULLED = ('quay.io/coreos/etcd:v3.5.17', 'docker:29-dind', DATABASE_IMAGE.partition('@')[0])
SCENARIOS = os.environ.get('PATRONI_FLEET_SCENARIOS', 'probe_logging,primary_process_dead,local_replica,members_change,'
                           'entry_without_local_db,primary_container_down,switchovers,forced_failovers,voters_down,transaction_partition,'
                           'local_rebuild,new_replica_while_paused,connection_limits,lagging_release,rejected_restart,'
                           'nofailover,live_release,failed_release,rejected_key,clock_jump,paused_stop,isolated_primary')
PER_MEMBER_LIMIT = 270
ENTRIES = 4
# 整台不回应时每次检查连间隔约 2 秒。为避免换管理程序时误摘，入口连续 4 次失败才下线，实测 7 至 8 秒。
CONTAINER_DOWN_MS = 10000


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
    subprocess.run(['docker', 'rmi', RUNNER_IMAGE, *IMAGES, *OLD_IMAGES], capture_output=True)


@unittest.skipUnless(os.environ.get('PATRONI_FLEET_DRILL') == '1', '需要本机 docker 的测试库组验收,设 PATRONI_FLEET_DRILL=1 运行')
class EntryFleetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        remove_everything()
        cls.addClassCleanup(remove_everything)
        for image in PULLED:
            if subprocess.run(['docker', 'image', 'inspect', image], capture_output=True).returncode != 0:
                docker('pull', image)
        for tag, (dockerfile, context) in IMAGES.items():
            args = ['--build-arg', f'DATABASE_IMAGE={DATABASE_IMAGE}'] if dockerfile == 'Dockerfile' else []
            docker('build', '-t', tag, '-f', str(context / dockerfile), *args, str(context), timeout_seconds=1800)
        docker('build', '-t', RUNNER_IMAGE, '-', input_text=f'FROM {PULLED[1]}\nRUN apk add --no-cache python3 py3-psycopg2 py3-yaml bash\n')
        # 压连接上限时一个进程同时握着上千条连接
        docker('run', '-d', '--name', RUNNER, '--ulimit', 'nofile=65536:65536', '-v', '/var/run/docker.sock:/var/run/docker.sock', '--entrypoint', 'sleep',
               RUNNER_IMAGE, 'infinity')
        docker('exec', RUNNER, 'mkdir', '-p', '/drill')
        docker('cp', str(PATRONI), f'{RUNNER}:/drill/patroni')
        docker('cp', str(DRILL), f'{RUNNER}:/drill/fleet_drill.py')
        docker('cp', str(PLATFORM_DEPLOY.parent), f'{RUNNER}:/drill/one')
        docker('cp', str(ROOT / '.deploy.patroni.yaml'), f'{RUNNER}:/drill/deploy.patroni.yaml')
        scenarios = SCENARIOS.split(',')
        if FROM_REVISION:
            with tempfile.TemporaryDirectory() as directory:
                archive = subprocess.run(['git', '-C', str(ROOT), 'archive', FROM_REVISION, 'docker/patroni', '.deploy.patroni.yaml'], capture_output=True, check=True).stdout
                subprocess.run(['tar', '-x', '-C', directory], input=archive, check=True)
                docker('cp', str(Path(directory) / '.deploy.patroni.yaml'), f'{RUNNER}:/drill/deploy-old.yaml')
                old = Path(directory) / 'docker/patroni'
                for tag, dockerfile in OLD_IMAGES.items():
                    docker('build', '-t', tag, '-f', str(old / dockerfile), str(old), timeout_seconds=1800)
                docker('cp', str(old), f'{RUNNER}:/drill/patroni-old')
            drill('up', 'old', timeout_seconds=1800)
            scenarios = ['upgrade', *scenarios]
        else:
            drill('up', timeout_seconds=1800)
        try:
            cls.results = json.loads(drill(*scenarios).strip().splitlines()[-1])
        except RuntimeError:
            progress = subprocess.run(['docker', 'exec', RUNNER, 'cat', '/drill/upgrade-progress.json'], capture_output=True, text=True)
            print('upgrade progress before the failure', progress.stdout)
            raise
        print(json.dumps(cls.results, ensure_ascii=False))

    def scenario(self, name):
        if name not in self.results:
            self.skipTest(f'{name} 未在 PATRONI_FLEET_SCENARIOS 里')
        return self.results[name]

    def test_nofailover(self):
        result = self.scenario('nofailover')
        self.assertFalse(result['restarted'])
        self.assertIs(result['tags']['nofailover'], True)
        self.assertNotIn(result['new'], (result['old'], result['target']))
        self.assertGreater(result['checks'], 0)
        self.assertTrue(result['replica_only'])
        self.assertNotIn('nofailover', result['restored_tags'])

    def test_live_release(self):
        result = self.scenario('live_release')
        self.assertEqual(len(result['versions']), 6)
        for previous, current in zip(result['versions'], result['versions'][1:]):
            self.assertNotEqual(previous, current)
        self.assertEqual(len(set(result['processes'])), 1)
        self.assertEqual(result['held']['cut'], 0)
        for sample in result['samples'].values():
            self.assertGreater(sample['attempts'], 0)
            self.assertEqual(sample['failures'], 0, sample)

    def test_failed_release(self):
        result = self.scenario('failed_release')
        self.assertNotEqual(result['exit'], 0)
        self.assertIn('仍在跑上一版', result['message'])
        self.assertTrue(30000 <= result['rollback_ms'] < 33000, result)
        self.assertEqual(result['failed'][1:], [result['previous']] * 2)
        self.assertNotEqual(result['failed'][0], result['previous'])
        self.assertEqual(result['retry_exit'], 0)
        self.assertEqual(result['after'], [result['failed'][0]] * 3)
        self.assertEqual(len(set(result['processes'])), 1)
        self.assertEqual(result['samples']['write']['failures'], 0)

    def test_rejected_key(self):
        result = self.scenario('rejected_key')
        self.assertNotEqual(result['exit'], 0)
        self.assertEqual(result['rejections'], 1)
        self.assertNotEqual(result['failed'][0], result['previous'])
        self.assertEqual(result['failed'][1:], [result['previous']] * 2)
        self.assertEqual(len(set(result['processes'])), 1)

    def test_clock_jump(self):
        result = self.scenario('clock_jump')
        self.assertNotEqual(*result['managers'])
        self.assertEqual(*result['processes'])
        self.assertEqual(result['samples']['write']['failures'], 0)

    def test_paused_stop(self):
        result = self.scenario('paused_stop')
        self.assertEqual(result['exit'], '0')
        self.assertEqual(result['state'], 'shut down in recovery')

    def test_isolated_primary(self):
        result = self.scenario('isolated_primary')
        self.assertLess(result['first_ms'], result['ttl'] * 1000)
        self.assertGreater(result['last_ms'], result['ttl'] * 1000)
        self.assertEqual(len(result['elected']), 1)
        self.assertTrue(result['leader_reply'], result)
        self.assertTrue(result['demoted_after_reply'], result)

    def test_lagging_release(self):
        result = self.scenario('lagging_release')
        self.assertGreater(min(result['lag'], result['remaining']), result['maximum'])
        self.assertEqual(result['exit'], 0)
        self.assertNotEqual(result['before'][1], result['after'][1])
        self.assertEqual(len(set(result['after'])), 1)

    def test_rejected_restart(self):
        result = self.scenario('rejected_restart')
        self.assertNotEqual(result['exit'], 0)
        self.assertNotEqual(result['failed'][0], result['previous'])
        self.assertEqual(result['starts'], [result['previous']])
        self.assertEqual(result['after'], result['failed'])
        self.assertLess(result['startup_ms'], 30000)

    def test_upgrade_from_running_version(self):
        """旧版升新版(进度稿 §4):部署钩子在动容器之前拦住错误子网;每台库容器重建后在成员登记有效期(30 秒)内重新登记、
        登记不中断,复制追平;升级原主库那台时其它入口(已是新版)0 次重载;切主不引起任何入口重载;
        升级后本机入口的连接来源是入口容器地址,在加固后的连接名单下放行;新版库容器停库按编排文件的停止等待时间、正常关完。
        旧库容器的停止等待时间由旧版编排文件决定(docker 默认 10 秒),它关没关完只报数、不作判据。"""
        result = self.scenario('upgrade')
        print('upgrade', json.dumps(result, ensure_ascii=False))
        refusal = result['hook_refusal']
        self.assertNotEqual(refusal['exit'], 0, refusal)
        self.assertEqual(refusal['database_after'], refusal['database_before'])
        self.assertEqual(refusal['database_after']['status'], 'running')
        upgrades = [step for step in result['steps'] if step['machine'] != 'switchover']
        for step in upgrades:
            with self.subTest(machine=step['machine']):
                self.assertTrue(step['registered_within_ttl'], {key: step[key] for key in ('stopped_to_registered_ms', 'member_unregistered_after_stop_ms')})
                self.assertIsNotNone(step['stopped_to_caught_up_ms'])
        # 升级从库期间,其它机器经写口的写入(新连接与写池长连接)失败 0 次
        for step in upgrades[:-1]:
            for kind in ('write_new', 'write_pool'):
                failures = {machine: row['failures'] for machine, row in step[kind].items() if machine != step['machine']}
                with self.subTest(machine=step['machine'], kind=kind):
                    self.assertEqual(failures, dict.fromkeys(failures, 0), step[kind])
        self.assertEqual({machine: changes for machine, changes in upgrades[-1]['entry_reloads_ms'].items() if changes}, {})
        switchover = next(step for step in result['steps'] if step['machine'] == 'switchover')
        self.assertTrue(switchover['command_ok'])
        self.assertEqual({machine: changes for machine, changes in switchover['entry_reloads_ms'].items() if changes}, {})
        for machine, row in result['new_local_entry'].items():
            with self.subTest(machine=machine, kind='source'):
                self.assertEqual((row['member'], row['source']), (machine, row['entry_container']))
        self.assertEqual((result['primary_container_stop']['stop_timeout'], result['primary_container_stop']['exit_code']), ('120', '0'),
                         result['primary_container_stop'])

    def test_primary_process_dead_restores_local_reads_within_five_seconds(self):
        result = self.scenario('primary_process_dead')
        self.assertIsNotNone(result['own']['first_read_ms'], result['evidence'])
        self.assertLessEqual(result['own']['first_read_ms'], 5000)
        self.assertTrue(all(row['failures'] == 0 for row in result['others'].values()), result['others'])

    def test_local_replica_unfit_then_back(self):
        """落后按主库每 10 秒登记一次的位置判断。恢复后回本机，保留备用成员上的旧连接。"""
        for case in self.scenario('local_replica')['cases']:
            with self.subTest(case=case['case']):
                self.assertIsNotNone(case['left_local_after_ms'])
                lag = (case['detail'] or {}).get('lag_crossed_threshold_ms')
                limit_ms = CONTAINER_DOWN_MS if case['case'] == 'stop_local_replica_container' else 5000 if lag is None else 15000
                self.assertLessEqual(case['left_local_after_ms'] - (lag or 0), limit_ms)
                self.assertTrue(all(cut is not None and cut - (lag or 0) <= limit_ms for cut in case['held_local_cut_ms']))
                self.assertIsNotNone(case['back_to_local_after_restore_ms'])
                self.assertEqual(case['held_backup_cut_after_recovery'], 0)

    def assert_no_reload(self, entries):
        for machine, row in entries.items():
            with self.subTest(machine=machine, kind='reload'):
                self.assertEqual((row['reloads'], row['pid_changed']), (0, False), row)

    def test_member_changes_preserve_other_connections(self):
        result = self.scenario('members_change')
        for phase in ('lost', 'back', 'added', 'changed', 'removed'):
            with self.subTest(phase=phase):
                self.assert_no_reload(result[phase]['entries'])
                held = result[phase]['held_cut']
                self.assertEqual(sum(row['held'] for row in held.values()), 100)
                for name, row in held.items():
                    expected = row['held'] if phase == 'lost' and name == result['member'] else 0
                    self.assertEqual(row['cut'], expected, (name, row))
                self.assertLess(result[phase]['entry_memory_after'][1], 256 * 1024 * 1024)
        for groups in result['back']['backends_after_back'].values():
            self.assertEqual(groups, {'pg_read': 'UP'})
        for phase in ('added', 'changed', 'removed'):
            for kind in ('read', 'write'):
                for machine, row in result[phase][kind].items():
                    with self.subTest(phase=phase, machine=machine, kind=kind):
                        self.assertGreater(row['attempts'], 0)
                        self.assertEqual(row['failures'], 0, row)

    def test_entry_starts_without_the_local_database_container(self):
        result = self.scenario('entry_without_local_db')
        self.assertTrue(result['registered_when_entry_restarted'], result)
        self.assertEqual(result['restarted']['ha_running'], 'true')
        self.assertIsNotNone(result['restarted']['entry_ready_ms'])
        self.assertEqual(result['restarted']['local_backends'], {'pg_read': 'DOWN'})
        self.assert_no_reload(result['entries'])

    def test_primary_container_down_keeps_replica_reads(self):
        result = self.scenario('primary_container_down')
        self.assertLessEqual(result['own']['first_other_member_ms'], CONTAINER_DOWN_MS)
        self.assertTrue(all(row['failures'] == 0 for row in result['others'].values()), result['others'])

    def assert_switch_cycles(self, result, old_primary_window_ms):
        self.assertTrue(result['cycles'])
        for number, cycle in enumerate(result['cycles'], 1):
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
        """计划切主时，非旧主机器读口 0 失败，旧主机器的失败只在切换后 5 秒内。写入不落从库，从库上没有没标「读」的客户连接。"""
        self.assert_switch_cycles(result := self.scenario('switchovers'), 5000)
        # 写口新连接每 100 毫秒一次,失败次数约等于失败时长。判据:旧主机器每次切换的失败次数不超过其余机器的最大值加 5
        # (旧主机器的本机成员走库容器地址,停库时连接立刻被拒、换一台重试,与其余机器同量级)。
        failures = {'old': [], 'others': []}
        for cycle in result['cycles']:
            self.assertTrue(cycle['command_ok'])
            for kind in ('write_new', 'write_pool'):
                for row in cycle[kind].values():
                    self.assertIsNotNone(row['writable_ms'], row)
                    self.assertLessEqual(row['writable_ms'], 3000, row)
            for machine, row in cycle['write_new'].items():
                failures['old' if machine == cycle['old'] else 'others'].append(row['failures'])
        print('write_new failures per cycle', json.dumps({key: sorted(value) for key, value in failures.items()}))
        self.assertLessEqual(max(failures['old']), max(failures['others']) + 5, failures)

    def test_forced_failovers(self):
        """主库那台突然失联时，其余机器同样的判据(失联那台本身连不上,不计)。失联成员掉出登记与接回都不引起任何入口重载。"""
        result = self.scenario('forced_failovers')
        for cycle in result['cycles']:
            self.assertIsNotNone(cycle['elected_ms'], cycle)
            self.assertIsNotNone(cycle['unregistered_ms'], cycle)
            self.assert_no_reload(cycle['entries'])
            cycle['read'] = {machine: row for machine, row in cycle['read'].items() if machine != cycle['old']}
            for kind in ('write_new', 'write_pool'):
                cycle[kind] = {machine: row for machine, row in cycle[kind].items() if machine != cycle['old']}
        self.assert_switch_cycles(result, 5000)

    def test_voters_down_keeps_reads_and_writes(self):
        result = self.scenario('voters_down')
        for port in ('read', 'write'):
            for machine, row in result[port].items():
                with self.subTest(machine=machine, port=port):
                    self.assertGreater(row['attempts'], 0, row)
                    self.assertEqual(row['failures'], 0, row)

    def test_transaction_partition(self):
        short, long = self.scenario('transaction_partition')['cases']
        for row in short['transactions']:
            self.assertEqual((row['state'], row['value'], row['unlocked_ms']), ('committed', 'committed', None), row)
        for row in long['transactions']:
            self.assertEqual(row['state'], 'disconnected', row)
            self.assertNotEqual(row['value'], 'committed', row)
            self.assertIsNotNone(row['unlocked_ms'], row)
            self.assertLessEqual(max(row['unlocked_ms'], row['client_ms']), 60000, row)

    def test_local_rebuild_moves_reads(self):
        result = self.scenario('local_rebuild')
        self.assertIsNotNone(result['first_other_member_ms'])
        self.assertLessEqual(result['first_other_member_ms'], 5000)

    def test_new_replica_while_paused_leaves_the_primary_alone(self):
        """自动切换暂停时加一台空的、不投票的机器:发起重拷才拷,拷贝限速,拷完跟上;主库不换不重启,别的机器写入 0 失败。"""
        result = self.scenario('new_replica_while_paused')
        self.assertTrue(result['waits_for_the_copy_command'], result)
        self.assertTrue(result['copy_requested'] and result['copy_limited'] and result['copy_compressed'], result)
        self.assertEqual(result['state'], 'streaming', result)
        self.assertLess(result['leader_sent_bytes_per_second_avg'], 40 * 1024 * 1024, result)  # 限速 25 兆，余量给复制流量
        self.assertEqual((result['leader_after'], result['primary_restarted']), ([result['leader']], False), result)
        self.assertTrue(all(row['attempts'] > 0 and row['failures'] == 0 for row in result['writes'].values()), result['writes'])
        self.assertTrue(all(backends == {'pg_read': 'UP'} for backends in result['entries'].values()), result['entries'])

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
                self.assertEqual(row['postgres_lines_from_entries'], 0)
