"""数据面串口探测的协议完整性回归。"""
import unittest
from unittest.mock import patch

from rtkserver.calibration.proto.rtcm import _build_1005_frame
from rtkserver.sources import serial_source


class _FakeSerial:
    def __init__(self, data):
        self._data = data
        self.in_waiting = len(data)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def reset_input_buffer(self):
        pass

    def read(self, _size):
        data, self._data = self._data, b''
        self.in_waiting = 0
        return data


class _ChunkedSerial(_FakeSerial):
    def __init__(self, chunks):
        self._chunks = list(chunks)
        super().__init__(b'')

    def read(self, _size):
        if not self._chunks:
            return b''
        return self._chunks.pop(0)


class TestSerialSourceIntegrity(unittest.TestCase):
    def test_nmea_requires_valid_checksum(self):
        valid = b'$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47\r\n'
        invalid = valid.replace(b'*47', b'*00')

        self.assertTrue(serial_source._looks_like_nmea(valid))
        self.assertFalse(serial_source._looks_like_nmea(invalid))

    def test_probe_rejects_high_rtcm_bad_frame_rate(self):
        frame = _build_1005_frame(-2148744.1234, 4426641.5678, 4044655.9012)
        bad = frame[:-1] + bytes([frame[-1] ^ 0xFF])
        payload = frame * 4 + bad

        with patch.object(serial_source.serial, 'Serial',
                          return_value=_FakeSerial(payload)):
            verdict = serial_source._probe_serial('COM3', 460800, window=0.01)

        self.assertIsNone(verdict)

    def test_probe_accepts_clean_rtcm_stream(self):
        frame = _build_1005_frame(-2148744.1234, 4426641.5678, 4044655.9012)

        with patch.object(serial_source.serial, 'Serial',
                          return_value=_FakeSerial(frame * 4)):
            verdict = serial_source._probe_serial('COM3', 115200, window=0.01)

        self.assertEqual(verdict, 'rtcm')

    def test_probe_accepts_nmea_split_across_reads(self):
        valid = b'$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47\r\n'

        with patch.object(serial_source.serial, 'Serial',
                          return_value=_ChunkedSerial([valid[:20], valid[20:]])):
            verdict = serial_source._probe_serial('COM3', 115200, window=0.02)

        self.assertEqual(verdict, 'nmea')

    def test_detect_serial_tries_confirmed_baud_before_full_scan(self):
        calls = []

        def fake_probe(port, baud, **_kwargs):
            calls.append((port, baud))
            return 'rtcm' if (port, baud) == ('COM3', 115200) else None

        cfg = {'serial_port': 'COM3', 'baud_rate': 460800}
        with patch.object(serial_source, '_probe_serial', side_effect=fake_probe), \
                patch.object(serial_source.state, 'get_confirmed_serial_baud',
                             return_value={'port': 'COM3', 'baud': 115200,
                                           'at': '2026-12-05 20:00:00'}), \
                patch.object(serial_source, 'save_serial_config') as save:
            found = serial_source.detect_serial(cfg)

        self.assertEqual(found, ('COM3', 115200))
        self.assertEqual(calls, [('COM3', 460800), ('COM3', 115200)])
        save.assert_called_once_with('COM3', 115200)


if __name__ == '__main__':
    unittest.main()
