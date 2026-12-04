# -*- coding: utf-8 -*-
"""NTRIP/HTTP response header reading and direction-specific classification."""
from __future__ import annotations

import time
from dataclasses import dataclass

NTRIP_HEADER_MAX_BYTES = 8192


class NtripHeaderError(OSError):
    pass


@dataclass(frozen=True)
class NtripResponse:
    status_line: str
    protocol: str
    status_family: str
    code: str
    headers: dict
    leftover: bytes
    mode: str = 'pull'


def _parse_status(line: str):
    parts = line.strip().split()
    if not parts:
        return 'unknown', 'unknown', ''
    if parts[0].upper() == 'ICY':
        code = parts[1] if len(parts) > 1 else ''
        return 'icy', (f'{code[0]}xx' if code else 'unknown'), code
    proto = parts[0].lower()
    code = parts[1] if len(parts) > 1 else ''
    family = (f'{code[0]}xx' if code and code[0].isdigit() else 'unknown')
    return proto, family, code


def _parse_headers(lines):
    headers = {}
    for line in lines:
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        key = key.strip().lower()
        value = value.strip()
        if key in headers:
            headers[key] = f'{headers[key]}, {value}'
        else:
            headers[key] = value
    return headers


def read_response_header(sock, mode: str, timeout: float,
                         max_bytes: int = NTRIP_HEADER_MAX_BYTES,
                         max_seconds: float = 10.0) -> NtripResponse:
    if mode not in ('pull', 'upload'):
        raise ValueError('mode must be pull or upload')
    deadline = time.monotonic() + min(timeout, max_seconds)
    try:
        sock.settimeout(max(0.1, min(timeout, max_seconds)))
    except OSError:
        pass
    buf = b''
    while True:
        if time.monotonic() > deadline:
            raise NtripHeaderError('response header timeout')
        chunk = sock.recv(1024)
        if not chunk:
            if not buf:
                raise NtripHeaderError('empty response')
            break
        buf += chunk
        if len(buf) > max_bytes:
            raise NtripHeaderError('response header too large')
        first_end = buf.find(b'\n')
        if first_end < 0:
            continue
        first = buf[:first_end + 1].decode('latin-1', 'replace').strip()
        proto, family, code = _parse_status(first)
        if proto == 'icy':
            # NTRIP1 normally ends with one blank line. Consume it when it arrived
            # with the status line, but never wait for extra bytes here: upload
            # casters may send "ICY 200 OK" and then wait for the first payload.
            while True:
                rest = buf[first_end + 1:]
                if rest.startswith(b'\r\n'):
                    leftover = rest[2:]
                    break
                if rest.startswith(b'\n'):
                    leftover = rest[1:]
                    break
                leftover = rest
                break
            return NtripResponse(first, proto, family, code,
                                 {}, leftover, mode)
        if code and code[0] in '45':
            leftover = buf[first_end + 1:]
            return NtripResponse(first, proto, family, code,
                                 {}, leftover, mode)
        end = buf.find(b'\r\n\r\n')
        sep = 4
        if end < 0:
            end = buf.find(b'\n\n')
            sep = 2
        if end >= 0:
            raw_head = buf[:end].decode('latin-1', 'replace')
            lines = raw_head.replace('\r\n', '\n').split('\n')
            first = lines[0].strip() if lines else ''
            proto, family, code = _parse_status(first)
            return NtripResponse(first, proto, family, code,
                                 _parse_headers(lines[1:]),
                                 buf[end + sep:], mode)
        if proto != 'icy' and code and code[0] in '45':
            return NtripResponse(first, proto, family, code,
                                 {}, buf[first_end + 1:], mode)


def _transfer_mode(resp):
    te = resp.headers.get('transfer-encoding', '').lower()
    tokens = [x.strip() for x in te.split(',') if x.strip()]
    return 'chunked' if 'chunked' in tokens else 'identity'


def _is_html(resp):
    content_type = resp.headers.get('content-type', '').lower()
    return content_type.startswith('text/html')


def classify_pull_response(resp: NtripResponse,
                           stream_format: str = 'auto') -> str:
    code = resp.code
    first = resp.status_line.upper()
    if first.startswith('ICY 200'):
        return 'ok_icy'
    if first.startswith('SOURCETABLE'):
        return 'auth'
    if code in ('401', '403'):
        return 'auth'
    if code in ('404', '405'):
        return 'protocol'
    if code.startswith('5'):
        return 'auth'
    if code.startswith('2'):
        if _is_html(resp):
            return 'protocol'
        if stream_format in ('ssr', 'raw'):
            return 'ok_http'
        content_type = resp.headers.get('content-type', '').lower()
        if content_type.startswith('gnss/data'):
            return 'ok_http'
        if resp.headers.get('ntrip-version', '').lower().startswith('ntrip/2'):
            return 'ok_http'
        return 'protocol'
    return 'network'


def classify_upload_response(resp: NtripResponse) -> str:
    first = resp.status_line.upper()
    if first.startswith('ICY 200'):
        return 'ok'
    code = resp.code
    if code.startswith('2'):
        return 'protocol' if _is_html(resp) else 'ok'
    if code in ('401', '403', '503') or code.startswith('5'):
        return 'auth'
    if code in ('404', '405', '501'):
        return 'protocol'
    return 'network'


def build_short_response(status: str, v2: bool, http_date: str,
                         body: bytes = b'', extra: str = '',
                         server_name: str = '') -> bytes:
    head = (
        f'HTTP/1.1 {status}\r\n'
        + ('Ntrip-Version: Ntrip/2.0\r\n' if v2 else '')
        + (f'Server: {server_name}\r\n' if server_name else '')
        + f'Date: {http_date}\r\n'
        + extra
        + 'Content-Type: text/plain\r\n'
        + f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'
    ).encode()
    return head + body


def build_stream_head(v2: bool, http_date: str, server_name: str) -> bytes:
    if not v2:
        return b'ICY 200 OK\r\n\r\n'
    return (
        'HTTP/1.1 200 OK\r\n'
        'Ntrip-Version: Ntrip/2.0\r\n'
        f'Server: {server_name}\r\nDate: {http_date}\r\n'
        'Cache-Control: no-store, no-cache, max-age=0\r\n'
        'Pragma: no-cache\r\nConnection: close\r\n'
        'Content-Type: gnss/data\r\n\r\n'
    ).encode()


def build_sourcetable_head(v2: bool, http_date: str, server_name: str,
                           body: bytes) -> bytes:
    if v2:
        return (
            'HTTP/1.1 200 OK\r\n'
            'Ntrip-Version: Ntrip/2.0\r\n'
            f'Server: {server_name}\r\nDate: {http_date}\r\n'
            'Content-Type: text/plain\r\n'
            f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'
        ).encode()
    return (
        'SOURCETABLE 200 OK\r\n'
        f'Date: {http_date}\r\nContent-Type: text/plain\r\n'
        f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'
    ).encode()
