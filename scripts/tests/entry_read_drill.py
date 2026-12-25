"""库入口读口演练的容器内部分:三个假库成员 + 三台入口(每台的本机成员不同)+ 每台读口每 100 毫秒一次的新连接。

由 test_entry_switchover.py 放进容器运行,与真实 HAProxy 共用网络命名空间;结果以一行 JSON 写到标准输出。
假成员按 Patroni 4.1.1 的 /primary 与 /read-only?lag=<字节> 表现回答:
  /primary:持有主身份 200,否则 503(关库后放下主身份之前仍答 200)。
  /read-only:持有主身份 200;否则库在跑且落后不超过 lag 时 200,其余 503。主库停了从库仍按最后已知位置比,不算落后。
  持有主身份即答 200,与库进程在不在无关(Patroni 4.1.1 patroni/api.py 344–350 行):数据库进程挂了而选主组件仍持有主身份时,
  两个检查地址都继续答可用 —— 演练里即库端口关闭、主身份不放下;读口的检查另连库端口,由这一步判它不合格。
库端口上只建连、不发启动包的连接(读口检查的头一步)不算会话。
入口 k(1..3)的本机成员是 m<k>,写口 5000+10(k-1),读口 5001+10(k-1),统计口 9990+k。
"""
import csv
import io
import json
import os
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, urlsplit

LAG_THRESHOLD_BYTES = int(os.environ.get('DRILL_LAG_BYTES', '16777216'))
MEMBERS = [('m1', 15431, 18001), ('m2', 15432, 18002), ('m3', 15433, 18003)]
ENTRIES = [{'name': f'e{index + 1}', 'local': name, 'read_port': 5001 + 10 * index, 'stats_port': 9991 + index}
           for index, (name, _, _) in enumerate(MEMBERS)]
PROBE_INTERVAL_SECONDS = 0.1
PROBE_TIMEOUT_SECONDS = 4
HELD_PER_ENTRY = 6


class Member:
    def __init__(self, name, port, check_port):
        self.name = name
        self.port = port
        self.lock = threading.Lock()
        self.primary = False
        self.lag_bytes = 0
        self.listener = None
        self.sessions = set()
        self.started = set()
        self.lag_queries = set()
        check = socket.create_server(('127.0.0.1', check_port), reuse_port=True, backlog=128)
        threading.Thread(target=self.serve_checks, args=(check,), daemon=True).start()

    def answer(self, path):
        target = urlsplit(path)
        with self.lock:
            if target.path == '/primary':
                return 200 if self.primary else 503
            if target.path == '/read-only':
                lag = parse_qs(target.query).get('lag')
                if not lag or not lag[0].isdigit():
                    return 400
                self.lag_queries.add(int(lag[0]))
                if self.primary:
                    return 200
                return 200 if self.listener is not None and self.lag_bytes <= int(lag[0]) else 503
        return 404

    def serve_checks(self, check):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain('/tls/node.crt', '/tls/node.key')
        context.load_verify_locations('/tls/ca.crt')
        context.verify_mode = ssl.CERT_REQUIRED
        while True:
            connection, _ = check.accept()
            with context.wrap_socket(connection, server_side=True) as connection:
                connection.settimeout(2)
                try:
                    request = connection.recv(4096).decode(errors='replace').split(' ')
                    status = self.answer(request[1] if len(request) > 1 else '/')
                    connection.sendall(f'HTTP/1.0 {status} X\r\nContent-Length: 0\r\n\r\n'.encode())
                except OSError:
                    continue

    def start(self):
        with self.lock:
            self.listener = socket.create_server(('127.0.0.1', self.port), backlog=1024, reuse_port=True)
            threading.Thread(target=self.accept_sessions, args=(self.listener,), daemon=True).start()

    def stop(self):
        """关库:库端口关闭、已有会话全部断开;主身份由调用方另行放下。"""
        with self.lock:
            listener, self.listener = self.listener, None
            sessions, self.sessions = self.sessions, set()
            self.started = set()
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        for session in sessions:
            close_quietly(session)

    def set(self, **values):
        with self.lock:
            for key, value in values.items():
                setattr(self, key, value)

    def session_count(self):
        with self.lock:
            return len(self.started)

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
                self.sessions.add(session)
            threading.Thread(target=self.hold_session, args=(session,), daemon=True).start()

    def hold_session(self, session):
        try:
            session.sendall(self.name.encode() + b'\n')
            if session.recv(1024):
                with self.lock:
                    if session in self.sessions:
                        self.started.add(session)
                while session.recv(1024):
                    continue
        except OSError:
            pass
        session.close()
        with self.lock:
            self.sessions.discard(session)
            self.started.discard(session)


