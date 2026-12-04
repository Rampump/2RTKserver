# -*- coding: utf-8 -*-
"""生命周期：一次运行（run_once）与进程主循环（main）。

边界约定（改配置只重启数据面，Web 与全局资源不动）：
  - 出口是否启动，只看各自的 _enabled 独立开关（与本函数里的 mode 无关）；
  - 数据源是否启动，只看 mode；
  - **三个出口都受「数据源门闸」约束**：拿不到首帧 RTCM 就一个都不开
    （否则会出现"云端已认证、本地已 listen，但一个字节都发不出去"，
    云端反复踢源站——真机日志实测 7 秒一轮）；
  - 任何模块启动失败都只记日志，不阻断其他模块，也不中断整体运行。

退出语义（本次拆分新增，原代码缺失）：
  SIGTERM/SIGINT → shutdown_event → run_once 的 finally 停数据源与三个出口
                 → hooks['shutdown'] 让 mDNS 发 TTL=0 道别包 → 正常返回 0
  没有这一条时 systemd 直接砍进程，mDNS 记录会在局域网里残留 120 秒指向已停机设备。
"""
import logging
import signal
import sys
import threading
import time

import serial

from .. import paths
from ..utils.common import ThreadExitRequested, interruptible_sleep
from ..utils.logger import log_startup_banner, setup_logging
from ..utils.network import get_local_ip
from ..outlets import register_all
from ..outlets.caster_uploader import (mark_upload_state, start_caster_uploader,
                                       stop_caster_uploader)
from ..outlets.local_caster import start_local_caster, stop_local_caster
from ..outlets.radio_bridge import start_serial_bridge, stop_serial_bridge
from ..sources.relay_source import forward_relay
from ..sources.rtcm_parser import process_rtcm_buffer, reset_stats
from ..sources.serial_source import detect_serial, upload_via_serial
from ..validation import last_error, validate_config
from . import state
from .config import get_config, init_db, migrate_admin_password
from .constants import (ART_LOGO, SOURCE_FIRST_DATA_TIMEOUT, WEB_HOST, WEB_PORT)
from .status import describe_targets, push_run_status


def install_signal_handlers():
    """把 SIGTERM/SIGINT 翻译成 shutdown_event，让 finally 有机会跑完。

    systemd 停服默认发 SIGTERM；Python 不注册 handler 时进程会被直接终止，
    run_once 的 finally 与 mDNS 道别包全都执行不到。
    """
    def _handler(signum, _frame):
        if not state.shutdown_event.is_set():
            logging.info(f"收到退出信号 {signum}，开始按逆序停止（最多等待 5 秒）")
        state.shutdown_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            # 非主线程或平台不支持时忽略：不影响主流程
            pass


def _run_startup_hooks():
    for fn in list(state.hooks['startup']):
        try:
            fn()
        except Exception as e:
            # 旁路模块（mDNS）失败绝不影响主程序启动
            logging.warning(f"启动钩子执行失败（已忽略）：{e}")


def _run_shutdown_hooks():
    for fn in list(state.hooks['shutdown']):
        try:
            fn()
        except Exception as e:
            logging.warning(f"退出钩子执行失败（已忽略）：{e}")


# ==================== 局域网固定地址（mDNS）挂载点 ====================
# 只在 main() 里挂一次。所有异常都被吞掉：mDNS 是旁路能力，
# 它坏掉绝不能让 Web 配置页和数据转发跟着坏。
def _register_discovery_hooks():
    from ..version import __version__ as APP_VERSION

    def startup():
        from ..discovery.zeroconf_announcer import ZeroconfAnnouncer
        ann = ZeroconfAnnouncer(web_port=WEB_PORT, on_address_change=_on_mdns_address_change,
                                version=APP_VERSION)
        started = ann.start()
        # start() 失败但维护循环已经起来了（开机时网卡还没拿到地址）也要留下：
        # 否则网络就绪后没人重试，退出时也没人发道别包。
        if started or ann.pending:
            state.announcer = ann

    def shutdown():
        ann = state.announcer
        state.announcer = None
        if ann is not None:
            ann.stop()

    state.hooks['startup'].append(startup)
    state.hooks['shutdown'].append(shutdown)


def _on_mdns_address_change(addresses):
    """IP 变了：立刻把新 IP 推给已打开的页面，安卓用户不用刷新也知道该用哪个地址。"""
    try:
        from .status import push_run_status
        push_run_status()
    except Exception:
        pass


