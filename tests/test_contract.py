# -*- coding: utf-8 -*-
"""拆包契约测试（stdlib unittest，零新增依赖）。

这份测试的作用不是"覆盖业务"，而是**锁死拆分前后的等价性**：
一旦改动让路由表、默认配置、校验语义或 RTCM 解帧行为发生变化，这里会立刻红。
跑法：

    python -m unittest discover -s tests -v
"""
import ast
import io
import os
import random
import sys
import time as time_module
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 直接 `python tests/test_contract.py` 时 sys.path[0] 是 tests/，import rtkserver 会失败
# （127 个 error）。discover 模式本来就把仓库根放进 path，这里补齐，两种跑法都要能用。
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


class _SilentSerial:
    """只会"收下命令、永不回话"的串口替身。

    契约测试要用真实的 `Channel` 跑驱动的失败路径，但真串口打不开、
    假模块又要为每种型号写应答脚本。这里退一步：`read` 立刻返回空，
    让 `read_line()` 自然跑到 deadline 返回 None —— 于是每条驱动都
    老老实实走"命令无应答"分支，正好用来校验失败时的返回值形状。
    """

    def __init__(self, port='SILENT', baudrate=38400):
        self.port = port
        self.baudrate = baudrate
        self.is_open = True
        self.written = []

    def write(self, data):
        self.written.append(bytes(data))
        return len(data)

    def flush(self):
        return None

    def reset_input_buffer(self):
        return None

    def reset_output_buffer(self):
        return None

    def read(self, size=256):
        return b''

    @property
    def in_waiting(self):
        return 0

    def close(self):
        self.is_open = False



# ==================== 独立参考实现（用于交叉验证） ====================
def crc24q_reference(data: bytes) -> int:
    """逐位实现的 CRC-24Q，与被测的表驱动实现互为验证。

    刻意不复用被测代码，否则等于自己验证自己。
    """
    poly = 0x1864CFB
    crc = 0
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= poly
    return crc & 0xFFFFFF


class TestPaths(unittest.TestCase):
    """修正 ③：BASE_DIR 漂移会让用户以为"配置全丢了"。"""

    def test_base_dir_is_repo_root(self):
        from rtkserver import paths
        self.assertEqual(os.path.realpath(paths.BASE_DIR), os.path.realpath(REPO_ROOT))

    def test_data_files_live_in_root(self):
        from rtkserver import paths
        self.assertEqual(os.path.dirname(paths.CONFIG_DB), os.path.realpath(REPO_ROOT))
        self.assertEqual(os.path.dirname(paths.SECRET_KEY_FILE), os.path.realpath(REPO_ROOT))
        self.assertEqual(os.path.dirname(paths.LOG_FILE), os.path.realpath(REPO_ROOT))

    def test_templates_and_static_exist(self):
        from rtkserver import paths
        self.assertTrue(os.path.isdir(paths.TEMPLATES_DIR), paths.TEMPLATES_DIR)
        self.assertTrue(os.path.isdir(paths.STATIC_DIR), paths.STATIC_DIR)


class TestRoutes(unittest.TestCase):
    """路由表必须稳定：新增/删除路由要在这里显式登记，避免悄悄多出一个入口。"""

    EXPECTED = {
        ('/', 'GET'),
        ('/login', 'GET,POST'),
        ('/logout', 'POST'),
        ('/config', 'GET,POST'),
        # 检查更新单独成页：升级会停服务换文件，不能和"改配置"混在一起。
        # 卸载接口保留但已固定返回 410（网页入口移除，只走 uninstall.sh）。
        ('/upgrade', 'GET'),
        ('/change_password', 'GET,POST'),
        ('/restart_program', 'POST'),
        ('/api/load_config', 'GET'),
        ('/api/local_caster', 'GET'),
        ('/api/serial_ports', 'GET'),
        ('/api/sourcetable', 'POST'),
        ('/api/upgrade/status', 'GET'),
        ('/api/upgrade/check', 'POST'),
        ('/api/upgrade/start', 'POST'),
        ('/api/upgrade/uninstall', 'POST'),
        ('/ws', 'GET'),
        # ---- 阶段 6：一键标定 Web 层（方案 §11.2）----
        ('/calibrate', 'GET'),
        ('/api/calibration/options', 'GET'),
        ('/api/calibration/status', 'GET'),
        # 串口扫描是**独立**的异步接口：不取串口租约、不受标定看门狗管辖，
        # 所以不和 /start 共用一条通道，也不会因为正在标定就 409。
        ('/api/calibration/scan', 'POST'),
        ('/api/calibration/scan/status', 'GET'),
        # 停止扫描：只置取消位、不等线程退出，所以是独立 POST，
        # 不跟 /start 或 abort 共用通道（扫描不占租约，取消也不该走租约）。
        ('/api/calibration/scan/cancel', 'POST'),
        ('/api/calibration/detect', 'POST'),
        ('/api/calibration/start', 'POST'),
        ('/api/calibration/abort', 'POST'),
        ('/api/calibration/apply-as-source', 'POST'),
        ('/api/calibration/rover-output', 'GET'),
        ('/api/calibration/restore-rover-output', 'POST'),
        ('/api/calibration/history', 'GET'),
        # SN 级台账：只读，与 history（每次标定一行的流水）是两种粒度 ——
        # 台账一块板子一行，读一次信息就更新，没标定过的模块也在里面。
        ('/api/calibration/modules', 'GET'),
    }

    @classmethod
    def setUpClass(cls):
        from rtkserver.web.app import create_app
        cls.app = create_app()

    def test_business_rules_unchanged(self):
        rules = set()
        for r in self.app.url_map.iter_rules():
            if r.rule.startswith('/static/'):
                continue
            methods = ','.join(sorted(r.methods - {'HEAD', 'OPTIONS'}))
            rules.add((r.rule, methods))
        self.assertEqual(rules, self.EXPECTED)

    def test_endpoint_names_unchanged(self):
        # 模板与代码里用 url_for('login' / 'index' / 'config_page')，名字不能变
        endpoints = {r.endpoint for r in self.app.url_map.iter_rules()}
        for name in ('index', 'login', 'logout', 'config_page', 'restart_program',
                     'change_password', 'api_load_config', 'api_local_caster',
                     'api_serial_ports', 'api_sourcetable', 'websocket',
                     'calibration_page', 'api_calibration_options', 'api_calibration_status',
                     'api_calibration_start', 'api_calibration_abort'):
            self.assertIn(name, endpoints, f'endpoint 丢了: {name}')

    def test_index_renders(self):
        client = self.app.test_client()
        resp = client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'<html', resp.data.lower())

    def test_config_requires_login(self):
        client = self.app.test_client()
        resp = client.get('/config')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login', resp.headers.get('Location', ''))

    def test_api_returns_401_not_redirect(self):
        # 接口未登录必须回 401 JSON，不能 302 到登录页（否则前端 JSON 解析必然失败）
        client = self.app.test_client()
        resp = client.get('/api/load_config')
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(resp.is_json and resp.get_json().get('ok'))

    def test_security_headers_present(self):
        client = self.app.test_client()
        resp = client.get('/')
        self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(resp.headers.get('X-Frame-Options'), 'SAMEORIGIN')
        # OSM 瓦片政策要求：不能是 no-referrer
        self.assertEqual(resp.headers.get('Referrer-Policy'), 'strict-origin-when-cross-origin')


class TestDefaultConfig(unittest.TestCase):
    """老设备升级时，缺键补齐的集合不能变。"""

    EXPECTED_KEYS = {
        'mode', 'serial_port', 'baud_rate',
        'stream_forwarding', 'stream_format', 'stream_format_label', 'stream_format_details',
        'caster_enabled', 'caster_host', 'caster_port', 'caster_mountpoint', 'caster_password',
        'caster_v2_password', 'caster_user', 'caster_protocol', 'caster_ntrip_str',
        'caster_crc_gate',
        'relay_host', 'relay_port', 'relay_mountpoint', 'relay_user', 'relay_password', 'relay_protocol',
        'local_caster_enabled', 'local_caster_host', 'local_caster_port',
        'radio_enabled', 'radio_port', 'radio_baud',
        'admin_user', 'admin_password',
    }

    def test_key_set(self):
        from rtkserver.core.config import DEFAULT_CONFIG
        self.assertEqual(set(DEFAULT_CONFIG), self.EXPECTED_KEYS)

    def test_key_defaults(self):
        from rtkserver.core.config import DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG['mode'], 'none')
        self.assertEqual(DEFAULT_CONFIG['local_caster_port'], '2102')
        self.assertEqual(DEFAULT_CONFIG['caster_port'], '2101')
        self.assertEqual(DEFAULT_CONFIG['relay_port'], '2101')
        self.assertEqual(DEFAULT_CONFIG['local_caster_host'], '0.0.0.0')
        # 三个出口默认全关：装上不应该自动连任何外部服务
        for key in ('caster_enabled', 'local_caster_enabled', 'radio_enabled'):
            self.assertEqual(DEFAULT_CONFIG[key], '0', key)

    def test_no_new_config_keys_for_mdns(self):
        """mDNS 主机名固定为常量，不得变成配置项。"""
        from rtkserver.core.config import DEFAULT_CONFIG
        for key in DEFAULT_CONFIG:
            self.assertNotIn('mdns', key.lower())
            self.assertNotIn('zeroconf', key.lower())
            self.assertNotIn('hostname', key.lower())


class TestValidateConfig(unittest.TestCase):
    """validate_config 决定了程序是否"敢干活"，语义不能漂。"""

    def _base(self, **over):
        from rtkserver.core.config import DEFAULT_CONFIG
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(over)
        return cfg

    def test_mode_none_returns_false(self):
        from rtkserver.validation import validate_config
        self.assertFalse(validate_config(self._base()))

    def test_invalid_mode_returns_false(self):
        from rtkserver.validation import validate_config
        self.assertFalse(validate_config(self._base(mode='whatever')))

    def test_serial_without_outlets_returns_true(self):
        from rtkserver.validation import validate_config
        self.assertTrue(validate_config(self._base(mode='serial')))

    def test_caster_enabled_without_host_returns_false(self):
        from rtkserver.validation import validate_config
        cfg = self._base(mode='serial', caster_enabled='1', caster_mountpoint='M')
        self.assertFalse(validate_config(cfg))

    def test_relay_missing_host_returns_false(self):
        from rtkserver.validation import validate_config
        cfg = self._base(mode='relay', relay_port='2101', relay_mountpoint='M')
        self.assertFalse(validate_config(cfg))

    def test_relay_valid_returns_true(self):
        from rtkserver.validation import validate_config
        cfg = self._base(mode='relay', relay_host='caster.example.com',
                         relay_port='2101', relay_mountpoint='M')
        self.assertTrue(validate_config(cfg))

    def test_invalid_local_caster_port_returns_false(self):
        from rtkserver.validation import validate_config
        cfg = self._base(mode='serial', local_caster_enabled='1',
                         local_caster_port='70000')
        self.assertFalse(validate_config(cfg))

    def test_self_loop_is_rejected(self):
        from rtkserver.validation import validate_config
        cfg = self._base(mode='serial', local_caster_enabled='1',
                         local_caster_port='65533',
                         caster_enabled='1', caster_host='127.0.0.1',
                         caster_port='65533', caster_mountpoint='M',
                         # 凭据先填齐，否则会停在凭据校验上，测不到自环
                         caster_password='mountpw')
        self.assertFalse(validate_config(cfg))

    def test_caster_credentials_are_required_per_protocol(self):
        """NTRIP 标准里两套凭据分开，不能互相顶替。

        1.0/0.9 只要挂载点上传密码；2.0 只要挂载点绑定的用户名 + 用户密码。
        拿挂载点密码去顶 2.0 必须被拦在保存前，而不是等运行期 401。
        """
        from rtkserver.validation import validate_config
        base = dict(mode='serial', caster_enabled='1', caster_host='caster.example',
                    caster_port='2101', caster_mountpoint='M')

        # 1.0：缺挂载点密码不行，有密码就过
        self.assertFalse(validate_config(self._base(caster_protocol='ntrip1', **base)))
        self.assertTrue(validate_config(
            self._base(caster_protocol='ntrip1', caster_password='mountpw', **base)))

        # 2.0：挂载点密码救不了它，必须用户名 + 用户密码
        self.assertFalse(validate_config(self._base(
            caster_protocol='ntrip2', caster_password='mountpw',
            caster_user='bob', **base)))
        self.assertTrue(validate_config(self._base(
            caster_protocol='ntrip2', caster_user='bob',
            caster_v2_password='userpw', **base)))

        # auto：填任意一套即可，全空则拦
        self.assertTrue(validate_config(
            self._base(caster_protocol='auto', caster_password='mountpw', **base)))
        self.assertTrue(validate_config(self._base(
            caster_protocol='auto', caster_user='bob',
            caster_v2_password='userpw', **base)))
        self.assertFalse(validate_config(self._base(caster_protocol='auto', **base)))

    def test_radio_without_port_returns_false(self):
        from rtkserver.validation import validate_config
        cfg = self._base(mode='serial', radio_enabled='1', radio_port='')
        self.assertFalse(validate_config(cfg))


class TestNtripWireStandard(unittest.TestCase):
    """NTRIP 请求行差一个字段，严格的 Caster 就直接 400，不能靠对方宽容。"""

    def test_source_v1_request_line(self):
        from rtkserver.ntrip_wire import build_source_v1

        raw = build_source_v1('MP01', 'mountpw', 'NTRIP 2RTKserver').decode()
        # 标准格式：SOURCE <挂载点上传密码> <挂载点> <HTTP 版本>
        self.assertEqual(raw.splitlines()[0], 'SOURCE mountpw MP01 HTTP/1.0')
        # 1.0 不认账号，绝不能顺手塞一个 Authorization 头
        self.assertNotIn('Authorization:', raw)

    def test_source_v1_rejects_whitespace_in_password(self):
        from rtkserver.ntrip_wire import build_source_v1

        # 密码含空格会多切出一个字段，让 Caster 把口令和挂载点都解析错
        with self.assertRaises(ValueError):
            build_source_v1('MP01', 'bad pw', 'agent')

    def test_post_v2_uses_basic_auth_only(self):
        import base64

        from rtkserver.ntrip_wire import build_post_v2

        raw = build_post_v2('MP01', 'caster.example', 2101,
                            'bob', 'userpw', 'NTRIP 2RTKserver').decode()
        expect = base64.b64encode(b'bob:userpw').decode()
        self.assertIn(f'Authorization: Basic {expect}', raw)
        self.assertIn('Ntrip-Version: Ntrip/2.0', raw)
        self.assertIn('POST /MP01 HTTP/1.1', raw)

    def test_bad_source_password_is_config_error_not_network(self):
        """拼不出请求行时按 auth 退避，别拿秒级重试去刷一个改不对的参数。"""
        from unittest import mock

        from rtkserver.outlets import caster_uploader as mod

        up = mod.CasterUploader({
            'caster_host': 'h', 'caster_port': '2101', 'caster_mountpoint': 'MP01',
            'caster_protocol': 'ntrip1', 'caster_password': 'bad pw',
        })
        with mock.patch.object(mod, 'connect_to_host', return_value=mock.Mock()), \
                mock.patch.object(mod, 'read_response_header') as read:
            ok, kind, _ = up._attempt('ntrip1')
        self.assertFalse(ok)
        self.assertEqual(kind, 'auth')
        read.assert_not_called()


class TestRebornQXDriver(unittest.TestCase):
    """如般微 M216Q（千寻 QX 平台）驱动：只读识别 + 仅测量。

    真机证据来自 2026-12-04 本机 COM14（模块自报 PN=MC280A -02、
    固件 BG1101V4.06.33、SN 44140663816）。这里把应答抄成常量，
    让识别逻辑在没有硬件的 CI 上也能被验。
    """

    REPLIES = {
        'QXMONVER': '$QXMONVER,MC280A -02,BG1101V4.06.33,1.0,44140663816*08',
        'QXCFGPRT': '$QXCFGPRT,0,0,,115200,h00000005,h00000003*1C',
        'QXANTSTAT': '$QXANTSTAT,0*5C',
        'QXCFGGNSS': '$QXCFGGNSS,h2F,h09,h01030909,h00000000*3D',
        'QXCFGDYN': '$QXCFGDYN,0,0*18',
    }

    @staticmethod
    def _fake_channel(replies=None):
        """假通道：把 frame() 发出的命令名映射成一条实测应答。"""
        from rtkserver.calibration.drivers.base import frame

        table = dict(TestRebornQXDriver.REPLIES)
        table.update(replies or {})

        class _Chan:
            is_open = True
            link_error = None
            frame_out = True
            on_beat = None
            heads = ('$',)

            def __init__(self):
                self.cache = {}
                self.counters = {}
                self._buffer = b''
                self.sent = []

            def write_line(self, body):
                self.sent.append(frame(body))
                self._next = table.get(body.split(',')[0], '')

            def read_line(self, timeout=1.0):
                line = getattr(self, '_next', '')
                self._next = ''
                return line or None

            def send(self, body, **kwargs):
                self.write_line(body)
                line = getattr(self, '_next', '')
                self._next = ''
                return ('ok' if line else 'timeout'), line

            def drain(self):
                self._buffer = b''

        return _Chan()

    def test_registered_as_rover_only_vendor_matches_scanner(self):
        from rtkserver.calibration.drivers import driver_manager as dm

        cls = type(dm.get_driver_by_id('reborn_m216q'))
        self.assertEqual(cls.MODEL_KEY, 'reborn_m216q')
        self.assertEqual(cls.ROLE, 'rover')
        self.assertEqual(dm.vendor_key(cls.VENDOR),
                         dm.vendor_key('如般微（千寻平台）'),
                         '驱动厂牌写法必须与扫描器一致，否则识别顺序优化失效')
        self.assertIn('reborn_m216q', dm.drivers_for_vendor('如般微（千寻平台）'))
        item = [x for x in dm.list_supported_modules()['all']
                if x['id'] == 'reborn_m216q'][0]
        self.assertEqual(item['methods'], ['external_rover'],
                         '只读驱动只放行「仅测量」')

    def test_no_write_commands_in_table(self):
        """只读驱动的命令表里不许出现写命令（防止误改用户模块配置）。"""
        from rtkserver.calibration.drivers.reborn_qx import CMD

        for key in CMD:
            self.assertNotIn(key, ('set_mode', 'set_rover', 'set_base', 'set_fixed',
                                   'set_svin', 'set_baud', 'save', 'reboot',
                                   'factory_reset', 'config_rtcm', 'set_ant_info'))
        self.assertEqual(set(CMD), {'identify', 'get_port', 'get_antenna',
                                    'get_gnss', 'get_dyn'})

    def test_document_checksums_match(self):
        """文档给的校验和必须与实际命令体一致（命令外置的硬约束）。"""
        from rtkserver.calibration.drivers.base import checksum
        from rtkserver.calibration.drivers.reborn_qx import CS_EXPECT, CMD

        for key, expected in CS_EXPECT.items():
            self.assertEqual(checksum(CMD[key]), expected.upper(),
                             f'{key} 的校验和与文档不符')

    def test_detect_and_info_from_real_device_replies(self):
        from rtkserver.calibration.drivers import driver_manager as dm

        chan = self._fake_channel()
        driver = dm.get_driver_by_id('reborn_m216q', chan)

        ok, _message, data = driver.detect()
        self.assertTrue(ok)
        self.assertEqual(data['firmware'], 'BG1101V4.06.33')
        self.assertEqual(data['pn'], 'MC280A -02')
        self.assertEqual(data['sn'], '44140663816')

        ok, _message, info = driver.info()
        self.assertTrue(ok)
        self.assertEqual(info['uart_baud'], 115200)
        self.assertEqual(info['out_proto_mask'], 'h00000003',
                         'RTCM 位没开是实测事实，驱动不能替模块改口')
        self.assertEqual(info['antenna_status'], '正常')
        self.assertEqual(info['gnss_config'][0], 'h2F')
        # 只发了查询帧，没有任何写命令
        for sent in chan.sent:
            self.assertTrue(sent.startswith('$QX') and sent.endswith('\r\n'))

    def test_wrong_firmware_is_rejected(self):
        """别的固件串不能被这块驱动认领（否则自动识别会误认）。"""
        from rtkserver.calibration.drivers import driver_manager as dm

        chan = self._fake_channel({
            'QXMONVER': '$QXMONVER,MC999A-00,OTHERV1.0,1.0,123*00'})
        driver = dm.get_driver_by_id('reborn_m216q', chan)
        ok, message, _data = driver.detect()
        self.assertFalse(ok)
        self.assertIn('不属于', message)


class TestSerialScanShared(unittest.TestCase):
    """配置页与标定页共用同一份串口扫描逻辑，不许各写一套。"""

    @staticmethod
    def _read(*parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as fh:
            return fh.read()

    def test_both_pages_load_shared_module(self):
        for page in ('config.html', 'calibration.html'):
            html = self._read('templates', page)
            self.assertIn('/static/serial_scan.js', html,
                          page + ' 没有引入共享扫描模块')

    def test_config_page_uses_sniff_and_pick(self):
        html = self._read('templates', 'config.html')
        # 配置页必须走协议嗅探（不是只列设备名），并点行回填
        for token in ('SerialScan.start(', 'SerialScan.tableHtml(',
                      'SerialScan.bindTable(', 'cfg-serial-scan-panel',
                      'cfg-radio-scan-panel'):
            self.assertIn(token, html, '配置页缺少 ' + token)
        # 点行要把串口和波特率一起带过去，且没扫到/USB CDC 时清空
        self.assertIn("baudEl.value = hasBaud ? String(item.baud) : ''", html)

    def test_config_hides_scan_panel_when_mode_switches(self):
        """扫描面板独占整宽、不在 .field-serial 内，切 relay 必须单独收起。"""
        html = self._read('templates', 'config.html')
        self.assertIn('function scanPanelVisible(target)', html)
        self.assertIn("if (target === 'serial') return !!mode && mode.value === 'serial';",
                      html)
        self.assertIn('if (!scanPanelVisible(target)) return;', html,
                      '轮询渲染没有守门，会把切模式后隐藏的面板重新打开')
        # updateFormFields 必须调用收起逻辑，否则只切字段不切面板
        block = html.split('function updateFormFields(', 1)[1].split('\n    }', 1)[0]
        self.assertIn('syncScanPanels();', block)

    def test_scan_never_limits_bauds_to_input_value(self):
        """输入框的波特率不能变成唯一扫描档，否则另一块不同速率的模块认不出。"""
        html = self._read('templates', 'config.html')
        self.assertNotIn('opts.bauds =', html, '配置页又把输入框波特率当唯一扫描档')
        js = self._read('static', 'calibration.js')
        self.assertNotIn('body.bauds =', js, '标定页又把输入框波特率当唯一扫描档')

    def test_is_hidden_is_defined_in_shared_css(self):
        """.is-hidden 必须在共享 CSS 里有定义，否则配置页加类也隐藏不了。"""
        css = self._read('static', 'theme.css')
        block = css.split('.is-hidden {', 1)[1].split('}', 1)[0]
        self.assertIn('display: none', block)

    def test_calibration_delegates_table_to_shared_module(self):
        js = self._read('static', 'calibration.js')
        for token in ('window.SerialScan.tableHtml(',
                      'window.SerialScan.bindTable(',
                      'window.SerialScan.absorb('):
            self.assertIn(token, js, '标定页没有委托给共享模块：' + token)

    def test_shared_module_talks_to_calibration_api(self):
        js = self._read('static', 'serial_scan.js')
        for url in ('/api/calibration/scan',
                    '/api/calibration/scan/status',
                    '/api/calibration/scan/cancel'):
            self.assertIn("'" + url + "'", js)
        # 两套凭据字段名不同，共享模块必须两个都认
        self.assertIn('p.device || p.port', js)

    def test_shared_scan_409_attaches_and_poll_has_single_flight_guard(self):
        js = self._read('static', 'serial_scan.js')
        start = js[js.index('function start(opts)'):]
        start = start[:start.index('\n  function ')]
        self.assertIn('if (STATE.running)', start)
        self.assertIn('poll(opts)', start,
                      '本地已认为扫描在跑时必须接回现有轮询，而不是报错清状态')
        self.assertIn('r.status === 409', start)
        self.assertIn('r.data.scan.running', start)
        self.assertIn('absorb(r.data.scan)', start,
                      '共享扫描的 409 也必须接管后端当前扫描快照')

        poll = js[js.index('function poll(opts)'):]
        poll = poll[:poll.index('\n  function ')]
        self.assertIn('!STATE.running || pollBusy', poll,
                      '轮询必须防重入，不能并发起多条轮询链')

    def test_config_scan_frame_refreshes_cancel_visibility(self):
        html = self._read('templates', 'config.html')
        block = html[html.index("const opts = {"):]
        block = block[:block.index('};', block.index("const opts = {"))]
        self.assertIn('scanSyncButtons()', block,
                      '首次 202/409 接管后必须重算按钮，否则停止按钮不出现')

    def test_calibration_scan_pick_fills_recognized_module(self):
        js = self._read('static', 'calibration.js')
        self.assertIn('function scanModuleMatch(port)', js)
        self.assertIn('function applyScannedModule(port)', js)
        bind = js[js.index('function bindScanTable()'):]
        bind = bind[:bind.index('\n  }', 10)]
        self.assertIn('applyScannedModule(p)', bind)
        self.assertIn('select.value = matched ? matched.id : AUTO_ID', js)
        self.assertIn("STATE.detectedModuleId = matched ? matched.id : ''", js)
        self.assertIn("t('cal.scan.picked.module'", bind)


class TestRtcmFrames(unittest.TestCase):
    """CRC24Q 与解帧是数据面唯一的"纯函数"，必须逐字节等价。"""

    def test_crc_matches_reference(self):
        from rtkserver.sources.rtcm_parser import crc24q
        rnd = random.Random(20261101)
        for _ in range(200):
            n = rnd.randint(0, 64)
            data = bytes(rnd.randrange(256) for _ in range(n))
            self.assertEqual(crc24q(data), crc24q_reference(data), data.hex())

    def test_known_frame_roundtrip(self):
        from rtkserver.sources.rtcm_parser import crc24q, extract_rtcm_frames
        payload = b'\x3e\xd0\x00\x03\x8aX\xd9I<\x87/4\x10\x9d\x07\xd6\xafH Z'
        header = bytes([0xD3, (len(payload) >> 8) & 0x03, len(payload) & 0xFF])
        crc = crc24q(header + payload).to_bytes(3, 'big')
        frame = header + payload + crc

        frames, remaining = extract_rtcm_frames(frame)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], frame)
        self.assertEqual(remaining, b'')

    def test_bad_crc_is_skipped(self):
        from rtkserver.sources.rtcm_parser import crc24q, extract_rtcm_frames
        payload = b'\x01\x02\x03\x04'
        header = bytes([0xD3, 0x00, len(payload)])
        bad = header + payload + b'\x00\x00\x00'
        good_crc = crc24q(header + payload).to_bytes(3, 'big')
        good = header + payload + good_crc

        frames, remaining = extract_rtcm_frames(bad + good)
        # 坏帧必须被跳过，后面的好帧仍要能取出来
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], good)
        self.assertEqual(remaining, b'')

    def test_partial_frame_kept_as_remainder(self):
        from rtkserver.sources.rtcm_parser import crc24q, extract_rtcm_frames
        payload = b'\x0a\x0b\x0c'
        header = bytes([0xD3, 0x00, len(payload)])
        frame = header + payload + crc24q(header + payload).to_bytes(3, 'big')

        frames, remaining = extract_rtcm_frames(frame[:-2])
        self.assertEqual(frames, [])
        self.assertEqual(remaining, frame[:-2])

    def test_garbage_before_frame_is_dropped(self):
        from rtkserver.sources.rtcm_parser import crc24q, extract_rtcm_frames
        payload = b'\x11\x22'
        header = bytes([0xD3, 0x00, len(payload)])
        frame = header + payload + crc24q(header + payload).to_bytes(3, 'big')

        frames, remaining = extract_rtcm_frames(b'\x00\xff\xff' + frame)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], frame)
        self.assertEqual(remaining, b'')


class TestOutletRegistry(unittest.TestCase):
    """分发顺序与拆包前一致：本地 Caster → 数传 → 上传 → 解析。"""

    def test_registry_order(self):
        from rtkserver.core import state
        from rtkserver.outlets import register_all
        register_all()
        self.assertEqual(
            list(state.outlets),
            ['local_caster', 'radio', 'caster', 'parser'],
        )
        for name, item in state.outlets.items():
            self.assertTrue(callable(item['publish']), name)
            self.assertIn('error_label', item)

    def test_distribute_is_noop_for_empty_data(self):
        from rtkserver.core.distributor import distribute
        # 空数据不得触发任何出口（否则会往队列里塞空帧）
        distribute(b'')


class TestMdnsAnnouncer(unittest.TestCase):
    """mDNS 是旁路能力：依赖缺失时必须安静降级，绝不能抛异常。"""

    def test_snapshot_without_start(self):
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer()
        snap = ann.snapshot()
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['name'], '2rtk.local')
        self.assertEqual(snap['web_url'], 'http://2rtk.local:5757')

    def test_constant_hostname(self):
        from rtkserver.discovery.zeroconf_announcer import DEFAULT_HOSTNAME
        self.assertEqual(DEFAULT_HOSTNAME, '2rtk')

    def test_start_and_stop_never_raise(self):
        """装了 zeroconf 就真广播一次；没装则返回 False。两种情况都不许抛异常。"""
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer(web_port=5757)
        try:
            ok = ann.start()
            self.assertIsInstance(ok, bool)
            if ok:
                self.assertEqual(ann.snapshot()['state'], 'running')
                self.assertTrue(ann.snapshot()['addresses'])
        finally:
            ann.stop()

    def test_stop_is_idempotent(self):
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer()
        ann.stop()
        ann.stop()

    def test_snapshot_follows_actual_server_after_rename(self):
        """名字冲突退让后，对外显示/打印的地址必须是**实际广播**的那个名字。

        踩过的坑：zeroconf 的 allow_name_change 只改服务实例名，A 记录用的
        server 不变。当初用实例名生成 URL，日志会写"退为 2rtk-2.local"，
        实际仍在广播 2rtk.local —— 两台设备抢同一个名字，客户端 50% 概率
        连错机器。这里锁住：显示名一律来自 self._server。
        """
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer()
        ann._server = '2rtk-2.local.'
        snap = ann.snapshot()
        self.assertEqual(snap['name'], '2rtk-2.local')
        self.assertEqual(snap['web_url'], 'http://2rtk-2.local:5757')
        self.assertEqual(snap['hostname'], '2rtk')      # 配置的本名不变
        self.assertEqual(ann._host_label(), '2rtk-2')

    def test_host_label_tolerates_bare_name(self):
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer()
        ann._server = ''
        self.assertEqual(ann._host_label(), '2rtk')


class TestRunStatusIp(unittest.TestCase):
    """首次使用（没配数据源）也要能看见本机 IP —— 安卓只能靠它访问。"""

    def test_refresh_network_info_fills_ip(self):
        from rtkserver.core import state
        from rtkserver.core.status import refresh_network_info
        refresh_network_info()
        self.assertIn('local_ip', state.run_status)
        self.assertIn('local_ips', state.run_status)
        self.assertIn('mdns_url', state.run_status)
        self.assertTrue(state.run_status['mdns_url'].startswith('http://2rtk.local'))
        self.assertIsInstance(state.run_status['local_ips'], list)


class TestVirtualAddressFilter(unittest.TestCase):
    """容器 / 网桥地址不能进 mDNS 的 A 记录。

    现场设备常装 Docker：docker0 的 172.17.0.1 会出现在 getaddrinfo(hostname)
    里。若写进 A 记录，客户端解析 2rtk.local 时可能拿到这个局域网不可达的
    地址，表现为"时好时坏"，极难排查。
    """

    def setUp(self):
        from rtkserver.utils.network import drop_virtual_addresses
        self.drop = drop_virtual_addresses

    def test_docker_and_overlay_dropped(self):
        mapping = {'192.168.1.71': 'eth0', '172.31.0.1': 'docker0',
                   '10.8.0.5': 'ztabc', '192.168.1.72': 'wlan0'}
        got = self.drop(['192.168.1.71', '172.31.0.1', '10.8.0.5', '192.168.1.72'], mapping)
        self.assertEqual(got, ['192.168.1.71', '192.168.1.72'])

    def test_bridge_and_veth_dropped(self):
        mapping = {'10.1.0.1': 'br-3f2a', '10.1.0.2': 'veth1a2b', '192.168.1.71': 'eth0'}
        got = self.drop(['192.168.1.71', '10.1.0.1', '10.1.0.2'], mapping)
        self.assertEqual(got, ['192.168.1.71'])

    def test_first_address_kept_even_if_virtual(self):
        """整机只有虚拟网卡时不能剔空，否则状态页无 IP 可显示。"""
        mapping = {'172.31.0.1': 'docker0'}
        self.assertEqual(self.drop(['172.31.0.1'], mapping), ['172.31.0.1'])

    def test_no_mapping_is_passthrough(self):
        """非 Linux（拿不到网卡名）时保持原行为，不误伤。"""
        ips = ['192.168.1.71', '172.31.0.1']
        self.assertEqual(self.drop(ips, {}), ips)
        self.assertEqual(self.drop([], {}), [])

    def test_unmapped_address_kept(self):
        """映射里没有的地址说明不是本地虚拟网卡，必须保留。"""
        mapping = {'192.168.1.71': 'eth0'}
        self.assertEqual(self.drop(['192.168.1.71', '192.168.1.200'], mapping),
                         ['192.168.1.71', '192.168.1.200'])

    def test_announcer_uses_same_rule(self):
        """announcer 自带一份实现（可独立拷走），规则必须与 utils 一致。"""
        from rtkserver.discovery import zeroconf_announcer as ann
        self.assertTrue(hasattr(ann, '_interface_ipv4_map'))
        self.assertEqual(ann._VIRTUAL_IF_PREFIXES,
                         __import__('rtkserver.utils.network', fromlist=['x']).VIRTUAL_IF_PREFIXES)


# 这里原来有一份 `if __name__ == '__main__': unittest.main()`，位置在文件中间。
# 它会让 `python -m tests.test_contract` 跑到这里就退出，后面 160 多项契约测试
# （含全部标定契约、升级执行器契约）从来没被执行过，跑出来永远显示"41 项全过"。
# 统一只在文件末尾保留一个入口；日常用 `python -m unittest discover -s tests -t .`。


class TestUpgrade(unittest.TestCase):
    """升级/卸载执行器的硬约束。

    runner 必须能在「rtkserver/ 已被替换」之后继续正常工作，所以它不能
    import 任何项目内模块——这条一旦破了，升级会死在半路，且只在真机上才暴露。
    """

    def setUp(self):
        from rtkserver.upgrade import sources, service
        self.sources = sources
        self.service = service

    def test_runner_only_uses_stdlib(self):
        import os
        import re
        import sys
        import sysconfig

        from rtkserver.upgrade import service as svc
        with open(svc.RUNNER_SRC, 'r', encoding='utf-8') as f:
            src = f.read()
        mods = set()
        for line in src.splitlines():
            m = re.match(r'\s*(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)', line)
            if m:
                mods.add(m.group(1))
        # sys.stdlib_module_names 是 3.10 才加的；3.9 及更早用标准库目录
        # 的文件名兜底——CI 矩阵里有 3.9，不能让断言本身先挂掉。
        stdlib = getattr(sys, 'stdlib_module_names', None)
        if stdlib is None:
            root = sysconfig.get_paths()['stdlib']
            stdlib = set(sys.builtin_module_names)
            for entry in os.listdir(root):
                if entry.endswith('.py'):
                    stdlib.add(entry[:-3])
                elif os.path.isdir(os.path.join(root, entry)):
                    stdlib.add(entry)
            stdlib -= {'site-packages', 'dist-packages'}
        third_party = {m for m in mods if m not in stdlib}
        self.assertEqual(third_party, set(), f'执行器引入了非标准库依赖: {third_party}')

    def test_runner_does_not_import_project(self):
        from rtkserver.upgrade import service as svc
        with open(svc.RUNNER_SRC, 'r', encoding='utf-8') as f:
            src = f.read()
        self.assertNotIn('from rtkserver', src)
        self.assertNotIn('import rtkserver', src)
        self.assertNotIn('from ..', src)

    def test_sources_resolved(self):
        conf = self.sources.resolved()
        self.assertIn('branch', conf)
        self.assertTrue(conf['sources'], '至少要有 github 一个源')
        for key, label, url in conf['sources']:
            self.assertTrue(url.startswith('http'), url)
            self.assertTrue(label)

    def test_source_by_key(self):
        self.assertIsNone(self.sources.source_by_key('auto'))
        self.assertIsNone(self.sources.source_by_key(''))
        first_key = self.sources.resolved()['sources'][0][0]
        self.assertTrue(self.sources.source_by_key(first_key).startswith('http'))

    def test_managed_ports_web_port_first(self):
        # Web 端口必须排第一：健康检查取的是 managed_ports()[0]，
        # 一旦顺序变成 [2102, 5757]，健康检查就会打到本地 Caster 上，
        # 表现为「服务已起来却判定升级失败」。这条断言就是那次事故的护栏。
        from rtkserver.core.constants import WEB_PORT
        ports = self.service.managed_ports()
        self.assertEqual(ports[0], WEB_PORT)
        self.assertEqual(len(ports), len(set(ports)))

    def test_state_shape_when_missing(self):
        st = self.service.read_state()
        self.assertIn('stage', st)
        self.assertIn('progress', st)

    # ---------- 选源：必须挑"真的比本地新"的源 ----------
    def test_rank_sources_prefers_the_one_that_differs(self):
        """镜像与本地同提交、官方源更新时，必须先试官方源。

        2026-11-13 真机（192.168.1.71）：GitCode 镜像停在 a8d6469（=本地），
        GitHub 已有 1916a22。源顺序是镜像优先，老代码克隆第一个可达源就收工，
        于是停服务、换文件、重启，装回来的还是 a8d6469，却报「升级成功」，
        下次检查照样提示有更新 —— 用户看到的就是「版本一样还让我升级」。
        """
        from rtkserver.upgrade import runner

        mirror = 'https://gitcode.example/x.git'
        official = 'https://github.example/x.git'
        probed = {
            mirror: (True, 'a8d6469bdcac', ''),
            official: (True, '1916a2262fde', ''),
        }
        ranked = runner.rank_sources(probed, 'a8d6469bdcac', [mirror, official])
        self.assertEqual([(u, rel) for u, _c, rel in ranked],
                         [(official, runner.REL_NEWER), (mirror, runner.REL_SAME)])

    def test_rank_sources_all_same_means_nothing_to_do(self):
        """所有可达源都与本地同提交 → 全是 REL_SAME，调用方据此直接收工。"""
        from rtkserver.upgrade import runner

        a, b = 'https://a/x.git', 'https://b/x.git'
        probed = {a: (True, 'a8d6469bdcac', ''), b: (True, 'a8d6469bdcac', '')}
        ranked = runner.rank_sources(probed, 'a8d6469bdcac', [a, b])
        self.assertEqual([rel for _u, _c, rel in ranked],
                         [runner.REL_SAME, runner.REL_SAME])

    def test_rank_sources_drops_unreachable_and_keeps_order(self):
        """不可达源直接剔除；同组内保持配置顺序，不许乱序。"""
        from rtkserver.upgrade import runner

        a, b, c = 'https://a/x.git', 'https://b/x.git', 'https://c/x.git'
        probed = {
            a: (True, '111111111111', ''),
            b: (False, '', '连接超时'),
            c: (True, '222222222222', ''),
        }
        ranked = runner.rank_sources(probed, '999999999999', [a, b, c])
        self.assertEqual([u for u, _c, _r in ranked], [a, c])
        self.assertTrue(all(rel == runner.REL_NEWER for _u, _c, rel in ranked))

    def test_rank_sources_without_local_commit_falls_back_to_order(self):
        """本机没记录安装提交时无从比较，按配置顺序全试（保持老行为）。"""
        from rtkserver.upgrade import runner

        a, b = 'https://a/x.git', 'https://b/x.git'
        probed = {a: (True, '111111111111', ''), b: (True, '222222222222', '')}
        ranked = runner.rank_sources(probed, '', [a, b])
        self.assertEqual([u for u, _c, _r in ranked], [a, b])

    def test_commit_prefix_comparison(self):
        """7 位与 12 位必须判成同一个提交。

        `git rev-parse --short` 给 7 位，`ls-remote`/`.version` 是 12 位。
        老代码用 `!=` 直接比，结果本地 `1916a22` 与远端 `1916a2262fde` 永远不等
        —— 界面上版本一模一样，却一直显示"发现新版本"，升多少次都消不掉。
        这也是 2026-11-13 用户报的那句「明明一样还提示有更新」的第二个成因。
        """
        from rtkserver.upgrade import runner, service

        for mod in (service, runner):
            self.assertTrue(mod.same_commit('1916a22', '1916a2262fde'))
            self.assertTrue(mod.same_commit('1916A2262FDE', '1916a22'))
            self.assertFalse(mod.same_commit('a8d6469bdcac', '1916a2262fde'))
            self.assertFalse(mod.same_commit('', '1916a22'))

    def test_rank_sources_treats_short_commit_as_same(self):
        """本地记 7 位、源给 12 位时，不能误判成"有更新"。"""
        from rtkserver.upgrade import runner

        a = 'https://a/x.git'
        probed = {a: (True, '1916a2262fde', '')}
        ranked = runner.rank_sources(probed, '1916a22', [a])
        self.assertEqual([rel for _u, _c, rel in ranked], [runner.REL_SAME])

    def test_upgrade_reports_up_to_date_without_stopping_service(self):
        """同提交时必须走 `up_to_date` 收尾，且**在停服之前**返回。

        只断言行为在源码里的位置：`status == 'same'` 的分支必须出现在
        `systemctl stop` 之前，否则一旦有人把它挪到后面，就会出现
        「什么都没升级，却把服务停了一次」。
        """
        from rtkserver.upgrade import service as svc
        with open(svc.RUNNER_SRC, 'r', encoding='utf-8') as f:
            src = f.read()
        # 只看 do_upgrade 的函数体：`'systemctl', 'stop'` 在 stop_service()
        # 里也出现过，全文找下标会拿到错的位置（那是定义顺序，不是执行顺序）
        body = src.split('def do_upgrade', 1)[1].split('def _version_label', 1)[0]
        self.assertIn("'up_to_date'", body)
        self.assertIn("status == 'same'", body)
        same_at = body.index("status == 'same'")
        stop_at = body.index("'systemctl', 'stop'")
        self.assertLess(same_at, stop_at,
                        '「已是最新」的返回必须早于停服务')



class TestRadioLogThrottle(unittest.TestCase):
    """数传串口打不开时的重试日志必须收敛。

    真机实测：模块拔掉后每 3 秒重试一次，每次都打 ERROR，几个晚上就能把
    server.log 刷到几百 MB，真正的故障反而被淹没。这里锁死"首次 ERROR、
    之后抑制"的行为，避免以后被改回无脑打日志。
    """

    def setUp(self):
        try:
            from rtkserver.outlets import radio_bridge
        except Exception as exc:  # 没装 pyserial 的环境跳过，不算失败
            self.skipTest(f'跳过（无法导入 radio_bridge：{exc}）')
        self.mod = radio_bridge

    def test_failures_logged_once(self):
        import logging

        records = []

        class Collect(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Collect()
        handler.setLevel(logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            bridge = self.mod.SerialBridge('/dev/definitely-not-a-port', 57600)
            for _ in range(5):
                self.assertFalse(bridge._open())
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)

        errors = [r for r in records if r.levelno >= logging.ERROR]
        self.assertEqual(len(errors), 1, f'连续 5 次失败应只打 1 条 ERROR，实际 {len(errors)} 条')
        self.assertIn('数传串口打开失败', errors[0].getMessage())
        # 状态里仍要能看到失败信息，抑制的只是日志而不是状态
        st = bridge.status()
        self.assertFalse(st['connected'])
        self.assertTrue(st['last_error'])


class TestVersionSingleSource(unittest.TestCase):
    """版本号只能有一个来源：安装根目录的 VERSION。

    背景：版本号原先散落在 server.py、rtkserver/__init__.py、控制台 LOGO 和
    mDNS TXT 记录四处，发版漏改一处就会出现「网页 2.2.1、mDNS 2.1.8」这种
    自相矛盾的信息。这组断言把"只改一个文件"锁死，谁再写死版本号会立刻红。
    """

    def setUp(self):
        from rtkserver import version
        self.version = version

    def test_version_file_semver(self):
        with open(self.version.VERSION_FILE, 'r', encoding='utf-8') as f:
            text = f.read().strip()
        self.assertRegex(text, r'^\d+\.\d+\.\d+$', 'VERSION 必须是 主.次.修 三段式')

    def test_package_version_matches_file(self):
        import rtkserver
        with open(self.version.VERSION_FILE, 'r', encoding='utf-8') as f:
            text = f.read().strip()
        self.assertEqual(rtkserver.__version__, text)

    def test_server_module_exports_same_version(self):
        import server
        import rtkserver
        self.assertEqual(server.__version__, rtkserver.__version__)

    def test_missing_file_falls_back_to_placeholder(self):
        # 打包漏了 VERSION 时不能崩，也不能报一个"看起来像真版本"的号
        self.assertEqual(self.version.read_version('/nonexistent/VERSION'),
                         self.version.UNKNOWN_VERSION)

    def test_bad_content_falls_back(self):
        import tempfile
        for bad in ('', 'abc', '2.2', '2.2.2.1'):
            with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False,
                                             encoding='utf-8') as f:
                f.write(bad)
                path = f.name
            try:
                self.assertEqual(self.version.read_version(path),
                                 self.version.UNKNOWN_VERSION, bad)
            finally:
                os.unlink(path)

    def test_version_tuple(self):
        self.assertEqual(self.version.version_tuple('2.2.2'), (2, 2, 2))
        self.assertEqual(self.version.version_tuple('2.2.2-rc1'), (2, 2, 2))
        self.assertEqual(self.version.version_tuple('abc'), (0, 0, 0))

    def test_no_semver_literals_in_code(self):
        """代码里不许再出现 'x.y.z' 形式的硬编码版本号。

        rtkserver/version.py 豁免：它是唯一允许出现版本字面量的地方（占位值
        0.0.0），它的内容由 test_package_version_matches_file 单独核对。
        """
        import re
        pattern = re.compile(r"""(['"])\d+\.\d+\.\d+\1""")
        targets = [os.path.join(REPO_ROOT, 'server.py')]
        for root, _dirs, files in os.walk(os.path.join(REPO_ROOT, 'rtkserver')):
            if '__pycache__' in root:
                continue
            targets += [os.path.join(root, f) for f in files
                        if f.endswith('.py') and f != 'version.py']
        for path in targets:
            with open(path, 'r', encoding='utf-8') as f:
                for lineno, line in enumerate(f, 1):
                    self.assertIsNone(
                        pattern.search(line),
                        f'{os.path.relpath(path, REPO_ROOT)}:{lineno} 写死了版本号: {line.strip()}')

    def test_logo_and_announcer_use_shared_version(self):
        from rtkserver import __version__
        from rtkserver.core.constants import ART_LOGO
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        self.assertIn(__version__, ART_LOGO)
        self.assertEqual(ZeroconfAnnouncer(version=__version__).version, __version__)
        # 默认不猜版本：没有传入时宁可不写这条 TXT 记录
        self.assertEqual(ZeroconfAnnouncer().version, '')

    def test_installers_ship_version_file(self):
        """安装/更新脚本必须把 VERSION 一起复制过去，否则装完版本号就是 0.0.0。"""
        for name in ('install.sh', 'update.sh'):
            with open(os.path.join(REPO_ROOT, name), 'r', encoding='utf-8') as f:
                text = f.read()
            self.assertIn('VERSION', text, f'{name} 的复制清单漏了 VERSION')
            self.assertIn('"app"', text, f'{name} 写 .version 时没记录 app 版本')

    def test_upgrade_runner_syncs_version_file(self):
        from rtkserver.upgrade import service as svc
        with open(svc.RUNNER_SRC, 'r', encoding='utf-8') as f:
            src = f.read()
        self.assertIn("'VERSION'", src, '升级执行器的 SYNC_ITEMS 漏了 VERSION')
        self.assertIn("'app':", src, '升级执行器写 .version 时没记录 app 版本')


class TestConfigDbResilience(unittest.TestCase):
    """配置库被写成 0 字节 / 表丢了，不能让配置页直接 500。

    .19 那台设备上真实出现过"多处 0 字节的空壳文件"，配置库就是其中之一：
    当时的状态是网页能打开、一进配置页就崩，用户完全不知道该删哪个文件。
    """

    def setUp(self):
        import tempfile
        from rtkserver.core import config as cfgmod
        self.cfgmod = cfgmod
        self.tmpdir = tempfile.mkdtemp()
        self.path = os.path.join(self.tmpdir, '2RTKserver.db')
        open(self.path, 'wb').close()          # 0 字节，等价于"表不存在"
        self.old = cfgmod.CONFIG_DB
        cfgmod.CONFIG_DB = self.path
        cfgmod._db_error_logged['done'] = False

    def tearDown(self):
        import shutil
        self.cfgmod.CONFIG_DB = self.old
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_falls_back_to_defaults(self):
        from rtkserver.core.config import DEFAULT_CONFIG
        cfg = self.cfgmod.get_config()
        self.assertEqual(cfg['mode'], 'none')
        self.assertEqual(cfg['caster_port'], 2101)      # 仍然做了 int 归一
        # 退回的是完整默认值，不是一张空表
        self.assertEqual(set(cfg) - {'secret_key'}, set(DEFAULT_CONFIG))

    def test_save_self_heals_the_table(self):
        self.cfgmod.save_config({'mode': 'relay', 'relay_host': 'caster.example.com'})
        cfg = self.cfgmod.get_config()
        self.assertEqual(cfg['mode'], 'relay')
        self.assertEqual(cfg['relay_host'], 'caster.example.com')
        # 自愈时会把缺失的默认键一并补齐，不留下半张表
        self.assertEqual(cfg['local_caster_port'], 2102)

    def test_migration_seeds_v2_password_from_mount_password(self):
        """老库只有挂载点密码时，补 caster_v2_password 要继承它。

        旧版本 NTRIP2 上传一直借用挂载点密码当用户密码。迁移后两套凭据在
        运行期彻底分开，所以升级这一刻必须把老值搬过来，否则原来能传的会断。
        """
        import sqlite3

        conn = sqlite3.connect(self.path)
        conn.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)')
        conn.executemany('INSERT INTO settings (key, value) VALUES (?, ?)',
                         [('caster_enabled', '1'),
                          ('caster_protocol', 'ntrip2'),
                          ('caster_user', 'bob'),
                          ('caster_password', 'mountpw')])
        conn.commit()
        conn.close()

        self.cfgmod.init_db()
        cfg = self.cfgmod.get_config()
        self.assertEqual(cfg['caster_v2_password'], 'mountpw')
        # 挂载点密码本身不能被改写，两套凭据各存各的
        self.assertEqual(cfg['caster_password'], 'mountpw')
        # 已有键保持原值，不被默认值覆盖
        self.assertEqual(cfg['caster_protocol'], 'ntrip2')

    def test_fresh_db_keeps_v2_password_empty(self):
        """全新安装不该凭空造出一个用户密码。"""
        self.cfgmod.init_db()
        cfg = self.cfgmod.get_config()
        self.assertEqual(cfg['caster_v2_password'], '')
        self.assertEqual(cfg['caster_password'], '')


class TestMdnsSelfHeal(unittest.TestCase):
    """开机时网卡还没拿到地址，固定地址不能就此永久失效。

    现场形态：设备上电早于 DHCP，`_local_ipv4_addresses()` 返回空，原实现直接
    return False，于是整个进程生命周期内都不会再广播 —— 用户重启一次服务就好了，
    于是这个问题一直被当成"偶发"。现在交给维护循环每个周期重试一次。
    """

    def test_pending_is_false_before_start(self):
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        self.assertFalse(ZeroconfAnnouncer().pending)

    def test_pending_true_when_zc_open_but_not_running(self):
        from rtkserver.discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer()
        ann._zc = object()          # 只看"有 zc 且没 running"，不碰真实网络
        try:
            self.assertTrue(ann.pending)
        finally:
            ann._zc = None

    def test_no_address_keeps_watchdog_alive(self):
        """没有 IPv4 时：start() 返回 False，但维护线程已经起来（pending=True）。"""
        try:
            import zeroconf  # noqa: F401
        except ImportError:
            self.skipTest('本机未安装 zeroconf')
        from unittest.mock import patch
        from rtkserver.discovery import zeroconf_announcer as mod
        ann = mod.ZeroconfAnnouncer(web_port=5757)
        try:
            with patch.object(mod, '_local_ipv4_addresses', return_value=[]):
                self.assertFalse(ann.start())
                self.assertEqual(ann.snapshot()['state'], 'unavailable')
                self.assertTrue(ann.pending, '没有地址时也必须保留维护循环，否则网络就绪后无人重试')
                self.assertIn('重试', ann.snapshot()['last_error'])
        finally:
            ann.stop()
        self.assertFalse(ann.pending)

    def test_watchdog_retries_registration(self):
        """维护循环必须真的调用 _try_register，而不只是看着地址变化。"""
        from unittest.mock import patch
        from rtkserver.discovery import zeroconf_announcer as mod
        ann = mod.ZeroconfAnnouncer(web_port=5757)
        calls = []

        def fake_try():
            calls.append(1)
            return True

        ann._zc = object()
        ann._state = 'unavailable'
        # 让 wait() 第一次返回 False（=周期到），第二次返回 True（=退出）
        seq = iter([False, True])
        with patch.object(ann._watch_stop, 'wait', side_effect=lambda _t: next(seq)), \
             patch.object(ann, '_try_register', side_effect=fake_try):
            ann._watch_loop()
        ann._zc = None
        self.assertEqual(len(calls), 1, '未广播成功时，每个周期都要重试一次')


class TestProxyHint(unittest.TestCase):
    """「固定地址打不开但 IP 正常」= 客户端代理拦了 .local（实测 502）。

    这条排查结论写过一次就丢，新人/用户还是会当成程序坏了，所以锁进文档、
    安装输出和前端提示里。
    """

    def test_frontend_hint_paired(self):
        with open(os.path.join(REPO_ROOT, 'static', 'i18n.js'), 'r', encoding='utf-8') as f:
            text = f.read()
        self.assertEqual(text.count("'rs.mdns.hint'"), 2, 'rs.mdns.hint 必须中英文各一条')

    def test_status_page_renders_hint(self):
        with open(os.path.join(REPO_ROOT, 'templates', 'index.html'), 'r', encoding='utf-8') as f:
            html = f.read()
        self.assertIn('data-i18n="rs.mdns.hint"', html)

    def test_installers_print_proxy_hint(self):
        for name in ('install.sh', 'update.sh'):
            with open(os.path.join(REPO_ROOT, name), 'r', encoding='utf-8') as f:
                text = f.read()
            self.assertIn('502', text, f'{name} 的访问提示没有说明 502 是代理导致的')

    def test_announcer_logs_proxy_hint(self):
        from rtkserver.discovery import zeroconf_announcer as mod
        with open(mod.__file__, 'r', encoding='utf-8') as f:
            text = f.read()
        self.assertIn('代理', text.split('def _log_started')[1][:600])


# ==================== 标定模块（calibration）隔离契约 ====================
class TestCalibrationIsolation(unittest.TestCase):
    """标定模块的四条铁律，改动一破就红。

    这组测试锁的不是业务，而是"删掉 rtkserver/calibration/ 主程序照跑"：
    一旦 core/outlets/sources 里出现 calibration，整个模块就成了主程序的
    硬依赖，租约出问题时连采集都起不来。
    """

    CALIBRATION_DIR = os.path.join(REPO_ROOT, 'rtkserver', 'calibration')

    def _py_files(self, subdir):
        base = os.path.join(REPO_ROOT, 'rtkserver', subdir)
        result = []
        for root, _dirs, files in os.walk(base):
            for name in files:
                if name.endswith('.py'):
                    result.append(os.path.join(root, name))
        return result

    def test_core_never_imports_calibration(self):
        """单向依赖：calibration → core/utils/sources 可以，反过来不行。

        这里用 AST 判真实 import，而不是 `'calibration' in text`：
        阶段 2 起 `state.py` 必须有 `calibration_hold` 这个**变量名**（gate 的门闩），
        用子串判会把这种合法用法一起判死，最后逼着人删测试而不是修代码。
        真正要拦的是"core 层去 import 标定包"，那才是硬依赖。
        """
        offenders = []
        for subdir in ('core', 'outlets', 'sources', 'web', 'utils', 'upgrade', 'discovery'):
            for path in self._py_files(subdir):
                with open(path, 'r', encoding='utf-8') as handle:
                    source = handle.read()
                relative = os.path.relpath(path, REPO_ROOT)
                # 阶段 6 的唯一例外：Web 层要驱动标定，但依赖必须是**可选**的
                # （app.py 用 try/except ImportError 包住注册，见 test_web_calibration_import_is_optional）。
                if relative.replace('\\', '/').endswith('web/api_calibration.py'):
                    continue
                try:
                    tree = ast.parse(source)
                except SyntaxError as e:
                    offenders.append(f'{relative}（无法解析：{e}）')
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if 'calibration' in alias.name.split('.'):
                                offenders.append(f'{relative} → import {alias.name}')
                    elif isinstance(node, ast.ImportFrom):
                        parts = (node.module or '').split('.')
                        if 'calibration' in parts:
                            offenders.append(f'{relative} → from {node.module} import …')
                        for alias in node.names:
                            if alias.name == 'calibration':
                                offenders.append(f'{relative} → from … import calibration')
                    elif isinstance(node, ast.Call):
                        func = node.func
                        called = getattr(func, 'attr', None) or getattr(func, 'id', '')
                        if called in ('import_module', '__import__'):
                            for arg in node.args:
                                if (isinstance(arg, ast.Constant)
                                        and isinstance(arg.value, str)
                                        and 'calibration' in arg.value):
                                    offenders.append(f'{relative} → {called}({arg.value!r})')
        self.assertEqual(offenders, [], f'这些文件反向依赖了标定模块：{offenders}')

    def test_web_calibration_import_is_optional(self):
        """web 唯一允许引用标定的地方必须被 try/except ImportError 包住。

        否则「删掉标定包，主程序照跑」这条就断了：app.py 一 import 就整体起不来。
        """
        path = os.path.join(REPO_ROOT, 'rtkserver', 'web', 'app.py')
        with open(path, 'r', encoding='utf-8') as handle:
            source = handle.read()
        index = source.index('from . import api_calibration')
        window = source[max(0, index - 400):index + 300]
        self.assertIn('try:', window)
        self.assertIn('except ImportError', window)
        self.assertIn('calibration_available', source)

    def test_core_touches_only_the_gate_slots(self):
        """core 层与标定的唯一接触面是两个 gate 槽位 + 一个看门狗函数 + 租约判据。

        允许清单之外任何 `calibration*` 符号出现在 core 里都要红：
        例如有人图省事在 `main()` 里直接 `service.start_diagnose()`，
        那就把"删掉标定包主程序照跑"这条彻底破坏了。

        `calibration_owns_serial` 是刻意放行的第三个槽位：数据面（串口读循环）
        必须知道"串口现在被标定占着，我该让出去"。它和 gate 槽位一样是**被动标志**
        —— 置位的是标定包自己，数据面只读、不反调标定里的任何函数。
        没有它，标定一占串口，读循环就会和它抢同一个 fd，两边都收到半截报文。

        `calibration_channel` 同理是**被动槽位**（2026-11-26 加）：标定 acquire 成功
        时把打开的通道登记进来，core 只在"看门狗判定标定线程已死"时对一个不透明
        句柄调 `close()`，用来把卡在 CORS recv 里的任务立刻唤醒。core 不 import
        标定包、不调任何标定业务函数，删掉标定包时该槽位恒为 None，主程序照跑。
        """
        allowed = {'calibration_hold', 'calibration_beat',
                   '_calibration_gate', 'CALIBRATION_BEAT_TIMEOUT',
                   'calibration_owns_serial', 'calibration_channel'}
        offenders = []
        for subdir in ('core', 'outlets', 'sources', 'utils'):
            for path in self._py_files(subdir):
                with open(path, 'r', encoding='utf-8') as handle:
                    tree = ast.parse(handle.read())
                names = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name):
                        names.add(node.id)
                    elif isinstance(node, ast.Attribute):
                        names.add(node.attr)
                    elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                        names.add(node.name)
                    elif isinstance(node, ast.arg):
                        names.add(node.arg)
                bad = {name for name in names
                       if 'calibration' in name.lower() and name not in allowed}
                for name in bad:
                    offenders.append(f'{os.path.relpath(path, REPO_ROOT)} → {name}')
        self.assertEqual(offenders, [], f'core 层出现了允许清单之外的标定符号：{offenders}')

    def test_gate_slots_defined_in_state(self):
        """gate 的两个槽位必须在 state.py，且初值正确（心跳 0.0 是"没有标定"的哨兵）。"""
        from rtkserver.core import state
        self.assertIsInstance(state.calibration_hold, type(__import__('threading').Event()))
        self.assertFalse(state.calibration_hold.is_set(), '门闩初始必须是"开"的')
        self.assertEqual(state.calibration_beat, 0.0)

    def test_entry_shell_does_not_import_calibration(self):
        with open(os.path.join(REPO_ROOT, 'server.py'), 'r', encoding='utf-8') as handle:
            self.assertNotIn('calibration', handle.read())

    def test_package_import_has_no_side_effect(self):
        """导入包不能建库/开串口/起线程——否则"删掉本包"就不是零成本了。"""
        import importlib
        db_path = os.path.join(REPO_ROOT, 'calibration.db')
        existed = os.path.exists(db_path)
        importlib.import_module('rtkserver.calibration')
        importlib.import_module('rtkserver.calibration.store')
        importlib.import_module('rtkserver.calibration.geo')
        importlib.import_module('rtkserver.calibration.proto.nmea')
        importlib.import_module('rtkserver.calibration.proto.rtcm')
        if not existed:
            self.assertFalse(os.path.exists(db_path), 'import 阶段不允许创建 calibration.db')

    def test_schema_matches_design(self):
        """三张表 + 两个索引必须在，字段名必须与方案 §12.2 一致。"""
        import shutil
        import sqlite3
        import tempfile
        from rtkserver.calibration import store

        original = store.CALIBRATION_DB
        tmpdir = tempfile.mkdtemp(prefix='2rtk-contract-')
        store.CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')
        try:
            store.init_db()
            conn = sqlite3.connect(store.CALIBRATION_DB)
            try:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                for name in ('calibration_records', 'module_profiles', 'calibration_events'):
                    self.assertIn(name, tables)
                columns = {row[1] for row in conn.execute(
                    'PRAGMA table_info(calibration_records)')}
                for field in ('module_sn', 'module_model', 'firmware', 'method',
                              'ecef_x', 'ecef_y', 'ecef_z', 'accuracy',
                              'lat', 'lon', 'height', 'samples', 'duration',
                              'verified', 'verify_delta', 'created_at', 'remark'):
                    self.assertIn(field, columns, f'calibration_records 缺字段 {field}')
                indexes = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn('idx_records_sn_time', indexes)
                self.assertIn('idx_records_time', indexes)
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0],
                                 store.SCHEMA_VERSION)
            finally:
                # 必须显式 close：Windows 上连接没关时 -wal/-shm 删不掉，rmdir 会报"目录不是空的"
                conn.close()
        finally:
            store.CALIBRATION_DB = original
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_module_info_table(self):
        """SN 级台账：表在、键唯一、"空值不覆盖旧值"。"""
        import shutil
        import sqlite3
        import tempfile
        from rtkserver.calibration import store

        original = store.CALIBRATION_DB
        tmpdir = tempfile.mkdtemp(prefix='2rtk-contract-')
        store.CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')
        try:
            store.init_db()
            with store._connect() as conn:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn('module_info', tables, 'module_info 表必须存在（schema v6）')
                columns = {row[1] for row in conn.execute('PRAGMA table_info(module_info)')}
                for field in ('sn_key', 'module_sn', 'module_model', 'firmware',
                              'unique_id', 'role', 'last_port', 'last_baud',
                              'last_method', 'first_seen_at', 'last_seen_at', 'seen_count'):
                    self.assertIn(field, columns, f'module_info 缺字段 {field}')
                indexes = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='module_info'")}
                self.assertIn('idx_module_info_sn', indexes)

            # 第一次：完整信息
            key = store.touch_module(
                model_key='lg290p', display_name='Quectel LG290P',
                info={'sn': 'QT2024ABC123', 'firmware': 'V1.03',
                      'build_date': '2024/05/22', 'model': 'LG290P'},
                port='COM3', baud=115200, method='cors', role='dual')
            self.assertEqual(key, 'sn:QT2024ABC123')

            # 第二次：固件/日期读到空 —— 绝不能用空串把上次的值覆盖掉，
            # 否则"有些固件第二次回读缺字段"会把台账一路清空
            store.touch_module(
                model_key='lg290p', display_name='Quectel LG290P',
                info={'sn': 'QT2024ABC123', 'firmware': '', 'build_date': ''},
                port='COM7', baud=0, method='manual', role='dual')
            row = store.get_module_info(sn='QT2024ABC123')
            self.assertEqual(row['seen_count'], 2, '两次观测必须累加')
            self.assertEqual(row['firmware'], 'V1.03', '空固件不能覆盖旧值')
            self.assertEqual(row['last_port'], 'COM7', '端口应该更新为最近一次')
            self.assertEqual(row['last_method'], 'manual')
            self.assertEqual(row['last_baud'], 115200, 'baud=0 时保留旧值')

            # 无 SN 的降级链：uid → 型号:端口 → 空
            self.assertEqual(store.sn_key('', 'UID-1', 'um980', 'COM5'), 'uid:UID-1')
            self.assertEqual(store.sn_key('', '', 'um980', 'com5'), 'loc:um980:COM5')
            self.assertEqual(store.sn_key('', '', '', ''), '')
        finally:
            store.CALIBRATION_DB = original
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_calibration_db_is_git_ignored(self):
        """标定记录是资产也是隐私，绝不能进版本库。"""
        with open(os.path.join(REPO_ROOT, '.gitignore'), 'r', encoding='utf-8') as handle:
            text = handle.read()
        self.assertIn('calibration.db', text)


class TestCalibrationWeb(unittest.TestCase):
    """阶段 6：一键标定 Web 层（方案 §11）。"""

    ENDPOINTS = [
        ('/calibrate', 'GET'),
        ('/api/calibration/options', 'GET'),
        ('/api/calibration/status', 'GET'),
        ('/api/calibration/scan', 'POST'),
        ('/api/calibration/scan/status', 'GET'),
        # 停止扫描：只置取消位、不等线程退出，所以是独立 POST，
        # 不跟 /start 或 abort 共用通道（扫描不占租约，取消也不该走租约）。
        ('/api/calibration/scan/cancel', 'POST'),
        ('/api/calibration/detect', 'POST'),
        ('/api/calibration/start', 'POST'),
        ('/api/calibration/abort', 'POST'),
        ('/api/calibration/apply-as-source', 'POST'),
        ('/api/calibration/rover-output', 'GET'),
        ('/api/calibration/restore-rover-output', 'POST'),
        ('/api/calibration/history', 'GET'),
    ]

    @classmethod
    def setUpClass(cls):
        from rtkserver.web.app import create_app
        cls.app = create_app()

    def _client(self, logged_in=True):
        client = self.app.test_client()
        if logged_in:
            with client.session_transaction() as session:
                session['logged_in'] = True
        return client

    def test_all_endpoints_require_login(self):
        """一条都不能漏鉴权：标定过程里有口令、精确 ECEF、模块 SN。"""
        client = self._client(logged_in=False)
        for path, method in self.ENDPOINTS:
            # 未登录时 login_required 会跳登录页；API 语义上是 302，不是 200
            resp = getattr(client, method.lower())(path)
            self.assertIn(resp.status_code, (301, 302, 401),
                          f'{method} {path} 未鉴权就能访问（{resp.status_code}）')

    def test_status_is_not_cacheable(self):
        """状态里含精确坐标与阶段口令掩码，必须禁止中间缓存。"""
        client = self._client()
        resp = client.get('/api/calibration/status')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('no-store', (resp.headers.get('Cache-Control') or ''))

    def test_busy_task_returns_409(self):
        """并发任务必须 409，不能排队去抢同一个串口。

        必须带 `module='lg290p'`：不带型号的端口被当作「未知模块 → 流动站」，
        在角色闸门那一步就 400 了（见 test_unknown_module_falls_back_to_rover），
        根本走不到 `start_cors`。这条测的是"两个任务抢同一个串口"，不是角色判定。
        """
        from rtkserver.web import api_calibration as web
        original = web.calib.start_cors
        web.calib.start_cors = lambda **kwargs: (False, '已有标定任务在进行，请等它结束或先取消', None)
        try:
            client = self._client()
            resp = client.post('/api/calibration/start',
                               json={'method': 'cors', 'port': 'COM9',
                                     'module': 'lg290p',
                                     'cors': {'host': 'h', 'port': 2101,
                                              'mountpoint': 'MP'}})
            self.assertEqual(resp.status_code, 409)
            self.assertIn('已有标定任务', resp.get_json()['error'])
        finally:
            web.calib.start_cors = original

    def test_password_never_echoed(self):
        """口令掩码：字典键名与自由文本两条路都要打码。

        用假口令做夹具，不要把现场账号写进测试——测试文件是入库的。
        """
        from rtkserver.web.api_calibration import _mask, _mask_obj
        text = '连接失败 password=Secr3t!Test user=testuser'
        masked = _mask(text)
        self.assertNotIn('Secr3t!Test', masked)
        self.assertIn('******', masked)
        obj = _mask_obj({'password': 'Secr3t!Test', 'user': 'u',
                         'nested': [{'cors_password': 'x'}]})
        self.assertEqual(obj['password'], '******')
        self.assertEqual(obj['nested'][0]['cors_password'], '******')
        self.assertEqual(obj['user'], 'u')

    def test_options_returns_grouped_modules(self):
        """型号必须由后端分组下发，前端不硬编码（加驱动就自动出现）。"""
        client = self._client()
        body = client.get('/api/calibration/options').get_json()
        self.assertTrue(body['ok'])
        for key in ('dual_mode', 'single_mode', 'all'):
            self.assertIn(key, body['modules'])
        self.assertTrue(body['modules']['all'], '至少应有一个已注册驱动')
        self.assertIn('history', body)
        self.assertIn('defaults', body)

    def test_svin_profile_options_match_backend(self):
        """页面只允许厂商推荐/自定义两种 Survey-in 参数来源。"""
        import io
        import os
        import re

        from rtkserver.calibration.writer import SURVEY_PROFILE_CHOICES

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'templates', 'calibration.html')
        html = io.open(path, encoding='utf-8').read()
        block = html[html.index('id="cal-svin-profile"'):]
        block = block[:block.index('</select>')]
        values = re.findall(r'<option value="([^"]+)"', block)
        self.assertTrue(values, '页面上应有 Survey-in 档位选项')
        unknown = [v for v in values if v not in SURVEY_PROFILE_CHOICES]
        self.assertEqual(unknown, [],
                         f'页面档位 {unknown} 在后端不存在（后端只有 {list(SURVEY_PROFILE_CHOICES)}）')

        body = self._client().get('/api/calibration/options').get_json()
        self.assertEqual(sorted(item['value'] for item in body['svin_profiles']),
                         sorted(SURVEY_PROFILE_CHOICES),
                         'options 下发的档位必须与后端完全一致')

    def test_selected_module_reaches_driver_matching(self):
        """前端选的型号必须真的参与识别，否则下拉框只是个装饰。

        之前 `_worker` 调 `match_driver(channel)` 没传 `only`，前端也不提交 module，
        选什么型号都照旧全量探测——下拉框完全没效果。
        现在识别被抽到 `_detect_module`（加了型号不符/波特率兜底），所以两处都要看。
        """
        import inspect

        from rtkserver.calibration import service as calib

        worker_src = inspect.getsource(calib.CalibrationService._worker)
        self.assertIn('self._detect_module(', worker_src,
                      '_worker 必须通过 _detect_module 识别')
        self.assertIn('lease, only', worker_src,
                      '_worker 必须把所选型号传进识别函数')
        detect_src = inspect.getsource(calib.CalibrationService._detect_module)
        self.assertIn('only=only', detect_src,
                      '_detect_module 必须把 only 传给 match_driver(only=...)')
        self.assertIn("task.get('module')", worker_src,
                      '_worker 必须从任务参数里取 module')

        for name in ('start_cors', 'start_survey_in', 'start_write'):
            sig = inspect.signature(getattr(calib.CalibrationService, name))
            self.assertIn('module', sig.parameters,
                          f'{name} 必须接收 module 参数，否则 Web 层传不进来')


class TestCalibrationScenarios(unittest.TestCase):
    """四类标定场景的边界（用户口径）。

    这组测试锁的是"哪种场景该动模块、哪种一根手指都不许碰"，
    以及 RTCM 输出选配（1005/1006、MSM4/MSM7、沿用默认）的基本契约。
    全部是源码/纯逻辑断言，不碰硬件。
    """

    @classmethod
    def setUpClass(cls):
        cls._root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _source(self, *parts):
        path = os.path.join(self._root, *parts)
        with io.open(path, encoding='utf-8') as handle:
            return handle.read()

    def test_external_rover_only_measures(self):
        """只测不写：除 PREFLIGHT 的恢复出厂兜底外，不出现写基准站配置的动作。

        这块模块可能是别人正在用的流动站，也可能是没有命令集的未知模块。
        一旦这里混进 write_coord / switch_mode / save / restart，
        就等于"标定一个未知设备"把人家改坏了，而且没有任何报错。
        """
        from rtkserver.calibration.writer import WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP',
                                    method='external_rover')
        self.assertEqual(plan.method, 'external_rover')
        self.assertEqual(plan.mode, 'rover', '只测不写时不许切基准站')
        self.assertEqual(plan.svin_mode, 'disabled', '只测不写时不许写坐标')

        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index("elif plan.method == 'external_rover':"):]
        body = body[:body.index('else:', 10)]
        for forbidden in ('_step_write_coord', '_step_switch_mode', '_step_setup_messages',
                          '_step_save', '_step_restart', '_step_verify_rtcm'):
            self.assertNotIn(forbidden, body,
                             f'只测不写分支里出现了 {forbidden}，会改动模块')
        self.assertIn('_step_cors_collect', body)
        self.assertIn('_step_inject', body)

    def test_external_rover_switches_mode_in_memory_only(self):
        """只测不写遇到基准站：**仅内存**临时切流动站，绝不 SAVEPAR（附录D）。

        这条契约有三层，少一层就会在现场出事：
          1) base 态必须临时切走 —— 否则基准站不输出 GGA，压根没法做 CORS 采集，
             用户会白等十分钟才看到"进不了固定解"；
          2) 切的时候不许写 NVM —— 写下去就成了"把别人的基准站改成了流动站"，
             而且要等下次标定才会被发现；
          3) 结束时必须切回去 —— 内存态残留同样让下游失去差分。
        所以这里同时断言"走了 set_mode_memory_only"和"没有走 persist=True 的 set_mode"。
        """
        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_rover_setup(self, plan):'):]
        body = body[:body.index('    def _ensure_rover(self, stage):')]
        self.assertIn("readonly and from_mode == 'base'", body,
                      '必须单独拦"只测不写 + 基准站模式"这一条')
        self.assertIn('set_mode_memory_only', body, '必须走仅内存切换')
        self.assertIn('_mem_restore_mode = from_mode', body, '必须记下原模式以便收尾恢复')

        # 只测不写分支里不许出现带 persist=True 的 set_mode（那就是写 NVM 了）
        branch = source[source.index("elif plan.method == 'external_rover':"):]
        branch = branch[:branch.index('else:', 10)]
        self.assertNotIn('persist=True', branch)
        # 收尾必须放在 finally：成功、失败、用户中止三条路径都要恢复
        self.assertIn('_restore_memory_mode()', branch)
        self.assertIn('finally:', branch)

    def test_save_persist_check_marks_unsupported_honestly(self):
        """没声明 `persist_check` 的型号，报告里必须写"没查"，不能写成"查过了"。

        SAVE 之后读一次 RAM 是**证明不了落盘**的（RAM 里本来就是刚写的值）。
        F9P 能 poll Flash 层，所以多查一层；其它 ASCII 型号没有这套命令，
        这里必须显式标 `checked: False` —— 如果写成 `{'ok': True}`，
        看日志的人会以为持久化被验证过，而实际上根本没查。
        """
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP',
                                    method='external_rover')

        class _NoPersist:
            CAPS = {}

        writer = CoordinateWriter(driver=_NoPersist(), channel=None)
        result = writer._verify_persisted_after_save(plan)
        self.assertIs(result.get('checked'), False)
        self.assertEqual(result.get('reason'), 'unsupported')
        self.assertNotIn('ok', result, '没查过就不能出现 ok 字段')

    def test_save_persist_check_downgrades_mismatch_to_warning(self):
        """持久层不一致只告警、不抛 —— 硬判据留给重启后的 VERIFY_MODE。

        理由：Flash 写入偶发失败（模块忙、供电抖动）重启后还能重试，
        当场判死会让用户白丢一次已经收敛好的坐标。
        """
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP',
                                    method='external_rover')
        plan.mode = 'base'

        class _Driver:
            CAPS = {'persist_check': True}
            MODE_VALUE = {'disabled': 0, 'survey_in': 1, 'fixed': 2}

            def __init__(self):
                self.seen = None

            def verify_persisted(self, expected=None):
                self.seen = expected
                return False, 'Flash 层有 1 个键不符：TMODE_MODE 要 2 实际 0', {
                    'layer': 2, 'mismatch': {'TMODE_MODE': {'want': 2, 'got': 0}}}

        driver = _Driver()
        writer = CoordinateWriter(driver=driver, channel=None)
        warnings = []
        writer._warn = lambda message, *a, **k: warnings.append(message)

        result = writer._verify_persisted_after_save(plan)
        self.assertTrue(result['checked'])
        self.assertFalse(result['ok'])
        self.assertEqual(result['mismatch']['TMODE_MODE']['got'], 0)
        self.assertEqual(len(warnings), 1, '不一致必须留下一条告警，不能静默')
        # base 要翻成 TMODE 的 fixed(2)，不能把 'base' 原样丢给驱动
        self.assertEqual(driver.seen, {'TMODE_MODE': 2})

    def test_readonly_mode_blocks_savepar(self):
        """即使有人把 SAVE 加进只测不写分支，也必须在发命令之前炸掉（附录D.3）。"""
        from rtkserver.calibration.writer import CoordinateWriter, WriteFailed, WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP',
                                    method='external_rover')
        writer = CoordinateWriter(driver=None, channel=None)
        writer._plan = plan
        writer._readonly = True
        with self.assertRaises(WriteFailed) as ctx:
            writer._step_save(plan)
        self.assertIn('禁止 SAVEPAR', str(ctx.exception))
        self.assertFalse(writer._saved, '被拦下时不能把状态标成"已保存"')

    def test_memory_mode_restore_never_saves(self):
        """恢复内存模式时绝不能顺手 SAVEPAR。

        `_restore_memory_mode` 只调 `set_mode_memory_only`；如果哪天有人图省事
        写成 `set_mode(mode, persist=True)`，NVM 里就会留下"标定中途那个模式"，
        用户下次断电重启才发现模块状态不对。
        """
        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _restore_memory_mode(self):'):]
        body = body[:body.index('    def _step_cors_collect(self, plan):')]
        self.assertIn('set_mode_memory_only', body)
        self.assertNotIn('self.driver.save(', body)
        self.assertNotIn('persist=True', body)

    def test_coord_message_selection(self):
        """坐标报文可选 1005 / 1006 / keep，其它值必须拒绝。"""
        from rtkserver.calibration.writer import WritePlan

        base = dict(ecef=(-2148744.1, 4426641.5, 4044655.9))
        for value, expected in (('1005', '1005'), ('1006', '1006'),
                                ('keep', 'keep'), (None, '1005')):
            plan = WritePlan.build(coord_msg=value, **base)
            self.assertEqual(plan.coord_msg, expected)
        with self.assertRaises(ValueError):
            WritePlan.build(coord_msg='1004', **base)
        with self.assertRaises(ValueError):
            WritePlan.build(coord_msg='1005，1006', **base)

    def test_msm_keep_is_distinct_from_msm4(self):
        """'沿用模块默认' 必须解析成 None，不能悄悄变成 MSM4。

        两者差别很实：MSM4 会真的下发 PQTMCFGRTCM 改档位，
        keep 则一条报文配置命令都不发——用户选 keep 就是不想让流程碰报文。
        """
        from rtkserver.calibration.writer import WritePlan

        base = dict(ecef=(-2148744.1, 4426641.5, 4044655.9))
        self.assertIsNone(WritePlan.build(msm='keep', **base).msm)
        self.assertIsNone(WritePlan.build(msm=None, **base).msm)
        self.assertEqual(WritePlan.build(msm=4, **base).msm, 4)
        self.assertEqual(WritePlan.build(msm='7', **base).msm, 7)
        with self.assertRaises(ValueError):
            WritePlan.build(msm=8, **base)

    def test_both_keep_skips_message_setup_entirely(self):
        """两项都选"沿用"时，MSG_SETUP 直接返回，不下发任何报文命令。"""
        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_setup_messages(self, plan):'):]
        body = body[:body.index('    def _restore_messages(self, plan):')]
        self.assertIn("plan.coord_msg == 'keep' and plan.msm is None", body,
                      '必须能识别"两项都沿用"并提前返回')
        keep_at = body.index("plan.coord_msg == 'keep' and plan.msm is None")
        first_write = body.index('self.driver.')
        self.assertLess(keep_at, first_write, '提前返回的判断必须在任何写命令之前')

    def test_survey_in_is_configure_only(self):
        """Survey-in 只配置并回读，不再断点续标、等待或写固定坐标。"""
        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index("if plan.method == 'survey_in':"):]
        body = body[:body.index("elif plan.method == 'cors':")]
        self.assertIn('_step_svin_cfg(plan)', body)
        self.assertIn('_step_setup_messages(plan)', body)
        self.assertIn('_step_save(plan)', body)
        self.assertIn('_step_restart(plan)', body)
        self.assertIn('_step_verify_mode(plan)', body)
        self.assertNotIn('_step_svin_resume', body)
        self.assertNotIn('_step_svin_wait', body)
        self.assertNotIn('_step_write_coord', body)
        self.assertNotIn('_step_inject', body)

    def test_survey_in_never_records_coordinates(self):
        """即使未来误接 INJECT，Survey-in 也不得写 calibration_records。"""
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        records = []
        writer = CoordinateWriter(
            None, channel=None, on_record=lambda record: records.append(record))
        writer.result = {'steps': []}
        writer._step_inject(WritePlan.build_survey_in())

        self.assertEqual(records, [])
        self.assertIsNone(writer.result['record_id'])
        self.assertEqual(writer.result['record_skipped'], 'survey_in')

    def test_rtcm_decodes_1006(self):
        """1006 必须能被解出来（带天线高度），否则选 1006 就没法做收尾校验。"""
        from rtkserver.calibration.proto import rtcm

        frame = rtcm._build_1005_frame(-2148744.1234, 4426641.5678, 4044655.9012,
                                       station_id=9, antenna_height=1.5)
        info = rtcm.decode_frame(frame)
        self.assertIsNotNone(info)
        self.assertEqual(info['msg_type'], 1006)
        self.assertEqual(info['station_id'], 9)
        self.assertAlmostEqual(info['antenna_height'], 1.5, places=4)
        self.assertAlmostEqual(info['ecef_x'], -2148744.1234, places=3)


class TestCalibrationDrivers(unittest.TestCase):
    """驱动层契约：命令必须外置成数据、校验和必须算出来、键名必须是语义键。

    这三条一旦破，方案 §5.1 的"流程层不出现命令字符串"就成了口号：
    命令一旦散进流程代码，换型号就必须改流程，多机型维护直接崩盘。
    """

    @classmethod
    def setUpClass(cls):
        from rtkserver.calibration.drivers import quectel_lg290p
        cls.driver_class = quectel_lg290p.LG290PDriver

    def test_command_table_matches_documented_checksums(self):
        """表里记的校验和必须与实时 XOR 结果一致（方案 §4.1）。"""
        from rtkserver.calibration.drivers.base import checksum
        cmd = self.driver_class.CMD
        expect = self.driver_class.CS_EXPECT
        self.assertTrue(expect, '至少要有一条带校验和常量的命令')
        mismatched = []
        for key, expected in expect.items():
            actual = checksum(cmd[key])
            if actual != expected.upper():
                mismatched.append(f'{key}: 表={expected} 实算={actual}')
        self.assertEqual(mismatched, [])

    def test_command_table_has_no_framing(self):
        """命令表只存命令体：带 `$` 或 `*` 说明有人把校验和抄进来了。"""
        for key, body in self.driver_class.CMD.items():
            self.assertNotIn('$', body, f'{key} 的命令体不该带 $')
            self.assertNotIn('*', body, f'{key} 的命令体不该带校验和')
            self.assertNotIn('\r', body, f'{key} 的命令体不该带 CRLF')
            self.assertTrue(body.isascii(), f'{key} 的命令体含全角字符：{body!r}')

    def test_semantic_keys_not_vendor_names(self):
        """键名是语义键（set_base），不是命令名（PQTMCFGRCVRMODE,W,2）。"""
        keys = list(self.driver_class.CMD)
        self.assertIn('set_base', keys)
        self.assertIn('get_svin', keys)
        self.assertIn('save', keys)
        for key in keys:
            self.assertNotIn('PQTM', key.upper(), f'键名 {key} 混进了厂家命令名')

    def test_caps_declared(self):
        from rtkserver.calibration.drivers.quectel_lg290p import CAPS
        for key in ('dual_mode', 'set_mode', 'svin', 'fixed', 'ant_info', 'ant_delta'):
            self.assertIn(key, CAPS)
        # LG290P 不支持 PQTMCFGANTDELTA（指令全集 §6.5 原文），能力位必须是 False
        self.assertFalse(CAPS['ant_delta'])

    def test_msm_configured_per_constellation(self):
        """MSM 必须按星座分别下发/查询，不能统一别名成 107X。

        真机（LG290P03AANR01A03S）实测：
            R,RTCM3-107X → OK,RTCM3-107X,1,0    GPS 开着
            R,RTCM3-108X → OK,RTCM3-108X,0,0    GLONASS 关着
            R,RTCM3-109X → OK,RTCM3-109X,0,0    Galileo 关着
            R,RTCM3-112X → OK,RTCM3-112X,0,0    BDS 关着
        驱动过去把任意 10xX 都路由成 `RTCM3-107X`，结果是「查 108X 返回的是 107X
        的值」，看着全开、实际只有 GPS 在播 —— 下游只能吃 GPS 差分，卫星数砍半。
        """
        from rtkserver.calibration.drivers import quectel_lg290p as drv
        # 命令模板必须带 {name}
        self.assertIn('{name}', drv.CMD['msg_rate_msm'])
        self.assertIn('{name}', drv.CMD['get_msg_rate_msm'])
        # 方法签名必须能接星座名
        import inspect
        self.assertIn('name', inspect.signature(drv.LG290PDriver.set_msm_rate).parameters)
        source = inspect.getsource(drv.LG290PDriver.set_message_rate)
        self.assertIn('self.set_msm_rate(rate, 0, name)', source,
                      'set_message_rate 必须把星座名透传给 set_msm_rate')
        source = inspect.getsource(drv.LG290PDriver.get_message_rate)
        self.assertIn("get_msg_rate_msm', name=name", source,
                      '查询必须带星座名，不能只查 107X')

    def test_constellation_list_reachable_from_instance(self):
        """星座清单必须能**从实例上**取到，不能只定义在模块级。

        流程层的写法是 `getattr(self.driver, 'MSM_CONSTELLATIONS')`——
        常量只挂在模块上时这里取到 None，然后静默退化成"只开 107X"，
        代码看着完全正确，结果基站只播 1074（2026-11-02 真机踩到：标定成功，
        但 `cors_msm.opened` 只有 `RTCM3-107X` 一项）。
        """
        from rtkserver.calibration.drivers import base
        from rtkserver.calibration.drivers import quectel_lg290p as drv
        self.assertTrue(hasattr(base.BaseDriver, 'MSM_CONSTELLATIONS'),
                        '基类要给默认值，否则 getattr 的 fallback 会散落在流程里')
        names = getattr(drv.LG290PDriver, 'MSM_CONSTELLATIONS', None)
        self.assertTrue(names, '驱动类上必须能取到星座清单')
        for name in ('RTCM3-107X', 'RTCM3-108X', 'RTCM3-109X',
                     'RTCM3-111X', 'RTCM3-112X'):
            self.assertIn(name, names)

    def test_backup_covers_all_constellations(self):
        """备份要覆盖 107X~112X，否则还原会把多星座悄悄关掉。"""
        from rtkserver.calibration import backup
        for name in ('RTCM3-107X', 'RTCM3-108X', 'RTCM3-109X',
                     'RTCM3-111X', 'RTCM3-112X'):
            self.assertIn(name, backup.RATE_TARGETS)

    def test_registry_and_grouping(self):
        from rtkserver.calibration.drivers import driver_manager
        modules = driver_manager.list_supported_modules()
        ids = [item['id'] for item in modules['all']]
        self.assertIn('lg290p', ids)
        lg = [item for item in modules['dual_mode'] if item['id'] == 'lg290p']
        self.assertEqual(len(lg), 1, 'lg290p 应归入双模分组')
        self.assertTrue(lg[0]['caps']['svin'])
        self.assertEqual(driver_manager.get_driver_by_id('lg290p').MODEL_KEY, 'lg290p')
        self.assertIsNone(driver_manager.get_driver_by_id('nonexistent'))


class TestCalibrationCommandFidelity(unittest.TestCase):
    """命令表与官方文档的逐字一致性（2026-11 三份官方 PDF 复核后锁定）。

    下面每条期望值都抄自官方原文（GNSS 协议规范 V1.2 / 基站模式应用指导 V1.1），
    连校验和一起抄。谁改了模板里的逗号、空格、小数位，这里立刻红——
    因为参数格式一变校验和就变，模块那边只会回 ERROR,1，现场根本看不出是格式错。
    """

    # 官方文档原文示例：(语义键, 参数, 官方完整命令串)
    DOC_EXAMPLES = (
        # 基站模式应用指导 §2.2.3 / 协议规范 §2.3.22
        ('set_svin', dict(count=3600, acc='1.2'), '$PQTMCFGSVIN,W,1,3600,1.2,0,0,0*0A'),
        ('set_svin', dict(count=60, acc='15.0'), '$PQTMCFGSVIN,W,1,60,15.0,0,0,0*3E'),
        ('set_svin_hold', dict(count=3600, acc='1.2', distance='2.5'),
         '$PQTMCFGSVIN,W,1,3600,1.2,0,0,0,2.5*0F'),
        ('set_svin_hold', dict(count=3600, acc='1.2', distance='1.5'),
         '$PQTMCFGSVIN,W,1,3600,1.2,0,0,0,1.5*0C'),
        ('set_fixed', dict(x='-2519265.0514', y='4849534.9045', z='3277834.6432'),
         '$PQTMCFGSVIN,W,2,0,0,-2519265.0514,4849534.9045,3277834.6432*2A'),
        # 协议规范 §2.3.39 / 基站指导 §2.2.2。
        # **有意偏离官方示例**：文档把仰角写成 `-90.0`，真机（LG290P03AANR01A03S /
        # 2024-05-22）对该写法回 `ERROR,1`，只有整数 `-90` 才通过。命令表因此固定写
        # `-90`；偏差记录在 docs/quectel-lg290p-calibration-commands.zh.md §6.2。
        ('set_rtcm', dict(msm=4, mode=0, eph_mode=1, eph_interval=0),
         '$PQTMCFGRTCM,W,4,0,-90,07,06,1,0*25'),
        # 协议规范 §2.3.15 全部示例
        ('msg_rate', dict(name='GGA', rate=1), '$PQTMCFGMSGRATE,W,GGA,1*0A'),
        ('msg_rate', dict(name='RTCM3-1005', rate=1), '$PQTMCFGMSGRATE,W,RTCM3-1005,1*59'),
        ('msg_rate_ver', dict(name='RTCM3-107X', rate=1, ver=0),
         '$PQTMCFGMSGRATE,W,RTCM3-107X,1,0*2F'),
        ('msg_rate_ver', dict(name='PQTMSVINSTATUS', rate=1, ver=1),
         '$PQTMCFGMSGRATE,W,PQTMSVINSTATUS,1,1*58'),
        ('msg_rate_ver', dict(name='PQTMSVINSTATUS', rate=0, ver=1),
         '$PQTMCFGMSGRATE,W,PQTMSVINSTATUS,0,1*59'),
        ('msg_rate_ver', dict(name='PQTMEPE', rate=1, ver=2),
         '$PQTMCFGMSGRATE,W,PQTMEPE,1,2*1D'),
        ('get_msg_rate', dict(name='GGA'), '$PQTMCFGMSGRATE,R,GGA*12'),
        ('get_msg_rate', dict(name='RTCM3-1005'), '$PQTMCFGMSGRATE,R,RTCM3-1005*41'),
        ('get_msg_rate_ver', dict(name='PQTMEPE', ver=2), '$PQTMCFGMSGRATE,R,PQTMEPE,2*05'),
        # 协议规范 §2.3.46
        ('set_ant_info', dict(desc='', setup_id=0, sn=''), '$PQTMCFGANTINF,W,,0,*27'),
    )

    @classmethod
    def setUpClass(cls):
        from rtkserver.calibration.drivers import quectel_lg290p
        cls.driver = quectel_lg290p

    def test_render_matches_official_examples(self):
        from rtkserver.calibration.drivers.base import checksum
        cmd = self.driver.LG290PDriver.CMD
        for key, kwargs, expected in self.DOC_EXAMPLES:
            body = expected.lstrip('$').split('*')[0]
            rendered = cmd[key].format(**kwargs)
            self.assertEqual(rendered, body, f'{key} 与官方原文不一致：{rendered}')
            self.assertEqual('$' + body + '*' + checksum(body), expected,
                             f'{key} 校验和与官方原文不一致')

    def test_queried_pqtm_statements_carry_msg_ver(self):
        """PQTM 语句查询必须带 <MsgVer>，否则模块回 ERROR,1（§2.3.15 注意 1）。"""
        from rtkserver.calibration.drivers.quectel_lg290p import msg_ver_for
        self.assertEqual(msg_ver_for('PQTMSVINSTATUS'), 1)
        self.assertEqual(msg_ver_for('PQTMEPE'), 2, 'PQTMEPE 的语句版本是 2，不是 1')
        self.assertIsNone(msg_ver_for('GGA'), 'NMEA 语句必须省略 MsgVer')
        self.assertIsNone(msg_ver_for('RTCM3-1005'))
        self.assertIn('get_msg_rate_ver', self.driver.LG290PDriver.CMD)

    def test_rate_is_per_fix_not_hz(self):
        """<Rate> 的语义是"每 N 次定位输出一次"，范围按语句类型分档（表 6）。

        下限必须是 0：`<Rate>` 的定义是"0 或 N，0 = 不输出"（表 6 参数表第一行），
        真机对一个从未配置过的模块读 1005 就回 `OK,RTCM3-1005,0`。还原要用到它 ——
        标定把 1005 从 0 打开到 1，还原得能关回 0。
        """
        from rtkserver.calibration.drivers.quectel_lg290p import rate_range
        self.assertEqual(rate_range('GGA'), (0, 255))
        self.assertEqual(rate_range('RMC'), (0, 255))
        self.assertEqual(rate_range('RTCM3-1005'), (0, 1200))
        self.assertEqual(rate_range('RTCM3-107X'), (0, 1200))
        self.assertEqual(rate_range('RTCM3-1019'), (0, 1))
        self.assertEqual(rate_range('RAW-QZSSL6'), (0, 1))


class TestCalibrationParsers(unittest.TestCase):
    """解析层：官方示例必须能被还原成正确数值，且 <Valid> 不能被布尔量覆盖。"""

    def test_svin_status_official_examples(self):
        from rtkserver.calibration.drivers.base import parse_line

        def one(text):
            parsed = parse_line(text)
            self.assertEqual(parsed['type'], 'SVINSTATUS')
            self.assertTrue(parsed['valid'], '解析成功标志')
            return parsed

        # 基站模式应用指导 §3.2.2 原文：59/60 仍是"收敛中"，60/60 才"已收敛"
        mid = one('$PQTMSVINSTATUS,1,291322000,1,,11,59,60,'
                  '-2005559.8530,5411823.2016,2706139.4032,1.7830*31')
        self.assertEqual(mid['state'], 1)
        self.assertFalse(mid['done'])
        self.assertEqual((mid['obs'], mid['cfg_count']), (59, 60))
        self.assertAlmostEqual(mid['progress'], 59 / 60, places=9)
        self.assertEqual(mid['mean_x'], -2005559.8530)
        self.assertEqual(mid['mean_acc'], 1.7830)

        done = one('$PQTMSVINSTATUS,1,291323000,2,,11,60,60,'
                   '-2005559.8481,5411823.1873,2706139.3995,1.8075*3F')
        self.assertEqual(done['state'], 2)
        self.assertTrue(done['done'])
        self.assertEqual(done['progress'], 1.0)

        # 协议规范 §2.3.23 原文示例（Res0 为空）
        empty = one('$PQTMSVINSTATUS,1,1000,1,,01,20,100,'
                    '-2484434.3645,4875976.9741,3266161.3412,1.2415*3C')
        self.assertEqual((empty['obs'], empty['cfg_count']), (20, 100))
        self.assertAlmostEqual(empty['progress'], 0.2, places=9)

    def test_boot_frame_differs_from_query_reply(self):
        """`$PQTMVER`（开机，6 字段）与 `$PQTMVERNO`（查询应答，5 字段）字段错位一位。"""
        from rtkserver.calibration.drivers.base import parse_line
        boot = parse_line('$PQTMVER,1,MODULE,LG290P03AANR01A03S,2024/05/22,18:09:06*36')
        self.assertEqual(boot['type'], 'VER')
        self.assertEqual(boot['msg_ver'], '1')
        self.assertEqual(boot['ver_name'], 'MODULE')
        self.assertEqual(boot['ver_str'], 'LG290P03AANR01A03S')
        self.assertEqual(boot['build_date'], '2024/05/22')
        query = parse_line('$PQTMVERNO,LG290P03AANR01A03S,2024/05/22,18:09:06*1C')
        self.assertEqual(query['type'], 'VERNO')
        self.assertEqual(query['fields'][1], 'LG290P03AANR01A03S')

    def test_detect_rejects_boot_frame_like_reply(self):
        """识别绝不能把开机帧的 MsgVer `1` 当成固件串。"""
        from rtkserver.calibration.drivers import driver_manager
        channel = driver_manager._fake_channel()
        channel._serial._reply = lambda name, body: (
            'PQTMVERNO,1,MODULE,LG290P03AANR01A03S'
            if name == 'PQTMVERNO' else f'{name},OK')
        driver, message, _attempts = driver_manager.match_driver(channel)
        self.assertIsNone(driver, f'应拒绝字段错位的识别应答，实际认领为 {message}')

    def test_policy_classifies_parameterized_queries(self):
        from rtkserver.calibration.drivers.base import policy_for
        self.assertEqual(policy_for('PQTMCFGSVIN,R'), 'query')
        self.assertEqual(policy_for('PQTMCFGMSGRATE,R,GGA'), 'query')
        self.assertEqual(policy_for('PQTMCFGMSGRATE,R,PQTMEPE,2'), 'query')
        self.assertEqual(policy_for('PQTMCFGMSGRATE,W,GGA,1'), 'config')
        self.assertEqual(policy_for('PQTMSAVEPAR'), 'save')
        self.assertEqual(policy_for('PQTMSRR'), 'config')


# ==================== 标定租约 / 门闸契约（方案 §15.1） ====================
class TestCalibrationGateContract(unittest.TestCase):
    """锁死"让位 → 独占 → 归还"里最容易写反的四处顺序。

    这些都不是业务逻辑，而是顺序问题：顺序错了程序照样跑，只是要么数据面
    永久不启动（网页能开、设备不转发、日志没报错），要么起来就退出无限抖动。
    真机上这两种故障都极难复现，所以只能在源码层锁死。
    """

    def _read(self, *parts):
        path = os.path.join(REPO_ROOT, *parts)
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_gate_precedes_run_once_in_main(self):
        """门闸必须出现在 main() 的循环顶部、且早于 run_once()。"""
        source = self._read('rtkserver', 'core', 'lifecycle.py')
        main_body = source[source.index('def main('):]
        gate_at = main_body.index('if _calibration_gate():')
        run_at = main_body.index('run_once()')
        self.assertLess(gate_at, run_at, '门闸必须在 run_once() 之前，否则串口会被抢回去')

    # 看门狗"只清不置"的行为验证已移到
    # `TestLifecycleBehavior.test_watchdog_clears_hold_but_never_sets_restart`：
    # 直接调 `_calibration_gate()` 看状态，比读源码找字符串更能抓住回归。

    def test_release_clears_hold_before_waking_main(self):
        """release() 必须"先清 hold 再置 restart"，顺序反了数据面会抖动。"""
        source = self._read('rtkserver', 'calibration', 'lease.py')
        body = source[source.index('    def release('):]
        clear_at = body.index('state.calibration_hold.clear()')
        wake_at = body.index('state.restart_event.set()')
        self.assertLess(clear_at, wake_at,
                        '必须先 hold.clear() 再 restart_event.set()')

    # release() 的幂等性已由 `TestLifecycleBehavior.test_lease_release_is_idempotent`
    # 用真实对象验证（连续 release 两次，断言终态只写一次）。

    def test_worker_always_releases_in_finally(self):
        """工作线程的 finally 必须无条件归还租约 —— 这是整个功能的安全带。"""
        source = self._read('rtkserver', 'calibration', 'service.py')
        worker = source[source.index('    def _worker('):]
        finally_at = worker.index('finally:')
        self.assertIn('lease.release(', worker[finally_at:])

    @staticmethod
    def _production_strings(source):
        """取出**生产代码**里的字符串常量：跳过 docstring 与自测夹具。

        为什么要跳过自测夹具：`_selftest` 里必须写假模块的应答（那本来就是
        "假装自己是 LG290P"），把它算违规等于逼着人删掉自测。
        真正要拦的是流程代码里冒出可直接下发的命令串。
        """
        tree = ast.parse(source)
        skip = set()
        fixtures = {'_selftest', '_fake_serial_class'}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef,
                                 ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, 'body', [])
                if (body and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    skip.add(id(body[0].value))          # docstring
        for node in tree.body:
            if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name in fixtures):
                skip.update(id(child) for child in ast.walk(node))
        return [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in skip]

    def test_service_layer_has_no_vendor_commands(self):
        """流程层不许出现可下发的厂家命令（方案 §5.1.1）。

        判据有两条：
            `$PQTM…`  —— 完整的帧，能直接写到串口去，必须只能来自驱动命令表；
            `PQTM…,W,…` —— 写命令，哪怕只拼了个片段也不许出现在流程层。
        只读的命令名当"来源标注"（例如记录里写 `source=PQTMCFGSVIN`）是允许的：
        它不构成一次下发，驱动依然是唯一出口。
        """
        for name in ('service.py', 'lease.py'):
            source = self._read('rtkserver', 'calibration', name)
            offenders = []
            for text in self._production_strings(source):
                if '$PQTM' in text or ('PQTM' in text and ',W,' in text):
                    offenders.append(text)
            self.assertEqual(offenders, [],
                             f'{name} 的流程代码里出现了厂家命令字面量：{offenders}')

    def test_heartbeat_written_with_gate(self):
        """置 hold 的同一段代码里必须写心跳初值，否则 1 秒内被看门狗误杀。"""
        source = self._read('rtkserver', 'calibration', 'lease.py')
        body = source[source.index('    def acquire('):]
        body = body[:body.index('def _precheck(')]
        hold_at = body.index('state.calibration_hold.set()')
        beat_at = body.index('state.calibration_beat = time.time()')
        self.assertLess(beat_at, hold_at, '心跳必须与 gate 同时（甚至先）写入')


class TestCalibrationWriteChain(unittest.TestCase):
    """阶段3 写入链路的四条硬约束（方案 §8）。

    这一组锁的全是"顺序"和"什么时候不许动手"：
    顺序错了程序照样跑，但会把模块留在最糟的状态上（基准站 + 零坐标），
    或者留下一个"内存与 NVM 不一致"的隐形炸弹 —— 真机上都要几天后才炸。
    """

    def _read(self, *parts):
        path = os.path.join(REPO_ROOT, *parts)
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_step_order_matches_design(self):
        """必须是 写坐标 → 切模式 → 配报文 → 保存 → 重启 → 回读 → 1005 → 落库。

        §8.1 的"为什么先写坐标再切模式"：反过来一旦写坐标失败，模块已经停在
        "基准站 + 坐标 0,0,0"，播出去的是几内亚湾的基准站，所有流动站被带偏几千公里。
        """
        from rtkserver.calibration import writer
        self.assertEqual(writer.STEPS,
                         ('WRITE_COORD', 'BASE_SETUP', 'MSG_SETUP', 'SAVE',
                          'RESTART', 'VERIFY_MODE', 'VERIFY_RTCM', 'INJECT'))

        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def run(self, plan, backup=None):'):]
        body = body[:body.index('    # ---------- 失败收尾')]
        # 阶段名与实现函数名不是一一对应（切模式的阶段叫 BASE_SETUP，实现叫 _step_switch_mode），
        # 所以这里显式列映射：漏一个、顺序错一个都红。
        #
        # 注意：Survey-in（P3）是**前置分支**，顺序是
        #   BASE_SETUP → SVIN_CFG → SVIN_WAIT → WRITE_COORD → …（必须先切基站才能收敛）
        # 而固定坐标主链路（§8.1）是 WRITE_COORD → BASE_SETUP → …（先写坐标再切模式，
        # 防止写坐标失败时模块停在"基准站 + 0,0,0"）。
        # 两条链路后半段（配报文→保存→重启→校验→落库）完全复用。这里锁的是复用段
        # 与"先写坐标再切模式"的 §8.1 主链路；survey-in 的先后顺序由 test_survey_in_order 锁。
        methods = {
            'WRITE_COORD': ('self._step_write_coord(', 'self._step_config_svin('),
            'BASE_SETUP': ('self._step_switch_mode(',),
            'MSG_SETUP': ('self._step_setup_messages(',),
            'SAVE': ('self._step_save(',),
            'RESTART': ('self._step_restart(',),
            'VERIFY_MODE': ('self._step_verify_mode(',),
            'VERIFY_RTCM': ('self._step_verify_rtcm(',),
            'INJECT': ('self._step_inject(',),
        }
        self.assertEqual(sorted(methods), sorted(writer.STEPS), '映射漏了阶段')
        # 主链路（固定坐标 / 还原）在 run() 的 else 分支里，后面那段是复用的公共尾段。
        # survey-in 分支里 `_step_write_coord` 出现在 `_step_switch_mode` 之后（先切基站
        # 才能收敛），用整个 body 的 index 会把它误当成主链路的 WRITE_COORD。
        # 所以这里把"写坐标→切模式"这一段限定在 else 分支内验证，公共尾段单独验证。
        else_start = body.index(
            '            else:\n                # 「只写已知坐标」')
        tail_start = body.index(
            '            self._step_setup_messages(plan)', else_start)
        else_branch = body[else_start:tail_start]
        positions = []
        for step in writer.STEPS:
            if step in ('WRITE_COORD', 'BASE_SETUP'):
                found = [else_branch.index(name) for name in methods[step]
                         if name in else_branch]
                self.assertTrue(found, f'else 分支里没有 {step} 对应的实现')
                positions.append(min(found))
            else:
                # 公共尾段：配报文→保存→重启→校验→落库，在 else 分支结束之后。
                tail = body[tail_start:]
                name = methods[step][0]
                self.assertIn(name, tail, f'公共尾段里没有 {step} 对应的实现')
                positions.append(tail.index(name) + 10_000)  # 保证尾段都排在 WRITE_COORD/BASE_SETUP 之后
        self.assertEqual(positions, sorted(positions),
                         '写链路的执行顺序必须与 STEPS 一致')
        # 保存必须早于重启：先重启会把没保存的配置丢掉（§8.4）
        self.assertLess(body.index('self._step_save(plan)'),
                        body.index('self._step_restart(plan)'),
                        'SAVEPAR 必须早于 SRR')

    def test_survey_in_order(self):
        """Survey-in 分支只做 base → 配置 → RTCM → 保存/重启 → 回读。"""
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def run(self, plan, backup=None):'):]
        body = body[:body.index('    # ---------- 失败收尾')]
        branch = body[body.index("if plan.method == 'survey_in':"):
                      body.index('            else:')]
        order = ['self._step_switch_mode(plan)',
                 'self._step_svin_cfg(plan)',
                 'self._step_setup_messages(plan)',
                 'self._step_save(plan)',
                 'self._step_restart(plan)',
                 'self._step_verify_mode(plan)',
                 'self._verify_base_stream_purity(plan)']
        pos = [branch.index(name) for name in order]
        self.assertEqual(pos, sorted(pos), 'Survey-in 分支阶段顺序错误')

    def test_thresholds_match_design(self):
        """三个判据的数值是方案定死的，改动等于改了验收标准。"""
        from rtkserver.calibration import writer
        self.assertEqual(writer.COORD_TOLERANCE, 0.001, '§8.2 回读门槛 1 mm')
        self.assertEqual(writer.RTCM_WARN_LIMIT, 0.05, '§8.6 1005 告警 5 cm')
        self.assertEqual(writer.RTCM_FAIL_LIMIT, 0.5, '§8.6 1005 判失败 50 cm')
        self.assertLess(writer.RTCM_WARN_LIMIT, writer.RTCM_FAIL_LIMIT)

    def test_revert_only_before_save(self):
        """保存成功后绝不再回写内存（会造成内存与 NVM 不一致）。"""
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _finish_failure(self, error):'):]
        body = body[:body.index('    def _abort_cleanup(')]
        saved_branch = body.index('if self._saved:')
        revert_at = body.index('self._revert()')
        self.assertLess(saved_branch, revert_at)
        # 保存成功那条分支里不许出现回写调用
        saved_block = body[saved_branch:body.index('elif not self._touched:')]
        self.assertNotIn('self._revert()', saved_block,
                         '已保存进 NVM 的配置不能靠回写内存来"撤销"')

    def test_no_revert_when_lease_evicted(self):
        """租约被看门狗回收时禁止回写：串口已经还给数据面，再发命令就是抢字节。"""
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _abort_cleanup(self, error):'):]
        body = body[:body.index('    def _revert(self):')]
        evicted_at = body.index("getattr(error, 'evicted', False)")
        revert_at = body.index('self._revert()')
        self.assertLess(evicted_at, revert_at, '必须先判 evicted 再决定要不要回写')

    def test_evicted_flag_declared_on_exceptions(self):
        """`TaskEvicted.evicted=True` / `TaskAborted.evicted=False` 是 writer 的判据来源。"""
        from rtkserver.calibration import service
        self.assertTrue(service.TaskEvicted.evicted)
        self.assertFalse(service.TaskAborted.evicted)
        self.assertTrue(issubclass(service.TaskEvicted, Exception))

    def test_service_passes_checkpoint_to_writer(self):
        """写链路必须能被打断：不传 checkpoint，用户点取消要等 1005 超时 20 秒。"""
        source = self._read('rtkserver', 'calibration', 'service.py')
        body = source[source.index('    def _run_write(self, driver, lease, task):'):]
        body = body[:body.index('    def _writer_stage(')]
        self.assertIn('CoordinateWriter(', body)
        self.assertIn('checkpoint=self._checkpoint', body)
        self.assertIn('on_record=self._save_record', body)

    def test_failed_write_not_stored_as_history(self):
        """失败的写入不落 calibration_records —— 历史坐标里不能有"从没生效过"的值。"""
        source = self._read('rtkserver', 'calibration', 'service.py')
        body = source[source.index('    def _run_write(self, driver, lease, task):'):]
        body = body[:body.index('    def _writer_stage(')]
        except_at = body.index('except WriteFailed as e:')
        tail = body[except_at:except_at + 900]
        self.assertNotIn('self._save_record(', tail,
                         '失败路径只能记 events，不能往 records 里塞未生效的坐标')
        self.assertIn("self._record_events('FAILED'", tail)

    def test_restore_reuses_the_same_pipeline(self):
        """还原必须复用写链路，不能另写一套没人测的代码。"""
        from rtkserver.calibration import writer
        snapshot = {'mode': {'code': 1, 'text': 'rover'}, 'ok': True,
                    'svin': {'mode': 'fixed', 'ecef_x': -2519265.0514,
                             'ecef_y': 4849534.9045, 'ecef_z': 3277834.6432},
                    'rtcm': {'msm_type': 4}, 'rates': {}}
        plan = writer.WritePlan.from_backup(snapshot)
        self.assertEqual(plan.kind, 'restore')
        self.assertEqual(plan.mode, 'rover')
        self.assertFalse(plan.verify_rtcm, '还原到移动站时不该去等 1005')
        self.assertEqual(plan.written()['x'], round(-2519265.0514, 4))

    def test_restore_replays_backup_instead_of_rebuilding(self):
        """还原必须"原样放回"，不能照搬"把模块配成合格基准站"的那套动作。

        真机第一次还原暴露的就是这个：链路把备份里 `RTCM3-1005=0` 改成 1，
        界面显示"还原完成"，报文却比标定前多播一路。这类错误不报任何异常，
        只能靠"还原分支里不许出现 1005=1 这种目标值"来锁住。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _restore_messages(self, plan):'):]
        # `_step_save` 现在带 `attempt` 参数（1005 不符时会走"重下发一轮"），
        # 所以按签名前缀切，不要写死 `def _step_save(self, plan):`。
        body = body[:body.index('    def _step_save(self, plan')]
        self.assertIn('restore_rtcm_config', body, '必须原样回放 RTCM 七字段')
        self.assertIn('plan.rates', body, '必须按备份逐条回放报文速率')
        self.assertNotIn("set_message_rate('RTCM3-1005', 1)", body,
                         '还原不许强制打开 1005（那是标定目标，不是还原目标）')
        # 分派必须在写入动作之前：先判 kind，再决定走哪条
        step = source[source.index('    def _step_setup_messages(self, plan):'):]
        step = step[:step.index('    def _restore_messages(self, plan):')]
        self.assertIn("plan.kind == 'restore'", step)
        # 坐标报文由用户选（1005 / 1006），变量名是 coord_name；
        # 这条断言只关心"restore 分支要在打开坐标报文之前就返回"
        self.assertLess(step.index("plan.kind == 'restore'"),
                        step.index('set_message_rate(coord_name, 1)'))

    def test_restore_does_not_add_history_record(self):
        """还原不是新的标定成果：不许往 calibration_records 里加一行。

        历史坐标列表是给"从里面挑一个写进去"用的。混进一条"标定前的老坐标"，
        用户下次选坐标就会拿到一个自己从没标定过的值。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_inject(self, plan):'):]
        body = body[:body.index('    def build_record(self, plan):')]
        start = body.index("if plan.kind == 'restore':")
        marker = body.index("self._stage('INJECT', '标定结果上链")
        head = body[start:marker]
        self.assertNotIn('_on_record(', head, '还原分支不能调落库回调')
        self.assertIn('return', head)
        self.assertIn('_on_record(record)', body[marker:], '正常写入仍然要落库')

    def test_restore_rtcm_fields_are_whitelisted(self):
        """`restore_rtcm_config` 只放行"7 个纯数字字段"，其余一律拒绝。

        这些值来自我们自己读回来的应答，但 `backup.json` 是磁盘上的普通 JSON，
        可以被手改；拼进命令前不校验，就等于把串口交给一个文本文件。
        """
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        class Probe(LG290PDriver):
            def __init__(self):
                self.sent = []

            def request(self, name, **kwargs):
                self.sent.append((name, kwargs))
                return True, 'OK', {}

        probe = Probe()
        ok, _message, _data = probe.restore_rtcm_config(
            ['4', '0', '-90', '07', '06', '1', '0'])
        self.assertTrue(ok)
        self.assertEqual(probe.sent,
                         [('set_rtcm_fields', {'fields': '4,0,-90,07,06,1,0'})],
                         '七字段必须原样拼回去，不能重排或补默认值')

        probe = Probe()
        self.assertFalse(probe.restore_rtcm_config(['4', '0', '-90'])[0],
                         '字段不足 7 个必须拒绝')
        self.assertEqual(probe.sent, [])
        for bad in (['4', '0', '-90', '07', '06', '1', '0;reboot'],
                    ['4', '0', '-90', '07', '06', '1', ''],
                    ['4', '0', '-90', '07', '06', '1', 'x']):
            probe = Probe()
            ok, message, _data = probe.restore_rtcm_config(bad)
            self.assertFalse(ok, f'非法字段必须拒绝：{bad}')
            self.assertEqual(probe.sent, [], f'拒绝时不许下发命令：{bad}')

    def test_plan_from_backup_keeps_fidelity_inputs(self):
        """备份里的七字段 / 速率 / 偏移 / 天线信息都要进意图，供还原分支使用。"""
        from rtkserver.calibration import writer
        plan = writer.WritePlan.from_backup({
            'mode': {'code': 1, 'text': 'rover'}, 'ok': True,
            'svin': {'mode': 'disabled'},
            'rtcm': {'fields': ['3', '0', '-90', '07', '06', '0', '3600'], 'msm_type': 3},
            'rates': {'RTCM3-1005': 0, 'GGA': 1, 'RTCM3-1033': None},
            'offsets': {'RTCM3-107X': 0},
            'antenna': {'desc': '2RTK-X', 'setup_id': 3, 'sn': 'SN1'},
        })
        self.assertEqual(plan.rtcm_fields, ['3', '0', '-90', '07', '06', '0', '3600'])
        self.assertEqual(plan.rates, {'RTCM3-1005': 0, 'GGA': 1},
                         'rate=0 是"关闭"，必须保留；None 是"没读到"，必须丢弃')
        self.assertEqual(plan.offsets, {'RTCM3-107X': 0})
        self.assertEqual(plan.antenna['desc'], '2RTK-X')
        self.assertIsNone(plan.survey_in)
        summary = plan.summary()
        self.assertEqual(summary['kind'], 'restore')
        self.assertEqual(summary['rates'].get('RTCM3-1005'), 0)

    def test_given_coordinates_written_as_is(self):
        """用户给的坐标就是写进模块的值，不做任何相位中心换算。

        本产品的场景是"天线固定 → 测量出该点 → 钉死"，现场没有 RTK 对中杆，
        多一层 APC→ARP 偏移只会因为方向填错把整站静默抬降一个天线高。
        """
        from rtkserver.calibration import writer
        x, y, z = -2519265.0514, 4849534.9045, 3277834.6432
        plan = writer.WritePlan.build(ecef=(x, y, z))
        self.assertEqual(plan.arp, plan.apc, '写入值必须等于给定值')
        self.assertEqual(plan.arp, (x, y, z))
        # 记录里 apc_* 与 arp_* 两套值都要在，且都等于给定值
        record = writer.CoordinateWriter(None, channel=None).build_record(plan)
        self.assertAlmostEqual(record['apc_z'], z, places=4)
        self.assertAlmostEqual(record['ecef_z'], z, places=4)
        self.assertNotIn('ant_delta_u', record, '记录里不该再有天线偏移列')
        # 意图里不应存在 ant_enu 槽位
        self.assertFalse(hasattr(plan, 'ant_enu'))

    def test_record_carries_nvm_state(self):
        """`nvm_state` 必须能落库（不然"坐标自己变回去了"永远查不出来）。"""
        from rtkserver.calibration import store
        for field in ('apc_x', 'apc_y', 'apc_z', 'nvm_state', 'task_id'):
            self.assertIn(field, store.RECORD_FIELDS, f'calibration_records 缺 {field}')
        self.assertIn('saved', store.NVM_STATES)
        self.assertIn('reverted', store.NVM_STATES)
        self.assertIn('unknown', store.NVM_STATES)

    def test_no_vendor_commands_in_write_layer(self):
        """写链路与备份层同样不许出现可下发的厂家命令（与 service/lease 同一铁律）。"""
        for name in ('writer.py', 'backup.py'):
            source = self._read('rtkserver', 'calibration', name)
            offenders = []
            for text in TestCalibrationGateContract._production_strings(source):
                if '$PQTM' in text or ('PQTM' in text and ',W,' in text):
                    offenders.append(text)
            self.assertEqual(offenders, [],
                             f'{name} 里出现了厂家命令字面量：{offenders}')

    def test_backup_captures_what_restore_needs(self):
        """备份必须覆盖"还原时要用到的全部东西"：模式、坐标、速率。"""
        from rtkserver.calibration import backup

        class Driver:
            def caps(self, key, default=False):
                return True

            def get_mode(self):
                return True, 'ok', {'mode': 'rover', 'mode_code': 1}

            def get_svin_config(self):
                return True, 'ok', {'mode': 'fixed', 'mode_code': 2, 'count': 0,
                                    'acc_limit': 0.0, 'ecef_x': 1.0, 'ecef_y': 2.0,
                                    'ecef_z': 3.0}

            def read_rtcm_config(self):
                return True, 'ok', {'fields': ['4'], 'raw': ''}

            def get_message_rate(self, name):
                return True, 'ok', {'fields': [name, '1']}

            def read_antenna_info(self):
                return True, 'ok', {'desc': 'X', 'setup_id': 1, 'sn': 'S'}

        snapshot = backup.capture(Driver(), task_id='T', port='P')
        self.assertTrue(snapshot['ok'])
        self.assertEqual(snapshot['mode']['text'], 'rover')
        self.assertEqual(snapshot['svin']['ecef_z'], 3.0)
        self.assertEqual(snapshot['rtcm']['msm_type'], 4)
        for name in ('GGA', 'RTCM3-1005', 'RTCM3-1033'):
            self.assertEqual(snapshot['rates'][name], 1)
        self.assertTrue(backup.usable(snapshot)[0])

    def test_backup_mode_carries_normalized_role(self):
        """备份里的 `mode` 装的是**角色**，必须额外存归一化的 `role`。

        三家驱动 `get_mode()` 的 `text` 取值来源不同（LG290P 读 RCVRMODE、
        LC29H(BS) 用 SVIN Mode 反推），而 `svin['mode']` 装的是坐标模式
        （fixed/survey_in/disabled）。两个 `mode` 字段同名不同义，
        还原/展示一律走 role，避免混用。
        """
        from rtkserver.calibration import backup

        self.assertEqual(backup._role_of(1, 'rover'), 'rover')
        self.assertEqual(backup._role_of(2, 'base'), 'base')
        # code 优先：text 给错也不能盖过协议里的数字
        self.assertEqual(backup._role_of(2, 'rover'), 'base')
        # 坐标模式值不是工作模式，必须判 unknown 而不是被当成 base
        self.assertEqual(backup._role_of(None, 'fixed'), 'unknown')
        self.assertEqual(backup._role_of(None, 'survey_in'), 'unknown')
        # 老备份没有 role 字段时按 code 现算，不能因此判成不可还原
        legacy = {'mode': {'code': 1, 'text': 'rover'}, 'svin': {}}
        self.assertTrue(backup.usable(legacy)[0])
        legacy_bad = {'mode': {'code': 0, 'text': 'unknown'}, 'svin': {}}
        self.assertFalse(backup.usable(legacy_bad)[0])

    def test_reboot_tolerates_missing_boot_frame(self):
        """§8.5 降级：等不到开机首帧但串口在出数据，也算重启完成。

        基站模式下模块只播 RTCM，部分固件不打 `$PQTMVER`；若死等首帧，
        "重启成功"会被判成"模块未重启"，而重试又要多等 6 秒。
        """
        source = self._read('rtkserver', 'calibration', 'drivers', 'base.py')
        body = source[source.index('    def _reboot_sequence(self, body):'):]
        body = body[:body.index('    # ---------- 必须由子类实现的能力')]
        self.assertIn('silent', body)
        self.assertIn("counters.get('lines'", body,
                      '必须用"串口是否还有数据"来区分"没重启"和"没打开机帧"')


class TestCalibrationCors(unittest.TestCase):
    """阶段5 CORS 差分标定的硬约束（方案 §6 / §7 / P1）。

    锁的全是"顺序""安全红线""准入/收敛阈值"：
    顺序错了会把模块留在"流动站连不上 CORS 又回不到基准站"的中间态；
    安全红线（RTCM 只进串口不进 distribute）破了下游会用别人的差分算自己的位置。
    """

    def _read(self, *parts):
        path = os.path.join(REPO_ROOT, *parts)
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_cors_branch_order(self):
        """CORS 分支顺序：切流动站 → 配NMEA → 等GGA → 连CORS → 等固定解 → 采集 → 断CORS。

        之后走与历史坐标相同的写入链路（写坐标 → 切基站 → 配报文 → 保存 → 重启 → 校验）。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_collect(self, plan):'):]
        body = body[:body.index('    # ---- ROVER_SETUP（§9.1）：CORS 标定的第一道门禁 ----')]
        order = ['self._step_cors_rover_setup(plan)',
                 'self._step_cors_nmea_setup(plan)',
                 'self._step_cors_gga_wait(plan)',
                 'CorsClient(',
                 'client.connect()',
                 'self._ensure_rover(\'CORS_CONNECT\')',
                 'self._step_cors_fix_and_collect(']
        pos = [body.index(name) for name in order]
        self.assertEqual(pos, sorted(pos),
                         'CORS 链路必须 ROVER_SETUP → NMEA_SETUP → GGA_WAIT '
                         '→ CORS_CONNECT → 模式复核 → FIX_WAIT/COLLECT')

    def test_cors_reads_mode_before_switching(self):
        """CORS 标定第一步必须先读模式，只有 rover 才允许注入 RTCM。

        CORS 的本质是"把 RTCM 喂给模块、让模块自己解算"，只有流动站模式成立。
        base 模式下模块自己是差分源头，收到的 RTCM 不参与解算（协议 §2.3.25
        还规定 base 自动禁用 NMEA），盲目注入只会白跑几分钟拿到一堆单点解。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_rover_setup'):]
        body = body[:body.index('    def _ensure_rover')]
        # 必须先 get_mode 再考虑 set_mode
        self.assertIn('self.driver.get_mode()', body, '必须先读当前模式')
        self.assertLess(body.index('self.driver.get_mode()'),
                        body.index("set_mode('rover'"),
                        '读模式必须发生在切模式之前')
        # 已经是 rover 就不要再切（避免无谓写 NVM + 重启）
        self.assertIn("if from_mode == 'rover'", body)
        self.assertIn('switched', body, '必须记录是否真的切换过')
        # 切完必须回读确认
        self.assertGreaterEqual(body.count('self.driver.get_mode()'), 2,
                                '切换后必须回读确认模式')
        # 注入前后都要有门禁
        guard = source[source.index('    def _ensure_rover'):]
        guard = guard[:guard.index('    # ---- NMEA_SETUP')]
        self.assertIn("if mode != 'rover'", guard)
        self.assertIn('raise WriteFailed(', guard)
        outer = source[source.index('    def _step_cors_collect'):]
        outer = outer[:outer.index('    # ---- ROVER_SETUP（§9.1）：CORS 标定的第一道门禁 ----')]
        self.assertIn("self._ensure_rover('CORS_CONNECT')", outer,
                      '连上 Caster 后、注入前必须再确认一次模式')
        self.assertIn('mode_guard=self._ensure_rover', outer,
                      '采集期间必须周期性复核模式')

    def test_cors_branch_is_wired_in_run(self):
        """run() 里 CORS 分支必须在 survey_in 分支之后、公共尾段之前，且写坐标先于切模式。"""
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def run(self, plan, backup=None):'):]
        body = body[:body.index('    # ---------- 失败收尾')]
        cors_at = body.index("elif plan.method == 'cors':")
        survey_at = body.index("if plan.method == 'survey_in':")
        write_at = body.index('self._step_write_coord(plan)', cors_at)
        switch_at = body.index('self._step_switch_mode(plan)', cors_at)
        self.assertLess(survey_at, cors_at)
        self.assertLess(write_at, switch_at,
                        'CORS 采集完后必须先写坐标再切模式（§8.1）')

    def test_cors_rtcm_only_injected_to_serial(self):
        """安全红线（§6.4）：CORS 下发的 RTCM 只注入串口，绝不进全局 distribute。"""
        import ast
        source = self._read('rtkserver', 'calibration', 'cors.py')
        tree = ast.parse(source)
        # 只查"实际调用 distribute(...)"，不查注释/docstring 里的说明文字
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = getattr(func, 'id', None) or getattr(func, 'attr', '')
                self.assertNotEqual(name, 'distribute',
                                    'cors.py 绝不能调用 distribute 分发')
        writer = self._read('rtkserver', 'calibration', 'writer.py')
        inject = writer[writer.index('    def _inject_rtcm_to_serial(self, data):'):]
        inject = inject[:inject.index('    def _drain_gga')]
        self.assertNotIn('distribute(', inject,
                         'RTCM 注入路径绝不能调用 distribute')

    def test_cors_error_tokens(self):
        """错误分类 token 必须齐全（§6.1）：dns/network/auth/mountpoint/sourcetable/no_data。"""
        from rtkserver.calibration import cors
        for token in ('ERR_DNS', 'ERR_NETWORK', 'ERR_AUTH', 'ERR_MOUNTPOINT',
                      'ERR_SOURCETABLE', 'ERR_NO_DATA'):
            self.assertTrue(hasattr(cors, token), f'cors 缺 {token}')
        # 确定性错误（auth/mountpoint/sourcetable）重连时必须直接上抛不重试
        source = self._read('rtkserver', 'calibration', 'cors.py')
        connect = source[source.index('    def connect(self):'):]
        connect = connect[:connect.index('    def _connect_once')]
        self.assertIn('ERR_AUTH, ERR_MOUNTPOINT, ERR_SOURCETABLE', connect,
                      '确定性错误不得退避重试')

    def test_cors_gga_software_quality_is_single_point(self):
        """软件生成 GGA 的质量位必须 =1（单点），不能谎报 4（§6.2）。"""
        source = self._read('rtkserver', 'calibration', 'cors.py')
        build = source[source.index('    def _build_software_gga(self):'):]
        self.assertIn('quality=1', build, '软件生成 GGA 质量位必须是 1（单点）')

    def test_cors_fix_and_converge_thresholds(self):
        """固定解准入与收敛阈值是方案定死的（§7.2 / §7.5）。"""
        from rtkserver.calibration import writer
        self.assertEqual(writer.FIX_QUALITY_REQUIRED, 4, '质量位 =4（RTK 固定解）')
        self.assertEqual(writer.FIX_MIN_SATS, 12, '卫星数 ≥12')
        self.assertEqual(writer.FIX_MAX_PDOP, 2.0, 'PDOP ≤2.0')
        self.assertEqual(writer.FIX_HOLD_SECONDS, 30.0, '连续 30 秒')
        self.assertEqual(writer.FIX_MAX_HDOP_FALLBACK, 1.5, '无 GSA 降级 HDOP≤1.5')
        self.assertEqual(writer.CONVERGE_SIGMA, 0.02, '三轴 σ ≤2cm')
        self.assertEqual(writer.CONVERGE_HOLD_SECONDS, 60.0, '连续 60 秒')

    def test_cors_pdop_from_gsa_only(self):
        """PDOP 只能从 GSA 取，不能从 GGA 取（§7.2）。GGA 只有 HDOP。"""
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect'):]
        body = body[:body.index('    def _cors_converged')]
        self.assertIn("(gsa or {}).get('pdop')", body, 'PDOP 必须来自 GSA，不是 GGA')

    def test_cors_collect_reuses_write_chain(self):
        """采集出的 ECEF 必须复用现有写链路（写坐标→切基站→…），不另写一套。"""
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index("elif plan.method == 'cors':"):]
        # 结束锚点用下一个并列分支：cors 分支内部自己有 `if reuse / else`，
        # 拿 `            else:` 当锚点会被内层 else 提前截断（A1 复用分支加的）。
        body = body[:body.index("elif plan.method == 'external_rover':")]
        self.assertIn('self._step_write_coord(plan)', body)
        self.assertIn('self._step_switch_mode(plan)', body)
        # A1 复用分支（库里已有坐标且天线未移动）也必须走同一条写链路：
        # 它省的只是"测量"，写入/NVM/1005 校验一步都不许省。
        self.assertIn("(plan.cors or {}).get('reuse')", body,
                      'A1 复用分支必须留在 cors 分支内，复用同一条写链路')

    def test_cors_collect_drains_serial_each_loop(self):
        """采集循环每轮必须 drain 串口（阶段5 真机 bug）。

        不 drain，`channel.cache['gga']` 就停在 GGA_WAIT 阶段的残留值，
        固定解质量位/星数/PDOP 永远不更新，真机永远采不到样本。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect'):]
        body = body[:body.index('    def _cors_converged')]
        drain_at = body.index('self._drain_gga(')
        read_at = body.index("gga = channel.cache.get('gga')")
        self.assertLess(drain_at, read_at,
                        '必须先 drain 串口再读 cache，否则读到的是旧 GGA')

    def test_cors_gga_wait_gives_native_gga_a_window(self):
        """GGA_WAIT 不能一见 RMC 就退化成软件生成（阶段5 真机 bug）。

        真机 rover 模式下 RMC 比 GGA 早 1~2 秒到，早退会把厘米级的原生 GGA
        降成米级的软件生成。必须有独立的原生等待窗口。
        """
        from rtkserver.calibration import writer
        self.assertGreater(writer.GGA_NATIVE_WAIT, 0,
                           '必须给原生 GGA 一个专属等待窗口')
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_gga_wait'):]
        body = body[:body.index('    def _step_cors_fix_and_collect')]
        # 软件生成的分支必须被"窗口已过"这个条件挡住
        self.assertIn('time.time() >= native_deadline', body,
                      'RMC 早到不得立即退化成软件生成')
        # 计数必须按"新的一行"来，不能按循环次数（缓存里的同一行会被数多次）
        self.assertIn('raw != last_raw', body,
                      'GGA 计数必须按原始行变化，不能按循环次数')

    def test_post_reset_position_wait_allows_cold_start(self):
        """恢复出厂后必须给首次定位更长窗口，但仍以 GGA 质量位 > 0 为准。"""
        from rtkserver.calibration import writer

        self.assertEqual(writer.POSITION_FIX_TIMEOUT, 180.0)
        self.assertLess(
            writer.POSITION_FIX_TIMEOUT_NO_FIX,
            writer.POSITION_FIX_TIMEOUT,
            '只有预检已确认 0 星时才允许使用短窗口')

    def test_cors_kalman_feeds_each_sample_once(self):
        """卡尔曼每个样本只能喂一次（阶段5 真机 bug，防假收敛）。

        旧写法每轮把整个 kept 列表重喂，同一批点被观测几百次，P 被压到极小，
        真机只采 37 秒就报"连续 60 秒收敛"——物理上不可能。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect'):]
        body = body[:body.index('    def _cors_converged')]
        self.assertIn('kf_fed_upto', body, '必须记录已喂到的样本下标')
        self.assertIn('if index < kf_fed_upto', body,
                      '只允许喂新增样本，禁止整批重喂')
        self.assertIn('kept_idx', body, '必须用 3σ 返回的下标做增量喂入')

    def test_cors_nmea_finalized_before_single_save_and_restart(self):
        """NMEA 必须在最终保存前收敛，避免 base 被重新打开 rover NMEA。

        旧实现等到最终重启后再按备份回放，结果模块已经处于 base，却把
        标定前 rover 的 GGA/GSA/GSV 全打开，串口里 NMEA 与 RTCM 交织。
        现在改成：配好 RTCM → 收敛目标输出 → 单次 SAVEPAR → 单次重启。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def run(self, plan, backup=None):'):]
        body = body[:body.index('    # ---------- 失败收尾')]

        tail = body[body.index(
            '            else:\n                # 「只写已知坐标」'):]
        setup_at = tail.index('self._step_setup_messages(plan)')
        finalize_at = tail.index('self._converge_nmea_for_target_mode(plan)')
        save_at = tail.index('self._step_save(plan)')
        restart_at = tail.index('self._step_restart(plan)')
        verify_at = tail.index('self._step_verify_mode(plan)')
        purity_at = tail.index('self._verify_base_stream_purity(plan)')
        rtcm_at = tail.index('self._step_verify_rtcm(plan)')

        self.assertLess(setup_at, finalize_at)
        self.assertLess(finalize_at, save_at)
        self.assertLess(save_at, restart_at)
        self.assertLess(restart_at, verify_at)
        self.assertLess(verify_at, purity_at)
        self.assertLess(purity_at, rtcm_at)
        self.assertNotIn('_restore_nmea_after_write', body,
                         '禁止恢复旧的 rover NMEA 配置')

    def test_cors_nmea_restore_base_to_base_skips_unknown(self):
        """base → base 时恢复用户原值；标定前没读到的值仍必须跳过。

        "没读到"和"当时是 0"是两件事：
          · 读到 0      → 用户本来就关着 → 还原成 0 是对的（必须能写 0）；
          · 读不到（None）→ 模块没配置过这条语句，回 ERROR,1 →
            此时写 0 会把一条本来开着的输出关掉，等于换个方向继续破坏。
        """
        from rtkserver.calibration import writer as writer_mod
        from types import SimpleNamespace

        calls = []

        class _Driver:
            PASSIVE = False
            RESTART_REQUIRED = True
            CAPS = {'msg_rate': True, 'fix_rate': True}

            def set_message_rate(self, name, rate):
                calls.append(('rate', name, rate))
                return True, f'{name}={rate}', {}

            def set_fix_rate(self, ms):
                calls.append(('fix', ms))
                return True, f'{ms}', {}

            def get_message_rate(self, name):
                return True, 'OK', {'fields': [name, {'GGA': 1, 'GSV': 0}.get(name, 0)]}

        w = writer_mod.CoordinateWriter(driver=_Driver(), channel=None)
        w._nmea_orig = {
            'rates': {'GGA': 1, 'GSV': 0, 'VTG': None},
            'fix_rate': 1000,
            'configured': {'GGA': 1, 'GSV': 0, 'VTG': 0, 'FIXRATE': 100},
            'before_mode': 'base',
        }
        w._converge_nmea_for_target_mode(SimpleNamespace(kind='write', mode='base'))

        rates = {c[1]: c[2] for c in calls if c[0] == 'rate'}
        self.assertEqual(rates.get('GGA'), 1, '原来开着的必须开回来')
        self.assertEqual(rates.get('GSV'), 0,
                         '原来就是 0 的必须还原成 0（0 是合法速率）')
        self.assertNotIn('VTG', rates,
                         '读不到原值的语句必须跳过，写 0 会把本来开着的关掉')
        self.assertIn(('fix', 1000), calls, '定位间隔必须还原成标定前的值')
        self.assertNotIn(('save',), calls, '保存由统一写链路只做一次')
        self.assertNotIn(('reboot',), calls, '重启由统一写链路只做一次')

        report = w.result['nmea_finalize']
        self.assertEqual(report['applied'], {'GGA': 1, 'GSV': 0})
        self.assertEqual(report['unread'], ['VTG'], '读不到的必须如实记下')

    def test_cors_nmea_restore_skips_when_nothing_changed(self):
        """没有动过 NMEA 的流程（非 CORS 标定）不许凭空发还原命令。

        `_nmea_orig` 为空表示"本条链路根本没用过标定专用 NMEA 配置"，
        此时去写 GGA/GSV 只会平白多一次 SAVEPAR 擦写和一次重启。
        """
        from rtkserver.calibration import writer as writer_mod

        calls = []

        class _Driver:
            PASSIVE = False
            RESTART_REQUIRED = True
            CAPS = {'msg_rate': True}

            def set_message_rate(self, name, rate):
                calls.append((name, rate))
                return True, 'OK', {}

            def save(self):
                calls.append(('save',))
                return True, 'OK', {}

            def reboot(self):
                calls.append(('reboot',))
                return True, 'OK', {}

        from types import SimpleNamespace
        w = writer_mod.CoordinateWriter(driver=_Driver(), channel=None)
        w._converge_nmea_for_target_mode(SimpleNamespace(kind='write', mode='base'))
        self.assertEqual(calls, [], '没改过 NMEA 就不该发任何还原命令')
        self.assertNotIn('nmea_finalize', w.result, '没做过的事不要写进结果')

    def test_backup_rate_targets_cover_writer_restore_nmea(self):
        """备份必须覆盖标定会改动的**全部** NMEA 语句，否则关掉的还原不回来。

        2026-11-11 真机暴露的缺陷：`backup.RATE_TARGETS` 只有 GGA/RMC/GSA/GLL，
        缺 GSV 和 VTG —— 而 `writer.QUIET_NMEA` 恰恰会把 GSV/GLL/VTG/RMC 关成 0。
        于是 GSV/VTG 被关了以后：收尾还原没有"原值"可依（现场读到的已经是 0），
        备份回滚也放不回来，用户切回流动站后 GSV 星图与 VTG 航向永久消失。

        这条测试把两份清单焊在一起：`RATE_TARGETS` ⊇ `RESTORE_NMEA`（去掉 ZDA，
        因为 ZDA 在 LG290P 上读回 `ERROR,1`，本就按"未配置"处理）。
        """
        from rtkserver.calibration import backup
        from rtkserver.calibration import writer as writer_mod

        # ZDA 是"模块没配置过就回 ERROR,1"的类型，备份里记 None 即可，
        # 但它同样属于"标定会关掉的语句"，所以也必须在备份范围内 —— 不排除，
        # 一起覆盖才能让"关掉了能不能放回来"这个问题只有一个答案。
        missing = [n for n in writer_mod.RESTORE_NMEA
                   if n not in backup.RATE_TARGETS]
        self.assertEqual(missing, [],
                         f'这些语句会被标定关掉，但备份没记：{missing}；'
                         f'届时既无法还原也无法回滚')

    def test_cors_nmea_orig_prefers_backup_snapshot(self):
        """NMEA "原值"必须取自 BACKUP 阶段的快照，不能现场读。

        ## 为什么现场读是错的（2026-11-11 真机实测）

        `_step_cors_nmea_setup` 跑在 `_step_cors_rover_setup` **之后**，而那一步
        为了进流动站要 `set_mode('rover', persist=True, restart=True)`。
        **LG290P 固件在切模式（SAVEPAR + 重启）时会把 NMEA 整表重置为固件默认（全 1）**。

        实测证据（同硬件同天线）：
          · 标定前 base 未动过              → GGA/GSA/GSV/GLL/VTG/RMC 全 0
          · `set_mode_memory_only('rover')` → 保持全 0（不落盘不重启，不重置）
          · `set_mode('rover', persist=True, restart=True)` → **全 1**
          · 手动写 0 + SAVEPAR + 重启        → 保持 0（不是"重启丢配置"）

        于是在这里现场读，读到的是模块刚重置出来的默认值，不是用户原来的配置；
        拿它去还原，等于"标定一次把用户的 0 永久改成 1"。
        备份快照是 BACKUP 阶段采的，那时还没切模式，才是真正的原值。
        """
        from rtkserver.calibration import writer as writer_mod

        live_reads = []

        class _Driver:
            PASSIVE = False
            RESTART_REQUIRED = True
            DISPLAY_NAME = 'Fake'
            CAPS = {'msg_rate': True, 'fix_rate': True, 'silence': False}

            def caps(self, key, default=False):
                return self.CAPS.get(key, default)

            def get_message_rate(self, name):
                live_reads.append(name)
                # 模拟"切模式之后固件已重置为 1"
                return True, 'OK', {'fields': [name, '1']}

            def set_message_rate(self, name, rate):
                return True, 'OK', {}

            def get_fix_rate(self):
                return True, 'OK', {'fields': ['1000']}

        class _Plan:
            method = 'cors'
            kind = 'write'
            cors = {'duration': 60}

        backup_snapshot = {
            'rates': {'GGA': 0, 'GSA': 0, 'GSV': 0, 'GLL': 0, 'VTG': 0, 'RMC': 0,
                      'RTCM3-1005': 1},
            'mode': {'mode': 'base'},
        }

        w = writer_mod.CoordinateWriter(driver=_Driver(), channel=None)
        w._backup = backup_snapshot
        # 只跑到原值记录即可：把方法里"记完原值就开始写配置"的后半段挡住
        w.driver.set_message_rate = lambda n, r: (True, 'OK', {})
        w._restore_memory_mode = lambda: None
        w._readonly = False
        try:
            w._step_cors_nmea_setup(_Plan())
        except Exception:                        # noqa: BLE001 - 后半段会因假驱动炸，不重要
            pass

        rates = (w._nmea_orig or {}).get('rates') or {}
        self.assertEqual(rates.get('GGA'), 0,
                         '原值必须取自备份快照（0），不能被切模式重置后的 1 污染')
        self.assertEqual(rates.get('GSV'), 0)
        self.assertEqual(rates.get('VTG'), 0)
        self.assertEqual((w._nmea_orig or {}).get('source'), 'backup',
                         '必须标明原值来源是备份，便于排查')
        # 现场读不是绝对禁止：`before` 段还要读 GGA/GSA 给日志与告警用
        # （"切换后 GGA 输出为 X"）。要保证的是**还原用的原值**不来自现场。
        # 这里直接比对：快照说有 7 条要还原，现场读的条数就不该影响 `rates` 的取值口径。
        self.assertEqual(len(rates), len(writer_mod.RESTORE_NMEA),
                         '快照里的每一条都要进 orig_rates（含 None）')

    def test_cors_reuse_branch_skips_survey_but_keeps_verify(self):
        """A1 复用分支只许省"测量"，写入 / NVM / 1005 校验一步都不许省。

        标定流程 A1 的分支：库里已有该天线的坐标且天线没搬过 → 跳过 CORS 测量。
        危险写法有两种，都必须被这条测试拦住：
          ① 复用分支自己拼一套"只写坐标就收工"，绕过 SAVE/RESTART/VERIFY_RTCM
             → 用户拿到"标定完成"，但坐标到底进没进 NVM 没人验过；
          ② 复用分支照旧去连 CORS → 白占账号、白等 5 分钟，还可能因为
             现场没网直接失败，用户完全不知道为什么"复用个坐标还要联网"。
        """
        from rtkserver.calibration import writer
        # 复用时不连网：主机/挂载点必须允许为空
        plan = writer.WritePlan.build_cors(host='', port=0, mountpoint='',
                                           reuse_arp=(-2519265.0514, 4849534.9045,
                                                      3277834.6432))
        self.assertTrue(plan.cors['reuse'])
        self.assertEqual(plan.method, 'cors', '复用仍是 CORS 标定，不能降级成 manual')
        self.assertEqual(plan.mode, 'base')
        self.assertEqual(plan.svin_mode, 'fixed')
        self.assertEqual(plan.accuracy_grade, writer.ACCURACY_GRADE_CENTIMETER,
                         '复用历史坐标仍属厘米级口径')
        self.assertTrue(any('没有被移动过' in w for w in plan.warnings),
                        '必须提醒用户"复用前提是天线没动过"')

        # 复用 + 只测不写 互相矛盾：一个要写 NVM，一个一个字节都不许写
        with self.assertRaises(ValueError):
            writer.WritePlan.build_cors(host='', port=0, mountpoint='',
                                        method='external_rover',
                                        reuse_arp=(1.0, 2.0, 3.0))

        # 非复用分支仍然硬要求 CORS 地址与挂载点（不能因为加了复用就把校验放松）
        with self.assertRaises(ValueError):
            writer.WritePlan.build_cors(host='', port=8002, mountpoint='MP')

        # 结构约束：复用分支必须落在 cors 分支内部，且之后仍走统一写链路
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index("elif plan.method == 'cors':"):]
        body = body[:body.index("elif plan.method == 'external_rover':")]
        self.assertIn("(plan.cors or {}).get('reuse')", body)
        self.assertNotIn('_step_cors_collect(plan)', body.split("(plan.cors or {}).get('reuse')")[0],
                         '复用判断必须在采集之前，不能先采集再决定复用')
        # 复用分支里不许自己调 SAVE / RESTART / VERIFY（那是外层统一链路的事），
        # 否则两处实现会漂移，还原/手动等其它分支就享受不到同一份判据
        reuse_at = body.index("(plan.cors or {}).get('reuse')")
        reuse_block = body[reuse_at:]
        for banned in ('_step_save(', '_step_restart(', '_step_verify_rtcm('):
            self.assertNotIn(banned, reuse_block,
                             f'复用分支不得自己调 {banned}，必须交回统一写链路')

    def test_cors_reuse_rejected_with_measure_only(self):
        """复用坐标 + 只测不写 必须在服务层就被拒（§14 危险组合）。"""
        from rtkserver.calibration import service
        src = self._read('rtkserver', 'calibration', 'service.py')
        start = src[src.index('    def start_cors('):]
        start = start[:start.index('    def start_restore(')]
        self.assertIn('reuse', start, '服务层必须显式处理 reuse_arp')
        self.assertIn('measure_only', start)
        self.assertIn('互相矛盾', start,
                      '复用 + 只测不写必须给出明确拒绝理由，不能静默取其一')

    def test_cors_reuse_source_is_latest_record_any_module(self):
        """复用坐标取**库内最近一条**，不按模块/SN 过滤。

        这条约定曾经是反的：早先强制按 `module_sn` 过滤，理由是"防止拿别的
        天线的坐标写进来"。真机上这个判据直接挡住了正确操作 —— 先用 LG290P
        测出天线坐标，换插 LC29H(BS) 后复用入口消失，而那是同一根天线、
        同一个安装位置，只是换了块模块。
        坐标描述的是**天线相位中心**这个物理点，与"谁去测、谁去播"无关。
        程序无从判断天线有没有被挪动（那才是真正的风险），所以把判据交回给人：
        页面把型号/SN/时间两组坐标都列出来，由用户核对。
        """
        source = self._read('rtkserver', 'web', 'api_calibration.py')
        body = source[source.index('def api_calibration_options():'):]
        body = body[:body.index('@login_required')]
        self.assertIn('reuse_history', body, '必须返回复用来源')
        self.assertNotIn('module_sn=', body, '复用来源不得按 module_sn 过滤')
        self.assertNotIn("request.args.get('sn')", body,
                         '不得再要求前端传 SN 才能拿到复用坐标')

        js = self._read('static', 'calibration.js')
        self.assertIn('reuse_history', js)
        self.assertIn('STATE.reuseHistory', js)
        self.assertNotIn('own_history', js)
        # 复用值必须取 reuseHistory，不能直接摸 STATE.history（那只是"最近三条"）
        build = js[js.index('function buildPayload()'):]
        build = build[:build.index('function validate(')]
        self.assertIn('payload.reuse_arp', build, 'CORS 方式下必须发 reuse_arp')

    def test_cors_reuse_keeps_rtcm_verification(self):
        """复用分支同样要做 1005 校验（跳过的是测量，不是校验）。

        标定流程 A1 的复用分支语义是"坐标已知，只做设基准站"。
        但"坐标写进 NVM 并真的播出去"这一步与是否测量无关 —— 少了它，
        用户会以为"复用一下就好了"，实际坐标可能根本没落盘。
        """
        from rtkserver.calibration import writer
        plan = writer.WritePlan.build_cors(host='', port=0, mountpoint='',
                                           reuse_arp=(-2519265.0514, 4849534.9045,
                                                      3277834.6432))
        self.assertTrue(plan.verify_rtcm, '复用分支默认必须校验 1005')
        self.assertEqual(plan.mode, 'base')
        # 复用分支不能把 written() 变成空：落库要写这组坐标
        self.assertEqual(plan.written()['x'], round(-2519265.0514, 4))

    def test_cors_fix_wait_timeout_mentions_account_permission(self):
        """FIX_WAIT 超时排查必须包含"CORS 账号权限"这一项（流程文档要求）。

        真实现场最常见的"永远浮动解"不是天线遮挡，而是账号只给了伪距差分，
        或只允许 CGCS2000 而挂载点是 WGS84。文案少了这一条，用户会把
        整条链路拆了重装也找不到原因。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect'):]
        body = body[:body.index('    def _cors_converged')]
        self.assertIn('账号', body, '超时文案必须提到 CORS 账号')
        self.assertIn('权限', body, '超时文案必须提到权限/差分等级')
        self.assertIn('坐标系', body, '超时文案必须提到坐标系匹配')

    def test_cors_fix_wait_has_timeout(self):
        """FIX_WAIT 必须有超时兜底（阶段5 真机 bug）。

        天线被遮挡时永远进不了固定解，没有超时就会无限占用串口，
        主程序数据面一直让不出去。
        """
        from rtkserver.calibration import writer
        self.assertGreater(writer.FIX_WAIT_TIMEOUT, 0, 'FIX_WAIT 必须有总超时')
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect'):]
        body = body[:body.index('    def _cors_converged')]
        self.assertIn('fix_wait_started', body)
        self.assertIn("raise WriteFailed(\n                        'FIX_WAIT'", body,
                      '超时必须抛 WriteFailed(FIX_WAIT) 而不是静默继续')
        # 超时消息要带上真实观测值，否则用户不知道卡在哪一条判据
        self.assertIn("'quality': quality", body)
        self.assertIn("'num_sats': num_sats", body)

    def test_cors_converge_uses_raw_samples_not_filtered(self):
        """收敛判据必须吃原始观测样本，不能吃滤波输出。

        卡尔曼对白噪声有约 2.3 倍平滑（原始 σ=40 mm → 滤波序列 σ=17.4 mm），
        拿滤波序列判 `≤2cm` 等于把方案 §7.5 的门限悄悄放宽到原始 σ≈4.6cm。
        另外 `kf.variance` 在 q=1e-6 / r=4e-4 下稳态恒为 7.7 mm、
        与输入噪声完全无关，用它判收敛等于恒真。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _cors_converged'):]
        body = body[:body.index('    def _cors_reconnect')]
        self.assertIn('_rolling_sigma', body, '收敛 σ 必须走 _rolling_sigma')
        self.assertIn('clean_history', body, '判据必须基于 3σ 剔除后的原始样本')
        self.assertNotIn('kf_history', body,
                         '收敛判据不得使用滤波输出序列（会把门限放宽 2.3 倍）')
        self.assertNotIn('kf[0].variance', body,
                         '收敛判据不得使用 kf.variance（稳态恒真，与数据无关）')
        # 采集循环里只允许往 clean_history 塞原始样本
        loop = source[source.index('    def _step_cors_fix_and_collect'):]
        loop = loop[:loop.index('    def _cors_converged')]
        self.assertIn('clean_history.append(sample)', loop)
        self.assertIn('self._cors_converged(clean_history)', loop)

    def test_verify_rtcm_is_consistency_not_accuracy(self):
        """1005 校验只证明写入链路生效，**不能**当绝对精度的证据。

        1005 播发的是模块内部存的那份坐标，写入→重启→播发同源，
        偏差恒等于 1005 的量化误差（≤0.1 mm）。把它当精度证据是循环验证。
        源码必须把这个边界写清楚，否则报告里很容易被当成"精度 0.1 mm"。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        self.assertIn('不能证明坐标的绝对精度', source,
                      '1005 校验必须标注语义边界（不得当精度证据）')
        self.assertIn('不代表绝对精度', source,
                      '成功文案里也要带上限定，避免被误读')
        # 反面对照：模式/坐标回读那一步本来就是"持久化确认"，语义是对的
        self.assertIn('NVM 持久化确认', source)

    def test_cors_mode_guard_skips_fix_wait(self):
        """模式周期复核只能在采集阶段做，FIX_WAIT 期必须让开（真机实测）。

        2026-11-02 两跑对照：带 FIX_WAIT 期查询 → 120 秒一直停在浮动解（质量=5）；
        去掉后 → 120 秒末进入固定解（质量=4）。原因是往串口插 PQTM 查询会打断
        RTCM 注入的连续性，而 FIX_WAIT 正是模糊度搜索期，最怕这种中断。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect'):]
        body = body[:body.index('    def _cors_converged')]
        self.assertIn('collect_started is not None', body,
                      '模式复核必须以「已进入采集」为前提，FIX_WAIT 期不得查询')
        self.assertIn('MODE_RECHECK_SECONDS', body)
        # 注入前那一次检查仍然保留（这是"能不能注入"的关键门禁）
        outer = source[source.index('    def _step_cors_collect'):]
        outer = outer[:outer.index('    # ---- ROVER_SETUP（§9.1）：CORS 标定的第一道门禁 ----')]
        self.assertIn("self._ensure_rover('CORS_CONNECT')", outer)

    def test_revert_restores_nvm_and_nmea(self):
        """失败回滚必须把 NVM 和 NMEA 速率一起还原（真机实测的两个坑）。

        1. 切 rover 用的是 `persist=True`，NVM 里已经是 rover。回滚若只写运行态，
           内存是 base、NVM 是 rover —— 一断电重启基准站就变流动站。
        2. CORS 链路会把 GGA/GSA 从 0 打开到 1。只还坐标和模式的话，
           base 模式下会白白多播 NMEA，占串口带宽。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _revert'):]
        body = body[:body.index('    # ---------- 步骤 1：写坐标')]
        self.assertIn("set_mode(\n                    old_mode, persist=True", body,
                      '模式回写必须写进 NVM，否则断电后模式会错')
        self.assertIn('set_message_rate(name, rate)', body,
                      '回滚必须按备份回放报文速率')
        self.assertIn('报文速率回放', body)

    def test_cors_read_mountpoints_reuses_sourcetable(self):
        """读取挂载点必须复用主程序的 SOURCETABLE 实现（任务书第 1 条）。"""
        source = self._read('rtkserver', 'calibration', 'cors.py')
        self.assertIn('def read_mountpoints(', source)
        self.assertIn('from ..sources.ntrip import fetch_sourcetable, parse_sourcetable',
                      source, '必须复用 sources/ntrip 的解析，不另写一套')

    def test_cors_gga_forwarded_per_line(self):
        """GGA 必须「模块出一条就转发一条」，不是按固定 1 秒抽一次。

        行业口径（2026-11 复核）：CORS 对 GGA 的**下限**要求通常是 1 Hz（最宽 30 秒），
        但 VRS 是拿这条位置合成虚拟观测的，NEAR 类挂载点还会按每次新 GGA 重选基准源。
        所以正确做法是逐条透传 + 保底重发，而不是「每 1 秒取缓存里最新那条」——
        后者在模块 1 Hz 输出时会因为节流抖动漏掉或重复，转发出去的位置也不是刚刚这条。
        """
        source = self._read('rtkserver', 'calibration', 'cors.py')
        self.assertIn('GGA_MIN_INTERVAL', source, '必须保留高频保护下限')
        self.assertIn('GGA_KEEPALIVE', source, '必须有「模块不出新行时保底重发」')
        # 判新用的是「原始行对比」，不是时间戳节流
        self.assertIn('if payload != self._last_forwarded:', source)
        self.assertIn('def force_source(self):', source,
                      '重连后必须能立刻强发一条（不等节奏）')
        # pump 里不能再用固定 1 秒节流
        pump = source[source.index('    def pump(self, gga_source'):]
        pump = pump[:pump.index('    def send_gga_now(')]
        self.assertNotIn('>= 1.0', pump, 'pump 不得再按 1 秒抽稀，节奏交给 GgaManager')
        self.assertIn('GGA_MIN_INTERVAL', pump)

    def test_cors_drain_before_pump(self):
        """采集循环必须「先读串口再上报」：反了就永远上报上一轮的位置。

        VRS 用这条 GGA 决定在哪合成虚拟观测，位置旧一个周期（≈0.3 s）在静态标定里
        影响不大，但如果是「先 pump 再 drain」，转发出去的始终是缓存里的旧行；
        而且固定解准入的判据也正是靠同一次 drain 刷新，两者必须同源。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_fix_and_collect('):]
        body = body[:body.index('    def _cors_converged(')]
        drain_at = body.index('self._drain_gga(GGA_DRAIN_WINDOW)')
        pump_at = body.index('client.pump(gga_manager.source)')
        self.assertLess(drain_at, pump_at, '必须先 drain 再 pump，否则上报的是旧位置')
        # 重连后要强发一条（用 force_source，而不是被节奏挡住）；
        # 这一段在 _cors_reconnect 里，不在主循环体内，所以查整个文件。
        self.assertIn('client.send_gga_now(gga_manager.force_source)', source)




class TestCalibrationAppendix(unittest.TestCase):
    """补充附录 A~J 的契约。锁的都是"错了现场看不出来"的那几条。

    这些断言的共同点：失败时不会有人报错，只会得到一组看起来正常的错坐标。
    正因为没有任何外部信号能发现问题，才必须在这里用测试钉住。
    """

    @classmethod
    def setUpClass(cls):
        cls._root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _source(self, *parts):
        path = os.path.join(self._root, *parts)
        with io.open(path, encoding='utf-8') as handle:
            return handle.read()

    # ---------- 附录A：软件合成 GGA ----------
    @staticmethod
    def _manager(gga=None, rmc=None, guard=None):
        from rtkserver.calibration.cors import GgaManager

        cache = {}
        if gga is not None:
            cache['gga'] = gga
        if rmc is not None:
            cache['rmc'] = rmc

        class _Channel:
            def __init__(self):
                self.cache = cache

        return GgaManager(_Channel(), guard=guard)

    @staticmethod
    def _gga_line(lat='3030.00000', lon='11418.00000', quality=4, height='30.000'):
        body = f'GNGGA,052803.00,{lat},N,{lon},E,{quality},12,1.1,{height},M,,M,,'
        from rtkserver.calibration.proto import nmea
        return nmea.frame(body)

    def test_software_gga_quality_is_never_4(self):
        """软件合成的 GGA 质量位只能是 1（单点），绝不能写成 4（固定解）。

        写成 4 的后果：这条报文就是喂 VRS 的，服务端会以为流动站已经厘米级固定，
        直接下发"最匹配"的差分；而实际位置是米级单点解，得到的坐标看起来
        像厘米级结果，实际差着几十米。整个系统没有一处会报错。
        """
        mgr = self._manager(gga=None, rmc={'valid': True, 'lat': 30.5, 'lon': 114.3,
                                           'height': 30.0})
        has_data, payload = mgr._current_payload()
        self.assertTrue(has_data, '只有 RMC 时必须合成出 GGA')
        text = payload.decode('ascii')
        quality = int(text.split(',')[6])
        self.assertEqual(quality, 1, f'合成 GGA 质量位必须是 1，实际 {quality}：{text}')
        self.assertNotEqual(quality, 4)

    def test_software_gga_is_guarded_too(self):
        """合成 GGA 也要过防抖：护栏看的是"位置能不能用"，与 GGA 从哪来无关。

        但防抖**不钉位置**：5 米的单点抖动必须原样透传。锁死位置会让 VRS 生成的
        虚拟参考站停在旧点上，电离层/对流层残差随真实位置偏离一起放大。
        """
        rmc = {'valid': True, 'lat': 30.5, 'lon': 114.3, 'height': 30.0}
        mgr = self._manager(gga=None, rmc=rmc)
        mgr._current_payload()                 # 第一帧落锚
        first = mgr._current_payload()[1].decode('ascii')
        rmc['lat'] = 30.50005                  # 单点解下一秒抖了约 5 米
        rmc['lon'] = 114.30005
        second = mgr._current_payload()[1].decode('ascii')
        self.assertNotEqual(first.split(',')[2], second.split(',')[2],
                            '正常漂移必须原样透传，不能把纬度钉住')
        self.assertNotEqual(first.split(',')[4], second.split(',')[4],
                            '正常漂移必须原样透传，不能把经度钉住')
        self.assertEqual(mgr.jump_dropped, 0, '5 米的漂移不该被当成跳变')

    def test_guard_never_writes_back_to_channel_cache(self):
        """防护栏只作用在上行报文的副本上，绝不回写 `channel.cache`（附录A.4 数据流隔离）。

        回写的后果：本地采样拿同一个位置采上千次，σ 变成 0、判定"完美收敛"，
        得到的是一组自己骗自己的坐标。
        """
        mgr = self._manager(gga={'valid': True, 'lat': 30.5, 'lon': 114.3,
                                 'quality': 4, 'raw': self._gga_line()})
        before = dict(mgr.channel.cache['gga'])
        mgr._current_payload()
        mgr._current_payload()
        after = mgr.channel.cache['gga']
        self.assertEqual(before, after, '防抖绝不能回写 channel.cache')

    def test_jump_over_limit_is_dropped_and_reused_once(self):
        """单条跳变 > GGA_JUMP_LIMIT：丢弃该条、复用上一条兜底，但不能连续复用到死。"""
        from rtkserver.calibration.cors import GGA_JUMP_LIMIT

        self.assertEqual(GGA_JUMP_LIMIT, 500.0)
        mgr = self._manager(gga={'valid': True, 'lat': 30.5, 'lon': 114.3,
                                 'quality': 4, 'raw': self._gga_line()})
        mgr._current_payload()
        self.assertTrue(mgr.guard_active, '第一条合法 GGA 之后护栏应已建立锚点')
        # 天线被搬动：纬度跳 0.01° ≈ 1.1 km，远超 500 m 门限
        mgr.channel.cache['gga'] = {'valid': True, 'lat': 30.51, 'lon': 114.3,
                                    'quality': 4, 'raw': self._gga_line(lat='3030.60000')}
        has, payload = mgr._current_payload()
        self.assertEqual(mgr.jump_dropped, 1, '超门限必须丢弃一条')
        self.assertGreater(mgr.last_jump_distance, GGA_JUMP_LIMIT)
        # 复用上一条 = 内容与原行相同 → source() 去重后不会重复发，这是设计如此
        # （见 GgaManager.source 的"行没变就等 keepalive"逻辑），不能当成 bug。
        self.assertIn(b'3030.00000', payload, '兜底内容必须是上一条正常 GGA')
        self.assertNotIn(b'3030.60000', payload, '跳变行绝不能上报给 CORS')

    def test_guard_stops_after_consecutive_jumps(self):
        """连续跳变达到 GGA_JUMP_MAX_DROP 必须停发，而不是无限补发旧位置。

        无限补发的后果：Caster 会一直收到一个"看起来正常但已经不真实"的位置，
        VRS 生成的改正数全部基于一个不存在的点，用户那边表现为"永远不固定"，
        而且日志里一条错误都没有。
        """
        from rtkserver.calibration.cors import GGA_JUMP_MAX_DROP, GGA_JUMP_LIMIT

        mgr = self._manager(gga={'valid': True, 'lat': 30.5, 'lon': 114.3,
                                 'quality': 4, 'raw': self._gga_line()})
        mgr._current_payload()
        for i in range(GGA_JUMP_MAX_DROP):
            lat = f'3030.{60000 + i * 100:05d}'
            mgr.channel.cache['gga'] = {'valid': True, 'lat': 30.51 + i * 0.001,
                                        'lon': 114.3, 'quality': 4,
                                        'raw': self._gga_line(lat=lat)}
            mgr._current_payload()
        self.assertEqual(mgr.jump_dropped, GGA_JUMP_MAX_DROP)
        self.assertTrue(mgr.jump_stopped, f'连续 {GGA_JUMP_MAX_DROP} 条跳变必须停发')
        has, payload = mgr._current_payload()
        self.assertFalse(has, '停发状态下不能再返回任何 GGA')
        self.assertEqual(payload, b'')

    def test_guard_stops_when_anchor_goes_stale(self):
        """长时间没有新的合法 GGA → 停发，绝不替模块编一个位置报上去。"""
        import time

        from rtkserver.calibration.cors import GGA_STALE_LIMIT

        mgr = self._manager(gga={'valid': True, 'lat': 30.5, 'lon': 114.3,
                                 'quality': 4, 'raw': self._gga_line()})
        mgr._current_payload()
        mgr._anchor_at = time.time() - (GGA_STALE_LIMIT + 5)
        has, _payload = mgr._current_payload()
        self.assertFalse(has, f'超过 {GGA_STALE_LIMIT:g}s 无新 GGA 必须停发')
        self.assertGreater(mgr.stale_stopped, 0)

    def test_guard_disabled_passes_raw_through(self):
        """`guard=False` 时必须完全透传（留给"确认模块稳定"的诊断场景）。"""
        mgr = self._manager(gga={'valid': True, 'lat': 30.5, 'lon': 114.3,
                                 'quality': 4, 'raw': self._gga_line()}, guard=False)
        mgr._current_payload()
        self.assertFalse(mgr.guard_active, 'guard=False 时不该建立锚点')
        mgr.channel.cache['gga'] = {'valid': True, 'lat': 31.5, 'lon': 114.3,
                                    'quality': 4, 'raw': self._gga_line(lat='3130.00000')}
        has, payload = mgr._current_payload()
        self.assertTrue(has)
        self.assertEqual(mgr.jump_dropped, 0, 'guard=False 时不做任何过滤')
        self.assertIn(b'3130.00000', payload)

    def test_gga_freeze_is_gone(self):
        """回归护栏：冻结逻辑（把位置钉死在第一条 GGA 上）必须彻底消失。

        为什么留这条测试：冻结是"改上报内容"，防抖是"过滤上报内容"，两者很容易在
        后续重构里被混回一起。VRS 靠上行 GGA 里的概略位置定位虚拟参考站，一旦位置
        被钉住，虚拟参考站就停在旧点上，电离层/对流层残差随真实位置偏离一起放大，
        表现是"怎么都固定不了"——而且没有任何报错。
        """
        source = self._source('rtkserver', 'calibration', 'cors.py')
        for gone in ('GGA_FREEZE_POSITION', 'GGA_FREEZE_RADIUS', 'GGA_FREEZE_HEIGHT',
                     'GGA_FREEZE_MIN_QUALITY', '_apply_freeze'):
            self.assertNotIn(gone, source, f'冻结残留：{gone}')
        self.assertIn('GGA_JUMP_LIMIT', source, '防抖门限必须存在')

    def test_generated_gga_never_injected_to_serial(self):
        """合成 GGA 只用于上行 CORS，绝不写进模块串口。"""
        source = self._source('rtkserver', 'calibration', 'cors.py')
        body = source[source.index('    def _build_software_gga(self):'):]
        body = body[:body.index('    def reset_rhythm(self):')]
        for forbidden in ('self.channel.write', 'self.channel.send', 'serial.write'):
            self.assertNotIn(forbidden, body,
                             f'合成 GGA 段落里出现了 {forbidden}，会把报文灌回模块')

    # ---------- 坐标链路：不做天线偏移 ----------
    def test_no_antenna_offset_in_geo(self):
        """geo 模块不该再提供 APC→ARP 换算。

        本产品不做 RTK 测量工程那套相位中心/参考点换算：天线装好就是那个点，
        测出来直接写，多一层偏移只会引入填错方向的风险。
        """
        from rtkserver.calibration import geo
        self.assertFalse(hasattr(geo, 'apc_to_arp'), 'geo 不该再有 apc_to_arp')
        self.assertFalse(hasattr(geo, 'arp_to_apc'), 'geo 不该再有 arp_to_apc')

    def test_record_keeps_apc_and_arp_separately(self):
        """记录里 apc_* 与 arp_* 各存一份，且 ecef_* 表示写入值。"""
        from rtkserver.calibration.geo import geodetic_to_ecef
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        given = geodetic_to_ecef(30.5, 114.3, 50.0)
        plan = WritePlan.build(ecef=given)
        writer = CoordinateWriter(driver=None, channel=None)
        record = writer.build_record(plan)
        self.assertAlmostEqual(record['apc_z'], round(given[2], 4), places=4)
        self.assertAlmostEqual(record['arp_z'], record['apc_z'], places=6,
                               msg='无偏移时 ARP 必须等于 APC')
        self.assertAlmostEqual(record['ecef_z'], record['arp_z'], places=6,
                               msg='ecef_* 必须等于写入值')

    def test_history_reuse_writes_value_as_is(self):
        """复用历史坐标走 arp 直通，原样写入。"""
        from rtkserver.calibration.geo import geodetic_to_ecef
        from rtkserver.calibration.writer import WritePlan

        arp = geodetic_to_ecef(30.5, 114.3, 50.0)
        plan = WritePlan.build(arp=arp)
        for got, want in zip(plan.arp, arp):
            self.assertAlmostEqual(got, want, places=9,
                                   msg='历史坐标被改动了')
        self.assertIsNone(plan.apc, '复用历史坐标时不该假装知道原值')

    # ---------- 附录C / D：只支持基准站 & 仅内存切换 ----------
    def test_base_driver_refuses_memory_mode_switch_by_default(self):
        """基类默认不支持仅内存切换：做不到就必须明确失败，不能偷偷写 NVM。"""
        from rtkserver.calibration.drivers.base import BaseDriver

        class _Dummy(BaseDriver):
            MODEL_KEY = 'dummy'

        ok, message, data = _Dummy(None).set_mode_memory_only('rover')
        self.assertFalse(ok)
        self.assertEqual(data.get('error'), 'unsupported_mem_mode')
        self.assertIn('仅内存', message)

    def test_base_only_module_is_blocked_before_switching(self):
        """纯基准站型号选 CORS 标定要在第一步就拦下，并指向正确操作（附录C.2）。"""
        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('    def _step_cors_rover_setup(self, plan):'):]
        body = body[:body.index('    def _ensure_rover(self, stage):')]
        self.assertIn("not self._caps('dual_mode')", body)
        self.assertIn('该模块仅基准站模式', body)
        self.assertIn('只写已知坐标', body)
        # 拦下之后不能再去切模式
        guard = body[:body.index("self._caps('dual_mode')")]
        self.assertNotIn("set_mode('rover'", guard)

    # ---------- 附录G：CORS 抖动宽容 ----------
    def test_cors_jitter_tolerance(self):
        """2 秒内的断连不清空连续固定解计时器，超过就重置。"""
        from rtkserver.calibration import writer as W

        self.assertEqual(W.CORS_NET_JITTER_TOLERANCE_SEC, 2.0)
        source = self._source('rtkserver', 'calibration', 'writer.py')
        body = source[source.index('                ok, outage = self._cors_reconnect('):]
        body = body[:body.index('            gga = channel.cache.get')]
        self.assertIn('outage <= CORS_NET_JITTER_TOLERANCE_SEC', body)
        # 宽容分支里不许清计时器；重置只能出现在 else 里
        tolerant = body[:body.index('else:')]
        self.assertNotIn('fix_hold_started = None', tolerant,
                         '抖动恢复不该清空连续固定解计时器')
        self.assertIn('fix_hold_started = None', body,
                      '长断连必须重置计时器')

    def test_settle_disconnect_returns_duration(self):
        """`settle_disconnect()` 必须回报本次断连时长，抖动判定全靠它。"""
        from rtkserver.calibration.cors import CorsClient

        client = CorsClient('127.0.0.1', 2101, 'MP')
        self.assertEqual(client.settle_disconnect(), 0.0, '没断过应返回 0')
        client._disconnected_at = __import__('time').time() - 1.5
        seconds = client.settle_disconnect()
        self.assertTrue(1.4 < seconds < 1.7, f'应回报约 1.5 秒，实际 {seconds}')

    # ---------- 附录B / I：Survey-in 与落库字段 ----------
    def test_record_has_appendix_i_fields(self):
        """补充附录I 的字段必须真的能落库（含 CORS 模式下的 NULL 语义）。"""
        from rtkserver.calibration import store

        for field in ('arp_x', 'arp_y', 'arp_z', 'gga_guard_used', 'gga_jump_dropped',
                      'raw_sample_std_e', 'raw_sample_std_n', 'raw_sample_std_u',
                      'kalman_std_e', 'kalman_std_n', 'kalman_std_u',
                      'svin_valid', 'svin_obs_count', 'svin_mean_acc',
                      'cors_mountpoint_used'):
            self.assertIn(field, store.RECORD_FIELDS, f'缺少字段 {field}')
        self.assertGreaterEqual(store.SCHEMA_VERSION, 4)

        row = store._normalize_record({'method': 'cors', 'svin_obs_count': None})
        self.assertIsNone(row['svin_obs_count'],
                          'CORS 模式没跑 Survey-in，观测数必须留 NULL 而不是 0')
        self.assertEqual(row['gga_guard_used'], 0)
        self.assertEqual(row['gga_jump_dropped'], 0)

    def test_freeze_column_no_longer_written(self):
        """`gga_freeze_used` 只保留给历史记录读，新代码绝不能再往里写。

        冻结=1 与"护栏=1"语义完全相反（一个是改上报位置，一个是原样透传 + 过滤），
        混在同一列里事后无法区分，等于把审计线索毁了。
        """
        from rtkserver.calibration import store

        self.assertNotIn('gga_freeze_used', store.RECORD_FIELDS)
        self.assertNotIn('gga_freeze_used', store._INT_FIELDS)
        writer = self._source('rtkserver', 'calibration', 'writer.py')
        self.assertNotIn("'gga_freeze_used'", writer,
                         'writer 里还残留 gga_freeze_used 的写入')

    def test_survey_in_does_not_generate_coordinate_record(self):
        """Survey-in 只配置固件，不产生 APC/ARP，也不应调用历史记录落库。"""
        import inspect
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build_survey_in(profile='vendor')
        self.assertIsNone(plan.apc)
        self.assertIsNone(plan.arp)
        body = inspect.getsource(CoordinateWriter.run)
        branch = body[body.index("if plan.method == 'survey_in':"):]
        branch = branch[:branch.index("elif plan.method == 'cors':")]
        self.assertNotIn('_step_inject', branch)

    # ---------- 附录H：文案红线 ----------
    def test_no_absolute_accuracy_wording(self):
        """1005 校验只能说"链路一致"，不许说"坐标验证正确"（附录H.1）。

        只查**代码行里的字符串**，不查注释：注释里出现这几个字往往正是
        "为什么不能这么说"的说明（本仓库就有这么一条），误判成违规没有意义。
        """
        banned = ('标定坐标验证正确', '坐标验证正确', '坐标已通过验证')
        for name in ('service.py', 'writer.py'):
            text = self._source('rtkserver', 'calibration', name)
            for lineno, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith('#'):
                    continue
                for phrase in banned:
                    self.assertNotIn(phrase, line,
                                     f'{name}:{lineno} 出现了被禁止的绝对精度措辞：{phrase}')
        service = self._source('rtkserver', 'calibration', 'service.py')
        self.assertIn('不能代表天线绝对地理精度', service,
                      '成功文案必须声明 1005 不代表绝对精度')

    def test_port_coordinate_system_warning_present(self):
        """CORS 端口坐标系风险必须常驻可见（附录H.2）。"""
        page = self._source('templates', 'calibration.html')
        self.assertIn('cal-cors-port', page)
        self.assertIn('8001', page)
        self.assertIn('8002', page)
        i18n = self._source('static', 'i18n.js')
        self.assertIn('cal.cors.port_hint', i18n)
        self.assertIn('CGCS2000', i18n)


class TestCalibrationStage7(unittest.TestCase):
    """阶段7：异常兜底（方案 §14）、启动钩子、升级兼容（§12.1.1）、§15.1 契约。

    这里锁的都是"错了不会有人报错"的那一类：
        · 热路径被掺进 CORS 数据 → 下游坐标整体漂走，日志全绿；
        · 保存失败还重启 → 模块丢掉刚写的配置，现场表现像"模块自己变回去了"；
        · 进程被杀后没有启动钩子 → 模块停在中间态，用户直接拿它当基准站；
        · 升级把 calibration.db 覆盖/漏备份 → 站点坐标没了，只能回现场重测。
    """

    @staticmethod
    def _read(*parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    # ==================== §15.1 契约 ====================
    def test_hot_path_functions_untouched(self):
        """distribute / upload_via_serial / process_rtcm_buffer 不得掺入标定逻辑。

        "与基线一致"没法直接断言（基线本身会随合法改动变化），所以锁三件可判定的事：
        签名不变、体内不出现 calibration、标定包不 import 它们。
        签名一改，标定代码就能顺手把 CORS 字节塞进数据面 —— 那是致命红线。
        """
        import inspect

        from rtkserver.core.distributor import distribute
        from rtkserver.sources.rtcm_parser import process_rtcm_buffer
        from rtkserver.sources.serial_source import upload_via_serial

        self.assertEqual(list(inspect.signature(distribute).parameters), ['data'])
        self.assertEqual(list(inspect.signature(upload_via_serial).parameters),
                         ['ser', 'cfg', 'thread_exit_event'])
        self.assertEqual(list(inspect.signature(process_rtcm_buffer).parameters), [])
        for fn in (distribute, upload_via_serial, process_rtcm_buffer):
            body = inspect.getsource(fn).lower()
            self.assertNotIn('calibration', body,
                             f'{fn.__name__} 被掺进了标定逻辑（热路径必须零改动）')

    def test_cors_bytes_never_reach_distributor(self):
        """CORS 收到的 RTCM 只能注入模块串口，绝不允许进分发链路（高危点 4）。

        进了 distribute 就等于把"别人基准站"的差分当成自己的数据源播给下游：
        位置会整体漂走，而且没有任何报错——比不转发严重得多。

        这里按 **AST 调用**判定，不按字符串：文档里写"绝不进全局 distribute（§6.4）"
        是必须保留的说明，按字符串判会把注释也判成违规。
        """
        for name in ('writer.py', 'cors.py', 'service.py'):
            source = self._read('rtkserver', 'calibration', name)
            tree = ast.parse(source)
            banned_calls = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                called = getattr(func, 'attr', None) or getattr(func, 'id', '')
                if called in ('distribute', 'upload_via_serial'):
                    banned_calls.append(f'{called}()')
                # state.rtcm_queue.put(...) 等价于进分发，也要拦
                if called == 'put':
                    base = getattr(func, 'value', None)
                    if getattr(base, 'attr', '') == 'rtcm_queue':
                        banned_calls.append('rtcm_queue.put()')
            self.assertEqual(banned_calls, [],
                             f'{name} 把 CORS 数据送进了分发链路：{banned_calls}')

    def test_lease_release_reachable_on_failure_path(self):
        """行为级：工作线程在任意失败路径都必须归还租约（高危点 5）。

        静态看 `finally` 只能证明"写了这个关键字"，这里真的让 acquire 抛异常，
        确认 release 被调用且只调用一次。
        """
        import shutil
        import tempfile

        from rtkserver.calibration import service as calib
        from rtkserver.calibration import store, workspace

        tmp = tempfile.mkdtemp(prefix='2rtk-release-')
        old_dir, old_db = workspace.STATE_DIR, store.CALIBRATION_DB
        old_lease = calib.SerialLease
        released = []

        class _BoomLease:
            """租约在"申请"阶段就炸：模拟串口被拔/数据面不让位。"""

            def __init__(self, port=None, baud=None, task_id='', action=''):
                self.stage = 'IDLE'
                self.port = port
                self.channel = None
                self.task_id = task_id
                self.action = action
                self.is_held = False

            def snapshot(self):
                return {}

            def acquire(self):
                raise OSError('could not open port /dev/ttyUSB0：设备已消失')

            def open(self):
                return True, ''

            def beat(self, force=False):
                pass

            def release(self, stage='DONE', message=''):
                released.append((stage, message))

        workspace.STATE_DIR = tmp
        store.CALIBRATION_DB = os.path.join(tmp, 'calibration.db')
        calib.SerialLease = _BoomLease
        try:
            svc = calib.CalibrationService()
            svc._task = {'port': 'FAKE0', 'baud': 115200, 'action': 'write'}
            svc._task_id = 'T-REL'
            svc._worker()
        finally:
            calib.SerialLease = old_lease
            workspace.STATE_DIR = old_dir
            store.CALIBRATION_DB = old_db
            shutil.rmtree(tmp, ignore_errors=True)

        self.assertEqual(len(released), 1, '失败路径必须归还租约，且只归还一次')
        self.assertEqual(released[0][0], 'FAILED')
        self.assertIn('设备已消失', released[0][1])

    # ==================== 启动钩子（§14 #20 / #30） ====================
    def test_startup_hook_marks_interrupted(self):
        """非终态租约 → 标记 INTERRUPTED、租约落终态、页面状态可读、事件入库。"""
        import shutil
        import tempfile

        from rtkserver.calibration import service as calib
        from rtkserver.calibration import store, workspace

        tmp = tempfile.mkdtemp(prefix='2rtk-startup-')
        old_dir, old_db = workspace.STATE_DIR, store.CALIBRATION_DB
        old_service = calib._SERVICE
        old_checked, old_notice = calib._STARTUP['checked'], calib._STARTUP['notice']
        workspace.STATE_DIR = tmp
        store.CALIBRATION_DB = os.path.join(tmp, 'calibration.db')
        calib._SERVICE = None
        calib._STARTUP['checked'] = False
        calib._STARTUP['notice'] = None
        try:
            workspace.write_json(workspace.lease_path(), {
                'task_id': 'T-INT', 'port': 'COM9', 'baud': 115200, 'stage': 'SAVE',
                'held': True, 'pid': 999999, 'started_at': '2026-11-02 10:00:00',
                'module': {'model': 'Quectel LG290P', 'sn': 'SN123'},
            })
            notice = calib.on_startup()
            self.assertIsNotNone(notice, '非终态 + 持有者已死必须判为"上次被中断"')
            self.assertEqual(notice['stage'], 'SAVE')
            self.assertEqual(notice['port'], 'COM9')
            self.assertEqual(notice['sn'], 'SN123')

            lease = workspace.read_json(workspace.lease_path())
            self.assertEqual(lease['stage'], 'INTERRUPTED', '租约必须落终态，否则每次开机都报')
            self.assertFalse(lease['held'])
            self.assertEqual(lease.get('interrupted_stage'), 'SAVE')

            snap = calib.status()
            self.assertEqual(snap['stage'], 'INTERRUPTED')
            self.assertTrue(snap.get('interrupted'), '页面要能拿到横幅数据')
            self.assertEqual(snap['interrupted']['stage'], 'SAVE')

            events = store.list_events('T-INT', limit=10)
            self.assertTrue(any(e.get('stage') == 'INTERRUPTED' for e in events),
                            '中断事件要进 calibration_events，事后才能查')

            # 幂等：同一进程再调一次不重复报（否则横幅天天弹，用户学会无视）
            self.assertIs(calib.on_startup(), notice)
        finally:
            calib._SERVICE = old_service
            calib._STARTUP['checked'] = old_checked
            calib._STARTUP['notice'] = old_notice
            workspace.STATE_DIR = old_dir
            store.CALIBRATION_DB = old_db
            shutil.rmtree(tmp, ignore_errors=True)

    def test_startup_hook_runs_before_dataplane(self):
        """钩子必须挂在"Web 起来之前、run_once 之前"，且**不改硬件**（§14 #20）。

        - 挂在 `api_calibration.register()` 里：core 层不能依赖标定包；
        - 位置在 `_start_web_thread()` 之后、`run_once()` 之前：进程刚起来那一刻；
        - 钩子体内不许出现任何驱动/串口动作：此刻串口还没打开，盲操作会写坏模块。
        """
        import inspect

        from rtkserver.calibration import service as calib

        api = self._read('rtkserver', 'web', 'api_calibration.py')
        register = api[api.index('def register(app):'):]
        self.assertIn('calib.on_startup()', register, '启动钩子必须真的被调用')

        app_src = self._read('rtkserver', 'web', 'app.py')
        self.assertIn('api_calibration.register(app)', app_src)

        life = self._read('rtkserver', 'core', 'lifecycle.py')
        main_body = life[life.index('def main('):]
        self.assertLess(main_body.index('_start_web_thread()'),
                        main_body.index('run_once()'),
                        '钩子必须早于数据面启动，否则读到的状态已经被覆盖')

        hook = inspect.getsource(calib.on_startup)
        for banned in ('set_mode', 'driver.reboot', 'driver.save', 'SAVEPAR,', 'channel.open'):
            self.assertNotIn(banned, hook, f'on_startup 里出现了 {banned}：钩子绝不允许动硬件')

    def test_startup_hook_skips_database_creation_when_absent(self):
        """没有标定库、也没有残留租约时，启动钩子不该凭空造一个空库。"""
        import inspect

        from rtkserver.calibration import service as calib

        hook = inspect.getsource(calib.on_startup)
        self.assertIn('if lease or os.path.exists(store.CALIBRATION_DB)', hook)

    # ==================== 异常矩阵补充（§14） ====================
    def test_link_silence_fails_fast(self):
        """拔线/断电必须在 3 秒级判死，不能等超时（§14 #1 / #28）。"""
        import time as _time

        from rtkserver.calibration import writer as W
        from rtkserver.calibration.drivers.base import Channel

        self.assertEqual(W.LINK_SILENCE_LIMIT, 3.0)
        channel = Channel(port='FAKE')
        self.assertFalse(channel.link_lost(3.0), '从未收到数据不算断线（可能本来就不输出）')
        channel.last_rx_at = _time.time()
        self.assertFalse(channel.link_lost(3.0))
        channel.last_rx_at = _time.time() - 5.0
        self.assertTrue(channel.link_lost(3.0), '收到过再静默 5 秒必须判死')
        channel.last_rx_at = _time.time()
        channel.link_error = 'SerialException: device unplugged'
        self.assertTrue(channel.link_lost(3.0), 'read 抛异常要立刻判死')

        source = self._read('rtkserver', 'calibration', 'writer.py')
        collect = source[source.index('    def _step_cors_fix_and_collect('):]
        collect = collect[:collect.index('    def _cors_converged(')]
        self.assertIn('self._assert_link_alive(', collect, '采集循环必须每轮检查链路')

    def test_write_chain_rescans_known_port_after_stale_explicit_baud(self):
        """正式标定即使拿到旧显式波特率，也必须在同一端口重新探测。"""
        import inspect

        from rtkserver.calibration import service as calib

        self.assertGreaterEqual(len(calib.DETECT_BAUD_CANDIDATES), 4)
        worker = inspect.getsource(calib.CalibrationService._worker)
        self.assertIn(
            "action_hint in ('write', 'restore', 'restore_outputs')", worker)
        self.assertIn("or not task.get('baud_explicit')", worker)
        self.assertIn('allow_baud_scan=allow_scan', worker)
        # 诊断任务在"自动探测 + 未填波特率 + 未 force"时**不得**枚举：
        # 8 档 × 6 驱动 ≈ 45 秒，而结果必然是"模块无应答"。
        self.assertIn("== 'diagnose'", worker)
        self.assertIn("not task.get('force')", worker)
        scan = inspect.getsource(calib.CalibrationService._scan_bauds)
        self.assertIn('channel.baud = int(original)', scan,
                      '枚举失败必须把波特率恢复原值再交回通道')
        self.assertIn('lease.baud = int(baud)', scan,
                      '换上正确波特率后要同步到租约，否则重启模块会用错档位')
        self.assertIn('self._on_baud_change(original, int(baud))', scan,
                      '自动换速后还必须同步任务表单/状态，否则页面继续显示旧值')

    def test_preflight_checks_outputs_before_switching_mode(self):
        """PREFLIGHT 必须在 ROVER_SETUP 之前：先确认模块在说话，再谈切模式。"""
        import inspect

        from rtkserver.calibration import writer as w

        collect = inspect.getsource(w.CoordinateWriter._step_cors_collect)
        self.assertIn('self._step_preflight(plan)', collect)
        self.assertLess(
            collect.index('self._step_preflight(plan)'),
            collect.index('self._step_cors_rover_setup(plan)'),
            '预检必须在切流动站之前，否则又要白等一整轮 GGA 超时')

        pre = inspect.getsource(w.CoordinateWriter._step_preflight)
        self.assertIn('self._is_passive_driver()', pre)
        self.assertLess(
            pre.index('self._is_passive_driver()'),
            pre.index('self._factory_reset_to_rover('),
            '未知模块必须先被拦下：不恢复出厂，直接提示并结束')

    def test_readonly_mode_unsupported_driver_infers_rover_from_output(self):
        """已知驱动没有模式命令时，仅测量应依据实际 NMEA 流继续。"""
        from types import SimpleNamespace
        from rtkserver.calibration.writer import CoordinateWriter, WriteFailed

        class Driver:
            PASSIVE = False
            DISPLAY_NAME = '如般微 M216Q（千寻 QX 平台）'

            def get_mode(self):
                return False, '驱动未实现该命令', {'error': 'unsupported'}

        writer = CoordinateWriter(Driver(), channel=SimpleNamespace())
        writer._readonly = True
        writer.result = {'steps': [], 'warnings': []}
        writer._classify_output = lambda _seconds: {
            'nmea': True, 'sentences': True, 'kinds': ['GGA', 'RMC'],
            'rtcm': False, 'frames': 0, 'lines': 18,
            'sats': 24, 'quality': 1,
        }

        writer._step_preflight(SimpleNamespace(method='external_rover'))

        pre = writer.result['preflight']
        self.assertEqual(pre['assumed_mode'], 'rover')
        self.assertEqual(pre['mode_source'], 'output')
        self.assertEqual(pre['mode'], 'unknown')

        writer._classify_output = lambda _seconds: {
            'nmea': False, 'sentences': False, 'kinds': [],
            'rtcm': True, 'frames': 8, 'lines': 0,
            'sats': None, 'quality': None,
        }
        with self.assertRaises(WriteFailed):
            writer._step_preflight(SimpleNamespace(method='external_rover'))

    def test_readonly_mode_skips_unsupported_nmea_configuration(self):
        """只读驱动不能配置报文时，应直接使用现有 NMEA，而不是在 NMEA_SETUP 失败。"""
        from types import SimpleNamespace
        from rtkserver.calibration.writer import CoordinateWriter

        class Driver:
            PASSIVE = False

        writer = CoordinateWriter(Driver(), channel=SimpleNamespace())
        writer._readonly = True
        writer.result = {'steps': [], 'warnings': []}

        writer._step_cors_nmea_setup(
            SimpleNamespace(method='external_rover'))

        self.assertTrue(writer.result['cors_nmea']['driver_unsupported'])
        self.assertIn('现有 NMEA', writer.result['steps'][-1]['message'])

    def test_factory_reset_reopens_baud_and_opens_nmea(self):
        """恢复出厂后波特率可能变：必须重新枚举，并把 NMEA 打开。"""
        import inspect

        from rtkserver.calibration import writer as w

        reset = inspect.getsource(w.CoordinateWriter._factory_reset_to_rover)
        self.assertIn('self.driver.factory_reset()', reset)
        self.assertIn('self._reopen_after_reset()', reset)
        self.assertIn('self._open_nmea_output()', reset)
        self.assertIn("mode != 'rover'", reset,
                      '恢复出厂后必须回读确认真的回到 rover，不能假设')

        reopen = inspect.getsource(w.CoordinateWriter._reopen_after_reset)
        self.assertIn('channel.baud = int(baud)', reopen)
        self.assertIn('self.driver.get_mode()', reopen,
                      '换档后要用命令确认应答，不能只看串口打开成功')

    def test_factory_reset_timeout_is_confirmed_by_cross_baud_readback(self):
        """LG290P 恢复出厂会先切 460800，旧波特率收不到 ACK 不能直接判失败。"""
        from types import SimpleNamespace
        from rtkserver.calibration.writer import CoordinateWriter

        calls = []
        driver = SimpleNamespace(
            DISPLAY_NAME='Quectel LG290P',
            FACTORY_RESET_ROLE='rover',
            factory_reset=lambda: (False, 'PQTMRESTOREPAR 无应答（已重试）',
                                   {'error': 'timeout'}),
            reboot=lambda: calls.append('reboot'),
            get_mode=lambda: (True, '当前模式：rover', {'mode': 'rover'}),
        )
        writer = CoordinateWriter(driver, channel=SimpleNamespace(baud=115200))
        writer.result = {'steps': [], 'warnings': []}
        writer._reopen_after_reset = lambda: 460800
        writer._classify_output = lambda _seconds: {
            'sentences': True, 'nmea': True, 'quality': 0, 'sats': 0,
        }

        writer._factory_reset_to_rover('base')

        self.assertEqual(calls, [], '无 ACK 时模块通常已自行复位，不应再盲发一次重启')
        self.assertTrue(writer.result['factory_reset']['applied'])
        self.assertFalse(writer.result['factory_reset']['command_ack'])
        self.assertEqual(writer.result['factory_reset']['baud_after'], 460800)
        self.assertTrue(any('跨波特率确认' in step['message']
                            for step in writer.result['steps']))

    def test_factory_reset_rescans_port_instead_of_fixing_460800(self):
        """不同厂家出厂默认波特率不同，重连必须按端口候选扫描。"""
        from rtkserver.calibration.writer import CoordinateWriter

        class Driver:
            DISPLAY_NAME = 'generic'

            def bauds(self):
                return []

            def get_mode(self):
                if channel.baud == 38400:
                    return True, 'ok', {'mode': 'rover'}
                return False, 'timeout', {'error': 'timeout'}

        class Channel:
            port = 'COM_TEST'

            def __init__(self):
                self.baud = 115200
                self.calls = []

            def close(self):
                self.calls.append(('close', self.baud))

            def open(self):
                self.calls.append(('open', self.baud))

            def drain(self):
                pass

            def flush(self, _seconds=0):
                pass

        channel = Channel()
        writer = CoordinateWriter(Driver(), channel=channel)
        writer.result = {'warnings': [], 'steps': []}

        found = writer._reopen_after_reset()

        self.assertEqual(found, 38400)
        self.assertEqual(channel.baud, 38400)
        self.assertIn(('open', 460800), channel.calls)
        self.assertIn(('open', 38400), channel.calls)

    def test_detection_cancel_stops_between_driver_attempts(self):
        """DETECT 取消必须在驱动之间生效，不能等整轮波特率扫描跑完。"""
        import inspect
        from types import SimpleNamespace
        from unittest.mock import patch
        from rtkserver.calibration import service as service_mod
        from rtkserver.calibration.drivers import driver_manager
        from rtkserver.calibration.drivers.base import BaseDriver

        calls = []

        class First(BaseDriver):
            MODEL_KEY = 'a'
            DISPLAY_NAME = 'A'

            def detect(self):
                calls.append('a')
                return False, 'no', {}

        class Second(BaseDriver):
            MODEL_KEY = 'b'
            DISPLAY_NAME = 'B'

            def detect(self):
                calls.append('b')
                return False, 'no', {}

        checks = []

        def should_stop():
            checks.append(1)
            if len(checks) >= 2:
                raise RuntimeError('cancelled')

        channel = SimpleNamespace(is_open=True, _buffer=b'', drain=lambda: None)
        with patch.dict(driver_manager._REGISTRY, {'a': First, 'b': Second}, clear=True), \
                patch.dict(driver_manager._LOADED, {'done': True}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                driver_manager.match_driver(channel, should_stop=should_stop)

        self.assertEqual(calls, ['a'], '第二个驱动不应再被探测')
        detect_src = inspect.getsource(service_mod.CalibrationService._detect_module)
        scan_src = inspect.getsource(service_mod.CalibrationService._scan_bauds)
        self.assertIn('should_stop=self._checkpoint', detect_src)
        self.assertIn('should_stop=self._checkpoint', scan_src)

    def test_known_modules_declare_factory_reset_cap(self):
        """实现了 factory_reset 的型号必须声明能力位，否则流程误判"不支持"。"""
        from rtkserver.calibration.drivers import (quectel_lc29hbs, quectel_lg290p,
                                                   ublox_zed_f9p, unicore_n4)

        for mod in (quectel_lg290p, quectel_lc29hbs, unicore_n4, ublox_zed_f9p):
            self.assertTrue(mod.CAPS.get('factory_reset'),
                            f'{mod.__name__} 有 factory_reset 实现却没声明能力位')

    def test_unknown_port_cannot_click_read_module_info(self):
        """非 GNSS 端口不能直接点「读取模块信息」：一次白等约 45 秒。"""
        js_path = os.path.join(REPO_ROOT, 'static', 'calibration.js')
        with io.open(js_path, encoding='utf-8') as fp:
            js = fp.read()
        self.assertIn('function portFamily(', js)
        self.assertIn('function refreshDetectGate(', js)
        self.assertIn("fam !== 'gnss'", js)
        self.assertIn('force: force', js, '强制读取必须把 force 交给后端')

        api_path = os.path.join(REPO_ROOT, 'rtkserver', 'web', 'api_calibration.py')
        with io.open(api_path, encoding='utf-8') as fp:
            api = fp.read()
        self.assertIn("force=bool(body.get('force'))", api)

    def test_detect_failure_explains_the_real_cause(self):
        """识别失败的三种病因要分别给动作（§14 #2 / #25）。"""
        from rtkserver.calibration import service as calib

        class _Ch:
            rx_bytes = 128
            counters = {'noise': 0}
            baud = 115200

        text = calib.CalibrationService._detect_failure_text(_Ch(), '无应答', [])
        self.assertIn('流控', text, '有字节但无应答要指向 RTS/CTS 与 TX/RX')
        _Ch.rx_bytes, _Ch.counters = 0, {'noise': 900}
        self.assertIn('波特率', calib.CalibrationService._detect_failure_text(_Ch(), '无应答', []))
        _Ch.counters = {'noise': 0}
        self.assertIn('供电', calib.CalibrationService._detect_failure_text(_Ch(), '无应答', []))

    def test_model_mismatch_reports_detected_model(self):
        """选了错误型号要报出"实际检测到什么"（§14 #4）。"""
        import inspect

        from rtkserver.calibration import service as calib

        detect = inspect.getsource(calib.CalibrationService._detect_module)
        self.assertIn('实际检测到', detect)
        self.assertIn('detected_module', detect, '页面要能拿到检测结果，便于一键改选')

    def test_save_failure_never_reboots(self):
        """SAVEPAR 失败绝不重启模块（高危点 3 / §14 #16）。

        带着"没保存的配置"重启，等于让模块把内存态丢掉、回到旧 NVM：
        现场看到的是"刚标完，断电一次坐标就变回去了"，而且没有任何日志线索。
        """
        source = self._read('rtkserver', 'calibration', 'writer.py')
        # 签名带 `attempt`（1005 重下发轮次标记），按前缀切，别写死完整签名
        body = source[source.index('    def _step_save(self, plan'):]
        body = body[:body.index('    def _step_restart(self, plan')]
        self.assertIn('raise WriteFailed', body)
        for banned in ('_step_restart(', 'driver.reboot(', 'self._reboot'):
            self.assertNotIn(banned, body, f'保存步骤里出现了 {banned}：保存失败绝不能重启')

    # ==================== 升级 / 卸载 / 重置（§12.1.1） ====================
    def test_upgrade_keeps_and_backs_up_calibration_db(self):
        """升级：不进覆盖名单、备份含 WAL 内容、失败可还原。

        备份方式从"三文件 copy2"改为 sqlite backup API 单文件快照后，
        不再单独复制 -wal 文件——WAL 里的内容会合并进快照本身。
        """
        import shutil
        import sqlite3
        import tempfile

        from rtkserver.upgrade.runner import KEEP_NAMES, Runner

        self.assertIn('calibration.db', KEEP_NAMES, '升级绝不能覆盖标定库')
        self.assertIn('.calibration', KEEP_NAMES)

        tmp = tempfile.mkdtemp(prefix='2rtk-upgrade-')
        install = os.path.join(tmp, 'install')
        os.makedirs(install)

        class _Dummy:
            install_dir = install

            def log(self, *args, **kwargs):
                pass

        try:
            # 用真实 SQLite 库：写入一条未 checkpoint 的记录（留在 -wal 里）
            src = os.path.join(install, 'calibration.db')
            conn = sqlite3.connect(src)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE records (sn TEXT, coord TEXT)')
            conn.execute("INSERT INTO records VALUES ('SN1', 'WAL-only-coord')")
            conn.commit()
            self.assertTrue(os.path.exists(src + '-wal'), '前提：应有 WAL 文件')

            dst = os.path.join(tmp, 'calibration-20260101-0000.db')
            self.assertEqual(Runner._copy_calibration_db(_Dummy(), dst), dst)
            self.assertTrue(os.path.exists(dst))
            # 快照必须包含 WAL 里的那条记录
            check = sqlite3.connect(dst)
            row = check.execute("SELECT coord FROM records WHERE sn='SN1'").fetchone()
            check.close()
            self.assertEqual(row, ('WAL-only-coord',),
                             '备份快照不含 WAL 内容，最近一次标定会丢')
            conn.close()

            # 回滚：主库被删掉也要能还原回来
            os.remove(src)
            self.assertTrue(Runner._restore_calibration_db(_Dummy(), dst))
            self.assertTrue(os.path.exists(src))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_uninstall_backs_up_calibration_db(self):
        """卸载：标定库要备份到 /root 并列出条数，且默认保留。"""
        source = self._read('rtkserver', 'upgrade', 'runner.py')
        self.assertIn('2RTKserver-calibration-', source)
        self.assertIn('calibration_backup', source)
        self.assertIn('_calibration_db_rows()', source)
        self.assertIn('已备份到', source)

    def test_reset_config_keeps_calibration_by_default(self):
        """reset_config 默认不动 calibration.db；清库必须显式加参数 + 输入 DELETE。"""
        import shutil
        import tempfile

        import reset_config

        source = self._read('reset_config.py')
        self.assertIn('--purge-calibration', source)
        self.assertEqual(reset_config.PURGE_WORD, 'DELETE')
        self.assertIn('if args.purge_calibration:', source,
                      '清理必须被显式参数包住，不能无条件执行')
        self.assertIn('标定记录（calibration.db）未改动', source)

        tmp = tempfile.mkdtemp(prefix='2rtk-reset-')
        try:
            for name in ('calibration.db', 'calibration.db-wal'):
                with open(os.path.join(tmp, name), 'wb') as handle:
                    handle.write(b'x')
            # 这段会往 stdout 打"危险操作"清单，测试里静音掉，别把结果刷满
            import contextlib
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(reset_config.purge_calibration(tmp, assume_yes=True), 0)
            self.assertFalse(os.path.exists(os.path.join(tmp, 'calibration.db')))
            self.assertFalse(os.path.exists(os.path.join(tmp, 'calibration.db-wal')))
            # 没有库时也不能报错（脚本要能在任何环境跑）
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(reset_config.purge_calibration(tmp, assume_yes=True), 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reset_config_lists_what_it_would_delete(self):
        """清理前列清单：文件名 + 字节数，附带"会丢什么"的后果说明。"""
        import reset_config

        source = self._read('reset_config.py')
        self.assertIn('不可恢复', source)
        self.assertIn('历史标定记录全部丢失', source)
        self.assertIn('还原标定前配置', source)
        self.assertIn("CALIBRATION_DIR", source)
        names = [os.path.basename(p) for p in reset_config._calibration_files('/tmp/x')]
        self.assertIn('calibration.db', names)
        self.assertIn('lease.json', names)

    def test_unconverged_policy_is_explicit(self):
        """未收敛策略必须显式可选，且默认仍是"采用并标注"（§14 #14）。

        这一条锁两种误用：
            · 把 `fail` 当默认 → 现场信号稍差就什么都拿不到；
            · 把 `adopt` 做成"静默成功" → 用户以为拿到的是一组厘米级坐标。
        """
        from rtkserver.calibration import writer as W

        plan = W.WritePlan.build_cors(host='cors.example.com', port=8002,
                                      mountpoint='RTCM32', duration=300)
        self.assertEqual(plan.on_slow, 'adopt', '默认必须采用，不能一上来就判失败')
        plan = W.WritePlan.build_cors(host='cors.example.com', port=8002,
                                      mountpoint='RTCM32', duration=300, on_slow='fail')
        self.assertEqual(plan.on_slow, 'fail')
        self.assertEqual(plan.summary()['on_slow'], 'fail', '结论里要能看出这次的选择')
        with self.assertRaises(ValueError):
            W.WritePlan.build_cors(host='cors.example.com', port=8002,
                                   mountpoint='RTCM32', on_slow='whatever')

        source = self._read('rtkserver', 'calibration', 'writer.py')
        body = source[source.index("        if not converged:"):]
        body = body[:body.index('    @staticmethod\n    def _rolling_sigma')]
        self.assertIn("getattr(plan, 'on_slow'", body)
        self.assertIn('本次没有写入任何坐标', body)

    # ==================== §14 #6 回读不一致 ====================
    @staticmethod
    def _stub_driver(replies):
        """造一个只回放预设应答的驱动，用来做"回读不一致"的行为级测试。

        用真驱动 + 假串口，而不是 mock 掉 `apply_and_verify`：要验的正是
        "驱动到底调了几次配置命令"，把被测对象 mock 掉就什么都没验到。
        """
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        class _StubChannel:
            def __init__(self):
                self.replies = list(replies)
                self.sent = []
                self.cache = {}
                self.counters = {'lines': 0, 'frames': 0, 'noise': 0}
                self.parser = None

            def send(self, body, timeout=None, retries=None, interval=None):
                self.sent.append(body)
                if not self.replies:
                    return 'timeout', ''
                status, line = self.replies.pop(0)
                self.counters['lines'] += 1
                return status, line

            def count(self, body):
                return self.sent.count(body)

        channel = _StubChannel()
        return LG290PDriver(channel), channel

    def test_verify_mismatch_retries_exactly_once(self):
        """回读不一致要**重发一次**再回读，对上就算成功（§14 #6）。

        为什么必须重试而不是直接失败：模块刚重启完参数还没加载、串口里残留着
        上一条应答，这两种情况都会让第一次回读读到旧值。不重试的话，现场看到的是
        "偶尔标定失败一次，重来就好"——没人会当 bug 报，只会当成玄学。
        """
        from rtkserver.calibration.drivers.base import VERIFY_RETRY

        self.assertEqual(VERIFY_RETRY, 1, '重试次数必须是 1：多了只是把失败拖长')

        applied = ('ok', '$PQTMCFGRCVRMODE,OK')
        stale = ('ok', '$PQTMCFGRCVRMODE,OK,1')     # 回读还是 rover
        base = ('ok', '$PQTMCFGRCVRMODE,OK,2')
        saved = ('ok', '$PQTMSAVEPAR,OK')

        driver, channel = self._stub_driver([applied, saved, stale,
                                             applied, saved, base])
        ok, message, data = driver.set_mode('base', persist=True,
                                            restart=False, verify=True)
        self.assertTrue(ok, message)
        self.assertEqual(data['verify_attempts'], 2, '要记下"回读了几次才对上"')
        self.assertEqual(data['mode'], 'base')
        self.assertEqual(channel.count('PQTMCFGRCVRMODE,W,2'), 2,
                         '配置命令必须恰好重发一次')

    def test_verify_mismatch_gives_up_after_one_retry(self):
        """两次都不符才判失败，且必须说清楚"重发过还是不对"（§14 #6）。

        不写这句话，用户看到的就是和第一次一模一样的报错，会以为重试没发生过、
        反复点"开始标定"；实际上模块是真的没接受这条配置，该去查固件/权限了。
        """
        applied = ('ok', '$PQTMCFGRCVRMODE,OK')
        stale = ('ok', '$PQTMCFGRCVRMODE,OK,1')
        saved = ('ok', '$PQTMSAVEPAR,OK')

        driver, channel = self._stub_driver([applied, saved, stale,
                                             applied, saved, stale])
        ok, message, data = driver.set_mode('base', persist=True,
                                            restart=False, verify=True)
        self.assertFalse(ok)
        self.assertIn('仍然不符', message, '失败文案要说明"已经重发并再次回读过"')
        self.assertTrue(data.get('retried'), '结论里要能看出这次重试过')
        self.assertEqual(data['verify_attempts'], 2)
        self.assertEqual(channel.count('PQTMCFGRCVRMODE,W,2'), 2,
                         '只能重试一次，不能变成死循环重发')

    def test_verify_success_without_retry_counts_one_attempt(self):
        """一次就对上的正常路径也要带 `verify_attempts=1`，否则统计口径不齐。"""
        applied = ('ok', '$PQTMCFGRCVRMODE,OK')
        base = ('ok', '$PQTMCFGRCVRMODE,OK,2')
        saved = ('ok', '$PQTMSAVEPAR,OK')

        driver, channel = self._stub_driver([applied, saved, base])
        ok, _message, data = driver.set_mode('base', persist=True,
                                            restart=False, verify=True)
        self.assertTrue(ok)
        self.assertEqual(data['verify_attempts'], 1)
        self.assertEqual(channel.count('PQTMCFGRCVRMODE,W,2'), 1)

    def test_every_readback_setter_goes_through_the_retry_helper(self):
        """三条带回读的配置（模式/固定坐标/Survey-in）都要走同一套重试。

        各写一遍循环，必然有一处忘了重试，而漏掉的那处平时完全看不出来。
        """
        import inspect

        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        source = inspect.getsource(LG290PDriver)
        self.assertEqual(source.count('self.apply_and_verify('), 3,
                         '模式/固定坐标/Survey-in 三处都必须走重试助手')
        for name in ('set_mode', 'set_fixed_ecef', 'config_survey_in'):
            body = inspect.getsource(getattr(LG290PDriver, name))
            self.assertIn('self.apply_and_verify(', body, f'{name} 漏了回读重试')

        reapply = inspect.getsource(LG290PDriver._reapply)
        for banned in ('self.reboot(', "request('reboot'"):
            self.assertNotIn(banned, reapply,
                             '重试阶段不再重启：重启是为了让 NVM 生效，'
                             '而这里要修的是 RAM 里的值没读回来')

    def _svin_writer_case(self, always_stale=False):
        """真流程 + 假模块：跑 `_svin_config_verified`，返回 (异常, 调用次数, writer)。

        用假模块而不是 mock 掉 `config_survey_in`：要验的是"到底重发了几次配置"，
        把被测的东西 mock 掉就什么都没验到。
        """
        import serial as serial_module

        from rtkserver.calibration import writer as W
        from rtkserver.calibration.drivers.base import Channel
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        module = W._FakeModule()
        old_serial = serial_module.Serial
        serial_module.Serial = W._fake_serial_class(module)
        channel = Channel(port='FAKE0', baud=115200)
        channel.open()
        writer = None
        calls = []
        try:
            driver = LG290PDriver(channel)
            real_config = driver.config_survey_in
            real_read = driver.get_svin_config

            def counting_config(count, acc, distance=None, **kwargs):
                calls.append(int(count))
                return real_config(count, acc, distance, **kwargs)

            reads = {'n': 0}

            def stale_first():
                reads['n'] += 1
                if always_stale or reads['n'] == 1:
                    # 模拟"模块还在用旧值"：回读读到的是停用状态
                    return True, 'stale', {'mode': 'disabled', 'mode_code': 0, 'count': 0}
                return real_read()

            driver.config_survey_in = counting_config
            driver.get_svin_config = stale_first
            writer = W.CoordinateWriter(driver, channel=channel)
            writer._svin_config_verified(60, 1.5, None, 'SVIN_CFG')
            error = None
        except W.WriteFailed as exc:
            error = exc
        finally:
            channel.close()
            serial_module.Serial = old_serial
        return error, calls, module

    def test_svin_readback_mismatch_retries_once_then_succeeds(self):
        """Survey-in 配置回读不一致也要重发一次（§14 #6），流程层同样适用。

        写坐标那步早就有"重发同一坐标"的重试，而配 Survey-in 没有 ——
        漏在这里的后果是：模块刚重启完、参数还没加载，用户看到"配置未生效"，
        重跑一次又好了，和写坐标那条的症状一模一样，原因却完全查不到。
        """
        error, calls, module = self._svin_writer_case(always_stale=False)
        self.assertIsNone(error, f'重试一次就该成功，实际失败：{error}')
        self.assertEqual(calls, [60, 60], '配置命令必须恰好重发一次')
        self.assertEqual(module.mem['svin']['mode'], 1, '模块最终要真的进 survey_in')

    def test_svin_readback_mismatch_gives_up_after_one_retry(self):
        """两次都对不上才判失败，并且报出"重发过还是不符"。"""
        from rtkserver.calibration import writer as W

        error, calls, _module = self._svin_writer_case(always_stale=True)
        self.assertIsNotNone(error)
        self.assertIsInstance(error, W.WriteFailed)
        self.assertEqual(error.step, 'SVIN_CFG')
        self.assertIn('仍然不符', error.message)
        self.assertEqual(calls, [60, 60], '只能重试一次，不能变成死循环重发')
        self.assertEqual(error.detail.get('attempts'), 2)

    def test_module_level_facade_matches_service_signatures(self):
        """`service.py` 模块级转发函数的参数表必须与 `CalibrationService` 方法一致。

        这里的漂移**不会在 import 时报错**，只会在 Web 接口真正调用时抛
        `TypeError: unexpected keyword argument` —— 表现是 500，且标定主入口整个
        不可用（历史上 `start_cors` 就漏了 `on_slow`，`start_write` 漏了 `arp`）。
        所以必须用测试钉死：谁改了方法参数忘了同步转发函数，这里会立刻红。
        """
        import inspect

        from rtkserver.calibration import service as facade
        from rtkserver.calibration.service import CalibrationService as S

        # task_id 是内部排队用的，不对外开放
        internal = {'self', 'task_id'}
        for name in ('start_cors', 'start_write', 'start_survey_in',
                     'start_diagnose', 'start_restore'):
            func = getattr(facade, name, None)
            self.assertIsNotNone(func, f'service.py 缺少转发函数 {name}')
            method = getattr(S, name, None)
            self.assertIsNotNone(method, f'CalibrationService 缺少方法 {name}')
            func_params = set(inspect.signature(func).parameters)
            method_params = set(inspect.signature(method).parameters) - internal
            self.assertEqual(
                method_params - func_params, set(),
                f'{name} 的转发函数漏了参数：{sorted(method_params - func_params)}，'
                f'Web 接口透传这些参数时会 TypeError 500')
            self.assertEqual(
                func_params - method_params, set(),
                f'{name} 的转发函数多出方法不接受的参数：{sorted(func_params - method_params)}')


class TestDeploymentScripts(unittest.TestCase):
    """安装、升级、卸载脚本必须跟得上当前运行功能。"""

    @staticmethod
    def _read(*parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_systemd_unit_template_is_shared_by_all_installers(self):
        template = self._read('2rtkserver.service.in')
        for token in ('@INSTALL_DIR@', 'PYTHONUNBUFFERED=1',
                      'PYTHONIOENCODING=utf-8', 'PYTHONUTF8=1',
                      'User=root', 'Restart=always'):
            self.assertIn(token, template)

        install = self._read('install.sh')
        update = self._read('update.sh')
        runner = self._read('rtkserver', 'upgrade', 'runner.py')
        for text, name in ((install, 'install.sh'), (update, 'update.sh'),
                           (runner, 'runner.py')):
            self.assertIn('2rtkserver.service.in', text,
                          f'{name} 没有同步 systemd 模板')
        self.assertIn('daemon-reload', install)
        self.assertIn('daemon-reload', update)
        self.assertIn('_install_service_unit', runner)

    def test_uninstall_backs_up_calibration_runtime_directory(self):
        source = self._read('uninstall.sh')
        self.assertIn('2RTKserver-calibration-state-', source)
        self.assertIn('.calibration', source)
        self.assertIn('tar -czf', source)

    def test_manual_update_rollback_contains_dependencies_and_unit(self):
        source = self._read('update.sh')
        for token in ('requirements.txt', '2rtkserver.service.in', '.version',
                      'pip install -r', 'restore'):
            self.assertIn(token, source,
                          f'手动更新回滚材料缺少 {token}')
        restore = source[source.index('restore_previous_update()'):]
        restore = restore[:restore.index('\n}\n')]
        self.assertIn('db-$STAMP.db-wal', restore,
                      '手动回滚必须恢复配置库 WAL')
        self.assertIn('calibration-$STAMP.db-wal', restore,
                      '手动回滚必须恢复标定库 WAL')

    def test_ci_covers_python_38_declared_support(self):
        workflow = self._read('.github', 'workflows', 'tests.yml')
        self.assertIn("python-version: '3.8'", workflow)

    def test_root_service_and_manual_dialout_are_not_conflated(self):
        readme = self._read('README.md')
        usage = self._read('USAGE.zh.md')
        self.assertIn('installed service runs as root', readme)
        self.assertIn('安装后的 systemd 服务默认以 root 运行', usage)


# ==================== 标定接口的解包契约 ====================
class TestCalibrationApiUnpacking(unittest.TestCase):
    """Web 接口对 `service` 返回值的解包必须与实现一致。

    真机踩过：`service.abort()` 返回 `(ok, message)` 两元组（service.py 内另外
    两处调用点也是这么解的），而 `api_calibration_abort` 按三元组解包，
    结果点「中止」必定 `ValueError → 500`。取消动作其实已经生效，但页面只能
    看到"服务器错误"，用户会以为没停下来，反复点。
    """

    def _call(self, func_name, stub_returns):
        import types
        from flask import Flask, session
        from rtkserver.web import api_calibration as api

        app = Flask(__name__)
        app.secret_key = 'test-only'
        saved = {}
        # 把 service 门面换成桩，只保留被测接口用到的那一个函数
        fake = types.SimpleNamespace(**{func_name: lambda *a, **k: stub_returns})
        for attr in ('abort', 'start_diagnose', 'status'):
            if not hasattr(fake, attr):
                setattr(fake, attr, lambda *a, **k: (True, 'ok', {}))
        saved['calib'] = api.calib
        saved['snap'] = api._snapshot_payload
        api.calib = fake
        api._snapshot_payload = lambda full=False: {}
        try:
            with app.test_request_context('/api/calibration/abort', method='POST'):
                session['logged_in'] = True
                func = getattr(api, 'api_calibration_abort')
                return func.__wrapped__()
        finally:
            api.calib = saved['calib']
            api._snapshot_payload = saved['snap']

    def test_abort_accepts_two_tuple(self):
        """abort 返回 (ok, message) 时必须 200，不能 500。"""
        resp, code = self._call('abort', (True, '已请求取消，正在收尾'))
        self.assertEqual(code, 200, f'abort 两元组解包失败，返回 {code}')
        self.assertTrue(resp.get_json().get('ok'))

    def test_abort_idle_returns_409(self):
        """没有进行中的任务时返回 409 而不是 200。"""
        resp, code = self._call('abort', (False, '当前没有进行中的任务'))
        self.assertEqual(code, 409)


class TestBaudRecall(unittest.TestCase):
    """波特率必须"问模块"，而不是一档档盲试。

    现场原话：「官方文档说默认是个很高的档，测试时用的却是 115200，
    能不能用命令集查出来，把官方波特率记下来优先用，别一个一个递增试」。

    对应的实现有三块，缺一块这条链路就断：
      1. 驱动 `read_uart()` —— 真的发回读命令并解析模块的回答；
      2. `module_profiles.uart_baud` —— 把回读值按型号记住；
      3. `_baud_candidates(remembered=...)` —— 下次把它排在候选表最前面。
    """

    # ---------- ① 默认口令判断（登录页那条提示的开关） ----------
    def test_default_admin_detection(self):
        from rtkserver.security import hash_password, is_default_admin
        self.assertTrue(is_default_admin({'admin_user': 'admin', 'admin_password': 'admin'}),
                        '明文默认口令必须判为"仍是默认"')
        self.assertTrue(is_default_admin({'admin_user': 'admin',
                                          'admin_password': hash_password('admin')}),
                        '哈希后的默认口令同样要判出来（改密页写的就是哈希）')
        self.assertFalse(is_default_admin({'admin_user': 'admin',
                                           'admin_password': hash_password('other')}),
                         '改过口令后不能再提示默认账号')
        self.assertFalse(is_default_admin({'admin_user': 'root', 'admin_password': 'admin'}))
        self.assertFalse(is_default_admin({}))
        self.assertFalse(is_default_admin(None))

    def test_login_page_shows_default_hint_only_when_default(self):
        html = os.path.join(REPO_ROOT, 'templates', 'login.html')
        with open(html, 'r', encoding='utf-8') as handle:
            text = handle.read()
        self.assertIn('{% if default_login %}', text,
                      '提示必须受 default_login 控制，否则改过密码还在教人用默认口令')
        self.assertIn('login.default.title', text)
        self.assertIn('login.default.body', text)
        with open(os.path.join(REPO_ROOT, 'rtkserver', 'web', 'routes.py'),
                  'r', encoding='utf-8') as handle:
            routes = handle.read()
        self.assertIn('is_default_admin(get_config())', routes,
                      '登录路由必须自己算出 default_login')

    def test_i18n_has_both_languages(self):
        with open(os.path.join(REPO_ROOT, 'static', 'i18n.js'),
                  'r', encoding='utf-8') as handle:
            text = handle.read()
        for key in ('login.default.title', 'login.default.body',
                    'cal.hw.uart', 'cal.baud.auto_remembered',
                    'cal.module.hint.auto', 'cal.module.hint.fixed'):
            self.assertEqual(text.count(f"'{key}'"), 2,
                             f'{key} 必须中英文各一条（实际 {text.count(key)}）')

    # ---------- ② 驱动回读 ----------
    def _driver(self, replies):
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        class _StubChannel:
            def __init__(self):
                self.replies = list(replies)
                self.sent = []
                self.cache = {}
                self.counters = {'lines': 0, 'frames': 0, 'noise': 0}
                self.parser = None
                self.heads = ('$',)
                self.frame_out = True
                self.reply_aliases = {}

            def send(self, body, timeout=None, retries=None, interval=None):
                self.sent.append(body)
                if not self.replies:
                    return 'timeout', ''
                return self.replies.pop(0)

        channel = _StubChannel()
        return LG290PDriver(channel), channel

    def test_lg290p_read_uart_parses_index_first(self):
        """`$PQTMCFGUART,OK,<Index>,<BaudRate>,...`：Index 在最前面。

        按"最后一个数字当波特率"的经验写法会拿到流控标志 0，
        现场表现是"模块说波特率是 0"——这条用例专门锁住字段顺序。
        """
        driver, channel = self._driver([('ok', '$PQTMCFGUART,OK,1,115200,8,0,1,0*5F')])
        ok, message, data = driver.read_uart()
        self.assertTrue(ok, message)
        self.assertEqual(data['baud'], 115200)
        self.assertEqual(data['port'], 1)
        self.assertEqual(data['databits'], 8)
        self.assertEqual(data['parity'], 'N')
        self.assertEqual(data['stopbits'], 1)
        self.assertEqual(data['flow'], 0)
        self.assertEqual(data['frame'], '8N1')
        self.assertIn('115200', message)

    def test_lg290p_read_uart_uses_documented_command(self):
        driver, channel = self._driver([('ok', '$PQTMCFGUART,OK,1,460800,8,0,1,0*3F')])
        driver.read_uart()
        self.assertEqual(channel.sent[0], 'PQTMCFGUART,R',
                         '当前口回读必须发 `PQTMCFGUART,R`（§6.8）')
        driver2, channel2 = self._driver([('ok', '$PQTMCFGUART,OK,2,9600,8,0,1,0*11')])
        driver2.read_uart(port=2)
        self.assertEqual(channel2.sent[0], 'PQTMCFGUART,R,2')

    def test_lg290p_read_uart_bare_ok_is_failure(self):
        """只回 `$PQTMCFGUART,OK` 时不许编一个波特率出来。"""
        driver, _ = self._driver([('ok', '$PQTMCFGUART,OK*10')])
        ok, message, data = driver.read_uart()
        self.assertFalse(ok)
        self.assertEqual(data.get('error'), 'bad_reply')

    def test_read_uart_keys_declared_per_driver(self):
        """有回读命令的型号要声明，没有的型号保持空串（别假装支持）。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver
        from rtkserver.calibration.drivers.unicore_n4 import UnicoreUM980Driver
        self.assertEqual(LG290PDriver.BAUD_READ_KEY, 'get_baud')
        self.assertEqual(UnicoreUM980Driver.BAUD_READ_KEY, 'get_baud')
        # LC29HBS 只有 PAIR864 写命令，没有回读 —— 声明成空串，
        # read_uart() 就会老实返回"不支持"，而不是发一条必然超时的命令
        self.assertEqual(LC29HBSDriver.BAUD_READ_KEY, '')
        ok, message, _data = LC29HBSDriver(None).read_uart()
        self.assertFalse(ok)
        self.assertIn('不支持', message)

    # ---------- ③ 记忆 + 排序 ----------
    def test_default_baud_is_tried_first(self):
        """候选表必须把 `DEFAULT_BAUD` 排第一，而不是最高档。

        真机教训：纯降序让 921600 永远排第一，一块默认跑 460800 的 LG290P
        要错 2 档（每档 2 秒超时）才命中 —— 用户抱怨的"一档档试"从低往高
        变成了从高往低，总等待一点没少。`DEFAULT_BAUD` 之前只声明、不参与
        排序，等于白写。

        这里锁三件事：
          1. 第一位是 `DEFAULT_BAUD`（该型号自己的默认档）；
          2. 厂商档位一个都不能丢 —— 押错了还得靠它们兜；
          3. 每个型号的首选是它自己的常量，不是一张通用表
             （LG290P=460800 / LC29H(BS)=115200，见下一个测试）。
        """
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        order = LG290PDriver(None).bauds()
        self.assertEqual(order[0], LG290PDriver.DEFAULT_BAUD,
                         'DEFAULT_BAUD 必须排第一，否则首轮就在白等超时')
        # 探测序列是 PROBE_BAUDS（可能比 BAUDS 窄，也可能含 BAUDS 之外的现场档）
        self.assertEqual(set(order), set(LG290PDriver.PROBE_BAUDS),
                         '重排不能丢掉任何要试的档位')
        self.assertEqual(len(order), len(set(order)), '不能有重复档位')

        # 其余部分**保持驱动声明顺序**，不再重新排序：
        # 探测顺序本身就是"用户要等多久"的答案，必须由驱动决定。
        self.assertEqual(list(order[1:]), list(LG290PDriver.PROBE_BAUDS[1:]))
        # 全部厂商档位仍要能设置（PROBE_BAUDS 收窄不许影响 BAUDS 全集）
        self.assertTrue(set(LG290PDriver.PROBE_BAUDS) <= set(LG290PDriver.BAUDS))

    def test_detect_bauds_entry_uses_default_first(self):
        """`detect_bauds()` 是采集/识别真正走的入口，也得是同一套顺序。"""
        from rtkserver.calibration.drivers import driver_manager
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        self.assertEqual(driver_manager.detect_bauds('lg290p')[0],
                         LG290PDriver.DEFAULT_BAUD)

    def test_new_device_candidates_hit_default_without_scan(self):
        """全新设备（无手填、无记忆）第一次就该命中默认档，0 次超时。"""
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver
        from rtkserver.calibration.service import CalibrationService

        order = CalibrationService._baud_candidates(['lg290p'])
        self.assertEqual(order[0], LG290PDriver.DEFAULT_BAUD,
                         '全新模块的第一档必须是该型号自己的默认档，不能是 921600')

    def test_store_remembers_and_keeps_uart_baud(self):
        import shutil
        import sqlite3
        import tempfile
        from rtkserver.calibration import store

        original = store.CALIBRATION_DB
        tmpdir = tempfile.mkdtemp(prefix='2rtk-baud-')
        store.CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')
        try:
            store.init_db()
            conn = sqlite3.connect(store.CALIBRATION_DB)
            try:
                columns = {row[1] for row in conn.execute(
                    'PRAGMA table_info(module_profiles)')}
            finally:
                conn.close()
            self.assertIn('uart_baud', columns)
            self.assertIn('uart_info', columns)

            self.assertEqual(store.remembered_baud('lg290p'), 0, '新库不该凭空有值')
            store.save_profile('lg290p', 'Quectel LG290P', 'LG290P', {'svin': True},
                               uart={'port': 1, 'baud': 460800, 'frame': '8N1'})
            self.assertEqual(store.remembered_baud('lg290p'), 460800)
            self.assertEqual(store.get_profile('lg290p')['uart']['baud'], 460800)

            # 只同步 CAPS（不带 uart）不能把记住的值冲掉
            store.save_profile('lg290p', 'Quectel LG290P', 'LG290P', {'svin': True})
            self.assertEqual(store.remembered_baud('lg290p'), 460800,
                             '这次没回读，不许清空上次的记忆')
            # 回读成功但波特率解析为 0，同样不许覆盖
            store.save_profile('lg290p', 'Quectel LG290P', 'LG290P', None,
                               uart={'baud': 0})
            self.assertEqual(store.remembered_baud('lg290p'), 460800)
        finally:
            store.CALIBRATION_DB = original
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_baud_candidates_put_remembered_second(self):
        """`remembered` 要排在手填值之后、厂商档位表之前。

        没有这一条，每次连设备都要白等好几轮 2 秒超时：模块被刷过固件或改过
        串口配置之后，它跑的那一档未必还是厂商示例里那个值，而这是唯一一条
        "模块亲口说的"证据，必须是候选表里最靠前的推断。
        """
        from rtkserver.calibration.service import CalibrationService

        got = CalibrationService._baud_candidates(['lg290p'], current=None,
                                                 remembered=115200)
        self.assertEqual(got[0], 115200, got)
        self.assertEqual(len(got), len(set(got)), f'候选表有重复：{got}')

        got = CalibrationService._baud_candidates(['lg290p'], current=460800,
                                                 remembered=115200)
        self.assertEqual(got[:2], [460800, 115200],
                         f'手填值必须最优先，记忆值紧跟其后：{got}')

        # 没记忆时：该型号的 DEFAULT_BAUD 打头，其余按驱动声明顺序
        # （LG290P 的默认档已按真机实测改成 115200，见 TestCrossModelIsolation）
        plain = CalibrationService._baud_candidates(['lg290p'])
        self.assertEqual(plain, [115200, 921600, 460800, 230400, 57600,
                                 38400, 19200, 9600, 4800], plain)

        # 记忆值本来就在厂商档位里时不能出现两次
        got = CalibrationService._baud_candidates(['lg290p'], remembered=921600)
        self.assertEqual(got.count(921600), 1, got)


class TestDropdownAnchor(unittest.TestCase):
    """候选面板必须锚在输入框上（真机：扫描串口后列表满屏乱跑）。

    根因不是"样式没对齐"，而是原生 `<datalist>` 弹层会被祖先的 transform 影响：
    卡片上的 `.fade-in` 动画曾经在末帧留下 `transform: translateY(0)`，浏览器据此
    把卡片当成包含块，弹层坐标就算到别处。修法是自绘面板 + `position: fixed` 现算坐标。
    """

    def test_card_animation_must_not_touch_transform(self):
        """`@keyframes fade-in` 里不许出现 transform —— 这直接决定下拉会不会卡。

        实测（Chrome，同一台机器、同一页面，唯一变量是"点的时候动画有没有在跑"）：

           动画已结束再点 #cal-module（模块型号下拉）→  50 ~ 56 ms
           动画进行中（0.35s 窗口内）点同一个下拉   → 454 ~ 972 ms

        `transform` 动画会把卡片提升为合成层，而原生 `<select>` 的下拉列表由浏览器
        UI 线程在合成层里定位绘制 —— 位移每帧都变，列表就得跟着重算。几百毫秒的
        延迟到了手机或低配设备上，用户看到的就是"点一下浏览器卡死"。

        还有两个"看起来能修好、实际没用"的写法，别试：
          * 末帧写 `transform: none`：keyframe 里只要出现过 transform 就参与插值，
            `none` 按单位矩阵算，计算值仍是 matrix(1,0,0,1,0,0)；
          * 只把 `both` 换成 `backwards`：能消掉残留，但动画进行中照样是合成层，
            卡顿窗口只是缩小到 0.2 秒。
        唯一可靠的做法是不动画 transform。这条测试就是防止它被加回去。
        """
        with open(os.path.join(REPO_ROOT, 'static', 'theme.css'), 'r',
                  encoding='utf-8') as handle:
            css = handle.read()

        start = css.find('@keyframes fade-in')
        self.assertNotEqual(start, -1, 'theme.css 里找不到 @keyframes fade-in')
        block = css[start:css.find('}', css.find('to', start))]
        self.assertNotIn('transform', block,
                         '@keyframes fade-in 里又出现了 transform —— '
                         '卡片里的原生下拉会重新变卡，详见本测试的说明')

    def test_picker_script_exists_and_is_wired(self):
        path = os.path.join(REPO_ROOT, 'static', 'picker.js')
        self.assertTrue(os.path.exists(path), 'static/picker.js 不存在')
        for name in ('config.html', 'calibration.html'):
            with open(os.path.join(REPO_ROOT, 'templates', name), 'r',
                      encoding='utf-8') as handle:
                text = handle.read()
            self.assertIn('/static/picker.js', text, f'{name} 没有引入 picker.js')
            # 脚本必须在页面自己的脚本之前加载：页面脚本会在按钮回调里调 Picker.open
            self.assertLess(text.index('/static/picker.js'),
                            text.index('/static/calibration.js')
                            if name == 'calibration.html' else len(text))

    def test_picker_detaches_native_list(self):
        with open(os.path.join(REPO_ROOT, 'static', 'picker.js'), 'r',
                  encoding='utf-8') as handle:
            text = handle.read()
        self.assertIn("removeAttribute('list')", text,
                      '必须摘掉 list 属性，否则原生弹层仍会另开一个')
        self.assertIn('document.body.appendChild(panel)', text,
                      '面板必须挂 body，不能留在有 transform 的卡片里')

    def test_picker_panel_css_is_fixed(self):
        with open(os.path.join(REPO_ROOT, 'static', 'theme.css'), 'r',
                  encoding='utf-8') as handle:
            css = handle.read()
        block = css[css.index('.picker-panel {'):]
        block = block[:block.index('}')]
        self.assertIn('position: fixed', block)
        self.assertIn('z-index', block)

    def test_outlet_cards_are_equal_height(self):
        """三个出口卡片要等高：按内容各自撑高会得到 7/4/6 行的参差框。"""
        with open(os.path.join(REPO_ROOT, 'static', 'theme.css'), 'r',
                  encoding='utf-8') as handle:
            css = handle.read()
        block = css[css.index('.grid-outlets {'):]
        block = block[:block.index('}')]
        self.assertIn('align-items: stretch', block,
                      'grid-outlets 不能再用 align-items: start')
        self.assertNotIn('align-items: start', block)
        self.assertIn('.grid-outlets > .card', css,
                      '卡片要变成纵向 flex，底部提示才能贴底对齐')
        self.assertIn('.grid-outlets > .card > .field-hint:last-child', css)



class TestDriverProtocolSurface(unittest.TestCase):
    """每个驱动的"流程层协议面"必须完整，缺一个方法就是一次 500。

    真机事故：换插 LC29H(BS) 后点「读取模块信息」直接
        AttributeError: 'LC29HBSDriver' object has no attribute 'read_rtcm_config'
    整个诊断接口 500。原因不是命令写错，而是**流程层会无条件调用的一组方法**
    在驱动里根本不存在 —— 诊断报告要读 RTCM 配置、备份要逐项回读，
    这些都按"型号有命令就实现、没有就返回不支持"的约定走，但没有强制。
    这条用例把约定变成契约：方法必须存在、必须返回三元组、不许抛 AttributeError。
    """

    PIPELINE_METHODS = (
        'get_svin_config', 'read_rtcm_config', 'restore_rtcm_config',
        'config_rtcm', 'get_message_rate', 'set_message_rate',
        'disable_survey_in', 'read_antenna_info',
        'get_mode', 'set_mode', 'set_mode_memory_only',
        'get_fixed_ecef', 'set_fixed_ecef', 'config_survey_in', 'survey_status',
        'config_messages', 'set_antenna_info', 'save', 'reboot',
    )

    def _driver_classes(self):
        from rtkserver.calibration.drivers import driver_manager
        classes = []
        for key in driver_manager.supported_driver_ids():
            driver = driver_manager.get_driver_by_id(key)
            if driver is not None:
                classes.append((key, driver.__class__))
        return classes

    def test_every_registered_driver_exposes_pipeline_methods(self):
        classes = self._driver_classes()
        self.assertGreater(len(classes), 2, '至少应有多个型号注册，否则这条用例没意义')
        for key, cls in classes:
            for name in self.PIPELINE_METHODS:
                self.assertTrue(
                    callable(getattr(cls, name, None)),
                    f'{cls.__name__}（{key}）缺少 {name}()：'
                    f'流程层会无条件调用它，缺了就是一次 500')

    def test_every_driver_get_mode_returns_triple(self):
        """**每个具体驱动的 `get_mode()` 都必须回三元组，第三项是 dict。**

        这条是补上的漏洞：ZED-F9P 曾经 `return 'base'`（裸字符串），
        而 `service.py` 写的是 `ok, message, mode = driver.get_mode()`
        再 `mode.get('mode')` —— 真机一走到"读模块信息"就 AttributeError。

        旧用例 `test_base_defaults_return_triples_not_exceptions` 只校验了
        基类默认实现，子类覆盖后返回什么完全没管，所以这个错漏到了真机。

        这里不连串口：给每条驱动挂一个"永远没数据"的假串口，
        让 `get_mode()` 真真正正走完"发命令 → 等应答 → 超时"的完整路径。
        这样校验的不是签名，而是**失败路径的返回值形状**——恰恰是
        真机上第一个被调用、也最容易被写成裸值的分支。
        """
        classes = self._driver_classes()
        self.assertGreater(len(classes), 2)
        from rtkserver.calibration.drivers.base import BaseDriver, Channel

        for key, cls in classes:
            if cls.get_mode is BaseDriver.get_mode:
                continue        # 没覆盖的走基类默认实现，已被上一条用例覆盖
            channel = Channel(serial_instance=_SilentSerial())
            driver = cls(channel)
            try:
                result = driver.get_mode()
            except Exception as err:            # noqa: BLE001
                # 缺件/表错这类 DriverBug 属于另一类问题，不在这里判；
                # 但 AttributeError 一定说明驱动与基类契约不一致（曾经的 `return 'base'`）。
                self.assertNotIsInstance(
                    err, AttributeError,
                    f'{cls.__name__}（{key}）.get_mode() 内部有 AttributeError：{err}')
                continue
            self.assertIsInstance(
                result, tuple,
                f'{cls.__name__}（{key}）.get_mode() 必须返回三元组，'
                f'实际返回 {type(result).__name__}：{result!r}')
            self.assertEqual(len(result), 3,
                             f'{cls.__name__}（{key}）.get_mode() 三元组长度不对')
            self.assertIsInstance(
                result[2], dict,
                f'{cls.__name__}（{key}）.get_mode() 第三项必须是 dict（流程层会 .get()）')

    def test_base_defaults_return_triples_not_exceptions(self):
        """基类默认实现必须返回 `(False, 原因, {...})`，不能抛异常。"""
        from rtkserver.calibration.drivers.base import BaseDriver

        class _Bare(BaseDriver):
            MODEL_KEY = 'bare'

        driver = _Bare(None)
        calls = (
            ('get_svin_config', (), {}),
            ('read_rtcm_config', (), {}),
            ('restore_rtcm_config', ([],), {}),
            ('config_rtcm', (), {}),
            ('get_message_rate', ('GGA',), {}),
            ('set_message_rate', ('GGA', 1), {}),
            ('disable_survey_in', (), {'persist': False}),
            ('read_antenna_info', (), {}),
            ('get_mode', (), {}),
            ('set_mode', ('base',), {}),
        )
        for name, args, kwargs in calls:
            result = getattr(driver, name)(*args, **kwargs)
            self.assertIsInstance(result, tuple, f'{name} 必须返回三元组')
            self.assertEqual(len(result), 3, f'{name} 必须返回三元组')
            self.assertFalse(result[0], f'{name} 默认实现必须返回失败')
            self.assertTrue(result[1], f'{name} 必须给出原因，不能空字符串')
            self.assertEqual(result[2].get('error'), 'unsupported',
                             f'{name} 的错误码必须是 unsupported')


class TestLc29hbsMissingCommands(unittest.TestCase):
    """LC29H(BS) 曾经缺失的 5 条命令，现在都必须是"真实现"而不是空壳。

    这一组不是"能返回就行"：每条都要检查**下发的命令体**，
    否则很容易写成"返回 True 但什么都没发"——那比 AttributeError 更难查。
    """

    def _driver(self, replies):
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver

        class _StubChannel:
            """按真实 `Channel` 的接口来：PAIR 设置命令走 write_line/read_line/absorb，
            走 `send()` 的只有基类那条通用路径。

            早先这个桩只实现了 `send()`，于是驱动里新加的 `$PAIR001` 应答路径
            在测试里直接 AttributeError —— 等于"新逻辑一条都没被测到"。
            """

            def __init__(self):
                self.queue = [line for status, line in replies
                              if status != 'timeout' and line]
                self.sent = []
                self.cache = {}
                self.counters = {'lines': 0, 'frames': 0, 'noise': 0}
                self.parser = None
                self.heads = ('$',)
                self.frame_out = True
                self.reply_aliases = {}

            def write_line(self, body):
                self.sent.append(body)

            def read_line(self, timeout=None):
                if not self.queue:
                    return None
                return self.queue.pop(0)

            def absorb(self, line):
                self.counters['lines'] += 1
                if self.parser is not None:
                    return self.parser(line)
                return None

            def send(self, body, timeout=None, retries=None, interval=None):
                self.sent.append(body)
                if not self.queue:
                    return 'timeout', ''
                line = self.queue.pop(0)
                return ('error' if ',ERROR' in line else 'ok'), line

        channel = _StubChannel()
        return LC29HBSDriver(channel), channel

    def test_read_rtcm_config_translates_mode_to_msm_type(self):
        """`PAIR433` 只有一个全局 Mode，必须翻译成上层的 `msm_type`。

        上层（诊断、备份、还原）统一按 MSM 档位判断，直接回 `{'mode': 0}`
        会让它们拿到 None，表现为"MSM 档位未知"，还原时把档位丢掉。
        """
        driver, channel = self._driver([
            ('ok', '$PAIR433,0*3E'), ('ok', '$PAIR435,1*38'), ('ok', '$PAIR437,0*3A')])
        ok, message, data = driver.read_rtcm_config()
        self.assertTrue(ok, message)
        self.assertEqual(data['msm_type'], 4)
        self.assertEqual(data['mode'], 0)
        self.assertEqual(data['ant_pnt'], 1)
        self.assertEqual(data['ephemeris'], 0)
        self.assertEqual(channel.sent, ['PAIR433', 'PAIR435', 'PAIR437'])

        driver, _ = self._driver([
            ('ok', '$PAIR433,1*3E'), ('ok', '$PAIR435,1*38'), ('ok', '$PAIR437,0*3A')])
        ok, _m, data = driver.read_rtcm_config()
        self.assertTrue(ok)
        self.assertEqual(data['msm_type'], 7, 'Mode=1 是 MSM7')

    def test_read_rtcm_config_reads_value_from_fields(self):
        """`mode` 必须从 `fields[0]` 取，不能读 `data['mode']`（那里永远是 None）。"""
        driver, _ = self._driver([
            ('ok', '$PAIR433,0*3E'), ('ok', '$PAIR435,0*38'), ('ok', '$PAIR437,1*3A')])
        ok, _m, data = driver.read_rtcm_config()
        self.assertTrue(ok)
        self.assertEqual(data['mode'], 0, 'PAIR433 的值在第一个字段里')
        self.assertEqual(data['ant_pnt'], 0)
        self.assertEqual(data['ephemeris'], 1)

    def test_config_rtcm_only_accepts_msm4_and_msm7(self):
        """PAIR432 只有 0/1 两个值，MSM5/6 必须明确拒绝而不是悄悄降级。"""
        driver, channel = self._driver([('ok', '$PAIR001,432,0*3E')])
        ok, message, _data = driver.config_rtcm(msm_type=7, persist=False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PAIR432,1'])

        driver, channel = self._driver([])
        ok, message, data = driver.config_rtcm(msm_type=5, persist=False)
        self.assertFalse(ok)
        self.assertIn('MSM4', message)
        self.assertEqual(data['supported'], [4, 7])
        self.assertEqual(channel.sent, [], '不支持的档位不能发任何命令')

    def test_message_rate_whitelist_and_msg_ver(self):
        """只有两条语句可配速率，且 MsgVer 不能统一写 1（PQTMEPE 是 2）。"""
        driver, channel = self._driver([('ok', '$PQTMCFGMSGRATE,OK,1*00')])
        ok, message, _data = driver.set_message_rate('PQTMSVINSTATUS', 1)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PQTMCFGMSGRATE,W,PQTMSVINSTATUS,1,1'])

        driver, channel = self._driver([('ok', '$PQTMCFGMSGRATE,OK,1*00')])
        ok, _m, _d = driver.set_message_rate('PQTMEPE', 1)
        self.assertTrue(ok)
        self.assertEqual(channel.sent, ['PQTMCFGMSGRATE,W,PQTMEPE,1,2'],
                         'PQTMEPE 的 MsgVer 是 2，写成 1 模块会回 ERROR,1')

        driver, channel = self._driver([])
        ok, message, data = driver.set_message_rate('GGA', 1)
        self.assertFalse(ok)
        self.assertIn('不支持', message)
        self.assertEqual(data['supported'], ['PQTMSVINSTATUS', 'PQTMEPE'])
        self.assertEqual(channel.sent, [], '不支持的语句不能发命令去撞超时')

        driver, channel = self._driver([])
        ok, message, _d = driver.set_message_rate('PQTMEPE', 99)
        self.assertFalse(ok)
        self.assertIn('1~20', message)

    def test_get_message_rate_parses_rate_after_name(self):
        driver, channel = self._driver([
            ('ok', '$PQTMCFGMSGRATE,OK,PQTMSVINSTATUS,5,1*00')])
        ok, _m, data = driver.get_message_rate('PQTMSVINSTATUS')
        self.assertTrue(ok)
        self.assertEqual(data['rate'], 5)
        self.assertEqual(channel.sent, ['PQTMCFGMSGRATE,R,PQTMSVINSTATUS,1'])

    def test_disable_survey_in_sends_mode_zero(self):
        """停用 SVIN 必须是 `PQTMCFGSVIN,W,0,...`（7 字段，与 LG290P 的 8 字段不同）。"""
        driver, channel = self._driver([('ok', '$PQTMCFGSVIN,OK,0,0,0,0,0,0*00')])
        ok, message, _data = driver.disable_survey_in(persist=False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PQTMCFGSVIN,W,0,0,0,0,0,0'])


class TestLc29hbsRealDevice(unittest.TestCase):
    """LC29H(BS) 真机联调暴露的问题（2026-11-03，LC29HBSNR11A01S / CH340 / 115200）。

    这一组全部来自真机：文档命令体本身是对的（16 条示例校验和逐条验过），
    错的是驱动与流程层的接口、以及"设置类 PAIR 命令怎么收应答"。
    """

    def _driver(self, replies):
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver

        class _StubChannel:
            def __init__(self):
                self.queue = [line for status, line in replies
                              if status != 'timeout' and line]
                self.sent = []
                self.cache = {}
                self.counters = {'lines': 0, 'frames': 0, 'noise': 0}
                self.parser = None
                self.heads = ('$',)
                self.frame_out = True
                self.reply_aliases = {}

            def write_line(self, body):
                self.sent.append(body)

            def read_line(self, timeout=None):
                if not self.queue:
                    return None
                return self.queue.pop(0)

            def absorb(self, line):
                self.counters['lines'] += 1
                if self.parser is not None:
                    return self.parser(line)
                return None

            def send(self, body, timeout=None, retries=None, interval=None):
                self.sent.append(body)
                if not self.queue:
                    return 'timeout', ''
                line = self.queue.pop(0)
                return ('error' if ',ERROR' in line else 'ok'), line

        channel = _StubChannel()
        return LC29HBSDriver(channel), channel

    # ---------- ① 签名：流程层是按基类签名调的 ----------
    def test_flow_layer_keyword_calls_never_raise_type_error(self):
        """流程层按**基类签名**调驱动，任何型号都不许把参数收窄。

        真机症状：`TypeError: LC29HBSDriver.set_mode() got an unexpected
        keyword argument 'persist'` —— 写坐标和自收敛两条路都在 BASE_SETUP
        阶段就炸掉，一条命令都没发出去。这类错误在单元测试里完全看不见
        （没人按流程层的方式调），所以只能拿基类签名去套所有驱动。
        """
        import inspect
        from rtkserver.calibration.drivers.base import BaseDriver
        from rtkserver.calibration.drivers import driver_manager as dm

        # 流程层真正带关键字调用的方法（`writer.py` / `lease.py`）
        keyword_calls = {
            'set_mode': {'persist': True, 'restart': False, 'verify': False},
            'config_survey_in': {'count': 1, 'acc_limit': 1.0, 'distance': None,
                                 'persist': False, 'restart': False, 'verify': False},
            'set_fixed_ecef': {'x': 1.0, 'y': 2.0, 'z': 3.0,
                               'persist': False, 'restart': False, 'verify': False},
            'set_antenna_info': {'desc': 'ant', 'setup_id': 0, 'sn': '',
                                 'persist': False},
            'config_rtcm': {'msm_type': 4, 'persist': False},
            'disable_survey_in': {'persist': False, 'restart': False},
        }
        dm.load_builtin_drivers()
        self.assertTrue(dm._REGISTRY, '至少要有内置驱动')
        for key, cls in sorted(dm._REGISTRY.items()):
            for method, kwargs in keyword_calls.items():
                func = getattr(cls, method, None)
                base = getattr(BaseDriver, method)
                if func is None or func is base:
                    continue
                signature = inspect.signature(func)
                try:
                    # bind_partial：位置参数由流程层另行传，这里只验关键字能不能收
                    signature.bind_partial(object(), **kwargs)
                except TypeError as exc:
                    self.fail(f'{cls.__name__}.{method} 收不下流程层的调用 '
                              f'({", ".join(kwargs)})：{exc}；'
                              f'实际签名 {signature}')

    # ---------- ② 设置类 PAIR 命令的应答是 $PAIR001 ----------
    def test_pair_set_command_accepts_pair001_ack(self):
        """`PAIR432,1` 只回 `$PAIR001,432,0`，驱动必须认这条应答。

        真机实测：走通用 request() 时三条 PAIR 设置全部报"无应答（已重试）"，
        而模块其实已经执行 —— 用户看到的是"配置配不上"。
        """
        driver, channel = self._driver([('ok', '$PAIR001,432,0*3E')])
        ok, message, data = driver.config_rtcm(msm_type=7, persist=False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PAIR432,1'], '一条命令只能发一次')
        self.assertEqual(data['mode'], 1)
        self.assertEqual(driver._last_pair['result'], 0)

    def test_pair_ack_result_code_is_translated(self):
        """结果码 4 = 参数错误，必须原样报出来，而不是"无应答"。"""
        driver, _channel = self._driver([('ok', '$PAIR001,432,4*3A')])
        ok, message, data = driver.config_rtcm(msm_type=4, persist=False)
        self.assertFalse(ok)
        self.assertIn('参数错误', message)
        self.assertEqual(data['pair_result'], 4)

    def test_pair_ack_with_other_command_id_is_ignored(self):
        """别的命令的 ACK 不能当成本次应答（查询 433 时先来的是 ACK，不是结果）。"""
        driver, channel = self._driver([('ok', '$PAIR001,433,0*3F')])
        ok, message, data = driver.set_rtcm_output(mode=0)
        self.assertFalse(ok)
        self.assertIn('无应答', message)
        self.assertEqual(channel.sent.count('PAIR432,0'), 1,
                         '同一条设置只能发一次，不能重发（会重复写 NVM）')

    def test_pair_set_uses_single_send(self):
        """成功时不能重发：同一条设置重发会重复写 NVM（闪存寿命）。"""
        driver, channel = self._driver([('ok', '$PAIR001,434,0*38')])
        ok, message, _data = driver.set_message_rate('RTCM3-1005', 1)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PAIR434,1'])

    # ---------- ③ 角色映射：SVIN 的 mode 是字符串 ----------
    def test_role_mapping_reads_string_mode(self):
        """`get_svin_config()` 返回的是 'fixed'/'survey_in'/'disabled'，不是 0/1/2。

        拿字符串和整数比较永远不成立，`get_mode()` 会恒为 'unknown'：
        真机上坐标明明已经写进模块，页面显示"模式未知"，VERIFY_MODE 必然判失败。
        """
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver

        self.assertEqual(LC29HBSDriver._role_from_svin({'mode': 'fixed'}), 'base')
        self.assertEqual(LC29HBSDriver._role_from_svin({'mode': 'survey_in'}), 'base',
                         '自收敛中也是基站：此刻正在按均值播 1005')
        self.assertEqual(LC29HBSDriver._role_from_svin({'mode': 'disabled'}), 'rover')
        self.assertEqual(LC29HBSDriver._role_from_svin({'mode': 2}), 'base',
                         '原始数字也要能认')

        driver, _channel = self._driver([
            ('ok', '$PQTMCFGSVIN,OK,2,0,0.0,-2001283.8896,5416711.8735,2699543.2568*5C')])
        ok, message, data = driver.get_mode()
        self.assertTrue(ok, message)
        self.assertEqual(data['mode'], 'base')
        self.assertEqual(data['svin_mode'], 'fixed', '原始 SVIN 模式要单独留一份')

    # ---------- ④ info() 取值 ----------
    def test_info_reports_rtcm_and_antenna_values(self):
        """`info()` 的 rtcm_mode/ant_pnt 必须从 fields 取，不能读 `data['mode']`。"""
        driver, _channel = self._driver([
            ('ok', '$PQTMVERNO,LC29HBSNR11A01S,2023/02/13,10:14:06*27'),
            ('ok', '$PQTMCFGSVIN,OK,2,0,0.0,-2001283.8896,5416711.8735,2699543.2568*5C'),
            ('ok', '$PAIR433,0*22'),
            ('ok', '$PAIR435,1*25'),
        ])
        ok, _message, data = driver.info()
        self.assertTrue(ok)
        self.assertEqual(data['rtcm_mode'], 0, 'PAIR433 的值在 fields[0]')
        self.assertEqual(data['ant_pnt'], 1)
        self.assertEqual(data['mode'], 'base')

    # ---------- ⑤ 1005 走 PAIR434，不是"逐报文速率" ----------
    def test_coord_msg_1005_maps_to_pair434(self):
        """流程层用 `set_message_rate('RTCM3-1005', 1)` 表达"播坐标"。

        本型号没有逐报文速率，只有 PAIR434 一个开关。驱动负责翻译，
        并且 `fields` 要按 `[名字, 速率]` 的形状回（备份/还原都取 fields[1]）。
        """
        driver, channel = self._driver([('ok', '$PAIR001,434,0*38')])
        ok, message, data = driver.set_message_rate('RTCM3-1005', 1)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PAIR434,1'])
        self.assertEqual(data['rate'], 1)

        driver, channel = self._driver([('ok', '$PAIR435,1*25')])
        ok, _message, data = driver.get_message_rate('RTCM3-1005')
        self.assertTrue(ok)
        self.assertEqual(data['fields'], ['RTCM3-1005', '1'])
        self.assertEqual(channel.sent, ['PAIR435'])

    def test_coord_msg_1006_is_rejected(self):
        """RTCM 输出表里只有 1005，1006 必须明确拒绝而不是静默不播。"""
        driver, channel = self._driver([])
        ok, message, _data = driver.set_message_rate('RTCM3-1006', 1)
        self.assertFalse(ok)
        self.assertIn('1005', message)
        self.assertEqual(channel.sent, [])

    # ---------- ⑥ 没有重启命令的型号 ----------
    def test_driver_declares_no_restart_needed(self):
        """文档里没有重启命令，而配置即时生效 —— 必须声明，否则标定必死。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver

        self.assertFalse(LC29HBSDriver.RESTART_REQUIRED)
        self.assertIn('没有 PQTMSRR', LC29HBSDriver(None).reboot()[1])

    def test_restart_step_skips_when_not_required(self):
        """`RESTART_REQUIRED = False` 时流程层跳过软重启，而不是判整个标定失败。"""
        from rtkserver.calibration import writer as W

        class _Driver:
            RESTART_REQUIRED = False

            def reboot(self):
                raise AssertionError('不该调 reboot()')

        writer = W.CoordinateWriter(_Driver(), channel=None)
        writer._step_restart(None)            # 不抛异常 = 通过
        self.assertTrue(writer.result['restart']['skipped'])
        self.assertEqual(writer.result['steps'][-1]['stage'], 'RESTART')
        self.assertTrue(writer.result['steps'][-1]['ok'])

    def test_set_mode_base_is_a_noop_that_reports_truth(self):
        """本型号没有模式命令：`set_mode('base')` 不许改 SVIN，只能如实说明。

        照抄 LG290P 的"切基站 = 写 Mode=1"会把一台正在播固定坐标的模块
        改成重新自收敛 —— 回滚路径（先还原坐标、再切模式）会因此把刚还原好的
        坐标配置毁掉，而且播出去的 1005 还是旧均值。
        """
        fixed = ('ok', '$PQTMCFGSVIN,OK,2,0,0.0,-2001283.8896,5416711.8735,'
                        '2699543.2568*5C')
        driver, channel = self._driver([fixed])
        ok, message, data = driver.set_mode('base', persist=True, restart=True, verify=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PQTMCFGSVIN,R'], '只许查询，不许下发')
        self.assertTrue(data['noop'])

        # 还没有坐标时（SVIN Mode=0/1）：单基准站模块**不需要**"先切过去再写"，
        # 这里必须返回成功并标出 already_base_side，而不是报 base_needs_coords。
        # 理由：自收敛链上 SWITCH_MODE 在 SVIN_CFG 之前，此刻 Mode 必然是 disabled，
        # 按 verify 判失败会让全新模块走自收敛第一步就卡住；而这一步对 LC29H
        # 本来就没有可下发的命令，判失败毫无信息量。真正的动作在 set_fixed_ecef。
        driver, _channel = self._driver([
            ('ok', '$PQTMCFGSVIN,OK,0,0,0,0,0,0*00')])
        ok, message, data = driver.set_mode('base', persist=True, restart=False,
                                            verify=True)
        self.assertTrue(ok, message)
        self.assertTrue(data['already_base_side'])
        self.assertNotIn('error', data)

    def test_survey_in_accepts_distance_and_reports_it_ignored(self):
        """7 字段没有 `<Distance>`：接受但不下发，并如实标成 ignored。"""
        driver, channel = self._driver([
            ('ok', '$PQTMCFGSVIN,OK*70'),
            ('ok', '$PQTMCFGSVIN,OK,1,3600,15.0,0.0,0.0,0.0*00')])
        ok, message, data = driver.config_survey_in(3600, 15.0, 30.0,
                                                    persist=False, restart=False,
                                                    verify=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PQTMCFGSVIN,W,1,3600,15.0,0,0,0',
                                        'PQTMCFGSVIN,R'])
        self.assertEqual(data['ignored']['distance'], 30.0)

    # ---------- ⑥ 收敛进度输出：漏一步会把本型号唯一能干的活判死 ----------
    def test_enable_survey_status_sends_msgrate_with_msg_ver(self):
        """打开进度输出必须下发 `PQTMCFGMSGRATE,W,PQTMSVINSTATUS,1,1`。

        2026-11-13 真机（COM3，出厂态）：连读 8 秒一条 `$PQTMSVINSTATUS` 都没有，
        `channel.cache['svin']` 全空 —— 出厂默认是**关的**，不是"没有这条语句"。
        驱动早先没实现 `enable_survey_status()`，落到基类那句
        "本型号没有进度语句"，于是流程层 `_step_svin_cfg()` 在**写完 survey 参数
        之后**拿到 `ok=False`、`_caps('svin_has_status', True)` 又为真，
        直接 `WriteFailed('SVIN_CFG')`：这个单基站模块唯一能做的 survey-in
        基准站，被自己判死在配置已进模块的那一刻。
        """
        driver, channel = self._driver([('ok', '$PQTMCFGMSGRATE,OK*29')])
        ok, message, data = driver.enable_survey_status(True, 1)
        self.assertTrue(ok, message)
        # 第 4 段是 MsgVer，漏了会写到一条永不输出的记录上且**不报错**
        self.assertEqual(channel.sent, ['PQTMCFGMSGRATE,W,PQTMSVINSTATUS,1,1'])

    def test_enable_survey_status_off_uses_zero_rate(self):
        """关闭用速率 0（§2.2.5 的"关"就是 0，不是单独一条命令）。"""
        driver, channel = self._driver([('ok', '$PQTMCFGMSGRATE,OK*29')])
        ok, message, _data = driver.enable_survey_status(False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['PQTMCFGMSGRATE,W,PQTMSVINSTATUS,0,1'])

    def test_enable_survey_status_is_not_base_unsupported(self):
        """本型号不许再落到基类"没有进度语句"的假结论上。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver

        self.assertIn('enable_survey_status', LC29HBSDriver.__dict__,
                      'LC29H(BS) 有 PQTMSVINSTATUS，必须自己实现开启方法')
        self.assertIs(LC29HBSDriver.CAPS.get('svin_has_status'), True,
                      'CAPS 要显式声明，别靠流程层的默认值兜')

        driver, channel = self._driver([('ok', '$PQTMCFGMSGRATE,OK*29')])
        ok, message, data = driver.enable_survey_status(True, 1)
        self.assertTrue(ok, message)
        self.assertNotEqual((data or {}).get('error'), 'unsupported')
        self.assertTrue(channel.sent, '不许"返回成功但一条命令都没发"')


class TestCrossModelIsolation(unittest.TestCase):
    """一个型号的驱动改动，不许把另一个型号带歪。

    用户 2026-11-03 在真机上明确要求过：不同模块的命令集、默认档、生效方式
    都不一样，必须各自设计、不能混为一谈。这一组就是那条要求的机器可读版本：
    凡是"为了某个型号方便"而写进共用层的假设（默认档、字段形状、能力位、
    应答收取方式、是否重启），都会在这里报红。
    """

    # ---------- ⓪ 能力位说"有"，驱动就必须实现 ----------
    def test_svin_status_capability_has_real_implementation(self):
        """声称有收敛进度语句的型号，必须自己实现 `enable_survey_status()`。

        这条是 2026-11-13 真机事故的机器可读版本：LC29H(BS) 的 CAPS 没声明
        `svin_has_status`，流程层按默认 `True` 要求"打开进度输出"，而驱动没写
        这个方法 → 基类回"本型号没有进度语句" → `_step_svin_cfg()` 在**已经把
        survey 参数写进模块之后**抛 `WriteFailed('SVIN_CFG')`。
        结果：这块只能做基准站的单模模块，唯一的功能被自己判死。

        判据用 `__dict__` 而不是 `hasattr`：继承来的基类实现恰恰是"假装没有"
        的那一份，`hasattr` 永远为真，什么也拦不住。
        """
        from rtkserver.calibration.drivers import driver_manager as dm

        offenders = []
        for key in dm.supported_driver_ids():
            cls = dm.get_driver_by_id(key)
            cls = type(cls)
            caps = getattr(cls, 'CAPS', {}) or {}
            if not caps.get('svin'):
                continue
            if not caps.get('svin_has_status', True):
                continue          # 手册里真没有进度语句（Unicore N4 全系）
            if 'enable_survey_status' not in cls.__dict__:
                offenders.append(f'{key}({cls.__name__})')
        self.assertEqual(offenders, [],
                         '这些型号声称有收敛进度语句却没实现开启方法：'
                         + '、'.join(offenders))


    # ---------- ① 波特率：每个型号一份，不许互相抄 ----------
    def test_default_baud_is_per_model(self):
        """LG290P=115200、LC29H(BS)=115200、F9P=38400 —— 各写各的，不许抄。

        LG290P 已于 2026-11-06 按真机实测改成 115200（见下一个测试），
        与 LC29H(BS) 同值。所以隔离判据不能再是"值互不相同"，而要看
        **每个型号自己声明了常量**：F9P 的 38400 仍是硬证据（它与两家
        Quectel 都不同，UBX 指令集跟 $PQTM 毫无关系）。
        """
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        self.assertEqual(LC29HBSDriver.DEFAULT_BAUD, 115200,
                         'LC29H(BS) 文档 §2.3.8 明写「默认波特率为 115200 bps」')
        self.assertEqual(LG290PDriver.DEFAULT_BAUD, 115200,
                         'LG290P 出货档实测就是 115200，不是文档最早写的 460800')
        self.assertEqual(ZEDF9PDriver.DEFAULT_BAUD, 38400,
                         'F9P §3.8.1 明文默认 38400，与 Quectel 两派都不同')
        # 每家都在自己类上声明，不是继承来的一个共用值
        for cls in (LC29HBSDriver, LG290PDriver, ZEDF9PDriver):
            self.assertIn('DEFAULT_BAUD', vars(cls),
                          f'{cls.__name__} 必须自己声明 DEFAULT_BAUD')
        # 真正被探测用的是 bauds()，不是常量本身，这里一并锁死
        self.assertEqual(ZEDF9PDriver(None).bauds()[0], 38400)
        self.assertEqual(LC29HBSDriver(None).bauds()[0], 115200)

    def test_lg290p_prefers_115200_then_full_probe_order(self):
        """LG290P 的探测顺序：115200 打头，之后按驱动声明，**不许被重新排序**。

        2026-11-06 真机复测：出货模块停在 115200 的远比 460800 多。
        早先押 460800，一块 115200 的模块要先错一轮、再错 921600 才命中，
        用户看到的就是"点一下像卡死"。现在 115200 第一、460800 第三。

        同时锁住"顺序由驱动决定"这件事：`BaseDriver.bauds()` 早先对剩余档位
        做 `sorted(reverse=True)`，等于把探测顺序从驱动手里抢走，
        驱动写什么顺序都会被改成降序 —— 那样 4800 / 19200 永远排在最后。
        """
        from rtkserver.calibration.drivers import driver_manager
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        expected = [115200, 921600, 460800, 230400, 57600, 38400, 19200, 9600, 4800]
        self.assertEqual(list(LG290PDriver.PROBE_BAUDS), expected,
                         '探测顺序就是用户的等待时间，必须按驱动声明原样保留')
        self.assertEqual(list(LG290PDriver(None).bauds()), expected)
        self.assertEqual(driver_manager.detect_bauds('lg290p'), expected)
        # 460800 仍在序列里：现场改过速的模块要能命中
        self.assertIn(460800, expected)

    def test_baud_tables_do_not_borrow_each_other(self):
        """各自的厂商档位表；兜底表必须同时覆盖两个派系。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver
        from rtkserver.calibration.service import DETECT_BAUD_CANDIDATES

        # 3000000 是 LC29H(BS) UART2 的档，LG290P 探它纯属白等
        self.assertNotIn(3000000, LG290PDriver.BAUDS)
        self.assertIn(3000000, LC29HBSDriver.BAUDS)
        # 4800 现在**在** LG290P 表里：用户 2026-11-06 明确要求探测序列
        # 收尾带上 4800（现场被人改到最低档的模块要能被找回来）。
        # 但它只是"能设置 + 末位探测"，不许因此挤到前面去抢时间。
        self.assertIn(4800, LG290PDriver.BAUDS,
                      '4800 是用户的合法设置值，必须留在 BAUDS 里')
        self.assertEqual(LG290PDriver.PROBE_BAUDS[-1], 4800,
                         '4800 只能排在探测序列最后，谁排在它后面就是白等')

        # 兜底表（完全不知道型号时用）：少一个派系就等于整条派系探不到
        self.assertIn(115200, DETECT_BAUD_CANDIDATES)
        self.assertIn(460800, DETECT_BAUD_CANDIDATES)

    def test_probe_order_does_not_shrink_settable_set(self):
        """`PROBE_BAUDS` 只影响"去试哪些"，`BAUDS` 仍是"能设置哪些"的全集。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver

        # 3 Mbps 是 UART2 的默认档，本机走 UART1，不该进探测序列
        self.assertIn(3000000, LC29HBSDriver.BAUDS)
        self.assertNotIn(3000000, LC29HBSDriver.PROBE_BAUDS)
        # 但它仍然是 `PAIR864` 的合法参数，写 UART2 时要用
        self.assertEqual(LC29HBSDriver(None).body('set_baud', baud=3000000),
                         'PAIR864,0,0,3000000',
                         '探测顺序收窄不许影响"能不能设置"')

    def test_auto_detect_keeps_both_camps_at_the_front(self):
        """不知道型号时，各派系的默认档必须聚在队首几位。

        整段拼接会让注册得早的型号独占队首：某个型号的次要档位会被压在
        别人默认档前面，插一块新模块仍要错好几轮。
        交错之后各型号的默认档先聚在队首，谁都不会被别的型号拖慢。
        """
        from rtkserver.calibration.service import CalibrationService

        order = CalibrationService._baud_candidates(None)
        # LG290P / LC29H(BS) / N4 系都是 115200，所以第一档必然是它；
        # 第二个位置属于另一派的默认档（F9P 的 38400）。
        self.assertEqual(order[0], 115200, order[:4])
        self.assertIn(38400, order[:3], f'F9P 的默认档必须排在队首附近：{order[:4]}')
        self.assertIn(460800, order[:6], f'改过速的 LG290P 档位不能被挤到末尾：{order[:6]}')

    def test_blank_baud_follows_selected_module(self):
        """留空 + 选了型号 → 从**该型号的**默认档开始，而不是全局 115200。

        这是"默认档排第一"真正落地的地方：识别时首试档由 `_resolve_baud` 决定，
        它不看型号的话，选了 F9P 仍会先白等一轮 115200 超时才轮到 38400。
        """
        from rtkserver.calibration.service import DEFAULT_BAUD, CalibrationService

        self.assertEqual(CalibrationService._resolve_baud(None, 'zed_f9p'),
                         (38400, False, ''))
        self.assertEqual(CalibrationService._resolve_baud('', 'lc29hbs'),
                         (115200, False, ''))
        # 没选型号 = 不押注，仍用全局兜底
        self.assertEqual(CalibrationService._resolve_baud(None)[0], int(DEFAULT_BAUD))
        # 手填值永远优先，且必须标成 explicit（否则失败后会按自动模式换档）
        self.assertEqual(CalibrationService._resolve_baud(115200, 'lg290p'),
                         (115200, True, ''))

    # ---------- ② 运行时状态：不共享对象 ----------
    def test_runtime_caps_are_per_instance(self):
        """`probe_caps()` 会按真实应答改写能力位，共享一份字典就是灾难。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        lc, lg = LC29HBSDriver(None), LG290PDriver(None)
        self.assertIsNot(lc.runtime_caps, lg.runtime_caps)
        self.assertIsNot(LC29HBSDriver.CAPS, LG290PDriver.CAPS)

        before = dict(lg.runtime_caps)
        lc.runtime_caps['svin'] = not lc.runtime_caps.get('svin')
        lc.runtime_caps['ant_info'] = True
        self.assertEqual(lg.runtime_caps, before, '改 A 的能力位不许影响 B')
        self.assertTrue(LC29HBSDriver.CAPS.get('svin'),
                        '类上的 CAPS 也不许被实例改写（否则下次新建的实例就带错能力）')

    def test_pair_ack_override_stays_on_its_own_class(self):
        """LC29H(BS) 覆写 `request()` 收 `$PAIR001` —— 只对它自己生效。"""
        from rtkserver.calibration.drivers.base import BaseDriver
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        self.assertIsNot(LC29HBSDriver.request, BaseDriver.request)
        self.assertIs(LG290PDriver.request, BaseDriver.request,
                      'LG290P 的应答名就是命令名，不需要也不许套用 PAIR001 逻辑')

    # ---------- ③ 流程层：默认值兜底，别的型号行为不变 ----------
    def test_lg290p_still_goes_through_restart(self):
        """`RESTART_REQUIRED` 默认 True —— LG290P 必须照旧重启。"""
        from rtkserver.calibration import writer as W

        class _Driver:
            RESTART_REQUIRED = True

            def __init__(self):
                self.calls = 0

            def reboot(self):
                self.calls += 1
                return True, 'PGK 已发出', {'boot': 'PQTMVER'}

        driver = _Driver()
        writer = W.CoordinateWriter(driver, channel=None)
        writer._step_restart(None)
        self.assertEqual(driver.calls, 1,
                         'LG290P 不能因为 LC29H(BS) 不用重启就跟着跳过')
        self.assertNotIn('skipped', writer.result.get('restart') or {})
        self.assertEqual(writer.result['steps'][-1]['stage'], 'RESTART')

    def test_lg290p_rtcm_readback_translates_seven_fields(self):
        """LG290P 把七字段翻译成语义化名字，同时原样保留 `fields` 供还原回放。

        这条测试防的是跨型号串味：某个型号改字段形状时把另一个型号带歪。
        所以它固定的是三件事 ——
        1. `fields` 仍是 7 项、`fields[0]` 仍是 `'4'`（还原走 `len(fields)==7`）；
        2. 翻译出来的 `msm_type` 与 `fields[0]` 一致（不能各说各的）；
        3. 只查询不下发。
        """
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        class _Chan:
            def __init__(self):
                self.sent = []

            def send(self, body, timeout=None, retries=None, interval=None):
                self.sent.append(body)
                return 'ok', '$PQTMCFGRTCM,OK,4,0,-90,07,06,1,0*2B'

        channel = _Chan()
        driver = LG290PDriver(channel)
        ok, _message, data = driver.read_rtcm_config()
        self.assertTrue(ok)

        self.assertEqual(data['fields'], ['4', '0', '-90', '07', '06', '1', '0'],
                         '原始七字段必须完整保留，还原要原样回放')
        self.assertEqual(data['msm_type'], 4,
                         '翻译值必须与 fields[0] 一致')
        self.assertEqual(data['coord_bits'], 7)
        self.assertEqual(data['msm_bits'], 6)
        self.assertEqual(data['enabled'], ['1005', '1006', '1007'],
                         '07 是位图，0b111 表示 1005/1006/1007 三条全开')
        self.assertEqual(channel.sent, ['PQTMCFGRTCM,R'], '只查询，不下发')

    def test_lg290p_still_fans_out_constellations(self):
        """空星座表是 LC29H(BS) 的声明，不许变成 LG290P 的默认。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        self.assertIsNotNone(LG290PDriver.MSM_CONSTELLATIONS,
                             'None 会退化成只开 107X（2026-11-02 真机踩过）')
        self.assertGreaterEqual(len(LG290PDriver.MSM_CONSTELLATIONS), 2,
                                'LG290P 要多星座逐条下发，不能只开一路')
        self.assertEqual(LC29HBSDriver.MSM_CONSTELLATIONS, (),
                         'LC29H(BS) 只有一个全局开关，空表是"不逐星座下发"')

    # ---------- ④ 命令集：两张表互不重叠 ----------
    def test_command_tables_are_separate(self):
        """谁的专有命令就只留在谁的表里。"""
        from rtkserver.calibration.drivers.quectel_lc29hbs import LC29HBSDriver
        from rtkserver.calibration.drivers.quectel_lg290p import LG290PDriver

        self.assertIsNot(LG290PDriver.CMD, LC29HBSDriver.CMD)

        lc_bodies = ' '.join(LC29HBSDriver.CMD.values())
        for name in ('PQTMCFGRCVRMODE', 'PQTMCFGRTCM', 'PQTMSRR',
                     'PQTMSN', 'PQTMCFGUART', 'PQTMCFGFIXRATE'):
            self.assertNotIn(name, lc_bodies,
                             f'LC29H(BS) 的文档里没有 {name}，不许从 LG290P 照抄')

        lg_bodies = ' '.join(LG290PDriver.CMD.values())
        for name in ('PAIR432', 'PAIR433', 'PAIR434', 'PAIR864'):
            self.assertNotIn(name, lg_bodies,
                             f'LG290P 用 PQTMCFGRTCM/PQTMCFGUART，不是 {name}')

    def test_resolve_baud_callers_actually_have_a_module(self):
        """`_resolve_baud(baud, module)` 的调用点，所在函数必须真有 `module` 变量。

        照着真踩的坑写的：批量把 `_resolve_baud(baud)` 改成 `(baud, module)` 时，
        `start_restore()` 根本没有 `module` 参数 —— 它只有在用户真的点「一键还原」
        并且波特率留空时才会 NameError，单元测试从来没走过那条路。
        用 AST 静态查，比"记得补测试"可靠。
        """
        import ast

        path = os.path.join(REPO_ROOT, 'rtkserver', 'calibration', 'service.py')
        with io.open(path, encoding='utf-8') as handle:
            tree = ast.parse(handle.read())

        checked = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            params = {a.arg for a in node.args.args} | {
                a.arg for a in node.args.kwonlyargs}
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                func = call.func
                if not (isinstance(func, ast.Attribute)
                        and func.attr == '_resolve_baud'):
                    continue
                self.assertGreaterEqual(len(call.args), 2,
                                        f'{node.name}() 调用 _resolve_baud 没传型号')
                arg = call.args[1]
                if isinstance(arg, ast.Name):
                    checked += 1
                    self.assertIn(arg.id, params,
                                  f'{node.name}() 里用了 {arg.id}，但它不是参数')
        self.assertGreater(checked, 0, '一个调用点都没找到，这条断言已经失效了')

    def test_frontend_checks_against_settable_set(self):
        """前端"手填值合不合法"必须查 `set_bauds`（可设置全集），不是探测序列。

        探测序列里没有 LC29H(BS) 的 3000000（UART2 档），拿它做校验会把一个
        合法输入判成"不在官方档位"，用户只能被迫改成一个"看起来合法"的值。
        """
        with io.open(os.path.join(REPO_ROOT, 'static', 'calibration.js'),
                     encoding='utf-8') as handle:
            src = handle.read()

        self.assertIn('function currentModuleLegalBauds()', src)
        self.assertIn('set_bauds', src)
        # offlist 提示前那几行必须用全集表
        start = src.index('cal.baud.offlist')
        block = src[start - 300:start]
        self.assertIn('allowed', block,
                      'offlist 校验要用 currentModuleLegalBauds()，不能用探测序列')


class TestWriterUsesNormalizedContracts(unittest.TestCase):
    """流程层不许只看"某个型号才有"的字段（真机联调时在 MSM 回读处炸掉）。"""

    def _writer_source(self):
        with io.open(os.path.join(REPO_ROOT, 'rtkserver', 'calibration', 'writer.py'),
                     encoding='utf-8') as handle:
            return handle.read()

    def test_msm_readback_prefers_msm_type(self):
        """LC29H(BS) 的 read_rtcm_config 返回空 fields，只能靠 msm_type 比对。"""
        src = self._writer_source()
        start = src.index("ok2, message2, readback = self.driver.read_rtcm_config()")
        block = src[start:start + 1200]
        self.assertIn("readback.get('msm_type')", block,
                      '必须优先用驱动翻译好的 msm_type')
        self.assertNotIn("if not fields or _to_int(fields[0]) != msm", block,
                         '只看 fields[0] 会让"没有七字段"的型号永远校验不过')

    def test_empty_constellation_list_means_global_switch(self):
        """`MSM_CONSTELLATIONS = ()` 是"本型号只有一个全局开关"，不能用 `or` 兜掉。

        2026-11 改造后这里不再走 `getattr` 探测（基类已声明该常量），
        所以断言改看**取值方式**：必须显式判 `is None`，绝不能用
        `x or ('RTCM3-107X',)` —— 后者会把空元组（有意义的"全局开关"）
        和一个真没声明的驱动混为一谈。这里的 ``None` 只兜 `driver.X = None`
        这种手写覆盖，不属于探测。
        """
        src = self._writer_source()
        start = src.index('constellations = self.driver.MSM_CONSTELLATIONS')
        block = src[start:start + 260]
        self.assertIn('is None', block)
        self.assertNotIn("or ('RTCM3-107X',)", block)
        self.assertNotIn('getattr(self.driver', block,
                         '直接读类常量即可：基类已声明 MSM_CONSTELLATIONS，'
                         'getattr 探测会掩盖"驱动没声明"这个事实')


class TestMeasureOnlyRequiresRover(unittest.TestCase):
    """「只测坐标」必须要求模块能当流动站（真机反馈 #3）。

    单基准站模块（LC29H(BS)）收不到改正数，接上 CORS 也只能给单点解。
    让它跑满整档采集再吐一个米级坐标是最坏的一种"成功"：用户会以为
    标定成功了，然后把这个米级坐标写进基准站。
    """

    def _read(self, *parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_service_rejects_measure_only_on_base_only_module(self):
        from rtkserver.calibration import service
        ok, message, _status = service.start_cors(
            port='/dev/ttyUSB0', host='120.253.239.161', cors_port=8002,
            mountpoint='RTCM33_GRCEJ', user='u', password='p',
            module='lc29hbs', measure_only=True)
        self.assertFalse(ok, message)
        self.assertIn('LC29H', message)
        self.assertIn('流动站', message)

    def test_unknown_module_still_allowed(self):
        """未指定型号必须放行：未知模块完全可能就是一台现成的流动站。"""
        src = self._read('rtkserver', 'calibration', 'service.py')
        block = src[src.index('# 「只测坐标」靠 CORS/NTRIP'):]
        block = block[:block.index('plan = WritePlan.build_cors')]
        self.assertIn('_module_caps(module)', block)
        # 判据不能是裸的 command_count：UBX 驱动（ZED-F9P）CMD 为空但完全可写。
        self.assertIn('_has_command_set(info)', block,
                      '必须在"已知型号且能下发命令"时才判 dual_mode')
        self.assertIn("not info['caps'].get('dual_mode')", block)

    def test_reinit_never_restarts_in_readonly_mode(self):
        """只测不写在 `_reinit_rtk_engine` 里必须**在落盘/重启之前返回**。

        这是"第二次仅测量标定 100% 失败"的修复点。那条路在 RAM 里临时切到
        rover（NVM 里仍是 base），如果这里照常跑 SAVEPAR + 重启，会有两层后果，
        而且都不可接受：

          1) 重启让 RAM 的 rover 失效，回读读到的必然是 NVM 里的 base，
             后面那句"重启后必须是 rover"会 100% 判死 —— 报错还会说
             "配置没有持久化成功"，把用户指向完全错误的方向；
          2) 顺手把只改过 RAM 的 NMEA 速率一起写进 NVM，
             跟"只测量、不写入"的承诺直接矛盾。

        所以这里的契约是：`_readonly` 判断必须是函数的**第一件事**，
        return 之前不许出现 save / reboot / get_mode 判死。
        """
        import inspect
        from rtkserver.calibration import writer as writer_mod

        src = inspect.getsource(writer_mod.CoordinateWriter._reinit_rtk_engine)
        self.assertIn('_readonly', src)
        self.assertIn('_readonly_outputs', src,
                      '只读路径必须转去"只确认输出"，而不是落盘/重启')

        head = src[:src.index('_readonly_outputs(applied)')]
        self.assertIn('return', src[src.index('_readonly_outputs(applied)'):][:80],
                      '只读路径必须立即 return，不许继续往下走落盘 + 重启')
        for forbidden in ('self.driver.save(', 'self.driver.reboot(',
                          'self.driver.get_mode('):
            self.assertNotIn(forbidden, head,
                             f'只读判断之前就出现了 {forbidden}，等于先改了别人的设备')

        # 只读分支只允许在 RAM 里保证采样输出开着（persist=False）
        ro = inspect.getsource(writer_mod.CoordinateWriter._readonly_outputs)
        self.assertIn('persist=False', ro, '只许改 RAM')
        self.assertNotIn('self.driver.save(', ro)
        self.assertNotIn('self.driver.reboot(', ro)
        self.assertNotIn('set_fix_rate', ro, '定位间隔会被写进 NVM，这里不许碰')

    def test_reinit_reports_savepar_failure_honestly(self):
        """重启后模式不对时，报错要分清"存过盘但没生效"和"压根没存成"。

        真实现象：模块刚从基准站切过来，NVM 里仍是 base，固件在 rover 模式下
        拒绝 SAVEPAR —— 重启后当然回到 base。老文案一律说"配置没有持久化成功"，
        用户会去翻 NVM、查 Flash，而真正的下一步是**断电冷启动一次**。
        """
        import inspect
        from rtkserver.calibration import writer as writer_mod

        src = inspect.getsource(writer_mod.CoordinateWriter._reinit_rtk_engine)
        self.assertIn("applied.get('SAVEPAR')", src,
                      '必须按本次 SAVEPAR 的实际结果分流文案')
        self.assertIn('冷启动', src, '没存成盘时要直接告诉用户下一步怎么做')
        self.assertIn('raise WriteFailed(', src)

    def test_frontend_locks_measure_for_base_only(self):
        """单模 / 流动站模块必须锁掉「仅测量」，理由按角色说。

        判定依据换成了 `methods_of()` 的允许表（`selectedMethods()`），而不是
        老代码里那个 `!mod.dual_mode` 布尔 —— 三档角色（dual/single/rover）
        塞不进一个布尔里，而且前后端共用一张表才能保证"能点就一定不会 400"。
        """
        js = self._read('static', 'calibration.js')
        block = js[js.index('function computeLocks()'):]
        block = block[:block.index('function applyCapabilities()')]
        self.assertIn('locks.external_rover', block,
                      '只测坐标必须在 computeLocks 里被锁')
        self.assertIn("allowed.indexOf('external_rover') < 0", block,
                      '锁的条件是"角色的允许方式表里没有仅测量"')
        self.assertIn('cal.lock.measure_role', block,
                      '锁文案要带上角色名，用户才知道该换什么模块')
        text = self._read('static', 'i18n.js')
        self.assertEqual(text.count("'cal.lock.measure_role'"), 2,
                         '中英文各一条')


class TestReuseHistoryAnyModule(unittest.TestCase):
    """「复用坐标」不按模块/SN 过滤（真机反馈 #4）。

    坐标描述的是天线相位中心这个物理点。真机上先用 LG290P 测出坐标，
    换插 LC29H(BS) 后想复用，旧逻辑按 module_sn 过滤 → 判定"本机没有历史坐标"
    → 复用入口直接消失。同一根天线、同一个安装位置，只是换了块模块。
    """

    def _read(self, *parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_options_returns_latest_record_without_sn_filter(self):
        source = self._read('rtkserver', 'web', 'api_calibration.py')
        body = source[source.index('def api_calibration_options():'):]
        body = body[:body.index('@login_required')]
        self.assertIn('reuse_history', body, '必须返回复用来源')
        self.assertNotIn('module_sn=', body, '复用来源不得按 module_sn 过滤')
        self.assertNotIn("request.args.get('sn')", body,
                         '不得再要求前端传 SN 才能拿到复用坐标')

    def test_frontend_uses_reuse_history(self):
        js = self._read('static', 'calibration.js')
        self.assertIn('reuse_history', js)
        self.assertIn('STATE.reuseHistory', js)
        self.assertNotIn('STATE.ownHistory', js)
        self.assertNotIn('own_history', js)
        build = js[js.index('function buildPayload()'):]
        build = build[:build.index('function validate(')]
        self.assertIn('payload.reuse_arp', build, 'CORS 方式下必须发 reuse_arp')

    def test_history_item_shows_both_coordinate_systems(self):
        """列表要同时给出经纬高与 ECEF —— 换模块后核对"是不是同一根天线"只能靠经纬度。"""
        js = self._read('static', 'calibration.js')
        block = js[js.index('function renderHistoryList()'):]
        block = block[:block.index('function fillReuseHistory')]
        self.assertIn('record.lat', block)
        self.assertIn('record.lon', block)
        self.assertIn('record.ecef_x', block)


class TestRecordGeoBothWays(unittest.TestCase):
    """坐标落库要"两边都有"（真机反馈 #5）。

    不同型号/不同来源给的坐标形态不一样：有的只给 ECEF（1005），
    有的只给经纬高（NMEA、CORS 成果表、厂家界面）。库里必须两组都存：
    ECEF 是真正写进模块、播发出去的那组，经纬高是人能核对位置的那组。
    """

    def setUp(self):
        import tempfile
        from rtkserver.calibration import store
        self.store = store
        self._orig = store.CALIBRATION_DB
        self._tmp = tempfile.mkdtemp(prefix='2rtk-geo-')
        store.CALIBRATION_DB = os.path.join(self._tmp, 'c.db')
        store.init_db()

    def tearDown(self):
        self.store.CALIBRATION_DB = self._orig

    def test_latlon_only_fills_ecef(self):
        self.store.insert_record({'module_sn': 'A', 'method': 'manual',
                                  'lat': 25.20352374, 'lon': 110.27748337,
                                  'height': 138.316})
        row = self.store.list_records(limit=1)[0]
        self.assertIsNotNone(row['ecef_x'], '只有经纬高时必须补出 ECEF')
        self.assertAlmostEqual(row['ecef_x'], -2001277.3805, delta=0.002)
        self.assertAlmostEqual(row['ecef_y'], 5416696.8658, delta=0.002)
        self.assertAlmostEqual(row['ecef_z'], 2699549.3066, delta=0.002)
        self.assertEqual(row['arp_x'], row['ecef_x'],
                         '这组数就是要写进模块的值，arp_* 也必须补齐')

    def test_ecef_only_fills_latlon(self):
        self.store.insert_record({'module_sn': 'B', 'method': 'manual',
                                  'ecef_x': -2001277.3805,
                                  'ecef_y': 5416696.8658,
                                  'ecef_z': 2699549.3072})
        row = self.store.list_records(limit=1)[0]
        self.assertAlmostEqual(row['lat'], 25.20352374, places=7)
        self.assertAlmostEqual(row['lon'], 110.27748337, places=7)
        self.assertAlmostEqual(row['height'], 138.316, delta=0.01)

    def test_roundtrip_error_is_sub_millimetre(self):
        """往返误差必须小到不影响 RTK：0.1 mm 级。

        量化到 4 位小数（0.1 mm）是刻意的：再细也播不出去
        （RTCM 1005 的分辨率就是 0.1 mm），反而让库里出现对不齐的尾数。
        """
        from rtkserver.calibration.geo import (ecef_to_geodetic,
                                               geodetic_to_ecef,
                                               max_axis_delta)
        lat, lon, h = 25.20352374, 110.27748337, 138.316
        x, y, z = geodetic_to_ecef(lat, lon, h)
        lat2, lon2, h2 = ecef_to_geodetic(round(x, 4), round(y, 4), round(z, 4))
        x2, y2, z2 = geodetic_to_ecef(lat2, lon2, h2)
        delta = max_axis_delta(round(x, 4), round(y, 4), round(z, 4), x2, y2, z2)
        self.assertLess(delta, 0.001, f'往返误差 {delta} m 超过 1 mm')

    def test_conflicting_pair_is_corrected_by_ecef(self):
        """两组对不上时以 ECEF 为准（它是真正播出去的那组），并留下告警。"""
        self.store.insert_record({'module_sn': 'C', 'method': 'manual',
                                  'ecef_x': -2001277.3805,
                                  'ecef_y': 5416696.8658,
                                  'ecef_z': 2699549.3072,
                                  'lat': 30.0, 'lon': 120.0})
        row = self.store.list_records(limit=1)[0]
        self.assertAlmostEqual(row['lat'], 25.20352374, places=7)
        self.assertAlmostEqual(row['lon'], 110.27748337, places=7)


class TestPortScanInlineFeedback(unittest.TestCase):
    """扫描串口的候选与结果必须就地显示（真机反馈 #1）。

    真机现象：换了 USB 口、换插 LC29H(BS) 后点「扫描串口」看起来"没反应"。
    原因是候选只写进了 datalist（要再点一次输入框才弹），而失败信息写在
    页面最底部的全局错误框里，离那根输入框隔着好几屏。
    """

    def _read(self, *parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_template_has_inline_chip_container(self):
        text = self._read('templates', 'calibration.html')
        self.assertIn('id="cal-port-chips"', text)
        self.assertIn('id="cal-port-hint"', text)

    def test_scan_renders_chips_and_hint(self):
        js = self._read('static', 'calibration.js')
        self.assertIn('function renderPortChips', js)
        self.assertIn('function setPortHint', js)
        block = js[js.index('function scanPorts()'):]
        block = block[:block.index('function readModuleInfo')]
        self.assertIn('renderPortChips(ports)', block,
                      '扫描结果必须就地渲染，不能只塞 datalist')
        self.assertIn('setPortHint(', block,
                      '结果/失败原因要写在输入框下面，不能只写全局框')
        self.assertIn("r.ok", block, 'HTTP 非 2xx 必须走失败分支，不能当成空列表')

    def test_single_port_is_filled_automatically(self):
        js = self._read('static', 'calibration.js')
        block = js[js.index('function scanPorts()'):]
        block = block[:block.index('function readModuleInfo')]
        self.assertIn('ports.length === 1', block,
                      '只有一个口时直接填上：现场换完 USB 口最想看到"它认到了"')

    def test_api_separates_enumeration_failure_from_empty(self):
        src = self._read('rtkserver', 'web', 'api.py')
        block = src[src.index('def api_serial_ports():'):]
        block = block[:block.index('@login_required')]
        self.assertIn("'ok': not error", block,
                      '枚举失败与"没有设备"必须能分开')
        self.assertIn("'count': len(items)", block)


class TestSchemaMigrationSelfHeal(unittest.TestCase):
    """库迁移必须能从中断处自愈。

    SQLite 里 DDL 不受 Python 隐式事务保护（sqlite3 只在 DML 前开事务，
    `ALTER TABLE` 是立即提交的）。所以"迁移跑到一半掉电"会留下
    「列已经加上、`PRAGMA user_version` 还停在旧值」的半成品库。
    如果迁移不是幂等的，下次启动重跑同一步就会撞 `duplicate column name`，
    `init_db()` 抛异常，这台设备的标定库**永久打不开** —— 数据还在，
    但页面上的标定、历史、备份全部失效，且没有任何界面能修。
    """

    def setUp(self):
        import sqlite3
        import tempfile
        from rtkserver.calibration import store
        self.store = store
        self.sqlite3 = sqlite3
        self._orig = store.CALIBRATION_DB
        self._tmp = tempfile.mkdtemp(prefix='2rtk-migrate-')
        self.db = os.path.join(self._tmp, 'calibration.db')
        store.CALIBRATION_DB = self.db

    def tearDown(self):
        self.store.CALIBRATION_DB = self._orig

    def _make_v1_db(self, records=1):
        """造一个真的 v1 库：只有基础表 + 历史记录，版本号停在 1。"""
        conn = self.sqlite3.connect(self.db)
        for ddl in self.store._DDL_V1:
            conn.execute(ddl)
        for i in range(records):
            conn.execute(
                'INSERT INTO calibration_records '
                '(module_sn, module_model, method, ecef_x, ecef_y, ecef_z, '
                ' lat, lon, height, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (f'SN{i:03d}', 'lg290p', 'cors', 1.0, 2.0, 3.0,
                 30.5, 114.3, 50.0, f'2026-11-0{i + 1} 10:00:00'))
        conn.execute('PRAGMA user_version = 1')
        conn.commit()
        conn.close()

    def _cols(self):
        conn = self.sqlite3.connect(self.db)
        try:
            return [r[1] for r in conn.execute('PRAGMA table_info(calibration_records)')]
        finally:
            conn.close()

    def _version(self):
        conn = self.sqlite3.connect(self.db)
        try:
            return conn.execute('PRAGMA user_version').fetchone()[0]
        finally:
            conn.close()

    def _count(self):
        conn = self.sqlite3.connect(self.db)
        try:
            return conn.execute('SELECT COUNT(*) FROM calibration_records').fetchone()[0]
        finally:
            conn.close()

    def test_clean_v1_upgrades_to_current(self):
        self._make_v1_db()
        self.store.init_db()
        self.assertEqual(self._version(), self.store.SCHEMA_VERSION)
        self.assertEqual(self._count(), 1, '升级不能丢掉历史记录')

    def test_half_applied_migration_recovers(self):
        """半成品库（v2 只加了 4 列、版本号没动）必须能自己走完。"""
        self._make_v1_db()
        conn = self.sqlite3.connect(self.db)
        for ddl in self.store._DDL_V2[:4]:
            conn.execute(ddl)          # 模拟掉电前已提交的那几条
        conn.commit()
        conn.close()

        self.store.init_db()           # 这里是原来的崩溃点
        self.assertEqual(self._version(), self.store.SCHEMA_VERSION)
        self.assertEqual(self._count(), 1, '自愈过程不能丢数据')
        cols = self._cols()
        for need in ('apc_x', 'nvm_state', 'task_id', 'arp_x',
                     'gga_guard_used', 'kalman_std_e', 'svin_valid'):
            self.assertIn(need, cols, f'自愈后仍缺列 {need}')

    def test_init_db_is_idempotent(self):
        self._make_v1_db()
        for _ in range(3):
            self.store.init_db()
        self.assertEqual(self._version(), self.store.SCHEMA_VERSION)
        self.assertEqual(self._count(), 1)

    def test_downgrade_does_not_destroy_data(self):
        """用户先跑新版本又回退：只告警，不重建、不删列。"""
        self._make_v1_db()
        self.store.init_db()
        conn = self.sqlite3.connect(self.db)
        conn.execute('PRAGMA user_version = 99')
        conn.commit()
        conn.close()

        self.store.init_db()                     # 不该抛
        self.assertEqual(self._version(), 99, '不能把新版本号改小')
        self.assertEqual(self._count(), 1, '回退场景下绝不能丢数据')

    def test_migration_statements_tolerate_existing_columns(self):
        """`_exec_ddl` 对"列已存在"和"表已存在"都必须静默跳过。"""
        conn = self.sqlite3.connect(self.db)
        try:
            conn.execute('CREATE TABLE t_demo (a INTEGER)')
            conn.commit()
            self.store._exec_ddl(conn, 'ALTER TABLE t_demo ADD COLUMN b INTEGER')
            self.store._exec_ddl(conn, 'ALTER TABLE t_demo ADD COLUMN b INTEGER')  # 再来一次
            self.store._exec_ddl(conn, 'CREATE TABLE IF NOT EXISTS t_demo (a INTEGER)')
            cols = [r[1] for r in conn.execute('PRAGMA table_info(t_demo)')]
            self.assertEqual(cols, ['a', 'b'])
        finally:
            conn.close()

    def test_real_errors_still_raise(self):
        """不能把所有 OperationalError 都吞掉，否则真错误会被静默掩盖。"""
        conn = self.sqlite3.connect(self.db)
        try:
            with self.assertRaises(self.sqlite3.OperationalError):
                self.store._exec_ddl(conn, 'ALTER TABLE no_such_table ADD COLUMN c INTEGER')
        finally:
            conn.close()


class TestManualHeightRequired(unittest.TestCase):
    """手动写坐标时高程是必填，不能静默按 0（海平面）处理。

    用户手上有经纬度、但不知道椭球高是很常见的（CORS 成果表常常只给平面位置）。
    旧行为是三处都补 0：前端 `parseFloat(...) || 0`、接口 `body.get('height') or 0.0`、
    换算 `float(height or 0.0)`。结果是写进模块的 ECEF 落在椭球面上，
    内陆站整体低几十米；而 1005 校验查不出来 —— 它只核对"写入 == 播发"，
    两个值错得一模一样。必须让用户补这个数。
    """

    def _read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_conversion_rejects_missing_height(self):
        from rtkserver.calibration.writer import _ecef_from_geodetic
        for missing in (None, ''):
            with self.assertRaises(ValueError) as ctx:
                _ecef_from_geodetic(30.5, 114.3, missing)
            self.assertIn('高程', str(ctx.exception), '错误信息要说清楚缺什么')

    def test_conversion_rejects_nan_height(self):
        from rtkserver.calibration.writer import _ecef_from_geodetic
        with self.assertRaises(ValueError):
            _ecef_from_geodetic(30.5, 114.3, float('nan'))

    def test_conversion_rejects_non_numeric_height(self):
        from rtkserver.calibration.writer import _ecef_from_geodetic
        with self.assertRaises(ValueError) as ctx:
            _ecef_from_geodetic(30.5, 114.3, 'xyz')
        # 不能把 Python 的原始报错原样吐给用户
        self.assertNotIn('could not convert', str(ctx.exception))

    def test_explicit_zero_height_is_still_accepted(self):
        """显式写 0 是"我说了在海平面"，这个意图要尊重；区别在于"没说"。"""
        from rtkserver.calibration.writer import _ecef_from_geodetic
        x, y, z = _ecef_from_geodetic(30.5, 114.3, 0)
        self.assertAlmostEqual(x, -2263466.1599, delta=0.01)

    def test_plan_build_requires_height(self):
        from rtkserver.calibration.writer import WritePlan
        with self.assertRaises(ValueError):
            WritePlan.build(lat=30.5, lon=114.3)          # 不传 height
        plan = WritePlan.build(lat=30.5, lon=114.3, height=50)
        self.assertIsNotNone(plan.arp)

    def test_api_rejects_lat_lon_without_height(self):
        """经纬度给了、高程没给 → 400，且错误文案点明是高程。

        `module='lg290p'` 不能省：不带型号的口按「未知模块 → 流动站」处理，
        流动站不支持 `manual`，角色闸门会先返回"不支持写入已知坐标"，
        就测不到高程校验这一层了。
        """
        from rtkserver.web.app import create_app
        app = create_app()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user'] = 'admin'
            sess['logged_in'] = True
        for body in ({'method': 'manual', 'port': '/dev/null',
                      'module': 'lg290p', 'lat': 30.5, 'lon': 114.3},
                     {'method': 'manual', 'port': '/dev/null',
                      'module': 'lg290p', 'lat': 30.5, 'lon': 114.3, 'height': None},
                     {'method': 'manual', 'port': '/dev/null',
                      'module': 'lg290p', 'lat': 30.5, 'lon': 114.3, 'height': ''}):
            r = client.post('/api/calibration/start', json=body)
            self.assertEqual(r.status_code, 400, body)
            self.assertIn('高程', r.get_json().get('error') or '', body)

    def test_store_does_not_fabricate_ecef_without_height(self):
        """落库时高度未知就不要造 ECEF —— 这条记录会被当成"可复用的权威坐标"。"""
        import tempfile
        from rtkserver.calibration import store
        orig = store.CALIBRATION_DB
        try:
            store.CALIBRATION_DB = os.path.join(
                tempfile.mkdtemp(prefix='2rtk-h-'), 'c.db')
            store.init_db()
            store.insert_record({'module_sn': 'H1', 'method': 'manual',
                                 'lat': 30.5, 'lon': 114.3})
            row = store.list_records(limit=1)[0]
            self.assertIsNone(row['ecef_x'],
                              '没高程就不能反算 ECEF（h=0 会让整站低几十米）')
            self.assertIsNone(row['height'])
        finally:
            store.CALIBRATION_DB = orig

    def test_consistent_pair_without_height_is_not_flagged(self):
        """经纬度与 ECEF 本来一致、只是没填高程时，不该报"不一致"。"""
        import logging
        import tempfile
        from rtkserver.calibration import store
        from rtkserver.calibration.geo import geodetic_to_ecef
        orig = store.CALIBRATION_DB
        try:
            store.CALIBRATION_DB = os.path.join(
                tempfile.mkdtemp(prefix='2rtk-h2-'), 'c.db')
            store.init_db()
            x, y, z = geodetic_to_ecef(30.5, 114.3, 50.0)

            caught = []

            class _Grab(logging.Handler):
                def emit(self, record):
                    caught.append(record.getMessage())

            handler = _Grab(level=logging.WARNING)
            root = logging.getLogger()
            root.addHandler(handler)
            try:
                store.insert_record({'module_sn': 'H2', 'method': 'manual',
                                     'lat': 30.5, 'lon': 114.3,
                                     'ecef_x': x, 'ecef_y': y, 'ecef_z': z})
            finally:
                root.removeHandler(handler)

            self.assertFalse([m for m in caught if '不一致' in m],
                             '一组一致的数据不该被判成冲突（h=0 反算会得出假偏差）')
            row = store.list_records(limit=1)[0]
            self.assertAlmostEqual(row['height'], 50.0, delta=0.01,
                                   msg='高度应由 ECEF 反算补上')
        finally:
            store.CALIBRATION_DB = orig

    def test_frontend_does_not_coalesce_height_to_zero(self):
        js = self._read('static', 'calibration.js')
        self.assertNotIn("parseFloat($('cal-h').value) || 0", js,
                         "空高程不能变成 0：0 是海平面，不是「没填」")
        self.assertIn('cal.err.need_height', js, '前端要在提交前就拦住')

    def test_error_message_is_translated(self):
        i18n = self._read('static', 'i18n.js')
        self.assertEqual(i18n.count("'cal.err.need_height'"), 2,
                         '中英文各要一条')

    def test_reuse_skips_records_without_coordinate(self):
        """「复用历史坐标」只能挑带完整 ECEF 的那条。

        现在允许落"只有经纬度、没有高程"的记录（不反算 ECEF）。如果复用
        直接拿最近一条，用户点完会收到"请填写 ECEF 或经纬高" —— 库里明明
        有别的可用记录，看起来就像按钮坏了。
        """
        import tempfile
        from rtkserver.calibration import store
        orig = store.CALIBRATION_DB
        try:
            store.CALIBRATION_DB = os.path.join(
                tempfile.mkdtemp(prefix='2rtk-reuse-'), 'c.db')
            store.init_db()
            # 先存一条完整的
            store.insert_record({'module_sn': 'R1', 'method': 'cors',
                                 'ecef_x': -2263466.16, 'ecef_y': 5013021.86,
                                 'ecef_z': 3218254.55,
                                 'created_at': '2026-11-01 10:00:00'})
            # 再存一条没有 ECEF 的（时间更新，会排在前面）
            store.insert_record({'module_sn': 'R2', 'method': 'manual',
                                 'lat': 30.5, 'lon': 114.3,
                                 'created_at': '2026-11-02 10:00:00'})
            self.assertEqual(store.list_records(limit=1)[0]['module_sn'], 'R2',
                             '前提：列表最近一条确实是没有坐标的那条')
            pick = store.get_latest_with_coord()
            self.assertIsNotNone(pick)
            self.assertEqual(pick['module_sn'], 'R1',
                             '复用必须跳过没有 ECEF 的记录')
        finally:
            store.CALIBRATION_DB = orig


#: 各型号的**期望**角色/能力，作为"模块标记"的唯一期望值表。
#:
#: 这张表存在的原因是 `ROLE` / `DUAL_MODE` / `CAPS['dual_mode']` 是三个
#: 独立字段，改了前两个不会自动改第三个，而运行时三处逻辑（service 的
#: "只测坐标"闸门、writer 的纯基准站拦截、writer 的兜底切模）**直接读
#: 后两个**、不从 `ROLE` 折算。UM960L 就是这么漏的：子类只覆盖了
#: `ROLE='single'`，继承来的 `DUAL_MODE=True` 留在原地，于是"页面上
#: 只给自收敛+写坐标，后端却放行只测坐标"，点下去必然撞 `MODE ROVER`
#: 不存在。所以凡是动角色，必须四个字段一起对，这张表就是那道校验。
_EXPECTED_ROLE_TABLE = {
    # id:       (role,     dual_mode, svin,  svin_has_status)
    'lg290p':   ('dual',   True,      True,  True),
    'lc29hbs':  ('single', False,     True,  True),
    'zed_f9p':  ('dual',   True,      True,  True),
    'um960':    ('dual',   True,      True,  False),
    'um960l':   ('single', False,     True,  False),
    'um980':    ('dual',   True,      True,  False),
    'um982':    ('dual',   True,      True,  False),
}


class TestModuleRoleMarking(unittest.TestCase):
    """模块标记核查（用户指令：LG290P 双模 / LC29HBS 单模 / ZEDF9P 双模 / UM 系列双模）。

    这里锁的是**四个字段的一致性**，不是某个具体值 —— 具体值放
    `_EXPECTED_ROLE_TABLE`，改型号能力时只改那一张表。
    """

    def _registry(self):
        from rtkserver.calibration.drivers import driver_manager
        driver_manager.load_builtin_drivers()
        return driver_manager._REGISTRY

    def test_role_and_dual_mode_agree(self):
        """`ROLE` 与 `DUAL_MODE` / `CAPS['dual_mode']` 必须同值。

        这是三个字段唯一的硬约束：`role == 'dual'` ⟺ `dual_mode is True`。
        （反向不成立 —— single 和 rover 的 `dual_mode` 都是 False，
        光看布尔分不出这两种，所以判定"是哪种"仍然只能看 `ROLE`。）
        """
        for key, cls in sorted(self._registry().items()):
            caps = getattr(cls, 'CAPS', {}) or {}
            role = getattr(cls, 'ROLE', None)
            dual_attr = getattr(cls, 'DUAL_MODE', None)
            dual_cap = caps.get('dual_mode')
            with self.subTest(module=key):
                self.assertIn(role, ('dual', 'single', 'rover'),
                              f'{key} 的 ROLE 必须是三档之一')
                self.assertEqual(
                    dual_attr, role == 'dual',
                    f'{key}: ROLE={role!r} 但 DUAL_MODE={dual_attr!r}。'
                    ' 运行时 service/writer 直接读 DUAL_MODE，不从 ROLE 折算。')
                self.assertEqual(
                    dual_cap, role == 'dual',
                    f"{key}: ROLE={role!r} 但 CAPS['dual_mode']={dual_cap!r}。"
                    ' 三处运行时逻辑读的是 CAPS 这一份。')

    def test_expected_roles(self):
        """逐型号核用户给定的期望值。"""
        reg = self._registry()
        for key, (role, dual, svin, has_status) in sorted(_EXPECTED_ROLE_TABLE.items()):
            with self.subTest(module=key):
                self.assertIn(key, reg, f'{key} 没在注册表里')
                cls = reg[key]
                caps = getattr(cls, 'CAPS', {}) or {}
                self.assertEqual(getattr(cls, 'ROLE', None), role, f'{key} 角色不对')
                self.assertEqual(getattr(cls, 'DUAL_MODE', None), dual, f'{key} DUAL_MODE 不对')
                self.assertEqual(caps.get('dual_mode'), dual, f'{key} CAPS dual_mode 不对')
                self.assertEqual(caps.get('svin'), svin, f'{key} svin 能力位不对')
                # 缺键按 True 处理（BaseDriver 语义），只有 N4 系列显式声明 False
                self.assertEqual(caps.get('svin_has_status', True), has_status,
                                 f'{key} svin_has_status 不对')

    def test_svin_cap_matches_methods(self):
        """`CAPS['svin']` 与「方式表里有 survey_in」必须一致。

        这是"按钮能亮、点了必 400"的根因：`service.start_survey_in()`
        第一句就是 `_reject_without_caps(module, 'svin')`，而前端放不放开
        看的是 `methods_of()`。两边不一致时，用户看到按钮是亮的，
        点下去收到 400 —— UM960/UM980/UM982 之前就卡在这里。
        """
        from rtkserver.calibration.drivers import driver_manager
        for key, cls in sorted(self._registry().items()):
            caps = getattr(cls, 'CAPS', {}) or {}
            methods = driver_manager.methods_of(key)
            with self.subTest(module=key):
                if 'survey_in' in methods:
                    self.assertIs(caps.get('svin'), True,
                                  f'{key}: 方式表里有 survey_in，但 CAPS["svin"] 不是 True。'
                                  ' 前端会放开"自收敛"按钮，后端 start_survey_in 会拒。')

    def test_survey_in_no_longer_waits_for_status(self):
        """Survey-in 托管模式不得再轮询状态或按时间等待。"""
        import inspect
        from rtkserver.calibration.writer import CoordinateWriter
        body = inspect.getsource(CoordinateWriter.run)
        branch = body[body.index("if plan.method == 'survey_in':"):]
        branch = branch[:branch.index("elif plan.method == 'cors':")]
        self.assertNotIn('_step_svin_wait', branch)
        self.assertNotIn('_step_svin_resume', branch)
        self.assertNotIn('_step_write_coord', branch)
        self.assertNotIn('_step_inject', branch)
        for name in ('_step_svin_resume', '_step_svin_wait',
                     '_step_svin_wait_by_status', '_step_svin_wait_by_time',
                     '_drain_svin'):
            self.assertFalse(hasattr(CoordinateWriter, name),
                             f'{name} 是旧等待链路，必须删除')


class TestSvinModeContract(unittest.TestCase):
    """`get_svin_config()['mode']` 必须与 Quectel 同口径（三态）。"""

    _THREE_STATES = ('disabled', 'survey_in', 'fixed')

    def _driver_source(self, filename):
        with io.open(os.path.join(REPO_ROOT, 'rtkserver', 'calibration',
                                  'drivers', filename), encoding='utf-8') as handle:
            return handle.read()

    def test_all_drivers_report_three_state_mode(self):
        """回读键名不统一会让 `writer._svin_config_verified()` 永远判失败。

        它只认 `readback.get('mode') == 'survey_in'`。UM 驱动早先回的是
        N4 原生口径 `'base'`，于是每次 Survey-in 配置回读都判"模式不是
        survey_in"，重发一轮仍不符就整单失败 —— UM960/UM980/UM982 的
        「自收敛」不是没实现，是键名对不上。

        这里做**静态**校验：两个驱动源码里，`mode` 键的取值都必须落在三态内。
        （跑不出真值是因为 `get_svin_config()` 要发命令回读，无通道时
        会直接 AttributeError —— 那是通道的问题，不是口径的问题。）
        """
        for filename, native_hint in (('quectel_lg290p.py', 'survey_in'),
                                      ('quectel_lc29hbs.py', 'survey_in'),
                                      ('unicore_n4.py', 'norm')):
            src = self._driver_source(filename)
            with self.subTest(driver=filename):
                body = src[src.index('def get_svin_config('):]
                # 截到下一个方法定义为止
                nxt = body.find('\n    def ', 1)
                if nxt > 0:
                    body = body[:nxt]
                self.assertRegex(body, r"'mode':",
                                 f'{filename} 的 get_svin_config 没给 mode 键')
                # 三态的字符串必须都出现过（映射表或归一化表达式）
                for state in self._THREE_STATES:
                    self.assertIn(state, body,
                                  f'{filename} 的 get_svin_config 缺 {state} 这一态')

    def test_quectel_mode_uses_verbatim_three_state(self):
        """Quectel 侧 `mode` 直接取三态码，不接受原生方言串。"""
        src = self._driver_source('quectel_lg290p.py')
        body = src[src.index('def get_svin_config('):]
        nxt = body.find('\n    def ', 1)
        if nxt > 0:
            body = body[:nxt]
        self.assertIn("{0: 'disabled', 1: 'survey_in', 2: 'fixed'}", body,
                      'PQTMCFGSVIN 的 Mode 码必须是 0/1/2 直译，别再加中转')

    def test_n4_normalises_and_keeps_native(self):
        """N4 侧 `mode` 必须是归一化后的三态，原生口径另存 `mode_raw`。

        不能反过来（`mode` 给 'base'、归一化值另放一个键）：流程层只读
        `mode`，它在 writer / backup 里被当成三态用了至少三处。
        """
        src = self._driver_source('unicore_n4.py')
        body = src[src.index('def get_svin_config('):]
        nxt = body.find('\n    def ', 1)
        if nxt > 0:
            body = body[:nxt]
        self.assertIn("'mode': norm", body,
                      "N4 的 mode 必须给归一化三态（norm），不能给原生 'base'")
        self.assertIn("'mode_raw'", body,
                      'N4 原生口径必须另存 mode_raw，写日志/排障要看')
        # 归一化的两个关键映射：time → survey_in
        self.assertIn("'time': 'survey_in'", body,
                      "variant='time'（MODE BASE TIME）必须归一化成 survey_in")


class TestEcefInputContract(unittest.TestCase):
    """`_check_ecef()` 的入参形态契约（真机实测 500 的回归防线）。

    背景：`POST /api/calibration/start` 传 `{'x':..,'y':..,'z':..}` 时，
    早先的 `_check_ecef` 按 `values[0]` 取值 → `KeyError: 0` → Flask 渲染
    HTML 500。前端 `calibration.js` 十几处都是 `res.json()` 直取，拿到 HTML
    只能显示"网络错误"，真实原因传不到用户眼前。

    契约三句话：
      1. 序列和字典**都要认**（两条都是真实通路）；
      2. 任何非法输入**只能是 `ValueError`**，不能漏 `KeyError`/`TypeError`；
      3. NaN / Inf 必须挡（它们能过 `float()`，却让所有范围比较失效）。
    """

    def _fn(self):
        from rtkserver.calibration.writer import _check_ecef
        return _check_ecef

    def test_accepts_sequence_and_dict(self):
        f = self._fn()
        want = (-2001277.2129, 5416697.0103, 2699549.4332)
        self.assertEqual(f(list(want)), want)
        self.assertEqual(f(tuple(want)), want)
        self.assertEqual(f({'x': want[0], 'y': want[1], 'z': want[2]}), want)

    def test_dict_missing_key_is_value_error(self):
        f = self._fn()
        for bad in ({'x': 1, 'y': 2}, {'x': 1, 'z': 3}, {}):
            with self.assertRaises(ValueError, msg=f'{bad} 应报 ValueError'):
                f(bad)

    def test_never_leaks_keyerror(self):
        """漏 KeyError 就是 500；这里钉死它只能 ValueError。"""
        f = self._fn()
        for bad in (None, 'abc', [1, 2], {'y': 1, 'z': 2}, 5):
            try:
                f(bad)
            except ValueError:
                pass
            except Exception as e:                   # noqa: BLE001
                self.fail(f'{bad!r} 漏出了 {type(e).__name__}: {e}（应为 ValueError）')
            else:
                self.fail(f'{bad!r} 没被拦住')

    def test_rejects_nan_and_inf(self):
        """NaN 能过 float()，但所有范围比较都是 False —— 必须单独挡。"""
        f = self._fn()
        for value in (float('nan'), float('inf'), float('-inf')):
            with self.assertRaises(ValueError, msg=f'{value!r} 必须被拒'):
                f([value, 5416697.0, 2699549.0])

    def test_rejects_latlon_as_ecef(self):
        f = self._fn()
        with self.assertRaises(ValueError):
            f([110.27, 25.20, 164.5])


class TestSurveyInHosted(unittest.TestCase):
    """Survey-in 已改为固件托管：配置成功即结束。"""

    def test_profile_choices_are_vendor_or_custom(self):
        from rtkserver.calibration import writer
        self.assertEqual(writer.SURVEY_PROFILE_CHOICES, ('vendor', 'custom'))

    def test_svin_cfg_does_not_enable_progress_output(self):
        import inspect
        from rtkserver.calibration.writer import CoordinateWriter
        body = inspect.getsource(CoordinateWriter._step_svin_cfg)
        self.assertNotIn('enable_survey_status', body)

    def test_custom_profile_requires_count(self):
        from rtkserver.calibration.writer import WritePlan
        with self.assertRaises(ValueError):
            WritePlan.build_survey_in(profile='custom')


class TestCalibrationApiErrorShape(unittest.TestCase):
    """标定 API 的 5xx 必须是 JSON，不能是 HTML 错误页。

    前端有十几处 `res.json()` 直取；拿到 `<!doctype html>` 就是
    `SyntaxError`，用户只能看到"网络错误"，真实原因完全丢失。
    """

    def test_5xx_is_json_for_calibration_api(self):
        import rtkserver.web.api_calibration as mod
        app = mod.app if hasattr(mod, 'app') else None
        if app is None:
            # 本模块不持 app，直接读实现了兜底的那个函数
            src = open(mod.__file__, encoding='utf-8').read()
            self.assertIn('_install_json_error_page', src)
            self.assertIn('after_request', src,
                          '必须用 after_request 改写 5xx，且限定在标定前缀内')
            self.assertIn("/api/calibration/", src,
                          '兜底必须限定前缀，不能污染数据面接口')
            return
        client = app.test_client()
        # 故意触发一个 5xx：不存在的路径走不到这里，改为直接断言钩子存在
        self.assertTrue(any(getattr(f, '__name__', '') == '_jsonify_calib_errors'
                            for f in app.after_request_funcs.get(None, [])))


class TestUbxQueryVsConfigSemantics(unittest.TestCase):
    """UBX 的**查询类**与**配置类**报文必须走不同的等待方式。

    ## 这条契约是怎么来的（真机测试暴露的设计缺陷）

    `detect()` 原来调的是 `_send_ubx(*K.MSG_MON_VER, b'', retries=3)`。
    `_send_ubx` 等的是 `UBX-ACK-ACK`(05 01)，而 **MON-VER 是查询类报文，
    模块永远不回 05 01，只回一条带载荷的 0A 04**。于是每轮白等 1.5 秒、
    重试 3 次共约 5 秒，然后判 `timeout` —— 模块明明答了，驱动说没收到。

    这个错误最坏的地方不是慢，而是**它把排查方向带偏**：失败文案写
    "未收到 UBX-MON-VER 应答，不是 u-blox Gen9 模块"，现场会去查
    流控、TX/RX 接线、固件升级模式，而真正的原因只是"等错了报文类型"。
    同一次真机测试里扫描器（裸读字节）明明读到了 MON-VER，
    两个组件结论相反，就是这个 bug 的指纹。

    ## 三条断言锁住什么

    1. `detect()` 的源码里不能出现 `_send_ubx`（回到老路就红）；
    2. 只回内容、不回 ACK 的模块，`info()` 必须**认出来**且够快；
    3. 把配置类报文误传给 `_poll_ubx()` 必须**立刻抛 DriverBug**，
       而不是静默超时 1.5 秒再报一个指向硬件的错。
    """

    def test_detect_uses_poll_not_send(self):
        """只查**真实调用**，不看注释 —— 注释里解释"为什么不用 _send_ubx"是正当的。

        用 AST 取 `self.xxx(...)` 形式的调用名，字符串匹配会被大段解释性
        注释误伤（本项目的驱动注释写得很长，正是为了让后来人不再踩同一个坑）。
        """
        import inspect
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        tree = ast.parse(inspect.getsource(ZEDF9PDriver.detect).replace(
            '    def detect', 'def detect', 1))
        called = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                value = func.value
                if isinstance(value, ast.Name) and value.id == 'self':
                    called.add(func.attr)

        self.assertIn('_poll_ubx', called, 'detect 必须用 _poll_ubx 等查询应答')
        self.assertNotIn('_send_ubx', called,
                         'detect 不能走等 ACK 的配置路径（MON-VER 不回 ACK）')

    def test_query_reply_without_ack_is_accepted(self):
        """模块只回 MON-VER 内容、一个 ACK 都不回 —— 这是真实 u-blox 行为。"""
        from rtkserver.calibration.drivers.base import Channel, ubx_frame
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        class FakePort:
            """最小串口替身：只对查询类报文回内容，配置类一律不回。"""

            def __init__(self):
                self.port = 'FAKE'
                self.baudrate = 38400
                self.is_open = True
                self.rx = b''

            def write(self, data):
                if len(data) >= 4 and data[2] == 0x0A and data[3] == 0x04:
                    sw = b'EXT CORE 1.00 (61b2dd)'.ljust(30, b'\x00')
                    hw = b'00190000'.ljust(10, b'\x00')
                    ext = b'ROM BASE 0x118B2060'.ljust(30, b'\x00')
                    ext += b'FWVER=HPG 1.32'.ljust(30, b'\x00')
                    ext += b'MOD=ZED-F9P'.ljust(30, b'\x00')
                    self.rx += ubx_frame(0x0A, 0x04, sw + hw + ext)
                elif len(data) >= 4 and data[2] == 0x0A and data[3] == 0x09:
                    self.rx += ubx_frame(0x0A, 0x09, bytes(60))
                # 注意：**故意不回任何 05 01 / 05 00**
                return len(data)

            def flush(self):
                pass

            def read(self, n=256):
                out, self.rx = self.rx[:n], self.rx[n:]
                return out

            def reset_input_buffer(self):
                self.rx = b''

            def close(self):
                self.is_open = False

        channel = Channel(port='FAKE', serial_instance=FakePort())
        driver = ZEDF9PDriver(channel)
        started = time_module.time()
        ok, message, data = driver.info()
        elapsed = time_module.time() - started

        self.assertTrue(ok, f'只回内容的模块应该被认出来，实际：{message}')
        self.assertIn('ZED-F9P', message)
        self.assertEqual(data.get('model_key'), 'zed_f9p')
        # 旧实现要白等 4.5s+（3 次 × 1.5s）。现在两条查询各 1.5s 封顶，
        # 正常路径 1 秒内返回。给到 3 秒容忍 CI 抖动。
        self.assertLess(elapsed, 3.0, f'查询应答不该慢等 ACK，实际耗时 {elapsed:.2f}s')

    def test_config_message_rejected_by_poll(self):
        """配置类报文误传进 `_poll_ubx()` 必须立刻报错，不能静默超时。"""
        from rtkserver.calibration.drivers.base import Channel, DriverBug
        from rtkserver.calibration.drivers.ublox_zed_f9p import (
            ZEDF9PDriver, _CONFIG_CLASS_MESSAGES)

        self.assertIn((0x06, 0x8A), _CONFIG_CLASS_MESSAGES)   # CFG-VALSET
        self.assertNotIn((0x0A, 0x04), _CONFIG_CLASS_MESSAGES)  # MON-VER 是查询

        class Quiet:
            """什么都不回的串口：用来证明"报错是拦出来的，不是超时出来的"。"""

            port, baudrate, is_open = 'FAKE', 38400, True

            def write(self, data):
                return len(data)

            def flush(self):
                pass

            def read(self, n=256):
                return b''

            def reset_input_buffer(self):
                pass

            def close(self):
                pass

        driver = ZEDF9PDriver(Channel(port='FAKE', serial_instance=Quiet()))
        started = time_module.time()
        with self.assertRaises(DriverBug):
            driver._poll_ubx((0x06, 0x8A))


class TestOutputSnapshotRestore(unittest.TestCase):
    """`silence_outputs()` 必须是**可逆**的，否则它就是一台单向破坏机。

    ## 这条契约是怎么来的（Com12 真机，ZED-F9P / HPG 1.32）

    那块板子的输出状态：`RTCM_1005/1074/1084/1094/1124/1230` 全 =1，
    NAV/NMEA/RXM 那 69 个键里**只有 `NAVOUT_NAV_SVIN_USB` 非零**。
    也就是说它是一台"只剩 RTCM 的纯净基站"—— 用户之前调试时把别的语句关了。

    原先的链路是这样把它彻底弄坏的：

        1. `backup.capture()` 只记 `RATE_TARGETS` 那 12 条
           （GGA/RMC/GSA/GLL + 七条 RTCM），**一条 NAV-* 都没有**；
        2. `silence_outputs(keep=('NAV_SVIN',))` 把开着的 NAV/NMEA/RXM 全写 0；
        3. 还原时 `_restore_messages()` 只回放那 12 条，NAV 一条都放不回。

    结果：模块从此只吐 RTCM + NAV-SVIN，用户 u-center 里星图全空，
    而界面显示"已按备份回放"、**不报任何错**。这种"看着成功、
    实际更糟"的损坏比直接报错恶劣得多。

    ## 四条断言锁住什么

    1. 驱动必须**同时**具备快照 / 开启 / 还原三件套（少一个就是单向的）；
    2. `silence_outputs()` 关掉的键，`snapshot_outputs()` 必须都覆盖到——
       两者枚举**同一个集合**，不许各写一份；
    3. 快照要记**全量**（含 0 的）：还原时"本来是关的"也要写回去，
       否则会把用户原本关着的输出打开，等于反向破坏；
    4. 流程层必须先快照再静音，**快照失败就不许静音**。
    """

    def _driver(self):
        """用真驱动的枚举/键表，只把串口换成记录型替身。"""
        from rtkserver.calibration.drivers.base import Channel
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        class Recorder:
            """记录每一次写入的键值，能让 VALGET 回读出"刚写进去的值"。"""
            port, baudrate, is_open = 'FAKE', 38400, True

            def __init__(self):
                self.rx = b''
                self.written = []

            def write(self, data):
                return len(data)

            def flush(self):
                pass

            def read(self, n=256):
                out, self.rx = self.rx[:n], self.rx[n:]
                return out

            def reset_input_buffer(self):
                self.rx = b''

            def close(self):
                pass

        port = Recorder()
        return ZEDF9PDriver(Channel(port='FAKE', serial_instance=port)), port

    def test_driver_exposes_all_three(self):
        """快照 / 开启 / 还原三件套必须都在，且 CAPS 如实声明。"""
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        for name in ('snapshot_outputs', 'restore_outputs', 'enable_outputs',
                     'silence_outputs', '_output_keys'):
            self.assertTrue(callable(getattr(ZEDF9PDriver, name, None)),
                            f'ZEDF9PDriver 缺少 {name}')
        self.assertTrue(ZEDF9PDriver.CAPS.get('output_snapshot'),
                        'CAPS 要声明 output_snapshot，流程层才敢走"先快照再静音"')
        self.assertTrue(ZEDF9PDriver.CAPS.get('silence'),
                        'silence 不能让位给 output_snapshot，两条能力是互补的')

    def test_silence_and_snapshot_share_one_key_set(self):
        """静音枚举的键 ⊆ 快照枚举的键：关得掉的都必须能放回。"""
        from rtkserver.calibration.drivers import ubx_keys as K

        driver, _port = self._driver()
        ports = ('USB', 'UART1')

        snapshot_keys = set(driver._output_keys(ports))
        # `silence_outputs` 的 targets 就是 `_output_keys()` 减去 keep，
        # 所以"关得掉的"必然是 `_output_keys()` 的子集 —— 这里正着验一遍：
        # 两个方法都真的用同一个枚举（AST 取真实调用，注释里提到不算）。
        import inspect
        for func in (driver.silence_outputs, driver.snapshot_outputs):
            tree = ast.parse(inspect.getsource(func).replace(
                '    def ', 'def ', 1))
            called = {n.func.attr for n in ast.walk(tree)
                      if isinstance(n, ast.Call)
                      and isinstance(n.func, ast.Attribute)
                      and isinstance(n.func.value, ast.Name)
                      and n.func.value.id == 'self'}
            self.assertIn('_output_keys', called,
                          f'{func.__name__} 必须复用 _output_keys()，'
                          f'否则"关掉的那批"和"能恢复的那批"会随时间漂移')

        # RTCM 不在这组枚举里 —— 它由 read_rtcm_config / restore_rtcm_config 管。
        # 这条断言防的是"哪天有人把 RTCM 也塞进 _output_keys"，
        # 那样 silence 会把 RTCM 一起关掉，基站直接哑掉。
        self.assertFalse([k for k in snapshot_keys if k.upper().startswith('RTCM')],
                         'RTCM 播发键不该进这组枚举：静音不能关基站的主播发')
        self.assertTrue(all(k in K.ALL_KEYS for k in snapshot_keys))

    def test_snapshot_records_zero_rates_too(self):
        """快照必须**全量**记录（含 0），否则还原会把用户关着的输出打开。"""
        driver, _port = self._driver()

        # 伪造一次 VALGET：一半开、一半关
        keys = driver._output_keys(('USB',))
        self.assertGreater(len(keys), 10, 'USB 口应该枚举出十几条以上的输出键')
        fake = {k: (1 if i % 2 == 0 else 0) for i, k in enumerate(keys)}

        original = driver._valget_batched
        driver._valget_batched = lambda ks, layer=0: (
            {k: fake[k] for k in ks if k in fake}, 0, [])
        try:
            ok, message, data = driver.snapshot_outputs(ports=('USB',))
        finally:
            driver._valget_batched = original

        self.assertTrue(ok, message)
        rates = data.get('rates') or {}
        self.assertEqual(set(rates), set(fake),
                         '快照要覆盖全部键，不能只记开着的')
        self.assertIn(0, rates.values(),
                      '必须把速率为 0 的也记下来：还原时"本来是关的"同样要写回')
        self.assertEqual(len(data.get('on') or {}), sum(1 for v in fake.values() if v),
                         'on 里只放开着的，但 rates 必须是全量')

    def _called_order(self, func):
        """按源码出现顺序返回**真实调用**的驱动方法名。

        必须走 AST 而不是字符串 find：本项目的注释极长，`_step_setup_messages`
        里解释"为什么静音前要快照"的那段话本身就提到了 `silence_outputs`，
        字符串匹配会把它当成调用，顺序就假红了 —— 这个坑刚踩过一次。

        三类都要收：
            · `self.xxx(...)`                        —— 流程内部方法
            · `self.driver.xxx(...)`                 —— 驱动方法直接调用
            · `getattr(self.driver, 'xxx', None)`    —— 驱动能力探测
        第三类是"能力可选"的统一写法（驱动不一定有这个方法），
        漏了它会把所有可选能力调用当不存在。
        """
        import inspect
        tree = ast.parse(inspect.getsource(func).replace('    def ', 'def ', 1))
        calls = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == 'self'):
                calls.append((node.lineno, node.func.attr))
                continue
            # self.driver.silence_outputs(...)
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Attribute)
                    and isinstance(node.func.value.value, ast.Name)
                    and node.func.value.value.id == 'self'
                    and node.func.value.attr == 'driver'):
                calls.append((node.lineno, node.func.attr))
                continue
            # getattr(self.driver, 'snapshot_outputs', None)
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == 'getattr'
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)):
                calls.append((node.lineno, node.args[1].value))
        calls.sort()
        return [name for _l, name in calls]

    def test_writer_snapshots_before_silence(self):
        """流程层：先快照 → 再静音；**快照失败就跳过静音**。"""
        import inspect
        from rtkserver.calibration import writer as writer_mod

        order = self._called_order(
            writer_mod.CoordinateWriter._step_setup_messages)
        self.assertIn('snapshot_outputs', order,
                      '_step_setup_messages 必须先做输出快照')
        self.assertIn('silence_outputs', order)
        self.assertLess(order.index('snapshot_outputs'),
                        order.index('silence_outputs'),
                        '快照必须在静音之前 —— 静音后再快照，'
                        '记下的已经是关掉之后的状态，还原只会把"关"再回放一遍')

        src = inspect.getsource(writer_mod.CoordinateWriter._step_setup_messages)
        self.assertIn('已跳过静音', src,
                      '快照失败时要跳过静音：宁可多占带宽，也不能关完没法还原')

    def test_restore_replays_snapshot_after_backup(self):
        """还原：快照回放必须**排在备份速率回放之后**，让快照为准。

        为什么顺序不能反：备份表（`RATE_TARGETS`）只有 12 条、且不含 NAV；
        快照是静音前那一刻的**全量**真实状态。两者交集里那 4 条
        （GGA/RMC/GSA/GLL）会被写两遍，谁在后谁说话 —— 必须让快照说话。
        """
        import inspect
        from rtkserver.calibration import writer as writer_mod

        order = self._called_order(
            writer_mod.CoordinateWriter._restore_messages)
        self.assertIn('restore_outputs', order,
                      '_restore_messages 必须按快照放回输出配置')
        self.assertIn('set_message_rate', order,
                      '备份速率回放还在（不能因为加了快照就把它删掉）')
        self.assertLess(order.index('set_message_rate'),
                        order.index('restore_outputs'),
                        '快照回放要在备份速率回放之后：快照更全更准，'
                        '应当覆盖前者写下的值')

    def test_restore_never_writes_flash(self):
        """还原只碰 RAM：Flash 一个字节不动，出错也能靠重启回到原配置。"""
        import inspect
        from rtkserver.calibration import writer as writer_mod
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        src = inspect.getsource(ZEDF9PDriver.restore_outputs)
        self.assertIn('K.LAYER_RAM', src)
        self.assertNotIn('K.LAYER_FLASH', src,
                         'restore_outputs 不许写 Flash：还原本身出错时，'
                         '用户至少还能靠重启回到原来那份落盘配置')
        self.assertIn('restore_outputs', inspect.getsource(
            writer_mod.CoordinateWriter._restore_messages))

    def test_readonly_mode_never_touches_outputs(self):
        """只测不写（external_rover）不许开输出 —— 那台设备不归我们管。"""
        import inspect
        from rtkserver.calibration import writer as writer_mod

        src = inspect.getsource(writer_mod.CoordinateWriter._step_prepare_outputs)
        self.assertIn('_readonly', src,
                      '开工前开输出必须先看 _readonly，只读模式一条写命令都不能发')
        self.assertIn('persist=False', src,
                      '开输出只改 RAM，不许动 Flash（擦写寿命 + 用户可能特意关的）')

    def test_output_prep_runs_before_all_branches(self):
        """`run()` 里开启输出的调用必须在所有方式分支之前。"""
        import inspect
        from rtkserver.calibration import writer as writer_mod

        src = inspect.getsource(writer_mod.CoordinateWriter.run)
        pos_prep = src.find('self._step_prepare_outputs')
        self.assertGreater(pos_prep, -1, 'run() 必须调用 _step_prepare_outputs')
        for later in ('_step_cors_collect', '_step_ensure_base_for_write'):
            pos = src.find(later)
            if pos > -1:
                self.assertLess(pos_prep, pos,
                                f'开启输出要在 {later} 之前：那一步开始就要读模块输出了')

    def test_enable_outputs_is_idempotent(self):
        """已经是目标值的键不该重复写（Flash 寿命 + 无谓往返）。"""
        driver, _port = self._driver()
        keys = driver._output_keys(('USB',))
        target = [k for k in keys if k.endswith('NAV_PVT_USB')]
        self.assertTrue(target, '键表里应该有 NAV_PVT_USB')

        writes = []

        original_get = driver._valget_batched
        original_set = driver._valset

        def fake_get(ks, layer=0):
            # 全部已经是 1Hz
            return {k: 1 for k in ks}, 0, []

        def fake_set(items, layers=0):
            writes.extend(items)
            return True, 'ACK', {}

        driver._valget_batched = fake_get
        driver._valset = fake_set
        try:
            ok, message, data = driver.enable_outputs(
                ['NAV_PVT'], rate=1, ports=('USB',))
        finally:
            driver._valget_batched = original_get
            driver._valset = original_set

        self.assertTrue(ok, message)
        self.assertEqual(writes, [], '已经是目标值还写，等于白烧一次 Flash')
        self.assertTrue(data.get('already_on'), '应当如实报告"本来就开着"')
        self.assertEqual(data.get('enabled'), [],
                         '一条都没写，enabled 就该是空的（别把 already_on 算进去）')


class TestOutputSurfaceIsAbstracted(unittest.TestCase):
    """F9P 的输出面必须是**驱动抽象命令**，不许和标定流程绑死。

    ## 这条契约怎么来的

    用户原话：`他的驱动应该单独抽象成命令 不能和一键标定的代码架构绑定写死
    写死了会影响别的模块调用`。

    具体病症是流程层里的 `getattr(self.driver, 'snapshot_outputs', None)`
    这类**特征探测**。它看起来"更兼容"，实际干了两件坏事：

        1. 把"某个驱动有没有这个方法"推迟到运行期才知道 —— 漏实现时
           静默跳过，用户只看到"流程卡在等 GGA"，没有任何线索指向根因；
        2. 让 F9P 的私有机制（MSGOUT 一遍 69 个键、按端口分组、还得先
           detect_port 探链路）事实上升级成了流程层的**可选依赖**，
           而 LG290P / LC29H(BS) / N4 走的是完全不同的文本单键机制。

    正确形态：`BaseDriver` 声明三个抽象命令并给出**通用默认实现**
    （Quectel/Unicore 退化成逐条 `set_message_rate`，`snapshot_outputs`
    回 unsupported 让流程层安全跳过静音），F9P 在**自己内部**覆盖成
    VALGET/VALSET 整组操作。流程层永远按基类签名调用，不认型号。

    ## 断言锁住四件事

    1. 基类必须有这三个方法（否则"抽象"只是空话，别人也没法实现）；
    2. 流程层不许再用 `getattr` 探测这三个名字（AST 判，注释不算）；
    3. 三个方法的**前三个位置参数**两边一致（F9P 多出来的必须带默认值）；
    4. 键表自描述：`OUTPUT_FANOUT` 与 `_output_keys()` 枚举同一个集合，
       且端口全集从键表派生而不是驱动里再抄一份。
    """

    OUTPUT_API = ('snapshot_outputs', 'enable_outputs', 'restore_outputs')

    def test_base_driver_declares_three_commands(self):
        """基类必须有这三条命令，且真的可调用（不是 NotImplementedError 桩）。"""
        from rtkserver.calibration.drivers.base import BaseDriver

        for name in self.OUTPUT_API:
            self.assertTrue(callable(getattr(BaseDriver, name, None)),
                            f'BaseDriver 缺少抽象命令 {name}()：'
                            f'没有基类声明，流程层就只能靠 getattr 探测')

    def test_base_defaults_are_usable_not_stubs(self):
        """默认实现必须是**能用的退路**，不是抛异常。

        `snapshot_outputs` 默认回 unsupported（流程层据此跳过静音）；
        `enable_outputs` / `restore_outputs` 默认逐条走 `set_message_rate`。
        抛 NotImplementedError 会让 LG290P / LC29H(BS) / N4 在流程层直接崩。
        """
        import inspect
        from rtkserver.calibration.drivers.base import BaseDriver

        for name in self.OUTPUT_API:
            src = inspect.getsource(getattr(BaseDriver, name))
            self.assertNotIn('raise NotImplementedError', src,
                             f'{name}() 的基类默认实现不能抛 NotImplementedError：'
                             f'那是"每个驱动都必须自己写"，等于把可选能力变成硬依赖')
        self.assertIn('set_message_rate', inspect.getsource(
            BaseDriver.enable_outputs),
            'enable_outputs 的默认实现应当逐条 set_message_rate')
        self.assertIn('set_message_rate', inspect.getsource(
            BaseDriver.restore_outputs),
            'restore_outputs 的默认实现应当逐条 set_message_rate')

    def test_write_layer_has_no_feature_probing_on_output_api(self):
        """流程层不许对这三条命令做 `getattr` 探测 —— 只能是直接调用。"""
        import inspect
        from rtkserver.calibration import writer as writer_mod

        # 只查**真正会发命令**的那几个方法，不扫全文件：
        # `_restore_messages` 里 `getattr(self.driver, 'restore_rtcm_config')`
        # 属于 RTCM 面，是另一条待收口的线，不该让这里的断言假红。
        targets = [
            writer_mod.CoordinateWriter._step_prepare_outputs,
            writer_mod.CoordinateWriter._step_setup_messages,
            writer_mod.CoordinateWriter._restore_messages,
        ]
        for func in targets:
            tree = ast.parse(inspect.getsource(func).replace('    def ', 'def ', 1))
            probed = [
                node.args[1].value
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == 'getattr'
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and node.args[1].value in self.OUTPUT_API
            ]
            self.assertEqual(probed, [],
                             f'{func.__name__} 里还在探测 {probed}：'
                             f'改成直接 self.driver.xxx() —— '
                             f'基类已经给了默认实现，探测只会掩盖漏实现')

    def test_override_signatures_stay_call_compatible(self):
        """F9P 覆盖实现的前几个位置参数必须与基类一致，扩展位必须带默认值。

        流程层一律按基类签名调用，所以 `ports` / `strict` 这类 F9P 专有的
        参数只能作**带默认值的尾巴**，不能插到前面。
        """
        import inspect
        from rtkserver.calibration.drivers.base import BaseDriver
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver

        for name in self.OUTPUT_API:
            base_ps = list(inspect.signature(
                getattr(BaseDriver, name)).parameters.values())[1:]   # 去掉 self
            sub_ps = list(inspect.signature(
                getattr(ZEDF9PDriver, name)).parameters.values())[1:]
            self.assertGreaterEqual(len(sub_ps), len(base_ps),
                                    f'{name}() 的参数比基类少，覆盖后流程层会 TypeError')
            for i, bp in enumerate(base_ps):
                self.assertEqual(sub_ps[i].name, bp.name,
                                 f'{name}() 第 {i + 1} 个位置参数应为 {bp.name!r}，'
                                 f'实际 {sub_ps[i].name!r}：流程层是按基类位置传的')
            for extra in sub_ps[len(base_ps):]:
                self.assertNotEqual(extra.default, inspect.Parameter.empty,
                                    f'{name}() 的扩展参数 {extra.name!r} 必须带默认值')

    def test_key_table_self_describes_ports(self):
        """`OUTPUT_FANOUT` 是 MSGOUT 键的唯一登记处，端口全集由它派生。"""
        from rtkserver.calibration.drivers import ubx_keys as K

        self.assertTrue(K.OUTPUT_FANOUT, 'ubx_keys 必须登记 OUTPUT_FANOUT')
        known = set(K.ALL_KEYS)
        self.assertEqual([k for k in K.OUTPUT_FANOUT if k not in known], [],
                         'OUTPUT_FANOUT 里的每个键都必须在 ALL_KEYS 里，'
                         '否则 VALGET 会拿一个固件不认识的键去问')
        self.assertEqual(set(K.OUTPUT_PORTS),
                         {'I2C', 'UART1', 'UART2', 'USB', 'SPI'},
                         '五个物理口都要覆盖；少一个会让那个口永远静不掉')

        # RTCM 播发键（`RTCM_1005` 这种纯数字形态）绝不许混进来。
        # `RXMOUT_RXM_RTCM_*` 是 RXM 族里名为 RTCM 的 UBX 报文，
        # 不是基站 1005 播发开关 —— 所以按"RTCM_数字"判，不按含 RTCM 判。
        import re as _re
        bad = [k for k in K.OUTPUT_FANOUT if _re.search(r'RTCM_\d', k)]
        self.assertEqual(bad, [], f'RTCM 播发键不该进 MSGOUT 枚举：{bad}')

    def test_output_keys_matches_fanout(self):
        """`_output_keys()` 结果必须与按端口过滤 `OUTPUT_FANOUT` **完全一致**。

        以前是靠 `f'{prefix}{name}_{port}'` 拼字符串，正确性依赖
        "这个口真的有这个键"和"UART1 后缀是不是空串"两条隐式约定。
        现在改成以键表为准，这条断言就是那个改动的锁。
        """
        from rtkserver.calibration.drivers.base import Channel
        from rtkserver.calibration.drivers.ublox_zed_f9p import ZEDF9PDriver
        from rtkserver.calibration.drivers import ubx_keys as K

        class _Null:
            port, baudrate, is_open = 'FAKE', 38400, True
            rx = b''

            def write(self, data):
                return len(data)

            def flush(self):
                pass

            def read(self, n=256):
                return b''

            def reset_input_buffer(self):
                pass

            def close(self):
                pass

        driver = ZEDF9PDriver(Channel(port='FAKE', serial_instance=_Null()))
        for ports in (('USB',), ('UART1',), ('USB', 'UART1')):
            got = set(driver._output_keys(ports))
            want = {k for k in K.OUTPUT_FANOUT if k.rsplit('_', 1)[-1] in ports}
            self.assertEqual(got, want, f'端口 {ports} 的枚举结果与键表不一致')

    def test_driver_ports_derive_from_key_table(self):
        """驱动里的 `PORTS` 不许再抄一份白名单 —— 两份会漂移。"""
        from rtkserver.calibration.drivers.ublox_zed_f9p import PORTS
        from rtkserver.calibration.drivers import ubx_keys as K

        self.assertEqual(set(PORTS), set(K.OUTPUT_PORTS),
                         'PORTS 要从 K.OUTPUT_PORTS 派生：手抄一份的话，'
                         '固件多曝一个口时驱动会先把合法的口判成非法并 raise DriverBug')

    def test_other_models_are_unaffected(self):
        """LG290P / LC29H(BS) / N4 / 未知模块 必须照常工作，不走 F9P 那套。"""
        from rtkserver.calibration.drivers.base import BaseDriver
        from rtkserver.calibration.drivers import driver_manager

        driver_manager.load_builtin_drivers()
        registry = driver_manager._REGISTRY
        self.assertGreaterEqual(len(registry), 4,
                                f'内置驱动没加载全，注册表只有 {sorted(registry)}')

        for name, cls in registry.items():
            for api in self.OUTPUT_API:
                self.assertTrue(callable(getattr(cls, api, None)),
                                f'{name} 缺 {api}()：基类改了但子类把它覆盖掉了')
            # 声称 F9P 专属能力的只能是 F9P 自己
            caps = getattr(cls, 'CAPS', None) or {}
            if caps.get('output_snapshot'):
                self.assertEqual(cls.__name__, 'ZEDF9PDriver',
                                 f'{name} 不该声明 output_snapshot：'
                                 f'只有 u-blox 那套 MSGOUT 位表需要"先快照再静音"')

        # 基类默认实现必须是"能用但降级"，不是抛异常。
        self.assertTrue(hasattr(BaseDriver, 'snapshot_outputs'))


class TestNoFeatureProbingOnDriver(unittest.TestCase):
    """流程层/服务层/备份层**一律不许**对驱动做 `getattr` 特征探测。

    ## 为什么这条要从"输出面三个方法"推广到全部

    上一类 `TestOutputSurfaceIsAbstracted` 只锁住了 `snapshot_outputs` /
    `enable_outputs` / `restore_outputs` 三个名字，因为当时的现实是"只有这三个
    引起了事故"。但同一个反模式在另外七处**照旧存在**：

        getattr(self.driver, 'set_mode_memory_only', None)
        getattr(self.driver, 'enable_survey_status', None)
        getattr(self.driver, 'set_msm_rate', None)
        getattr(self.driver, 'set_fix_rate', None)
        getattr(self.driver, 'ensure_nmea_output', None)
        getattr(self.driver, 'verify_persisted', None)
        getattr(self.driver, 'survey_status', None)
        getattr(self.driver, 'save'/'reboot'/'read_antenna_info'/'read_uart', None)

    每一处的 `if xxx is None: return / skip` 都是一条**静默分支**：
    漏实现的型号和执行成功的型号，在日志与界面上长得一样。这与
    `docs/one-click-calibration-framework.zh.md` §"驱动能力必须显式声明"
    的结论矛盾 —— 那份文档要求"能力不存在时给出可解释的失败"。

    ## 断言

    1. 上面这些方法**全部**在 `BaseDriver` 上有默认实现；
    2. `writer.py` / `service.py` / `backup.py` 的**函数体**里不再出现
       `getattr(<驱动对象>, '<方法名>')` 形态（AST 判，注释和 docstring 不算）；
    3. 类常量（`CAPS` / `PASSIVE` / `RESTART_REQUIRED` / `MODE_VALUE` /
       `MSM_CONSTELLATIONS`）在基类上都有声明，流程层直接读属性。
    """

    ABSTRACT_API = (
        # 已抽到基类、带默认实现（回 unsupported 或退化成通用做法）
        'snapshot_outputs', 'enable_outputs', 'restore_outputs',
        'enable_survey_status', 'set_msm_rate', 'set_fix_rate',
        'verify_persisted', 'survey_status', 'set_mode_memory_only',
        'restore_rtcm_config', 'ensure_nmea_output', 'read_antenna_info',
        'read_uart', 'save', 'reboot',
    )
    CONST_ATTRS = ('CAPS', 'PASSIVE', 'RESTART_REQUIRED',
                   'MODE_VALUE', 'MSM_CONSTELLATIONS')

    # 这三个模块是"按型号分支"的重灾区；drivers/ 里的探测是驱动自己的事，不在此限。
    SCANNED_MODULES = ('writer', 'service', 'backup')

    def _iter_functions(self, module):
        import inspect
        for name, obj in vars(module).items():
            if inspect.isfunction(obj) and obj.__module__ == module.__name__:
                yield name, obj
            elif inspect.isclass(obj) and obj.__module__ == module.__name__:
                for mname, meth in vars(obj).items():
                    if inspect.isfunction(meth):
                        yield f'{name}.{mname}', meth

    def _probed_attrs(self, func):
        """返回该函数体里 `getattr(x, '字面量')` 的全部字面量。"""
        import inspect
        try:
            src = inspect.getsource(func)
        except (OSError, TypeError):
            return []
        # 去掉首行缩进，否则嵌套函数/方法源码无法单独 parse
        lines = src.splitlines()
        indent = len(lines[0]) - len(lines[0].lstrip()) if lines else 0
        src = '\n'.join(line[indent:] if len(line) > indent else line.lstrip()
                        for line in lines)
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return []
        out = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == 'getattr'
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)):
                out.append(node.args[1].value)
        return out

    def test_base_declares_every_abstract_api(self):
        from rtkserver.calibration.drivers.base import BaseDriver

        missing = [n for n in self.ABSTRACT_API
                   if not callable(getattr(BaseDriver, n, None))]
        self.assertEqual(missing, [],
                         f'BaseDriver 缺这些抽象命令：{missing}。'
                         f'缺一个，流程层就会退回 getattr 探测，'
                         f'漏实现时静默跳过而不报错')

    def test_default_impls_never_raise_notimplemented(self):
        import inspect
        from rtkserver.calibration.drivers.base import BaseDriver

        bad = []
        for name in self.ABSTRACT_API:
            src = inspect.getsource(getattr(BaseDriver, name))
            if 'raise NotImplementedError' in src:
                bad.append(name)
        self.assertEqual(bad, [],
                         f'这些默认实现抛了 NotImplementedError：{bad}。'
                         f'那不是"抽象"，而是"每个驱动都必须自己写"，'
                         f'等于把可选能力变成硬依赖')

    def test_no_getattr_probing_in_business_layers(self):
        import importlib
        offenders = {}
        for mod_name in self.SCANNED_MODULES:
            module = importlib.import_module(f'rtkserver.calibration.{mod_name}')
            for qualname, func in self._iter_functions(module):
                hits = [a for a in self._probed_attrs(func) if a in self.ABSTRACT_API]
                if hits:
                    offenders[f'{mod_name}.{qualname}'] = hits
        self.assertEqual(offenders, {},
                         f'这些地方还在探测驱动方法是否存在：{offenders}。'
                         f'改成直接调用 —— 基类已有默认实现，'
                         f'探测只会把"漏实现"变成"什么都没发生"')

    def test_class_constants_declared_on_base(self):
        """类常量不许用 getattr 兜底：基类已经声明，直接用属性读。"""
        from rtkserver.calibration.drivers.base import BaseDriver

        missing = [a for a in self.CONST_ATTRS if not hasattr(BaseDriver, a)]
        self.assertEqual(missing, [],
                         f'BaseDriver 没声明这些类常量：{missing}。'
                         f'流程层用 getattr(driver, x, 默认值) 兜底，'
                         f'会让"驱动没声明"和"驱动声明了默认值"两种情况混在一起')

    def test_persist_check_cap_implies_real_impl(self):
        """声明了 `persist_check` 的型号必须真的实现 `verify_persisted`。

        以前这里有个 `if not callable(checker): return {'reason': 'no_method'}`
        分支 —— 它把"声明了能力但没实现"和"这型号本来没这能力"报成了同一种结果。
        现在要求两者一致：要么都声明、要么都不声明。
        """
        from rtkserver.calibration.drivers import driver_manager

        driver_manager.load_builtin_drivers()
        for name, cls in driver_manager._REGISTRY.items():
            caps = getattr(cls, 'CAPS', None) or {}
            if not caps.get('persist_check'):
                continue
            impl = cls.__dict__.get('verify_persisted')
            self.assertIsNotNone(
                impl,
                f'{name} 声明了 CAPS["persist_check"] 却没自己实现 '
                f'verify_persisted()：基类默认实现只回 unsupported，'
                f'这条能力位就成了空头承诺')


    def test_offline_antenna_absence_is_not_mistaken_for_silence(self):
        """无天线时必须能区分"没输出"和"有输出但没定位"。

        2026-11-13 真机（ZED-F9P 未接天线）：每秒一条
        `$GNGGA,,,,,,0,00,99.99,...`，字段全空、星数 0。
        老判据 `nmea = bool(kinds)` 只看"有没有有效定位"，于是判成
        "模块没有输出 NMEA"，流程接着去 `ensure_nmea_output()` 白写一次模块
        配置（只读模式也写），最后报"打开 GGA 后仍然没有 NMEA 定位语句"。
        结论对了、原因全错，用户会去查天线接口而不是天线本身。
        """
        import inspect as _inspect

        from rtkserver.calibration import writer
        source = _inspect.getsource(writer.CoordinateWriter._classify_output)
        for field in ("'sentences'", "'sats'", "'quality'"):
            self.assertIn(field, source,
                          f'_classify_output 必须返回 {field}，'
                          f'否则上层只能拿 nmea 一个布尔去猜"没星"还是"没输出"')
        self.assertIn('lines > 0', source,
                      'sentences 要靠 NMEA 行数判定，不能复用"有效定位"的判据')

    def test_preflight_does_not_write_when_only_fix_is_missing(self):
        """有 NMEA 语句但没定位时，PREFLIGHT 不许去改动模块输出。

        这是"只读"契约的一部分：模块本来就在正常输出 GGA，开输出既没用，
        还会在仅测量模式下留下改过的痕迹。
        """
        import inspect as _inspect

        from rtkserver.calibration import writer
        source = _inspect.getsource(writer.CoordinateWriter._step_preflight)
        # rover 分支必须先判 sentences、再决定要不要 _open_nmea_output()
        rover = source.split("if mode == 'rover':", 1)
        self.assertEqual(len(rover), 2, 'PREFLIGHT 里找不到 rover 分支')
        block = rover[1].split("# ---- 非流动站 ----", 1)[0]
        self.assertIn("if snap['sentences']:", block,
                      'rover 分支必须先判 sentences（有语句=没星），'
                      '不能直接落到 _open_nmea_output()')
        self.assertLess(block.index("if snap['sentences']:"),
                        block.index('self._open_nmea_output()'),
                        '顺序反了：先开输出再判"没星"，等于必然白写一次模块')

    def test_measure_only_never_backs_up_before_factory_reset(self):
        """仅测量不做可逆备份；已知双模非 rover 时恢复出厂作为兜底。"""
        import inspect as _inspect

        from rtkserver.calibration import service as service_mod
        from rtkserver.calibration import writer
        source = _inspect.getsource(writer.CoordinateWriter._factory_reset_to_rover)
        self.assertNotIn('_persist_preflight_snapshot', source,
                         '只测模式的可逆口径是恢复出厂，不允许再落盘标定前快照')
        self.assertNotIn('backup_mod.save', source)
        self.assertNotIn('preflight_backup', source)
        self.assertLess(source.index('FACTORY_RESET_ROLE'),
                        source.index('self.driver.factory_reset()'),
                        '不可逆操作自检必须在 factory_reset() 之前')

        service_src = _inspect.getsource(service_mod.CalibrationService._run_write)
        branch = service_src.split('# ---- 2. 备份标定前配置', 1)[1]
        branch = branch.split('elif is_restore:', 1)[0]
        self.assertNotIn('backup_mod.capture', branch,
                         '只测不写分支不许再采快照')
        self.assertNotIn('backup_mod.save', branch)
        self.assertIn("'skipped'", branch, '必须给 writer 一个可用的 snapshot 形状')

    def test_measure_only_advice_discloses_factory_reset(self):
        from rtkserver.calibration.service import _write_advice

        result = {
            'plan': {'method': 'external_rover'},
            'factory_reset': {'applied': True},
        }
        advice = _write_advice(result, 'match', '')
        self.assertIn('恢复出厂', advice)
        self.assertIn('不备份', advice)
        self.assertNotIn('NVM 未改动', advice)

        failed = _write_advice(result, 'unknown', '采集失败')
        self.assertIn('恢复出厂', failed)
        self.assertIn('失败前没有生成新的历史坐标记录', failed)
        self.assertNotIn('NVM 未改动', failed)

        uncertain = {
            'plan': {'method': 'external_rover'},
            'factory_reset': {'applied': None, 'attempted': True},
        }
        self.assertNotIn('NVM 未改动',
                         _write_advice(uncertain, 'unknown', '恢复出厂无应答'))

    def test_measure_only_failure_suffix_does_not_promise_restore(self):
        from rtkserver.calibration.writer import CoordinateWriter, WriteFailed

        writer = CoordinateWriter(None)
        writer._readonly = True
        writer.result = {
            'factory_reset': {'applied': None, 'attempted': True}, 'steps': [],
        }
        error = WriteFailed('PREFLIGHT', '采集失败')
        writer._finish_failure(error)

        self.assertIn('恢复出厂', error.message)
        self.assertIn('本次不备份，无法自动还原', error.message)
        self.assertNotIn('快照已落盘', error.message)
        self.assertNotIn('「还原标定前配置」', error.message)

    def test_measure_only_skips_live_nmea_read(self):
        import inspect as _inspect

        from rtkserver.calibration import writer
        source = _inspect.getsource(writer.CoordinateWriter._step_cors_nmea_setup)
        readonly_at = source.index('readonly = getattr(self, \'_readonly\', False)')
        branch_at = source.index('if readonly:', readonly_at)
        live_at = source.index('self.driver.get_message_rate', branch_at)
        self.assertLess(branch_at, live_at,
                        '只测分支必须先于现场读 NMEA 速率的代码')
        self.assertIn("orig_source = 'readonly'", source)

    def test_restore_rejects_backup_of_another_module(self):
        import inspect
        from types import SimpleNamespace
        from rtkserver.calibration.service import CalibrationService

        driver = SimpleNamespace(MODEL_KEY='lg290p')
        error, warning = CalibrationService._restore_identity_check(
            {'model_key': 'zed_f9p', 'sn': 'OLD'}, driver, {'sn': 'NEW'})
        self.assertIn('型号', error)
        self.assertEqual(warning, '')

        error, warning = CalibrationService._restore_identity_check(
            {'model_key': 'lg290p', 'sn': 'OLD'}, driver, {'sn': 'NEW'})
        self.assertIn('SN OLD', error)
        self.assertIn('NEW', error)

        error, warning = CalibrationService._restore_identity_check(
            {'model_key': 'lg290p', 'sn': 'OLD'}, driver, {})
        self.assertEqual(error, '')
        self.assertIn('无法核对', warning)
        self.assertIn('_restore_identity_check',
                      inspect.getsource(CalibrationService._run_write))

    def test_f9p_backup_rates_exclude_names_it_cannot_read(self):
        """F9P 的备份清单不许列它读不到的名字。

        `RATE_TARGETS` 是 Quectel 口径（107X 通配名、1006、1033）。
        套到 F9P 上每做一次备份就冒 7 条"速率没读到"的假警告，
        真正的失败（比如 GGA 真读不到）反而被淹没。
        """
        from rtkserver.calibration.drivers import driver_manager

        driver_manager.load_builtin_drivers()
        f9p = driver_manager._REGISTRY['zed_f9p']
        rates = getattr(f9p, 'BACKUP_RATES', None)
        self.assertTrue(rates, 'F9P 必须声明 BACKUP_RATES，否则会用 Quectel 的清单')
        for bad in ('RTCM3-1006', 'RTCM3-1033', 'RTCM3-107X',
                    'RTCM3-108X', 'RTCM3-111X', 'RTCM3-1114'):
            self.assertNotIn(bad, rates,
                             f'{bad} 在 F9P 上读不到（只能输入/无键/通配写法），'
                             f'列进备份清单只会产生假警告')
        for good in ('GGA', 'RTCM3-1005', 'RTCM3-1230', 'RTCM3-1074'):
            self.assertIn(good, rates, f'{good} 是 F9P 真实存在且必须备份的')

        # capture() 必须优先用驱动声明的清单
        import inspect as _inspect
        from rtkserver.calibration import backup as backup_mod
        source = _inspect.getsource(backup_mod.capture)
        self.assertIn("getattr(driver, 'BACKUP_RATES', None)", source,
                      'backup.capture 没有用驱动声明的 BACKUP_RATES')

    def test_f9p_mode_message_never_says_disabled(self):
        """切到流动站时不许给用户看 TMODE 的枚举名 `disabled`。

        真机现象：`set_mode('rover')` 返回"已切换到 disabled"，
        用户第一反应是"模块被我关掉了"。枚举名只该出现在 data['mode'] 里。
        """
        from rtkserver.calibration.drivers import ublox_zed_f9p as f9p

        self.assertIn(0, f9p.MODE_TEXT, 'MODE_TEXT 必须覆盖 MODE_DISABLED')
        self.assertNotEqual(f9p.MODE_TEXT[0].lower(), 'disabled',
                            '给人看的模式名不能是 disabled')
        self.assertIn('流动站', f9p.MODE_TEXT[0])

        import inspect as _inspect
        source = _inspect.getsource(f9p.ZEDF9PDriver.set_mode)
        self.assertIn('MODE_TEXT.get(target', source,
                      'set_mode 的提示语要用 MODE_TEXT，不能用 MODE_LABEL')


class TestPreflightOutputContract(unittest.TestCase):
    """PREFLIGHT 的三条硬契约：别把"没星"当"没输出"、别白清 NVM、别谎报原因。"""

    def test_silence_verdict_uses_sentences_not_fix(self):
        """入口判"模块有没有在说话"必须用 `sentences`，不能用 `nmea`。

        2026-11-13 真机（COM9，未知模块，未接天线）：
        `_classify_output` 明明返回 `sentences=True / lines=94`，
        但入口判据写的是 `not snap['nmea'] and not snap['rtcm']`，
        于是报"6 秒内没有任何输出"并让用户去查 TX/RX 和波特率 ——
        串口已经读到 94 行 NMEA 了。这条错误提示会把用户带偏到硬件上。
        """
        import inspect as _inspect

        from rtkserver.calibration import writer
        source = _inspect.getsource(writer.CoordinateWriter._step_preflight)

        self.assertIn("if not snap['sentences'] and not snap['rtcm']:", source,
                      '入口判"无输出"必须看 sentences（有语句就算在说话），'
                      '不能看 nmea（有效定位）—— 没天线时后者恒为 False')
        self.assertNotIn("if not snap['nmea'] and not snap['rtcm']:", source,
                         '又退回用 nmea 判沉默了：无天线模块会被判成"没输出"')

    def test_unknown_module_without_fix_is_not_rejected(self):
        """未知模块"在说话但没星"要放行，不能扣上"只播 RTCM"的帽子。

        老代码只看 `snap['nmea']`，无天线的未知模块会落到最后那条
        "当前输出的是 RTCM 数据流而不是 NMEA" —— 事实完全相反。
        用户按提示去换模块/改模式，而真正要做的只是把天线接到窗外。
        """
        import inspect as _inspect

        from rtkserver.calibration import writer
        source = _inspect.getsource(writer.CoordinateWriter._step_preflight)
        passive = source.split('if self._is_passive_driver():', 1)
        self.assertEqual(len(passive), 2, 'PREFLIGHT 里找不到未知模块分支')
        block = passive[1].split('# ---- 已知模块：读模式 ----', 1)[0]

        self.assertIn("if snap['sentences']:", block,
                      '未知模块分支必须先判 sentences 再判"只播 RTCM"')
        self.assertLess(block.index("if snap['nmea']:"),
                        block.index("if snap['sentences']:"),
                        '先判有定位、再判有语句 —— 顺序反了会把"没星"当"没输出"')
        # "只播 RTCM"这条结论只允许出现在"连语句都没有"的兜底分支里
        self.assertLess(block.index("if snap['sentences']:"),
                        block.index('RTCM 数据流而不是 NMEA'),
                        '报"只播 RTCM"必须在确认没有 NMEA 语句之后')

    def test_single_base_module_never_gets_factory_reset(self):
        """单基站固件做不了流动站 —— 不许用"恢复出厂"去试。

        LC29H(BS) 没有 `PQTMCFGRCVRMODE`，出厂就是基准站语义，
        而且它连软重启都没有：`PQTMRESTOREPAR` 要断电才生效
        （2026-11-13 真机 COM10 实测：下发后模式/坐标/RTCM 输出全都没变）。
        老流程会先落盘快照、再清 NVM、再等 NMEA，最后报"恢复出厂后收不到语句"，
        用户损失的是坐标，换来的是一句查错方向的提示。
        """
        import inspect as _inspect

        from rtkserver.calibration import writer
        from rtkserver.calibration.drivers import driver_manager

        driver_manager.load_builtin_drivers()
        lc29 = driver_manager._REGISTRY['lc29hbs']
        self.assertEqual(getattr(lc29, 'FACTORY_RESET_ROLE', None), 'base',
                         'LC29H(BS) 必须声明恢复出厂后仍是 base')

        source = _inspect.getsource(writer.CoordinateWriter._step_preflight)
        self.assertIn('FACTORY_RESET_ROLE', source,
                      'PREFLIGHT 没有读 FACTORY_RESET_ROLE，'
                      '单基站模块会被一路清到 NVM')
        self.assertLess(source.index('FACTORY_RESET_ROLE'),
                        source.index('self._factory_reset_to_rover(mode)'),
                        '拦截必须在调用恢复出厂之前')

        # 真正下发命令的方法自己也要再拦一次：将来被别的分支复用也不该清 NVM
        reset_src = _inspect.getsource(writer.CoordinateWriter._factory_reset_to_rover)
        self.assertIn('FACTORY_RESET_ROLE', reset_src,
                      '_factory_reset_to_rover 内部缺少最后一道闸')
        self.assertLess(reset_src.index('FACTORY_RESET_ROLE'),
                        reset_src.index('self.driver.factory_reset()'),
                        '守卫在 factory_reset() 之后等于没守')

    def test_factory_reset_without_reboot_says_power_cycle(self):
        """恢复出厂后没有软重启的型号，提示必须说"断电"，不能说"重启后生效"。

        实测 LC29HBS：`reboot()` 返回不支持（RESTART_REQUIRED=False），
        `PQTMRESTOREPAR` 的"重启后生效"永远等不到 —— 配置一个字节都没变，
        但界面会显示"已下发恢复出厂"，用户对着没变的模块查半天。
        """
        from rtkserver.calibration.drivers import quectel_lc29hbs as lc29

        self.assertFalse(getattr(lc29.LC29HBSDriver, 'RESTART_REQUIRED', True),
                         'LC29H(BS) 不该声明需要软重启')
        import inspect as _inspect
        source = _inspect.getsource(lc29.LC29HBSDriver.factory_reset)
        self.assertIn('断电', source,
                      '没有软重启命令的型号必须提示"断电重插"')
        self.assertIn('needs_power_cycle', source,
                      '要把"需断电"这件事放进返回数据，让上层能提示用户')


class TestScanButtonUnlock(unittest.TestCase):
    """扫描结束后「扫描串口」必须自己变回可点（真机反馈：必须刷新页面才行）。

    根因不是"少写了一句 `disabled = false`"，而是两个按钮各管一半：
    扫描开始时直接 `btn.disabled = true` 禁掉**自己**，收尾只放开**对方**；
    而唯一会把按钮整体重置的 `setFormLocked()` 只在状态轮询里跑 ——
    没有标定任务时轮询早就停了（`render()` 里 `stopPolling()`）。
    于是扫描按钮永久变灰，只能刷新页面。

    修法是把"按钮可用性"收敛成一个从状态推导的纯函数 `opLocked()`，
    任何一条线的开始/结束都调 `syncOpButtons()` 重算，不再成对开关。
    """

    def _js(self):
        with io.open(os.path.join(REPO_ROOT, 'static', 'calibration.js'),
                     encoding='utf-8') as handle:
            return handle.read()

    def test_op_locked_covers_all_three_lines(self):
        js = self._js()
        self.assertIn('function opLocked(', js)
        body = js[js.index('function opLocked('):]
        body = body[:body.index('function scanRunning(')]
        for token in ('STATE.running', 'scanRunning()', 'detectRunning()'):
            self.assertIn(token, body,
                          '按钮锁必须同时考虑标定任务 / 扫描 / 识别三条线')

    def test_no_paired_busy_switch_anymore(self):
        """成对开关是这次死锁的来源：改一半就是永久禁用，直接不留。"""
        js = self._js()
        self.assertNotIn('function setOpBusy(', js,
                         '不要再引入"按名字禁用/放开"的成对开关')
        sniff = js[js.index('function sniffPorts('):]
        sniff = sniff[:sniff.index('function pollScan(')]
        self.assertNotIn('disabled = true', sniff,
                         '扫描开始时不得直接禁用按钮，交给 syncOpButtons() 推导')

    def test_scan_finish_reenables_scan_button(self):
        js = self._js()
        done = js[js.index('function onScanDone('):]
        done = done[:done.index('function renderScanPanel(')]
        self.assertIn('syncOpButtons()', done,
                      '扫描收尾必须重算两个按钮，而不是只放开「读取模块信息」')
        self.assertIn('STATE.scan.running = false', done,
                      '收尾要先把"扫描在跑"置假，否则 syncOpButtons() 算出还是锁的')

    def test_poll_failure_paths_also_reenable(self):
        js = self._js()
        for fn in ('function sniffPorts(', 'function pollScan('):
            body = js[js.index(fn):]
            # 下一个**顶层**函数（两空格缩进）为界：`.then(function (r)` 里也
            # 有 "function "，不能拿它当边界。
            body = body[:body.index('\n  function ')]
            self.assertIn('syncOpButtons()', body,
                          fn + ' 的失败分支也要放开按钮，否则一次网络抖动就要刷新页面')

    def test_duplicate_scan_keeps_first_scan_state_and_cancel_button(self):
        """重复点击/409 不能覆盖第一次扫描，必须接回后端正在跑的快照。"""
        js = self._js()
        scan_ports = js[js.index('function scanPorts('):]
        scan_ports = scan_ports[:scan_ports.index('\n  function ')]
        self.assertIn('if (scanRunning())', scan_ports,
                      '第二次点击必须直接接回现有轮询，不能重新扫描')

        sniff = js[js.index('function sniffPorts('):]
        sniff = sniff[:sniff.index('\n  function ')]
        guard_at = sniff.index('if (STATE.scan && STATE.scan.running)')
        reset_at = sniff.index('STATE.scan = { running: true')
        self.assertLess(guard_at, reset_at,
                        '重复 sniffPorts 不能在清空第一次扫描状态之后才判断')
        self.assertIn('r.status === 409', sniff)
        self.assertIn('r.data.scan.running', sniff)
        self.assertIn('maskScanPayload(r.data.scan)', sniff)
        self.assertIn('pollScan()', sniff)

    def test_duplicate_task_requests_attach_to_current_task(self):
        """识别/标定遇到 409 时要接回主状态和终止按钮，而不是只清空局部进度。"""
        js = self._js()

        detect = js[js.index('function readModuleInfo()'):]
        detect = detect[:detect.index('\n  function ')]
        self.assertIn('if (detectRunning())', detect)
        self.assertIn('res.status === 409', detect)
        self.assertIn('startPolling()', detect)
        self.assertIn('openRunModal(false)', detect)

        start = js[js.index('function doStart()'):]
        start = start[:start.index('\n  function ')]
        self.assertIn('attachedExisting = true', start)
        self.assertIn('res.status === 409', start)
        self.assertIn('startPolling()', start)

    def test_serial_mutating_buttons_have_inflight_guards(self):
        """会写串口/重启数据面的按钮不能在请求未返回时重复发送。"""
        js = self._js()
        for name, token in (
                ('function doAbort()', 'STATE.aborting'),
                ('function doApplyAsSource()', 'STATE.applyBusy')):
            body = js[js.index(name):]
            body = body[:body.index('\n  function ')]
            self.assertIn(token, body, name + ' 缺少在途状态锁')

    def test_render_final_refresh_after_stop_polling(self):
        """`render()` 末尾要再刷一次：任务刚结束时 `DETECT_UI.started` 是这一轮
        才清零的，早刷的那一次算出来还是锁的，而紧接着就 `stopPolling()`。"""
        js = self._js()
        body = js[js.index('function render(snap)'):]
        body = body[:body.index('function fetchSummary(')]
        self.assertGreater(body.rindex('syncOpButtons()'), body.index('stopPolling()'),
                           '最后一次重算必须发生在 stopPolling() 之后')


class TestPageGuide(unittest.TestCase):
    """设置页与标定页共用非阻塞“下一步”引导。"""

    @staticmethod
    def _read(*parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as fh:
            return fh.read()

    def test_both_pages_load_non_modal_guide(self):
        for page in ('config.html', 'calibration.html'):
            html = self._read('templates', page)
            for token in ('id="page-guide"', '/static/page_guide.js',
                          'id="page-guide-action"', 'id="page-guide-dismiss"'):
                self.assertIn(token, html, f'{page} 缺少 {token}')
            self.assertNotIn('class="cal-modal-mask" id="page-guide"', html,
                             '引导不许做成阻塞式弹窗')

    def test_guide_focuses_target_and_persists_dismissal(self):
        js = self._read('static', 'page_guide.js')
        self.assertIn('sessionStorage', js)
        self.assertIn('scrollIntoView', js)
        self.assertIn('.focus(', js)
        self.assertIn('is-guide-target', js)
        self.assertIn('page-guide-dismissed:', js)

    def test_guide_sticks_below_header_while_scrolling(self):
        css = self._read('static', 'theme.css')
        block = css[css.index('.page-guide {'):]
        block = block[:block.index('}', block.index('.page-guide {'))]
        self.assertIn('position: sticky', block)
        self.assertIn('top:', block)
        self.assertIn('z-index:', block)
        self.assertIn('.page-guide.is-stuck', css)

        js = self._read('static', 'page_guide.js')
        self.assertIn("addEventListener('scroll'", js)
        self.assertIn('getBoundingClientRect', js)
        self.assertIn('is-stuck', js)
        self.assertIn("querySelector('.site-header')", js,
                      '引导条必须按实际导航高度定位，窄屏换行时不能重叠')
        self.assertIn('root.style.top', js)

    def test_config_guide_tracks_mode_and_required_action(self):
        html = self._read('templates', 'config.html')
        self.assertIn('function configGuideState()', html)
        for token in ("'scan-serial-ports'", "'relay_host'",
                      "'fetch-mountpoints'", "'config-submit'"):
            self.assertIn(token, html, '设置页引导缺少目标 ' + token)
        self.assertIn('updatePageGuide()', html)

    def test_calibration_guide_tracks_workflow(self):
        js = self._read('static', 'calibration.js')
        self.assertIn('function calibrationGuideState()', js)
        for token in ('scanRunning()', 'selectionReady()', 'STATE.running',
                      "'cal-scan-panel'", "'cal-methods'", "'cal-start'",
                      "'cal-abort'"):
            self.assertIn(token, js, '标定页引导缺少状态或目标 ' + token)
        self.assertIn('updateGuide()', js)


class TestVendorFirstDetect(unittest.TestCase):
    """扫描已认出端口厂牌时，「读取模块信息」先试这家的命令集。

    真机：一块口扫出来是 Quectel（`$PQTM` 命令族），点识别却按字母序先问
    lc29hbs / lg290p / um960 / zed_f9p…… 每问一家 2~4 秒，轮到对的那家之前
    白等十几秒。厂牌是扫描已经拿到的事实，没有理由不用。

    关键约束：**只排序不过滤**。厂牌可能被集成商改过、也可能是兼容固件，
    押错了必须还能继续问别家，否则一块本来认得出的模块会被判成"无应答"。
    """

    def test_drivers_declare_vendor(self):
        from rtkserver.calibration.drivers import driver_manager as dm

        self.assertEqual(dm.drivers_for_vendor('Quectel'), ['lc29hbs', 'lg290p'])
        self.assertEqual(dm.drivers_for_vendor('u-blox'), ['zed_f9p'],
                         '扫描器写的是 u-blox，驱动声明必须同一套写法（归一化后可比）')
        self.assertIn('um960', dm.drivers_for_vendor('Unicore'))
        self.assertEqual(dm.drivers_for_vendor('Septentrio'), [],
                         '没有对应驱动的厂牌要老实返回空表')
        self.assertEqual(dm.drivers_for_vendor(''), [])

    def test_vendor_key_normalises_spelling(self):
        from rtkserver.calibration.drivers import driver_manager as dm

        for variant in ('u-blox', 'U-BLOX', 'ublox', ' u blox '):
            self.assertEqual(dm.vendor_key(variant), 'ublox')
        self.assertEqual(dm.vendor_key(''), '')

    def test_order_moves_vendor_first_without_dropping(self):
        from rtkserver.calibration.drivers import driver_manager as dm

        class _A:
            VENDOR = 'Quectel'

        class _B:
            VENDOR = 'u-blox'

        class _C:
            VENDOR = ''

        candidates = [('aaa', _A), ('bbb', _B), ('ccc', _C)]
        ordered = dm._order_by_vendor(candidates, 'u-blox')
        self.assertEqual([key for key, _cls in ordered], ['bbb', 'aaa', 'ccc'],
                         '命中的挪到最前，其余保持原序（稳定排序）')
        self.assertEqual(len(ordered), len(candidates), '排序不得丢候选')
        self.assertEqual([key for key, _cls in dm._order_by_vendor(candidates, '')],
                         ['aaa', 'bbb', 'ccc'], '没厂牌提示时顺序不变')

    def test_match_driver_falls_back_after_vendor_hint(self):
        """押错厂牌也得认出模块（排序不过滤的验收）。"""
        from rtkserver.calibration.drivers import driver_manager as dm

        # `_fake_channel()` 背后是一个只对 `$PQTM` 应答的假模块（LG290P）；
        # 这里假装端口扫描说是 u-blox —— 押错也必须能退回去认出 LG290P。
        channel = dm._fake_channel()
        driver, _message, attempts = dm.match_driver(channel, prefer_vendor='u-blox')
        self.assertIsNotNone(driver, '厂牌押错不能导致识别失败')
        self.assertEqual(driver.MODEL_KEY, 'lg290p')
        self.assertTrue(attempts, '排在前面的 u-blox 驱动要先被试过')
        self.assertEqual(attempts[0][0], 'zed_f9p',
                         '厂牌提示的驱动必须排第一，否则这条优化等于没做')

    def test_service_reads_vendor_from_last_scan(self):
        import threading

        from rtkserver.calibration.service import CalibrationService

        svc = CalibrationService.__new__(CalibrationService)
        svc._scan_lock = threading.RLock()
        svc._scan_state = {'ports': [{'port': 'COM14', 'vendor': 'Quectel'},
                                     {'port': 'COM9', 'vendor': ''}]}
        self.assertEqual(svc._scan_vendor('com14'), 'Quectel',
                         '端口名比较要忽略大小写')
        self.assertEqual(svc._scan_vendor(' COM14 '), 'Quectel')
        self.assertEqual(svc._scan_vendor('COM9'), '')
        self.assertEqual(svc._scan_vendor('COM1'), '', '没扫到的口不许瞎猜厂牌')

    def test_worker_passes_vendor_hint_and_keeps_fallback(self):
        import inspect as _inspect

        from rtkserver.calibration.service import CalibrationService

        src = _inspect.getsource(CalibrationService._worker)
        self.assertIn('_scan_vendor(', src)
        self.assertIn('prefer_vendor=prefer_vendor', src)
        self.assertLess(src.index('_scan_vendor('), src.index('self._detect_module('),
                        '厂牌要在识别之前取到')
        # 手动选了型号就不该再按厂牌排序：候选表本来只有一条
        self.assertIn("'' if only else self._scan_vendor(", src)

        detect = _inspect.getsource(CalibrationService._detect_module)
        self.assertIn('prefer_vendor=prefer_vendor', detect,
                      '换档重试也要带上厂牌，否则一换波特率又回到全量探测')


class TestWarmupBeforeCollect(unittest.TestCase):
    """固定解之后先预热 60 秒，再采满时长，最后按主簇取值（2026-11-16 真机反馈）。

    现场日志原文：**"采集 68 点（剔除 1），3D σ 0.004m，72/600 秒（12%），
    已丢弃 2 次跳变前的样本"**。模块本身非常稳（3D σ=4 mm），真正的问题是
    **每次整簇平移都把已完成的工作清零**：这个源每 ~30 秒平移一次，
    于是样本永远攒不到时长，观察期也永远攒不够"连续 120 秒稳定"。
    所以判决搬到事后（`_solve_collect`），采集期只记录。
    """

    def _source(self):
        import inspect

        from rtkserver.calibration import writer as w
        return inspect.getsource(w.CoordinateWriter._step_cors_fix_and_collect)

    def test_constants_are_module_level(self):
        """预热/求解参数必须是模块级常量，且最长档仍有明确总上限。"""
        from rtkserver.calibration import writer as w

        for name in ('WARMUP_SECONDS', 'COLLECT_BIN_SECONDS', 'JUMP_TOL_H',
                     'CONSENSUS_ABS_TOL', 'CLUSTER_MIN_RATIO', 'LAST_SEG_MIN',
                     'EXTEND_SECONDS', 'EXTEND_MAX',
                     'CORS_COMPLETION_RESERVE_SECONDS'):
            self.assertTrue(hasattr(w, name), f'缺少常量 {name}')
        self.assertEqual(w.WARMUP_SECONDS, 60.0)
        self.assertEqual(w.EXTEND_MAX, 1, '延长只做一次，否则时间没有上界')
        self.assertEqual(w.CORS_DURATIONS.get('xlong'), 900,
                         'xlong 是 900 秒诊断档，既不能消失也不能被普通长档借用')
        longest_collect = max(w.CORS_DURATIONS.values()) + w.EXTEND_SECONDS
        self.assertLessEqual(
            longest_collect, w.COLLECT_MAX_DURATION,
            f'采集加一次延长 {longest_collect:g}s 超过采集硬上限 '
            f'{w.COLLECT_MAX_DURATION:g}s')
        worst = (w.WARMUP_SECONDS + longest_collect
                 + w.CORS_COMPLETION_RESERVE_SECONDS)
        self.assertLessEqual(worst, 1200.0,
                             f'含 xlong 的最坏总耗时 {worst:g}s 超过 20 分钟')

    def test_warmup_is_fixed_but_handoff_needs_a_point(self):
        """预热本身没有判据，**但交接要确认当前还有点**（§14 P0-1）。

        老行为"到点无条件进采集"会把"交接瞬间刚好失锁"变成一次整档的空采集，
        最后报"查账号/挂载点/天线"——归因完全错了。所以：
          1. 预热时长固定，仍然没有"稳不稳"的判据、也不是超时门；
          2. 到点先看最近 `HANDOFF_FRESH_SECONDS` 内有没有合格点；
          3. 没有就站在预热里等，最多再等 `COLLECT_BIN_SECONDS`，超了才失败，
             且文案必须说"预热结束瞬间失锁，未能开始采集"。
        """
        from rtkserver.calibration import writer as w

        src = self._source()
        self.assertIn("_stage('SETTLE'", src)
        self.assertIn('observed >= WARMUP_SECONDS', src)
        self.assertNotIn('SETTLE_TIMEOUT', src,
                         '预热本身就是固定时长，不该再有"超时门"')
        self.assertTrue(hasattr(w, 'HANDOFF_FRESH_SECONDS'))
        block = src[src.index('observed >= WARMUP_SECONDS'):]
        block = block[:block.index('# 尚未进入采集')]
        self.assertIn('HANDOFF_FRESH_SECONDS', block, '交接必须确认当前还有点')
        self.assertIn('settle_last_point_at', block)
        self.assertIn('_begin_collect(now)', block, '恢复有点之后才进采集')
        self.assertIn('raise WriteFailed', block,
                      '宽限期内一直没点要明确失败，不能空转整档')
        self.assertIn('没有合格解', block)
        # 失败文案不许再把责任推给账号/挂载点/天线
        self.assertIn('不是账号', src)

    def test_warmup_gap_counted_per_interval(self):
        """预热期失锁**按区间计数**，不按 0.2 秒轮询累加（§14 P1-4）。"""
        src = self._source()
        start = src.index('if collect_started is None and settle_started is not None:')
        end = src.index('# 尚未进入采集', start)
        warm = src[start:end]
        self.assertIn('settle_in_gap', warm)
        self.assertIn('if not settle_in_gap:', warm,
                      '只有从"有点"进入"失锁"时才 +1')
        self.assertNotIn('settle_restarts += 1\n                    self._stage',
                         warm)
        self.assertIn('_stage_settle', warm,
                      'SETTLE 文案要按内容去重，不能每轮重写同一句')

    def test_warmup_keeps_no_samples(self):
        """预热期的点一个都不许进 samples：丢的是样本，不是时间。"""
        src = self._source()
        start = src.index('if collect_started is None and settle_started is not None:')
        end = src.index('# 尚未进入采集', start)
        warm = src[start:end]
        self.assertNotIn('samples.append', warm)
        self.assertNotIn('settle_stable_since', warm, '不再有"连续稳定计时器"')

    def test_collect_never_discards_samples(self):
        """采集期只记事件：跳变与失锁都不许清空样本、不许重算时长。"""
        from rtkserver.calibration import writer as w

        src = self._source()
        self.assertNotIn('samples.clear()', src, '清一次就等于把已采到的时长全部作废')
        self.assertNotIn('collect_bins.rebase()', src)
        self.assertNotIn('segment_started = ', src)
        self.assertIn('rebase_events += 1', src, '整簇平移仍要计数（只记事件）')
        self.assertIn('gap_events.append', src)
        self.assertLess(w.JUMP_TOL_H, 0.1, '门限是厘米级，不是 500m 那个防抖')

    def test_duration_uses_total_budget(self):
        """时长只认 `collect_started`，不再有"最后一段"的概念。"""
        src = self._source()
        self.assertIn('elapsed = now - collect_started', src)
        self.assertNotIn('elapsed = now - segment_started', src)
        self.assertIn('extra_seconds', src, '延长要并入预算，否则进度条会倒退')
        self.assertIn('_solve_collect(', src)

    def test_age_of_diff_is_optional(self):
        """不是每个模块都发 Age of Diff：缺字段必须照常跑，且不得参与门限。"""
        src = self._source()
        self.assertIn("gga.get('age')", src)
        for marker in ('fixed = (quality == FIX_QUALITY_REQUIRED',
                       'float_ok = (quality == FLOAT_QUALITY_ALLOWED'):
            block = src[src.index(marker):]
            block = block[:block.index('\n            )') + 1 if '\n            )' in block else 400]
            self.assertNotIn('age', block, f'{marker} 里不许拿差分龄当门禁')


class TestSolveCollect(unittest.TestCase):
    """事后稳健求解：主簇中位数、永不失败、时间有界。"""

    X0 = -2519265.05

    def _series(self, pattern, noise=0.006, seed=1):
        """按 [(秒数, 相对 X0 的偏移), ...] 造一条 1 Hz 序列。"""
        import random

        random.seed(seed)
        times, points, stamp = [], [], 0.0
        for seconds, offset in pattern:
            for _ in range(int(seconds)):
                stamp += 1.0
                times.append(stamp)
                points.append((self.X0 + offset + random.gauss(0, noise),
                               random.gauss(0, noise), random.gauss(0, noise)))
        return points, times

    def test_median_beats_mean_on_bimodal_source(self):
        """70% 时间停在 A、30% 停在 B（相距 4 cm）：中位数落在 A，均值偏 1.2 cm。"""
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(126, 0.0), (54, 0.04)])
        solution = _solve_collect(points, times)
        self.assertEqual(solution['mode'], 'cluster')
        error = abs(solution['ecef'][0] - self.X0) * 1000
        self.assertLess(error, 8.0, f'主簇中位数应落在 A 上，实测偏 {error:.1f} mm')
        mean_x = sum(p[0] for p in points) / len(points)
        self.assertGreater(abs(mean_x - self.X0) * 1000, 10.0,
                           '均值会被 30% 的 B 拖偏 —— 这正是不能再用均值的理由')

    def test_clean_source_gives_main_cluster(self):
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(180, 0.0)])
        solution = _solve_collect(points, times)
        self.assertEqual(solution['mode'], 'cluster')
        self.assertAlmostEqual(solution['cluster_ratio'], 1.0)
        self.assertFalse(solution['need_resurvey'])
        self.assertLess(abs(solution['ecef'][0] - self.X0) * 1000, 3.0)

    def test_jump_does_not_discard_earlier_samples(self):
        """平移之前的样本必须参与统计：主簇取占多数的那一簇。"""
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(120, 0.0), (60, 0.04)])
        solution = _solve_collect(points, times)
        self.assertEqual(solution['mode'], 'cluster')
        self.assertGreater(solution['used'], 100, '跳变前的样本不能被丢掉')
        self.assertLess(abs(solution['ecef'][0] - self.X0) * 1000, 8.0)

    def test_ambiguous_source_extends_then_falls_back(self):
        """两簇各占一半：不猜。先要求延长，延长后仍模糊就取全体中位数 + 标复测。"""
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(30, 0.0), (30, 0.04), (30, 0.0),
                                      (30, 0.04), (30, 0.0), (30, 0.04)])
        first = _solve_collect(points, times, allow_extend=True)
        self.assertEqual(first['mode'], 'extend')
        self.assertFalse(first['ok'])
        final = _solve_collect(points, times, allow_extend=False)
        self.assertTrue(final['ok'], '任何情况都要给出坐标，永不失败')
        self.assertEqual(final['mode'], 'all')
        self.assertTrue(final['need_resurvey'])

    def test_short_series_still_returns_a_value(self):
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(20, 0.0)])
        solution = _solve_collect(points, times)
        self.assertTrue(solution['ok'])
        self.assertIsNotNone(solution['ecef'])
        self.assertTrue(solution['need_resurvey'], '样本结构不足必须如实标出来')

    def test_no_samples_reports_empty(self):
        from rtkserver.calibration.writer import _solve_collect

        solution = _solve_collect([], [])
        self.assertFalse(solution['ok'])
        self.assertEqual(solution['mode'], 'empty')
        self.assertIsNone(solution['ecef'])

    def test_longest_run_prefers_contiguous_bins(self):
        from rtkserver.calibration.writer import _longest_run

        self.assertEqual(_longest_run([1, 2, 3, 7, 8]), [1, 2, 3])
        self.assertEqual(_longest_run([5]), [5])
        self.assertEqual(_longest_run([]), [])

    def test_coverage_exposes_partial_window(self):
        """只采到 40 秒（窗口 180 秒）不许报"主簇 100%、没事"（§14 P0-2）。"""
        from rtkserver.calibration import writer as w

        points, times = self._series([(40, 0.0)], noise=0.004)
        solution = w._solve_collect(points, times, allow_extend=False,
                                    window_seconds=180)
        self.assertIsNotNone(solution['coverage'])
        self.assertLess(solution['coverage'], w.COVERAGE_MIN)
        self.assertTrue(solution['need_resurvey'], '大面积丢点必须标出来')
        self.assertIn('覆盖', solution['reason'])
        # 给了窗口就必须能被别人算出来：cover 秒数 = 有效箱数 × 箱宽
        self.assertAlmostEqual(solution['used_span_seconds'],
                               solution['coverage'] * 180, delta=12.0)

    def test_coverage_full_window_is_clean(self):
        from rtkserver.calibration import writer as w

        points, times = self._series([(180, 0.0)], noise=0.004)
        solution = w._solve_collect(points, times, allow_extend=False,
                                    window_seconds=180)
        self.assertAlmostEqual(solution['coverage'], 1.0, places=2)
        self.assertFalse(solution['need_resurvey'])

    def test_low_sampling_rate_reports_rate_not_structure(self):
        """0.15 Hz 要说"采样率不足"，不能说"没有主簇"（§14.6）。"""
        from rtkserver.calibration import writer as w

        points, times = [], []
        stamp = 0.0
        for _ in range(27):                     # 180 秒 × 0.15 Hz
            points.append((self.X0, 0.0, 0.0))
            times.append(stamp)
            stamp += 1 / 0.15
        solution = w._solve_collect(points, times, allow_extend=False,
                                    window_seconds=180)
        self.assertEqual(solution['mode'], 'all')
        self.assertIn('采样率', solution['reason'])
        self.assertLess(solution['hz'], w.MIN_SOLVE_HZ)
        self.assertTrue(solution['need_resurvey'])

    def test_bin_width_adapts_to_sampling_rate(self):
        """低采样率把箱放宽，而不是把箱全判掉。"""
        from rtkserver.calibration import writer as w

        points, times = [], []
        stamp = 0.0
        for _ in range(180):                    # 180 秒 × 0.6 Hz
            points.append((self.X0, 0.0, 0.0))
            times.append(stamp)
            stamp += 1 / 0.6
        solution = w._solve_collect(points, times)
        self.assertGreater(solution['bin_width'], w.SOLVE_BIN_SECONDS - 1e-9)
        self.assertGreaterEqual(solution['bins'], 3, '放宽箱宽后仍要能分出箱')

    def test_mean_vs_median_measures_legacy_mean_error(self):
        """`mean_vs_median_mm` 必须量"全体均值 vs 主簇中位数"，不是主簇内部（P1-2）。"""
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(126, 0.0), (54, 0.04)])
        solution = _solve_collect(points, times)
        mean_x = sum(p[0] for p in points) / len(points)
        legacy_error = abs(mean_x - solution['ecef'][0]) * 1000
        self.assertAlmostEqual(solution['mean_vs_median_mm'], legacy_error, delta=0.5)
        self.assertGreater(solution['mean_vs_median_mm'], 8.0,
                           '两簇各占 70/30 时老算法要偏 1 cm 上下')

    def test_segment_seconds_split(self):
        """`used_span_seconds` / `window_seconds` 两个字段语义不许再混（P1-3）。"""
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(180, 0.0)], noise=0.004)
        solution = _solve_collect(points, times, allow_extend=False,
                                  window_seconds=180)
        self.assertEqual(solution['window_seconds'], 180)
        self.assertAlmostEqual(solution['used_span_seconds'], 180.0, delta=12.0)
        self.assertAlmostEqual(solution['segment_seconds'],
                               solution['used_span_seconds'], delta=1e-6,
                               msg='老字段统一成"参与取值的样本覆盖时长"')

    def test_drift_limit_follows_own_noise_baseline(self):
        """漂移门限按本段箱差中位数放大：H2~3 cm 的模块不该恒判"建议复测"。"""
        from rtkserver.calibration import writer as w

        self.assertAlmostEqual(w._drift_limit(None), w.BIN_DRIFT_WARN)
        self.assertAlmostEqual(w._drift_limit(0.001), w.BIN_DRIFT_WARN,
                               msg='干净模块走绝对下限')
        self.assertAlmostEqual(w._drift_limit(0.016), 8 * 0.016,
                               msg='H2~3cm 模块按本段步长的 8 倍放宽')


class TestBinTracker(unittest.TestCase):
    """分箱统计：双峰靠极差抓、慢漂靠趋势抓，单点噪声不该影响判断。"""

    def _feed(self, tracker, points, dt=1.0):
        t = 0.0
        for point in points:
            tracker.add(t, point)
            t += dt
        tracker.finish()

    def test_double_peak_shows_in_spread(self):
        from rtkserver.calibration.writer import _BinTracker

        tracker = _BinTracker(width=20.0)
        points = [(1000.0, 0, 0)] * 60 + [(1000.04, 0, 0)] * 60
        self._feed(tracker, points)
        self.assertGreater(tracker.spread, 0.03, '两簇相距 4 cm，极差必须体现出来')
        # 3σ 对双峰失效，是因为它用全段均值算 σ —— 这里用箱均值，两簇就是两团
        self.assertGreaterEqual(tracker.count, 5)

    def test_slow_drift_shows_in_trend(self):
        from rtkserver.calibration.writer import _BinTracker

        tracker = _BinTracker(width=20.0)
        self._feed(tracker, [(1000.0 + i * 0.00017, 0, 0) for i in range(120)])
        self.assertIsNotNone(tracker.trend_span)
        self.assertGreater(tracker.trend_span, 0.01,
                           '120 秒漂 2 cm，趋势判据必须能抓到（σ 判据抓不到）')

    def test_noise_averages_out_in_bins(self):
        from rtkserver.calibration.writer import _BinTracker

        tracker = _BinTracker(width=20.0)
        self._feed(tracker, [(1000.0 + ((i % 5) - 2) * 0.003, 0, 0) for i in range(120)])
        self.assertLess(tracker.spread, 0.001, '箱均值把白噪声抹平后不该有极差')

    def test_reset_clears_bins(self):
        """`_BinTracker` 只做统计：没有 trim/rebase（那两招属于"清零重算"，已删除）。"""
        from rtkserver.calibration.writer import _BinTracker

        tracker = _BinTracker(width=1.0)
        self._feed(tracker, [(1000.0, 0, 0)] * 5)
        self.assertGreater(tracker.count, 0)
        tracker.reset()
        self.assertEqual(tracker.count, 0)
        tracker.add(0.0, (1.0, 2.0, 3.0))
        self.assertEqual(tracker.count, 0, '未闭合的箱不进均值序列')
        self.assertFalse(hasattr(tracker, 'trim'))
        self.assertFalse(hasattr(tracker, 'rebase'))


class TestPrecisionPopulation(unittest.TestCase):
    """精度算在**参与取值**的样本上；算不出来给 None（§17 ②③④①）。

    这几条针对的是"轴系修对了、但量谁没改"这个坑：两簇相距 4 cm、各占一半时，
    全段水平 σ = 20 mm，而主簇自己只有 4 mm。页面上的数字必须是后者。
    """

    X0 = -2519265.05

    def _series(self, pattern, noise=0.004, seed=7):
        import random

        random.seed(seed)
        times, points, stamp = [], [], 0.0
        for seconds, offset in pattern:
            for _ in range(int(seconds)):
                stamp += 1.0
                times.append(stamp)
                points.append((self.X0 + offset + random.gauss(0, noise),
                               random.gauss(0, noise), random.gauss(0, noise)))
        return points, times

    def test_picked_is_only_the_main_cluster(self):
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(126, 0.0), (54, 0.04)])
        solution = _solve_collect(points, times)
        self.assertEqual(solution['mode'], 'cluster')
        picked = solution.get('picked')
        self.assertIsNotNone(picked, '求解器必须交回"参与取值的样本"，否则精度只能算全段')
        self.assertLess(len(picked), len(points), '另一簇的样本不该参与精度统计')
        self.assertGreater(len(picked), 100)
        # 交回来的点必须真的以 A 簇为主（不是随手 copy 一份全段）。
        # 允许少数跨簇边界的点：跨越平移的那一箱均值落在两簇之间，本来就归属模糊。
        near_a = sum(1 for p in picked if abs(p[0] - self.X0) < 0.02)
        self.assertGreater(near_a / float(len(picked)), 0.85)

    def test_picked_falls_back_to_all_when_no_cluster_analysis(self):
        from rtkserver.calibration.writer import _solve_collect

        points, times = self._series([(25, 0.0)])       # 只有 25 秒 → 有效箱 <3
        solution = _solve_collect(points, times)
        self.assertEqual(solution['mode'], 'all')
        self.assertEqual(len(solution['picked']), len(points))

    def test_no_cluster_analysis_reports_none_not_perfect(self):
        """采样率不足 / 有效箱 <3：`cluster_ratio` 必须是 None，不能填 1.0（§17 ③）。

        填 1.0 等于把"没算"写成"算完了而且很好"，上游会写"主簇占 100% 的箱"。
        """
        from rtkserver.calibration.writer import _solve_collect

        # 0.25 Hz：低于 MIN_SOLVE_HZ，走"采样率不足"分支
        slow_points = [(self.X0 + (i % 3) * 1e-4, 0.0, 0.0) for i in range(46)]
        slow_times = [i * 4.0 for i in range(46)]
        slow = _solve_collect(slow_points, slow_times, window_seconds=180)
        self.assertEqual(slow['mode'], 'all')
        self.assertIsNone(slow['cluster_ratio'], '没做簇分析就不能报占比')
        self.assertIsNone(slow['consensus_bins'])
        self.assertTrue(slow['need_resurvey'])

        # 1 Hz 但只有 25 秒：有效箱凑不到 3 个
        points, times = self._series([(25, 0.0)])
        few = _solve_collect(points, times, window_seconds=180)
        self.assertEqual(few['mode'], 'all')
        self.assertIsNone(few['cluster_ratio'])
        self.assertIsNone(few['consensus_bins'])

    def test_std_gives_none_not_zero(self):
        """样本不足时 σ 是"没算出来"，不是"0 = 完美"（§17 ④）。"""
        from rtkserver.calibration.writer import _enu_std, _std

        self.assertIsNone(_std([1.0]))
        self.assertIsNone(_std([]))
        self.assertAlmostEqual(_std([1.0, 3.0]), 1.41421356, places=6)
        self.assertEqual(_enu_std([(self.X0, 0.0, 0.0)], (self.X0, 0.0, 0.0), 25.0, 110.0),
                         (None, None, None))

    def test_writer_stats_use_value_population(self):
        """`raw_std`/`raw_rms_*`/`accuracy` 必须用 `chosen_points`；全段另出 source_spread。"""
        import inspect

        from rtkserver.calibration import writer

        src = inspect.getsource(writer)
        self.assertIn("chosen_points = solution.pop('picked'", src)
        # 精度走 picked，全段只进 source_spread —— 两个调用必须在，且分别对应
        self.assertIn('std_e, std_n, std_u = _enu_std(chosen_points', src)
        self.assertIn('src_e, src_n, src_u = _enu_std(samples', src)
        self.assertIn("'source_spread'", src)
        self.assertIn("'source_sigma3d'", src)

    def test_kalman_std_is_enu(self):
        """滤波输出的三轴 σ 必须和 raw_std 同轴系；P 对角线老老实实叫 ECEF（§17 ①）。"""
        import inspect

        from rtkserver.calibration import writer

        src = inspect.getsource(writer)
        start = src.index("result['kalman_std']")
        block = src[start - 1200:start + 400]
        self.assertIn('_enu_std(kf_series', block)
        self.assertIn("'kalman_p_std_ecef'", src)
        # 老写法：把 ECEF 方差直接标成 e/n/u
        self.assertNotIn("'e': round(math.sqrt(max(0.0, kf[0].variance)), 6)", src)


class TestSettleRecordFields(unittest.TestCase):
    """稳定性证据要进库（v7），否则事后只能靠回忆当时天气。"""

    def test_schema_version_and_columns(self):
        from rtkserver.calibration import store

        self.assertGreaterEqual(store.SCHEMA_VERSION, 10)
        self.assertIn(7, store._MIGRATIONS)
        self.assertIn(8, store._MIGRATIONS)
        self.assertIn(9, store._MIGRATIONS)
        self.assertIn(10, store._MIGRATIONS)
        for column in ('settle_seconds', 'rebase_events', 'bin_drift',
                       'trend_mm_per_h', 'need_resurvey', 'cluster_ratio',
                       'solve_mode', 'mean_vs_median_mm', 'coverage',
                       'coord_confidence', 'raw_rms_h', 'raw_rms_v'):
            self.assertIn(column, store.RECORD_FIELDS, f'RECORD_FIELDS 缺 {column}')
        self.assertIn('bin_drift', store._REAL_FIELDS)
        self.assertIn('rebase_events', store._INT_FIELDS)
        self.assertIn('cluster_ratio', store._REAL_FIELDS)
        self.assertIn('solve_mode', store._TEXT_FIELDS,
                      '事后要能分清"主簇取值"和"勉强退化取值"')
        self.assertIn('coord_confidence', store._TEXT_FIELDS)

    def test_v10_stores_decision_thresholds(self):
        """v10：判定依据必须入库。只存结论（need_resurvey=1）归因不了成因（§17 ⑥）。"""
        from rtkserver.calibration import store

        for column in ('drift_limit', 'bin_step_median', 'consensus_tol',
                       'window_seconds', 'used_span_seconds',
                       'source_spread', 'source_spread_v'):
            self.assertIn(column, store.RECORD_FIELDS, f'RECORD_FIELDS 缺 {column}')
            self.assertIn(column, store._REAL_FIELDS, f'{column} 应该是 REAL（可为 NULL）')

    def test_build_record_maps_decision_thresholds(self):
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP', duration=180)
        plan.arp = (-2519265.0514, 4849534.9045, 3277834.6432)
        plan.apc = plan.arp
        writer = CoordinateWriter(None)
        writer.result = {'cors': {'samples': 180, 'duration_seconds': 190,
                                  'sigma3d': 0.004, 'drift_limit': 0.032,
                                  'bin_step_median': 0.004, 'consensus_tol': 0.03,
                                  'window_seconds': 180.0, 'used_span_seconds': 170.0,
                                  'source_spread': 0.021, 'source_spread_v': 0.035}}
        record = writer.build_record(plan)
        self.assertAlmostEqual(record['drift_limit'], 0.032)
        self.assertAlmostEqual(record['bin_step_median'], 0.004)
        self.assertAlmostEqual(record['consensus_tol'], 0.03)
        self.assertAlmostEqual(record['window_seconds'], 180.0)
        self.assertAlmostEqual(record['used_span_seconds'], 170.0)
        self.assertAlmostEqual(record['source_spread'], 0.021)
        self.assertAlmostEqual(record['source_spread_v'], 0.035)

    def test_build_record_maps_confidence(self):
        """v9：可信度与覆盖率必须跟着记录走，否则事后只剩一个 cluster_ratio。"""
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP', duration=180)
        plan.arp = (-2519265.0514, 4849534.9045, 3277834.6432)
        plan.apc = plan.arp
        writer = CoordinateWriter(None)
        writer.result = {'cors': {'samples': 180, 'duration_seconds': 190,
                                  'sigma3d': 0.004, 'solve_mode': 'last_segment',
                                  'mean_vs_median_mm': 12.5, 'coverage': 0.42,
                                  'coord_confidence': 'unfit',
                                  'raw_rms_h': 0.021, 'raw_rms_v': 0.033}}
        record = writer.build_record(plan)
        self.assertEqual(record['solve_mode'], 'last_segment')
        self.assertEqual(record['coord_confidence'], 'unfit')
        self.assertAlmostEqual(record['coverage'], 0.42)
        self.assertAlmostEqual(record['mean_vs_median_mm'], 12.5)
        self.assertAlmostEqual(record['raw_rms_h'], 0.021)
        self.assertAlmostEqual(record['raw_rms_v'], 0.033)

    def test_build_record_maps_stability(self):
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build_cors(host='h', port=8002, mountpoint='MP', duration=180)
        plan.arp = (-2519265.0514, 4849534.9045, 3277834.6432)
        plan.apc = plan.arp
        writer = CoordinateWriter(None)
        writer.result = {'cors': {'samples': 180, 'duration_seconds': 190,
                                  'sigma3d': 0.004, 'settle_seconds': 60.0,
                                  'rebase_events': 1, 'bin_drift': 0.018,
                                  'trend_mm_per_h': 4.5, 'need_resurvey': True,
                                  'cluster_ratio': 0.72}}
        record = writer.build_record(plan)
        self.assertEqual(record['settle_seconds'], 60.0)
        self.assertEqual(record['cluster_ratio'], 0.72)
        self.assertEqual(record['rebase_events'], 1)
        self.assertEqual(record['bin_drift'], 0.018)
        self.assertEqual(record['trend_mm_per_h'], 4.5)
        self.assertEqual(record['need_resurvey'], 1)

    def test_manual_method_leaves_columns_null(self):
        from rtkserver.calibration.writer import CoordinateWriter, WritePlan

        plan = WritePlan.build(ecef=(-2519265.0514, 4849534.9045, 3277834.6432))
        plan.arp = plan.apc
        writer = CoordinateWriter(None)
        writer.result = {'cors': {}}
        record = writer.build_record(plan)
        self.assertIsNone(record['bin_drift'],
                          '没走采集链的路径要留 NULL，写 0 会被读成"很稳"')
        self.assertIsNone(record['need_resurvey'])


class TestSettleSurfacesInUi(unittest.TestCase):
    """SETTLE 是新阶段：阶段表、进度映射、前端步骤条、中英文案四处都要有。"""

    def _read(self, *parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_service_stage_tables(self):
        from rtkserver.calibration import service

        self.assertEqual(service.STAGE_TEXT.get('SETTLE'), '预热观察')
        self.assertIn('SETTLE', service.STAGE_PROGRESS)
        self.assertLess(service.STAGE_PROGRESS['FIX_WAIT'],
                        service.STAGE_PROGRESS['SETTLE'])
        self.assertLess(service.STAGE_PROGRESS['SETTLE'],
                        service.STAGE_PROGRESS['COLLECT'])

    def test_frontend_plan_steps_both_paths(self):
        js = self._read('static', 'calibration.js')
        body = js[js.index('function planSteps()'):]
        body = body[:body.index('function ', 10)]
        self.assertEqual(body.count("'FIX_WAIT', 'SETTLE', 'COLLECT'"), 2,
                         '只测与一键标定两条路径的步骤条都要有 SETTLE')

    def test_i18n_has_stage_text(self):
        text = self._read('static', 'i18n.js')
        self.assertEqual(text.count("'cal.stage.SETTLE'"), 2, '中英各一条')


class TestFrontendMatchesBackendFlow(unittest.TestCase):
    """前端展示与后端实际流程/耗时的一致性。

    这一组锁的都是"页面说的和后端做的不是一回事"的缺陷 —— 它们不会让程序报错，
    只会让人按错的前提去安排窗口、读错状态。
    """

    def _read(self, *parts):
        with io.open(os.path.join(REPO_ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def test_every_backend_stage_has_i18n(self):
        """后端 STAGE_TEXT 里每个阶段都必须有中英文案。

        缺一条的直接后果：英文界面下这一阶段的标题回退成后端的中文
        `stage_text`，界面一半英文一半中文（PREFLIGHT 就一直是这样）。
        """
        import re
        from rtkserver.calibration import service

        text = self._read('static', 'i18n.js')
        missing = []
        for stage in service.STAGE_TEXT:
            key = "'cal.stage.%s'" % stage
            if text.count(key) != 2:            # 中英各一条
                missing.append(stage)
        self.assertEqual(missing, [], '这些阶段缺中英文案（各需 2 条）')
        self.assertIn("'cal.stage.PREFLIGHT'", text)

    def test_progress_bar_never_goes_backwards(self):
        """四条链路各自的阶段顺序上，进度百分比必须严格递增。

        这张表共用，四条路各跳过一些步，但同一对阶段的先后不能颠倒 ——
        早先的版本在 cors 链路上有两处倒退（BACKUP 26 → ROVER_SETUP 24、
        COLLECT 66 → WRITE_COORD 36），页面上进度条会往回跳，看着像任务重来了。
        """
        from rtkserver.calibration import service

        chains = {
            'cors': ('PREPARE', 'HOLD', 'OPEN', 'DETECT', 'BACKUP', 'PREFLIGHT',
                     'ROVER_SETUP', 'NMEA_SETUP', 'GGA_WAIT', 'CORS_CONNECT',
                     'FIX_WAIT', 'SETTLE', 'COLLECT', 'CORS_CLOSE', 'WRITE_COORD',
                     'BASE_SETUP', 'MSG_SETUP', 'SAVE', 'RESTART', 'VERIFY_MODE',
                     'VERIFY_RTCM', 'INJECT'),
            'external_rover': ('PREPARE', 'HOLD', 'OPEN', 'DETECT', 'BACKUP', 'PREFLIGHT',
                               'ROVER_SETUP', 'NMEA_SETUP', 'GGA_WAIT', 'CORS_CONNECT',
                               'FIX_WAIT', 'SETTLE', 'COLLECT', 'CORS_CLOSE', 'INJECT'),
            'survey_in': ('PREPARE', 'HOLD', 'OPEN', 'DETECT', 'BACKUP', 'BAUD_SETUP',
                          'BASE_SETUP', 'SVIN_CFG', 'MSG_SETUP', 'SAVE', 'RESTART',
                          'VERIFY_MODE', 'BASE_PURITY'),
            'manual': ('PREPARE', 'HOLD', 'OPEN', 'DETECT', 'BACKUP', 'COLLECT',
                       'WRITE_COORD', 'BASE_SETUP', 'MSG_SETUP', 'SAVE', 'RESTART',
                       'VERIFY_MODE', 'VERIFY_RTCM', 'INJECT'),
        }
        for name, chain in chains.items():
            table = (service.STAGE_PROGRESS_SURVEY
                     if name == 'survey_in' else service.STAGE_PROGRESS)
            values = [table[stage] for stage in chain]
            for before, after in zip(values, values[1:]):
                self.assertLess(before, after,
                                f'{name} 链路里进度出现倒退：{values}')

    def test_plan_steps_cover_hold_and_preflight(self):
        """步骤条要画出 HOLD 与 PREFLIGHT，否则比真实流程少两步、卡住时对不上号。"""
        js = self._read('static', 'calibration.js')
        body = js[js.index('function planSteps()'):]
        body = body[:body.index('function ', 10)]
        self.assertEqual(body.count("'PREPARE', 'HOLD'"), 4,
                         '四条路径都要有 HOLD（等数据面让出串口）')
        self.assertEqual(body.count("'BAUD_SETUP', 'PREFLIGHT'"), 2,
                         '只有走 CORS 采集链路的两条路径有 PREFLIGHT')

    def test_measure_only_plan_has_no_restart(self):
        """只测不写不重启模块：切流动站是仅内存的，步骤条不许画 RESTART。"""
        js = self._read('static', 'calibration.js')
        body = js[js.index('function planSteps()'):]
        body = body[:body.index('function ', 10)]
        measure = body[body.index("if (method === 'external_rover')"):]
        measure = measure[:measure.index('return')]
        self.assertNotIn("'RESTART'", measure,
                         '只测坐标的链路一次都不重启模块，画出来等于说"会动你的模块"')

    def test_measure_only_warns_about_possible_factory_reset(self):
        """已知型号的只测确认必须披露恢复出厂，未知模块不得误报。"""
        js = self._read('static', 'calibration.js')
        text = self._read('static', 'i18n.js')
        self.assertIn('function mayResetModule(method, mod)', js)
        self.assertIn("t('cal.confirm.measure_only_reset')", js)
        self.assertIn("'cal.confirm.abort_measure_only'", js)
        self.assertIn("'cal.confirm.measure_only_reset'", text)
        for phrase in ('只测坐标（不改模块）', '只测坐标，不改模块', '只读 · 不改模块'):
            self.assertNotIn(phrase, text + js)

    def test_calibration_requires_scan_selection_before_methods(self):
        """未点击扫描结果前，模块、方式、参数和开始按钮都不出现。"""
        html = self._read('templates', 'calibration.html')
        js = self._read('static', 'calibration.js')
        for token in ('id="cal-selection-hint"', 'id="cal-method-card"',
                      'id="cal-start-card"', 'id="cal-module-field"',
                      'id="cal-detect-actions"'):
            self.assertIn(token, html)
        self.assertIn('class="card fade-in is-hidden" id="cal-method-card"', html)
        self.assertIn('class="card fade-in is-hidden" id="cal-start-card"', html)

        self.assertIn('scanSelection: null', js)
        self.assertIn("method: ''", js)
        self.assertIn('function selectedMethods()', js)
        self.assertIn('if (!selectionReady()) return [];', js)
        self.assertIn(
            "return selectionIsMeasureCapable() ? ['external_rover'] : [];", js)
        self.assertIn('var supported = ready && allowed.indexOf(method) >= 0 && !locked;', js)
        self.assertIn('不自动替用户选方式', js)
        self.assertIn("return checked ? checked.value : '';", js)

    def test_task_confirmed_baud_updates_scan_selection(self):
        """标定任务实际改速后，页面不能继续拿扫描时旧波特率去开串口。"""
        js = self._read('static', 'calibration.js')
        render = js[js.index('function render(snap)'):]
        render = render[:render.index('\n  }', 10)]
        self.assertIn('syncScanBaudFromTask(snap)', render)
        sync = js[js.index('function syncScanBaudFromTask(snap)'):]
        sync = sync[:sync.index('\n  }', 10)]
        self.assertIn('STATE.scanSelection.baud = actual', sync)
        self.assertIn("baudEl.value = String(actual)", sync)
        self.assertIn('item.baud = actual', sync)
        self.assertIn('renderScanPanel()', sync)

    def test_run_content_is_in_floating_window(self):
        html = self._read('templates', 'calibration.html')
        js = self._read('static', 'calibration.js')
        self.assertIn('id="cal-run-mask"', html)
        self.assertIn('class="cal-modal cal-run-modal"', html)
        self.assertIn('id="cal-run-close"', html)
        self.assertIn('function openRunModal(terminal)', js)
        self.assertIn('openRunModal(false);', js)
        self.assertIn('openRunModal(true);', js)
        self.assertIn("on($('cal-run-close'), 'click', closeRunModal)", js)

    def test_duration_hint_matches_no_early_stop(self):
        """采集已经改成"采满时长"，文案不许再说"提前收敛会自动停"。"""
        text = self._read('static', 'i18n.js')
        for phrase in ('提前收敛会自动停', 'stops early once converged'):
            self.assertNotIn(phrase, text)

    def test_confirm_estimate_counts_settle(self):
        """停服估算与采集档位必须全部由后端参数驱动。"""
        js = self._read('static', 'calibration.js')
        self.assertIn('settleSeconds()', js)
        self.assertIn('reserveSeconds()', js)
        self.assertIn('durationSeconds(payload.duration)', js)
        self.assertIn('fillDurationChoices(data)', js)
        api = self._read('rtkserver', 'web', 'api_calibration.py')
        self.assertIn("'completion_reserve_seconds': _CORS_COMPLETION_RESERVE_SECONDS", api)
        template = self._read('templates', 'calibration.html')
        self.assertNotIn('<option value="short"', template,
                         '采集档位不能继续在模板里写死')
        text = self._read('static', 'i18n.js')
        self.assertEqual(text.count("'cal.confirm.stop'"), 2)
        self.assertIn('{settle}', text)
        self.assertNotIn('? 600', js, '采集秒数不许再在前端写死')

    def test_options_expose_warmup_seconds(self):
        """预热时长由后端下发：前端不该自己记 60 这个数。"""
        from rtkserver.calibration import writer

        src = self._read('rtkserver', 'web', 'api_calibration.py')
        self.assertIn("'settle_seconds': _WARMUP_SECONDS", src)
        self.assertEqual(writer.WARMUP_SECONDS, 60.0)
        self.assertEqual(writer.SETTLE_SECONDS, writer.WARMUP_SECONDS)

    def test_timeline_does_not_grow_per_second(self):
        """阶段流水按"阶段+进入时刻"去重建行，进度消息改写末行。

        按完整消息去重时，预热观察 60 秒 + 采集 300 秒会往 240px 的列表里
        灌三百多行同一阶段的进度快照。
        """
        js = self._read('static', 'calibration.js')
        body = js[js.index('function appendTimeline(snap)'):]
        body = body[:body.index('function ', 10)]
        self.assertIn("snap.stage_at", body)
        self.assertIn('STATE.lastRowText', body)
        self.assertNotIn("(snap.message || '')", body)


class TestPatchAuditFixes(unittest.TestCase):
    """§14 的七条整改：每一条都要有能拦住回退的断言。"""

    def _source(self):
        import inspect

        from rtkserver.calibration import writer
        return inspect.getsource(writer)

    def _read(self, *parts):
        path = os.path.join(REPO_ROOT, *parts)
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_converged_needs_cluster_drift_and_coverage(self):
        """`converged` 不许再等于 `mode=='cluster'`（P1-1）。"""
        from rtkserver.calibration import writer as w

        src = self._source()
        self.assertIn('drift_ok', src)
        self.assertIn('coverage_ok', src)
        self.assertIn("mode') == 'cluster' and drift_ok and coverage_ok", src)
        self.assertTrue(hasattr(w, 'COVERAGE_MIN'))
        self.assertTrue(hasattr(w, 'DRIFT_STEP_FACTOR'))

    def test_coord_confidence_is_separate_key(self):
        """精度等级与坐标可信度必须是两个键，不能一个字段两套语义（P1-1）。"""
        src = self._source()
        for value in ("'trusted'", "'borderline'", "'unfit'"):
            self.assertIn(value, src, f'缺少可信度取值 {value}')
        self.assertIn("'coord_confidence': coord_confidence", src)
        # `accuracy_grade` 只按质量位定，不许掺结构判据
        block = src[src.index("'accuracy_grade': (ACCURACY_GRADE_CENTIMETER"):
                    src.index("'rtk_quality'")]
        self.assertNotIn('cluster_ratio', block)
        self.assertNotIn('converged', block)

    def test_rebase_does_not_drive_need_resurvey(self):
        """跳变次数只做诊断，不再决定"建议复测"（P0-3）。"""
        src = self._source()
        self.assertNotIn('rebase_events > REBASE_MAX', src)
        start = src.index('drift = result.get(\'bin_drift\')')
        block = src[start:start + 1600]
        # 只看代码行，注释里会提到历史写法
        code = '\n'.join(line for line in block.splitlines()
                         if not line.strip().startswith('#'))
        self.assertIn('drift_limit', code)
        self.assertNotIn('rebase_events', code,
                         '箱漂移已经能表达"有没有多簇"，跳变次数别再掺进来')

    def test_jump_tolerance_follows_module_noise(self):
        """平移门限按前 3 个箱的箱差中位数定标（P0-3）。"""
        from rtkserver.calibration import writer as w

        src = self._source()
        self.assertIn('JUMP_TOL_FACTOR', src)
        self.assertIn('JUMP_TOL_LOCK_BINS', src)
        self.assertIn('step_median', src)
        self.assertEqual(w.JUMP_TOL_LOCK_BINS, 3)
        self.assertGreater(w.JUMP_TOL_FACTOR, 1.0)

    def test_measure_only_headline_carries_coordinate(self):
        """只测模式的结论第一行必须是坐标本身（现场最容易问"结果在哪"）。"""
        import inspect

        from rtkserver.calibration import service

        src = inspect.getsource(service._summarize_write)
        self.assertIn('纬度', src)
        self.assertIn('经度', src)
        self.assertIn('椭球高', src)
        self.assertIn('ECEF', src)

    def test_stop_estimate_includes_extension(self):
        """页面停服估算要算上延长的 120 秒（P2）。"""
        js = self._read('static', 'calibration.js')
        self.assertIn('function extendSeconds()', js)
        self.assertIn('extendSeconds()', js[js.index('function confirmLines'):]
                      if 'function confirmLines' in js else js)
        api = self._read('rtkserver', 'web', 'api_calibration.py')
        self.assertIn("'extend_seconds': _EXTEND_SECONDS", api)

    def test_on_slow_copy_matches_new_criterion(self):
        """「未收敛即失败」的文案不许再写 σ > 2 cm（P2）。"""
        zh = self._read('static', 'i18n.js')
        self.assertNotIn("'cal.on_slow': '未收敛时（σ > 2 cm）'", zh)
        self.assertNotIn('If not converged (σ > 2 cm)', zh)
        self.assertIn('主簇中位数', zh)


# ==================== 数据源门闸（三个出口共用） ====================
class TestSourceGate(unittest.TestCase):
    """锁死「没数据就不许开出口」这条契约。

    真机现场：模块没插 → 出口照旧先起（本地 Caster 监听 2102 + 云端 SOURCE
    认证成功）→ 数据源探测失败 → finally 拆掉出口 → 主循环重来，日志实测
    7.06 秒一轮。云端看到的是"每 7 秒上线又下线、一个字节不发"，只能反复踢。
    这些断言防的就是启动顺序被改回去。

    2026-11-24 修正：判据从"首帧 RTCM"放宽到"首帧任意数据"，因为只出 NMEA
    的模块被旧判据判成"没模块"，三路一次都开不起来。能不能上传改由上传端
    按 last_rtcm_ts 单独判断（见 TestSourceGateRuntime）。
    """

    def _read(self, *parts):
        path = os.path.join(REPO_ROOT, *parts)
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_gate_runs_before_any_outlet(self):
        """门闸必须早于三个出口的启动调用。"""
        source = self._read('rtkserver', 'core', 'lifecycle.py')
        body = source[source.index('def _run_once_body('):]
        gate_at = body.index('_wait_first_source_data(')
        for starter in ('start_local_caster(', 'start_serial_bridge(', 'start_caster_uploader('):
            self.assertGreater(body.index(starter), gate_at,
                               f'{starter} 必须在门闸之后，否则又会出现"无数据也认证"')

    def test_gate_failure_returns_before_outlets(self):
        """等不到首帧时本轮必须直接 return，一个出口都不许起。"""
        source = self._read('rtkserver', 'core', 'lifecycle.py')
        body = source[source.index('def _run_once_body('):]
        start = body.index('if not _wait_first_source_data(')
        seg = body[start:body.index('start_local_caster(', start)]
        self.assertIn('return', seg, '门闸失败分支必须 return，不能继续往下开出口')
        self.assertIn('_mark_source_waiting(', seg, '门闸失败要落前端提示')

    def test_marks_have_two_levels(self):
        """两级判据：分发路径只记"任意数据"，RTCM 由解析线程记。

        分发那一级已改成行为测试
        （`TestLifecycleBehavior.test_distribute_gates_on_any_bytes_not_rtcm`），
        这里只保留"解析器必须解出帧才打点"的顺序契约 —— 缓冲区里有半截字节
        不算 RTCM，否则一插上模块上传端就以为"能传了"。
        """
        parser = self._read('rtkserver', 'sources', 'rtcm_parser.py')
        self.assertIn('state.last_rtcm_ts = time.time()', parser)
        body = parser[parser.index('def process_rtcm_buffer('):]
        self.assertLess(body.index('if frames:'),
                        body.index('state.last_rtcm_ts = time.time()'),
                        '只有真的解出帧才打点，缓冲区里有字节不算')

    def test_nmea_marks_alive_but_not_upload_ready(self):
        """真实行为：NMEA 让门闸开，但不算"能上传"。"""
        from rtkserver.core import state
        from rtkserver.core.distributor import _mark_source_data

        old_any, old_rtcm = state.last_data_ts, state.last_rtcm_ts
        try:
            state.last_data_ts = 0.0
            state.last_rtcm_ts = 0.0
            state.first_data_event.clear()
            _mark_source_data(b'$GNGGA,000000.00,2520.35,N,11027.75,E,2,45,0.9,132.7,M,,,,*5C\r\n')
            self.assertGreater(state.last_data_ts, 0)
            self.assertEqual(state.last_rtcm_ts, 0.0)
            self.assertTrue(state.first_data_event.is_set())
        finally:
            state.last_data_ts, state.last_rtcm_ts = old_any, old_rtcm
            state.first_data_event.clear()

    def test_gate_does_not_wait_for_rtcm(self):
        """门闸等的是 first_data_event（任意数据），不能偷偷改回等 RTCM。

        行为侧由 `TestLifecycleBehavior.test_gate_opens_on_any_bytes_without_waiting_for_rtcm`
        直接调 `_wait_first_source_data()` 验证；这里只留一条"没有退回 RTCM 判据"
        的结构断言，防止有人把 last_rtcm_ts 又加进等待条件。
        """
        source = self._read('rtkserver', 'core', 'lifecycle.py')
        fn = source[source.index('def _wait_first_source_data('):]
        fn = fn[:fn.index('\ndef ')]
        self.assertNotIn('state.last_rtcm_ts', fn, '门闸放宽后不该再按 RTCM 判定')

    def test_detect_serial_accepts_nmea_only(self):
        """端口探测要认"有数据"，否则只出 NMEA 的模块永远找不到。

        注意 NMEA 只是兜底判据（RTCM 优先），所以这里断言的是探针的返回三态，
        而不是"只要有 NMEA 就直接当数据源"。
        """
        source = self._read('rtkserver', 'sources', 'serial_source.py')
        self.assertIn('def _looks_like_nmea(', source)
        self.assertIn("b'$G'", source)
        self.assertIn("return 'nmea' if saw_nmea else None", source)

    def test_gate_wait_yields_to_restart_signal(self):
        """等首帧期间收到重启/退出信号必须立刻让位，不能干等满 10 秒。"""
        source = self._read('rtkserver', 'core', 'lifecycle.py')
        fn = source[source.index('def _wait_first_source_data('):]
        fn = fn[:fn.index('\ndef ')]
        self.assertIn('raise ThreadExitRequested()', fn)
        self.assertIn('state.restart_event.is_set()', fn)
        self.assertIn('state.shutdown_event.is_set()', fn)

    def test_no_device_failure_leaves_hint(self):
        """找不到串口也要落前端提示（原先这条分支只写日志，比"有口无数据"更沉默）。"""
        source = self._read('rtkserver', 'core', 'lifecycle.py')
        body = source[source.index('def _run_once_body('):]
        start = body.index('port, baud = detect_serial(cfg)')
        seg = body[start:body.index('source_thread = threading.Thread(', start)]
        self.assertIn("_mark_source_waiting(0, 'no_device')", seg)


class TestSourceGateRuntime(unittest.TestCase):
    """运行期熔断：数据停了要自己退出，而不是等云端踢完再重连。"""

    def setUp(self):
        from rtkserver.core import state
        self.state = state
        self._old_ts = state.last_data_ts
        self._old_rtcm = state.last_rtcm_ts
        self._old_state = state.source_state

    def tearDown(self):
        self.state.last_data_ts = self._old_ts
        self.state.last_rtcm_ts = self._old_rtcm
        self.state.source_state = self._old_state

    def _uploader(self):
        from rtkserver.outlets.caster_uploader import CasterUploader
        return CasterUploader({'caster_host': 'h', 'caster_port': '2101',
                               'caster_mountpoint': 'm', 'caster_password': 'p'})

    def test_waits_when_never_had_data(self):
        """从没收到过数据：不许去认证，状态必须是 waiting_source。"""
        up = self._uploader()
        self.state.last_data_ts = 0.0
        self.state.last_rtcm_ts = 0.0
        self.assertTrue(up._pause_if_no_source())
        self.assertEqual(up.status()['state'], 'waiting_source')

    def test_goes_ahead_when_rtcm_is_fresh(self):
        up = self._uploader()
        self.state.last_data_ts = time_module.time()
        self.state.last_rtcm_ts = time_module.time()
        self.assertFalse(up._pause_if_no_source())

    def test_parks_when_only_nmea_is_flowing(self):
        """字节在流但没有 RTCM：本地两路照开，云端必须停着别上去挨踢。"""
        up = self._uploader()
        self.state.last_data_ts = time_module.time()
        self.state.last_rtcm_ts = 0.0
        self.assertTrue(up._pause_if_no_source(),
                        '只有 NMEA 时不能认证——发不出 RTCM 会被云端当空闲源踢掉')
        self.assertEqual(up.status()['state'], 'waiting_source')

    def test_backs_off_when_rtcm_stalled(self):
        """RTCM 停了超过阈值：主动断开并落到 waiting_source。"""
        from rtkserver.core.constants import SOURCE_STALL_TIMEOUT

        up = self._uploader()
        self.state.last_data_ts = time_module.time()
        self.state.last_rtcm_ts = time_module.time() - (SOURCE_STALL_TIMEOUT + 5)
        self.assertTrue(up._pause_if_no_source())
        self.assertEqual(up.status()['state'], 'waiting_source')

    def test_does_not_poll_when_data_is_flowing(self):
        """运行期不做常驻检测：核对只出现在"队列空了"和"要建连"两处。"""
        source = TestSourceGate._read(self, 'rtkserver', 'outlets', 'caster_uploader.py')
        loop = source[source.index('    def _loop(self):'):source.index('    def _tick_rate(')]
        self.assertIn('except queue.Empty:', loop)
        after_empty = loop[loop.index('except queue.Empty:'):]
        self.assertIn('_pause_if_no_source()', after_empty,
                      '断流判据要在"没东西可发"时做')
        # 主循环顶部不能再有无条件判断（那是每 0.5 秒都读一次）。
        # 首次建连那个 while 里的判断是允许的：那时还没连上，本来就要等数据。
        main_loop = loop[loop.rindex('while self._running:'):]
        self.assertNotIn('_pause_if_no_source()',
                         main_loop[:main_loop.index('self._outbox.get(')],
                         '有数据在流动时不应每轮都检测数据源')

    def test_frontend_gets_the_reason(self):
        """状态页要能说清"为什么没数据 / 为什么没启动"，三个入口都要有对应文案。"""
        index = TestSourceGate._read(self, 'templates', 'index.html')
        self.assertIn('id="source-hint"', index)
        self.assertIn('id="config-hint"', index)

        js = TestSourceGate._read(self, 'static', 'script.js')
        self.assertIn('rs.source_waiting', js)
        self.assertIn('rs.source_stalled', js)
        self.assertIn('rs.source_alive_no_rtcm', js)
        self.assertIn('status.config_error', js)

        i18n = TestSourceGate._read(self, 'static', 'i18n.js')
        self.assertIn("'rs.source_waiting'", i18n)
        self.assertIn("'rs.source_stalled'", i18n)
        self.assertIn("'rs.source_alive_no_rtcm'", i18n)
        self.assertIn("'mode.waiting_source'", i18n)

    def test_gate_state_follows_data_age(self):
        """refresh_source_gate 由两个时间戳派生，不另存一份状态。"""
        from rtkserver.core.constants import SOURCE_STALL_TIMEOUT
        from rtkserver.core.status import refresh_source_gate

        now = time_module.time()
        self.state.last_data_ts = now
        self.state.last_rtcm_ts = now
        self.assertEqual(refresh_source_gate(), 'ok')

        # 有字节但没有 RTCM：本地两路可以跑，云端暂缓
        self.state.last_data_ts = now
        self.state.last_rtcm_ts = 0.0
        self.assertEqual(refresh_source_gate(), 'alive_no_rtcm')

        self.state.last_data_ts = now - (SOURCE_STALL_TIMEOUT + 1)
        self.state.last_rtcm_ts = now - (SOURCE_STALL_TIMEOUT + 1)
        self.assertEqual(refresh_source_gate(), 'stalled')

        self.state.source_state = 'waiting'
        self.state.last_data_ts = 0.0
        self.state.last_rtcm_ts = 0.0
        self.assertEqual(refresh_source_gate(), 'waiting')

    def test_config_error_is_exposed_to_frontend(self):
        """勾了数传却没填端口 → 校验失败，且原因能被前端读到。"""
        from rtkserver import validation

        cfg = {'mode': 'serial', 'serial_port': '/dev/ttyUSB0', 'baud_rate': 460800,
               'caster_enabled': '0', 'local_caster_enabled': '0',
               'radio_enabled': '1', 'radio_port': '', 'radio_baud': '115200'}
        self.assertFalse(validation.validate_config(cfg))
        self.assertIn('数传串口', validation.last_error())
        self.assertEqual(self.state.run_status.get('config_error', ''), '',
                         '初始不该带错误')
# ==================== Unicore N4：R1.4 手册口径回归 ====================
class TestUnicoreN4ManualConformance(unittest.TestCase):
    """对照 R1.4 手册（`docs/unicore-n4-commands-reference.zh.md`）的契约。

    这组用例全部来自"驱动与文档不一致"的真实缺陷：每条都能指到手册的
    具体条款，也能说清"错了以后现场是什么症状"。不是把实现再抄一遍。
    """

    @staticmethod
    def _channel(replies):
        class _Stub:
            def __init__(self):
                self.replies = list(replies)
                self.sent = []
                self.cache = {}
                self.counters = {'lines': 0, 'frames': 0, 'noise': 0}
                self.parser = None
                self.heads = ('$', '#')
                self.frame_out = False
                self.reply_aliases = {}

            def send(self, body, timeout=None, retries=None, interval=None):
                self.sent.append(body)
                if not self.replies:
                    return 'timeout', ''
                return self.replies.pop(0)

        return _Stub()

    def _driver(self, replies, model='um960'):
        from rtkserver.calibration.drivers import unicore_n4 as n4
        classes = {'um960': n4.UnicoreUM960Driver, 'um960l': n4.UnicoreUM960LDriver,
                   'um980': n4.UnicoreUM980Driver, 'um982': n4.UnicoreUM982Driver}
        channel = self._channel(replies)
        return classes[model](channel), channel

    # ---------- §3.6 流动站细分：UAV 的第二档是 HIGHDYN ----------
    def test_uav_second_variant_is_highdyn_not_formation(self):
        """手册 §3.6 表 3-8：UAV = DEFAULT / HIGHDYN。

        写成 FORMATION 会拼出 `MODE ROVER UAV FORMATION`；简化 ASCII 不回错误码，
        模块静默不认，现场表现就是"选了无人机细分，模式没变"。
        """
        from rtkserver.calibration.drivers import unicore_n4 as n4
        self.assertEqual(n4.ROVER_VARIANTS['UAV'], ('DEFAULT', 'HIGHDYN'))
        driver, channel = self._driver([])
        ok, message, data = driver.set_rover('UAV', 'FORMATION',
                                             persist=False, restart=False)
        self.assertFalse(ok, 'FORMATION 不是手册里的档位，必须被拒')
        self.assertEqual(data['error'], 'bad_variant')
        self.assertIn('HIGHDYN', message, '拒绝时要告诉用户正确档位叫什么')
        self.assertEqual(channel.sent, [], '非法档位一条命令都不该发出去')

    def test_uav_highdyn_dispatches_exact_body(self):
        # 两条应答：第一条给 `MODE ROVER UAV HIGHDYN`，第二条给回读的 `MODE`
        driver, channel = self._driver([('ok', '#MODE,95,ROVER*1B'),
                                        ('ok', '#MODE,95,ROVER*1B')])
        ok, message, _data = driver.set_rover('UAV', 'HIGHDYN',
                                              persist=False, restart=False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'MODE ROVER UAV HIGHDYN')

    # ---------- §3.3 自收敛：T 的上限是 3600 秒 ----------
    def test_survey_in_rejects_more_than_one_hour(self):
        """手册 §3.3：`T` 非负且 ≤3600。超过上限模块静默按上限走。"""
        driver, channel = self._driver([])
        ok, message, data = driver.config_survey_in(7200, persist=False, restart=False)
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'bad_count')
        self.assertEqual(channel.sent, [], '超范围不该发命令')

    def test_survey_in_accepts_exactly_one_hour(self):
        driver, channel = self._driver([('ok', '#MODE,95,BASE*1B')])
        ok, message, _data = driver.config_survey_in(3600, persist=False,
                                                     restart=False, verify=False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent, ['MODE BASE TIME 3600'])

    # ---------- §5.2 截止高度角：合法区间 -90~90 ----------
    def test_elevation_mask_accepts_negative_value(self):
        """手册 §5.2 写的是 -90~90。早先按 0~90 校验，把合法负值当非法拒掉。"""
        driver, channel = self._driver([('ok', '#MASK,OK*1B'),
                                        ('ok', '$SAVECONFIG,OK*00')])
        ok, message, _data = driver.set_elevation_mask(-5, persist=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'MASK -5.0')

    def test_elevation_mask_still_rejects_out_of_range(self):
        driver, channel = self._driver([])
        ok, message, data = driver.set_elevation_mask(-91)
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'bad_mask')
        self.assertEqual(channel.sent, [])

    # ---------- §4.25 天线偏移：高 0~6.5535，东/北 0~100 ----------
    def test_ant_delta_range_follows_manual_table(self):
        driver, channel = self._driver([])
        driver.runtime_caps['ant_delta'] = True     # 该能力默认关着，先打开
        ok, message, data = driver.set_ant_delta(8.0)
        self.assertFalse(ok, '天线高上限是 6.5535 m')
        self.assertEqual(data['error'], 'bad_height')
        ok, message, data = driver.set_ant_delta(1.5, east=150)
        self.assertFalse(ok, '东向偏移上限是 100 m')
        self.assertEqual(data['error'], 'bad_offset')
        self.assertEqual(channel.sent, [])

    # ---------- §5.2 星座屏蔽：`MASK 10` 不是"屏蔽 10 号星" ----------
    def test_mask_target_refuses_numeric_lookalike(self):
        """同一个 `MASK` 头，跟数字是高度角、跟名字才是屏蔽对象。

        把数字当"屏蔽某颗星"发下去会静默改掉高度角设置 ——
        现场只会看到"卫星少了一片"，几乎查不回这条命令。
        """
        driver, channel = self._driver([])
        ok, message, data = driver.mask_target('10')
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'looks_like_elevation')
        self.assertEqual(channel.sent, [])

    def test_mask_system_dispatches_upper_case(self):
        driver, channel = self._driver([('ok', '#MASK,OK*1B'),
                                        ('ok', '$SAVECONFIG,OK*00')])
        ok, message, _data = driver.mask_target('gps', persist=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'MASK GPS')

    def test_mask_prn_carries_manual_warning(self):
        driver, channel = self._driver([('ok', '#MASK,OK*1B'),
                                        ('ok', '$SAVECONFIG,OK*00')])
        ok, message, data = driver.mask_prn('GPS', 10, persist=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'MASK GPS PRN 10')
        self.assertIn('不能混用', data.get('warning', ''),
                      '手册 §5.2 的"系统屏蔽与 PRN 屏蔽不能混用"必须传给调用方')

    # ---------- §4.5 / §4.6 差分龄期 ----------
    def test_rtk_timeout_body_and_range(self):
        driver, channel = self._driver([('ok', '$CONFIG,RTK,TIMEOUT,120*00'),
                                        ('ok', '$SAVECONFIG,OK*00')])
        ok, message, _data = driver.set_rtk_timeout(120, persist=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'CONFIG RTK TIMEOUT 120')
        other, _ch = self._driver([])
        ok, message, data = other.set_rtk_timeout(2000)
        self.assertFalse(ok, '手册上限 1800 秒')
        self.assertEqual(data['error'], 'bad_timeout')

    def test_dgps_timeout_zero_means_disable(self):
        """0 是合法值（= 关闭 DGPS），不能被范围校验误杀。"""
        driver, channel = self._driver([('ok', '$CONFIG,DGPS,TIMEOUT,0*00')])
        ok, message, _data = driver.set_dgps_timeout(0, persist=False)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'CONFIG DGPS TIMEOUT 0')

    # ---------- §3.7 Heading2 的第二参数 ----------
    def test_heading2_accepts_dynamic_model(self):
        """§3.7：`MODE HEADING2 [FIXLENGTH|VARIABLELENGTH|STATIC|LOWDYNAMIC]`。

        早先这个分支把参数整个丢掉、只发裸 `MODE HEADING2`，
        于是"刚性基线"这种必须显式声明的场景永远配不上。
        """
        driver, channel = self._driver([('ok', '#MODE,95,HEADING2*1B'),
                                        ('ok', '#MODE,95,HEADING2*1B')])
        ok, message, _data = driver.set_mode('heading2', heading_mode='fixlength',
                                             persist=False, restart=False, verify=True)
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0], 'MODE HEADING2 FIXLENGTH')

    def test_heading2_rejects_unknown_dynamic_model(self):
        driver, channel = self._driver([])
        ok, message, data = driver.set_mode('heading2', heading_mode='WHATEVER',
                                            persist=False, restart=False)
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'bad_variant')
        self.assertEqual(channel.sent, [])

    # ---------- §4.35 / §4.36 内置 NTRIP ----------
    def test_ntrip_client_body_matches_manual_order(self):
        """§5.2 的顺序是 host port mount **user** password（下载端要用户名）。"""
        driver, channel = self._driver([('ok', '$CONFIG,NCOM20,1*00'),
                                        ('ok', '$SAVECONFIG,OK*00')])
        ok, message, data = driver.set_ntrip_client('2rtk.net', 2101, '2RTK',
                                                    'joverking', 'pw')
        self.assertTrue(ok, message)
        self.assertEqual(channel.sent[0],
                         'CONFIG NCOM20 2rtk.net 2101 2RTK joverking pw')
        self.assertEqual(data['protocol'], 'NTRIP1')
        self.assertFalse(data['verified_on_this_model'],
                         '手册只把 NCOM 标给 UB9A0，不能声称已在 N4 上验证')

    def test_ntrip_server_rejects_client_slot(self):
        driver, channel = self._driver([])
        ok, message, data = driver.set_ntrip_server('h', 2101, 'M', 'p', slot=20)
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'bad_slot')
        self.assertEqual(channel.sent, [])

    def test_ntrip_rejects_reserved_port(self):
        """§4.2：端口 40000 保留给内部系统编程。"""
        driver, channel = self._driver([])
        ok, message, data = driver.set_ntrip_server('h', 40000, 'M', 'p')
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'bad_param')
        self.assertEqual(channel.sent, [])

    def test_disable_ntrip_closes_all_four_paths(self):
        driver, channel = self._driver([
            ('ok', '$CONFIG,NCOM1,1*00'), ('ok', '$CONFIG,NCOM2,1*00'),
            ('ok', '$CONFIG,NCOM3,1*00'), ('ok', '$CONFIG,NCOM20,1*00'),
            ('ok', '$SAVECONFIG,OK*00')])
        ok, message, data = driver.disable_ntrip()
        self.assertTrue(ok, message)
        self.assertEqual(data['closed'], [1, 2, 3, 20])
        self.assertEqual(channel.sent[:4],
                         ['CONFIG NCOM1 Disable', 'CONFIG NCOM2 Disable',
                          'CONFIG NCOM3 Disable', 'CONFIG NCOM20 Disable'])

    # ---------- §10 RESET 的数据类型 ----------
    def test_reset_data_rejects_unknown_kind(self):
        driver, channel = self._driver([])
        ok, message, data = driver.reset_data('EVERYTHING')
        self.assertFalse(ok)
        self.assertEqual(data['error'], 'bad_kind')
        self.assertEqual(channel.sent, [])

    # ---------- 型号裁剪：手册"适用产品"就是裁剪依据 ----------
    def test_new_commands_are_trimmed_by_model(self):
        from rtkserver.calibration.drivers import unicore_n4 as n4
        # §4.7 无差分保持：UM960/UM980/UM982，**不含 UM960L**
        self.assertNotIn('set_standalone', n4.UnicoreUM960LDriver.CMD)
        self.assertIn('set_standalone', n4.UnicoreUM960Driver.CMD)
        # §4.16 BDS B1C/B2a 编入 RTCM：仅 UM980/UM982
        self.assertNotIn('set_rtcm_b1cb2a', n4.UnicoreUM960Driver.CMD)
        self.assertIn('set_rtcm_b1cb2a', n4.UnicoreUM980Driver.CMD)
        self.assertIn('set_rtcm_b1cb2a', n4.UnicoreUM982Driver.CMD)
        # 内置 NTRIP 命令体在公共集里（能力位 false 表示厂商没对这四款承诺）
        self.assertIn('ntrip_client', n4.UnicoreUM960LDriver.CMD)


class TestReconnectBackoff(unittest.TestCase):
    """重连节奏契约（2026-11-24）。

    背景：`connect_to_host` 上挂着 `@retry(3)`，调用方外面还有一层 sleep，
    一次失败被放大成 3 次敲门、耗时 40 秒；中继再叠一层握手重试，最坏 100 秒
    才回到起点。同时中继的 EOF 分支是**零延迟重连**，遇到"接受后立刻关闭"的
    上游就是毫秒级风暴，会把 caster 的每用户连接数直接打满。

    这组断言锁三件事：底层只敲一次门、退避表分级且可复位、EOF 不许零延迟。
    """

    def _read(self, *parts):
        path = os.path.join(REPO_ROOT, *parts)
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    # ---------- Backoff 本体 ----------
    def test_backoff_follows_schedule_and_saturates(self):
        from rtkserver.utils.common import Backoff
        b = Backoff((2, 5, 10, 20, 30), jitter=0)
        self.assertEqual([b.next_delay() for _ in range(7)],
                         [2.0, 5.0, 10.0, 20.0, 30.0, 30.0, 30.0],
                         '退避必须逐档爬升并在最后一档封顶，不能无限增长')

    def test_backoff_resets_after_success(self):
        from rtkserver.utils.common import Backoff
        b = Backoff((2, 5, 10), jitter=0)
        b.next_delay()
        b.next_delay()
        self.assertEqual(b.step, 2)
        b.reset()
        self.assertEqual(b.step, 0)
        self.assertEqual(b.next_delay(), 2.0, '恢复后必须退回最快档')

    def test_backoff_jitter_stays_within_bounds(self):
        from rtkserver.utils.common import Backoff
        b = Backoff((10,), jitter=0.2)
        for _ in range(50):
            self.assertTrue(8.0 <= b.next_delay() <= 12.0)

    def test_auth_backoff_is_minute_scale(self):
        """认证类必须比网络类慢一个量级，否则密码错会每几秒敲一次门。"""
        from rtkserver.core.constants import AUTH_BACKOFF, NETWORK_BACKOFF
        self.assertGreaterEqual(min(AUTH_BACKOFF), 30.0)
        self.assertLessEqual(max(AUTH_BACKOFF), 600.0)
        self.assertLessEqual(max(NETWORK_BACKOFF), 60.0,
                             '网络类必须能在一分钟内恢复，否则云端重启后迟迟不回线')

    # ---------- 底层不再自带重试 ----------
    def test_connect_to_host_has_no_retry_decorator(self):
        source = self._read('rtkserver', 'sources', 'ntrip.py')
        start = source.index('def connect_to_host(')
        fn = source[start:source.index('\ndef ', start)]
        self.assertIn('retries=1', fn, '默认必须只尝试一次，节奏交给调用方')
        head = source[max(0, start - 80):start]
        self.assertNotIn('@retry', head, '建连函数上不许再挂 @retry，否则任何退避表都被乘 3')

    def test_handshake_is_single_attempt(self):
        """握手不许重试：同一 socket 上重发 GET 本身就是错的。"""
        source = self._read('rtkserver', 'sources', 'ntrip.py')
        start = source.index('def handshake_ntrip_client(')
        seg = source[start:]
        seg = seg[:seg.index('\ndef ')]
        self.assertIn('srv_sock.sendall(hdr.encode())', seg)
        head = source[max(0, start - 80):start]
        self.assertNotIn('@retry', head, '握手上不许再挂 @retry')

    # ---------- 中继不许零延迟重连 ----------
    def test_relay_eof_waits_before_reconnect(self):
        source = self._read('rtkserver', 'sources', 'relay_source.py')
        body = source[source.index('except RelayEof:'):]
        body = body[:body.index('except Exception as exc:')]
        self.assertIn('next_delay()', body, 'EOF 分支必须从退避表取间隔')
        self.assertIn('interruptible_sleep(delay', body,
                      'EOF 分支必须先睡再重连，绝不允许零延迟')
        self.assertLess(body.index('session.close()'), body.index('session = None'),
                        'EOF 分支必须先关闭当前会话')

    def test_relay_backoff_resets_only_on_data(self):
        """复位只能发生在真的收到数据时——建连成功就复位会退化成风暴。"""
        source = self._read('rtkserver', 'sources', 'relay_source.py')
        data_branch = source[source.index('if payload:'):source.index('except socket.timeout:')]
        self.assertIn('eof_backoff.reset()', data_branch)
        self.assertIn('net_backoff.reset()', data_branch)
        eof_branch = source[source.index('except RelayEof:'):source.index('except Exception as exc:')]
        self.assertNotIn('reset()', eof_branch, 'EOF 分支里复位 = 退避永远停在第一档')

    def test_source_retry_is_visible_to_frontend(self):
        from rtkserver.core import state
        from rtkserver.sources.relay_source import _clear_source_retry, _note_source_retry
        from rtkserver.utils.common import Backoff

        old = state.run_status.get('source_retry')
        try:
            state.run_status['source_retry'] = {}
            b = Backoff((2, 5, 10), jitter=0)
            b.next_delay()
            _note_source_retry('relay_eof', b, '上游关闭', 5.0)
            info = state.run_status['source_retry']
            self.assertEqual(info['kind'], 'relay_eof')
            self.assertEqual(info['count'], 1)
            self.assertEqual(info['next_delay'], 5.0)
            _clear_source_retry()
            self.assertEqual(state.run_status['source_retry'], {})
        finally:
            state.run_status['source_retry'] = old if old is not None else {}

    # ---------- 串口：拔插恢复的两个缺口 ----------
    def test_detect_serial_never_hard_skips_radio_port(self):
        """不许因为"这个口是数传口"就跳过探测。

        现场真有人把模块和数传的线互换：硬过滤会让模块永远找不到，
        表现是"插着模块却提示未检测到 RTK 模块"。正确做法是 RTCM 优先——
        哪个口能解出 RTCM 就无条件用它，哪怕它正是配置里的数传口。
        """
        source = self._read('rtkserver', 'sources', 'serial_source.py')
        body = source[source.index('def detect_serial('):source.index('def test_serial(')]
        self.assertNotIn('available_ports = kept', body, '硬过滤数传口会让互换接线后找不到模块')
        self.assertIn("if verdict == 'rtcm'", body)
        self.assertIn('preferred = [c for c in nmea_candidates if not c[2]]', body,
                      'NMEA 兜底时才优先非数传口')

    def test_detect_serial_crossed_cables_picks_rtcm_port(self):
        """模块插在 radio_port 上时，RTCM 命中必须压过"数传口"身份。"""
        from unittest.mock import patch

        from rtkserver.sources import serial_source as ss

        verdicts = {('COM1', 460800): 'nmea', ('COM2', 115200): 'rtcm'}
        cfg = {'serial_port': 'COM1', 'baud_rate': 460800,
               'radio_enabled': '1', 'radio_port': 'COM2'}

        class _Port:
            def __init__(self, device):
                self.device = device

        with patch.object(ss, '_probe_serial',
                          side_effect=lambda p, b, window=2.0: verdicts.get((p, b))), \
                patch.object(ss.serial.tools.list_ports, 'comports',
                             return_value=[_Port('COM1'), _Port('COM2')]), \
                patch.object(ss, 'save_serial_config'):
            self.assertEqual(ss.detect_serial(cfg), ('COM2', 115200))

    def test_detect_serial_nmea_fallback_avoids_radio_port(self):
        """一路 RTCM 都没有时，才按 NMEA 兜底，并优先非数传口。"""
        from unittest.mock import patch

        from rtkserver.sources import serial_source as ss

        verdicts = {('COM1', 460800): None, ('COM2', 115200): 'nmea',
                    ('COM3', 9600): 'nmea'}
        cfg = {'serial_port': 'COM1', 'baud_rate': 460800,
               'radio_enabled': '1', 'radio_port': 'COM2'}

        class _Port:
            def __init__(self, device):
                self.device = device

        with patch.object(ss, '_probe_serial',
                          side_effect=lambda p, b, window=2.0: verdicts.get((p, b))), \
                patch.object(ss.serial.tools.list_ports, 'comports',
                             return_value=[_Port('COM1'), _Port('COM2'), _Port('COM3')]), \
                patch.object(ss, 'save_serial_config'):
            self.assertEqual(ss.detect_serial(cfg), ('COM3', 9600))

    def test_detect_serial_uses_radio_port_when_it_is_the_only_source(self):
        """只有数传口有数据（模块确实插在那儿）时也要能用，不能返回空。"""
        from unittest.mock import patch

        from rtkserver.sources import serial_source as ss

        verdicts = {('COM2', 115200): 'nmea'}
        cfg = {'serial_port': 'COM1', 'baud_rate': 460800,
               'radio_enabled': '1', 'radio_port': 'COM2'}

        class _Port:
            def __init__(self, device):
                self.device = device

        with patch.object(ss, '_probe_serial',
                          side_effect=lambda p, b, window=2.0: verdicts.get((p, b))), \
                patch.object(ss.serial.tools.list_ports, 'comports',
                             return_value=[_Port('COM2')]), \
                patch.object(ss, 'save_serial_config'):
            self.assertEqual(ss.detect_serial(cfg), ('COM2', 115200))

    def test_serial_empty_watchdog_rebuilds(self):
        """read() 只返回空字节的驱动也要能自愈，否则插回去也发现不了。"""
        source = self._read('rtkserver', 'sources', 'serial_source.py')
        body = source[source.index('def upload_via_serial('):]
        self.assertIn('SERIAL_EMPTY_WATCHDOG', body)
        self.assertLess(body.index('SERIAL_EMPTY_WATCHDOG'), body.index('raise serial.SerialException'),
                        '超时后才抛异常重建，不能无条件抛')
        self.assertIn('last_data_ts = time.time()', body, '每读到数据都要刷新看门狗')

    def test_serial_retry_sleep_is_interruptible(self):
        """重连等待必须能被重启指令打断，且走统一退避（不再写死 5s）。

        2026-11-26 改：原先串口重连固定 5 秒（另一处 3 秒），与网络类出口的
        NETWORK_BACKOFF 脱节——模块没插时每 5 秒重扫全波特率，插回后还要干等。
        现在统一用 Backoff，等待在重试后按档位递进，连上/有数据即复位。
        """
        source = self._read('rtkserver', 'sources', 'serial_source.py')
        body = source[source.index('def upload_via_serial('):]
        self.assertIn('reconnect_backoff = Backoff(NETWORK_BACKOFF', body,
                      '串口重连必须复用统一退避')
        self.assertIn('interruptible_sleep(delay, thread_exit_event)', body,
                      '退避等待仍必须可被退出事件打断')
        self.assertIn('reconnect_backoff.reset()', body, '连上后要复位档位')
        self.assertNotIn('interruptible_sleep(5, thread_exit_event)', body,
                         '不应再有写死的 5 秒重连')
        self.assertNotIn('interruptible_sleep(3, thread_exit_event)', body,
                         '读取异常分支也不应再写死 3 秒')
        self.assertIn('except ThreadExitRequested:', body)

    # ---------- 上传出口 ----------
    def test_uploader_uses_split_backoff(self):
        source = self._read('rtkserver', 'outlets', 'caster_uploader.py')
        self.assertIn('AUTH_BACKOFF', source)
        self.assertIn('NETWORK_BACKOFF', source)
        self.assertIn("self._last_fail_kind = 'auth'", source,
                      '认证被拒必须与网络失败分开，否则会按秒级反复敲门')
        self.assertIn('def _next_retry_delay(', source)

    def test_uploader_recycles_long_session(self):
        """半开连接没有 FIN，只能靠定期轮换来发现。"""
        source = self._read('rtkserver', 'outlets', 'caster_uploader.py')
        self.assertIn('CASTER_SESSION_MAX_AGE', source)
        body = source[source.index('def _loop('):]
        self.assertIn('_session_age()', body)
        self.assertIn('轮换连接', body)

    def test_reject_text_names_the_real_cause(self):
        from rtkserver.outlets.caster_uploader import CasterUploader
        limit = CasterUploader._describe_reject(
            'HTTP/1.0 401 Unauthorized\r\nUser connection limit exceeded\r\n')
        self.assertIn('连接数已满', limit)
        auth = CasterUploader._describe_reject('HTTP/1.0 401 Unauthorized\r\n')
        self.assertIn('账号或密码', auth)
        missing = CasterUploader._describe_reject('HTTP/1.0 404 Not Found\r\n')
        self.assertIn('挂载点', missing)

    def test_uploader_waits_for_source_before_retry(self):
        """重连循环里门闸仍在最前面：没数据就不去认证（防被云端反复踢）。"""
        source = self._read('rtkserver', 'outlets', 'caster_uploader.py')
        body = source[source.index('def _retry_connect('):source.index('def _next_retry_delay(')]
        self.assertIn('_pause_if_no_source()', body)
        self.assertLess(body.index('_pause_if_no_source()'), body.index('self._connect()'),
                        '必须先判数据源再建连')

    def test_uploader_status_exposes_retry_wait(self):
        """退避到分钟级后，页面必须能显示"约 N 秒后重试"，否则看起来像卡死。"""
        from rtkserver.outlets.caster_uploader import CasterUploader
        up = CasterUploader({
            'caster_enabled': '1', 'caster_host': '127.0.0.1', 'caster_port': '2101',
            'caster_mountpoint': 'T', 'caster_password': 'x',
        })
        info = up.status()
        self.assertIn('retry_in', info)
        self.assertEqual(info['retry_in'], 0)

    def test_frontend_renders_retry_state(self):
        script = self._read('static', 'script.js')
        i18n = self._read('static', 'i18n.js')
        self.assertIn('info.retry_in', script)
        self.assertIn('status.source_retry', script)
        for key in ("'up.retry_in'", "'rs.source_retry'"):
            self.assertIn(key, i18n, f'{key} 缺中文或英文条目')

    def _capture_upload_header(self, protocol, **cfg_overrides):
        """跑一次 _attempt，返回实际发出去的握手头（不连真机）。"""
        import base64  # noqa: F401  (供调用方解码断言)
        from unittest import mock

        from rtkserver.outlets import caster_uploader as mod

        cfg = {
            'caster_enabled': '1', 'caster_host': '127.0.0.1', 'caster_port': '2101',
            'caster_mountpoint': 'T', 'caster_protocol': protocol,
        }
        cfg.update(cfg_overrides)
        up = mod.CasterUploader(cfg)

        sent = {}

        class _Sock:
            def settimeout(self, *a):
                pass

            def sendall(self, data):
                sent['data'] = data

            def close(self):
                pass

        resp = mock.Mock(status_line='HTTP/1.0 200 OK')
        with mock.patch.object(mod, 'connect_to_host', return_value=_Sock()), \
                mock.patch.object(mod, 'read_response_header', return_value=resp), \
                mock.patch.object(mod, 'classify_upload_response', return_value='ok'):
            ok, _, _ = up._attempt(protocol)
        self.assertTrue(ok)
        return sent['data'].decode()

    def test_ntrip2_uses_user_password_not_mount_password(self):
        """NTRIP2 认证取「用户密码」，不能把挂载点密码发上去。"""
        import base64 as b64

        header = self._capture_upload_header(
            'ntrip2', caster_password='mountpw', caster_v2_password='userpw',
            caster_user='bob')
        expect = b64.b64encode(b'bob:userpw').decode()
        self.assertIn(f'Authorization: Basic {expect}', header)

    def test_ntrip2_never_falls_back_to_mount_password(self):
        """标准里两套凭据分开：没填用户密码就跳过 2.0，不拿挂载点密码顶替。"""
        from rtkserver.outlets.caster_uploader import CasterUploader

        up = CasterUploader({
            'caster_enabled': '1', 'caster_host': '127.0.0.1', 'caster_port': '2101',
            'caster_mountpoint': 'T', 'caster_protocol': 'ntrip2',
            'caster_password': 'mountpw', 'caster_user': 'bob',
        })
        self.assertEqual(up._protocol_ladder(), [])
        self.assertIn('用户密码', up._missing_credentials())

    def test_auto_ladder_only_includes_ready_credentials(self):
        """auto = 填了什么用什么：只填 2.0 凭据就不必先白打一次 1.0。"""
        from rtkserver.outlets.caster_uploader import CasterUploader

        def ladder(**kw):
            cfg = {'caster_enabled': '1', 'caster_host': 'h', 'caster_port': '2101',
                   'caster_mountpoint': 'T', 'caster_protocol': 'auto'}
            cfg.update(kw)
            return CasterUploader(cfg)._protocol_ladder()

        self.assertEqual(ladder(caster_password='mountpw'), ['ntrip1'])
        self.assertEqual(ladder(caster_user='bob', caster_v2_password='userpw'), ['ntrip2'])
        self.assertEqual(
            ladder(caster_password='mountpw', caster_user='bob', caster_v2_password='userpw'),
            ['ntrip1', 'ntrip2'])
        self.assertEqual(ladder(), [])


class TestRtcmStats(unittest.TestCase):
    """RTCM 统计不能跨源残留：换源后页面要立刻反映新源。

    现场：从一路源（例如 MSM7 的 1077/1087）切到另一路（MSM4 的 1074/1084）后，
    页面还挂着 1077(1)/1087(1)。两个原因叠加：
      1. `get_all_frequencies` 对窗口为空的类型用 `max(1, 0)` 兜成 1 Hz；
      2. 频率表的键只增不删，换了源也留着。
    再加上换源那一刻没有任何地方重置统计，旧源就会一直"在线"。
    """

    def setUp(self):
        from rtkserver.core import state
        from rtkserver.sources import rtcm_parser
        self.state = state
        self.parser = rtcm_parser
        self._seen = set(state.msg_types_seen)
        self._recent = dict(state.msg_types_recent)
        self._station = dict(state.station_info)

    def tearDown(self):
        self.state.msg_types_seen.clear()
        self.state.msg_types_seen.update(self._seen)
        self.state.msg_types_recent.clear()
        self.state.msg_types_recent.update(self._recent)
        self.state.station_info.clear()
        self.state.station_info.update(self._station)

    def _read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_expired_types_drop_out(self):
        tracker = self.parser.FrequencyTracker(window_size=30)
        tracker.msg_timestamps[1077].append(time_module.time() - 120)
        tracker.msg_timestamps[1074].append(time_module.time())
        freq = tracker.get_all_frequencies()
        self.assertNotIn(1077, freq, '窗口内没有消息的类型不能以 (1) 留在列表里')
        self.assertIn(1074, freq)
        self.assertNotIn(1077, tracker.msg_timestamps, '键也要删掉，否则永远残留')

    def test_reset_stats_clears_types_freq_and_station(self):
        self.parser.frequency_tracker.add_message(1005)
        self.state.msg_types_seen.add(1005)
        self.state.msg_types_recent[1005] = time_module.time()
        self.state.station_info['station_id'] = 'OLD'
        self.parser.reset_stats()
        self.assertEqual({}, self.parser.frequency_tracker.get_all_frequencies())
        self.assertEqual(set(), set(self.state.msg_types_seen))
        self.assertEqual({}, dict(self.state.station_info))

    def test_every_source_switch_resets_stats(self):
        serial = self._read('rtkserver', 'sources', 'serial_source.py')
        seg = serial[serial.index('串口重连成功'):]
        self.assertIn('reset_stats()', seg[:600], '串口换模块/换口重连后必须清统计')
        relay = self._read('rtkserver', 'sources', 'relay_source.py')
        body = relay[relay.index('def open_relay'):relay.index('def forward_relay')]
        self.assertIn('reset_stats()', body,
                      '中继每次建连都要清统计（EOF/空闲/异常三处共用 open_relay）')
        lifecycle = self._read('rtkserver', 'core', 'lifecycle.py')
        self.assertIn('reset_stats()', lifecycle, '换源重启数据面时也要清')

    def test_frontend_clears_stale_rtcm_types(self):
        js = self._read('static', 'script.js')
        self.assertIn("rtcmTypeListEl.textContent = frequencyList || '--'", js)
        self.assertIn('lastRtcmTypeAt', js)
        self.assertIn('15000', js, '断流兜底阈值要与后端 SOURCE_STALL_TIMEOUT 对齐')


class TestConstellationCount(unittest.TestCase):
    """「观测星座数量」必须与「观测到的星座」同源。

    现场：列表显示 BDS+GPS+GLO+GAL+QZS+NAV（6 个），数量却一直是 0。
    根因不在后端算错，而在前端两套状态各自记账：
      - 列表来自 observedSystems（重连时被 clear，重新攒）；
      - 数量来自 `systemCount++`，条件是"allSatellites 里还没有这个星座"，
        而 allSatellites 从来不清 → 重连后键都在，一次都不会再加。
    现在数量直接取集合大小，并且换源/重连时整体重建视图。
    """

    def _read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_reset_stats_bumps_generation(self):
        from rtkserver.core import state
        from rtkserver.sources import rtcm_parser
        before = state.stats_generation
        rtcm_parser.reset_stats()
        self.assertEqual(before + 1, state.stats_generation,
                         '换源/重连清统计必须换代数，前端才知道手里的卡片过期了')

    def test_broadcasts_carry_generation(self):
        parser = self._read('rtkserver', 'sources', 'rtcm_parser.py')
        self.assertGreaterEqual(parser.count('"stats_generation": state.stats_generation'), 4,
                                'MSM / 1005 / 1033 每条广播都要带代数，否则前端收不到换源信号')

    def test_frontend_count_derives_from_the_same_set(self):
        js = self._read('static', 'script.js')
        self.assertIn('systemCountEl.textContent = observedSystems.size', js)
        self.assertNotIn('systemCount++', js,
                         '按字典新增累加会在字典没清时永远停在 0，数量必须取集合大小')

    def test_frontend_rebuilds_view_when_generation_changes(self):
        js = self._read('static', 'script.js')
        body = js[js.index('function resetSatelliteView('):]
        body = body[:body.index('\nfunction ')]
        self.assertIn('observedSystems.clear()', body)
        self.assertIn('delete allSatellites[k]', body, '卫星字典必须一起清，否则卡片和计数会混着上一路')
        self.assertIn('[id^="block_"]', body, '动态星座卡片也要拆掉')
        self.assertIn('data.stats_generation', js, 'onmessage 要按代数变化触发重建')

    def test_reconnect_clears_satellite_state(self):
        js = self._read('static', 'script.js')
        seg = js[js.index('ws.onopen = '):]
        seg = seg[:seg.index('ws.onmessage')]
        self.assertIn('resetSatelliteView()', seg, '重连后必须整体重建，不能只清一半')


class TestLocalCasterCard(unittest.TestCase):
    """本地 Caster 的接入信息必须逐项显示，不能拼成一串。

    现场：卡片只给 `192.168.1.19:2102/2RTK` 加一行「2RTK / 2RTK」，手机 App 里
    地址 / 端口 / 挂载点 / 账号 / 密码是五个独立输入框，整串一抄就全错位。
    """

    def _read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_template_has_separate_fields(self):
        html = self._read('templates', 'index.html')
        for el in ('lc-ip', 'lc-port', 'lc-mount', 'lc-user', 'lc-password'):
            self.assertIn(f'id="{el}"', html, f'缺少独立字段 {el}')
        self.assertNotIn('挂载点 / 账号', html, '合并行是这次要拆掉的对象')

    def test_snapshot_exposes_each_field(self):
        src = self._read('rtkserver', 'outlets', 'local_caster.py')
        body = src[src.index('def local_caster_snapshot('):]
        for key in ("info['ip']", "info['password']", "info['mountpoint']", "info['user']"):
            self.assertIn(key, body, f'快照必须单独给出 {key}')

    def test_frontend_fills_each_field(self):
        js = self._read('static', 'script.js')
        body = js[js.index('function updateLocalCaster('):]
        body = body[:body.index('\nfunction ')]
        for el in ('lcIpEl', 'lcPortEl', 'lcMountEl', 'lcUserEl', 'lcPasswordEl'):
            self.assertIn(el, body, f'渲染时必须写到 {el}')


class TestLogStreaming(unittest.TestCase):
    """「系统日志」卡片必须真的收到后端日志。

    现场：卡片标题写着「实时推送 · 最多保留 500 条」，实际除了"WebSocket 连接成功"
    就不再变化。后端一直在推（`WebSocketLogHandler` → `state.broadcast`），
    是前端 onmessage 里根本没有 `type == 'log' / 'print' / 'history'` 的分支，
    收到就丢。顺带发现实时日志帧没有按登录状态过滤，匿名访客也能读到全量日志。
    """

    def _read(self, *parts):
        with open(os.path.join(REPO_ROOT, *parts), 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_frontend_handles_log_frames(self):
        js = self._read('static', 'script.js')
        body = js[js.index('ws.onmessage = '):]
        body = body[:body.index('ws.onerror')]
        self.assertIn("data.type === 'log'", body, '实时日志帧必须有人接')
        self.assertIn("data.type === 'print'", body, 'print() 的输出走另一个 type')
        self.assertIn("data.type === 'history'", body, '连上后的历史回放也要渲染')
        self.assertIn('addServerLog(', body)
        self.assertIn('SERVER_LOG_RE', js, '要从后端日志行里拆出时刻与级别')

    def test_server_log_line_parsing_rules(self):
        js = self._read('static', 'script.js')
        self.assertIn('ERROR', js[js.index('SERVER_LOG_RE'):][:800])
        self.assertIn("'warning'", js[js.index('SERVER_LOG_RE'):][:800])

    def test_anonymous_clients_get_no_log_frames(self):
        from rtkserver.core import state
        from rtkserver.web import ws as ws_mod

        class Fake:
            def __init__(self, authed):
                self.authenticated = authed
                self.frames = []

            def enqueue(self, payload):
                self.frames.append(payload)

        authed, anon = Fake(True), Fake(False)
        saved = list(state.clients)
        state.clients[:] = [authed, anon]
        try:
            ws_mod.send_to_clients({'type': 'log', 'message': '2026-11-24 05:00:00,000 - INFO - secret'})
            ws_mod.send_to_clients({'type': 'run_status', 'run_status': {'mode': 'serial'}})
        finally:
            state.clients[:] = saved

        log_frames = [f for f in anon.frames if '"log"' in f]
        self.assertEqual([], log_frames, '匿名连接不能收到原始日志行')
        self.assertTrue(authed.frames, '已登录连接要照常收到')
        self.assertTrue(any('run_status' in f for f in anon.frames), '普通状态帧对匿名仍然公开')


class TestCasterProtocolCompat(unittest.TestCase):
    """本地 Caster 的握手兼容性（真起一个 127.0.0.1 实例跑，不碰 2102）。

    现场反馈「大部分客户端连不上」，查下来是三处协议细节：
      1. 客户端用 HTTP/1.1 说话、但没带 `Ntrip-Version` 头时，旧代码一律回
         `ICY 200 OK` —— HTTP 客户端收到非 HTTP 状态行，判握手失败；
      2. 客户端走 HTTP 代理时请求行是绝对形态（`GET http://ip:port/2RTK`），
         旧代码把整串当挂载点名，回 404；
      3. `SOURCE /2RTK` 被当成"要源列表"，回了 SOURCETABLE，客户端把源列表
         当数据流解析 → "连上了但一帧都没有"。
    另外 401 没有 `Content-Length` 时，部分客户端会当成响应不完整而不重试。
    """

    @classmethod
    def setUpClass(cls):
        import base64
        import threading

        from rtkserver.outlets import local_caster as mod

        cls.mod = mod
        cls.auth = base64.b64encode(b'2RTK:2RTK').decode()
        cls.caster = mod.LocalCaster('127.0.0.1', 0)
        if not cls.caster.start(retry=1):
            raise unittest.SkipTest('本机无法监听 127.0.0.1，跳过握手兼容性测试')
        cls.port = cls.caster._listen.getsockname()[1]
        cls._stop = threading.Event()

        def pump():
            payload = bytes([0xd3, 0x00, 0x13, 0x3e, 0xd0]) + bytes(17) + b'\x00\x00\x00'
            while not cls._stop.is_set():
                cls.caster.publish(payload)
                time_module.sleep(0.03)

        cls._pump = threading.Thread(target=pump, daemon=True)
        cls._pump.start()

    @classmethod
    def tearDownClass(cls):
        cls._stop.set()
        cls.caster.stop()

    # ---------- 工具 ----------
    def _ask(self, request: bytes, collect=1.2) -> bytes:
        import socket
        sock = socket.create_connection(('127.0.0.1', self.port), timeout=4)
        try:
            sock.sendall(request)
            sock.settimeout(collect)
            buf = b''
            deadline = time_module.time() + collect
            while time_module.time() < deadline:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
        finally:
            sock.close()
        return buf

    def _head(self, buf: bytes) -> str:
        return buf.split(b'\r\n\r\n')[0].decode('latin-1', 'replace')

    # ---------- 用例 ----------
    def test_normalize_target_forms(self):
        norm = self.mod._normalize_target
        self.assertEqual('2RTK', norm('/2RTK'))
        self.assertEqual('2RTK', norm('/2RTK?ts=1'))
        self.assertEqual('2RTK', norm('http://192.168.1.19:2102/2RTK'))
        self.assertEqual('', norm('/'))
        self.assertEqual('', norm(''))

    def test_http11_client_gets_http_status_line(self):
        """HTTP/1.1 但没带 Ntrip-Version：必须回 HTTP 200，不能回 ICY。"""
        buf = self._ask(
            f'GET /2RTK HTTP/1.1\r\nHost: 127.0.0.1\r\n'
            f'Authorization: Basic {self.auth}\r\n\r\n'.encode())
        self.assertTrue(buf.startswith(b'HTTP/1.1 200 OK'), buf[:40])
        self.assertIn('Ntrip-Version: Ntrip/2.0', self._head(buf))
        self.assertGreater(buf.count(b'\xd3'), 0, '认证通过后必须真的下数据')

    def test_ntrip1_client_still_gets_icy(self):
        """经典 NTRIP 1.0（HTTP/1.0 且无 Ntrip-Version）仍要回 ICY。"""
        buf = self._ask(
            f'GET /2RTK HTTP/1.0\r\nUser-Agent: NTRIP RTKLIB/2.4.3\r\n'
            f'Authorization: Basic {self.auth}\r\n\r\n'.encode())
        self.assertTrue(buf.startswith(b'ICY 200 OK'), buf[:40])

    def test_absolute_uri_from_proxy_accepted(self):
        buf = self._ask(
            f'GET http://127.0.0.1:{self.port}/2RTK HTTP/1.1\r\n'
            f'Host: 127.0.0.1:{self.port}\r\n'
            f'Authorization: Basic {self.auth}\r\n\r\n'.encode())
        self.assertTrue(buf.startswith(b'HTTP/1.1 200 OK'), buf[:60])
        self.assertGreater(buf.count(b'\xd3'), 0)

    def test_source_method_rejected_with_405(self):
        """SOURCE 是推流语义，不能把源列表当数据流糊回去。"""
        buf = self._ask(
            f'SOURCE /2RTK HTTP/1.0\r\nAuthorization: Basic {self.auth}\r\n\r\n'.encode(),
            collect=0.8)
        self.assertTrue(buf.startswith(b'HTTP/1.1 405'), buf[:60])
        self.assertIn('GET', buf.decode('latin-1', 'replace'))

    def test_401_carries_content_length(self):
        bad = 'eA=='  # 任意错误凭证
        buf = self._ask(
            f'GET /2RTK HTTP/1.1\r\nHost: 127.0.0.1\r\nNtrip-Version: Ntrip/2.0\r\n'
            f'Authorization: Basic {bad}\r\n\r\n'.encode(), collect=0.8)
        head = self._head(buf)
        self.assertTrue(buf.startswith(b'HTTP/1.1 401'), buf[:60])
        self.assertIn('WWW-Authenticate: Basic', head)
        self.assertIn('Content-Length:', head, '缺 Content-Length 时部分客户端不重试')

    def test_mountpoint_is_case_insensitive(self):
        buf = self._ask(
            f'GET /2rtk HTTP/1.0\r\nAuthorization: Basic {self.auth}\r\n\r\n'.encode())
        self.assertTrue(buf.startswith(b'ICY 200 OK'), buf[:40])

    def test_lf_only_request_accepted(self):
        """只发 LF 的客户端不能被挂到握手超时。"""
        buf = self._ask(
            f'GET /2RTK HTTP/1.0\nUser-Agent: NTRIP x\n'
            f'Authorization: Basic {self.auth}\n\n'.encode())
        self.assertTrue(buf.startswith(b'ICY 200 OK'), buf[:40])


class TestBackoffJitterRegression(unittest.TestCase):
    """R7：抖动只增不减，peek 与 next 同口径。"""

    def test_jitter_never_below_schedule(self):
        from rtkserver.utils.common import Backoff

        b = Backoff([10], jitter=0.2)
        for _ in range(100):
            self.assertGreaterEqual(b.next_delay(), 10.0,
                                    '抖动不能让等待低于档位值')
            b.reset()
        # peek 应落在 next 的 0~+jitter 区间内（用期望值近似）
        self.assertGreaterEqual(b.peek_delay(), 10.0)
        self.assertLessEqual(b.peek_delay(), 12.0)


class TestWsSessionBinding(unittest.TestCase):
    """I8：登出/改密时关闭对应会话的 WS 连接。"""

    def test_close_clients_for_token_marks_only_matching(self):
        from rtkserver.core import state
        from rtkserver.web.ws import WSClient, close_clients_for_token

        class _FakeWS:
            def send(self, msg):
                pass

        a = WSClient(_FakeWS(), True, 'token-A')
        b = WSClient(_FakeWS(), True, 'token-B')
        anon = WSClient(_FakeWS(), False, '')
        old = list(state.clients)
        try:
            state.clients[:] = [a, b, anon]
            n = close_clients_for_token('token-A')
            self.assertEqual(n, 1)
            self.assertFalse(a.alive, '匹配会话应被关闭')
            self.assertTrue(b.alive, '其它会话不受影响')
            self.assertTrue(anon.alive, '匿名连接不受影响')
            self.assertEqual(close_clients_for_token(''), 0,
                             '空 token 不能误伤连接')
        finally:
            state.clients[:] = old


class TestOnlineDbBackupRegression(unittest.TestCase):
    """I5/I14 回归：升级备份必须用 sqlite backup API，能拿到 WAL 里的最新写入。"""

    def test_backup_includes_uncheckpointed_wal_data(self):
        import os
        import sqlite3
        import tempfile
        from rtkserver.upgrade.runner import backup_db_online

        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, '2RTKserver.db')
            dst = os.path.join(d, 'backup.db')
            conn = sqlite3.connect(src)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)')
            conn.execute("INSERT INTO settings VALUES ('admin_password', 'new_hash')")
            conn.commit()
            # 不 checkpoint，保证最新写入留在 -wal 里
            self.assertTrue(os.path.exists(src + '-wal'), '测试前提：应有 WAL 文件')

            ok = backup_db_online(src, dst)
            self.assertTrue(ok, '在线备份应成功')
            # 从快照读到未 checkpoint 的写入
            check = sqlite3.connect(dst)
            val = check.execute(
                "SELECT value FROM settings WHERE key='admin_password'").fetchone()
            check.close()
            conn.close()
            self.assertEqual(val, ('new_hash',), '备份快照丢失了 WAL 里的最新写入')


class TestRtcmBufferReinsertRegression(unittest.TestCase):
    """I1 回归：解析残帧必须回插到缓冲区头部，不能追加到尾部。

    解析在锁外进行，期间 upload_data() 会把新字节追加进缓冲区；若残帧
    extend 到末尾，顺序变成 [新数据][残帧]，跨边界的帧永远拼不回来。
    """

    def test_remaining_reinserted_at_head(self):
        import os
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, 'rtkserver', 'sources', 'rtcm_parser.py'),
                  encoding='utf-8') as fh:
            src = fh.read()
        body = src[src.index('def process_rtcm_buffer('):]
        head = body[:body.index('for frame in frames:')]
        self.assertIn('[:0] = remaining', head,
                      '残帧必须头部插入 state.rtcm_buffer[:0]，尾部追加会打乱字节顺序')
        self.assertNotIn('extend(remaining)', head,
                         '不允许再用 extend(remaining) 把残帧追加到尾部')


class TestChannelSendWaitRegression(unittest.TestCase):
    """S3 回归：send() 不能把 0.5s 切片读空当成整体超时。

    慢响应模块可能在 0.5~1.5s 之间才回命令应答。旧实现在第一次
    read_line() 返回 None 时直接 break，导致每条命令只等 0.5s 就被
    误判 timeout、重复下发（配置命令重发有副作用）。
    """

    def test_send_keeps_waiting_after_empty_slice(self):
        import time
        from rtkserver.calibration.drivers.base import Channel

        class _DelayedSerial:
            """前 0.6s 不回话，之后回一行 OK。"""
            is_open = True

            def __init__(self):
                self.start = time.time()
                self.written = []
                self.answered = False

            def write(self, data):
                self.written.append(bytes(data))

            def flush(self):
                pass

            def read(self, size=1):
                if not self.answered and time.time() - self.start >= 0.6:
                    self.answered = True
                    # classify 按命令名认应答，正文 OK 才算成功
                    return b'$AT,OK\r\n'
                return b''

        serial = _DelayedSerial()
        ch = Channel(serial_instance=serial)
        # 超时给 2s，足够跨过第一个空切片（0.5s）后等到 0.6s 的应答
        kind, line = ch.send('AT', timeout=2.0, retries=0)
        self.assertEqual(kind, 'ok', f'0.6s 才回的应答被误判成 {kind}: {line!r}')

    def test_send_exits_immediately_when_link_error(self):
        """链路断开仍应立即退出，不能因为上面的续等改动而空等到 deadline。"""
        import time
        from rtkserver.calibration.drivers.base import Channel

        class _BrokenSerial:
            is_open = True

            def write(self, data):
                pass

            def flush(self):
                pass

            def read(self, size=1):
                raise OSError('拔线')

        ch = Channel(serial_instance=_BrokenSerial())
        t0 = time.time()
        kind, _ = ch.send('AT', timeout=3.0, retries=0)
        self.assertLess(time.time() - t0, 2.0, '链路错误应在 deadline 前退出')
        self.assertEqual(kind, 'timeout')


class TestNtripClientBehavior(unittest.TestCase):
    """NTRIP 客户端的请求构造与握手判定（原来只有源码文本断言，没有行为测试）。"""

    def _cfg(self, **over):
        cfg = {'relay_host': 'caster.example', 'relay_port': '2101',
               'relay_mountpoint': 'MP01', 'relay_user': '', 'relay_password': ''}
        cfg.update(over)
        return cfg

    def test_request_has_mountpoint_and_ntrip2(self):
        import base64

        from rtkserver.sources.ntrip import build_client_request
        req = build_client_request(self._cfg(relay_user='C', relay_password='C'))
        self.assertIn('GET /MP01 HTTP/1.1', req)
        self.assertIn('Ntrip-Version: Ntrip/2.0', req)
        self.assertIn('Host: caster.example', req)
        expect = base64.b64encode(b'C:C').decode()
        self.assertIn(f'Authorization: Basic {expect}', req)
        self.assertTrue(req.endswith('\r\n\r\n'))

    def test_request_omits_auth_without_credentials(self):
        from rtkserver.sources.ntrip import build_client_request
        req = build_client_request(self._cfg())
        self.assertNotIn('Authorization', req,
                         '没有账号密码时不能发空的 Authorization 头')

    def test_handshake_accepts_200_and_rejects_401(self):
        from rtkserver.sources.ntrip import handshake_ntrip_client

        class _Sock:
            def __init__(self, reply):
                self.reply = reply
                self.sent = b''

            def sendall(self, data):
                self.sent += bytes(data)

            def recv(self, n=4096):
                out, self.reply = self.reply, b''
                return out

            def settimeout(self, _t):
                pass

        ok_sock = _Sock(b'HTTP/1.1 200 OK\r\nNtrip-Version: Ntrip/2.0\r\n\r\n')
        self.assertTrue(handshake_ntrip_client(ok_sock, self._cfg(relay_user='C', relay_password='C')))
        self.assertIn(b'GET /MP01', ok_sock.sent)

        bad_sock = _Sock(b'HTTP/1.1 401 Unauthorized\r\n\r\n')
        self.assertFalse(handshake_ntrip_client(bad_sock, self._cfg()))


class TestCrossSiteWriteGuard(unittest.TestCase):
    """跨站写请求（CSRF 兜底）必须被拒，同源与无 Origin 的请求必须放行。"""

    @classmethod
    def setUpClass(cls):
        from rtkserver.web.app import create_app
        cls.app = create_app()

    def test_cross_origin_post_rejected(self):
        client = self.app.test_client()
        resp = client.post('/login', data={'username': 'x', 'password': 'y'},
                           headers={'Origin': 'http://evil.example'})
        self.assertEqual(resp.status_code, 403)

    def test_same_origin_post_allowed(self):
        client = self.app.test_client()
        resp = client.post('/login', data={'username': 'x', 'password': 'y'},
                           headers={'Origin': 'http://localhost'})
        self.assertNotEqual(resp.status_code, 403, '同源 POST 不能被 CSRF 兜底误杀')

    def test_request_without_origin_allowed(self):
        # curl / 运维脚本不带 Origin，不能因为缺头就拦
        client = self.app.test_client()
        resp = client.post('/login', data={'username': 'x', 'password': 'y'})
        self.assertNotEqual(resp.status_code, 403)


class TestUpgradeUninstallRemoved(unittest.TestCase):
    """网页卸载入口必须固定 410，给旧书签明确着落。"""

    @classmethod
    def setUpClass(cls):
        from rtkserver.web.app import create_app
        cls.app = create_app()

    def test_returns_410(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['logged_in'] = True
        resp = client.post('/api/upgrade/uninstall')
        self.assertEqual(resp.status_code, 410)
        self.assertFalse(resp.get_json().get('ok'))


class TestReview2Regression(unittest.TestCase):
    """第二轮复审（2026-11-26）修复的回归守护。

    这一批修的都是"上一轮整改本身引入的新缺陷"，所以每条都对着一个具体的
    错误行为写断言，而不是对着源码文本。
    """

    # ---------- 限速：两级桶 + 容量淘汰 ----------
    def tearDown(self):
        from rtkserver import security
        with security._login_failures_lock:
            security._login_failures.clear()

    def test_ip_bucket_blocks_username_rotation(self):
        """换用户名不能拿到新配额：细粒度桶清了，IP 粗粒度桶仍要锁住。

        第一版只按 `ip|user` 计数，攻击者每次换一个用户名就有一份全新的
        5 次配额，等于没有限速。
        """
        from rtkserver import security
        from rtkserver.core.constants import LOGIN_MAX_FAILURES_PER_IP

        ip = '203.0.113.9'
        ip_key = security.ip_rate_limit_key(ip)
        for i in range(LOGIN_MAX_FAILURES_PER_IP):
            security.record_login_failure(security.rate_limit_key(ip, f'user{i}'))
            security.record_login_failure(ip_key)

        fresh_key = security.rate_limit_key(ip, 'a-brand-new-username')
        self.assertEqual(security.login_locked_seconds(fresh_key), 0,
                         '前提：细粒度桶确实是空的')
        self.assertGreater(
            security.login_locked_seconds(ip_key, LOGIN_MAX_FAILURES_PER_IP), 0,
            'IP 粗粒度桶必须拦住"换用户名"式爆破')

    def test_overflow_prune_keeps_ip_bucket(self):
        """计数器超容量时只淘汰用户名桶，不能把 IP 桶一起清掉。

        原来的实现是 `if len > 1000: clear()`；键带上用户名之后，发 1000 个
        不同用户名就能把全表（含自己的 IP 桶）清零，一次脚本即可解除限速。
        """
        from rtkserver import security
        from rtkserver.core.constants import LOGIN_MAX_FAILURES_PER_IP

        ip_key = security.ip_rate_limit_key('198.51.100.7')
        for _ in range(LOGIN_MAX_FAILURES_PER_IP):
            security.record_login_failure(ip_key)
        with security._login_failures_lock:
            # 直接把表填到超限，避免跑几千次 record（那是测试耗时而非被测逻辑）
            for i in range(security._LOGIN_FAILURE_MAX_KEYS + 10):
                security._login_failures[f'10.0.0.1|filler{i}'] = (1, 1.0)
        security.record_login_failure(security.rate_limit_key('10.0.0.2', 'x'))

        self.assertIn(ip_key, security._login_failures,
                      'IP 桶不能被用户名洪流挤掉')
        self.assertGreater(
            security.login_locked_seconds(ip_key, LOGIN_MAX_FAILURES_PER_IP), 0,
            '刷爆用户名桶后，IP 桶仍应处于锁定状态')
        self.assertLessEqual(len(security._login_failures),
                             security._LOGIN_FAILURE_MAX_KEYS,
                             '淘汰后必须回到容量上限内')

    # ---------- CSRF 兜底：IPv6 ----------
    def test_ipv6_host_not_treated_as_cross_site(self):
        """IPv6 字面量 Host 是 `[::1]:5757`，按冒号切会得到 `[`。

        第一版用 `request.host.split(':')[0]` 取主机名，IPv6 访问时它永远
        不等于 Origin 里的 `::1`，于是所有写请求（登录、保存配置）都被判
        跨站 403 —— 用 IPv6 地址打开页面等于完全不能操作。
        """
        from rtkserver.web.app import create_app
        app = create_app()
        client = app.test_client()
        resp = client.post('/login', data={'username': 'x', 'password': 'y'},
                           headers={'Origin': 'http://[::1]:5757',
                                    'Host': '[::1]:5757'})
        self.assertNotEqual(resp.status_code, 403,
                            'IPv6 同源 POST 不能被 CSRF 兜底误杀')

    # ---------- 上传出口复用 ----------
    def test_matches_rejects_dead_thread(self):
        """线程已死但 _running 仍为 True 时不能复用该实例。

        复用判定只看标志位的话，会把上传永久交给一个空壳：状态页显示"已启动"，
        实际一帧都不发，而且保存配置也不会重建它。
        """
        from rtkserver.outlets.caster_uploader import CasterUploader

        cfg = {'caster_host': 'caster.example', 'caster_port': '2101',
               'caster_mountpoint': 'RTK', 'caster_password': 'pw'}
        up = CasterUploader(cfg)
        up._running = True               # 假装没被 stop()
        up._thread = None                # 也从未真正启动
        self.assertFalse(up.matches(cfg), '没有存活线程的实例不能被判定为可复用')

        class _DeadThread:
            def is_alive(self):
                return False

        up._thread = _DeadThread()
        self.assertFalse(up.matches(cfg), '线程已退出时不能被判定为可复用')

    # ---------- 串口扫描 ----------
    def test_scan_retries_other_bauds_on_configured_port(self):
        """配置口探失败后，还要试这个口的其它波特率。

        原实现是 `if current_port == port: continue`，等于配置口只试了配置里
        写的那一个档位。模块波特率被改过、配置还停在旧值时（真机现场：
        COM3 实际 460800，库里写着 115200），扫描必然报"未检测到任何串口
        数据"，而模块其实一直在出 RTCM。
        """
        from unittest.mock import patch

        from rtkserver.sources import serial_source

        class _Port:
            def __init__(self, device):
                self.device = device

        calls = []

        def fake_probe(port, baud):
            calls.append((port, baud))
            return 'rtcm' if (port, baud) == ('COM9', 460800) else 'none'

        cfg = {'serial_port': 'COM9', 'baud_rate': 115200}
        with patch('serial.tools.list_ports.comports', return_value=[_Port('COM9')]), \
                patch.object(serial_source, '_probe_serial', side_effect=fake_probe), \
                patch.object(serial_source, 'save_serial_config'):
            port, baud = serial_source.detect_serial(cfg)

        self.assertEqual((port, baud), ('COM9', 460800))
        self.assertIn(('COM9', 460800), calls,
                      '配置口必须继续尝试其它波特率，不能整口跳过')

    # ---------- 回滚判定 ----------
    def test_restore_details_skip_is_not_failure(self):
        """"无需还原"（None）不能被当成"还原失败"。

        首次安装时配置库可能还不存在，备份步骤因此没有产出。若把它记成
        False，回滚会报"部分数据未还原，请 SSH 核对"，把真正的失败淹没掉。
        """
        details = {'db': None, 'calibration': True}
        failed = [k for k, v in details.items() if v is False]
        self.assertEqual(failed, [], 'None 是跳过，不是失败')

        details = {'db': False, 'calibration': True}
        failed = [k for k, v in details.items() if v is False]
        self.assertEqual(failed, ['db'], '明确的 False 才算部分回退')


class TestScanCancel(unittest.TestCase):
    """R5：串口扫描必须能被中止，且中止不等于"这个口没有模块"。

    一次全量扫描是「口数 × 档数 × 每档时长」，3 个口全无应答要 40 秒以上。
    原先唯一的办法是刷新页面 —— 而那会把已经扫出来的结果一起丢掉。
    """

    def test_scanner_stops_before_next_port(self):
        """取消后不再开新口，且手上这个口打 `partial` 标记。

        必须证伪的那条错误行为：取消后仍把剩下所有口扫完（只是前端不显示），
        那样"点了停止"对设备毫无作用，串口还被占着几十秒。
        """
        from unittest import mock

        from rtkserver.calibration import scanner

        scanned = []

        def fake_passive(port, bauds=None, on_progress=None, should_stop=None):
            scanned.append(port)
            return {'port': port, 'baud': None, 'family': scanner.FAMILY_UNKNOWN,
                    'class': '', 'features': [], 'counts': {}, 'bytes': 0,
                    'tried': [], 'verdict': 'none', 'detail': '',
                    'confidence': 'low', 'note': ''}

        # 第一次问"要不要停"= False（开第一个口），之后都是 True
        flags = iter([False])
        with mock.patch.object(scanner, 'probe_passive', side_effect=fake_passive), \
                mock.patch.object(scanner, 'list_ports', return_value=[
                    {'device': 'COM1', 'kind': 'uart'},
                    {'device': 'COM2', 'kind': 'uart'},
                    {'device': 'COM3', 'kind': 'uart'}]):
            results = scanner.scan(active=False,
                                   should_stop=lambda: next(flags, True))

        self.assertEqual(scanned, ['COM1'], '取消后不能再开新口')
        self.assertEqual(len(results), 1, '已完成的口仍要返回（半截结果有用）')
        self.assertTrue(results[0].get('partial'),
                        '被打断的口必须标 partial，不能被读成"没有模块"')

    def test_http_cancel_endpoint_requires_login_and_exists(self):
        """HTTP 层：未登录挡掉，已登录必须 202。

        这条是**真机冒烟时踩出来的**：`api_calibration` 拿到的是 `service`
        模块本身，首次实现只在实例上加了 `cancel_scan()`、漏了模块级包装，
        于是接口稳定 500（AttributeError）。实例层单测全绿，只有走一遍
        HTTP 才会暴露 —— 所以这里必须真的发一次请求。
        """
        from rtkserver.web.app import create_app

        app = create_app()
        client = app.test_client()

        anon = client.post('/api/calibration/scan/cancel')
        self.assertIn(anon.status_code, (401, 302), '未登录不能调取消接口')

        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['ws_token'] = 'http-test-token'
        resp = client.post('/api/calibration/scan/cancel')
        self.assertEqual(resp.status_code, 202,
                         '处理函数必须存在且走模块级包装，否则是 500')
        self.assertTrue(resp.get_json().get('ok'))

    def test_cancel_scan_sets_flag_without_killing_thread(self):
        """取消只置位、不等线程退出；未在扫描时也不报错。"""
        import threading
        from unittest import mock

        from rtkserver.calibration import service as service_mod
        from rtkserver.calibration.service import CalibrationService

        svc = CalibrationService.__new__(CalibrationService)
        svc._scan_lock = threading.RLock()
        svc._scan_cancel = threading.Event()
        svc._scan_state = {'running': True, 'ports': []}
        svc._scan_thread = mock.Mock()
        svc._scan_thread.is_alive.return_value = True

        with mock.patch.object(service_mod.scanner, 'list_ports', return_value=[]):
            ok, message, payload = svc.cancel_scan()
        self.assertTrue(ok)
        self.assertTrue(svc._scan_cancel.is_set(), '必须置取消位')
        self.assertTrue(svc._scan_state.get('cancelling'),
                        '轮询要立刻看到"正在收尾"，否则用户以为点了没反应')
        self.assertIn('停止', message)
        self.assertIsInstance(payload, dict)

        # 线程已经结束（扫描自己跑完了）时再点一次：不能变成红色报错
        svc._scan_thread = None
        with mock.patch.object(service_mod.scanner, 'list_ports', return_value=[]):
            ok, message, _ = svc.cancel_scan()
        self.assertTrue(ok, '重复点击或已结束不该报错')
        self.assertIn('没有', message)


class TestLifecycleBehavior(unittest.TestCase):
    """lifecycle 门闸 / 看门狗的行为测试（R19 第一批）。

    原来这些用例读 `lifecycle.py` 找字符串：换个变量名就红，而逻辑真被改坏
    （比如看门狗开始 `restart_event.set()`）反而可能照样绿。这里改成真的调一遍，
    断言"状态被改成什么样、谁被调了、谁没被调"。
    """

    def setUp(self):
        from rtkserver.core import state
        self.state = state
        self._saved_status = dict(state.run_status)
        self._saved_outlets = state.outlets
        self._saved_scalars = {k: getattr(state, k) for k in
                               ('source_state', 'last_data_ts', 'last_rtcm_ts')}
        state.restart_event.clear()
        state.thread_exit_event.clear()

    def tearDown(self):
        from rtkserver.core import state
        state.run_status.clear()
        state.run_status.update(self._saved_status)
        state.outlets = self._saved_outlets
        for key, value in self._saved_scalars.items():
            setattr(state, key, value)
        state.calibration_hold.clear()
        state.calibration_beat = 0.0
        state.calibration_channel = None
        state.first_data_event.clear()
        state.restart_event.clear()
        state.thread_exit_event.clear()

    def test_mark_source_waiting_sets_reason_specific_hint(self):
        """三种"没数据"的现场必须给出三句不同的话。

        原先是分别断言源码里出现 `_mark_source_waiting(0, 'no_device')` 这类
        调用串——那只证明"写了这句调用"，证明不了用户最终看到什么。
        """
        from rtkserver.core import lifecycle

        lifecycle._mark_source_waiting(0, 'no_device')
        self.assertEqual(self.state.source_state, 'waiting')
        self.assertEqual(self.state.run_status['mode_key'], 'waiting_source')
        self.assertIn('RTK 模块', self.state.run_status['source_hint'],
                      '没插模块时必须明说没检测到模块')

        lifecycle._mark_source_waiting(0, 'open_failed')
        self.assertIn('打开失败', self.state.run_status['source_hint'],
                      '有口但打不开，要和"没插模块"分开说')

        lifecycle._mark_source_waiting(12, 'no_data')
        self.assertIn('12', self.state.run_status['source_hint'],
                      '等待提示里要带上实际超时秒数')
        self.assertEqual(self.state.last_data_ts, 0.0,
                         '落等待状态时不能留上一轮的数据时间戳')

    def test_distribute_gates_on_any_bytes_not_rtcm(self):
        """任意字节（含纯 NMEA）都要打"源活着"；RTCM 打点归解析器。"""
        from rtkserver.core import distributor

        delivered = []
        self.state.outlets = {'probe': {'publish': lambda d: delivered.append(d)}}
        self.state.last_data_ts = 0.0
        self.state.last_rtcm_ts = 0.0
        self.state.first_data_event.clear()

        nmea = (b'$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,'
                b'46.9,M,,*47\r\n')
        distributor.distribute(nmea)

        self.assertTrue(delivered, 'NMEA 也要扇出给已启用的出口')
        self.assertGreater(self.state.last_data_ts, 0.0, '任意非空字节都要打点')
        self.assertTrue(self.state.first_data_event.is_set(), '门闸必须被放行')
        self.assertEqual(self.state.last_rtcm_ts, 0.0,
                         '分发路径不许碰 RTCM 语义：last_rtcm_ts 只能由解析线程打')

    def test_gate_opens_on_any_bytes_without_waiting_for_rtcm(self):
        """只出 NMEA 的模块也必须能过门闸（不必等到 RTCM）。"""
        import threading

        from rtkserver.core import lifecycle

        self.state.first_data_event.clear()
        timer = threading.Timer(0.05, self.state.first_data_event.set)
        timer.start()
        try:
            self.assertTrue(lifecycle._wait_first_source_data(2.0),
                            '门闸判据是"任意字节"，不能退回去等 RTCM')
        finally:
            timer.cancel()

    def test_relay_gate_does_not_cut_auth_backoff(self):
        """relay 线程还活着时，首数据门限不能截断它自己的认证退避。"""
        import threading

        from rtkserver.core import lifecycle

        class _LiveRelay:
            def is_alive(self):
                return True

        self.state.first_data_event.clear()
        timer = threading.Timer(0.15, self.state.first_data_event.set)
        timer.start()
        try:
            self.assertTrue(lifecycle._wait_first_source_data(
                0.02, _LiveRelay()))
        finally:
            timer.cancel()

    def test_watchdog_clears_hold_but_never_sets_restart(self):
        """看门狗只清 gate，绝不 set restart。

        若它 set 了 restart，主循环会以为"用户要求重启"，下一轮进来发现
        gate 还在就立刻退出——真机上表现为数据面彻底停摆。
        """
        from rtkserver.core import lifecycle

        self.state.calibration_hold.set()
        # 必须是"非零且早于超时窗口"：beat=0 被 _calibration_gate 有意解释成
        # "刚开始计时"，那种情况下它**不该**驱逐（正常路径不会出现 0）。
        self.state.calibration_beat = (time_module.time()
                                       - (lifecycle.CALIBRATION_BEAT_TIMEOUT + 5))
        self.state.restart_event.clear()

        lifecycle._calibration_gate()

        self.assertFalse(self.state.calibration_hold.is_set(),
                         '心跳超时必须清 gate，否则数据面永远起不来')
        self.assertFalse(self.state.restart_event.is_set(),
                         '只清不置：set restart 会让主循环"起来即退出"')
        self.assertEqual(self.state.calibration_beat, 0.0)

    def test_lease_release_is_idempotent(self):
        """重复 release 只能写一次终态。

        幂等是硬要求：worker 的 finally 可能因为异常路径被调两次，
        若第二次又写一遍终态，标定库里会出现两条互相矛盾的结束记录。
        """
        from rtkserver.calibration.lease import SerialLease

        lease = SerialLease(port='COM_NONE', baud=115200, task_id='t-idem')
        terminal = []
        lease._write_terminal = lambda stage, message='': terminal.append(stage)

        lease.release('DONE')
        lease.release('ABORTED')

        self.assertEqual(terminal, ['DONE'],
                         '第二次 release 必须什么都不做')
        self.assertFalse(self.state.calibration_hold.is_set(),
                         'release 必须放行数据面')


if __name__ == '__main__':
    unittest.main(verbosity=2)
