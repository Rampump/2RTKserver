from rtkserver.core import state
from rtkserver.core.framing import Segment
from rtkserver.core.status import refresh_source_gate


def test_passthrough_uses_stream_heartbeat_for_ssr():
    old = state.last_data_ts, state.last_stream_ts, state.last_rtcm_ts
    try:
        state.last_data_ts = state.last_stream_ts = state.last_rtcm_ts = 0
        state.run_status.clear()
        state.run_status.update({'source_retry': {}})
        # use a current wall-clock heartbeat through the public distributor path
        import time
        state.last_data_ts = time.time()
        state.last_stream_ts = time.time()
        assert refresh_source_gate('passthrough', 'ssr') == 'ok'
    finally:
        state.last_data_ts, state.last_stream_ts, state.last_rtcm_ts = old


def test_segment_carries_generic_payload_kind():
    seg = Segment(b'abc', 1.0, 'stream', 0, 0, payload_format='ssr')
    assert seg.kind == 'stream'
    assert seg.payload_format == 'ssr'


def test_local_caster_snapshot_hides_password_and_keeps_brand_fields(monkeypatch):
    from rtkserver.outlets import local_caster

    old = local_caster.state.local_caster
    class _C:
        stream_format = 'auto'
        port = 2102
        def status(self):
            return {'running': False, 'host': '0.0.0.0', 'port': 2102,
                    'clients': 0, 'max_clients': 16}
    try:
        local_caster.state.local_caster = _C()
        info = local_caster.local_caster_snapshot()
        assert info['mountpoint'] == '2RTK'
        assert info['user'] == '2RTK'
        assert 'password' not in info
    finally:
        local_caster.state.local_caster = old


def test_stream_profile_config_round_trip(tmp_path, monkeypatch):
    from rtkserver.core import config

    monkeypatch.setattr(config, 'CONFIG_DB', str(tmp_path / 'settings.db'))
    config.init_db()
    config.save_config({
        'stream_forwarding': 'filtered',
        'stream_format': 'ssr',
        'stream_format_label': 'SSR',
        'relay_protocol': 'ntrip2',
        'caster_protocol': 'ntrip2',
        'caster_user': 'user',
    })
    cfg = config.get_config()
    assert cfg['stream_forwarding'] == 'filtered'
    assert cfg['stream_format'] == 'ssr'
    assert cfg['stream_format_label'] == 'SSR'
    assert cfg['relay_protocol'] == 'ntrip2'
    assert cfg['caster_protocol'] == 'ntrip2'


def test_relay_auto_falls_back_to_ntrip1(monkeypatch):
    from rtkserver.sources import relay_source

    class _Sock:
        def __init__(self, payload):
            self.payload = payload
            self.sent = b''
            self.closed = False

        def settimeout(self, _value):
            pass

        def sendall(self, data):
            self.sent += data

        def recv(self, _size):
            data, self.payload = self.payload, b''
            return data

        def close(self):
            self.closed = True

    first = _Sock(b'HTTP/1.1 401 Unauthorized\r\n\r\n')
    second = _Sock(b'ICY 200 OK\r\n\r\n')
    sockets = [first, second]
    monkeypatch.setattr(relay_source, 'connect_to_host',
                        lambda *_args, **_kwargs: sockets.pop(0))
    session = relay_source.open_relay({
        'relay_host': 'caster.example',
        'relay_port': '2101',
        'relay_mountpoint': 'MP01',
        'relay_user': 'user',
        'relay_password': 'password',
        'relay_protocol': 'auto',
        'stream_format': 'auto',
    })
    try:
        assert session.protocol == 'ntrip1'
        assert first.closed
        assert b'Ntrip-Version: Ntrip/2.0' in first.sent
        assert b'Ntrip-Version:' not in second.sent
    finally:
        session.close()


