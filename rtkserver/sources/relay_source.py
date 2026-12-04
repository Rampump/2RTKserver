# -*- coding: utf-8 -*-
"""Relay source: pull an NTRIP byte stream and classify it at the ingress."""
import logging
import socket
import time
from dataclasses import dataclass
from typing import Optional

from ..core import state
from ..core.constants import (AUTH_BACKOFF, BACKOFF_JITTER, NETWORK_BACKOFF,
                              RELAY_EOF_BACKOFF, RELAY_IDLE_RECONNECT,
                              RELAY_READ_TIMEOUT)
from ..core.distributor import distribute_segments, mark_source_data
from ..core.framing import IngressClassifier, Segment
from ..core.status import describe_target_parts, describe_targets, push_run_status
from ..ntrip_wire import ChunkedDecoder
from ..utils.common import Backoff, format_bytes, format_duration, interruptible_sleep
from .ntrip import connect_to_host, handshake_ntrip_client
from .rtcm_parser import reset_stats


class RelayAuthError(RuntimeError):
    pass


class RelayProtocolError(RuntimeError):
    pass


class RelayEof(RuntimeError):
    pass


@dataclass
class RelaySession:
    sock: socket.socket
    chunked: Optional[ChunkedDecoder] = None
    pending: bytes = b''
    transport: str = 'identity'
    protocol: str = 'ntrip2'

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def _note_source_retry(kind, backoff, detail='', delay=0.0):
    state.run_status['source_retry'] = {
        'kind': kind,
        'count': int(backoff.step),
        'next_delay': float(delay if delay else backoff.peek_delay()),
        'detail': detail[:200],
    }


def _clear_source_retry():
    if state.run_status.get('source_retry'):
        state.run_status['source_retry'] = {}


def _relay_protocols(cfg):
    protocol = cfg.get('relay_protocol', 'auto') or 'auto'
    if protocol == 'ntrip1':
        return ['ntrip1']
    if protocol == 'ntrip2':
        return ['ntrip2']
    return ['ntrip2', 'ntrip1']


def open_relay(cfg):
    last_kind = 'network'
    last_error = ''
    for protocol in _relay_protocols(cfg):
        sock = connect_to_host(cfg['relay_host'], cfg['relay_port'])
        try:
            response = handshake_ntrip_client(sock, cfg, protocol)
            last_kind = state.run_status.get('relay_response_kind', 'network')
            if response is None:
                last_error = f'{protocol} {last_kind}'
                try:
                    sock.close()
                except OSError:
                    pass
                if last_kind == 'network':
                    break
                continue
            transfer = response.headers.get('transfer-encoding', '').lower()
            chunked = ChunkedDecoder() if 'chunked' in transfer else None
            session = RelaySession(
                sock=sock,
                chunked=chunked,
                pending=response.leftover,
                transport='chunked' if chunked else 'identity',
                protocol=protocol,
            )
            sock.settimeout(RELAY_READ_TIMEOUT)
            reset_stats()
            return session
        except Exception as exc:
            last_kind = 'network'
            last_error = str(exc)
            try:
                sock.close()
            except OSError:
                pass
            break

    if last_kind == 'auth':
        raise RelayAuthError(last_error or '中继认证被拒绝')
    if last_kind == 'protocol':
        raise RelayProtocolError(last_error or '中继协议不兼容')
    raise RuntimeError(last_error or '中继连接失败')


def _begin_session(classifier, session):
    classifier.reset()
    state.source_epoch += 1
    classifier.epoch = state.source_epoch
    state.source_socket = session
    state.run_status['relay_transfer_encoding'] = session.transport
    state.run_status['relay_leftover_bytes'] = len(session.pending)
    state.run_status['relay_protocol'] = session.protocol
    if session.transport == 'chunked':
        logging.info('中继上游使用 chunked 传输（已启用解码器）')
    if session.pending:
        logging.info(f'中继握手残留字节已回流：{len(session.pending)} 字节')


