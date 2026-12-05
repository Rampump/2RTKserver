# -*- coding: utf-8 -*-
"""共享状态池：全项目唯一的可变单例与三张注册表。

为什么需要这一层：
    拆包前所有模块共享 server.py 的模块级全局变量；拆包后如果各模块
    各自维护副本，就会出现「出口明明开了，状态页永远显示未运行」这类
    极难定位的问题。所以可变单例只在本模块存一份。

硬规则（务必遵守）：
    禁止 `from ..core.state import local_caster`。
    `from ... import` 在导入瞬间就把当时的 None 绑死在自己的模块命名空间里，
    之后主程序给 state.local_caster 赋值，对那个名字毫无影响。
    一律 `from ..core import state` 再用 `state.local_caster`。

本模块不 import 任何项目内模块，保证可以被任何人安全导入。
"""
import threading
from collections import deque

# ==================== 跨线程事件（必须全局单例） ====================
thread_exit_event = threading.Event()   # 单轮运行的数据源/出口退出信号
shutdown_event = threading.Event()      # 进程级退出信号（由 SIGTERM/SIGINT 置位）
restart_event = threading.Event()       # 「保存并重启」信号，只重启数据面

worker_thread = None                    # 当前数据源线程，用于防止重复推流
# 中继当前持有的 socket：forward_relay 会在每次建连/重连后更新它。
# lifecycle 门闸失败时要主动 close 才能打断阻塞中的 recv（thread_exit_event
# 中断不了 socket.recv），且必须是最新的那个 socket —— 重连后旧引用已失效。
source_socket = None

# ==================== 数据源门闸（三个出口共用） ====================
# 为什么需要：出口原先无条件先于数据源启动。模块没插时上传端照样去云端认证，
# 云端看到"SOURCE 连上了却一个字节不发"，几秒后把源踢掉；而数据源探测失败又会让
# 本轮走 finally 把出口拆掉重来——真机日志实测就是每 7.06 秒一轮的上下线。
#
# 判据分两级（2026-11-24 修正）：**"源活着"和"能上传"不是一回事**。
# 早先只认 RTCM 帧，导致只出 NMEA 的模块连串口都找不到、门闸永远不开——现场
# 看到的就是"有数据但三路全停"。现在的约定：
#   last_data_ts      —— 任意非空字节就刷新（distributor 写；源活着，本地两路看它）
#   last_rtcm_ts      —— 解析线程解出并校验过 CRC 的 RTCM 帧才刷新（云端防踢看它）
#   first_data_event  —— 本轮首帧任意数据到达，lifecycle 用它做"起出口前"的门闸
#   source_state      —— 给前端看的状态：unknown / waiting / ok / stalled / alive_no_rtcm
#
# 成本：两个时间戳由 distributor 顺手写，扫一次 0xD3 是 C 层 find，
# 900 B/s 的流下可以忽略；运行期不额外开线程、不额外读串口、不轮询模块。
last_data_ts = 0.0          # 任意数据的最近时刻
last_rtcm_ts = 0.0          # RTCM 帧的最近时刻（云端上传唯一判据）
last_stream_ts = 0.0        # 当前 profile 下可转发 payload 的最近时刻
first_data_event = threading.Event()
source_state = 'unknown'
source_epoch = 0            # 源会话世代；每次新 relay/串口会话递增

# ==================== RTCM 缓冲与解析结果 ====================
rtcm_buffer = bytearray()
buffer_lock = threading.Lock()
station_info = {}
msg_types_seen = set()
# 源列表里声明的消息类型必须"当前真的在推"。msg_types_seen 是进程级累加集合，
# 跑过中继（MSM7）再切回串口（MSM4）时不会清空，会把 1077/1087… 残留在 STR 行里误导移动站。
msg_types_recent = {}        # 消息类型 -> 最近一次观测时间
# 统计代数：换源/重连清空统计时 +1，随广播一起下发。
# 前端手里有星座卡片、卫星计数这些"本路专属"的东西，只靠自己的重连事件清不干净
# （重连后接着收新数据，旧卡片还在，而"星座数量"是按字典新增来累加的，键已存在
# 就永远不再加，页面表现就是列表有 6 个星座、数量却是 0）。代数一变前端整体重建。
stats_generation = 0

# ==================== WebSocket 监控连接 ====================
clients = []                 # list[WSClient]：每个监控连接一个待发队列
clients_lock = threading.Lock()  # 只保护 clients 列表本身，不再保护"发送"动作

# ==================== 出口单例 ====================
local_caster = None
local_caster_last_error = ''
serial_bridge = None
caster_uploader = None

# ==================== 旁路模块单例 ====================
announcer = None             # ZeroconfAnnouncer，未启用/依赖缺失时为 None

# ==================== 标定租约（方案 §2.4 / §3.4） ====================
# 这两个名字必须留在本模块：`main()` 的 gate 分支要读它们，而 core 层
# 绝不允许 import 标定包。语义只有两条：
#   hold 置位 = 有人正独占串口，本轮不许起数据面；
#   beat 是标定工作线程的时间戳，30 秒不动就判定线程已死、强制放开。
calibration_hold = threading.Event()
calibration_beat = 0.0

# 标定侧当前打开的串口通道（`lease.channel` 的引用）。
#
# 为什么需要在 core 层留一个引用：看门狗判定"标定线程已死"时会强制清 gate，
# 但标定线程可能正卡在一次 20 秒的 CORS recv 里，要等下一个 `_checkpoint()`
# 才会抛 TaskEvicted 并关 fd。这期间数据面已经重新 open 同一个串口，两个 fd
# 抢字节。驱逐时直接 close 这个通道，阻塞中的 recv 会立刻抛错，任务秒退。
# 只存引用、不做任何导入，core 仍不依赖标定包。
calibration_channel = None

