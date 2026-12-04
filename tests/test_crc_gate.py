# -*- coding: utf-8 -*-
"""帧级 CRC 闸的边界测试。

样本取自 2026-12-04 在 2RTKserver(.21) 串口直抓的真实字节：
1005 帧是本机基站的合法帧；另外构造一个 CRC 被改坏的帧代表串口丢字节后的残帧。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rtkserver.core.crc_gate import Rtcm3CrcGate
from rtkserver.core.framing import crc24q

GOOD_1005 = bytes.fromhex("d300133ed122033b5724612f8c9c990c0b06490e778bcc0884")


def _corrupt(frame: bytes) -> bytes:
    b = bytearray(frame)
    b[10] ^= 0xFF          # 改载荷，CRC 必失败
    return bytes(b)


def test_valid_frame_passes_byte_identical():
    g = Rtcm3CrcGate()
    out = g.feed(GOOD_1005)
    assert out == GOOD_1005, out.hex()
    assert g.frames_ok == 1 and g.frames_bad == 0
    assert g.snapshot()["bad_rate"] == 0.0


def test_frame_split_across_reads_is_reassembled():
    g = Rtcm3CrcGate()
    out = b""
    for i in range(0, len(GOOD_1005), 3):      # 3 字节一片，模拟任意 TCP/串口分段
        out += g.feed(GOOD_1005[i:i + 3])
    assert out == GOOD_1005, out.hex()
    assert g.frames_ok == 1


def test_corrupt_frame_is_dropped():
    g = Rtcm3CrcGate()
    out = g.feed(_corrupt(GOOD_1005))
    assert out == b"", out.hex()
    assert g.frames_bad >= 1 and g.frames_ok == 0
    assert g.dropped_bytes >= 1


def test_bad_frame_does_not_eat_next_good_frame():
    g = Rtcm3CrcGate()
    out = g.feed(_corrupt(GOOD_1005) + GOOD_1005)
    assert GOOD_1005 in out, out.hex()
    assert g.frames_ok >= 1 and g.frames_bad >= 1


def test_non_rtcm_stream_passes_through_untouched():
    """NMEA/UBX 这类非 RTCM3 源，在出现第一帧合法 RTCM3 之前必须原样放行。"""
    g = Rtcm3CrcGate()
    nmea = b"$GNGGA,000000.00,,,,,,,,,,*00\r\n"
    assert g.feed(nmea) == nmea
    assert g.snapshot()["stream_locked"] is False


def test_garbage_between_frames_dropped_after_lock():
    """确认是 RTCM3 流之后，帧间残渣不再上传（那些字节正是客户端解不出的原因）。"""
    g = Rtcm3CrcGate()
    g.feed(GOOD_1005)                       # 先锁定
    out = g.feed(b"\x11\x22\x33" + GOOD_1005)
    assert out == GOOD_1005, out.hex()
    assert g.dropped_bytes >= 3


def test_stale_partial_frame_is_flushed():
    g = Rtcm3CrcGate()
    g.feed(GOOD_1005[:10])                  # 只给半帧
    assert g.snapshot()["pending_bytes"] == 10
    g.flush_stale(now=10 ** 9)              # 强制判超时
    snap = g.snapshot()
    assert snap["pending_bytes"] == 0 and snap["truncated_frames"] == 1


def test_false_sync_bytes_never_leak():
    """假帧头（0xD3 出现在负载里）不能被当成帧放行，也不能让脏字节漏过去。"""
    g = Rtcm3CrcGate()
    g.feed(GOOD_1005)                            # 先锁定为 RTCM3 流
    junk = b"\xd3\x00\x13" + b"\xaa" * 19        # 声明 22 字节载荷，CRC 必失败
    out = g.feed(junk + GOOD_1005)
    assert b"\xaa" not in out, out.hex()
    assert g.frames_bad >= 1


def test_disabled_gate_is_pure_passthrough():
    g = Rtcm3CrcGate(enabled=False)
    bad = _corrupt(GOOD_1005)
    assert g.feed(bad) == bad
    assert g.frames_bad == 0


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("\n全部通过")