def forward_relay(cfg, thread_exit_event):
    """Own the complete lifecycle, including the initial connection."""
    stream_format = cfg.get('stream_format', 'auto') or 'auto'
    forwarding = cfg.get('stream_forwarding', 'passthrough') or 'passthrough'
    classifier = IngressClassifier(stream_format)
    session = None
    seq = 0
    program_start = time.monotonic()
    last_status = program_start
    last_wire_activity = program_start
    total = 0

    _clear_source_retry()
    state.run_status['mode'] = '中继模式'
    state.run_status['mode_key'] = 'relay'
    state.run_status['data_source'] = (
        f"{cfg['relay_host']}:{cfg['relay_port']}/{cfg['relay_mountpoint']}")
    state.run_status['target_caster'] = describe_targets(cfg)
    state.run_status['target_parts'] = describe_target_parts(cfg)
    push_run_status()

    eof_backoff = Backoff(RELAY_EOF_BACKOFF, jitter=BACKOFF_JITTER,
                          name='中继对端关闭')
    net_backoff = Backoff(NETWORK_BACKOFF, jitter=BACKOFF_JITTER,
                          name='中继连接失败')
    auth_backoff = Backoff(AUTH_BACKOFF, jitter=BACKOFF_JITTER,
                           name='中继认证被拒')

    while not thread_exit_event.is_set():
        if session is None:
            try:
                session = open_relay(cfg)
                _begin_session(classifier, session)
                last_wire_activity = time.monotonic()
                logging.info('中继数据源连接成功')
            except RelayAuthError as exc:
                delay = auth_backoff.next_delay()
                _note_source_retry('relay_auth', auth_backoff, str(exc), delay)
                logging.error(f'中继认证失败：{exc}；{delay:.0f} 秒后重试')
                if interruptible_sleep(delay, thread_exit_event):
                    break
                continue
            except Exception as exc:
                delay = net_backoff.next_delay()
                _note_source_retry('relay_error', net_backoff, str(exc), delay)
                logging.error(f'中继连接失败：{exc}；{delay:.0f} 秒后重试')
                if interruptible_sleep(delay, thread_exit_event):
                    break
                continue

        try:
            raw = session.pending
            session.pending = b''
            if not raw:
                raw = session.sock.recv(4096)
            if raw:
                last_wire_activity = time.monotonic()
            if not raw:
                raise RelayEof()
            payload = session.chunked.feed(raw) if session.chunked else raw
            if session.chunked and session.chunked.error:
                raise RelayProtocolError(session.chunked.error)
            if session.chunked and session.chunked.finished:
                raise RelayEof()
            if payload:
                total += len(payload)
                mark_source_data(payload)
                now = time.monotonic()
                if forwarding == 'passthrough':
                    distribute_segments([
                        Segment(payload, now, 'stream', seq,
                                state.source_epoch,
                                payload_format=stream_format)
                    ])
                    classifier.observe(payload, now)
                else:
                    distribute_segments(
                        classifier.push(payload, now, state.source_epoch))
                seq += 1
                eof_backoff.reset()
                net_backoff.reset()
                auth_backoff.reset()
                _clear_source_retry()
        except socket.timeout:
            if time.monotonic() - last_wire_activity > RELAY_IDLE_RECONNECT:
                delay = eof_backoff.next_delay()
                _note_source_retry('relay_idle', eof_backoff,
                                   '中继长时间无数据', delay)
                session.close()
                session = None
                if interruptible_sleep(delay, thread_exit_event):
                    break
        except RelayEof:
            delay = eof_backoff.next_delay()
            _note_source_retry('relay_eof', eof_backoff,
                               '中继对端关闭连接', delay)
            logging.warning(f'中继连接已关闭，{delay:.0f} 秒后重连')
            session.close()
            session = None
            if interruptible_sleep(delay, thread_exit_event):
                break
        except RelayAuthError as exc:
            delay = auth_backoff.next_delay()
            _note_source_retry('relay_auth', auth_backoff, str(exc), delay)
            if session is not None:
                session.close()
            session = None
            if interruptible_sleep(delay, thread_exit_event):
                break
        except Exception as exc:
            delay = net_backoff.next_delay()
            _note_source_retry('relay_error', net_backoff, str(exc), delay)
            logging.error(f'中继模式错误：{exc}；{delay:.0f} 秒后重试')
            if session is not None:
                session.close()
            session = None
            if interruptible_sleep(delay, thread_exit_event):
                break

        now = time.monotonic()
        if now - last_status > 2:
            state.run_status['data_sent'] = format_bytes(total)
            state.run_status['run_time'] = format_duration(now - program_start)
            push_run_status()
            last_status = now

    if session is not None:
        session.close()
    if state.source_socket is session:
        state.source_socket = None
