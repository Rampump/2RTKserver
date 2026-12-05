# -*- coding: utf-8 -*-
"""标定独立库（calibration.db）：记录、型号能力、阶段事件。

为什么独立于 `2RTKserver.db`：
    `settings` 是"配置"，会被人为重置；标定记录是"资产"，
    重置配置不该把用户的救命坐标一起清掉。物理分开就不会误伤。

故障隔离约定（本模块的核心契约）：
    - **读**失败一律返回空值并记一次警告，绝不抛给调用方：
      标定库坏了，页面顶多少显示一条历史，不能连累配置页和主程序。
    - **写**失败抛 `StoreError`：状态机据此把"落库失败"降级成警告，
      标定结果本身（坐标已经写进模块）不受影响。

并发：每次操作新开连接（与 core/config.py 同一套路），WAL + timeout=10。
不用连接池：标定是低频操作（一次任务写 1~2 行），池子只会带来线程安全问题。

自测（不需要硬件，用临时库，不动真实 calibration.db）：
    python -m rtkserver.calibration.store
"""
import contextlib
import json
import logging
import os
import sqlite3
import time

from ..paths import BASE_DIR

# 与 2RTKserver.db 同级。放模块级而不是常量写死，是为了自测能整体改成临时文件。
CALIBRATION_DB = os.path.join(BASE_DIR, 'calibration.db')

SCHEMA_VERSION = 12

# 每 SN 保留条数 / 全库上限（方案 §12.4）
KEEP_PER_SN = 50
TOTAL_LIMIT = 5000

METHODS = ('cors', 'survey_in', 'manual', 'external_rover')
VERIFY_STATES = (0, 1, 2)          # 0=未校验 1=通过 2=通过但有警告
# NVM 三态（方案 §8.4）：这条记录到底有没有真的写进模块的持久存储。
# 事后排查"坐标用了几天自己变回去了"时，只有这个字段能给出结论。
NVM_STATES = ('', 'saved', 'reverted', 'unknown', 'not_written')

# 经纬度 ↔ ECEF 一致性容差（米，三轴最大差）。
# 5 cm 是刻意留宽的：入口给的经纬度常常只有 7~9 位小数、或来自不同大地基准
# （CGCS2000 与 WGS84 差不到 1 cm，可以忽略），换算回来几毫米的差属于正常量化。
# 超过 5 cm 就不是舍入误差了 —— 那是两组来自不同地方的数字被拼在同一行里。
GEO_CONSISTENCY_TOLERANCE = 0.05

RECORD_FIELDS = (
    'module_sn', 'module_model', 'firmware', 'method',
    'ecef_x', 'ecef_y', 'ecef_z', 'accuracy',
    'lat', 'lon', 'height',
    'samples', 'duration',
    'settle_seconds', 'rebase_events', 'bin_drift', 'trend_mm_per_h', 'need_resurvey',
    'cluster_ratio', 'solve_mode', 'mean_vs_median_mm', 'coverage', 'coord_confidence',
    'raw_rms_h', 'raw_rms_v',
    'drift_limit', 'bin_step_median', 'consensus_tol',
    'window_seconds', 'used_span_seconds', 'source_spread', 'source_spread_v',
    'apc_x', 'apc_y', 'apc_z',
    'arp_x', 'arp_y', 'arp_z',
    'gga_guard_used', 'gga_jump_dropped',
    'raw_sample_std_e', 'raw_sample_std_n', 'raw_sample_std_u',
    'kalman_std_e', 'kalman_std_n', 'kalman_std_u',
    'svin_valid', 'svin_obs_count', 'svin_mean_acc',
    'cors_mountpoint_used',
    'verified', 'verify_delta',
    'nvm_state', 'task_id',
    'created_at', 'remark',
)

_REAL_FIELDS = ('ecef_x', 'ecef_y', 'ecef_z', 'accuracy', 'lat', 'lon', 'height',
                'settle_seconds', 'bin_drift', 'trend_mm_per_h', 'cluster_ratio',
                'mean_vs_median_mm', 'coverage', 'raw_rms_h', 'raw_rms_v',
                'drift_limit', 'bin_step_median', 'consensus_tol',
                'window_seconds', 'used_span_seconds',
                'source_spread', 'source_spread_v',
                'apc_x', 'apc_y', 'apc_z',
                'arp_x', 'arp_y', 'arp_z',
                'raw_sample_std_e', 'raw_sample_std_n', 'raw_sample_std_u',
                'kalman_std_e', 'kalman_std_n', 'kalman_std_u',
                'svin_mean_acc', 'verify_delta')
_INT_FIELDS = ('samples', 'duration', 'verified', 'gga_guard_used', 'gga_jump_dropped',
               'svin_valid', 'svin_obs_count', 'rebase_events', 'need_resurvey')
_TEXT_FIELDS = ('module_sn', 'module_model', 'firmware', 'method', 'created_at', 'remark',
                'nvm_state', 'task_id', 'cors_mountpoint_used',
                'solve_mode', 'coord_confidence')


class StoreError(Exception):
    """写标定库失败。调用方必须捕获并降级为警告，不能让标定任务因此崩掉。"""


# ==================== 表结构 ====================
_DDL_V1 = (
    '''
    CREATE TABLE IF NOT EXISTS calibration_records (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        module_sn    TEXT    NOT NULL DEFAULT '',
        module_model TEXT    NOT NULL DEFAULT '',
        firmware     TEXT    NOT NULL DEFAULT '',
        method       TEXT    NOT NULL DEFAULT '',
        ecef_x       REAL,
        ecef_y       REAL,
        ecef_z       REAL,
        accuracy     REAL,
        lat          REAL,
        lon          REAL,
        height       REAL,
        samples      INTEGER NOT NULL DEFAULT 0,
        duration     INTEGER NOT NULL DEFAULT 0,
        verified     INTEGER NOT NULL DEFAULT 0,
        verify_delta REAL,
        created_at   TEXT    NOT NULL,
        remark       TEXT    NOT NULL DEFAULT ''
    )
    ''',
    'CREATE INDEX IF NOT EXISTS idx_records_sn_time ON calibration_records(module_sn, created_at DESC)',
    'CREATE INDEX IF NOT EXISTS idx_records_time ON calibration_records(created_at DESC)',
    '''
    CREATE TABLE IF NOT EXISTS module_profiles (
        model_key    TEXT PRIMARY KEY,
        display_name TEXT NOT NULL DEFAULT '',
        match_prefix TEXT NOT NULL DEFAULT '',
        caps         TEXT NOT NULL DEFAULT '{}',
        updated_at   TEXT NOT NULL
    )
    ''',
    '''
    CREATE TABLE IF NOT EXISTS calibration_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id    TEXT    NOT NULL DEFAULT '',
        record_id  INTEGER,
        stage      TEXT    NOT NULL DEFAULT '',
        level      TEXT    NOT NULL DEFAULT 'info',
        message    TEXT    NOT NULL DEFAULT '',
        created_at TEXT    NOT NULL
    )
    ''',
    'CREATE INDEX IF NOT EXISTS idx_events_task ON calibration_events(task_id, created_at)',
)

# 版本号 -> 迁移函数。只做增量，永远不改已发布的那一步。
# v2（阶段3）：写入链路要记两件事，缺了就无法事后归因 ——
#   apc_x/y/z  用户给的坐标（本产品没有天线偏移，这一组就是实际写入值）
#   nvm_state  saved / reverted / unknown（方案 §8.4 的三态）
#   task_id    与 calibration_events 互查用（事件在记录之前就产生了，只能靠它关联）
_DDL_V2 = (
    'ALTER TABLE calibration_records ADD COLUMN apc_x REAL',
    'ALTER TABLE calibration_records ADD COLUMN apc_y REAL',
    'ALTER TABLE calibration_records ADD COLUMN apc_z REAL',
    "ALTER TABLE calibration_records ADD COLUMN nvm_state TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE calibration_records ADD COLUMN task_id TEXT NOT NULL DEFAULT ''",
)

