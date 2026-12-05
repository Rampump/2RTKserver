# -*- coding: utf-8 -*-
"""LG290P 安全串口速率的回归测试。"""
import inspect
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from rtkserver.calibration.drivers.base import Channel, frame
from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver
from rtkserver.calibration import store
from rtkserver.calibration.service import CalibrationService
from rtkserver.calibration.writer import (
    NVM_REVERTED,
    CoordinateWriter,
    WriteFailed,
    WritePlan,
)
from rtkserver.core.config import DEFAULT_CONFIG


class _ModuleState:
    def __init__(self, baud):
        self.baud = int(baud)
        self.writes = []


class _SwitchingSerial:
    """模拟 LG290P：设置波特率后立即切换，旧通道收不到 ACK。"""

    def __init__(self, state, port, baud):
        self.state = state
        self.port = port
        self.baudrate = int(baud)
        self.is_open = True
        self._inbox = b''

    def _reply(self, text):
        self._inbox += frame(text).encode('ascii')

    def write(self, data):
        if not self.is_open or self.baudrate != self.state.baud:
            return 0
        body = data.decode('ascii', 'replace').strip().lstrip('$').split('*')[0]
        self.state.writes.append(body)
        if body == 'PQTMCFGUART,W,115200':
            # 真机行为：命令立即生效，ACK 已从新速率发出，旧对象收不到。
            self.state.baud = 115200
            return len(data)
        if body == 'PQTMCFGUART,R':
            self._reply(f'PQTMCFGUART,OK,1,{self.state.baud},8,0,1,0')
        elif body == 'PQTMSAVEPAR':
            self._reply('PQTMSAVEPAR,OK')
        return len(data)

    def read(self, size=256):
        if not self.is_open or self.baudrate != self.state.baud:
            return b''
        chunk = self._inbox[:size]
        self._inbox = self._inbox[size:]
        return chunk

    def reset_input_buffer(self):
        self._inbox = b''

    def flush(self):
        pass

    def close(self):
        self.is_open = False


class _BaudDriver:
    STANDARD_BAUD = 115200

    def __init__(self, channel, ok=True):
        self.channel = channel
        self.ok = ok
        self.calls = []

    def set_baud(self, baud):
        self.calls.append(int(baud))
        if not self.ok:
            return False, '模拟切速失败', {'error': 'switch_failed'}
        self.channel.baud = int(baud)
        return True, f'波特率已设为 {baud}', {
            'from_baud': 460800,
            'to_baud': int(baud),
        }

    def read_uart(self):
        return True, 'UART1', {'baud': int(self.channel.baud)}


class TestLG290PBaudSwitch(unittest.TestCase):
    def test_default_and_driver_standard_are_115200(self):
        self.assertEqual(int(DEFAULT_CONFIG['baud_rate']), 115200)
        self.assertEqual(LG290PDriver.STANDARD_BAUD, 115200)

    def test_switch_reopens_and_verifies_without_old_rate_ack(self):
        state = _ModuleState(460800)
        channel = Channel(port='FAKE', baud=460800)
        channel.serial_factory = lambda port, baud: _SwitchingSerial(state, port, baud)
        channel.open()
        driver = LG290PDriver(channel)

        with patch('rtkserver.calibration.drivers.quectel_lg290p.time.sleep'):
            ok, message, data = driver.set_baud(115200)

        self.assertTrue(ok, message)
        self.assertEqual(state.baud, 115200)
        self.assertEqual(channel.baud, 115200)
        self.assertEqual(data['from_baud'], 460800)
        self.assertEqual(data['to_baud'], 115200)
        self.assertFalse(data['reboot_required'])
        self.assertIn('PQTMCFGUART,W,115200', state.writes)

    def test_switch_failure_restores_original_rate(self):
        state = _ModuleState(460800)
        channel = Channel(port='FAKE', baud=460800)
        channel.serial_factory = lambda port, baud: _SwitchingSerial(state, port, baud)
        channel.open()
        driver = LG290PDriver(channel)
        driver.read_uart = lambda: (False, '新速率无应答', {'error': 'timeout'})

        with patch('rtkserver.calibration.drivers.quectel_lg290p.time.sleep'):
            ok, message, data = driver.set_baud(115200)

        self.assertFalse(ok)
        self.assertEqual(channel.baud, 460800)
        self.assertEqual(data['error'], 'switch_failed')
        self.assertIn('恢复原速率', message)


