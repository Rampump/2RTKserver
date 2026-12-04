# -*- coding: utf-8 -*-
"""出口①：上传到云端 NTRIP Caster（Caster Uploader）。

历史问题（上一轮改造修复的核心）：原先 caster.sendall() 直接写在数据源循环里，
上传端一旦超时/断线，重连的 while 循环就把整个数据源循环卡住——
表现为"上传挂了，本地 Caster 和数传同时断流"。

现在的结构：独立线程 + 有界队列。数据源只做一次非阻塞 put_nowait，
TCP 建连、NTRIP SOURCE 握手、推流、断线重连全部在本线程内完成。
上传端怎么超时重连，都不影响数据源读取和其他两个出口。
"""
import logging
import queue
import threading
import time
from typing import Optional

from ..core import state
from ..core.constants import (AUTH_BACKOFF, BACKOFF_JITTER, CASTER_QUEUE_SIZE,
                              CASTER_SESSION_MAX_AGE, CASTER_WRITE_TIMEOUT,
                              NETWORK_BACKOFF, NTRIP_HANDSHAKE_TIMEOUT,
                              SOURCE_STALL_TIMEOUT, UPLOAD_STATE_TEXT)
from ..core.crc_gate import Rtcm3CrcGate
from ..sources.ntrip import connect_to_host
from ..ntrip_wire import (ChunkedEncoder, build_post_v2, build_source_v1,
                          classify_upload_response, read_response_header)
from ..utils.common import Backoff, format_duration

# ==================== 上传端（远端 Caster）链路状态 ====================
# 只描述"往哪推 / 认证是否通过 / 推了多少"，绝不含口令。
upload_status = {
    "enabled": False,
    "state": "idle",            # idle / connecting / authed / retrying / error
    "state_text": "未配置",
    "host": "",
    "port": "",
    "mountpoint": "",
    "target": "不上传（仅本地 Caster）",
    "sent_bytes": 0,
    "sent_frames": 0,
    "rate_bps": 0,              # 实测字节/秒
    "reconnects": 0,
    "retry_in": 0,              # 当前这次退避还剩多少秒（0=没在等待）
    "last_error": "",
    "session_time": "0h 0m 0s",
}
_upload_rate_last = {"time": 0.0, "bytes": 0}
_upload_session_start = 0.0


def upload_snapshot(cfg=None) -> dict:
    """首页展示用的上传链路快照。口令类字段一律不下发。

    状态来源优先级：运行中的 CasterUploader 实例 > 全局 upload_status 兜底。
    这样状态页读到的是真实推流线程的统计，而不是另外维护的一份影子数据。
    """
    if state.caster_uploader is not None:
        return state.caster_uploader.status()
    info = dict(upload_status)
    info.pop('secret_key', None)
    if cfg is not None:
        # 只看独立开关。未启用时把地址一起清掉，避免把历史残留值显示成"正在上传"。
        enabled = str(cfg.get('caster_enabled', '0')) == '1'
        info['enabled'] = enabled
        if enabled:
            info['target'] = (f"{cfg.get('caster_host', '')}:{cfg.get('caster_port', '')}"
                              f"/{cfg.get('caster_mountpoint', '')}")
        else:
            info['target'] = "未启用"
            info['host'] = ''
            info['port'] = ''
            info['mountpoint'] = ''
    return info


