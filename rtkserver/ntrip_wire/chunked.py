# -*- coding: utf-8 -*-
"""Incremental HTTP chunked transfer coding."""
from __future__ import annotations

CHUNK_MAX_SIZE = 1024 * 1024
CHUNK_LINE_MAX = 256
CHUNK_TRAILER_MAX = 8192


class ChunkedDecoder:
    def __init__(self, allow_lf: bool = True):
        self.allow_lf = allow_lf
        self.finished = False
        self.error = None
        self.chunks = 0
        self.bytes_out = 0
        self.leftover = b''
        self._buf = b''
        self._remaining = None
        self._need_terminator = False
        self._in_trailer = False
        self._trailer_bytes = 0

    def _line(self):
        idx = self._buf.find(b'\n')
        if idx < 0:
            return None
        raw = self._buf[:idx]
        self._buf = self._buf[idx + 1:]
        if raw.endswith(b'\r'):
            raw = raw[:-1]
        elif not self.allow_lf:
            self.error = 'bare LF not allowed'
            return None
        return raw

    def feed(self, data: bytes) -> bytes:
        if self.error or self.finished:
            if data:
                self.leftover += data
            return b''
        self._buf += data
        out = bytearray()
        while not self.error and not self.finished:
            if self._need_terminator:
                line = self._line()
                if line is None:
                    if len(self._buf) > CHUNK_LINE_MAX:
                        self.error = 'chunk terminator too long'
                    break
                if line != b'':
                    self.error = 'bad chunk terminator'
                    break
                self._need_terminator = False
                continue
            if self._remaining is None:
                line = self._line()
                if line is None:
                    if len(self._buf) > CHUNK_LINE_MAX:
                        self.error = 'chunk line too long'
                    break
                if self._in_trailer:
                    self._trailer_bytes += len(line) + 2
                    if self._trailer_bytes > CHUNK_TRAILER_MAX:
                        self.error = 'trailer too large'
                    elif not line:
                        self.finished = True
                    continue
                size_part = line.split(b';', 1)[0].strip()
                if not size_part:
                    self.error = 'empty chunk size'
                    break
                if any(ch not in b'0123456789abcdefABCDEF' for ch in size_part):
                    self.error = 'bad hex'
                    break
                try:
                    size = int(size_part, 16)
                except ValueError:
                    self.error = 'bad hex'
                    break
                if size > CHUNK_MAX_SIZE:
                    self.error = 'chunk too large'
                    break
                if size == 0:
                    self._in_trailer = True
                    continue
                self._remaining = size
                self.chunks += 1

            if self._remaining is not None:
                if len(self._buf) < self._remaining:
                    break
                payload = self._buf[:self._remaining]
                self._buf = self._buf[self._remaining:]
                self._remaining = None
                self._need_terminator = True
                out.extend(payload)
                self.bytes_out += len(payload)
        if self.finished:
            self.leftover = self._buf
            self._buf = b''
        return bytes(out)


class ChunkedEncoder:
    def encode(self, payload: bytes) -> bytes:
        if not payload:
            return b''
        return f'{len(payload):x}\r\n'.encode('ascii') + payload + b'\r\n'

    def finish(self) -> bytes:
        return b'0\r\n\r\n'