# v3（补充附录 I）：把"事后能不能复现这一组坐标"所需的信息全部落库。
#   arp_x/y/z     真正写进模块的值（ecef_* 是同一组数的另一种排布，单独存一份便于
#                 对照"当时想写什么"与"实际写进了什么"）
#   gga_guard_used   GGA 防抖有没有生效 —— 标定阶段 GGA 是**原样透传**的（VRS 靠它
#                 定位虚拟参考站），只在单条跳变 >500 m 时丢弃该条并复用上一条兜底。
#                 这个字段只说明"护栏开着"，说明不了 VRS 锁在哪
#   gga_jump_dropped 本次标定丢掉了多少条跳变 GGA。>0 说明过程中 GGA 有异常漂移，
#                 事后复盘"为什么一直不固定"时，先看这个数
#   raw_sample_std_*  **原始样本**三轴标准差，是精度评估的唯一可信口径
#   kalman_std_*  滤波输出标准差，只做参考（滤波器自报的 P 与输入噪声无关，
#                 拿它当精度会得到一个恒为毫米级的假数字）
#   svin_*        Survey-in 的 Valid / 观测数 / 模块自报 3D 精度；CORS 模式为 NULL
#   cors_mountpoint_used  用的哪个挂载点，复现现场靠它（挂载点不同，数据源精度不同）
_DDL_V3 = (
    'ALTER TABLE calibration_records ADD COLUMN arp_x REAL',
    'ALTER TABLE calibration_records ADD COLUMN arp_y REAL',
    'ALTER TABLE calibration_records ADD COLUMN arp_z REAL',
    'ALTER TABLE calibration_records ADD COLUMN gga_freeze_used INTEGER',
    'ALTER TABLE calibration_records ADD COLUMN raw_sample_std_e REAL',
    'ALTER TABLE calibration_records ADD COLUMN raw_sample_std_n REAL',
    'ALTER TABLE calibration_records ADD COLUMN raw_sample_std_u REAL',
    'ALTER TABLE calibration_records ADD COLUMN kalman_std_e REAL',
    'ALTER TABLE calibration_records ADD COLUMN kalman_std_n REAL',
    'ALTER TABLE calibration_records ADD COLUMN kalman_std_u REAL',
    'ALTER TABLE calibration_records ADD COLUMN svin_valid INTEGER',
    'ALTER TABLE calibration_records ADD COLUMN svin_obs_count INTEGER',
    'ALTER TABLE calibration_records ADD COLUMN svin_mean_acc REAL',
    "ALTER TABLE calibration_records ADD COLUMN cors_mountpoint_used TEXT NOT NULL DEFAULT ''",
)

# v4（2026-11）：GGA 冻结 → GGA 防抖。
# v3 的 `gga_freeze_used` 描述的是"上报位置被钉死在第一个定位上"，这套逻辑已经删掉了：
# 标定阶段锁死 GGA 会让 VRS 生成的虚拟参考站远离真实天线，电离层/对流层残差放大，
# 反而更固定不了。新逻辑原样透传 GGA、只过滤跳变，所以语义完全变了，不能复用旧列——
# 复用会让历史数据（冻结=1）与新数据（护栏=1）混在一起，事后无法区分。
# 旧列 `gga_freeze_used` 保留不删（历史记录还要读），新数据一律写 NULL。
_DDL_V4 = (
    'ALTER TABLE calibration_records ADD COLUMN gga_guard_used INTEGER',
    'ALTER TABLE calibration_records ADD COLUMN gga_jump_dropped INTEGER',
)

# v5（2026-11）：记住"模块自己报的串口参数"。
# 波特率不是猜出来的：厂商给了回读命令（LG290P `$PQTMCFGUART,R`、N4 `CONFIG`），
# 识别成功后回读一次，把结果按型号记住。下次连同一台设备就能把这一档排在候选表
# 最前面，不必再从 115200 开始一档档试、每错一档白等 2 秒超时。
# 只存"最近一次真实回读到的值"，不存用户手填值 —— 手填值只在当次任务里有意义，
# 记下来会在换模块/换线之后变成一条没人敢删的错误默认值。
# `uart_info` 存整段 JSON（端口号/数据位/校验/停止位/流控/原始应答），
# 排查"为什么这块板子只认 460800"时，光有一个波特率数字是不够的。
_DDL_V5 = (
    'ALTER TABLE module_profiles ADD COLUMN uart_baud INTEGER NOT NULL DEFAULT 0',
    "ALTER TABLE module_profiles ADD COLUMN uart_info TEXT NOT NULL DEFAULT ''",
)

# v6（2026-11）：按**模块序列号**建一张独立台账。
#
# 为什么已有 `module_profiles` 还要再来一张：
#   `module_profiles` 的主键是 `model_key`（型号），一行代表"这个型号的默认参数"，
#   同类模块共用一行。但现场真正需要回答的是"**这一块板子**上次是什么状态" ——
#   固件刷到哪一版了、上次插在哪个口、上次真正回读到的串口参数是什么、
#   上次标定是哪天。这些都是 SN 级事实，塞进型号表会被别的模块覆盖掉。
#
# 为什么不在 `calibration_records` 里查：
#   标定记录是"每次标定一行"的流水，只有标定成功才会有行。但一个模块可能
#   接上来只读了信息、没标定；也可能固件升级后没标定就拔了。这些状态变化
#   在当前库里完全留不下痕迹。台账按 SN 唯一，**读一次信息就更新一次**。
#
# `module_sn` 建 UNIQUE 索引：同一块板子只留一行。没有 SN 的模块（部分固件
# 不报 SN）退化成用 `uid`（驱动报的唯一 ID）或 `model_key:port` 兜底，见 `sn_key()`。
_DDL_V6 = (
    '''
    CREATE TABLE IF NOT EXISTS module_info (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        sn_key        TEXT    NOT NULL UNIQUE,
        module_sn     TEXT    NOT NULL DEFAULT '',
        module_model  TEXT    NOT NULL DEFAULT '',
        display_name  TEXT    NOT NULL DEFAULT '',
        firmware      TEXT    NOT NULL DEFAULT '',
        build_date    TEXT    NOT NULL DEFAULT '',
        hw_version    TEXT    NOT NULL DEFAULT '',
        unique_id     TEXT    NOT NULL DEFAULT '',
        role          TEXT    NOT NULL DEFAULT '',
        last_port     TEXT    NOT NULL DEFAULT '',
        last_baud     INTEGER NOT NULL DEFAULT 0,
        last_method   TEXT    NOT NULL DEFAULT '',
        first_seen_at TEXT    NOT NULL,
        last_seen_at  TEXT    NOT NULL,
        seen_count    INTEGER NOT NULL DEFAULT 0,
        remark        TEXT    NOT NULL DEFAULT ''
    )
    ''',
    'CREATE INDEX IF NOT EXISTS idx_module_info_sn ON module_info(module_sn)',
    'CREATE INDEX IF NOT EXISTS idx_module_info_seen ON module_info(last_seen_at DESC)',
)

# v7（2026-11-16）：记录"这次取值到底稳不稳"的证据。
#
# 背景（docs/cors-settle-stage-optimization.zh.md）：模块刚报质量位 4 的那一刻
# 模糊度才刚固定，坐标之后还会继续收敛、甚至整簇平移。老逻辑一到 4 就开始取平均，
# 写进模块的基准站坐标偏几厘米，而记录里的 σ 还很漂亮 —— 事后完全无法分辨。
# 现在采集前有静置观察（SETTLE）、采集期有分箱跳变防护，下面这几个数就是
# "稳没稳"的原始证据，必须进库，否则复查时只能靠回忆当时天气。
#   settle_seconds   静置观察实际耗时（0 = 未观察，例如超时降级）
#   rebase_events    采集期整簇跳变（基准换源 / 重固定）次数
#   bin_drift        箱均值 3D 极差（米）—— 双峰/多团最直接的证据
#   trend_mm_per_h   箱均值线性趋势（mm/h）—— 单调慢漂用 σ 看不出来
#   need_resurvey    1 = 建议复测（漂移超门限或跳变过多）
_DDL_V7 = (
    'ALTER TABLE calibration_records ADD COLUMN settle_seconds REAL',
    'ALTER TABLE calibration_records ADD COLUMN rebase_events INTEGER',
    'ALTER TABLE calibration_records ADD COLUMN bin_drift REAL',
    'ALTER TABLE calibration_records ADD COLUMN trend_mm_per_h REAL',
    'ALTER TABLE calibration_records ADD COLUMN need_resurvey INTEGER',
)