def _sync_mdns_ntrip_port():
    """把本地 Caster 的实际端口同步到 mDNS（只用于展示，失败不影响取流）。"""
    ann = state.announcer
    if ann is None:
        return
    try:
        if state.local_caster is not None:
            from .constants import LOCAL_CASTER_MOUNTPOINT
            ann.set_ntrip(state.local_caster.port, LOCAL_CASTER_MOUNTPOINT)
        else:
            ann.set_ntrip(None)
    except Exception as e:
        logging.debug(f"同步 mDNS 的 NTRIP 端口失败（忽略）：{e}")


def run_once():
    """一轮完整运行：先起数据源并确认有数据，再开出口；停机严格逆序。"""
    # 上一轮的工作线程若仍未退出（例如卡在阻塞的 recv 里），
    # 绝不能再起一个新线程：否则两个线程会同时向同一个挂载点推流、抢同一个串口。
    if state.worker_thread is not None and state.worker_thread.is_alive():
        logging.error("上一轮工作线程尚未退出，为避免重复推流暂缓启动新实例")
        state.thread_exit_event.set()
        time.sleep(1)
        return

    # 退出信号只在「确认上一轮线程已经死了」之后才清。
    # 原先放在 _run_once_body 开头清，而 _run_once_body 可能在旧线程还活着时
    # 就跑起来（守卫只拦 1 秒），于是老线程刚看到 set() 又被清掉，"自行退出"
    # 变成永远退不出；更糟的是它还会往新一轮的 first_data_event 里写数据，
    # 让门闸用旧线程的数据"假通过"。所以清信号这件事必须跟着守卫一起做。
    state.thread_exit_event.clear()

    # 从这一行开始，本轮就算"数据面占用中"：`detect_serial()` 会在起线程之前
    # 打开串口探测，标定方必须能看到这个标志才不会在同一时刻抢同一个口。
    state.run_once_active = True
    try:
        _run_once_body()
    finally:
        state.run_once_active = False


def _wait_first_source_data(timeout: float, relay_thread=None) -> bool:
    """等本轮第一帧**任意数据**（不再要求是 RTCM）。

    为什么放宽：只出 NMEA 的模块（没配成输出 RTCM、或刚上电还在吐 ASCII 提示）
    串口是活的，若门闸只认 RTCM 就会一直判"没数据"，本地 Caster / 数传也跟着
    永远不开——现场看到的就是"插了模块但三路全停、像锁死"。
    "能不能上传"由上传端自己按 last_rtcm_ts 判断，不需要在这里一并卡住。

    返回 False 只表示「等超时」；被重启/退出信号打断时抛 ThreadExitRequested，
    交给调用方的统一出口去停机——两种情况的处理完全不同（超时要落一条
    "数据源无数据"的前端提示，打断则是正常让位）。
    """
    deadline = time.time() + timeout
    waiting_marked = False
    while True:
        if state.first_data_event.wait(0.2):
            return True
        # 标定方要独占串口时会置 restart_event：这轮必须马上让位，不能等满 10 秒
        if state.shutdown_event.is_set() or state.restart_event.is_set():
            raise ThreadExitRequested()
        # relay 线程自己持有认证/网络退避与重连循环。门限到点后必须让它继续
        # 睡完 AUTH_BACKOFF；把它杀掉会让主循环每十几秒重新认证一次。
        if relay_thread is not None:
            if not relay_thread.is_alive():
                return False
            if time.time() >= deadline and not waiting_marked:
                _mark_source_waiting(timeout, 'relay_retry')
                waiting_marked = True
            continue
        if time.time() >= deadline:
            return False


