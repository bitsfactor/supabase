"""发布容器。只把检验过的完整目录交给看护。"""
from contextlib import ExitStack
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

import yaml

from render import render_configuration
from supervise import ACCEPTED, CURRENT, LIFETIME, LOCAL, RELEASES, TAKEOVER_SECONDS, probe, select_version


def assemble(directory, environment):
    shutil.copytree('/bundle', directory, dirs_exist_ok=True)
    directory.chmod(0o750)
    shutil.chown(directory, group='postgres')
    configuration = render_configuration(Path('/opt/patroni.yml').read_text(), environment)
    (directory / 'patroni.yml').write_text(configuration)
    (directory / 'root-key').write_text(environment.get('PT_PGSODIUM_ROOT_KEY', ''))
    (directory / 'tls').mkdir()
    (directory / 'tls').chmod(0o755)
    for name in ('ca.crt', 'node.crt', 'node.key'):
        shutil.copyfile(Path('/tls') / name, directory / 'tls' / name)
    for path in [directory / 'patroni.yml', *(directory / 'tls').iterdir()]:
        shutil.chown(path, 'postgres', 'postgres')
        path.chmod(0o600)
    digest = hashlib.sha256()
    for path in sorted(directory.rglob('*')):
        if path.is_file():
            digest.update(str(path.relative_to(directory)).encode() + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def check_start(configuration, environment, scratch):
    # 发布容器没有数据卷。用独立的本地投票机启动同一条命令，禁止初始化数据库。
    configuration.pop('bootstrap')
    configuration['etcd3'] = {'host': '127.0.0.1:2379'}
    scratch.chmod(0o711)
    (scratch / 'patroni.yml').write_text(yaml.safe_dump(configuration))
    shutil.chown(scratch / 'patroni.yml', 'postgres')
    with ExitStack() as processes:
        voter = processes.enter_context(subprocess.Popen(
            ['etcd', f'--data-dir={scratch}/check.etcd', '--log-level=error']))
        processes.callback(voter.terminate)
        manager = processes.enter_context(subprocess.Popen(
            ['gosu', 'postgres', LOCAL / 'entrypoint.sh'], cwd=scratch, env=environment))
        processes.callback(manager.kill)
        for _ in range(60):
            if manager.poll() is not None or voter.poll() is not None:
                raise SystemExit('candidate failed to start')
            failure = probe(environment['PT_REST_LISTEN_PORT'], 'liveness')
            if failure is None:
                return
            time.sleep(0.2)
        raise SystemExit(f'candidate not live: {failure}')


def verify(directory):
    select_version(LOCAL, directory)
    environment = dict(os.environ, PYTHONPATH=str(LOCAL / 'lib'))
    # 首次组建时，投票机与发布容器并行启动。
    for _ in range(10):
        result = subprocess.run(['gosu', 'postgres', '/usr/bin/python3', 'dcs_initialized.py'],
                                cwd=directory, env=environment)
        if result.returncode == 0:
            break
        time.sleep(1)
    else:
        raise SystemExit('candidate cannot read registration')
    subprocess.run(['gosu', 'postgres', LOCAL / 'bin/patroni', '--validate-config', 'patroni.yml'],
                   cwd=directory, env=environment, check=True, timeout=20)
    with tempfile.TemporaryDirectory() as scratch:
        check_start(yaml.safe_load((directory / 'patroni.yml').read_text()), environment, Path(scratch))


def wait_for_takeover(target):
    # 给看护发现指针变化和退回留出时间。无看护时，库容器正等发布退出才能启动。
    with LIFETIME.open('a') as lifetime:
        try:
            fcntl.flock(lifetime, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            for _ in range(TAKEOVER_SECONDS + 5):
                if ACCEPTED.resolve() == target:
                    return
                time.sleep(1)
            raise SystemExit(f'{target.name} 未接管，仍在跑上一版 {ACCEPTED.resolve().name}')
        print('看护尚未启动，版本已就绪')


def publish():
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=RELEASES, prefix='.candidate-') as temporary:
        directory = Path(temporary) / 'version'
        name = assemble(directory, dict(os.environ))
        Path(temporary).chmod(0o711)
        verify(directory)
        target = RELEASES / name
        if not target.exists():
            directory.rename(target)
        os.utime(target)
        # 内容目录可复用。每次发布的链接名独立，重启和文件编号复用都不影响判断。
        previous = os.readlink(CURRENT) if CURRENT.is_symlink() else None
        publication = RELEASES / f'.publication-{uuid.uuid4()}'
        publication.symlink_to(name)
        select_version(CURRENT, publication.name)
        if previous and previous.startswith('.publication-'):
            (RELEASES / previous).unlink()
        print(f'published {name}')
        protected = {target, ACCEPTED.resolve()}
        versions = sorted((path for path in RELEASES.iterdir() if len(path.name) == 64 and path.is_dir()),
                          key=lambda path: path.stat().st_mtime_ns)
        removable = [path for path in versions if path not in protected]
        for path in removable[:max(0, len(versions) - 3)]:
            shutil.rmtree(path)
        wait_for_takeover(target)


if __name__ == '__main__':
    publish()