# v8：主簇占比。v7 记的是"稳不稳"的原始证据，但事后求解改成"按主簇取中位数"
# 之后，最该记的其实是"这段数据里到底有没有主簇"——占比低就说明坐标是勉强取的。
_DDL_V8 = (
    'ALTER TABLE calibration_records ADD COLUMN cluster_ratio REAL',
)

# v9：把"这条坐标是怎么来的、能不能信"落库。
# v8 只记了 `cluster_ratio`，于是事后翻记录分不清"主簇取值"和"勉强退化取值"——
# 而这两者对基准站是完全不同的结论（§14 P2）。同时补 ENU 口径的水平/垂直 RMS：
# 老的 raw_sample_std_e/n/u 存的是 ECEF 的 X/Y/Z，拿它比"垂直 2~5 cm"必然看错。
_DDL_V9 = (
    'ALTER TABLE calibration_records ADD COLUMN solve_mode TEXT',
    'ALTER TABLE calibration_records ADD COLUMN mean_vs_median_mm REAL',
    'ALTER TABLE calibration_records ADD COLUMN coverage REAL',
    'ALTER TABLE calibration_records ADD COLUMN coord_confidence TEXT',
    'ALTER TABLE calibration_records ADD COLUMN raw_rms_h REAL',
    'ALTER TABLE calibration_records ADD COLUMN raw_rms_v REAL',
)

# v10（§17 ⑥/⑧）：把"判定依据"也落库。
# 之前只存结论（need_resurvey=1），不存基线（drift_limit / step_median），
# 事后翻记录分不清是"漂移超基线"、"覆盖率不足"还是"没主簇"—— 三种情况的
# 处理办法完全不同（换挂载点 / 换时间 / 换位置），归因不了就只能整条丢弃。
# `source_spread*` 是全段离散度：与 raw_rms_* 同口径、不同 population。
_DDL_V10 = (
    'ALTER TABLE calibration_records ADD COLUMN drift_limit REAL',
    'ALTER TABLE calibration_records ADD COLUMN bin_step_median REAL',
    'ALTER TABLE calibration_records ADD COLUMN consensus_tol REAL',
    'ALTER TABLE calibration_records ADD COLUMN window_seconds REAL',
    'ALTER TABLE calibration_records ADD COLUMN used_span_seconds REAL',
    'ALTER TABLE calibration_records ADD COLUMN source_spread REAL',
    'ALTER TABLE calibration_records ADD COLUMN source_spread_v REAL',
)

# v11：保留“切到基准站前的流动站输出档案”。
# 这不属于最近一次备份：backup.json 会被下一次标定覆盖，而用户以后切回
# 流动站时仍需要原来那套 NMEA / 定位间隔。存在 SN 级 module_info 上，
# 与“这一块板子”的身份绑定。
_DDL_V11 = (
    "ALTER TABLE module_info ADD COLUMN rover_output TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE module_info ADD COLUMN rover_output_at TEXT NOT NULL DEFAULT ''",
)

# v12：保存“标定链路确认过的数据面串口速率”。它是标定事实，不依赖
# settings 是否同步成功；数据面按同一端口探测失败时可优先重试这一档。
_DDL_V12 = (
    'ALTER TABLE module_info ADD COLUMN confirmed_baud INTEGER NOT NULL DEFAULT 0',
    "ALTER TABLE module_info ADD COLUMN confirmed_baud_at TEXT NOT NULL DEFAULT ''",
    'ALTER TABLE module_info ADD COLUMN confirmed_baud_persisted INTEGER NOT NULL DEFAULT 0',
)

_MIGRATIONS = {
    1: _DDL_V1,
    2: _DDL_V2,
    3: _DDL_V3,
    4: _DDL_V4,
    5: _DDL_V5,
    6: _DDL_V6,
    7: _DDL_V7,
    8: _DDL_V8,
    9: _DDL_V9,
    10: _DDL_V10,
    11: _DDL_V11,
    12: _DDL_V12,
}

# 初始型号表。**能力矩阵的权威来源是驱动（drivers/*.py 的 CAPS）**，
# 这里的行只是"页面没连硬件时也能列出型号"的种子，启动后由
# `save_profile()` 用驱动里的值覆盖，避免两处真相打架。
_SEED_PROFILES = (
    {
        'model_key': 'lg290p',
        'display_name': 'Quectel LG290P',
        'match_prefix': 'LG290P',
        # ant_delta=False：LG290P 不支持 PQTMCFGANTDELTA（只有 LG291P(00) 支持）
        'caps': {'set_mode': True, 'svin': True, 'ant_info': True,
                 'ant_delta': False, 'rtcm_out': True},
    },
    {
        'model_key': 'lc29hbs',
        'display_name': 'Quectel LC29HBS',
        'match_prefix': 'LC29H',
        'caps': {'set_mode': True, 'svin': True, 'ant_info': True,
                 'ant_delta': True, 'rtcm_out': True},
    },
    {
        'model_key': 'unknown',
        'display_name': '未知模块（只观测，不写配置）',
        'match_prefix': '',
        'caps': {'set_mode': False, 'svin': False, 'ant_info': False,
                 'ant_delta': False, 'rtcm_out': False},
    },
)


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