def test_ssr_serial_probe_falls_back_to_raw(monkeypatch):
    from rtkserver.sources import serial_source

    class _Serial:
        in_waiting = 8

        def __init__(self, *_args, **_kwargs):
            self._payload = b'SSR-DATA'

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def reset_input_buffer(self):
            pass

        def read(self, _size):
            data, self._payload = self._payload, b''
            return data

    monkeypatch.setattr(serial_source.serial, 'Serial', _Serial)
    assert serial_source._probe_serial(
        'COM1', 115200, window=0.05, stream_format='ssr') == 'raw'


def test_config_form_persists_caster_credentials(tmp_path, monkeypatch):
    """上传凭据要落库并回显；四项高级字段不在前端暴露，保存时固定回默认。"""
    from rtkserver.core import config
    from rtkserver.web.app import create_app

    monkeypatch.setattr(config, 'CONFIG_DB', str(tmp_path / 'settings.db'))
    config.init_db()
    client = create_app().test_client()
    with client.session_transaction() as session:
        session['logged_in'] = True

    response = client.post('/config', data={
        'save_config': '1',
        'mode': 'relay',
        'relay_host': 'caster.example',
        'relay_port': '2101',
        'relay_mountpoint': 'MP01',
        'relay_protocol': 'ntrip2',
        'caster_protocol': 'auto',
        'caster_user': 'base-user',
        'caster_password': 'mount-pw',
        'caster_v2_password': 'user-pw',
    })

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'base-user' in html
    assert 'name="caster_v2_password"' in html

    cfg = config.get_config()
    assert cfg['caster_user'] == 'base-user'
    assert cfg['caster_password'] == 'mount-pw'
    assert cfg['caster_v2_password'] == 'user-pw'
    assert cfg['relay_protocol'] == 'ntrip2'
    # 这两组字段前端不再渲染，提交里也不该出现，保存后必须是默认值
    assert cfg['stream_forwarding'] == 'passthrough'
    assert cfg['stream_format'] == 'auto'
    assert cfg['stream_format_label'] == ''
    assert cfg['stream_format_details'] == ''
    assert cfg['caster_ntrip_str'] == ''


def test_fixed_session_rotation_is_disabled_by_default():
    from rtkserver.core.constants import CASTER_SESSION_MAX_AGE
    assert CASTER_SESSION_MAX_AGE == 0


def test_upload_auto_falls_back_to_ntrip2(monkeypatch):
    from rtkserver.outlets.caster_uploader import CasterUploader

    uploader = CasterUploader({
        'caster_host': 'caster.example',
        'caster_port': '2101',
        'caster_mountpoint': 'MP01',
        'caster_password': 'password',
        'caster_user': 'user',
        # auto 下走 2.0 必须有用户密码：标准里这是独立于挂载点密码的第二套凭据，
        # 缺了就不该把 2.0 放进降级链。
        'caster_v2_password': 'userpassword',
        'caster_protocol': 'auto',
    })

    def _attempt(protocol):
        if protocol == 'ntrip1':
            return False, 'protocol', 'HTTP/1.1 405 Method Not Allowed'
        assert protocol == 'ntrip2'
        uploader._sock = object()
        return True, 'ok', 'HTTP/1.1 200 OK'

    monkeypatch.setattr(uploader, '_attempt', _attempt)
    assert uploader._connect()
    assert uploader.status()['protocol'] == 'ntrip2'


def test_local_caster_brand_credentials_are_not_configurable():
    from rtkserver.core.config import DEFAULT_CONFIG
    from rtkserver.core.constants import (LOCAL_CASTER_MOUNTPOINT,
                                          LOCAL_CASTER_PASSWORD,
                                          LOCAL_CASTER_USER)

    assert (LOCAL_CASTER_MOUNTPOINT, LOCAL_CASTER_USER,
            LOCAL_CASTER_PASSWORD) == ('2RTK', '2RTK', '2RTK')
    assert 'local_caster_user' not in DEFAULT_CONFIG
    assert 'local_caster_password' not in DEFAULT_CONFIG


