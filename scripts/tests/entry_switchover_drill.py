"""真实写入口持续接收新连接。仅收到启动包才计作客户会话。
成员先拿锁再提升，旧主按实测间隔以从库身份重新开放端口。
"""
from base64 import b64encode
import csv
from http.client import HTTPSConnection
import io
import json
import os
import random
import socket
import ssl
import threading
import time

ENTRY_PORT = 5000
STATS_PORT = 9991
MEMBERS = [('m1', 15431, 18001), ('m2', 15432, 18002), ('m3', 15433, 18003)]
STALE_PRIMARY_SECONDS = 0.5
REOPEN_AFTER_DOWN_SECONDS = 1.18
SETTLE_SECONDS = 3.5
WORKERS = 32


class Member:
    def __init__(self, name, port, check_port):
        self.name = name
        self.port = port
        self.check_port = check_port
        self.lock = threading.Lock()
        self.primary = False
        self.listener = None
        self.sessions = set()
        self.started = set()
        self.replica_accepts = 0

    def start(self, primary):
        with self.lock:
            self.primary = primary
            self.listener = socket.create_server(('127.0.0.1', self.port), backlog=512, reuse_port=True)
            threading.Thread(target=self.accept_sessions, args=(self.listener,), daemon=True).start()

    def stop(self):
        """关库后才放下主身份。"""
        with self.lock:
            listener, self.listener = self.listener, None
            sessions, self.sessions = self.sessions, set()
            self.started = set()
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        for session in sessions:
            close_quietly(session)

    def promote(self):
        with self.lock:
            self.primary = True

    def demote(self):
        with self.lock:
            self.primary = False

    def accept_sessions(self, listener):
        while True:
            try:
                session, _ = listener.accept()
            except OSError:
                return
            with self.lock:
                if listener is not self.listener:
                    close_quietly(session)
                    return
                replica = not self.primary
                self.sessions.add(session)
            threading.Thread(target=self.hold_session, args=(session, replica), daemon=True).start()

    def hold_session(self, session, replica):
        """接受时不是主的成员,收到启动包才记一次落到从库。"""
        try:
            session.sendall(self.name.encode() + b'\n')
            if session.recv(1024):
                with self.lock:
                    if session in self.sessions:
                        self.started.add(session)
                        if replica:
                            self.replica_accepts += 1
                while session.recv(1024):
                    continue
        except OSError:
            pass
        session.close()
        with self.lock:
            self.sessions.discard(session)
            self.started.discard(session)

    def replica_residue(self):
        """非主成员上仍连着的会话数;核对后断开,使每轮互不影响。"""
        with self.lock:
            if self.primary:
                return 0
            sessions, self.sessions = self.sessions, set()
            started, self.started = self.started, set()
        for session in sessions:
            close_quietly(session)
        return len(started)


def close_quietly(session):
    try:
        session.shutdown(socket.SHUT_RDWR)
    except OSError:
        session.close()
        return
    session.close()


def entry_states():
    with socket.create_connection(('127.0.0.1', STATS_PORT), timeout=2) as stats:
        stats.sendall(b'show stat\n')
        content = b''
        while chunk := stats.recv(65536):
            content += chunk
    rows = csv.DictReader(io.StringIO(content.decode().lstrip('# ')))
    names = {f'127.0.0.1:{port}': name for name, port, _ in MEMBERS}
    return next((names.get(row['addr']) for row in rows if row['pxname'] == 'pg_primary'
                 and row['svname'] == 'writer' and row['status'] == 'no check'), None)


def register(key, value):
    context = ssl.create_default_context(cafile='/tls/ca.crt')
    context.load_cert_chain('/tls/node.crt', '/tls/node.key')
    connection = HTTPSConnection('127.0.0.1:2379', context=context, timeout=2)
    body = {'key': b64encode(f'/one/supabase-main/{key}'.encode()).decode(), 'value': b64encode(value.encode()).decode()}
    connection.request('POST', '/v3/kv/put', json.dumps(body), {'Content-Type': 'application/json'})
    if connection.getresponse().status != 200:
        raise RuntimeError('registration failed')
    connection.close()


def wait_for_state(name, timeout_seconds=15):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if entry_states() == name:
                return time.monotonic()
        except OSError:
            continue
        time.sleep(0.02)
    raise TimeoutError(f'{name} not active')