@contextlib.contextmanager
def _connect():
    """开一个连接。WAL 与 synchronous 只在 init_db 里设一次（它们写进库文件本身）。"""
    conn = sqlite3.connect(CALIBRATION_DB, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _table_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def init_db():
    """建库/建表/增量迁移 + 补种子数据。可重复调用，幂等。

    阶段1会把它挂到标定启动钩子里（Web 起来之后、主循环之前）。
    现在也可以在任意入口先调一次，代价是一次 open + 几次 PRAGMA。
    """
    with _connect() as conn:
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
        except sqlite3.Error as e:
            # 只读介质/权限问题：不影响已存在的库继续用
            logging.warning(f'标定库设置 WAL 失败（忽略）：{e}')

        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version < SCHEMA_VERSION:
            # 老库（version=0 但表已存在）也走这里：DDL 全是 IF NOT EXISTS，幂等
            _migrate(conn, version)
            version = SCHEMA_VERSION
        elif version > SCHEMA_VERSION:
            # 用户先跑了新版本又回退：不重建、不删列，只提示。
            # 重建等于把资产删了，这比"少一列"危险得多。
            logging.warning(
                f'标定库表结构版本 v{version} 高于本程序支持的 v{SCHEMA_VERSION}，'
                f'按兼容模式读写（可能出现未知字段）')

        _seed_profiles(conn)
        conn.commit()
    logging.debug(f'标定库就绪：{CALIBRATION_DB}（schema v{SCHEMA_VERSION}）')


def _exec_ddl(conn, statement):
    """执行一条迁移 DDL；"列/表已经存在"按"这一步已完成"处理，不报错。

    为什么必须容忍重复：SQLite 里 DDL **不受 Python 的隐式事务保护**
    （`sqlite3` 只在 INSERT/UPDATE/DELETE/REPLACE 前才开事务，`ALTER TABLE`
    是立即提交的）。所以迁移跑到一半掉电/被 kill，会留下
    "列已经加上、`PRAGMA user_version` 还停在旧值"的半成品库。
    下次启动重跑同一步，第一条已存在的 ALTER 就撞 `duplicate column name`，
    `init_db()` 抛异常 —— 这台设备的标定库从此**永久打不开**：
    数据都还在，但页面上的标定、历史、备份全部失效，且没有任何界面能修。

    做成幂等之后，半成品库下次启动会把剩下的列补完，版本号照常推进。
    """
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as e:
        text = str(e).lower()
        if 'duplicate column name' in text or 'already exists' in text:
            logging.warning(f'标定库迁移跳过已完成的语句（{e}）：{statement[:70]}')
            return
        raise


def _migrate(conn, from_version):
    for target in range(from_version + 1, SCHEMA_VERSION + 1):
        step = _MIGRATIONS.get(target)
        if step is None:
            raise StoreError(f'缺少 v{target} 的迁移步骤')
        # 迁移步骤默认是一串 DDL；将来若有需要搬数据的步骤，写成 callable 即可。
        if callable(step):
            step(conn)
        else:
            for statement in step:
                _exec_ddl(conn, statement)
        # PRAGMA 不支持参数绑定，target 来自本模块常量，不是外部输入
        conn.execute(f'PRAGMA user_version = {int(target)}')
        conn.commit()
        logging.info(f'标定库表结构已升级到 v{target}')


def _seed_profiles(conn):
    if not _table_exists(conn, 'module_profiles'):
        return
    now = _now()
    for item in _SEED_PROFILES:
        conn.execute(
            "INSERT INTO module_profiles (model_key, display_name, match_prefix, caps, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(model_key) DO NOTHING",
            (item['model_key'], item['display_name'], item['match_prefix'],
             json.dumps(item['caps'], ensure_ascii=False), now))


# ==================== 记录：写 ====================
def _coerce(value, kind):
    if value is None or value == '':
        return None if kind == 'real' else (0 if kind == 'int' else '')
    try:
        if kind == 'real':
            return float(value)
        if kind == 'int':
            return int(float(value))
    except (TypeError, ValueError):
        return None if kind == 'real' else 0
    return str(value)


def _normalize_record(record):
    """把调用方给的 dict 收敛成一条完整行：补默认值、反算经纬度、校验枚举。

    经纬度缺失但 ECEF 齐全时**自动反算**：写进模块的是 ECEF，
    而页面和 NTRIP 源列表要的是经纬度，两处各算一遍迟早不一致。
    """
    row = {}
    for field in RECORD_FIELDS:
        if field in _REAL_FIELDS:
            row[field] = _coerce(record.get(field), 'real')
        elif field in _INT_FIELDS:
            row[field] = _coerce(record.get(field), 'int')
        else:
            row[field] = _coerce(record.get(field), 'text')

    if row['samples'] is None:
        row['samples'] = 0
    if row['duration'] is None:
        row['duration'] = 0
    if row['verified'] is None:
        row['verified'] = 0
    if row['verified'] not in VERIFY_STATES:
        row['verified'] = 0
    if row['gga_guard_used'] is None:
        row['gga_guard_used'] = 0
    if row['gga_jump_dropped'] is None:
        row['gga_jump_dropped'] = 0
    # Survey-in 专属字段：CORS / manual 模式下没有这个概念，必须留 NULL 而不是 0。
    # `_coerce` 对整型缺省补 0，那是为 samples/duration 这类"确实是 0"的字段设计的；
    # 这里若补 0，事后看库会误以为"跑过 Survey-in，观测 0 次"。
    for field in ('svin_valid', 'svin_obs_count'):
        if record.get(field) in (None, ''):
            row[field] = None
    # `ecef_*` 从 v1 起就表示"实际写进模块的 ARP"。老调用方只填 ecef_*，
    # 这里补一份 arp_*：同一组数两个列名并存是冗余的，但语义完全不同——
    # 一个说"播发的是这个"，一个说"写进模块的是这个"，事后对不上时能立刻看出
    # 是"没写进去"还是"写错了"。
    if (row['arp_x'] is None and row['arp_y'] is None and row['arp_z'] is None
            and None not in (row['ecef_x'], row['ecef_y'], row['ecef_z'])):
        row['arp_x'], row['arp_y'], row['arp_z'] = (
            row['ecef_x'], row['ecef_y'], row['ecef_z'])
    if row['nvm_state'] and row['nvm_state'] not in NVM_STATES:
        # 不认识就留空而不是硬塞一个值：这个字段是事后归因的唯一依据，
        # 记成 '' 表示"当时没判定"，硬塞 'unknown' 会与真正的回写失败混淆。
        logging.warning(f'标定记录的 nvm_state 非约定值，按未判定处理：{row["nvm_state"]}')
        row['nvm_state'] = ''
    if row['method'] and row['method'] not in METHODS:
        logging.warning(f'标定记录里的 method 非约定值，按原样保存：{row["method"]}')
    if not row['created_at']:
        row['created_at'] = _now()

    if (row['lat'] is None or row['lon'] is None) \
            and None not in (row['ecef_x'], row['ecef_y'], row['ecef_z']):
        from .geo import ecef_to_geodetic
        try:
            lat, lon, height = ecef_to_geodetic(row['ecef_x'], row['ecef_y'], row['ecef_z'])
            row['lat'], row['lon'] = lat, lon
            if row['height'] is None:
                row['height'] = height
        except Exception as e:                   # 反算失败不该拦住落库
            logging.warning(f'标定记录反算经纬度失败（保留空值）：{e}')

    # 反向：模块/用户只给了经纬高（NMEA、厂家上位机界面、手抄的 CORS 成果表），
    # 库里必须同时有 ECEF —— 写进模块、播进 1005 的永远是 ECEF，
    # 只存经纬度的话"复用这条坐标"时还得现场再算一次，而每次算的人不同就会漂。
    #
    # 但**高程未知时不算**：`h=0` 不是"没给"，而是"天线在椭球面上海平面"，
    # 内陆站常常因此差几十米，而这条记录接着会被当成"可复用的权威坐标"写进模块。
    # 宁可留空，让使用者看见"这条记录没有 ECEF"，也不要造一个看起来完整的错值。
    elif (row['lat'] is not None and row['lon'] is not None) \
            and None in (row['ecef_x'], row['ecef_y'], row['ecef_z']):
        if row['height'] is None:
            logging.warning(
                '标定记录只有经纬度、没有高程，未反算 ECEF（h=0 会让整站低几十米）：'
                f'{row["lat"]:.9f},{row["lon"]:.9f}')
        else:
            from .geo import geodetic_to_ecef
            try:
                x, y, z = geodetic_to_ecef(row['lat'], row['lon'], row['height'])
                # 与写入链路同样的量化：0.1 mm。先截断再记，避免库里出现
                # "经纬度反算回来差 0.03 mm"这种永远对不齐的尾数。
                row['ecef_x'], row['ecef_y'], row['ecef_z'] = (
                    round(x, 4), round(y, 4), round(z, 4))
                if None in (row['arp_x'], row['arp_y'], row['arp_z']):
                    row['arp_x'], row['arp_y'], row['arp_z'] = (
                        row['ecef_x'], row['ecef_y'], row['ecef_z'])
            except Exception as e:               # noqa: BLE001
                logging.warning(f'标定记录由经纬度换算 ECEF 失败（保留空值）：{e}')

    # 两组都给齐时核对一致性：ECEF 是**权威值**（真正写进模块、播发出去的那组），
    # 经纬度是从它反算的展示值。两者对不上说明调用方把不同来源的数混在一行里了，
    # 这时以 ECEF 为准重算经纬度并告警 —— 否则页面显示的位置与实际播发的位置不一致，
    # 而这种偏差在 1005 校验里查不出来（它只核对"写入 == 播发"）。
    if None not in (row['ecef_x'], row['ecef_y'], row['ecef_z'],
                    row['lat'], row['lon']):
        from .geo import ecef_to_geodetic, geodetic_to_ecef, max_axis_delta
        try:
            # 高程缺失时先由 ECEF 反算出来再比。直接用 h=0 去比会得出"差了上百米"
            # 的假结论 —— 一组本来完全一致的数据（经纬度 + 对应 ECEF，但没填高程）
            # 会被判成冲突，然后打一条吓人的告警并把经纬度"修正"成它自己。
            if row['height'] is None:
                _, _, h_from_ecef = ecef_to_geodetic(
                    row['ecef_x'], row['ecef_y'], row['ecef_z'])
                row['height'] = h_from_ecef
            back = geodetic_to_ecef(row['lat'], row['lon'], row['height'])
            delta = max_axis_delta(row['ecef_x'], row['ecef_y'], row['ecef_z'], *back)
            if delta is not None and delta > GEO_CONSISTENCY_TOLERANCE:
                lat, lon, height = ecef_to_geodetic(
                    row['ecef_x'], row['ecef_y'], row['ecef_z'])
                logging.warning(
                    f'标定记录的经纬度与 ECEF 不一致（最大轴差 {delta:.3f} m），'
                    f'已按 ECEF 重算经纬度：{row["lat"]:.9f},{row["lon"]:.9f} → '
                    f'{lat:.9f},{lon:.9f}')
                row['lat'], row['lon'] = lat, lon
                if row['height'] is None:
                    row['height'] = height
        except Exception as e:                   # noqa: BLE001
            logging.warning(f'标定记录坐标一致性核对失败（保留原值）：{e}')

    return row


def insert_record(record):
    """插入一条标定记录，返回主键。失败抛 StoreError。

    表被删/库被换成 0 字节时先自愈建表再重试一次（与 core/config.py 同策略）。
    """
    if not isinstance(record, dict):
        raise StoreError('标定记录必须是 dict')
    row = _normalize_record(record)
    try:
        return _insert_once(row)
    except sqlite3.OperationalError as e:
        logging.warning(f'写标定库失败（{e}），重建表结构后重试一次')
        try:
            init_db()
            return _insert_once(row)
        except sqlite3.Error as retry_error:
            raise StoreError(f'写入标定记录失败：{retry_error}') from retry_error
    except sqlite3.Error as e:
        raise StoreError(f'写入标定记录失败：{e}') from e


_INSERT_SQL = (
    "INSERT INTO calibration_records ({columns}) VALUES ({marks})".format(
        columns=', '.join(RECORD_FIELDS),
        marks=', '.join('?' for _ in RECORD_FIELDS))
)


def _insert_once(row):
    with _connect() as conn:
        cursor = conn.execute(_INSERT_SQL, tuple(row[f] for f in RECORD_FIELDS))
        new_id = cursor.lastrowid
        try:
            _prune_records(conn)
        except sqlite3.Error as e:
            # 清理失败绝不能让"记录已经写进去了"变成一次失败
            logging.warning(f'标定记录清理失败（忽略）：{e}')
        conn.commit()
        return new_id


def update_record(record_id, **fields):
    """按主键更新若干字段，返回是否真的改到了行。

    只允许改 RECORD_FIELDS 里的列（id / created_at 除外）：
    直接拼字段名会有注入风险，这里用白名单过滤后再拼。
    """
    payload = {k: v for k, v in fields.items() if k in RECORD_FIELDS and k != 'created_at'}
    if not payload:
        return False

    assignments = []
    values = []
    for key, value in payload.items():
        if key in _REAL_FIELDS:
            value = _coerce(value, 'real')
        elif key in _INT_FIELDS:
            value = _coerce(value, 'int')
        else:
            value = _coerce(value, 'text')
        assignments.append(f'{key} = ?')
        values.append(value)

    values.append(int(record_id))
    sql = f"UPDATE calibration_records SET {', '.join(assignments)} WHERE id = ?"
    try:
        with _connect() as conn:
            cursor = conn.execute(sql, tuple(values))
            conn.commit()
            return cursor.rowcount > 0
    except sqlite3.Error as e:
        raise StoreError(f'更新标定记录失败：{e}') from e


# ==================== 记录：读 ====================
def _row_to_dict(row):
    return {key: row[key] for key in row.keys()} if row is not None else None


def get_record(record_id):
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT * FROM calibration_records WHERE id = ?', (int(record_id),)).fetchone()
            return _row_to_dict(row)
    except sqlite3.Error as e:
        logging.warning(f'读取标定记录失败（已忽略）：{e}')
        return None


def get_latest_by_sn(module_sn):
    """按 SN 取最近一条记录。

    未知模块的 SN 是空串，这里**直接返回 None**：空 SN 匹配到的"最近一条"
    可能来自另一块没识别出来的模块，拿它当"这块模块的历史坐标"会写错坐标。
    """
    if not module_sn:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT * FROM calibration_records WHERE module_sn = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1", (str(module_sn),)).fetchone()
            return _row_to_dict(row)
    except sqlite3.Error as e:
        logging.warning(f'按 SN 读取标定记录失败（已忽略）：{e}')
        return None


def get_latest_with_coord():
    """取最近一条**带完整 ECEF** 的记录，供「复用历史坐标」用。

    为什么不能直接拿「最近一条」：记录可以只有经纬度而没高程（这种行按现在的
    约定不再反算 ECEF，见 `_normalize_record`），也可能来自一次失败/中断的运行。
    这类行拿来复用等于让用户点完「复用坐标」却收到"请填写 ECEF"——
    明明库里就有别的可用记录。这里只挑真的能用的那条。

    与 `get_latest_by_sn` 的区别：这里**不按模块 SN 过滤**。坐标描述的是天线
    相位中心这个物理点，跟谁测出来、谁去播发无关；页面会把型号/SN/时间一并
    显示，由人核对"是不是同一根天线"。
    """
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT * FROM calibration_records '
                'WHERE ecef_x IS NOT NULL AND ecef_y IS NOT NULL AND ecef_z IS NOT NULL '
                'ORDER BY created_at DESC, id DESC LIMIT 1').fetchone()
            return _row_to_dict(row)
    except sqlite3.Error as e:
        logging.warning(f'读取可复用标定记录失败（已忽略）：{e}')
        return None