def test_local_caster_sourcetable_uses_configured_label():
    from rtkserver.outlets.local_caster import LocalCaster

    caster = LocalCaster('127.0.0.1', 2102, 'ssr', 'SSR', 'test')
    old = dict(state.station_info)
    try:
        state.station_info.update({'latitude': 1.0, 'longitude': 2.0})
        body = caster._build_sourcetable_response(True, 'now')
        assert b'STR;2RTK;2RTK-Base;SSR;test' in body
    finally:
        state.station_info.clear()
        state.station_info.update(old)


def test_local_caster_sourcetable_has_str_without_fix():
    """没有定位时源表仍要有一条完整 STR，坐标回落到部署地默认值。

    回归点：旧实现要求"格式标签 + 经纬度"同时具备才发 STR，
    自动格式（auto）且模块还没定位时源表里一条 STR 都没有，
    客户端"先看源表再选点"会以为本机没有可用挂载点。
    """
    from rtkserver.core.constants import (LOCAL_CASTER_DEFAULT_LAT,
                                          LOCAL_CASTER_DEFAULT_LON)
    from rtkserver.outlets.local_caster import LocalCaster

    caster = LocalCaster('127.0.0.1', 2102)   # 默认 auto：无标签、无自定义细节
    old = dict(state.station_info)
    try:
        state.station_info.pop('latitude', None)
        state.station_info.pop('longitude', None)
        text = caster._build_sourcetable_response(True, 'now').decode('latin-1')
    finally:
        state.station_info.clear()
        state.station_info.update(old)

    str_lines = [line for line in text.splitlines() if line.startswith('STR;')]
    assert len(str_lines) == 1
    assert str_lines[0].startswith('STR;2RTK;2RTK-Base;RTCM 3.2;')
    assert (f';{LOCAL_CASTER_DEFAULT_LAT:.9f};'
            f'{LOCAL_CASTER_DEFAULT_LON:.9f};') in str_lines[0]


def test_local_caster_sourcetable_rejects_null_island():
    """0,0 不是有效定位（模块未定位时的占位值），不能原样写进源表。"""
    from rtkserver.core.constants import (LOCAL_CASTER_DEFAULT_LAT,
                                          LOCAL_CASTER_DEFAULT_LON)
    from rtkserver.outlets.local_caster import LocalCaster

    caster = LocalCaster('127.0.0.1', 2102, 'rtcm3')
    old = dict(state.station_info)
    try:
        state.station_info.update({'latitude': 0.0, 'longitude': 0.0})
        text = caster._build_sourcetable_response(True, 'now').decode('latin-1')
    finally:
        state.station_info.clear()
        state.station_info.update(old)

    assert ';0.000000000;0.000000000;' not in text
    assert (f';{LOCAL_CASTER_DEFAULT_LAT:.9f};'
            f'{LOCAL_CASTER_DEFAULT_LON:.9f};') in text


def test_upload_first_segment_does_not_drop_connection(monkeypatch):
    """首个 segment 只同步代次，不能关掉刚握手成功的连接。

    回归点：_epoch 初值 -1，第一个 segment 必然"不等于"它，旧实现会
    清队列 + _close()，现场每次启动都多一条 SOURCE、多一次认证。
    """
    from rtkserver.outlets.caster_uploader import CasterUploader

    uploader = CasterUploader({
        'caster_host': 'caster.example',
        'caster_port': '2101',
        'caster_mountpoint': 'MP01',
        'caster_password': 'password',
        'caster_user': 'user',
        'caster_protocol': 'auto',
    })
    closes = []
    monkeypatch.setattr(uploader, '_close', lambda: closes.append(1))

    uploader.feed(Segment(b'first', 1.0, 'stream', 0, 1))
    assert closes == []
    assert uploader._epoch == 1

    # 真正的换源（代次变化）仍然要断开重连，别把这段保护扩大化
    uploader.feed(Segment(b'second', 1.1, 'stream', 1, 2))
    assert closes == [1]
    assert uploader._epoch == 2
