# -*- coding: utf-8 -*-
"""NTRIP request construction with request-line/header injection checks."""
from __future__ import annotations

import base64


def _control_free(value: str, field: str) -> str:
    value = value or ''
    if '\r' in value or '\n' in value or '\x00' in value:
        raise ValueError(f'{field} contains control characters')
    return value


def _host_port(host: str, port: int) -> str:
    host = _control_free((host or '').strip(), 'host')
    if not host or any(ch.isspace() for ch in host):
        raise ValueError('invalid host')
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    return f'{host}:{int(port)}'


def _mount(mountpoint: str, ntrip1: bool = False) -> str:
    mountpoint = _control_free((mountpoint or '').strip(), 'mountpoint')
    if not mountpoint or '/' in mountpoint:
        raise ValueError('invalid mountpoint')
    if any(ch.isspace() for ch in mountpoint):
        raise ValueError('mountpoint cannot contain whitespace')
    return mountpoint.lstrip('/')


def basic_auth(user: str, password: str) -> str:
    user = _control_free(user, 'user')
    password = _control_free(password, 'password')
    return base64.b64encode(f'{user}:{password}'.encode()).decode()


def build_source_v1(mountpoint: str, password: str, agent: str) -> bytes:
    """NTRIP 1.0/0.9 的 SOURCE 请求。

    请求行必须是 `<METHOD> <SP> <password> <SP> <mountpoint> <SP> <HTTP-Version>`：
    密码在第二个字段，挂载点第三个，最后是 HTTP 版本。少了版本号就不是一条
    合法的 HTTP 请求行，严格的 Caster 直接按 400 断开（宽容的实现才会猜）。
    """
    mountpoint = _mount(mountpoint, ntrip1=True)
    password = _control_free(password, 'password')
    if any(ch.isspace() for ch in password):
        raise ValueError('NTRIP1 password cannot contain whitespace')
    agent = _control_free(agent, 'agent')
    return (f'SOURCE {password} {mountpoint} HTTP/1.0\r\n'
            f'Source-Agent: {agent}\r\n\r\n').encode()


def build_post_v2(mountpoint: str, host: str, port: int, user: str,
                  password: str, agent: str, ntrip_str: str = '') -> bytes:
    mountpoint = _mount(mountpoint)
    lines = [
        f'POST /{mountpoint} HTTP/1.1',
        f'Host: {_host_port(host, port)}',
        'Ntrip-Version: Ntrip/2.0',
        f'User-Agent: {_control_free(agent, "agent")}',
        f'Authorization: Basic {basic_auth(user, password)}',
    ]
    if ntrip_str:
        lines.append(f'Ntrip-STR: {_control_free(ntrip_str, "Ntrip-STR")}')
    lines.extend(('Transfer-Encoding: chunked', 'Connection: close', '', ''))
    return '\r\n'.join(lines).encode()


def build_get(mountpoint: str, host: str, port: int, protocol: str,
              user: str, password: str, gga: str = '') -> bytes:
    mountpoint = _mount(mountpoint)
    if protocol not in ('ntrip1', 'ntrip2'):
        raise ValueError('protocol must be ntrip1 or ntrip2')
    lines = [f'GET /{mountpoint} HTTP/1.1',
             f'Host: {_host_port(host, port)}']
    if protocol == 'ntrip2':
        lines.append('Ntrip-Version: Ntrip/2.0')
    lines.append('User-Agent: NTRIP 2RTKserver')
    if user or password:
        lines.append(f'Authorization: Basic {basic_auth(user, password)}')
    if gga:
        lines.append(f'Ntrip-GGA: {_control_free(gga, "Ntrip-GGA")}')
    lines.extend(('Accept: */*', 'Connection: close', '', ''))
    return '\r\n'.join(lines).encode()


def build_sourcetable_get(host: str, port: int, user: str = '',
                          password: str = '') -> bytes:
    lines = ['GET / HTTP/1.0',
             f'Host: {_host_port(host, port)}',
             'Ntrip-Version: Ntrip/2.0',
             'User-Agent: NTRIP 2RTKserver/sourcetable']
    if user or password:
        lines.append(f'Authorization: Basic {basic_auth(user, password)}')
    lines.extend(('Accept: */*', '', ''))
    return '\r\n'.join(lines).encode()