def close_quietly(session):
    try:
        session.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    session.close()


def connect(port, timeout_seconds=PROBE_TIMEOUT_SECONDS):
    """连一次入口口,返回 (连接, 落到的成员名);失败返回 (None, None)。"""
    try:
        client = socket.create_connection(('127.0.0.1', port), timeout=timeout_seconds)
        client.settimeout(timeout_seconds)
        client.sendall(b'startup\n')
        landed = client.makefile('rb').readline().decode().strip()
    except OSError:
        return None, None
    if not landed:
        client.close()
        return None, None
    return client, landed


def read_states(entry):
    with socket.create_connection(('127.0.0.1', entry['stats_port']), timeout=2) as stats:
        stats.sendall(b'show stat\n')
        content = b''
        while chunk := stats.recv(65536):
            content += chunk
    rows = csv.DictReader(io.StringIO(content.decode().lstrip('# ')))
    names = {f'127.0.0.1:{port}': name for name, port, _ in MEMBERS}
    return {names[row['addr']]: row['status'] for row in rows if row['pxname'] == 'pg_read' and row['addr'] in names}


def wait_until(condition, timeout_seconds=20):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if condition():
                return time.monotonic()
        except OSError:
            pass
        time.sleep(0.05)
    raise TimeoutError('condition never held')