def mark_upload_state(state_name: str, cfg=None, error: str = '', reconnect: bool = False):
    """更新上传端链路状态。state_name 见 UPLOAD_STATE_TEXT。"""
    global _upload_session_start
    upload_status['state'] = state_name
    upload_status['state_text'] = UPLOAD_STATE_TEXT.get(state_name, state_name)
    if cfg is not None:
        enabled = str(cfg.get('caster_enabled', '0')) == '1'
        upload_status['enabled'] = enabled
        if enabled:
            upload_status['host'] = cfg.get('caster_host') or ''
            upload_status['port'] = str(cfg.get('caster_port') or '')
            upload_status['mountpoint'] = cfg.get('caster_mountpoint') or ''
            upload_status['target'] = (f"{upload_status['host']}:{upload_status['port']}"
                                       f"/{upload_status['mountpoint']}")
        else:
            # 未启用：清空地址与挂载点，状态页显示"未启用"而不是残留的历史配置
            upload_status['host'] = ''
            upload_status['port'] = ''
            upload_status['mountpoint'] = ''
            upload_status['target'] = '未启用'
    if error:
        upload_status['last_error'] = error
    if reconnect:
        upload_status['reconnects'] = int(upload_status.get('reconnects', 0)) + 1
    if state_name == 'authed':
        _upload_session_start = time.time()
    elif state_name in ('idle', 'waiting_source', 'connecting', 'retrying', 'error'):
        _upload_session_start = 0.0
    try:
        state.run_status['upload'] = upload_snapshot(cfg)
    except Exception:
        pass


def _tick_upload_stats(byte_count: int):
    """累加上传字节/帧数，并按滑动窗口估算实测速率。"""
    global _upload_rate_last
    try:
        upload_status['sent_bytes'] = int(upload_status.get('sent_bytes', 0)) + byte_count
        upload_status['sent_frames'] = int(upload_status.get('sent_frames', 0)) + 1

        now = time.time()
        last = _upload_rate_last
        if last['time'] == 0.0:
            last['time'] = now
            last['bytes'] = int(upload_status['sent_bytes'])
        elif now - last['time'] >= 1.0:
            dt = now - last['time']
            db = int(upload_status['sent_bytes']) - last['bytes']
            upload_status['rate_bps'] = int(db / dt) if dt > 0 else 0
            last['time'] = now
            last['bytes'] = int(upload_status['sent_bytes'])
    except Exception:
        pass


def _reset_upload_stats():
    """新一轮会话开始（认证通过）时清零累计统计。"""
    global _upload_rate_last
    upload_status['sent_bytes'] = 0
    upload_status['sent_frames'] = 0
    upload_status['rate_bps'] = 0
    upload_status['reconnects'] = 0
    upload_status['last_error'] = ''
    _upload_rate_last = {"time": 0.0, "bytes": 0}