def list_records(limit=50, offset=0, module_sn=None, method=None):
    """按时间倒序列表（页面历史表格直接用）。读失败返回空列表。"""
    sql = 'SELECT * FROM calibration_records'
    where = []
    params = []
    if module_sn is not None:
        where.append('module_sn = ?')
        params.append(str(module_sn))
    if method:
        where.append('method = ?')
        params.append(str(method))
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?'
    params.extend([max(1, int(limit)), max(0, int(offset))])

    try:
        with _connect() as conn:
            return [_row_to_dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    except sqlite3.Error as e:
        logging.warning(f'列出标定记录失败（已忽略）：{e}')
        return []


def count_records(module_sn=None):
    sql = 'SELECT COUNT(*) FROM calibration_records'
    params = ()
    if module_sn is not None:
        sql += ' WHERE module_sn = ?'
        params = (str(module_sn),)
    try:
        with _connect() as conn:
            return int(conn.execute(sql, params).fetchone()[0])
    except sqlite3.Error as e:
        logging.warning(f'统计标定记录失败（已忽略）：{e}')
        return 0


# ==================== 保留策略（方案 §12.4） ====================
def _prune_records(conn):
    """每个 SN 保留最近 KEEP_PER_SN 条，全库不超过 TOTAL_LIMIT 条。

    红线：任何 SN 的**最后一条成功记录**永不删除——那是用户的救命坐标。
    只在内存里算一遍 id 集合再删，不用 SQL 窗口函数（老 SQLite 不支持）。
    """
    rows = conn.execute(
        'SELECT id, module_sn, verified FROM calibration_records '
        'ORDER BY created_at DESC, id DESC').fetchall()
    if not rows:
        return 0

    keep = []
    keep_set = set()
    per_sn = {}
    success_seen = set()

    for row in rows:
        sn = row['module_sn'] or ''
        used = per_sn.get(sn, 0)
        if used < KEEP_PER_SN:
            keep.append(row['id'])
            keep_set.add(row['id'])
            per_sn[sn] = used + 1
        if row['verified'] == 1 and sn not in success_seen:
            success_seen.add(sn)
            if row['id'] not in keep_set:
                keep.append(row['id'])
                keep_set.add(row['id'])

    # 总量上限：keep 已近似按时间倒序，超出的从尾部（最旧）砍，成功记录不砍
    if len(keep) > TOTAL_LIMIT:
        latest_success = set()
        for sn in success_seen:
            for row in rows:
                if (row['module_sn'] or '') == sn and row['verified'] == 1:
                    latest_success.add(row['id'])
                    break
        keep = [rid for index, rid in enumerate(keep)
                if index < TOTAL_LIMIT or rid in latest_success]
        keep_set = set(keep)

    doomed = [rid for rid in (row['id'] for row in rows) if rid not in keep_set]
    if not doomed:
        return 0
    # SQLite 单语句变量上限默认 999，分批删
    for start in range(0, len(doomed), 500):
        batch = doomed[start:start + 500]
        conn.execute(
            f'DELETE FROM calibration_records WHERE id IN ({",".join("?" * len(batch))})',
            tuple(batch))
    logging.info(f'标定库清理：删除 {len(doomed)} 条超期记录')
    return len(doomed)


def prune_records():
    """手动触发一次清理（Web 端"清理历史"按钮用）。"""
    try:
        with _connect() as conn:
            deleted = _prune_records(conn)
            conn.commit()
            return deleted
    except sqlite3.Error as e:
        logging.warning(f'清理标定记录失败（已忽略）：{e}')
        return 0


# ==================== 型号能力表 ====================
def _parse_uart(item):
    """把 uart_info 的 JSON 解出来挂到 `item['uart']`；坏数据当作没有。"""
    if item is None:
        return None
    try:
        item['uart'] = json.loads(item.get('uart_info') or '{}')
    except (TypeError, ValueError):
        item['uart'] = {}
    return item


def list_profiles():
    """返回型号列表，caps 已解成 dict。"""
    try:
        with _connect() as conn:
            rows = conn.execute(
                'SELECT * FROM module_profiles ORDER BY model_key').fetchall()
    except sqlite3.Error as e:
        logging.warning(f'读取型号表失败（已忽略）：{e}')
        return []

    result = []
    for row in rows:
        item = _row_to_dict(row)
        try:
            item['caps'] = json.loads(item.get('caps') or '{}')
        except (TypeError, ValueError):
            logging.warning(f'型号 {item.get("model_key")} 的 caps 不是合法 JSON，按空能力处理')
            item['caps'] = {}
        result.append(_parse_uart(item))
    return result


def get_profile(model_key):
    if not model_key:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT * FROM module_profiles WHERE model_key = ?', (str(model_key),)).fetchone()
    except sqlite3.Error as e:
        logging.warning(f'读取型号 {model_key} 失败（已忽略）：{e}')
        return None
    item = _row_to_dict(row)
    if item is None:
        return None
    try:
        item['caps'] = json.loads(item.get('caps') or '{}')
    except (TypeError, ValueError):
        item['caps'] = {}
    return _parse_uart(item)


def save_profile(model_key, display_name='', match_prefix='', caps=None, uart=None):
    """新增/覆盖一个型号（阶段1由驱动在启动时同步自己的 CAPS，保证单一真相）。

    `uart`：传入 `read_uart()` 的回读结果就顺带记住这一档波特率；
    不传（None）时**保留库里已有的值**，不能被"这次没读到"清空 ——
    同步 CAPS 的启动钩子不带串口信息，一清就等于每次开机都把记忆抹掉。
    """
    if not model_key:
        raise StoreError('model_key 不能为空')
    caps_json = json.dumps(caps or {}, ensure_ascii=False)
    uart_baud = 0
    uart_json = ''
    if uart:
        try:
            uart_baud = int(uart.get('baud') or 0)
        except (TypeError, ValueError):
            uart_baud = 0
        if uart_baud > 0:
            uart_json = json.dumps(uart, ensure_ascii=False, default=str)
        else:
            # 回读成功但波特率解析不出来：不动旧值，别用 0 覆盖掉一条好记录
            uart_baud = 0
            uart_json = ''
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO module_profiles (model_key, display_name, match_prefix, caps, "
                "uart_baud, uart_info, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(model_key) DO UPDATE SET "
                "display_name=excluded.display_name, match_prefix=excluded.match_prefix, "
                "caps=excluded.caps, "
                # 只有这次真的读到了才覆盖串口信息
                "uart_baud=CASE WHEN excluded.uart_baud > 0 THEN excluded.uart_baud "
                "ELSE module_profiles.uart_baud END, "
                "uart_info=CASE WHEN excluded.uart_baud > 0 THEN excluded.uart_info "
                "ELSE module_profiles.uart_info END, "
                "updated_at=excluded.updated_at",
                (str(model_key), str(display_name), str(match_prefix), caps_json,
                 uart_baud, uart_json, _now()))
            conn.commit()
    except sqlite3.Error as e:
        raise StoreError(f'保存型号 {model_key} 失败：{e}') from e


def remembered_baud(model_key=None):
    """上次回读到的波特率；`model_key` 为空时取"最近更新过的那条"。

    只用于给候选表排序，**不改变用户的显式输入**：用户填了 460800 就还按 460800。
    """
    try:
        with _connect() as conn:
            if model_key:
                row = conn.execute(
                    'SELECT uart_baud FROM module_profiles WHERE model_key = ? AND uart_baud > 0',
                    (str(model_key),)).fetchone()
            else:
                row = conn.execute(
                    'SELECT uart_baud FROM module_profiles WHERE uart_baud > 0 '
                    'ORDER BY updated_at DESC LIMIT 1').fetchone()
    except sqlite3.Error as e:
        logging.warning(f'读取波特率记忆失败（已忽略）：{e}')
        return 0
    if not row:
        return 0
    try:
        return int(row['uart_baud'] or 0)
    except (TypeError, ValueError):
        return 0


# ==================== 模块台账（按 SN，schema v6） ====================
#
# 与 `module_profiles` 的分工（别混用）：
#   module_profiles  一行 = **一个型号**。存"这个型号的命令集能力 / 默认波特率记忆"。
#   module_info      一行 = **一块板子**。存"这块板子现在是什么状态"。
#
# 写入时机只有一处：`service` 识别出型号、读到 `info()` 之后立刻 `touch_module()`。
# 不做成"标定成功才写" —— 那样没标定过的模块在台账里永远不存在，
# 而"这块板子上次插在哪个口"恰恰是标定之前就要回答的问题。

def sn_key(module_sn='', unique_id='', model_key='', port=''):
    """算台账主键。优先 SN，其次唯一 ID，最后退回"型号:端口"。

    为什么要这条降级链：部分固件（例如 LC29HBS 的早期版本）`$PQTMVERNO` 里
    SN 字段是空的；再退一步连唯一 ID 都没有时，只能用"型号+端口"凑一个 ——
    这个键不稳（换口就是新行），但**比不记好**，至少能看出"这个口上用过什么"。
    最坏情况是同一块板子产生多行，事后可以靠 `module_sn` 索引人工归并。
    """
    sn = str(module_sn or '').strip()
    if sn:
        return f'sn:{sn}'
    uid = str(unique_id or '').strip()
    if uid:
        return f'uid:{uid}'
    model = str(model_key or '').strip().lower()
    pname = str(port or '').strip().upper()
    if model or pname:
        return f'loc:{model}:{pname}'
    return ''


def touch_module(model_key='', display_name='', info=None, port='', baud=0,
                 method='', role=''):
    """记一次"看见这块模块"。已存在就更新状态，不存在就插入。

    `info` 是驱动 `info()` 的返回字典，键名各驱动不完全一致，所以这里逐项容错取值，
    取不到就保留库里旧值 —— **不能用空串覆盖掉上次读到的好数据**：
    有些固件第二次回读 `$PQTMVERNO` 少了 SN 字段，一路覆盖下去台账就空了。

    失败不抛异常：台账是状态快照，不能因为它写不进去就中断正在跑的标定。
    """
    info = info or {}
    sn = str(info.get('sn') or info.get('serial') or info.get('module_sn') or '').strip()
    uid = str(info.get('unique_id') or info.get('uid') or '').strip()
    key = sn_key(sn, uid, model_key, port)
    if not key:
        logging.debug('模块没有任何可作主键的标识，跳过台账记录')
        return None

    model = str(info.get('model') or info.get('model_name') or model_key or '').strip()
    firmware = str(info.get('firmware') or info.get('version') or
                   info.get('ver_str') or '').strip()
    build_date = str(info.get('build_date') or info.get('build') or '').strip()
    hw_version = str(info.get('hw_version') or info.get('hw') or '').strip()
    now = _now()
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT id, module_sn, module_model, display_name, firmware, build_date, '
                'hw_version, unique_id, role, last_port, last_baud, last_method, seen_count '
                'FROM module_info WHERE sn_key = ?', (key,)).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO module_info (sn_key, module_sn, module_model, display_name, '
                    'firmware, build_date, hw_version, unique_id, role, last_port, last_baud, '
                    'last_method, first_seen_at, last_seen_at, seen_count) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)',
                    (key, sn, model, str(display_name or ''), firmware, build_date,
                     hw_version, uid, str(role or ''), str(port or ''), int(baud or 0),
                     str(method or ''), now, now))
            else:
                # 逐字段"有值才覆盖"：老值保留，空值不参与
                def pick(new, old):
                    return new if str(new or '').strip() else (old or '')

                conn.execute(
                    'UPDATE module_info SET module_sn=?, module_model=?, display_name=?, '
                    'firmware=?, build_date=?, hw_version=?, unique_id=?, role=?, '
                    'last_port=?, last_baud=?, last_method=?, last_seen_at=?, seen_count=? '
                    'WHERE sn_key = ?',
                    (pick(sn, row['module_sn']),
                     pick(model, row['module_model']),
                     pick(display_name, row['display_name']),
                     pick(firmware, row['firmware']),
                     pick(build_date, row['build_date']),
                     pick(hw_version, row['hw_version']),
                     pick(uid, row['unique_id']),
                     pick(role, row['role']),
                     pick(port, row['last_port']),
                     int(baud) if baud else int(row['last_baud'] or 0),
                     pick(method, row['last_method']),
                     now, int(row['seen_count'] or 0) + 1, key))
            conn.commit()
    except sqlite3.Error as e:
        logging.warning(f'模块台账写入失败（已忽略）：{e}')
        return None
    return key


