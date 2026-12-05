"""库入口切主演练:真实 HAProxy 2.8 跑本仓入口模板,循环切主 20 次,没有一条连接落到非主成员。

需要本机 docker(haproxy:2.8-alpine、python:3.13-alpine),约两分半钟,默认跳过;运行:
PATRONI_ENTRY_DRILL=1 python3 -m unittest -v scripts.tests.test_entry_switchover
容器只用下面两个固定名字,开始前和结束后按名字删除,不动其它 docker 对象。
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PATRONI = ROOT / 'docker/patroni'
DRILL = Path(__file__).with_name('entry_switchover_drill.py')
BACKEND_CONTAINER = 'entry-drill-backend'
ENTRY_CONTAINER = 'entry-drill-haproxy'
MEMBERS = [('m1', 15431, 18001), ('m2', 15432, 18002), ('m3', 15433, 18003)]
CYCLES = 20


def entry_configuration():
    """按入口脚本的做法展开模板;只去掉检查口的证书项(假成员不带 TLS),另开一个本机统计口供演练读状态。"""
    template = (PATRONI / 'confd/templates/haproxy.tmpl').read_text()
    servers = ''.join(f'    server {name} 127.0.0.1:{port} check port {check}\n' for name, port, check in MEMBERS)
    configuration = re.sub(r'# BEGIN-SERVERS.*?# END-SERVERS\n', lambda _: servers, template, flags=re.S)
    configuration = re.sub(r'\{\{if getenv "ENTRY_BACKUP"\}\}.*?\{\{end\}\}\n', '', configuration, flags=re.S)
    configuration = configuration.replace('{{getenv "ENTRY_PORT"}}', '5000')
    configuration = configuration.replace(' check-ssl verify required ca-file /tls/ca.crt crt /tls/node.pem', '')
    configuration = configuration.replace('global\n', 'global\n    stats socket ipv4@127.0.0.1:9999 level admin\n', 1)
    if '{{' in configuration or 'check-ssl' in configuration:
        raise ValueError('entry template changed; update the drill rendering')
    return configuration


def docker(*arguments, timeout_seconds=60):
    return subprocess.run(['docker', *arguments], check=True, capture_output=True, text=True,
                          timeout=timeout_seconds).stdout


def remove_containers():
    subprocess.run(['docker', 'rm', '-f', ENTRY_CONTAINER, BACKEND_CONTAINER], capture_output=True)


@unittest.skipUnless(os.environ.get('PATRONI_ENTRY_DRILL') == '1', '需要本机 docker 的切主演练,设 PATRONI_ENTRY_DRILL=1 运行')
class EntrySwitchoverTests(unittest.TestCase):
    def test_no_connection_reaches_a_non_primary_member_across_switchovers(self):
        specification = importlib.util.spec_from_file_location('entry_startup_state', PATRONI / 'ha-startup-state.py')
        startup_state = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(startup_state)
        configuration = entry_configuration()
        remove_containers()
        self.addCleanup(remove_containers)
        with tempfile.TemporaryDirectory() as directory:
            configuration_path = Path(directory) / 'haproxy.cfg'
            state_path = Path(directory) / 'primary-startup.state'
            configuration_path.write_text(configuration)
            state_path.write_text(startup_state.render_state(configuration))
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