# 标定租约专用：`run_once()` 这一轮是否正在执行。
#
# 为什么单靠 `worker_thread` 不够（真机踩到过，2026-11-11 05:51）：
# `run_once()` 在**起数据源之前**就要先打开串口做探测（`detect_serial()`），
# 那几秒里 `worker_thread` 还是 None，标定方看到 None 就以为"数据面已让位"，
# 于是两个进程同时 open("/dev/ttyUSB0")——标定的 `$PQTMVERNO` 被主程序读走，
# 表现为"模块无应答（已串口收到 224 字节）"，20 秒后判失败。
# 前几次标定能成功、偏偏这次失败，差别就在这里：那几次 `worker_thread` 非空，
# 等待逻辑生效；这一次正好落在探测窗口内，守卫直接放行了。
run_once_active = False

# 标定线程专用：这一时刻 `thread_exit_event` 的置位属于"数据面自己的重启"，
# 与标定任务无关，标定侧的重试循环不得据此提前退出。
#
# 为什么必须分开（真机踩到过，2026-11-11 06:03）：
#   `run_once()` 在"上一轮工作线程尚未退出"时会 `thread_exit_event.set()`。
#   而 `lease.acquire()` 为了唤醒来 `restart_event.set()`，主循环醒来后如果
#   恰好已过 `_calibration_gate()` 那个判断才走到 `run_once()`，就会命中这条分支。
#   于是标定线程（同一进程！）在 `CORS_CONNECT` 调 `connect_to_host()` 时，
#   `@retry` 包装器第一行看到 `thread_exit_event` 已置位，立刻抛
#   `ThreadExitRequested()`——它不带参数，`str(e)` 是空串，最终显示成
#   "连接失败："（冒号后什么都没有），socket 一次都没发出去。
#   现场表现是"裸 socket 和手工调 connect() 都正常，偏偏标定时连不上"，
#   因为手工调用在另一个进程里，那个进程的事件是空的。
#
# 语义：`calibration_owns_serial` 置位期间，退出信号由标定自己判断
# （`calibration_hold` + `shutdown_event`），不看 `thread_exit_event`。
calibration_owns_serial = False

# 标定模块在导入时注册；数据源通过这个回调读取“同端口最近一次标定确认
# 的波特率”，避免 sources 反向 import calibration。
confirmed_serial_baud_provider = None


def get_confirmed_serial_baud(port):
    provider = confirmed_serial_baud_provider
    if provider is None:
        return None
    try:
        return provider(port)
    except Exception:
        return None

# ==================== 运行状态（首页卡片） ====================
run_status = {
    "mode": "",
    "data_source": "",
    "target_caster": "",
    "data_sent": "0B",
    "run_time": "0h 0m 0s",
    # 配置校验拦住启动的原因（空串=没问题）。校验失败原先只写日志，
    # 网页上三路出口全不动却没有任何提示，现场只能猜。
    "config_error": "",
    # 数据源正在重连时的进度（kind/count/next_delay/detail，空 dict=没在重连）。
    # 由 relay_source 在重连那一刻写一次，收到数据后清空；前端拼成一句提示。
    "source_retry": {},
}
run_status_lock = threading.Lock()

# 日志/print 历史环形缓冲，WS 首帧要回放给新连接
log_history = {
    'log': deque(maxlen=100),
    'print': deque(maxlen=100),
}

# ==================== 三张注册表（向下通知，不反向 import） ====================
# outlets: name -> {'publish': callable(Segment|bytes), 'accepts': tuple,
#                   'error_label': str}
# 由 outlets 包在导入时自注册；distribute() 只遍历这张表，不 import 具体出口模块。
outlets = {}

# snapshot_providers: name -> callable() -> dict
# 状态提供者注册表，Web 层只读这里，不直接 import 业务模块。
snapshot_providers = {}

# hooks: 旁路模块（mDNS 等）挂载点，由 lifecycle 在启动/退出时统一调用
hooks = {'startup': [], 'shutdown': []}

# publish: 日志/状态 → WS 的出口。由 web.app.create_app() 赋值为 ws.send_to_clients。
# 拆包前是直接调 send_to_clients；现在反向：底层只往这里丢，不知道 WS 存在。
publish = None


def broadcast(message):
    """把一条消息推给所有监控连接；未初始化或出错都不抛异常。

    底层（解析线程、日志 Handler）只调这个函数，不 import web 层。
    """
    fn = publish
    if fn is None:
        return
    try:
        fn(message)
    except Exception:
        pass


def reset_runtime_state():
    """清空单轮运行期的可变状态（重启数据面时用，不动事件对象与单例）。"""
    global last_data_ts, last_rtcm_ts, last_stream_ts
    msg_types_seen.clear()
    msg_types_recent.clear()
    with buffer_lock:
        rtcm_buffer.clear()
    station_info.clear()
    last_data_ts = 0.0
    last_rtcm_ts = 0.0
    last_stream_ts = 0.0


def iter_snapshots():
    """返回所有已注册状态提供者的快照 {name: dict}，单个失败不影响其它。"""
    result = {}
    for name, provider in list(snapshot_providers.items()):
        try:
            result[name] = provider()
        except Exception:
            result[name] = {}
    return result