class Load:
    """连接池式客户端:一半一直握着连接直到被断开,一半随机握 0.2-1 秒后主动换新;断开或失败后随机 0.05-2 秒重连。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.attempts = []
        self.running = True
        for index in range(WORKERS):
            threading.Thread(target=self.work, args=(random.Random(index), index % 2 == 0), daemon=True).start()

    def work(self, generator, holds_until_closed):
        while self.running:
            attempt = {'started': time.monotonic(), 'ended': None, 'landed': None}
            with self.lock:
                self.attempts.append(attempt)
            landed = None
            try:
                client = socket.create_connection(('127.0.0.1', ENTRY_PORT), timeout=10)
                client.settimeout(10)
                # 与库客户端一样先发启动包:入口缓冲里有待转发数据时,判下线的清场不会中止正在等重试的连接。
                client.sendall(b'startup\n')
                landed = client.makefile('rb').readline().decode().strip() or None
            except OSError:
                client = None
            attempt.update(ended=time.monotonic(), landed=landed)
            if landed is not None:
                client.settimeout(None if holds_until_closed else generator.uniform(0.2, 1.0))
                try:
                    while client.recv(1024):
                        continue
                except OSError:
                    pass
            if client:
                client.close()
            time.sleep(generator.uniform(0.05, 2.0))


def pending_connection():
    """填满旧主的接收队列,让已发启动包的客户停在入口到旧主的建连阶段。"""
    old, new = (Member(*item) for item in MEMBERS[:2])
    wait_for_state(old.name, timeout_seconds=30)
    register('leader', 'incomplete')
    time.sleep(2)
    if entry_states() != old.name:
        raise AssertionError('incomplete leader replaced the last writer')
    register('leader', old.name)
    with socket.create_server(('127.0.0.1', old.port), backlog=0, reuse_port=True) as listener:
        with socket.create_connection(listener.getsockname(), timeout=2), socket.create_connection(('127.0.0.1', ENTRY_PORT), timeout=15) as client:
            client.sendall(b'startup\n')
            time.sleep(0.1)
            switched = time.monotonic()
            register('leader', new.name)
            wait_for_state(new.name, 3)
            # 恢复旧端口,让任何还指向旧地址的重试都能被观察到。
            listener.close()
            old.start(primary=False)
            new.start(primary=True)
            landed = client.makefile('rb').readline().decode().strip()
            elapsed_ms = round((time.monotonic() - switched) * 1000)
            if landed not in ('', new.name) or old.replica_accepts:
                raise AssertionError(f'pending connection landed on {landed}')
            old.stop()
            new.stop()
    register('leader', old.name)
    return elapsed_ms, landed


def main():
    cycles = int(os.environ.get('DRILL_CYCLES', '20'))
    # 空登记、缺字段和坏地址均不得妨碍另一台接手。
    register('members/empty', '')
    register('members/incomplete', '{"role":"replica"}')
    register('members/invalid', '{"role":"replica","conn_url":"postgres://invalid:5432","api_url":"https://127.0.0.1:8008"}')
    pending_ms, landed = pending_connection()
    members = [Member(*item) for item in MEMBERS]
    for index, member in enumerate(members):
        member.start(primary=index == 0)
    wait_for_state('m1', timeout_seconds=30)
    load = Load()
    time.sleep(2)
    results = []
    for cycle in range(cycles):
        old, new = members[cycle % 3], members[(cycle + 1) % 3]
        accepts_before = sum(member.replica_accepts for member in members)
        switched = time.monotonic()
        old.stop()
        time.sleep(STALE_PRIMARY_SECONDS)
        old.demote()
        time.sleep(0.09)
        registration = {'conn_url': f'postgres://127.0.0.1:{new.port}', 'api_url': f'https://127.0.0.1:{new.check_port}'}
        register(f'members/{new.name}', json.dumps({**registration, 'role': 'replica'}))
        register('leader', new.name)
        wait_for_state(None, 3)
        new.promote()
        promoted = time.monotonic()
        register(f'members/{new.name}', json.dumps({**registration, 'role': 'primary'}))
        new_up = wait_for_state(new.name, 3)
        time.sleep(REOPEN_AFTER_DOWN_SECONDS)
        old.start(primary=False)
        time.sleep(SETTLE_SECONDS)
        with load.lock:
            window = [dict(item) for item in load.attempts if switched <= item['started'] <= new_up]
        results.append({
            'old': old.name, 'new': new.name,
            'new_up_after_ms': round((new_up - promoted) * 1000),
            'replica_accepts': sum(member.replica_accepts for member in members) - accepts_before,
            'replica_residue': sum(member.replica_residue() for member in members),
            'window_attempts': len(window),
            'window_rejected_ms': sorted(round((item['ended'] - item['started']) * 1000)
                                         for item in window if item['ended'] and item['landed'] is None),
            'window_unfinished': sum(1 for item in window if item['ended'] is None),
            'window_landed': sorted({item['landed'] for item in window if item['landed']}),
        })
    load.running = False
    print(json.dumps({'cycles': results, 'pending_ms': pending_ms, 'pending_target': landed}), flush=True)


if __name__ == '__main__':
    main()