def _mark_source_waiting(timeout: float, reason: str = 'no_data'):
    """门闸没过：把「为什么没数据」写进 run_status，前端据此显示提示条。

    reason 区分两种现场：
      no_device —— 连串口都没找到（模块没插 / 驱动没起来），原先这条分支
                   只写日志、不落状态，于是"没插模块"反而比"有口无数据"
                   更沉默，用户什么都看不到。
      no_data   —— 找到串口了，但 10 秒内一个字节都没读到。
    """
    state.source_state = 'waiting'
    state.last_data_ts = 0.0
    state.last_rtcm_ts = 0.0
    state.last_stream_ts = 0.0
    state.run_status['source_state'] = 'waiting'
    state.run_status['source_idle_seconds'] = 0
    if reason == 'no_device':
        state.run_status['source_hint'] = (
            "未检测到 RTK 模块（没有任何可用串口），本地 Caster / 数传 / 云端上传均已暂停")
    elif reason == 'open_failed':
        state.run_status['source_hint'] = (
            "找到串口但打开失败（可能被其他程序占用或权限不足），"
            "本地 Caster / 数传 / 云端上传均已暂停")
    elif reason == 'relay_retry':
        state.run_status['source_hint'] = (
            f"中继数据源 {timeout:.0f} 秒内未收到数据，正在按退避策略重试；"
            "本地 Caster / 数传 / 云端上传等待数据源恢复")
    else:
        state.run_status['source_hint'] = (
            f"数据源 {timeout:.0f} 秒内没有收到任何数据（模块未输出或上游无流），"
            "已暂停本地 Caster / 数传 / 云端上传")
    state.run_status['mode'] = '等待数据源'
    state.run_status['mode_key'] = 'waiting_source'
    try:
        push_run_status()
    except Exception as e:
        logging.debug(f"推送等待数据源状态失败（忽略）：{e}")