def get_module_info(sn='', unique_id='', model_key='', port=''):
    """按标识读一条台账。参数为空时返回 None（不做"读全部"的退化）。"""
    key = sn_key(sn, unique_id, model_key, port)
    if not key:
        return None
    try:
        with _connect() as conn:
            row = conn.execute('SELECT * FROM module_info WHERE sn_key = ?', (key,)).fetchone()
    except sqlite3.Error as e:
        logging.warning(f'读取模块台账失败（已忽略）：{e}')
        return None
    item = _row_to_dict(row)
    item['rover_output'] = _decode_rover_output(item.get('rover_output'))
    return item


def _decode_rover_output(raw):
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def save_rover_output_profile(profile):
    """保存一块板子在切到 base 前的 rover 输出配置。"""
    if not isinstance(profile, dict):
        return False
    module = profile.get('module') or {}
    port = module.get('port') or module.get('last_port') or ''
    key = sn_key(
        module.get('sn') or module.get('serial') or '',
        module.get('unique_id') or module.get('uid') or '',
        module.get('model_key') or module.get('model') or '', port)
    if not key:
        return False
    payload = dict(profile)
    payload['captured_at'] = payload.get('captured_at') or _now()
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT 1 FROM module_info WHERE sn_key = ?', (key,)).fetchone()
        if row is None:
            # 正常标定流程早已 touch_module；这里只兜底"档案先于台账"。
            key = touch_module(
                model_key=module.get('model_key') or '',
                display_name=module.get('display_name') or '',
                info=module, port=port, role='rover')
            if not key:
                return False
        with _connect() as conn:
            conn.execute(
                "UPDATE module_info SET rover_output = ?, rover_output_at = ? WHERE sn_key = ?",
                (json.dumps(payload, ensure_ascii=False), payload['captured_at'], key))
            conn.commit()
    except sqlite3.Error as e:
        logging.warning(f'流动站输出档案保存失败（已忽略）：{e}')
        return False
    return True


