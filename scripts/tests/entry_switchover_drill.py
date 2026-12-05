"""库入口切主演练的容器内部分:三个假库成员 + 持续建连的客户端 + 按实测时间线切主。

由 test_entry_switchover.py 放进容器运行,与真实 HAProxy 共用网络命名空间;结果以一行 JSON 写到标准输出。
假成员:库端口(接受连接即回一行自己的名字,一直保持到对端关闭)+ /primary 检查口(主 200,其它 503)。
库端口上只建连、不发启动包的连接(入口读口检查的头一步)不算会话,也不算落到从库。
每轮切主按 Patroni 计划切换的顺序与 2026-12-05 线上时间线重放:旧主关库(检查口仍答主)→ 0.5 秒后放下主身份
→ 新主成为主 → 入口判旧主下线
→ 1.18 秒后旧主以从库身份重新开放库端口 → 入口判新主上线 → 静置后核对。
"""
import csv
import io
import json
import os
import random
import socket
import threading
import time

ENTRY_PORT = 5000
STATS_PORT = 9999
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
        check = socket.create_server(('127.0.0.1', check_port), reuse_port=True)
        threading.Thread(target=self.serve_checks, args=(check,), daemon=True).start()

    def serve_checks(self, check):
        while True:
            connection, _ = check.accept()
            with connection:
                connection.settimeout(2)
                try:
                    connection.recv(4096)
                    status = '200 OK' if self.primary else '503 Service Unavailable'
                    connection.sendall(f'HTTP/1.0 {status}\r\nContent-Length: 0\r\n\r\n'.encode())
                except OSError:
                    continue

    def start(self, primary):
        with self.lock:
            self.primary = primary
            self.listener = socket.create_server(('127.0.0.1', self.port), backlog=512, reuse_port=True)
            threading.Thread(target=self.accept_sessions, args=(self.listener,), daemon=True).start()

    def stop(self):
        """关库:库端口关闭、已有会话全部断开;检查口仍按原身份回答(Patroni 关完库才放下主身份)。"""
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
    return {row['svname']: row['status'] for row in rows if row['pxname'] == 'pg_primary'}


def wait_for_state(name, status, timeout_seconds=15):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if entry_states().get(name, '').startswith(status):
                return time.monotonic()
        except OSError:
            continue
        time.sleep(0.02)
    raise TimeoutError(f'{name} not {status}')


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


def main():
    cycles = int(os.environ.get('DRILL_CYCLES', '20'))
    members = [Member(*item) for item in MEMBERS]
    for index, member in enumerate(members):
        member.start(primary=index == 0)
    wait_for_state('m1', 'UP', timeout_seconds=30)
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
        new.promote()
        old_down = wait_for_state(old.name, 'DOWN')
        time.sleep(REOPEN_AFTER_DOWN_SECONDS)
        old.start(primary=False)
        new_up = wait_for_state(new.name, 'UP')
        time.sleep(SETTLE_SECONDS)
        with load.lock:
            window = [dict(item) for item in load.attempts if switched <= item['started'] <= new_up]
        results.append({
            'old': old.name, 'new': new.name,
            'old_down_after_ms': round((old_down - switched) * 1000),
            'new_up_after_ms': round((new_up - switched) * 1000),
            'replica_accepts': sum(member.replica_accepts for member in members) - accepts_before,
            'replica_residue': sum(member.replica_residue() for member in members),
            'window_attempts': len(window),
            'window_rejected_ms': sorted(round((item['ended'] - item['started']) * 1000)
                                         for item in window if item['ended'] and item['landed'] is None),
            'window_unfinished': sum(1 for item in window if item['ended'] is None),
            'window_landed': sorted({item['landed'] for item in window if item['landed']}),
        })
    load.running = False
    print(json.dumps({'cycles': results}), flush=True)


if __name__ == '__main__':
    main()