def _run_once_body():
    """`run_once()` 的实际内容。拆出来只为让 `run_once_active` 覆盖整轮。"""
    # 标定租约已置 gate：这一轮本来就不该起数据面。
    # 主循环入口已经判过 `_calibration_gate()`，但标定方是**在两次循环之间**
    # 才置位的，那时主循环可能已经过了那个判断正往这里走。进来再判一次，
    # 否则会让位窗口里又起一轮、又去 open 串口（05:51 那次就是这么撞上的）。
    if state.calibration_hold.is_set():
        logging.info("标定租约已持有串口，本轮不启动数据面")
        return

    # 退出信号已在 run_once() 入口（确认上一轮线程已死后）清过，这里不再清。
    # 换数据源后，上一轮的消息类型不能带进来，否则源列表会描述已不存在的数据。
    # 一并清频率表与基站信息：频率表原先从不重置，old 类型会以 (1) 一直挂着。
    reset_stats()

    ser = None
    relay = None
    source_thread = None

    try:
        cfg = get_config()
        if not validate_config(cfg):
            logging.error("监测到配置信息无效，将于5秒后重新读取")
            time.sleep(5)
            return

        mode = cfg['mode']

        # 门闸状态按轮重置：上一轮的数据不能当成这一轮的"有数据"
        state.first_data_event.clear()
        state.last_data_ts = 0.0
        state.last_rtcm_ts = 0.0
        state.last_stream_ts = 0.0
        state.source_state = 'unknown'
        state.run_status['source_retry'] = {}

        # ==================== 阶段 2：启动数据源（先起，出口等它）====================
        # 顺序为什么反过来：出口是「对外可见」的——本地 Caster 一开始 listen，局域网
        # 流动站就会连进来；上传出口一启动就去云端认证，云端会把它当成一个在线源站。
        # 数据源没有数据时这两件事都是错的，而且数据源失败会让本轮 return、finally
        # 再把出口拆掉重来——真机日志实测就是每 7.06 秒一轮 SOURCE 上线/下线，云端
        # 只能反复踢。所以：先确认真的有 RTCM，再开任何一个出口。
        if mode == 'serial':
            logging.info("进入串口模式")
            port, baud = detect_serial(cfg)
            if not (port and baud):
                logging.warning("未检测到有效串口，5秒后重试")
                _mark_source_waiting(0, 'no_device')
                interruptible_sleep(5, state.shutdown_event)
                return
            cfg['serial_port'], cfg['baud_rate'] = port, baud
            try:
                ser = serial.Serial(port=port, baudrate=baud, timeout=1)
            except Exception as e:
                logging.error(f"打开串口失败: {e}")
                _mark_source_waiting(0, 'open_failed')
                interruptible_sleep(5, state.shutdown_event)
                return

            source_thread = threading.Thread(
                target=upload_via_serial,
                args=(ser, cfg, state.thread_exit_event),
                name='source-serial',
                daemon=True
            )
            source_thread.start()
            state.worker_thread = source_thread

        elif mode == 'relay':
            logging.info("进入中继模式")
            source_thread = threading.Thread(
                target=forward_relay,
                args=(cfg, state.thread_exit_event),
                name='source-relay',
                daemon=True
            )
            source_thread.start()
            state.worker_thread = source_thread

        else:
            logging.error(f"未知模式: {mode}")
            time.sleep(5)
            return

        # ==================== 阶段 3：门闸 —— 必须拿到第一帧**任意数据** ====================
        # 串口/中继的线程已经跑起来了，但出口一个都还没开。等不到数据就整轮放弃，
        # 云端连一次认证都不会收到（这是本次修复的核心）。
        # 判据放宽到"任意字节"：只有 NMEA 的模块也算源活着，本地 Caster / 数传
        # 可以开；能不能上传由上传端按 last_rtcm_ts 自己决定，不在这里一起卡死。
        gate_relay = source_thread if mode == 'relay' else None
        if not _wait_first_source_data(SOURCE_FIRST_DATA_TIMEOUT, gate_relay):
            # 先停源线程、再落"等待数据源"状态。否则它在这 5 秒退避里还在读
            # 串口、继续打点，状态会被刷成"有数据"，而三个出口都是关的——
            # 前端于是同时显示"数据源正常"和"三路全停"，比没有提示更误导。
            state.thread_exit_event.set()
            # 必须先主动关闭底层句柄：中继 recv 阻塞在 RELAY_READ_TIMEOUT(20s)、
            # 串口 read 也可能阻塞，thread_exit_event 无法中断它们，join(3)
            # 必然超时。残留线程在这 5s 退避里仍会 distribute()，把刚写的
            # waiting 状态刷回"有数据"，还可能误置 first_data_event 污染下一轮。
            # 用 state.source_socket 而不是局部 relay：forward_relay 重连后会
            # 换成新 socket，只有它指向的才是当前正阻塞在 recv 上的那个。
            if state.source_socket is not None:
                try:
                    state.source_socket.close()
                except Exception as e:
                    logging.error(f"关闭中继连接时出错: {e}")
            if ser is not None:
                try:
                    ser.close()
                except Exception as e:
                    logging.error(f"关闭串口时出错: {e}")
            if source_thread is not None and source_thread.is_alive():
                source_thread.join(3)
            _mark_source_waiting(SOURCE_FIRST_DATA_TIMEOUT)
            logging.warning(
                f"数据源 {SOURCE_FIRST_DATA_TIMEOUT:.0f} 秒内没有收到任何数据，本轮不启用任何出口"
                f"（本地 Caster / 数传 / 云端上传），5 秒后重试")
            interruptible_sleep(5, state.shutdown_event)
            return

        # ==================== 阶段 4：启动数据出口（有数据之后才开）====================
        # 门闸已过：立刻清掉上一次等待留下的提示，别让前端挂着旧文案。
        # 只有 NMEA、还没见到 RTCM 时状态是 alive_no_rtcm —— 本地两路照开，
        # 云端由上传端自己等到 last_rtcm_ts 再认证。
        state.source_state = 'ok' if state.last_rtcm_ts else 'alive_no_rtcm'
        state.run_status['source_state'] = state.source_state
        state.run_status['source_idle_seconds'] = 0
        state.run_status['source_hint'] = ''

        # 顺序：本地 Caster（开始 listen）→ 数传（开串口待命）→ 上传（建连 + 握手）
        # 三者各自独立线程；任何一个启动失败只记日志，绝不影响另外两个，也不影响数据源。

        if str(cfg.get('local_caster_enabled', '0')) == '1':
            start_local_caster(cfg)
            _sync_mdns_ntrip_port()
        else:
            stop_local_caster()
            _sync_mdns_ntrip_port()

        if str(cfg.get('radio_enabled', '0')) == '1':
            start_serial_bridge(cfg)
        else:
            stop_serial_bridge()

        # 上传出口是独立线程 + 队列：建连失败会在后台一直重试，
        # 绝不会把数据源堵在这里（这正是本次改造要根治的老问题）。
        if str(cfg.get('caster_enabled', '0')) == '1':
            start_caster_uploader(cfg)
        else:
            stop_caster_uploader()
            mark_upload_state('idle', cfg, error='')

        logging.info(f"数据出口就绪：{describe_targets(cfg)}")

        # ==================== 阶段 5：等待重启 / 退出信号 ====================
        while not state.restart_event.is_set() and not state.shutdown_event.is_set():
            time.sleep(1)

    except ThreadExitRequested:
        logging.info("检测到重启/退出信号，提前结束本轮运行")
    except Exception as e:
        logging.exception(f"运行主循环run_once时发生未捕获异常: {e}")
        time.sleep(5)

    finally:
        # ==================== 停机：严格按启动的逆序 ====================
        # 1) 先停数据源：不再产生新数据，避免"源还在推、出口已关"的报错
        state.thread_exit_event.set()
        if source_thread is not None and source_thread.is_alive():
            source_thread.join(5)
        if source_thread is None or not source_thread.is_alive():
            state.worker_thread = None
        else:
            # 关键：不再无条件清除退出信号。老线程会在下一次循环检查时看到信号并自行退出；
            # 只要它还活着，worker_thread 就保留，下一轮 run_once 会被守卫拦住。
            logging.warning("数据源线程未在超时时间内退出，将继续等待其自行结束")

        # 2) 再停出口：上传 → 数传 → 本地 Caster
        #    本地 Caster 最后停，让内网客户端尽量晚一刻断流。
        stop_caster_uploader()
        stop_serial_bridge()
        stop_local_caster()
        _sync_mdns_ntrip_port()

        # 3) 关闭数据源自己持有的句柄
        if ser is not None:
            try:
                ser.close()
            except Exception as e:
                logging.error(f"关闭串口时出错: {e}")
        if relay is not None:
            try:
                relay.close()
            except Exception as e:
                logging.error(f"关闭中继连接时出错: {e}")

        if state.restart_event.is_set():
            logging.info("接收到重启指令，等待所有资源关闭后重新加载配置")
            state.restart_event.clear()


