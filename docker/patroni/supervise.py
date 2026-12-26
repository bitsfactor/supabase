"""数据库容器的 1 号进程。只在停止容器时正常结束管理程序。"""
import fcntl
import http.client
import os
from pathlib import Path
import shutil
import signal
import ssl
import subprocess
import threading
import time
import urllib.request

RELEASES = Path('/releases')
CURRENT = RELEASES / 'current'
ACCEPTED = RELEASES / 'accepted'
REJECTED = RELEASES / 'rejected'
LOCAL = Path('/etc/patroni')
LIFETIME = RELEASES / '.supervisor'
TAKEOVER_SECONDS = 30


def select_version(link, version):
    pending = link.with_suffix('.next')
    pending.unlink(missing_ok=True)
    pending.symlink_to(version)
    pending.replace(link)


def probe(port, path):
    try:
        context = ssl.create_default_context(cafile=str(LOCAL / 'tls/ca.crt'))
        context.load_cert_chain(LOCAL / 'tls/node.crt', LOCAL / 'tls/node.key')
        with urllib.request.urlopen(f'https://localhost:{port}/{path}', context=context, timeout=1) as response:
            return None if response.status == 200 else response.reason
    except (OSError, http.client.HTTPException) as error:
        return str(error)


def reap(process):
    # 数据库是 1 号进程的子进程。关库时管理程序也在等它消失。
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return None
        if not pid:
            return process
        if process and pid == process.pid:
            print(f'manager {pid} exited: {status}')
            process = None


def database_running():
    return subprocess.run(['gosu', 'postgres', 'pg_ctl', 'status'], stdout=subprocess.DEVNULL).returncode == 0


def stop_database(process):
    if process and process.poll() is None:
        process.terminate()
        while reap(process):
            time.sleep(0.1)
    if database_running():
        subprocess.run(['gosu', 'postgres', 'pg_ctl', '-m', 'fast', '-w', '-t', '115', 'stop'], check=True)


def supervise(stopping, clock):
    data = Path(os.environ['PGDATA'])
    data.mkdir(exist_ok=True, parents=True)
    shutil.chown(data, 'postgres', 'postgres')
    data.chmod(0o700)
    for directory in (Path('/var/run/postgresql'), Path('/var/log/patroni')):
        directory.mkdir(exist_ok=True)
        shutil.chown(directory, 'postgres', 'postgres')
    Path('/var/run/postgresql').chmod(0o3775)
    process = version = None
    while not stopping.is_set():
        process = reap(process)
        publication = os.readlink(CURRENT)
        accepted = ACCEPTED.resolve() if ACCEPTED.exists() else None
        if REJECTED.is_symlink() and os.readlink(REJECTED) == publication:
            target = accepted
        else:
            try:
                target = (RELEASES / publication).resolve(strict=True)
            except FileNotFoundError:
                # 新一次发布刚清理了旧链接，重新读 current。
                if publication != os.readlink(CURRENT):
                    continue
                raise
        if version != target:
            key = (target / 'root-key').read_text()
            result = subprocess.run(['/opt/pgsodium-key.sh'], env=dict(os.environ, PT_PGSODIUM_ROOT_KEY=key))
            if result.returncode:
                if version is None or accepted == target:
                    result.check_returncode()
                select_version(REJECTED, publication)
                print(f'{target.name} root key rejected, rollback to {accepted.name}')
                continue
            if process:
                process.kill()
                process.wait()
                process = None
            # 平台命令、解释器和证书都跟着实际运行的版本走。
            select_version(LOCAL, target)
            if version is None:
                select_version(ACCEPTED, target.name)
                accepted = target
            version = target
            deadline_ns = clock() + TAKEOVER_SECONDS * 1_000_000_000
            print(f'starting {version.name}')
        if not process:
            process = subprocess.Popen(['gosu', 'postgres', './entrypoint.sh'], cwd=version)

        if accepted != version:
            failure = probe(os.environ['PT_REST_LISTEN_PORT'], 'health' if database_running() else 'liveness')
            if failure is None and process.poll() is None:
                select_version(ACCEPTED, version.name)
                print(f'manager {process.pid} ready on {version.name}')
            elif clock() >= deadline_ns:
                select_version(REJECTED, publication)
                print(f'{version.name} failed takeover ({failure}), rollback to {accepted.name}')
                continue
        stopping.wait(1)
    stop_database(process)


if __name__ == '__main__':
    stopping = threading.Event()
    for command in (signal.SIGINT, signal.SIGTERM):
        signal.signal(command, lambda *_: stopping.set())
    with LIFETIME.open('a') as lifetime:
        fcntl.flock(lifetime, fcntl.LOCK_EX)
        supervise(stopping, time.monotonic_ns)