def get_rover_output_profile(sn='', unique_id='', model_key='', port=''):
    item = get_module_info(sn=sn, unique_id=unique_id, model_key=model_key, port=port)
    if not item:
        return None
    output = item.get('rover_output')
    if not output:
        return None
    output = dict(output)
    output['module_sn'] = item.get('module_sn') or ''
    output['model_key'] = item.get('module_model') or model_key or ''
    output['saved_at'] = item.get('rover_output_at') or output.get('captured_at') or ''
    return output


def get_rover_output_by_port(port=''):
    """按最近使用端口查找流动站输出档案（仅用于页面发现入口）。"""
    port = str(port or '').strip()
    if not port:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT * FROM module_info WHERE last_port = ? "
                "AND rover_output <> '' ORDER BY last_seen_at DESC LIMIT 1",
                (port,)).fetchone()
    except sqlite3.Error as e:
        logging.warning(f'按端口读取流动站输出档案失败（已忽略）：{e}')
        return None
    if row is None:
        return None
    item = _row_to_dict(row)
    output = _decode_rover_output(item.get('rover_output'))
    if not output:
        return None
    output = dict(output)
    output['module_sn'] = item.get('module_sn') or ''
    output['model_key'] = item.get('module_model') or ''
    output['saved_at'] = item.get('rover_output_at') or output.get('captured_at') or ''
    return output


def save_confirmed_baud(port='', baud=0, persisted=False, module=None):
    """记录标定链路实际确认的串口速率，作为数据面的同端口第二候选。"""
    port = str(port or '').strip()
    try:
        baud = int(baud or 0)
    except (TypeError, ValueError):
        return False
    if not port or baud <= 0:
        return False
    module = dict(module or {})
    key = sn_key(
        module.get('sn') or module.get('serial') or '',
        module.get('unique_id') or module.get('uid') or '',
        module.get('model_key') or module.get('model') or '', port)
    if not key:
        return False
    now = _now()
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT 1 FROM module_info WHERE sn_key = ?', (key,)).fetchone()
        if row is None:
            key = touch_module(
                model_key=module.get('model_key') or module.get('model') or '',
                display_name=module.get('display_name') or '',
                info=module, port=port, baud=baud)
            if not key:
                return False
        with _connect() as conn:
            conn.execute(
                'UPDATE module_info SET confirmed_baud=?, confirmed_baud_at=?, '
                'confirmed_baud_persisted=? WHERE sn_key=?',
                (baud, now, 1 if persisted else 0, key))
            conn.commit()
    except sqlite3.Error as e:
        logging.warning(f'确认串口速率落库失败（已忽略）：{e}')
        return False
    return True


def get_confirmed_baud_by_port(port=''):
    """返回某端口最近一次由标定确认的串口速率。"""
    port = str(port or '').strip()
    if not port:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                'SELECT * FROM module_info WHERE last_port = ? AND confirmed_baud > 0 '
                'ORDER BY confirmed_baud_at DESC, last_seen_at DESC LIMIT 1',
                (port,)).fetchone()
    except sqlite3.Error as e:
        logging.warning(f'读取确认串口速率失败（已忽略）：{e}')
        return None
    if row is None:
        return None
    item = _row_to_dict(row)
    return {
        'port': item.get('last_port') or port,
        'baud': int(item.get('confirmed_baud') or 0),
        'persisted': bool(item.get('confirmed_baud_persisted')),
        'at': item.get('confirmed_baud_at') or '',
        'module_sn': item.get('module_sn') or '',
        'model_key': item.get('module_model') or '',
    }


def list_module_info(limit=200):
    """按"最近见过"倒序列出台账，给页面列已知模块用。"""
    try:
        with _connect() as conn:
            rows = conn.execute(
                'SELECT * FROM module_info ORDER BY last_seen_at DESC LIMIT ?',
                (int(limit),)).fetchall()
    except sqlite3.Error as e:
        logging.warning(f'列出模块台账失败（已忽略）：{e}')
        return []
    items = []
    for row in rows:
        item = _row_to_dict(row)
        item['rover_output'] = _decode_rover_output(item.get('rover_output'))
        items.append(item)
    return items


# ==================== 阶段事件（P2 统计用，先落表不展示） ====================
def insert_event(task_id, stage, level='info', message='', record_id=None):
    """记一条阶段流水。失败不抛：事件是锦上添花，不能拖垮正在跑的标定。"""
    try:
        with _connect() as conn:
            cursor = conn.execute(
                "INSERT INTO calibration_events (task_id, record_id, stage, level, message, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(task_id or ''), record_id, str(stage or ''), str(level or 'info'),
                 str(message or ''), _now()))
            conn.commit()
            return cursor.lastrowid
    except sqlite3.Error as e:
        logging.debug(f'写入标定事件失败（忽略）：{e}')
        return None