def _start_web_thread():
    from ..web.app import create_app
    app = create_app()

    # 注意：这里不能换成 waitress/gunicorn 普通的 HTTP worker。
    # flask-sock 需要服务器支持 WebSocket 协议升级，waitress 不支持，
    # 换上去会直接让监控面板的 /ws 无法连接。
    # 要上生产级 WSGI，需要 gunicorn + gevent worker，故此处保持内置服务器并显式开启多线程。
    web_thread = threading.Thread(
        target=lambda: app.run(host=WEB_HOST, port=WEB_PORT, debug=False,
                               use_reloader=False, threaded=True),
        name='web',
        daemon=True
    )
    web_thread.start()
    return web_thread


# ==================== 标定租约门闸（方案 §2.4 / §3.4） ====================
# 标定线程每 2 秒喂一次心跳；30 秒不动就说明它已经死了（未捕获异常、被强杀等），
# 此时必须强制放开，否则主程序会永久停在"数据面不启动"：网页能开、设备不转发、
# 日志里还一句报错都没有 —— 这是整个标定功能里后果最严重的一种故障。
#
# 为什么是 30 秒而不是 5 秒：Survey-in 单次等待就是秒级，CORS 的 recv 也可能
# 卡 20 秒（NTRIP 读超时），阈值太紧会误杀正常任务。
CALIBRATION_BEAT_TIMEOUT = 30.0


def _calibration_gate():
    """有人独占串口时返回 True，主循环据此跳过本轮数据面。

    为什么是"跳过这一轮"而不是"停掉已有数据面"：
    `run_once()` 的 finally 本来就会 join 数据源线程并关掉串口，标定方等到
    `worker_thread` 为 None 才去 open()，天然避开了抢同一个 fd。
    这里只要保证**不再起新一轮**，串口就一直空着。
    """
    if not state.calibration_hold.is_set():
        # 租约归还时 release() 会置 restart_event（用来"立刻恢复"）。但主循环此刻
        # 正睡在下面的 interruptible_sleep 里，最快也要 1 秒才醒 —— 这个信号对被
        # 睡着的循环没用，反而会被即将启动的 run_once 在入口读到，让它"起来一秒又
        # 自己拆掉"（串口重开、Caster 重连各白做一次）。
        # 所以这里把它吃掉：数据面马上就会重新读一遍配置，配置改动一样会生效。
        if state.restart_event.is_set():
            state.restart_event.clear()
        return False

    beat = state.calibration_beat
    if not beat:
        # 置了 gate 却没写心跳（正常路径不会发生）。按"从此刻开始计时"处理：
        # 30 秒后照样能兜底，而不是因为一个 0.0 就永远等下去。
        state.calibration_beat = time.time()
        beat = state.calibration_beat
    if time.time() - beat > CALIBRATION_BEAT_TIMEOUT:
        logging.error(f"标定租约 {CALIBRATION_BEAT_TIMEOUT:.0f} 秒无心跳，"
                      f"判定标定线程已死，强制解除以恢复数据面")
        # 光清 gate 不够：标定线程可能正卡在 CORS recv 里，fd 还开着。
        # 下面数据面马上会重新 open 同一个串口，两个 fd 抢字节；先把标定侧
        # 通道关掉，让阻塞中的 recv 立刻抛错、任务自己收尾退出。
        stalled = getattr(state, 'calibration_channel', None)
        if stalled is not None:
            try:
                stalled.close()
                logging.warning("已强制关闭残留的标定串口通道")
            except Exception as e:                   # noqa: BLE001 - 尽力而为
                logging.debug(f"强制关闭标定通道失败（忽略）：{e}")
            state.calibration_channel = None
        state.calibration_hold.clear()
        state.calibration_beat = 0.0
        # 只清不置：若这里 set(restart_event)，紧接着起来的 run_once 会在
        # 入口就发现"要重启"，起来一秒又退出，变成无休止的抖动。
        state.restart_event.clear()
        return False

    interruptible_sleep(1, state.shutdown_event)
    return True