class TestWriterBaudNormalization(unittest.TestCase):
    def _writer(self, ok=True):
        channel = SimpleNamespace(baud=460800)
        driver = _BaudDriver(channel, ok=ok)
        events = []
        writer = CoordinateWriter(
            driver, channel=channel,
            on_baud_change=lambda old, new: events.append((old, new)),
            on_record=lambda record: None,
        )
        writer.result = {'warnings': [], 'steps': [], 'serial_baud': {}}
        plan = WritePlan.build(
            ecef=(-2519265.0514, 4849534.9045, 3277834.6432),
            method='manual',
        )
        writer._readonly = plan.method == 'external_rover'
        return writer, driver, channel, events, plan

    def test_standard_baud_is_applied_before_writes(self):
        writer, driver, channel, events, plan = self._writer()
        writer._step_standard_baud(plan)

        self.assertEqual(driver.calls, [115200])
        self.assertEqual(channel.baud, 115200)
        self.assertEqual(events, [(460800, 115200)])
        self.assertTrue(writer._touched)
        self.assertTrue(writer.result['serial_baud']['changed'])
        self.assertTrue(any('40%' in item for item in writer.result['warnings']))

    def test_high_rate_failure_blocks_before_coordinate_write(self):
        writer, _driver, _channel, _events, plan = self._writer(ok=False)
        with self.assertRaises(WriteFailed) as ctx:
            writer._step_standard_baud(plan)
        self.assertEqual(ctx.exception.step, 'BAUD_SETUP')
        self.assertIn('未写入坐标', ctx.exception.message)

    def test_survey_in_uses_same_standard_baud_path(self):
        writer, driver, channel, _events, _manual_plan = self._writer()
        plan = WritePlan.build_survey_in(profile='vendor')
        writer._step_standard_baud(plan)
        self.assertEqual(driver.calls, [115200])
        self.assertEqual(channel.baud, 115200)

    def test_survey_in_branch_runs_after_baud_normalization(self):
        source = inspect.getsource(CoordinateWriter.run)
        baud_at = source.index('self._step_standard_baud(plan)')
        survey_at = source.index("if plan.method == 'survey_in'")
        self.assertLess(baud_at, survey_at,
                        'survey-in 切模式前必须先统一串口安全速率')

    def test_readonly_and_restore_never_change_baud(self):
        writer, driver, _channel, _events, plan = self._writer()
        writer._readonly = True
        writer._step_standard_baud(plan)
        self.assertEqual(driver.calls, [])

        writer, driver, _channel, _events, plan = self._writer()
        plan.kind = 'restore'
        writer._step_standard_baud(plan)
        self.assertEqual(driver.calls, [])

    def test_unsaved_failure_restores_original_baud(self):
        writer, driver, channel, events, plan = self._writer()
        writer._step_standard_baud(plan)
        writer._saved = False
        writer._restore_standard_baud()

        self.assertEqual(channel.baud, 460800)
        self.assertEqual(driver.calls, [115200, 460800])
        self.assertEqual(events, [(460800, 115200), (115200, 460800)])
        self.assertTrue(writer.result['serial_baud']['restored'])

    def test_restart_rechecks_confirmed_baud(self):
        writer, _driver, channel, _events, plan = self._writer()
        writer._step_standard_baud(plan)
        writer._verify_baud_after_restart()

        self.assertTrue(writer.result['baud_verify']['ok'])
        self.assertEqual(writer.result['baud_verify']['actual'], 115200)

        channel.baud = 460800
        writer._verify_baud_after_restart()
        self.assertFalse(writer.result['baud_verify']['ok'])
        self.assertTrue(any('复核失败' in item for item in writer.result['warnings']))

    def test_restart_baud_recheck_ignores_unsupported(self):
        writer, driver, _channel, _events, plan = self._writer()
        writer._step_standard_baud(plan)
        driver.read_uart = lambda: (False, '不支持', {'err_code': 3})
        writer._verify_baud_after_restart()

        self.assertIsNone(writer.result['baud_verify']['ok'])
        self.assertFalse(writer.result['baud_verify']['supported'])
        self.assertFalse(any('复核失败' in item for item in writer.result['warnings']))

    def test_failure_path_invokes_baud_restore(self):
        writer, driver, channel, _events, plan = self._writer()
        writer._step_standard_baud(plan)
        writer._revert = lambda: (NVM_REVERTED, '模拟配置回写完成')
        error = WriteFailed('WRITE_COORD', '模拟写入失败')
        writer._finish_failure(error)

        self.assertEqual(channel.baud, 460800)
        self.assertEqual(driver.calls, [115200, 460800])
        self.assertTrue(writer.result['serial_baud']['restored'])


