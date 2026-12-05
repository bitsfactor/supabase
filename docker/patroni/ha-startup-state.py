#!/usr/bin/env python3
"""库入口的启动与重载(HAProxy 2.8 原生状态文件)。

启动:写口每个受检成员、读口每个成员的检查后端先 DOWN,实际健康检查通过才接流(初始 UP 不能证明成员合格)。
重载(confd 渲染出新配置后调用):
  - 新配置与运行中的配置相比只是少了成员(或完全相同)时不重载:消失的成员留在运行配置里由检查判下线,
    原样回来也不重载。真正移除的成员在下一次需要重载(新增成员、成员地址变化、模板或启动参数变化)或入口重建时消失。
  - 需要重载时,先从运行中的进程取各后端当前状态写进状态文件,只有新出现(或地址变了)的后端从 DOWN 起步;
    取不到运行状态时退回全部 DOWN 起步并记一行日志。
"""
import ipaddress
import os
from pathlib import Path
import signal
import socket
import sys

STATE_PATH = Path('/tmp/primary-startup.state')
RUNNING_PATH = Path('/tmp/haproxy.running.cfg')
SOCKET_PATH = '/tmp/haproxy.sock'
SOCKET_TIMEOUT_SECONDS = 2
STATE_HEADER = ('# be_id be_name srv_id srv_name srv_addr srv_op_state srv_admin_state srv_uweight srv_iweight '
                'srv_time_since_last_change srv_check_status srv_check_result srv_check_health srv_check_state '
                'srv_agent_state bk_f_forced_id srv_f_forced_id srv_fqdn srv_port srvrecord srv_use_ssl srv_check_port '
                'srv_check_addr srv_agent_addr srv_agent_port')
# 状态行里的列号(版本 1)
BACKEND_COLUMN, SERVER_COLUMN, ADDRESS_COLUMN, PORT_COLUMN, CHECK_PORT_COLUMN = 1, 3, 4, 18, 21


def checked_servers(configuration):
    """受检后端逐个给出 (后端, 服务器编号, 服务器名, 地址, 端口, 检查端口)。
    迁移期的旧主库备用后端不做检查,保持原策略;读口成员的状态跟随它的检查后端(track),由检查后端那一行管。"""
    backend = None
    server_index = 0
    for line in configuration.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith('#'):
            continue
        if fields[0] in ('listen', 'backend', 'frontend', 'defaults', 'global'):
            backend = fields[1] if fields[0] in ('listen', 'backend') else None
            server_index = 0
        if backend is None or fields[0] != 'server' or ('backup' in fields and 'check' not in fields) or 'track' in fields:
            continue
        server_index += 1
        host, separator, port = fields[2].rpartition(':')
        if not separator or not port.isdigit() or 'check' not in fields or 'port' not in fields:
            raise ValueError('backend_health_configuration_missing')
        host = str(ipaddress.ip_address(host.strip('[]')))
        check_port = fields[fields.index('port') + 1]
        if not check_port.isdigit() or not 1 <= int(port) <= 65535 or not 1 <= int(check_port) <= 65535:
            raise ValueError('primary_backend_health_port_invalid')
        yield backend, server_index, fields[1], host, port, check_port


def running_rows(server_state):
    """运行中进程「show servers state」的输出 -> {(后端, 服务器名): 状态行}。"""
    rows = {}
    for line in server_state.splitlines():
        fields = line.split()
        if len(fields) > CHECK_PORT_COLUMN and not fields[0].startswith('#'):
            rows[(fields[BACKEND_COLUMN], fields[SERVER_COLUMN])] = fields
    return rows


def render_state(configuration, running=None):
    """状态文件内容。running 是运行中各后端的状态行(重载时);同一后端、同名、地址与端口都没变的服务器沿用运行中的状态,
    其余从 DOWN 起步:名称匹配,不强制后端/服务器编号;无维护位,检查保持启用,健康计数为零。
    HCHK_STATUS_INI=1,result UNKNOWN=0;status=0 会使原生检查完成函数直接返回,永远不能恢复。"""
    rows = ['1', STATE_HEADER]
    for backend, server_index, name, host, port, check_port in checked_servers(configuration):
        current = (running or {}).get((backend, name))
        if current and (current[ADDRESS_COLUMN], current[PORT_COLUMN], current[CHECK_PORT_COLUMN]) == (host, port, check_port):
            rows.append(' '.join(current))
        else:
            rows.append(f'1 {backend} {server_index} {name} {host} 0 0 1 1 0 1 0 0 6 0 0 0 - {port} - 0 {check_port} - - 0')
    return '\n'.join(rows) + '\n'


def member_chunks(configuration):
    """把配置拆成「成员段之外的内容」与各成员段里按成员名分好的块。
    成员段 = 模板里 BEGIN-SERVERS 与 END-SERVERS 之间;一块 = 一行缩进的 server,或一个不缩进的 backend 连同它的缩进行。"""
    outside, sections, section, chunk = [], [], None, None
    for line in configuration.splitlines():
        marker = line.strip()
        if marker == '# BEGIN-SERVERS':
            section, chunk = {}, None
            sections.append(section)
            outside.append(line)
            continue
        if marker == '# END-SERVERS':
            section = None
            outside.append(line)
            continue
        if section is None:
            outside.append(line)
            continue
        fields = line.split()
        if not fields:
            continue
        if not line[0].isspace() or chunk is None or not chunk['headed']:
            chunk = {'headed': not line[0].isspace(), 'lines': []}
        chunk['lines'].append(line)
        if fields[0] == 'server':
            section[fields[1]] = chunk
    return outside, [{name: tuple(chunk['lines']) for name, chunk in section.items()} for section in sections]


def needs_reload(running_configuration, new_configuration):
    """新渲染的配置需不需要重载:成员段之外的内容变了,或出现了运行中没有的成员、成员的任何一行变了(含地址)。
    只是少了成员(或完全相同)时不重载。"""
    running_outside, running_sections = member_chunks(running_configuration)
    new_outside, new_sections = member_chunks(new_configuration)
    if running_outside != new_outside or len(running_sections) != len(new_sections):
        return True
    return any(running_section.get(name) != lines
               for running_section, new_section in zip(running_sections, new_sections)
               for name, lines in new_section.items())


def log(message):
    """写到入口容器的日志(confd 吞掉重载命令自己的输出)。"""
    try:
        with open('/proc/1/fd/2', 'a') as stream:
            stream.write(f'entry: {message}\n')
    except OSError:
        sys.stderr.write(f'entry: {message}\n')


def read_server_state():
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(SOCKET_TIMEOUT_SECONDS)
        connection.connect(SOCKET_PATH)
        connection.sendall(b'show servers state\n')
        content = b''
        while chunk := connection.recv(65536):
            content += chunk
    return content.decode()


def write_private(path, content):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(content)
    temporary.chmod(0o600)
    temporary.replace(path)


def main():
    configuration = Path(sys.argv[1]).read_text()
    reload = len(sys.argv) == 3 and sys.argv[2] == '--reload'
    running = None
    if reload:
        if RUNNING_PATH.exists() and not needs_reload(RUNNING_PATH.read_text(), configuration):
            log('members only went missing or came back unchanged; not reloading')
            return
        try:
            running = running_rows(read_server_state())
        except OSError as error:
            log(f'running server state unavailable ({error}); every backend starts DOWN')
    write_private(STATE_PATH, render_state(configuration, running))
    write_private(RUNNING_PATH, configuration)
    if reload:
        log('reloading with the running backend states' if running is not None else 'reloading')
        os.kill(1, signal.SIGUSR2)


if __name__ == '__main__':
    main()