def main():
    setup_logging()
    print("2RTK Server 启动")
    print(ART_LOGO)

    logging.info(f"程序目录: {paths.BASE_DIR}")

    install_signal_handlers()
    register_all()
    _register_discovery_hooks()

    init_db()
    # 把历史遗留的明文管理员口令升级为哈希
    migrate_admin_password()

    # 启动辅助线程（保持不变）
    rtcm_processor = threading.Thread(target=process_rtcm_buffer, name='rtcm-parser', daemon=True)
    rtcm_processor.start()
    logging.info("RTCM数据处理线程已启动")

    _start_web_thread()

    host_ip = get_local_ip()
    log_startup_banner(host_ip, WEB_PORT)

    # 旁路模块（mDNS 固定地址）：Web 起来之后再挂，保证网页已经可用
    _run_startup_hooks()

    # 重构：前置配置检查，仅在配置有效时执行主流程
    while not state.shutdown_event.is_set():
        # 0. 标定租约门闸：有人独占串口时，这轮绝不起数据面（方案 §2.4）
        if _calibration_gate():
            continue

        # 1. 先检查配置是否有效
        cfg = get_config()
        if not validate_config(cfg):
            # 配置还没配好就安静等待：网页、登录、改密这些功能都照常可用，
            # 只是不往下启动任何数据模块。validate_config 内部已按 60 秒节流
            # 打出具体缺哪一项，这里不重复记日志——但必须把它推到前端：
            # 否则用户看到的是"配置保存成功、三路出口全停"，只能猜是不是程序锁死。
            problem = last_error()
            if problem and state.run_status.get('config_error') != problem:
                state.run_status['config_error'] = problem
                try:
                    push_run_status()
                except Exception as e:
                    logging.debug(f"推送配置错误失败（忽略）：{e}")
            if (cfg.get('mode') or 'none') == 'none':
                # 让状态页能明确显示"等待配置"，而不是一片空白
                state.run_status['mode'] = '等待配置'
                state.run_status['mode_key'] = 'unconfigured'
                state.run_status['data_source'] = '尚未选择数据源（串口 / 中继）'
                state.run_status['target_caster'] = '尚未选择数据出口'
                # 首次使用也必须能看到本机 IP（安卓只能靠它访问）
                try:
                    from .status import push_run_status
                    push_run_status()
                except Exception:
                    pass
            # 用可中断 sleep：收到 SIGTERM 时最多 0.2 秒就退出，而不是干等 10 秒
            interruptible_sleep(10, state.shutdown_event)
            continue  # 跳过后续逻辑，直接进入下一次循环

        # 2. 配置有效，执行主流程（run_once不变）
        if state.run_status.get('config_error'):
            state.run_status['config_error'] = ''
            try:
                push_run_status()
            except Exception:
                pass
        logging.info("配置信息有效，启动主程序...")
        run_once()

        # 3. 处理重指令（保持不变）
        if state.restart_event.is_set():
            logging.info("接收到重启指令，重新检查配置...")
            state.restart_event.clear()
            continue

        # 4. 主流程正常结束后短暂等待（保持不变）
        time.sleep(1)

    # ==================== 进程退出 ====================
    _run_shutdown_hooks()
    logging.info("2RTK Server 已退出")
    return 0


if __name__ == '__main__':
    sys.exit(main())