class CasterUploader:
    """把 RTCM 字节流推送到上游 NTRIP Caster（NTRIP 1.0 / 2.0 的 SOURCE 协议）。"""

    def __init__(self, cfg):
        self._host = (cfg.get('caster_host') or '').strip()
        self._port = str(cfg.get('caster_port') or '2101')
        self._mountpoint = (cfg.get('caster_mountpoint') or '').strip()
        self._password = cfg.get('caster_password') or ''
        # NTRIP2 用的是「挂载点绑定用户名 + 用户密码」，与 NTRIP1 的挂载点密码
        # 常常不是同一个口令，所以单独存一份。老配置里没有这个键，回落到
        # caster_password，保证升级后原来能传的继续能传。
        self._v2_password = cfg.get('caster_v2_password') or ''
        self._user = cfg.get('caster_user') or ''
        self._protocol = cfg.get('caster_protocol', 'auto') or 'auto'
        self._ntrip_str = cfg.get('caster_ntrip_str') or ''
        self._stream_forwarding = cfg.get('stream_forwarding', 'passthrough') or 'passthrough'
        self._stream_format = cfg.get('stream_format', 'auto') or 'auto'
        self._active_protocol = ''
        self._encoder = None
        self._sock = None
        self._thread = None
        self._running = False
        self._outbox = queue.Queue(maxsize=CASTER_QUEUE_SIZE)
        self._authed = False
        self._state = 'idle'
        self._state_text = UPLOAD_STATE_TEXT.get('idle', '未配置')
        self._last_error = ''
        self._sent_bytes = 0
        self._sent_frames = 0
        self._reconnects = 0
        self._dropped_frames = 0
        self._session_start = 0.0
        self._rate_last_time = 0.0
        self._rate_last_bytes = 0
        self._rate_bps = 0
        self._lock = threading.Lock()
        # 分级退避：网络类按秒级爬升，认证类直接降到分钟级。
        # 为什么必须分开：密码填错 / 账号连接数已满时，每 5 秒去敲一次门既没用
        # 又危险——公共 caster 会把这当成暴力尝试直接封 IP。
        self._net_backoff = Backoff(NETWORK_BACKOFF, jitter=BACKOFF_JITTER, name='连接中断')
        self._auth_backoff = Backoff(AUTH_BACKOFF, jitter=BACKOFF_JITTER, name='认证被拒')
        self._last_fail_kind = 'network'
        self._retry_wait = 0.0      # 当前这次重连实际要等多久（给状态页显示）
        self._epoch = -1
        # 帧级 CRC 闸：串口链路丢字节时，把已知坏帧拦在本机，不往云端送脏数据。
        # 只在"流本身是 RTCM3"时启用——显式声明 ssr/raw 的源不做 RTCM3 帧校验，
        # 否则会把合法数据当坏帧丢掉。
        gate_enabled = (str(cfg.get('caster_crc_gate', '1')) == '1'
                        and self._stream_format in ('auto', 'rtcm3'))
        self._crc_gate = Rtcm3CrcGate(enabled=gate_enabled)
        self._crc_gate_flag = str(cfg.get('caster_crc_gate', '1'))
        self._last_bad_report = 0.0

    # ---------- 生命周期 ----------
    def matches(self, cfg) -> bool:
        """配置与本实例是否一致（用于"无关配置保存"时复用连接，不断流）。

        为什么不做"新旧实例重叠切换"：NTRIP 的 SOURCE 通常一个挂载点只允许
        一条连接，重叠期间云端多半把新连接判成重复源直接拒掉（或被踢），
        反而制造一次失败。真正该避免的是"改个不相干的字段就把上传断开"——
        保存配置会整体重启数据面，这里能复用就复用，断流窗口自然消失。
        """
        # 线程已死但 _running 还是 True 的情况存在（_loop 里有未捕获异常的路径）：
        # 此时复用等于把上传永久交给一个空壳，状态页会一直停在"推送中"却不动。
        # 所以存活判断要落到线程本身，不能只看标志位。
        if not self._running or self._thread is None or not self._thread.is_alive():
            return False
        return (self._host == (cfg.get('caster_host') or '').strip()
                and self._port == str(cfg.get('caster_port') or '2101')
                and self._mountpoint == (cfg.get('caster_mountpoint') or '').strip()
                and self._password == (cfg.get('caster_password') or '')
                and self._v2_password == (cfg.get('caster_v2_password') or '')
                and self._user == (cfg.get('caster_user') or '')
                and self._protocol == (cfg.get('caster_protocol', 'auto') or 'auto')
                and self._ntrip_str == (cfg.get('caster_ntrip_str') or '')
                and self._stream_forwarding == (cfg.get('stream_forwarding', 'passthrough') or 'passthrough')
                and self._stream_format == (cfg.get('stream_format', 'auto') or 'auto')
                and self._crc_gate_flag == str(cfg.get('caster_crc_gate', '1')))

    def start(self) -> bool:
        self._running = True
        self._thread = threading.Thread(target=self._loop, name='caster-upload', daemon=True)
        self._thread.start()
        logging.info(f"上传出口已启动：{self.target()}（独立线程，断线自动重连）")
        return True

    def stop(self):
        self._running = False
        self._close()
        # 清空待发队列，避免下次启动把旧数据灌给上游
        try:
            while True:
                self._outbox.get_nowait()
        except queue.Empty:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(3)
        self._thread = None

    # ---------- 数据入口（非阻塞，永不拖慢调用方） ----------
    def feed(self, data):
        kind = getattr(data, 'kind', 'stream')
        epoch = getattr(data, 'epoch', self._epoch)
        if self._epoch < 0:
            # 首次收到数据：只记下代次，不按"换源"处理。
            # 为什么必须分开：线程刚起来时上游连接往往已经握手成功，
            # 而 _epoch 初值是 -1，第一个 segment 一定"不等于"它。
            # 旧代码于是把刚建好的健康连接自己关掉、清空队列再重连一次——
            # 现场每次启动都能看到两条 SOURCE 和两次认证，看着像反复掉线，
            # 实际数据没断，但排查时极易误判成连接不稳定。
            self._epoch = epoch
        elif epoch != self._epoch:
            self._epoch = epoch
            try:
                while True:
                    self._outbox.get_nowait()
            except queue.Empty:
                pass
            self._close()
        data = getattr(data, 'data', data)
        if not data or not self._running:
            return
        # 帧级校验放在入队前：坏帧从此不会进入队列，也不占带宽。
        # 成本是每字节一次 find + 每帧一次 CRC24Q（约 1µs/帧），数据量只有 ~1KB/s。
        raw = data
        try:
            data = self._crc_gate.feed(raw)
        except Exception as e:      # 闸门自身出错绝不能断流：宁可放原始字节过去
            logging.error(f"CRC 闸异常，本次放行原始字节：{e}")
            data = raw
        if not data:
            return
        try:
            self._outbox.put_nowait(data)
        except queue.Full:
            self._dropped_frames += 1
            if kind == 'stream':
                self._close()
                self._set_state('retrying', error='stream 队列积压，主动重连')
                return
            # 上传链路太慢导致积压：丢最旧，保证送出去的是最新差分
            try:
                self._outbox.get_nowait()
            except queue.Empty:
                pass
            try:
                self._outbox.put_nowait(data)
            except queue.Full:
                pass

    # ---------- 对外状态 ----------
    def target(self) -> str:
        return f"{self._host}:{self._port}/{self._mountpoint}"

    def status(self) -> dict:
        with self._lock:
            session = (time.time() - self._session_start) if self._session_start else 0.0
            return {
                'enabled': True,
                'state': self._state,
                'state_text': self._state_text,
                'host': self._host,
                'port': self._port,
                'mountpoint': self._mountpoint,
                'target': self.target(),
                'sent_bytes': self._sent_bytes,
                'sent_frames': self._sent_frames,
                'rate_bps': self._rate_bps,
                'reconnects': self._reconnects,
                'last_error': self._last_error,
                'retry_in': round(self._retry_wait, 0),
                'session_time': format_duration(session),
                'queue_size': self._outbox.qsize(),
                'dropped_frames': self._dropped_frames,
                'protocol': self._active_protocol,
                'fail_kind': self._last_fail_kind,
                'stream_format': self._stream_format,
                'stream_forwarding': self._stream_forwarding,
                'crc_gate': self._crc_gate.snapshot(),
            }

    # ---------- 内部 ----------
    def _set_state(self, state_name: str, error: str = None):
        with self._lock:
            self._state = state_name
            self._state_text = UPLOAD_STATE_TEXT.get(state_name, state_name)
            if error is not None:
                self._last_error = error
            if state_name == 'authed':
                self._session_start = time.time()
            elif state_name in ('idle', 'waiting_source', 'connecting', 'retrying', 'error'):
                self._session_start = 0.0

    def _close(self):
        with self._lock:
            sock = self._sock
            self._sock = None
            self._authed = False
            self._encoder = None
            self._active_protocol = ''
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def _sleep(self, seconds: float):
        """可被 stop() 快速打断的 sleep（不依赖全局事件，本模块独立生命周期）。"""
        end = time.time() + max(0.0, seconds)
        while self._running and time.time() < end:
            time.sleep(min(0.2, max(0.0, end - time.time())))

    def _connect(self) -> bool:
        """TCP 建连 + NTRIP SOURCE 握手。成功返回 True，失败不抛异常。

        失败时会把原因记到 `self._last_fail_kind`，调用方据此选退避表：
          network —— 连不上 / 握手超时 / 被 RST：秒级退避，很快就能恢复
          auth    —— 云端明确拒绝（401 / 连接数已满 / 挂载点不存在）：
                     重试再快也没用，降到分钟级，避免被封 IP
        """
        self._set_state('connecting')
        last_kind = 'network'
        ladder = self._protocol_ladder()
        if not ladder:
            self._last_fail_kind = 'auth'
            self._set_state('error', error=self._missing_credentials())
            return False
        for protocol in ladder:
            ok, kind, status_line = self._attempt(protocol)
            if ok:
                self._active_protocol = protocol
                self._last_fail_kind = ''
                self._set_state('authed')
                logging.info(f"上传出口认证通过（{protocol}），开始推送：{self.target()}")
                return True
            last_kind = kind
            if kind == 'network':
                break
            if kind == 'auth' and protocol == 'ntrip1' and 'ntrip2' in ladder:
                continue
            if kind == 'auth':
                break
        self._last_fail_kind = last_kind
        if last_kind == 'auth':
            self._last_fail_kind = 'auth'
            self._set_state('error', error=self._last_error or '认证失败')
        else:
            self._set_state('retrying', error=self._last_error or '上传握手失败')
        return False

    def _protocol_ladder(self):
        """按已填凭据给出要依次尝试的 NTRIP 版本，顺序即优先级。

        NTRIP 标准里这两套凭据是分开的，不能互相顶替：
          NTRIP 1.0/0.9 —— SOURCE 请求行带挂载点上传密码，Caster 只校验
                           「挂载点 + 该密码」，不认任何账号
          NTRIP 2.0     —— POST + Basic，校验挂载点绑定的用户名 + 用户密码，
                           不认挂载点上传密码

        所以缺哪套就跳过哪一档，只有两套都填了才按 v1 → v2 降级。
        这也顺带省掉一次注定失败的握手：只填了 2.0 凭据时不会先拿空密码
        去打一枪 v1。
        """
        v1_ready = bool(self._password)
        v2_ready = bool(self._user and self._v2_password)
        if self._protocol == 'ntrip1':
            return ['ntrip1'] if v1_ready else []
        if self._protocol == 'ntrip2':
            return ['ntrip2'] if v2_ready else []
        ladder = []
        if v1_ready:
            ladder.append('ntrip1')
        if v2_ready:
            ladder.append('ntrip2')
        return ladder

    def _missing_credentials(self) -> str:
        """凭据不全时给一句能照着补的话，而不是笼统的「认证失败」。"""
        if self._protocol == 'ntrip2':
            if not self._user:
                return 'NTRIP2 需要挂载点绑定的用户名'
            return 'NTRIP2 需要用户密码（挂载点绑定账号的口令，不是挂载点上传密码）'
        if self._protocol == 'ntrip1':
            return 'NTRIP1 需要挂载点上传密码'
        if self._user and not self._v2_password:
            return '已填用户名但缺用户密码，NTRIP2 这一档跳过'
        return '上传凭据未填：NTRIP1 填挂载点上传密码，NTRIP2 填用户名 + 用户密码'

    def _attempt(self, protocol):
        sock = None
        try:
            sock = connect_to_host(self._host, int(self._port))
            sock.settimeout(NTRIP_HANDSHAKE_TIMEOUT)
            if protocol == 'ntrip1':
                header = build_source_v1(self._mountpoint, self._password,
                                         'NTRIP 2RTKserver')
            else:
                # NTRIP2 只用「用户密码」，绝不回退到挂载点上传密码：标准里
                # 这是两套凭据，混用会在真实 Caster 上表现为 401。
                header = build_post_v2(self._mountpoint, self._host,
                                       int(self._port), self._user,
                                       self._v2_password,
                                       'NTRIP 2RTKserver',
                                       self._ntrip_str)
            sock.sendall(header)
            response = read_response_header(sock, 'upload',
                                            NTRIP_HANDSHAKE_TIMEOUT)
            kind = classify_upload_response(response)
            if kind != 'ok':
                self._last_error = self._describe_reject(response.status_line)
                logging.error(f"上传 Caster 拒绝（{protocol}）：{response.status_line}")
                sock.close()
                return False, kind, response.status_line
            sock.settimeout(CASTER_WRITE_TIMEOUT)
            with self._lock:
                self._sock = sock
                self._authed = True
                self._encoder = ChunkedEncoder() if protocol == 'ntrip2' else None
                self._sent_bytes = 0
                self._sent_frames = 0
                self._rate_last_time = time.time()
                self._rate_last_bytes = 0
                self._rate_bps = 0
            return True, 'ok', response.status_line
        except ValueError as e:
            # 握手头都拼不出来（例如挂载点非法、NTRIP1 密码含空格破坏了
            # `SOURCE <密码> <挂载点>` 的字段分隔）。这是配置问题，重试
            # 多少次都一样，按 auth 处理让退避降到分钟级，别刷屏。
            self._last_error = f'上传参数不合法：{e}'
            logging.error(f"上传出口参数不合法（{protocol}）：{e}")
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            return False, 'auth', str(e)
        except Exception as e:
            self._last_error = str(e)
            logging.error(f"上传出口握手失败（{protocol}）：{e}")
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            return False, 'network', str(e)

    @staticmethod
    def _describe_reject(resp: str) -> str:
        """把云端拒绝的响应翻译成一句现场能直接照着查的话。

        原来只有"认证失败：<首行>"，而最常见的两种拒绝（连接数超限、账号密码错）
        首行往往都是 `HTTP/1.0 401 Unauthorized`，看不出该改什么。
        """
        head = (resp.splitlines() or ['无响应'])[0].strip() or '无响应'
        low = resp.lower()
        if 'connection limit' in low or 'too many' in low or 'maximum' in low:
            return f"云端拒绝：该账号连接数已满（{head}）"
        if 'mountpoint' in low or 'not found' in low or '404' in low:
            return f"云端拒绝：挂载点不存在或无权限（{head}）"
        if '401' in head or 'unauthorized' in low:
            return f"云端拒绝：账号或密码不正确（{head}）"
        return f"云端拒绝：{head}"

    def _retry_connect(self):
        """建连直到成功、被 stop() 打断，或数据源没数据。

        退避按失败类型分表：网络类 2→5→10→20→30 秒，认证类 30→60→120→300 秒。
        原先固定 5 秒、不分类型，密码错的时候等于每 5 秒去敲一次门。
        """
        while self._running and self._sock is None:
            # 门闸同样管着重连：数据源没数据时不再一轮轮去认证（那正是云端
            # 反复踢源的来源），等有了数据再连。
            if self._pause_if_no_source():
                # 断流退场不是"连接失败"：数据恢复后应立刻以最短间隔重试，
                # 而不是承接断流前的退避档位（否则恢复后可能白等 30 秒）。
                self._net_backoff.reset()
                self._auth_backoff.reset()
                self._retry_wait = 0.0
                return
            if self._connect():
                self._net_backoff.reset()
                self._auth_backoff.reset()
                self._retry_wait = 0.0
                return
            delay = self._next_retry_delay()
            self._retry_wait = delay
            logging.warning(f"上传出口 {delay:.0f} 秒后重连（{self._fail_desc()}）")
            self._sleep(delay)

    def _next_retry_delay(self) -> float:
        if self._last_fail_kind == 'auth':
            return self._auth_backoff.next_delay()
        return self._net_backoff.next_delay()

    def _fail_desc(self) -> str:
        if self._last_fail_kind == 'auth':
            return self._auth_backoff.describe()
        return self._net_backoff.describe()

    def _session_age(self) -> float:
        """当前认证会话已持续多久（秒）。0 表示还没建立会话。"""
        with self._lock:
            return (time.time() - self._session_start) if self._session_start else 0.0

    def _source_idle_seconds(self) -> float:
        """距最近可上传 payload 的秒数；从没收到过时返回 inf。

        这里刻意不用 last_data_ts（任意数据）：模块只出 NMEA 时字节一直在流，
        用它判断会让上传端以为"有数据"而抢先认证，然后一个 RTCM 都发不出去，
        又被云端当空闲源踢掉——正是要防的那件事。
        """
        if self._stream_forwarding == 'passthrough' or self._stream_format in ('ssr', 'raw'):
            ts = state.last_stream_ts or state.last_rtcm_ts
        else:
            ts = state.last_rtcm_ts
        return (time.time() - ts) if ts else float('inf')

    def _pause_if_no_source(self) -> bool:
        """数据源断流时主动退场：断开上传并停在 waiting_source，等数据恢复。

        为什么必须主动断：NTRIP 的 SOURCE 连接没有心跳，光靠 sendall 抛错永远
        发现不了"云端已经在踢我"。数据停了就自己走，比被踢掉再重连对云端友好，
        也不会在 caster 侧留下半死会话。

        成本：只读一个时间戳（state.last_rtcm_ts），不读串口、不开线程、不轮询
        模块。调用点也只有两处——「准备建连」和「队列空了没东西可发」，
        数据流动期间一次都不调。

        返回 True 表示"本轮已经处理过，调用方应重新判断"。
        """
        idle = self._source_idle_seconds()
        if idle <= SOURCE_STALL_TIMEOUT:
            return False
        age = int(idle) if idle != float('inf') else -1
        if self._sock is not None:
            reason = (f"数据源已 {age} 秒没有 RTCM 帧，已主动断开上传"
                      if age >= 0 else "数据源没有 RTCM 帧，已主动断开上传")
            logging.warning(f"上传出口：{reason}（避免被云端判定空闲后踢线）")
            self._close()
            self._set_state('waiting_source', error=reason)
        elif self._state != 'waiting_source':
            self._set_state('waiting_source', error='数据源没有 RTCM 帧，等待后再认证')
        # 等数据源期间没有"多久后重连"这回事，别让状态页挂着上一次的倒计时
        self._retry_wait = 0.0
        self._sleep(0.5)
        return True

    def _loop(self):
        # 首次建连：必须等数据源真的有数据；失败就按退避表重试
        self._retry_connect()

        while self._running:
            try:
                data = self._outbox.get(timeout=0.5)
            except queue.Empty:
                # 运行期断流熔断只在这里做：队列空了 = 确实没东西可发，
                # 这时读一次时间戳判断即可。有数据在流动时完全跳过，
                # 不给数据面增加任何额外负担（原先放在循环顶部是每 0.5 秒
                # 无条件判一次，属于"一直在检测数据源"）。
                if self._pause_if_no_source():
                    continue
                # 队列空 = 这一秒没有新字节，检查 CRC 闸里有没有卡了半帧的尾巴。
                # 只在这里做，数据流动期间一次都不碰缓冲区。
                try:
                    self._crc_gate.flush_stale()
                except Exception:
                    pass
                self._warn_bad_frames()
                # 会话轮换：跑满 CASTER_SESSION_MAX_AGE 就主动断一次重连。
                # 目的不是修 bug，而是规避半开连接——云端断电 / NAT 老化时
                # TCP 不发 FIN，而 RTCM 只有 1~2 KB/s，sendall 迟迟不报错，
                # 状态页会一直显示"正在推送"但云端什么都收不到。
                age = self._session_age()
                if (CASTER_SESSION_MAX_AGE > 0 and self._sock is not None
                        and age > CASTER_SESSION_MAX_AGE):
                    logging.info(f"上传会话已持续 {age / 60:.0f} 分钟，主动轮换连接")
                    self._set_state('retrying', error='会话轮换：主动重连以规避半开连接')
                    self._close()
                    self._retry_connect()
                    continue
                if self._sock is None and self._running:
                    self._retry_connect()
                continue

            # 锁内取快照，避免与 stop()/重连并发把 self._sock 置 None 后仍去 sendall
            with self._lock:
                sock = self._sock
            if sock is None:
                # 连接不可用：丢掉这一帧，并（重新）尝试建连。
                #
                # 这里不能只 continue。数据源稳定推流时 _outbox 几乎永远非空，
                # 而重连原先只挂在 queue.Empty 分支上，于是"连接断开 + 数据仍在
                # 流动"这个最常见场景（云端重启、认证被拒后又恢复）永远等不到
                # 重连，上传就永久停在断开状态——本地模拟一跑就复现：
                # 队列每 0.2 秒进一帧，_pause_if_no_source 自始至终只被调用一次。
                # 门闸与退避仍在 _retry_connect 内部生效，不会因此空转。
                if self._running:
                    self._retry_connect()
                continue

            try:
                wire = self._encoder.encode(data) if self._encoder else data
                sock.sendall(wire)
                with self._lock:
                    self._sent_bytes += len(data)
                    self._sent_frames += 1
                self._tick_rate()
                # 发送路径上也判一次坏帧率：数据一直在流时队列几乎不会空，
                # 只挂在 queue.Empty 上等于永远不检查。这里只是一次时间戳比较。
                self._warn_bad_frames()
            except Exception as e:
                logging.error(f"上传出口发送失败：{e}")
                with self._lock:
                    self._reconnects += 1
                self._last_fail_kind = 'network'
                self._set_state('retrying', error=str(e))
                self._close()
                self._retry_connect()
        self._close()

    def _tick_rate(self):
        now = time.time()
        with self._lock:
            if now - self._rate_last_time >= 2.0:
                elapsed = now - self._rate_last_time
                if elapsed > 0:
                    self._rate_bps = int((self._sent_bytes - self._rate_last_bytes) / elapsed)
                self._rate_last_time = now
                self._rate_last_bytes = self._sent_bytes

    def _warn_bad_frames(self):
        """坏帧率超阈值时限频告警。

        为什么值得单独一条日志：串口链路丢字节时，上传一切"看起来正常"——
        连接在、速率在、云端不报错，唯一异常就是客户端解不出固定解。
        这条 warning 是现场唯一能自己冒出来的早期信号，所以限频 60 秒、
        只在真的有帧进来时才判，避免把日志刷满。
        """
        now = time.time()
        if now - self._last_bad_report < 60:
            return
        self._last_bad_report = now
        try:
            snap = self._crc_gate.snapshot()
        except Exception:
            return
        total = snap['frames_ok'] + snap['frames_bad']
        if not snap['enabled'] or total < 10 or snap['bad_rate'] < 1.0:
            return
        logging.warning(
            f"上行 RTCM 帧校验失败 {snap['frames_bad']}/{total} 帧"
            f"（{snap['bad_rate']}%），已丢弃 {snap['dropped_bytes']} 字节、"
            f"截断 {snap['truncated_frames']} 帧；请检查串口链路"
            f"（线材 / USB 转串口 / 波特率 / 流控）")