class TestServiceBaudSync(unittest.TestCase):
    def test_syncs_matching_data_source_port_after_persist(self):
        service = CalibrationService()
        lease = SimpleNamespace(port='COM3', baud=460800)
        result = {
            'serial_baud': {
                'from': 460800,
                'to': 115200,
                'current': 115200,
                'changed': True,
                'persisted': True,
            }
        }
        with patch('rtkserver.core.config.get_config',
                   return_value={'serial_port': 'COM3', 'baud_rate': '460800'}), \
                patch('rtkserver.calibration.service.store.save_confirmed_baud',
                      return_value=True) as confirmed, \
                patch('rtkserver.core.config.save_config') as save:
            service._sync_serial_baud(result, lease)

        save.assert_called_once_with({'baud_rate': 115200})
        confirmed.assert_called_once_with(
            port='COM3', baud=115200, persisted=True, module={})
        self.assertEqual(lease.baud, 115200)
        self.assertTrue(result['serial_baud']['settings_synced'])

    def test_does_not_change_another_configured_port(self):
        service = CalibrationService()
        lease = SimpleNamespace(port='COM3', baud=460800)
        result = {
            'serial_baud': {
                'from': 460800,
                'to': 115200,
                'current': 115200,
                'changed': True,
                'persisted': True,
            }
        }
        with patch('rtkserver.core.config.get_config',
                   return_value={'serial_port': 'COM9', 'baud_rate': '460800'}), \
                patch('rtkserver.calibration.service.store.save_confirmed_baud',
                      return_value=True), \
                patch('rtkserver.core.config.save_config') as save:
            service._sync_serial_baud(result, lease)

        save.assert_not_called()
        self.assertFalse(result['serial_baud']['settings_synced'])

    def test_confirmed_baud_is_available_by_same_port(self):
        original = store.CALIBRATION_DB
        try:
            with tempfile.TemporaryDirectory(prefix='2rtk-store-') as tmp:
                store.CALIBRATION_DB = tmp + '/calibration.db'
                store.init_db()
                ok = store.save_confirmed_baud(
                    port='COM3', baud=115200, persisted=True,
                    module={'sn': 'SN-BAUD', 'model_key': 'quectel_lg290p'})
                self.assertTrue(ok)
                confirmed = store.get_confirmed_baud_by_port('COM3')
        finally:
            store.CALIBRATION_DB = original

        self.assertEqual(confirmed['port'], 'COM3')
        self.assertEqual(confirmed['baud'], 115200)
        self.assertTrue(confirmed['persisted'])
        self.assertEqual(confirmed['module_sn'], 'SN-BAUD')


if __name__ == '__main__':
    unittest.main()