class Probes:
    """每台入口的读口每 100 毫秒新建一次连接,记下时间、落点或失败。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.records = []
        self.running = True
        for entry in ENTRIES:
            threading.Thread(target=self.work, args=(entry,), daemon=True).start()

    def work(self, entry):
        while self.running:
            started = time.monotonic()
            client, landed = connect(entry['read_port'])
            if client:
                client.close()
            with self.lock:
                self.records.append({'entry': entry['name'], 'started': started, 'landed': landed})
            time.sleep(max(0.0, PROBE_INTERVAL_SECONDS - (time.monotonic() - started)))

    def window(self, entry, since, until):
        with self.lock:
            return [item for item in self.records if item['entry'] == entry and since <= item['started'] <= until]


class Held:
    """经读口握住的长连接:记下落点与被掐断的时刻。"""

    def __init__(self, entry, count):
        self.connections = []
        for _ in range(count):
            client, landed = connect(entry['read_port'])
            if client is None:
                raise RuntimeError(f'held connection via {entry["name"]} failed')
            record = {'landed': landed, 'closed': None}
            client.settimeout(None)
            threading.Thread(target=self.watch, args=(client, record), daemon=True).start()
            self.connections.append((client, record))

    @staticmethod
    def watch(client, record):
        try:
            while client.recv(1024):
                continue
        except OSError:
            pass
        record['closed'] = time.monotonic()

    def landed(self):
        return sorted(record['landed'] for _, record in self.connections)

    def open_count(self):
        return sum(1 for _, record in self.connections if record['closed'] is None)

    def closed_after(self, moment):
        return [round((record['closed'] - moment) * 1000) for _, record in self.connections if record['closed']]

    def close(self):
        for client, _ in self.connections:
            close_quietly(client)


def summary(records, local):
    return {'attempts': len(records), 'failures': sum(1 for item in records if item['landed'] is None),
            'landed': {name: sum(1 for item in records if item['landed'] == name) for name in sorted({item['landed'] for item in records if item['landed']})},
            'local': local}


def last_ms(records, predicate, moment):
    """满足条件的最后一次探测相对 moment 的毫秒数;没有则 0。"""
    times = [item['started'] for item in records if predicate(item)]
    return round((max(times) - moment) * 1000) if times else 0


def local_degrades(members, probes, entry, local, degrade, restore):
    """本机成员不合格 → 新连接离开本机、旧连接被掐;本机恢复 → 新连接回本机、备用上的旧连接不掐。"""
    held_local = Held(entry, HELD_PER_ENTRY)
    began = time.monotonic()
    degrade()
    wait_until(lambda: read_states(entry).get(local.name, '').startswith('DOWN'))
    time.sleep(6)
    held_backup = Held(entry, HELD_PER_ENTRY)
    degraded = probes.window(entry['name'], began, time.monotonic())
    recovered_at = time.monotonic()
    restore()
    wait_until(lambda: read_states(entry).get(local.name, '').startswith('UP'))
    time.sleep(6)
    recovered = probes.window(entry['name'], recovered_at, time.monotonic())
    result = {
        'held_local_landed': held_local.landed(),
        'held_local_cut_ms': held_local.closed_after(began),
        'held_local_open': held_local.open_count(),
        'degraded': summary(degraded, local.name),
        'left_local_after_ms': last_ms(degraded, lambda item: item['landed'] in (local.name, None), began),
        'held_backup_landed': held_backup.landed(),
        'held_backup_open_after_recovery': held_backup.open_count(),
        'recovered': summary(recovered, local.name),
        'back_to_local_after_ms': last_ms(recovered, lambda item: item['landed'] != local.name, recovered_at),
    }
    held_local.close()
    held_backup.close()
    return result


def primary_down(members, probes, seconds):
    primary = members[0]
    began = time.monotonic()
    primary.stop()
    primary.set(primary=False)
    time.sleep(seconds)
    ended = time.monotonic()
    result = {}
    for entry in ENTRIES:
        records = probes.window(entry['name'], began, ended)
        result[entry['name']] = {**summary(records, entry['local']),
                                 'failures_after_5s': sum(1 for item in records if item['landed'] is None and item['started'] > began + 5),
                                 'on_stopped_primary_after_ms': last_ms(records, lambda item: item['landed'] in (primary.name, None), began)}
    primary.start()
    primary.set(primary=True)
    for entry in ENTRIES:
        wait_until(lambda entry=entry: read_states(entry).get(entry['local'], '').startswith('UP'))
    return result


def primary_process_dead(members, probes):
    """主库的数据库进程挂了、选主组件仍持有主身份(两个检查地址照答可用):库端口连不上,主库那台的读口照「本机不合格」退走;
    其余机器的读口照常。"""
    primary = next(member for member in members if member.primary)
    entry = next(entry for entry in ENTRIES if entry['local'] == primary.name)
    began = time.monotonic()
    result = local_degrades(members, probes, entry, primary, primary.stop, primary.start)
    ended = time.monotonic()
    result['others'] = {other['name']: summary(probes.window(other['name'], began, ended), other['local'])
                        for other in ENTRIES if other is not entry}
    return result


def switchovers(members, probes, cycles):
    """按 Patroni 计划切换的顺序(与写口演练同一时间线)循环切主;每台读口照常每 100 毫秒新连一次。"""
    results = []
    for cycle in range(cycles):
        old, new = members[cycle % 3], members[(cycle + 1) % 3]
        began = time.monotonic()
        old.stop()
        time.sleep(0.5)
        old.set(primary=False)
        time.sleep(0.09)
        new.set(primary=True)
        time.sleep(2.5)
        old.start()
        old_entry = next(entry for entry in ENTRIES if entry['local'] == old.name)
        wait_until(lambda: read_states(old_entry).get(old.name, '').startswith('UP'))
        time.sleep(2)
        ended = time.monotonic()
        row = {'old': old.name, 'new': new.name}
        for entry in ENTRIES:
            records = probes.window(entry['name'], began, ended)
            failures = [round((item['started'] - began) * 1000) for item in records if item['landed'] is None]
            row[entry['name']] = {'attempts': len(records), 'failures': len(failures), 'last_failure_ms': max(failures, default=0),
                                  'old_primary_machine': entry['local'] == old.name}
        results.append(row)
    return results


def all_replicas_lag(members):
    """三台从库同时落后:每台入口的读口都退到主库;每台入口对主库最多 270 条读连接。"""
    primary = next(member for member in members if member.primary)
    replicas = [member for member in members if member is not primary]
    for member in replicas:
        member.set(lag_bytes=LAG_THRESHOLD_BYTES + 1)
    for entry in ENTRIES:
        wait_until(lambda entry=entry: all(read_states(entry).get(member.name, '').startswith('DOWN') for member in replicas))
    sockets = []
    on_primary = []
    for entry in ENTRIES:
        # 每台入口逐台压:超过上限的连接在入口排队,不会落到库上。
        for _ in range(320):
            try:
                client = socket.create_connection(('127.0.0.1', entry['read_port']), timeout=5)
                client.sendall(b'startup\n')
            except OSError:
                continue
            sockets.append(client)
            time.sleep(0.003)
        time.sleep(1.5)
        on_primary.append(primary.session_count())
    result = {'opened': len(sockets), 'sessions_on_primary_after_each_entry': on_primary,
              'sessions_on_replicas': sum(member.session_count() for member in replicas),
              'per_member_limit': 270}
    for client in sockets:
        close_quietly(client)
    for member in replicas:
        member.set(lag_bytes=0)
    for entry in ENTRIES:
        wait_until(lambda entry=entry: all(read_states(entry).get(member.name, '').startswith('UP') for member in members))
    return result


def main():
    members = [Member(*item) for item in MEMBERS]
    members[0].set(primary=True)
    for member in members:
        member.start()
    for entry in ENTRIES:
        wait_until(lambda entry=entry: all(read_states(entry).get(member.name, '').startswith('UP') for member in members), 30)
    probes = Probes()
    # 短暂读检查失败时，库仍在服务。新连接和已有连接都应留在本机。
    held = Held(ENTRIES[1], HELD_PER_ENTRY)
    members[1].set(lag_bytes=LAG_THRESHOLD_BYTES + 1)
    time.sleep(2.5)
    members[1].set(lag_bytes=0)
    time.sleep(2.5)
    brief_failure_open = held.open_count()
    held.close()
    baseline_end = time.monotonic()
    baseline = {entry['name']: summary(probes.window(entry['name'], 0, baseline_end), entry['local']) for entry in ENTRIES}
    lagging, stopped = members[1], members[2]
    lag = local_degrades(members, probes, ENTRIES[1], lagging,
                         lambda: lagging.set(lag_bytes=LAG_THRESHOLD_BYTES + 1), lambda: lagging.set(lag_bytes=0))
    stop = local_degrades(members, probes, ENTRIES[2], stopped, stopped.stop, stopped.start)
    down = primary_down(members, probes, int(os.environ.get('DRILL_PRIMARY_DOWN_SECONDS', '60')))
    dead = primary_process_dead(members, probes)
    switched = switchovers(members, probes, int(os.environ.get('DRILL_CYCLES', '20')))
    probes.running = False
    limits = all_replicas_lag(members)
    print(json.dumps({'brief_failure_held': HELD_PER_ENTRY, 'brief_failure_open': brief_failure_open,
                      'baseline': baseline, 'local_lagging': lag, 'local_stopped': stop, 'primary_down': down,
                      'primary_process_dead': dead,
                      'switchovers': switched, 'all_replicas_lag': limits,
                      'lag_queries': sorted({value for member in members for value in member.lag_queries})}), flush=True)


if __name__ == '__main__':
    main()