# ==================== 对外接口（单例存放在 core.state） ====================
def start_caster_uploader(cfg) -> Optional[CasterUploader]:
    """按独立开关启动上传出口；未勾选则什么都不做。"""
    if str(cfg.get('caster_enabled', '0')) != '1':
        stop_caster_uploader()
        logging.info("未勾选「上传到云端 Caster」，跳过启动")
        return None
    if not (cfg.get('caster_host') or '').strip():
        stop_caster_uploader()
        logging.warning("已勾选上传出口但未填地址，跳过启动")
        return None
    # 上传参数没变就复用现有实例：保存配置会整体重启数据面，若每次都先 stop()
    # （join 最长 3 秒），这段时间 feed() 进来的帧只能丢掉，等于每次改配置白断一次。
    existing = state.caster_uploader
    if existing is not None and existing.matches(cfg):
        logging.info("上传出口配置未变，复用当前连接")
        return existing
    stop_caster_uploader()
    up = CasterUploader(cfg)
    up.start()
    state.caster_uploader = up
    return up


def stop_caster_uploader():
    if state.caster_uploader is not None:
        state.caster_uploader.stop()
        state.caster_uploader = None
        logging.info("上传出口已停止")


def feed(data):
    """把数据投递给上传出口（未启用时是空操作）。"""
    if state.caster_uploader is not None:
        state.caster_uploader.feed(data)
