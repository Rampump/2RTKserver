# -*- coding: utf-8 -*-
"""最终模式 NMEA 收敛策略测试。"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from rtkserver.calibration import store
from rtkserver.calibration.output_policy import resolve_nmea_finish
from rtkserver.calibration.service import CalibrationService
from rtkserver.calibration.writer import CoordinateWriter


class TestResolveNmeaFinish(unittest.TestCase):
    def test_rover_to_base_silences_all_supported_nmea(self):
        decision = resolve_nmea_finish(
            'rover', 'base',
            {'GGA': 1, 'GSA': 1, 'GSV': 1, 'RMC': 1, 'VTG': 1},
            {'GGA': 1, 'GSA': 1, 'GSV': 0, 'RMC': 1, 'VTG': 1, 'FIXRATE': 100},
            ('GGA', 'GSA', 'GSV', 'RMC', 'VTG', 'GLL', 'ZDA'))

        self.assertEqual(decision['action'], 'silence')
        self.assertEqual(set(decision['rates'].values()), {0})
        self.assertEqual(set(decision['rates']),
                         {'GGA', 'GSA', 'GSV', 'RMC', 'VTG', 'GLL', 'ZDA'})

    def test_base_to_base_restores_only_readable_original_values(self):
        decision = resolve_nmea_finish(
            'base', 'base',
            {'GGA': 1, 'GSV': 0, 'VTG': None},
            {'GGA': 1, 'GSV': 0, 'VTG': 0, 'FIXRATE': 100},
            ('GGA', 'GSV', 'VTG'))

        self.assertEqual(decision['action'], 'restore')
        self.assertEqual(decision['rates'], {'GGA': 1, 'GSV': 0})
        self.assertEqual(decision['unread'], ['VTG'])

    def test_unknown_origin_to_base_is_conservative(self):
        decision = resolve_nmea_finish(
            'unknown', 'base', {'GGA': 1}, {'GGA': 1}, ('GGA', 'GSA'))
        self.assertEqual(decision['action'], 'silence')
        self.assertEqual(decision['rates'], {'GGA': 0, 'GSA': 0})


class _OutputDriver:
    NMEA_OUTPUTS = ('GGA', 'GSA', 'GSV', 'GLL', 'VTG', 'RMC', 'ZDA')

    def __init__(self):
        self.rates = {}
        self.fix_rate = None

    def set_message_rate(self, name, rate):
        self.rates[name] = rate
        return True, 'OK', {}

    def get_message_rate(self, name):
        return True, 'OK', {'fields': [self.rates.get(name, 0)]}

    def set_fix_rate(self, ms):
        self.fix_rate = ms
        return True, 'OK', {}


class TestWriterTargetConvergence(unittest.TestCase):
    def _writer(self, before_mode):
        driver = _OutputDriver()
        writer = CoordinateWriter(driver=driver, channel=None)
        writer.result = {'warnings': [], 'steps': []}
        writer._nmea_orig = {
            'before_mode': before_mode,
            'rates': {
                'GGA': 1, 'GSA': 1, 'GSV': 1, 'GLL': 1,
                'VTG': 1, 'RMC': 1, 'ZDA': 1,
            },
            'fix_rate': 1000,
            'configured': {
                'GGA': 1, 'GSA': 1, 'GSV': 0, 'GLL': 0,
                'VTG': 0, 'RMC': 0, 'ZDA': 0, 'FIXRATE': 100,
            },
        }
        return writer, driver

    def test_rover_to_base_never_reopens_rover_nmea(self):
        writer, driver = self._writer('rover')
        writer._converge_nmea_for_target_mode(
            SimpleNamespace(kind='write', mode='base'))

        self.assertEqual(driver.rates['GGA'], 0)
        self.assertEqual(driver.rates['GSA'], 0)
        self.assertEqual(driver.rates['GSV'], 0)
        self.assertNotIn(1, driver.rates.values())
        self.assertEqual(driver.fix_rate, 1000)
        self.assertEqual(writer.result['nmea_finalize']['action'], 'silence')

    def test_restore_task_bypasses_target_convergence(self):
        writer, driver = self._writer('rover')
        writer._converge_nmea_for_target_mode(
            SimpleNamespace(kind='restore', mode='base'))
        self.assertEqual(driver.rates, {})
        self.assertIsNone(driver.fix_rate)

    def test_base_purity_warning_is_nonfatal(self):
        writer, _driver = self._writer('rover')
        writer._classify_output = lambda seconds: {
            'sentences': True, 'lines': 3, 'kinds': ['GGA'],
            'rtcm': True, 'frames': 8,
        }
        writer._verify_base_stream_purity(SimpleNamespace(mode='base'))

        self.assertFalse(writer.result['base_stream_purity']['clean'])
        self.assertEqual(writer.result['base_stream_purity']['nmea_lines'], 3)
        self.assertTrue(any('仍收到 3 条' in item for item in writer.result['warnings']))


class TestRoverOutputArchive(unittest.TestCase):
    def test_save_and_read_roundtrip(self):
        old_db = store.CALIBRATION_DB
        with tempfile.TemporaryDirectory() as tmpdir:
            store.CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')
            try:
                store.init_db()
                profile = {
                    'before_mode': 'rover',
                    'rates': {'GGA': 1, 'RMC': 1, 'GSV': 0},
                    'fix_rate': 1000,
                    'captured_at': '2026-12-05 12:00:00',
                    'module': {
                        'sn': 'SN123', 'model_key': 'lg290p',
                        'display_name': 'Quectel LG290P', 'port': 'COM3',
                    },
                }
                self.assertTrue(store.save_rover_output_profile(profile))
                got = store.get_rover_output_profile(
                    sn='SN123', model_key='lg290p', port='COM3')
                self.assertIsNotNone(got)
                self.assertEqual(got['rates'], profile['rates'])
                self.assertEqual(got['fix_rate'], 1000)
                by_port = store.get_rover_output_by_port('COM3')
                self.assertEqual(by_port['rates'], profile['rates'])
            finally:
                store.CALIBRATION_DB = old_db


class _RestoreDriver:
    RESTART_REQUIRED = False
    MODEL_KEY = 'lg290p'

    def __init__(self, mode='rover'):
        self.mode = mode
        self.rates = {}
        self.fix_rate = None
        self.saved = False

    def info(self):
        return True, 'OK', {
            'sn': 'SN123', 'model_key': 'lg290p',
            'display_name': 'Quectel LG290P',
        }

    def get_mode(self):
        return True, 'OK', {'mode': self.mode}

    def restore_outputs(self, snapshot):
        self.rates.update(snapshot['rates'])
        return True, 'OK', {'restored': list(snapshot['rates'])}

    def set_fix_rate(self, ms):
        self.fix_rate = ms
        return True, 'OK', {}

    def get_message_rate(self, name):
        return True, 'OK', {'fields': [self.rates.get(name, 0)]}

    def save(self):
        self.saved = True
        return True, 'OK', {}


class TestRestoreRoverOutputs(unittest.TestCase):
    def test_restore_requires_rover_and_applies_archive(self):
        old_db = store.CALIBRATION_DB
        with tempfile.TemporaryDirectory() as tmpdir:
            store.CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')
            try:
                store.init_db()
                store.save_rover_output_profile({
                    'rates': {'GGA': 1, 'RMC': 1, 'GSV': 0},
                    'fix_rate': 1000,
                    'captured_at': '2026-12-05 12:00:00',
                    'module': {
                        'sn': 'SN123', 'model_key': 'lg290p',
                        'display_name': 'Quectel LG290P', 'port': 'COM3',
                    },
                })
                service = CalibrationService()
                service._task_id = 'TEST'
                with patch.object(service, '_set_stage'), \
                        patch.object(service, '_record_events'):
                    driver = _RestoreDriver('rover')
                    report = service._run_restore_outputs(
                        driver, SimpleNamespace(port='COM3'), {})
                self.assertEqual(driver.rates, {'GGA': 1, 'RMC': 1, 'GSV': 0})
                self.assertEqual(driver.fix_rate, 1000)
                self.assertTrue(driver.saved)
                self.assertIn('已恢复', report['summary']['headline'])
            finally:
                store.CALIBRATION_DB = old_db

    def test_restore_refuses_to_switch_base_to_rover(self):
        old_db = store.CALIBRATION_DB
        with tempfile.TemporaryDirectory() as tmpdir:
            store.CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')
            try:
                store.init_db()
                store.save_rover_output_profile({
                    'rates': {'GGA': 1},
                    'module': {
                        'sn': 'SN123', 'model_key': 'lg290p',
                        'display_name': 'Quectel LG290P', 'port': 'COM3',
                    },
                })
                service = CalibrationService()
                service._task_id = 'TEST'
                with patch.object(service, '_set_stage'):
                    with self.assertRaisesRegex(Exception, '当前是 base'):
                        service._run_restore_outputs(
                            _RestoreDriver('base'), SimpleNamespace(port='COM3'), {})
            finally:
                store.CALIBRATION_DB = old_db


if __name__ == '__main__':
    unittest.main()
