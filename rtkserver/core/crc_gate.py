# -*- coding: utf-8 -*-
"""RTCM3 帧级 CRC 闸（Crc Gate）。

## 为什么需要这一层

数据源是 `passthrough` 时，串口读到的字节原样上传——串口链路本身出问题时
（CH340 在 460800 下丢字节、线材/供电干扰），残帧会一路送到云端 Caster，
再扇出给所有客户端。客户端侧表现为"能连上、但解不出固定解"，而且**没有任何
一处会报错**：caster 只转发，不校验；客户端只报 RTCM 解析失败。

现场实测（2026-12-04，2RTKserver v3.1.4 @ 192.168.1.21）：
串口 6 秒直抓 4501 字节，24 帧 CRC 通过、24 帧失败；同一时刻云端拉流，
剥掉分块框架后只有 56% 字节是合法 RTCM3。也就是说这一层的职责就是
**在数据离开本机之前把已知坏帧拦下来**，并让坏帧率可见。

## 边界（这个类不做什么）

1. **不改字节**：CRC 通过的帧按原样输出，一个 bit 都不动（caster 侧不需要重编码）。
2. **不做协议转换**：不是 RTCM3 的输入（NMEA / UBX / SSR）一律原样透传，
   直到本流里出现过第一帧合法 RTCM3 为止——只有确认"这是 RTCM3 流"之后
   才启用严格模式，避免把别的格式误杀。
3. **不阻塞、不加锁**：纯内存字节搬运，调用方在数据源线程里跑。
4. **不追求恢复**：坏帧直接丢，不做纠错，也不尝试拼回原帧。
"""
from __future__ import annotations

import time

from .framing import crc24q

# RTCM3 单帧上限：3 字节头 + 1023 字节载荷 + 3 字节 CRC。
# 长度字段只有 10 bit，所以这个上限天然不可越过——保留常量是为了让读代码的人
# 一眼看到"不需要再做越界防护"，而不是留一条永远走不到的分支。
MAX_FRAME_BYTES = 1029
# 半个帧在缓冲区里等超过这么久还没等到后续字节，说明这帧本来就断了
STALE_FLUSH_SECONDS = 2.0


class Rtcm3CrcGate:
    """按帧缓冲 + CRC24Q 校验，坏帧丢弃，好帧原样放行。"""

    __slots__ = ('enabled', '_buf', '_last_rx', '_seen_valid',
                 'bytes_in', 'bytes_out', 'frames_ok', 'frames_bad',
                 'dropped_bytes', 'passthrough_bytes', 'truncated_frames')

    def __init__(self, enabled: bool = True):
        self.enabled = bool(enabled)
        self._buf = bytearray()
        self._last_rx = 0.0
        # 只有出现过第一帧合法 RTCM3，才把"找不到帧头的字节"当垃圾丢；
        # 否则一律透传（兼容 NMEA/UBX/SSR 等非 RTCM3 数据源）。
        self._seen_valid = False
        self.bytes_in = 0
        self.bytes_out = 0
        self.frames_ok = 0
        self.frames_bad = 0
        self.dropped_bytes = 0
        self.passthrough_bytes = 0
        self.truncated_frames = 0

    # ---------- 数据入口 ----------
    def feed(self, data: bytes) -> bytes:
        """喂入一段字节，返回可以上传的字节（可能是空）。"""
        if not data:
            return b''
        if not self.enabled:
            self.bytes_in += len(data)
            self.bytes_out += len(data)
            return data

        self.bytes_in += len(data)
        self._last_rx = time.monotonic()
        self._buf += data
        out = bytearray()
        self._pump(out)
        self.bytes_out += len(out)
        return bytes(out)

    def flush_stale(self, now: float = None) -> None:
        """长时间没有新字节时丢掉半帧，避免它永远卡在缓冲区里。"""
        if not self.enabled or not self._buf:
            return
        now = time.monotonic() if now is None else now
        if now - self._last_rx < STALE_FLUSH_SECONDS:
            return
        # 尾巴里如果还有完整帧，先榨出来再丢残余（_pump 遇到半帧会原地返回，
        # 所以用"有没有进展"来结束循环，而不是靠标志位）
        out = bytearray()
        while self._buf:
            before = len(out)
            self._pump(out)
            if len(out) == before:
                break
        if self._buf:
            self.truncated_frames += 1
            self.dropped_bytes += len(self._buf)
            del self._buf[:]
        self.bytes_out += len(out)

    # ---------- 内部 ----------
    def _pump(self, out: bytearray) -> None:
        buf = self._buf
        while True:
            idx = buf.find(0xD3)
            if idx < 0:
                head = bytes(buf)
                if self._seen_valid:
                    # 已经确认是 RTCM3 流：帧间残渣就是坏帧留下的碎片，不能上传
                    self.dropped_bytes += len(head)
                else:
                    out += head
                    self.passthrough_bytes += len(head)
                buf.clear()
                return
            if idx > 0:
                head = bytes(buf[:idx])
                if self._seen_valid:
                    self.dropped_bytes += idx
                else:
                    out += head
                    self.passthrough_bytes += idx
                del buf[:idx]

            if len(buf) < 3:
                return
            length = ((buf[1] & 0x03) << 8) | buf[2]
            total = 3 + length + 3
            if len(buf) < total:
                return
            frame = bytes(buf[:total])
            if crc24q(frame[:-3]) == int.from_bytes(frame[-3:], 'big'):
                out += frame
                self.frames_ok += 1
                self._seen_valid = True
                del buf[:total]
                continue
            # CRC 不过：只跳 1 字节重新找帧头，而不是整帧丢弃。
            # 为什么不是整帧丢：串口丢字节后"声明的长度"往往比实际长，
            # 按声明长度整帧砍掉会把紧跟其后的好帧一起吃掉。实测同一段
            # 真实坏流（2RTKGL 串口 6 秒抓包）：整帧丢 → 只剩 11 帧；
            # 跳 1 字节 → 能救回 24 帧，且输出同样 100% CRC 干净
            # （锁定后帧间残渣一律丢弃，所以救回来的过程不会漏脏字节）。
            self.frames_bad += 1
            self.dropped_bytes += 1
            # 出现过一次"帧头合理、长度够、CRC 不过"，就足以判定这是 RTCM3 流：
            # 从此帧间残渣按垃圾丢弃，而不是透传。否则第一个坏帧的残体会
            # 在"还没锁定"的状态下被原样上传（单测 test_corrupt_frame_is_dropped 卡的就是这条）。
            self._seen_valid = True
            del buf[0]

    # ---------- 对外状态 ----------
    def snapshot(self) -> dict:
        total = self.frames_ok + self.frames_bad
        bad_rate = (self.frames_bad * 100.0 / total) if total else 0.0
        return {
            'enabled': self.enabled,
            'stream_locked': self._seen_valid,
            'frames_ok': self.frames_ok,
            'frames_bad': self.frames_bad,
            'bad_rate': round(bad_rate, 1),
            'dropped_bytes': self.dropped_bytes,
            'passthrough_bytes': self.passthrough_bytes,
            'truncated_frames': self.truncated_frames,
            'pending_bytes': len(self._buf),
        }

    def reset_stats(self) -> None:
        self.frames_ok = 0
        self.frames_bad = 0
        self.dropped_bytes = 0
        self.passthrough_bytes = 0
        self.truncated_frames = 0