def list_events(task_id=None, limit=200):
    sql = 'SELECT * FROM calibration_events'
    params = []
    if task_id:
        sql += ' WHERE task_id = ?'
        params.append(str(task_id))
    sql += ' ORDER BY created_at DESC, id DESC LIMIT ?'
    params.append(max(1, int(limit)))
    try:
        with _connect() as conn:
            return [_row_to_dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    except sqlite3.Error as e:
        logging.warning(f'读取标定事件失败（已忽略）：{e}')
        return []


# ==================== 自测入口（临时库，不碰真实数据） ====================
def _selftest():
    """建库/迁移/增查改/保留策略/型号表/事件，全在临时目录里跑。

    跑法：python -m rtkserver.calibration.store
    """
    import tempfile

    global CALIBRATION_DB
    print('=== store 自测 ===')

    # 0) 字段分类清单必须覆盖 RECORD_FIELDS，否则新增列会静默按文本存
    classified = set(_REAL_FIELDS) | set(_INT_FIELDS) | set(_TEXT_FIELDS)
    assert classified == set(RECORD_FIELDS), classified ^ set(RECORD_FIELDS)
    print(f'[0] 字段清单自洽 OK  {len(RECORD_FIELDS)} 个字段')

    original = CALIBRATION_DB
    tmpdir = tempfile.mkdtemp(prefix='2rtk-calib-')
    CALIBRATION_DB = os.path.join(tmpdir, 'calibration.db')

    try:
        # 1) 建库 + schema 版本
        init_db()
        assert os.path.exists(CALIBRATION_DB)
        with _connect() as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert version == SCHEMA_VERSION, version
        assert mode.lower() == 'wal', mode
        for name in ('calibration_records', 'module_profiles', 'calibration_events'):
            assert name in tables, (name, tables)
        print(f'[1] 建库 OK  schema=v{version}  journal={mode}')

        # 2) 幂等：再调一次不能报错、不能清数据
        init_db()
        print('[2] 幂等 OK')

        # 3) 插入 + 自动反算经纬度
        from .geo import geodetic_to_ecef
        x, y, z = geodetic_to_ecef(30.5, 114.3, 45.6)
        new_id = insert_record({
            'module_sn': 'SN20261101', 'module_model': 'lg290p', 'firmware': '1.05',
            'method': 'cors', 'ecef_x': x, 'ecef_y': y, 'ecef_z': z,
            'accuracy': 0.012, 'samples': 120, 'duration': 180,
            'verified': 1, 'verify_delta': 0.003, 'remark': '首次标定',
        })
        assert new_id > 0
        record = get_record(new_id)
        assert record['module_sn'] == 'SN20261101'
        assert abs(record['lat'] - 30.5) < 1e-6, record['lat']
        assert abs(record['lon'] - 114.3) < 1e-6
        assert abs(record['height'] - 45.6) < 1e-3
        print(f'[3] 插入+反算 OK  id={new_id} lat={record["lat"]:.6f} lon={record["lon"]:.6f}')

        # 4) 按 SN 取最新
        latest = get_latest_by_sn('SN20261101')
        assert latest['id'] == new_id
        assert get_latest_by_sn('NOPE') is None
        assert get_latest_by_sn('') is None
        print('[4] 取最新 OK')

        # 5) 更新
        assert update_record(new_id, verified=2, remark='复核：精度略差') is True
        updated = get_record(new_id)
        assert updated['verified'] == 2 and '复核' in updated['remark']
        assert update_record(new_id, id=999) is False       # 白名单外字段 → 不做任何事
        print('[5] 更新 OK')

        # 6) 时间倒序 + 分页 + 计数
        for index in range(3):
            insert_record({'module_sn': 'SN-B', 'method': 'survey_in',
                           'ecef_x': x + index, 'ecef_y': y, 'ecef_z': z,
                           'created_at': f'2026-11-0{index + 1} 10:00:00'})
        rows = list_records(limit=10)
        assert len(rows) == 4, len(rows)
        assert rows[0]['created_at'] >= rows[-1]['created_at']
        assert len(list_records(limit=2)) == 2
        assert len(list_records(module_sn='SN-B')) == 3
        assert count_records() == 4 and count_records('SN-B') == 3
        print('[6] 列表/分页/计数 OK')

        # 7) 约束：非法 verified 归 0、method 原样保留
        bad_id = insert_record({'module_sn': 'SN-C', 'verified': 99, 'method': 'weird'})
        bad = get_record(bad_id)
        assert bad['verified'] == 0 and bad['method'] == 'weird'
        assert bad['samples'] == 0 and bad['duration'] == 0
        print('[7] 字段收敛 OK')

        # 8) 保留策略：单 SN 超过 50 条时只留最近 50，最后一条成功记录必留
        global KEEP_PER_SN
        saved_keep = KEEP_PER_SN
        KEEP_PER_SN = 5
        try:
            for index in range(12):
                insert_record({'module_sn': 'SN-D', 'verified': 0,
                               'created_at': f'2026-11-01 10:{index:02d}:00',
                               'remark': f'r{index}'})
            assert count_records('SN-D') == 5, count_records('SN-D')
            kept = list_records(module_sn='SN-D')
            assert kept[0]['remark'] == 'r11', kept[0]['remark']
            # 中间插一条成功记录，它比最新 5 条都旧，也必须活着
            insert_record({'module_sn': 'SN-D', 'verified': 0,
                           'created_at': '2026-11-01 09:00:00', 'remark': 'old-fail'})
            success_id = insert_record({'module_sn': 'SN-D', 'verified': 1,
                                        'created_at': '2026-11-01 09:30:00', 'remark': 'old-ok'})
            remarks = [row['remark'] for row in list_records(module_sn='SN-D', limit=100)]
            assert 'old-ok' in remarks, remarks
            assert get_record(success_id) is not None
            print(f'[8] 保留策略 OK  保留 {len(remarks)} 条，旧成功记录未被删')
        finally:
            KEEP_PER_SN = saved_keep

        # 9) 型号表
        profiles = list_profiles()
        keys = {item['model_key'] for item in profiles}
        assert {'lg290p', 'lc29hbs', 'unknown'} <= keys, keys
        lg = get_profile('lg290p')
        assert lg['caps']['svin'] is True and lg['caps']['ant_delta'] is False
        save_profile('lg290p', 'Quectel LG290P', 'LG290P', {'svin': True, 'ant_delta': False})
        assert get_profile('lg290p')['caps']['svin'] is True
        assert get_profile('nope') is None
        print(f'[9] 型号表 OK  {sorted(keys)}')

        # 10) 事件表
        insert_event('task-1', 'COLLECT', 'info', '开始采集')
        insert_event('task-1', 'SAVE', 'error', 'SAVEPAR 超时')
        insert_event('task-2', 'OPEN', 'info', '打开串口')
        assert len(list_events('task-1')) == 2
        assert len(list_events()) == 3
        print('[10] 事件表 OK')

        # 11) v1 → v2 增量迁移：老库的资产必须原样保留，新列给默认值
        legacy = os.path.join(tmpdir, 'legacy.db')
        conn = sqlite3.connect(legacy)
        try:
            for stmt in _DDL_V1:
                conn.execute(stmt)
            conn.execute('PRAGMA user_version = 1')
            conn.execute(
                "INSERT INTO calibration_records (module_sn, ecef_x, ecef_y, ecef_z, created_at) "
                "VALUES ('LEGACY-1', 1.0, 2.0, 3.0, '2026-01-01 00:00:00')")
            conn.commit()
        finally:
            conn.close()

        CALIBRATION_DB = legacy
        init_db()
        with _connect() as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            columns = {row[1] for row in conn.execute(
                'PRAGMA table_info(calibration_records)')}
        assert version == SCHEMA_VERSION, version
        for field in ('apc_x', 'apc_y', 'apc_z', 'nvm_state', 'task_id'):
            assert field in columns, (field, columns)
        old = get_latest_by_sn('LEGACY-1')
        assert old and old['ecef_z'] == 3.0 and old['nvm_state'] == '' and old['apc_x'] is None, old
        print(f'[11] v1→v2 迁移 OK  老记录保留，新列默认空（schema v{version}）')

        # 12) 库文件被破坏时不能把调用方带崩
        CALIBRATION_DB = os.path.join(tmpdir, 'broken.db')
        with open(CALIBRATION_DB, 'wb') as handle:
            handle.write(b'\x00' * 32)
        assert list_records() == []          # 读：降级为空
        assert count_records() == 0
        assert get_latest_by_sn('X') is None
        assert list_profiles() == []
        try:
            insert_record({'module_sn': 'X'})
            raised = False
        except StoreError:
            raised = True
        assert raised, '坏库写入必须抛 StoreError 供上层降级'
        print('[12] 坏库隔离 OK（读降级、写抛 StoreError）')

        print('=== store 自测全部通过 ===')
        return 0
    finally:
        CALIBRATION_DB = original
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)   # Windows 上 -wal/-shm 可能还占着


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(_selftest())
