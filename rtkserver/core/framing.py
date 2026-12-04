# -*- coding: utf-8 -*-
"""Source-side payload classification and framing.

This module deliberately has no socket or serial I/O.  RTCM3 framing is only
used when explicitly requested; the default forwarding mode passes bytes
through unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass

STREAM_FORMATS = ('auto', 'rtcm3', 'ssr', 'raw')
MAX_RTCM_FRAME_BYTES = 1032
NMEA_LINE_MAX = 1024
VENDOR_CHUNK_MAX = 4096

_CRC24Q_POLY = 0x1864CFB
_CRC24Q_TABLE = []
for _i in range(256):
    _crc = _i << 16
    for _ in range(8):
        _crc <<= 1
        if _crc & 0x1000000:
            _crc ^= _CRC24Q_POLY
    _CRC24Q_TABLE.append(_crc & 0xFFFFFF)


def crc24q(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFF) ^ _CRC24Q_TABLE[((crc >> 16) ^ byte) & 0xFF]
    return crc


@dataclass(frozen=True, slots=True)
class Segment:
    data: bytes
    ts: float
    kind: str = 'stream'
    seq: int = 0
    epoch: int = 0
    subtype: str = ''
    payload_format: str = ''


def _nmea_valid(line: bytes) -> bool:
    if not line.startswith(b'$'):
        return False
    end = line.find(b'*')
    if end < 0:
        # Accept common NMEA lines even without a checksum, but they remain
        # auxiliary and are never treated as a correction frame.
        return line.endswith((b'\r', b'\n')) and len(line) <= NMEA_LINE_MAX
    if end + 3 > len(line):
        return False
    try:
        expected = int(line[end + 1:end + 3], 16)
    except ValueError:
        return False
    return (crc8_xor(line[1:end]) == expected)


def crc8_xor(data: bytes) -> int:
    value = 0
    for byte in data:
        value ^= byte
    return value


def _nmea_subtype(line: bytes) -> str:
    try:
        token = line[1:].split(b',', 1)[0]
    except Exception:
        return ''
    if len(token) >= 5:
        return token[-3:].decode('ascii', 'ignore')
    return ''


class IngressClassifier:
    """Split a mixed source stream into frame/stream/nmea/vendor segments."""

    def __init__(self, stream_format: str = 'auto',
                 max_frame_bytes: int = MAX_RTCM_FRAME_BYTES,
                 nmea_line_max: int = NMEA_LINE_MAX):
        if stream_format not in STREAM_FORMATS:
            raise ValueError(f'unsupported stream format: {stream_format}')
        self.stream_format = stream_format
        self.max_frame_bytes = max_frame_bytes
        self.nmea_line_max = nmea_line_max
        self._buf = b''
        self._seq = 0
        self.epoch = 0

    def reset(self) -> None:
        self._buf = b''

    def _segment(self, data: bytes, now: float, kind: str,
                 subtype: str = '', payload_format: str = '') -> Segment:
        segment = Segment(data, now, kind, self._seq, self.epoch,
                          subtype, payload_format)
        self._seq += 1
        return segment

    def _vendor(self, data: bytes, now: float) -> list[Segment]:
        result = []
        for pos in range(0, len(data), VENDOR_CHUNK_MAX):
            chunk = data[pos:pos + VENDOR_CHUNK_MAX]
            if chunk:
                result.append(self._segment(chunk, now, 'vendor'))
        return result

    @staticmethod
    def _rtcm_at(data: bytes, pos: int, now: float) -> tuple[str, int]:
        if len(data) - pos < 3:
            return 'incomplete', 0
        length = ((data[pos + 1] & 0x03) << 8) | data[pos + 2]
        total = 3 + length + 3
        if total > MAX_RTCM_FRAME_BYTES:
            return 'invalid', 1
        if len(data) - pos < total:
            return 'incomplete', total
        frame = data[pos:pos + total]
        if crc24q(frame[:-3]) != int.from_bytes(frame[-3:], 'big'):
            return 'invalid', 1
        return 'valid', total

    def _parse(self, data: bytes, now: float) -> list[Segment]:
        if self.stream_format == 'raw':
            return [self._segment(data, now, 'stream',
                                  payload_format='raw')] if data else []

        self._buf += data
        out: list[Segment] = []
        while self._buf:
            d3 = self._buf.find(b'\xD3')
            dollar = self._buf.find(b'$')
            markers = [p for p in (d3, dollar) if p >= 0]
            if not markers:
                out.extend(self._vendor(self._buf, now))
                self._buf = b''
                break
            pos = min(markers)
            if pos:
                out.extend(self._vendor(self._buf[:pos], now))
                self._buf = self._buf[pos:]
                continue

            if self._buf.startswith(b'$'):
                end = self._buf.find(b'\n')
                if end < 0:
                    if len(self._buf) > self.nmea_line_max:
                        out.extend(self._vendor(self._buf[:self.nmea_line_max], now))
                        self._buf = self._buf[self.nmea_line_max:]
                    break
                line = self._buf[:end + 1]
                self._buf = self._buf[end + 1:]
                if _nmea_valid(line):
                    out.append(self._segment(line, now, 'nmea',
                                             subtype=_nmea_subtype(line)))
                else:
                    out.extend(self._vendor(line, now))
                continue

            state, size = self._rtcm_at(self._buf, 0, now)
            if state == 'valid':
                out.append(self._segment(self._buf[:size], now, 'frame',
                                         payload_format='rtcm3'))
                self._buf = self._buf[size:]
                continue
            if state == 'invalid':
                out.extend(self._vendor(self._buf[:size], now))
                self._buf = self._buf[size:]
                continue

            # An incomplete candidate must not hide a later complete frame.
            later = self._find_later_valid_frame(now)
            if later is not None:
                pos, size = later
                out.extend(self._vendor(self._buf[:pos], now))
                out.append(self._segment(self._buf[pos:pos + size], now, 'frame',
                                         payload_format='rtcm3'))
                self._buf = self._buf[pos + size:]
                continue
            if len(self._buf) > self.max_frame_bytes:
                out.extend(self._vendor(self._buf[:1], now))
                self._buf = self._buf[1:]
                continue
            break
        return out

    def _find_later_valid_frame(self, now: float):
        start = 1
        while True:
            pos = self._buf.find(b'\xD3', start)
            if pos < 0:
                return None
            state, size = self._rtcm_at(self._buf, pos, now)
            if state == 'valid':
                return pos, size
            start = pos + 1

    def push(self, data: bytes, now: float,
             epoch: int | None = None) -> list[Segment]:
        if not data:
            return []
        if epoch is not None:
            self.epoch = int(epoch)
        if self.stream_format in ('ssr', 'raw'):
            return [self._segment(data, now, 'stream',
                                  payload_format=self.stream_format)]
        return self._parse(data, now)

    def observe(self, data: bytes, now: float) -> list[Segment]:
        """Run classification without affecting the caller's raw forwarding."""
        return self.push(data, now)
