# PyGPSClient 协议能力梳理与 2RTKserver 整合方案

> 对象仓库：`E:\GitHub\PyGPSClient`（`github.com/semuconsulting/PyGPSClient`，tag **v1.8.1**，
> commit `fc79ef4`，2026-11-24）。
> 依据：**源码直读**（`src/pygpsclient/*.py`）。未查阅 u-blox / Quectel / Unicore / Septentrio 官方手册，
> 因此凡涉及"厂商手册原文语义"的地方一律标 `[待核]`，不以 PyGPSClient 的实现倒推手册结论。
>
> **标注约定**（对齐本项目 `quectel-lg290p-calibration-commands.zh.md` 体例）：
>
> | 标记 | 含义 |
> | --- | --- |
> | `[源码]` | PyGPSClient 源码里直接写死/直接实现的行为，可照抄 |
> | `[库]` | 行为来自它依赖的三方库（pyubx2 / pynmeagps / pyrtcm / pysbf2 / pyunigps / pygnssutils），本项目未装则不可用 |
> | `[项目]` | 2RTKserver 当前实现状态（已核对源码） |
> | `[待核]` | 需真机或厂商手册确认，本文不下结论 |
> | `[不采用]` | 评估后明确不引入，写明理由 |
>
> 许可：PyGPSClient 为 **BSD-3-Clause**。本项目为 GPLv3，BSD→GPL 单向兼容，
> 摘抄代码片段需保留原始版权与免责声明（`LICENSE` 已随仓库克隆到本机）。

---

## 0. 先给结论

**三块值得拿，两块不要碰，一个硬约束。**

值得拿：

1. **解析与状态映射层**（`ubx_handler / nmea_handler / uni_handler / sbf_handler / rtcm3_handler`）。
   它把 6 种协议解成同一份"状态字典"，并写清了**单位换算、哨兵值、卫星编号归一、fix 语义**——
   这些正是本项目现在靠手写 `proto/nmea.py` + `proto/rtcm.py` 逐条抠的地方，且比文档好抄。
2. **基站配置配方**（`receiver_config_handler.py`）。同一件事（关基站 / Survey-In / 固定坐标）在
   u-blox、Quectel LG、Quectel LC、Unicore、Septentrio 五套命令体系下的**最小可执行序列**，
   可直接用来补本项目 `drivers/` 的空白厂商（Septentrio 目前只有扫描器认得出，没有驱动）。
3. **命令预设与确认机制**（`init_presets.py` + 三个 preset frame + `tty_preset_dialog.py`）。
   一套"文本→报文"的通用语法 + `CONFIRM` 危险操作闸门 + `ACK/NAK` 待确认表，
   适合做成标定页的"专家命令台"，让现场排障不用 SSH 进设备改代码。

不要碰：

- Tk 界面、地图/星图/频谱/图表、SQLite 记录、GPX/RINEX 输出、NTRIP **服务器**语义、SPARTN 业务解码。
  理由：本项目是无人值守的基准站服务端，PyGPSClient 是桌面诊断工具，这些模块的形态与目标都不匹配。
- 不建议把 `pygnssutils.GNSSReader` 当作本项目唯一读取层（理由见 §6.3）。

硬约束：

- PyGPSClient 依赖的 `pyubx2 1.4.1` 声明 `requires-python = ">=3.10"`（本机 `E:\GitHub\pyubx2\pyproject.toml` 已核）。
  本项目 `INSTALL.md` 写的是 **Python 3.8+（推荐 3.10+）**。直接引入 pyubx2 会把运行时下限抬到 3.10；
  若要守住 3.8，必须锁更早版本并逐版本核对 `requires-python`（`[待核]`，不能臆断）。
- 本项目**已经**依赖 `pyrtcm`（`sources/rtcm_parser.py` 里 `from pyrtcm import RTCMReader, parse_msm`），
  版本约束 `>=0.2.0,<2`。也就是说"引入 pyrtcm 家族"这条路已经开了口子，评估重点在 **pyubx2/pynmeagps**。
- **`pynmeagps` 同样不建议进热路径**：许可（BSD-3）和零依赖都没问题，但同样 `requires-python >=3.10`，
  且实测空字段返回 `''`（不是 `None`）、坏校验默认抛异常——正好顶掉本项目 NMEA 层的三条既有契约（详见 §6.5）。

---

## 1. 仓库地图：哪些文件对本项目有用

| 文件 | 职责 `[源码]` | 对本项目的意义 |
| --- | --- | --- |
| `stream_handler.py` | 串口/文件/TCP/UDP/HTTPS 读流；`GNSSReader(protfilter=…)`；命令出队回写 | 读取层"协议位掩码 + 消息模式"的范式 |
| `ubx_handler.py` | UBX 逐条解码 → 状态字典（NAV/MON/RXM/ESF/HNR） | **状态页字段与单位换算的主要来源** |
| `nmea_handler.py` | 标准 NMEA + u-blox `$PUBX` + Quectel `$PQTM` + Unicore `H` 扩展 + Feyman `$FMI` | 私有 NMEA 的字段语义、fix 判定 |
| `uni_handler.py` | Unicore UNI 二进制（BESTNAV/PVTSLN/SATSINFO/SATELLITE/STADOP/VERSION） | 本项目 N4 驱动只做命令、不做 UNI 解码，这里是现成映射 |
| `sbf_handler.py` | Septentrio SBF（PVTGeodetic/Cartesian、DOP、SatVisibility、ReceiverStatus/Setup、AttEuler、BaseVector） | 本项目**没有** Septentrio 驱动，这是唯一现成参考 |
| `rtcm3_handler.py` | 只解 1005/1006：`DF025/26/27` → 基站 ECEF，并用 haversine/bearing 算基线 | 基线/ARP 校验可直接用 |
| `receiver_config_handler.py` | 五厂商 × 三动作（disable / svin / fixed）的报文生成 | **基站配方库**，见 §3 |
| `init_presets.py` | 三套 preset 清单（UBX/NMEA/TTY），内含大量可直接用的命令串 | 现成命令字典，见 §8 |
| `ubx_cfgval_frame.py` | CFG-VALSET/DEL/GET 的键-类型-层-值构造与回读 | layer 语义、类型校验规则 |
| `ubx_msgrate_frame.py` | legacy CFG-MSG（5 个端口速率）+ 回读 | 老固件的输出速率通路 |
| `ubx_port_frame.py` | CFG-PRT：端口波特率与输入/输出协议位 | F9P 以外老模块（M8 等）备用 |
| `dynamic_config_frame.py` | 通用动态配置：**先 POLL 回读**，按回读到的字段自动生成表单再 SET（UBX 与 NMEA 共用） | "先读后写"的交互范式，比硬编码表单稳 |
| `tty_preset_dialog.py` | ASCII 命令台：`;` 分隔、`\r\n`、命令间隔、OK/ERR 判定 | 专家命令台的交互范式 |
| `helpers.py` / `globals.py` | `fix2desc`、`hdg2yaw`、`svid2gnssid`、`FIXLOOKUP`、`SAT_EXPIRY` | 常量表，见 §8 |

本项目侧对应位置：`rtkserver/calibration/scanner.py` 已能在字节流里认出 SBF（`$@` 结构）、TSIP、NovAtel，
但没有对应驱动——这正是 §3.5 的入口。

---

## 2. 架构：一条数据流，一条命令流 `[源码]`

### 2.1 数据流

```
串口/网络 → GNSSReader(protfilter, msgmode, parsing) → (raw, parsed)
          → _process_message() 按 isinstance 分派
          → UBXHandler / NMEAHandler / UNIHandler / SBFHandler / RTCM3Handler
          → app.gnss_status（单份状态字典）
          → widget / console / 记录 / Socket 转发
```

关键参数（`stream_handler.py`）：

| 参数 | 取值 `[源码]` | 含义 / 对本项目的启示 |
| --- | --- | --- |
| `protfilter` | `NMEA｜UBX｜SBF｜QGC｜RTCM3｜UNI｜SPARTN` 位或 | 一条流里多协议混跑，靠位掩码过滤；本项目目前按"数据源类型"分流，没有按协议位过滤 |
| `msgmode` | GET / SET / POLL（UBX 语义） | 解析方向决定字段语义（例如 `CFG-VALGET` 与 `CFG-VALSET` 同 ID 不同载荷） |
| `parsing` | `PARSE_FULL` / `PARSE_META`（环境变量 `PYGPSCLIENT_METAONLY`） | 只要元信息时降级解析，省 CPU——本项目在低配 Armbian 上可参考 |
| 读循环节奏 | `STREAMDELAY = 0.001`，`bufsize = DEFAULT_BUFSIZE` | 与本项目 `serial_source` 的读节奏对照 |
| TTY 模式 | 超时 3s、逐字节读 `in_waiting`、命令间 `delay` | Unicore/Septentrio 裸 ASCII 必须走这条，不能套二进制解析 |

### 2.2 命令流

```
UI 构造（UBXMessage/NMEAMessage/bytes） → serialize()
   → app.send_to_device(pause, interval) → gnss_outqueue（多条命令按 after(pause + interval*i) 分期入队）
   → 读线程 while not outqueue.empty(): ubr.datastream.write(data)
   → 同时把期望的应答 ID 登记进 _pending_confs
   → 收到应答后 update_pending() 点亮 "已确认/被拒绝"
```

要点（值得本项目借鉴的三条）：

1. **写命令和读数据在同一个线程里排队**，避免串口竞争；本项目 `Channel` 已是同步写读，语义更强，不必改。
2. **ACK 用"待确认表"而非事务号**：UBX 配置命令没有唯一事务 ID（源码 `ubx_config_dialog.py` 顶部注释明说），
   只能按"同类型应答里第一个"匹配。→ 本项目并发下发多条配置时，必须串行 + 等 ACK，`send_ubx` 已这么做。
3. **危险操作加 `CONFIRM` 前缀**：preset 文本里带 `CONFIRM` 的条目，发送前必须弹确认。
   这是"专家命令台"必备的安全设计，见 §3.7。

---

## 3. 各厂商控制命令梳理

### 3.1 u-blox（UBX）

PyGPSClient 实际用了**三代**配置接口，按固件代际分工：

| 接口 | 报文 | 用途 `[源码]` | 备注 |
| --- | --- | --- | --- |
| 现代键值 | `CFG-VALSET (0x06/0x8A)`、`CFG-VALGET (0x06/0x8B)`、`CFG-VALDEL (0x06/0x8C)` | 主力：端口协议、消息速率、TMODE、信号、星座 | 键库 `UBX_CONFIG_DATABASE` 1343 键 `[库]` |
| legacy 消息速率 | `CFG-MSG (0x06/0x01)` | 老固件按 `msgClass/msgID` + 5 端口（DDC/UART1/UART2/USB/SPI）设速率 | `ubx_msgrate_frame.py` |
| legacy 端口/其他 | `CFG-PRT`、`CFG-CFG`、`CFG-RST` | 端口参数、存/清配置、复位 | `ubx_port_frame.py` |

**layer 语义（最容易踩的坑）`[源码]`**

| 报文 | layer 取值 | 源码位置 |
| --- | --- | --- |
| `CFG-VALSET` | RAM=1、BBR=2、FLASH=4（可或） | `ubx_cfgval_frame.py::_do_valset` |
| `CFG-VALDEL` | RAM=1、BBR=2、FLASH=4 | `_do_valdel` |
| `CFG-VALGET` | RAM=0、BBR=1、FLASH=2、DEFAULT=7 | `_do_valget` |

> **SET 与 GET 的层编号不是同一套编号**。本项目 `ubx_keys.py` 已把两套都显式命名：
> `LAYER_RAM/BBR/FLASH/ALL`（SET 口径 1/2/4/7）与 `POLL_LAYER_RAM/BBR/FLASH/DEFAULT`（GET/POLL 口径 0/1/2/7），
> `ublox_zed_f9p.py::_valget` 也按 poll 口径传参。这条在项目里**已经处理过**，
> 此处仅作为"别把 0x07 当读层用"的复核记录，不构成待办。

**其它常量与限制**

- 单条 VALSET 的 **64 键上限**是模块侧硬限制，记录在本项目 `ubx_keys.py::MAX_KEYS_PER_VALSET`；
  PyGPSClient 的 UI 一次只发 1 个键，源码里**没有**这条校验 `[项目][库]`。
- 事务号 `transaction=0` → `version=0`（无事务，立即生效）；传非 0 会让 pyubx2 写 `version=1` 并带上事务号。
  事务提交的完整流程（是否需要二次下发/回读确认）`[待核]` u-blox 手册，本文不下结论。
- 类型校验：`U`/`E` 无符号、`I` 有符号、`R` 浮点、`L` bool、`X`/`C` 定长字节（hex 输入，小端存）。
- 回读 `CFG-VALGET` 的字节值要按 `attsiz()` 的宽度小端还原成十六进制显示。

**一帧里关心的键（PyGPSClient 用到的，等价本项目键名）`[源码]`**

| 语义 | 键名 |
| --- | --- |
| 端口输出协议（配方实际用的） | `CFG_UART1OUTPROT_UBX` / `_NMEA` / `_RTCM3X`（`config_*_ublox` 只写这一组） |
| 端口输入协议 | `CFG_UART1INPROT_UBX/_NMEA/_RTCM3X/_SPARTN`：键存在于键库，但 PyGPSClient 的基站配方**一次都没用到**（源码里没有任何 `INPROT` 引用），只能靠 UI 手选 |
| 消息输出速率 | `CFG_MSGOUT_UBX_NAV_PVT_UART1`、`..._USB`（**按端口分开**） |
| RTCM 输出 | `CFG_MSGOUT_RTCM_3X_TYPE1005_UART1`、`TYPE1077_UART1`、`TYPE1230_UART1` … |
| 基站模式 | `CFG_TMODE_MODE`（0 关 / 1 Survey-In / 2 Fixed） |
| Survey-In | `CFG_TMODE_SVIN_MIN_DUR`、`CFG_TMODE_SVIN_ACC_LIMIT` |
| 固定坐标 | `CFG_TMODE_POS_TYPE`（1=LLH，0=ECEF）、`CFG_TMODE_LAT/LON/HEIGHT(_HP)`、`CFG_TMODE_ECEF_X/Y/Z(_HP)`、`CFG_TMODE_FIXED_POS_ACC` |

**基站配方（本项目最该对照的一张表）`[源码]`**

`receiver_config_handler.py` 里 u-blox 的 RTCM 输出模板是：

```python
RTCMTYPES = {"1002": 5, "1006": 5, "1010": 5,
             "1077": 1, "1087": 1, "1097": 1, "1127": 1, "1230": 1}
```

即：**MSM7 四星座 1 Hz + 1002/1006/1010 每 5 秒 + 1230**。

对照本项目 `[项目]`：
- `ublox_zed_f9p.py::config_rtcm()` 默认走 **MSM4（1074/1084/1094/1124）**，且硬性要求 **1005 + 1230**，禁止 MSM4/MSM7 混用；
  `REQUIRED_RTCM = (1005, 1230)`。
- 两者**不是谁对谁错**，是两种流派：PyGPSClient 用 1006 + MSM7（更适合做 VRS/PPP 上游），
  本项目用 1005 + MSM4（带宽更省、兼容老流动站）。
- 结论：**配方不必替换，可增一档"MSM7 + 1006"可选模板**，并在页面上标注差异（流量、流动站兼容性）。`[待核]` 实测两档在目标 Caster 的收敛差异。

**Survey-In / Fixed 的字段级差异 `[源码]`**

| 项 | PyGPSClient | 本项目 `[项目]` | 判定 |
| --- | --- | --- | --- |
| 精度单位 | `acc_limit * 100` → 0.1 mm 写入 `CFG_TMODE_SVIN_ACC_LIMIT` | 同类换算（`ubx_keys` 已注 0.1mm） | 一致 |
| LLH 高精度拆分 | `val2sphp()` 拆 `_HP` 字段，纬度/经度按 1e-7、高度按 0.01 | 已实现 | 一致 |
| 关基站 | `CFG_TMODE_MODE=0` + 关 SVIN/RTCM MSGOUT | `disable_survey_in()` 已覆盖 | 一致 |
| 输出侧同时关闭 | PyGPSClient 会在 USB **和** UART1 两个口都写一遍 | 本项目按"当前链路端口"定位（`_port_key`） | **本项目更正确**：只动在用的口，不越权改另一个口 |

> 这条正好印证本项目 `ublox_zed_f9p.py` 里"往 UART1 那组写 0，关不掉 USB 上的 NAV-PVT"的注释——
> PyGPSClient 的做法是"两个口都写"，本项目是"先识别当前端口再写"。两种都能用，
> 但基准站设备可能同时挂 USB 和 UART，**改别人的口是副作用**，保持本项目策略。

### 3.2 Quectel LG 系列（`$PQTM` / `$PAIR`）

PyGPSClient 的用法 `[源码]`（`receiver_config_handler.py` + `init_presets.py`）：

| 动作 | 命令序列 | 关键参数 |
| --- | --- | --- |
| 关基站 / 回流动站 | `QTMCFGRCVRMODE,W,1` → `QTMSAVEPAR` → `QTMSRR` | 三步缺一不可 |
| Survey-In | `QTMCFGRCVRMODE,W,2` → `QTMCFGRTCM` → `QTMCFGSVIN` → `QTMSAVEPAR` → `QTMSRR` | RTCM：`msmtype=7, msmmode=0, msmelevthd=-90, ephmode=2, ephinterval=10`；SVIN：`svinmode=1, cfgcnt=时长s, acclimit=米` |
| 固定坐标 | `QTMCFGRCVRMODE,W,2` → `QTMCFGSVIN,W,2,0,0,X,Y,Z` | 先 `llh2ecef` 转 ECEF `[库]` |
| 波特率 | `QTMCFGUART,W,115200` | 回读 `QTMCFGUART,R` |
| 频率 | `QTMCFGFIXRATE,W,1000`（ms）+ `QTMSAVEPAR` + `QTMSRR` | 1/5/10 Hz 三档 |
| 复位族 | `QTMRESTOREPAR` / `QTMSAVEPAR` / `QTMHOT` / `QTMWARM` / `QTMCOLD` / `QTMSRR` | `QTMHOT`=热启、`QTMCOLD`=冷启、`QTMSRR`=系统重启 |
| 开关 GNSS | `QTMGNSSSTART` / `QTMGNSSSTOP` | — |
| 输出速率 | `QTMCFGMSGRATE,W,PQTMSVINSTATUS,1,1` | 名字 + 速率 + **MsgVer** |

源码里一条重要备注：**Quectel LG 固件某些命令序列需要多次重启才生效**，
`serverconfig_dialog.py::_on_quectel_restart` 因此实现了"重连后重新下发 SVIN 配置"的重试逻辑。

对照本项目 `[项目]`：`quectel_lg290p.py` 的 `CMD` 表已覆盖上表全部项，且更细（MSM 语句名固定 `RTCM3-107X`、
必须带 `Offset`、按星座写会回 `ERROR,1`——真机验证过）。**这一块无需向 PyGPSClient 学任何东西**，
反过来可以把本项目的真机结论补进 PyGPSClient 的认知（不作为交付）。

### 3.3 Quectel LC 系列（`$PAIR`）

| 动作 | 命令 `[源码]` |
| --- | --- |
| 关基站（保留 NMEA） | `AIR432,0`（关 RTCM）→ `AIR434,0`（关 1005）→ `AIR436,0`（关星历）→ `QTMSAVEPAR` → `AIR005`（热启） |
| 关基站（且关 NMEA） | `AIR062,type=0..8` 逐类关 → 同上 |
| Survey-In / Fixed | `AIR432,1`（开 RTCM）→ `AIR434,1`（开 1005）→ `AIR436,1`（开星历）→ `QTMSAVEPAR` → `AIR005` |
| 波特率 | `AIR864,0,0,115200` → `AIR513`；回读 `AIR865,0,0` |
| 频率 | `AIR050,1000` |
| 复位/存盘 | `AIR004`（热）/`AIR005`（温）/`AIR006`（冷）/`AIR007`（恢复默认）/`AIR513`（存 NVM） |

> **要点**：LC29H(BS) 在 PyGPSClient 里**没有真正的 Survey-In / Fixed 命令**——
> 它只开 RTCM + 1005 + 星历，坐标自己不会算。这解释了一个常见现象：
> LC29H(BS) 做基站必须靠外部给坐标或让它自算（`[待核]` 固件是否支持 `PQTMCFGSVIN` 全参数）。
> 本项目 `lc29hbs.py` 用的是 `PQTMCFGSVIN,W,1,...` 与 `PAIR432/434/436`，说明 **LC29H(BS) 有 PQTM SVIN**——
> 即 PyGPSClient 的这一分支是"保守/不完整"的，**不要照抄它的 LC 基站配方**，以本项目真机结论为准。
> 直接证据：`config_svin_quectel_lcseries` 与 `config_fixed_quectel_lcseries` **两个函数体逐行相同**，
> `lat/lon/height` 三个入参在函数里一次都没用到——所谓"Fixed"只是把 RTCM/1005/星历重新打开一遍。

### 3.4 Unicore（裸 ASCII，空格分隔）

| 动作 | 命令 `[源码]` |
| --- | --- |
| 空闲/清输出 | `unlog`（全部）/ `unlog COM1` / `unlog PVTSLNB` |
| 流动站 | `mode rover` → `config pvtalg multi` → `saveconfig` |
| Survey-In | `mode base time <秒>` → `config pvtalg multi` → `rtcm1002 10` / `rtcm1006 10` / `rtcm1012 10` / `rtcm1019 10` / `rtcm1020 10` / `rtcm1033 10` → `rtcm1074 1` / `1084 1` / `1094 1` / `1124 1` → `saveconfig` |
| 固定坐标 | `mode base <lat> <lon> <h>` → 同上 RTCM 段 → `saveconfig` |
| 波特率 | `config com1 115200` / `config com2 115200` |
| 恢复默认 | `freset`；存盘 `saveconfig`；重启 `reset` |
| 天线 | `CONFIG BASEANTENNAMODEL "<名称>" <SN> <setup_id> <类型>` |
| 查询 | `version`（回 `#VERSIONA`）、`config` |

对照本项目 `[项目]`：`unicore_n4.py` 已有 `CMD` 表覆盖 `MODE`/`CONFIG`/`RTCM*`/`SAVECONFIG`/`FRESET` 等，
且区分四型号、命令按型号隔离。**差异点在 RTCM 慢/快两档的间隔约定**：
PyGPSClient 用 1002/1006/1012/1019/1020/1033 **10 s** + 1074/1084/1094/1124 **1 s**；
本项目按型号与场景可调。可作为"默认模板"的一次校对，不构成缺口。

### 3.5 Septentrio（SBF + ASCII 命令）

PyGPSClient 里这是唯一"从零到可用"的厂商实现，因为本项目**完全没有** Septentrio 驱动 `[项目]`。

**进入命令模式 `[源码]`**：先发 `SSSSSSSSSS\r\n`（10 个 S）打断二进制流，之后发 `setXxx, ...\r\n`。
**应答判定 `[源码]`**：`TTYOK = ("OK", "$R:", "$R;", "HWPLATFORM")`，`TTYERR = ("ERROR", "$R?", "FAIL", "CAN'T FOUND DEVICE")`。

| 动作 | 命令 |
| --- | --- |
| 关基站（仅 SBF） | `setPVTMode, Rover, all, auto`；`setRTCMv3Output, COM1, none` |
| 关基站（SBF+NMEA） | 追加 `setDataInOut, COM1, auto, SBF+NMEA`；`setNMEAOutput, Stream1, COM1, GGA+GSA+GLL+RMC+VTG, sec1`；`setNMEAOutput, Stream2, COM1, GSV, sec5` |
| Survey-In | `setDataInOut, COM1, auto, RTCMv3+SBF`；`setRTCMv3Formatting, 1234`；`setRTCMv3Output, COM1, RTCM1006+RTCM1013+RTCM1019+RTCM1020+RTCM1033+MSM7+RTCM1230`；`setRTCMv3Interval, MSM7+RTCM1230, 1`；`setRTCMv3Interval, RTCM1005\|6+RTCM1013+RTCM1019+RTCM1020+RTCM1033, 5`；`setPVTMode, Static, all, auto` |
| 固定坐标 | 同上 + `setStaticPosGeodetic, Geodetic1, <lat>,<lon>,<h>` + `setPVTMode, Static, , Geodetic1` |
| 查询 | `lstInternalFile,Identification`（XML，`process_lif` 解析平台/固件/ROM）、`grc`（能力列表）、`gno`（NMEA 输出列表）、`lcf, Current`（当前配置文件）、`esoc,COM1,ReceiverSetup`、`help` |
| 输出流 | `sno, Stream1, COM1, GGA+GSA+GLL+GSV+RMC+VTG, sec1`；`ssgp, Group1, MeasEpoch+PVTGeodetic+DOP+DiffCorr` + `sso, Stream2, COM1, Group1, sec1` |
| 存/恢复 | `eccf, Current, Boot` / `eccf, RxDefault, Boot`；`erst, soft, config` / `erst, soft, none` |

> `setRTCMv3Formatting, 1234` 的 1/2/3/4 是"消息组开关位"`[待核]`：PyGPSClient 注释未展开，
> 落地前需按 Septentrio 手册核对（多数手册把它写作 MSM 类型/消息组的组合位）。
> 这条正是"PyGPSClient 有配方、但没有手册依据"的典型，**照抄前必须核手册**。

### 3.6 NMEA 标准与私有

解码侧 `[源码]`（`nmea_handler.py`）：

| 语句 | 取用字段 | 备注 |
| --- | --- | --- |
| `GGA` | time/numSV/lat/lon/alt/sep/HDOP/quality/diffAge/diffStation | `hae = sep + alt` |
| `RMC` | time/posMode/spd(节→m/s)/cog | `posMode` 只在 NMEA ≥2.3 |
| `GSA` | PDOP/HDOP/VDOP | 唯一带 PDOP 的语句；**不给 fix**（不支持 RTK 模式） |
| `GSV` | 4 星/句，累积 + `SAT_EXPIRY=10s` 过期清理 | SBAS 在 120–158 段自动归 `gnss=1` |
| `VTG` | cogt/sogk(km/h→m/s)/posMode | — |
| `ZDA` | time | — |
| `TXT` | `HW`/`ROM CORE`/`EXT CORE`/`FWVER=`/`PROTVER=` → 版本 | 文本解析版本号的兜底通路 |
| `$PUBX,00` | lat/lon/SOG/COG/HDOP/VDOP/hAcc/vAcc/numSVs | u-blox 私有定位 |
| `$PUBX,03` | 逐星 svid/elev/azim/cno | **编号与 GSV 不一致**，源码做了 −210（GAL）/ −32（BDS）修正 |
| `$PQTMVERNO` | `verstr[0:8]` 型号、`verstr[8:]` 固件、builddate/time | Quectel 版本 |
| `$PQTMPVT` | tow→UTC/lat/lon/spd/hdg/hdop/pdop/alt/sep/numsv/fixtype | `fixtype` 0/1=NO FIX、2=2D、3=3D |
| `$PQTMSVINSTATUS` | `obs`=时长、`valid`（2=有效、1=进行中） | 基站收敛倒计时 |
| `$PQTMCFG*` | 带 `status` 字段的应答 | OK / ERROR 判定 |
| `$PAIR*` | 透传给 NMEA 配置面板 | LC 系列命令应答 |
| `$FMI`（Feyman IM19） | roll/pitch/yaw（**弧度**，源码转角度） | 与 IMU 相关 |
| `$PASHR`、`$GPGGA`+`H` 扩展等 | 见 `nmea_handler` 的 `HPR/TRA/QTMVEHATT` 分支 | Unicore 姿态/IMU |

### 3.7 命令预设语法（三套，可直接做成"专家命令台"）

| 类型 | 语法 `[源码]` | 分隔符 | 正则校验 |
| --- | --- | --- | --- |
| UBX | `描述, CLASS, MSGID, HEXPAYLOAD, msgmode(0=GET/1=SET/2=POLL)` | `,` 四段一组，可重复 | `^(?:(?:[^,]+,){3}\s?[0-2],?)+$` |
| NMEA | `描述; talker; MsgID; payload(逗号分隔); msgmode(0=GET/1=SET/2=POLL)` | `;` 四段一组 | `^(?:(?:[^;]+;){3}\s?[0-2];?)+$` |
| TTY | `描述; 命令1; 命令2; …` | `;` 每段一条 ASCII | 无 |

> **mode 编号**沿用 pyubx2 `ubxtypes_core.py`：`GET=0 / SET=1 / POLL=2`（本机 `E:\GitHub\pyubx2` 直读，
> 不是 `0=SET`）。所以 preset 尾部写 `1` 是发送 SET、写 `2` 是发 POLL；`CFG-VALGET` 属于 POLL。

- `CONFIRM` 出现在描述里 → 发送前必须二次确认（`ConfirmBox`）。
- UBX 组帧：`UBXMessage(cls, msgid, mode, payload=bytes.fromhex(...))`；NMEA 组帧：`NMEAMessage(talker, msgid, mode, payload=[...])`。
- TTY 发送支持 `\r\n` 开关与"命令间隔"（`CMDPAUSE` 倍数），**多发命令必须留间隔**——
  这与本项目 `Channel.send(interval=…)` 是同一条经验。

---

## 4. 解析方式：真正容易抄错的地方

### 4.1 单位与换算表（全部 `[源码]`）

| 来源字段 | 原始单位 | 换算 | 出处 |
| --- | --- | --- | --- |
| `NAV-PVT.hMSL` / `height` | mm | `/1000` → m | `_process_NAV_PVT` |
| `NAV-PVT.hAcc` / `vAcc` | mm | `/1000` → m | 同上 |
| `NAV-PVT.gSpeed` | mm/s | `/1000` → m/s | 同上 |
| `NAV-VELNED.gSpeed` | cm/s | `/100` → m/s | `_process_NAV_VELNED` |
| `NAV-SVIN.meanX/Y/Z` | cm；`meanXHP` 为 0.1 mm | 拼合后转 m | `ublox_zed_f9p.py` 已同口径 |
| `NAV-SVIN.meanAcc` | 0.1 mm | `/10000` 或按本项目实现 | 本项目注释已核实为 `U4` 0.1mm |
| `NAV-RELPOSNED.relPosN/E/D` | cm（v0）；`relPosHP*` 为 mm | 总长度 `= relPos + HP*1e-1` | 注意 v0/v1 差异 |
| `NAV-RELPOSNED.accN/accE/accD` | 0.1 mm? 源码用 `*1e-2` 视作 cm | 见 `_process_NAV_RELPOSNED` | `[待核]` 版本相关 |
| `NAV-DAHEADING.relPosLength` | v1: cm；v2: mm | v2 `/10` → cm | `_process_NAV_DAHEADING` |
| `RMC.spd` | 节 | `knots2ms` | — |
| `VTG.sogk` | km/h | `kmph2ms` | — |
| `GGA.alt` + `sep` | m | `hae = sep + alt` | — |
| `UNI BESTNAV.hmsl` + `undulation` | m | `hae = hmsl + undulation` | `_process_pos` |
| `SBF PVTGeodetic.Height` / `Undulation` | m | `alt = Height - Undulation` | `_process_PVT_geodetic` |
| `SBF PVTCartesian.X/Y/Z` | m | 先 `ecef2llh` | — |

### 4.2 fix 语义（`FIXLOOKUP`，`fix2desc(msgid, value)`）`[源码]`

| 报文 | 键 | 语义 |
| --- | --- | --- |
| GGA | `quality` 1/2 → 3D、4 → RTK FIXED、5 → RTK FLOAT、6 → DR | — |
| RMC / VTG | `posMode` A/D → 3D、F → RTK FLOAT、R → RTK FIXED、E → DR | — |
| GLL | `posMode` **只有 A/D → 3D、E → DR**；F/R 不在表里，会落回 `NO FIX` | 与 RMC 不等价，别套用 |
| GNS | A→3D、D→RTK、F→FLOAT、R→FIXED、E→DR | 多星座串里取"最好"那个 |
| NAV-PVT/NAV-STATUS/NAV-SOL | `fixType` 1 DR、2 2D、3 3D、4 GNSS+DR、5 TIME ONLY；**`carrSoln>0` 时用 `carrSoln+5`**（6=FLOAT、7=FIXED）覆盖 | 这一步是 RTK 判定的核心 |
| SBF | `PVTGeodetic.Type`：0 NO FIX、1/3 3D、2 RTK、4/7 RTK FIXED、5/8 RTK FLOAT、6 SBAS、10 PPP | — |
| Unicore | `BESTNAV.postype` → `fix2desc("BESTNAV", …)` 人读标签 | 与本项目方向相反：`unicore_n4.py::_quality_from_pos_type()` 把 N4 `sol_status` 翻成 GGA `quality` 位，两者可互补（一个给人看，一个给流程判） |

> 本项目的精度分级在 `calibration/writer.py`：`ACCURACY_GRADE_SUB_METER` / `_DECIMETER` / `centimeter`
>（页面另有 `fixed` / `float` 标注），与这里的 `RTK FIXED / RTK FLOAT / 3D` **语义可对齐但命名不同**。
> 整合时应做一层显式映射表，不要两套词并存到页面。

### 4.3 卫星编号归一（跨协议唯一性靠这几条）

| 规则 | 内容 `[源码]` |
| --- | --- |
| GLONASS | UBX `NAV-SAT/NAV-SIG` 的 `svId` 是槽位 1–24，NMEA 是 65–96；`gnssId==6 && svId<25` 时 **+64** |
| ELEV 哨兵 | 仰角不在 −90…90（典型 −91 表示"未参与解算"）→ elev/azim 置空 |
| CNO==0 | 默认丢弃（配置项 `unusedsat_b` 可显示未用星） |
| PUBX,03 | Galileo >210 减 210、BDS >32 减 32 |
| talker→gnssId | `GN/GP→0, GA→2, GB/BD→3, GQ→5, GL→6, GI→7`（`TKGN`），SBAS 120–158 →1 |
| Unicore | `SATSINFO.sysstatus`: 0 GPS/1 GLO/2 SBAS/3 GAL/4 BDS/5 QZSS/6 IRNSS；`SATELLITE.gnss` 另一套编号（0/1/2/5/6/7/9） |
| SBF | `SatVisibility.SVID` 用 `sbfsvid2svid()` 归一到 (gnssId, svid) |

### 4.4 哨兵值与"不可用"判定

| 协议 | 哨兵 | 处理 `[源码]` |
| --- | --- | --- |
| SBF | `DNU = -2e10`（经纬高/角速度等）、`65535`（精度字段 ×100 后 = 655.35） | 判等后**不写入状态**，保留上一次有效值 |
| SBF | `NrSV == 255` 表示未知 | 跳过 |
| UBX | `lastCorrectionAge` 0 表示"无差分" | 0 时不更新 diff_age |
| NMEA | `diffAge == ""` → `diff_corr=0` | 空串不等于 0 |
| NMEA | GGA `alt/sep` 可能是空串 | 源码先做类型判断再当 0 |

### 4.5 应答与确认

| 协议 | 确认方式 `[源码]` |
| --- | --- |
| UBX | `ACK-ACK (0x05/0x01)` / `ACK-NAK (0x05/0x00)`；`CFG-VALGET` 的回读本身即确认 |
| UBX 查询 | `MON-VER`/`MON-HW` 等"无 ACK、只有载荷"，必须等对应报文（本项目 `_poll_ubx` 已按此实现） |
| NMEA 私有 | 回语句里的 `status` 字段：`OK` / `ERROR` |
| TTY | 文本子串匹配 `TTYOK`/`TTYERR`（弱判据，容易误判——见风险 §7） |

---

## 5. 对标矩阵：本项目差在哪

| 维度 | 2RTKserver 现状 `[项目]` | PyGPSClient 能力 `[源码]` | 建议 |
| --- | --- | --- | --- |
| UBX 命令构造 | 手写帧 + 自带 1343 键表（`ubx_keys.py`），无运行时依赖 | `pyubx2` 全量键库 + `config_set/poll/del` | **保持现状**；只在"新增冷门键"时用 pyubx2 生成表（项目注释已是这个流程） |
| UBX 应答解析 | 解 `ACK`、`MON-VER`/`MON-HW` 载荷、`NAV-SVIN`、`CFG-VALGET` 键值回读（含分批降级，`VALGET_BATCH=12`） | 解 20+ 类 NAV/MON/RXM/ESF 报文 | **NAV 类字段是缺口**；VALGET/ACK 已够用 |
| NMEA 解析 | 自研 `proto/nmea.py`：GGA/RMC/GLL/GSA + 校验 + 流切分 | 全句集 + 私有句 + 编号修正 | **补私有句与 PUBX**，不替换自研层 |
| UNI 二进制 | 无解码（只有 N4 命令） | `BESTNAV/PVTSLN/SATSINFO/STADOP` 全套映射 | **有价值**：N4 做基准站时用 UNI 报文比 NMEA 更准（含 `diffage`/`stationid`） |
| SBF | 扫描器认结构，无驱动 | 解码 + ASCII 配置配方 | **缺口最大**，按"配方可用、解码后置"处理 |
| RTCM 解析 | 自研 1005/1006/1033 + MSM cell 抽取 | 只解 1005/1006（`DF025-27`） | 本项目更强，**不引入** |
| 多协议混流 | 按数据源分流（serial/relay），无协议位过滤 | `protfilter` 位掩码 + `msgmode` | 可选：给 `scanner` 的 sniff 加"协议分布直方图"用 |
| 配置配方 | 4 个厂商驱动（u-blox / LG / LC / Unicore）+ `passive` 兜底，深且经真机校验 | `RECVTYPES` 7 类机型 × 3 动作（disable/svin/fixed）＝21 组，浅但成体系 | **取长补短**：Septentrio 全抄配方；其余只核对差异 |
| 危险操作防护 | 流程层校验 + 读回校验（`apply_and_verify`） | `CONFIRM` 文本闸门 | **本项目更强**，专家台里再借 `CONFIRM` 语义 |
| 桌面展示 | Web（Flask + WS） | Tk | 不相关 |

---

## 6. 整合方案

### 6.1 三档形态对比

| 方案 | 内容 | 改动面 | 风险 | 适用 |
| --- | --- | --- | --- | --- |
| **A 最小** | 只在"标定/状态"侧新增一个**可选解析适配器**：`try: import pyubx2`，缺失时退回现状 | 新增 1 个模块，不改既有驱动 | 低（依赖可选） | 只想把状态页做准 |
| **B 推荐** | A + **配方库**（厂商→动作→报文序列的声明式表）+ **专家命令台**（preset 语法 + CONFIRM + 待确认表） | 新增 3 个模块 + 1 个页面区块 | 中（需要现场验收每条配方） | 与当前业务最契合 |
| **C 全量** | 引入 `pygnssutils.GNSSReader` 作为唯一读取层，替换 `serial_source`/`rtcm_parser` | 触及核心数据通路 | 高（基线站不能停摆） | **不建议** |

**为什么 C 不建议** `[项目]`：本项目的读取层已经承担了三件 PyGPSClient 不负责的事——
① RTCM MSM cell 抽取并广播给 Web；② 出口分发（caster/本地 caster/数传）；③ 熔断与状态统计。
`GNSSReader` 会把这三件事的钩子全部打散，且引入 `pygnssutils` 这一整层依赖（含线程模型），
与本项目"单进程 + 自有线程 + 可 systemd 重启"的部署模型冲突。

### 6.2 推荐路线（B）：三个阶段，每阶段可独立上线

**阶段 1｜解析增强（不动业务逻辑）**

| 落点 | 做什么 | 不做什么 | 验收 |
| --- | --- | --- | --- |
| 新增 `rtkserver/calibration/proto/ubx.py` | 用 `pyubx2.UBXMessage.parse()` 解 `NAV-PVT/NAV-SAT/NAV-SIG/NAV-STATUS/NAV-DOP/NAV-SVIN/RXM-RTCM/MON-*`，输出与 `proto/nmea.py` 同风格的**扁平字典** | 不改 `Channel`、不改驱动命令表 | 同一段原始字节：新模块与 `zed_f9p.survey_status()` 对 `NAV-SVIN` 的 `meanAcc/dur/valid` **数值一致** |
| `proto/nmea.py` 增 `PUBX,00/03` 与 `PQTM*` 分支 | 复用现有校验/切分，只加字段映射 | 不引入 `pynmeagps` 到热路径 | `$PUBX,03` 的 svid 修正后与 GSV 合并不重号 |
| 新增 `proto/uni.py` | UNI 头 `wno/tow/leapsecond` → UTC；`BESTNAV/SATSINFO/STADOP` | 不做 UNI 命令下发（命令仍用 `unicore_n4.CMD`） | N4 真机：状态页卫星数与 `#SATSINFOA` 条数一致 |
| 可选 `proto/sbf.py` | `PVTGeodetic/ReceiverStatus/ReceiverSetup` 最小集 | 不做全 SBF 块表 | 有 Septentrio 样机才做；无样机则只留接口 |

> 依赖策略：`pyubx2` 作为 **可选依赖**（`try import`，缺失即降级），避免 `requirements.txt` 一刀切把
> Python 下限抬到 3.10。需要完整解码时再让 `install.sh` 按解释器版本选择是否安装。

**阶段 2｜配方库（Septentrio 优先）**

| 落点 | 做什么 | 验收 |
| --- | --- | --- |
| 新增 `rtkserver/calibration/drivers/septentrio_mosaic.py` | 按 §3.5 的 ASCII 配方实现 `detect/info/set_mode/config_survey_in/set_fixed_ecef/save/reboot`；TTY 应答用 `TTYOK/TTYERR` 子串 + 命令间隔 | 真机或回环：`setPVTMode, Static` 后 `ReceiverSetup` 显示静态；RTCM 输出含 1006+MSM7+1230 |
| `drivers/driver_manager.py` | 注册新驱动；`_BUILTIN_MODULES` 追加 | 扫描器已认 SBF 的端口能被正确路由到该驱动 |
| 其余四厂商 | **只核对，不重写**：把 §3.1–§3.4 与本项目 `CMD` 表逐条比对，差异写成 `docs/*-delta.zh.md` | 每条差异有"保留/修正"结论与理由 |

**阶段 3｜专家命令台（可选，但排障收益最高）**

| 落点 | 做什么 | 验收 |
| --- | --- | --- |
| `web/api_calibration.py` 增命令接口 | 解析 preset 三套语法 → 序列化 → 走现有 `Channel.send/send_ubx`（**串行 + 等 ACK**） | 非法语法返回明确错误，不下发 |
| 前端标定页增"高级命令"区 | 指令历史、原始回包十六进制、`CONFIRM` 二次确认、危险命令二次确认文案 | 一条错误命令不会把模块配置写坏（可回滚：先 `snapshot_outputs`） |
| 复用 `snapshot_outputs/restore_outputs` | 命令台执行前自动快照输出配置 | 命令失败可一键还原 |

### 6.3 明确不做的事（写进文档以免反复讨论）

1. **不做** PyGPSClient 的 Socket/NTRIP **服务端**语义（本项目已有 `local_caster`，功能更强）。
2. **不做** SPARTN 业务解码（`pyspartn` 只用于 PPP-RTK 密钥场景，本项目无此业务；`ubx_keys.py` 里的 SPARTN 键已够用）。
3. **不做** RINEX/GPX/SQLite 记录（本项目 `writer.py` 已有自己的标定数据落库逻辑）。
4. **不替换** `proto/rtcm.py` 与 `proto/nmea.py`（自研层已通过自测，且承担本项目特有语义：空字段不伪造、82 字节上限等）。
5. **不引入** `pynmeagps` 到串口热路径（每句都过一遍通用解析器在低配 Armbian 上是净开销）。

### 6.4 阶段 1 字段映射清单（`proto/ubx.py` 设计表）

**接口约定**（形状与 `proto/nmea.py::parse()` 同构，便于流程层无差别消费）

| 项 | 约定 | 理由 |
| --- | --- | --- |
| 入口 | `parse_frame(raw) -> dict`；帧同步/切分沿用 `Channel` 的 ubx 缓存，本模块**只解码、不做 IO** | 与 `proto/nmea.py` 分工一致 |
| 返回骨架 | `source='UBX'`、`type='NAV-PVT'`、`valid`、`error`、`raw`、`fields` | 直接复用 nmea 层的判断逻辑 |
| 失败语义 | 坏帧/短帧返回 `valid=False` + `error`，**不抛异常** | 串口噪声是常态 |
| 单位 | 全部 SI：m、m/s、deg、s；高度分 `height_ell`（椭球高，原 `hMSL`）与 `hae`（大地高，原 `height`） | 两个高度本项目都用到，不能合并 |
| 卫星列表 | 统一六元组 `(gnss_id, svid, elev, azim, cno, used)` | NMEA GSV / UNI / UBX 三路可合并成一张星表 |
| 定位质量 | `quality` 用 GGA 口径整数（供流程判"能否开工"），`fix` 文本仅供展示 | 项目流程按 `quality` 判定，见下表 2 |

**表 1｜消息级字段映射（源：`ubx_handler.py`，逐字段核对）**

| UBX 消息 | 源码读取字段 `[源码]` | 换算 / 判定 | PyGPSClient 落点 | `proto/ubx.py` 建议键 | 优先级 |
| --- | --- | --- | --- | --- | --- |
| `NAV-PVT`（含 `NAV2-PVT`） | `iTOW` | `itow2utc()` → `datetime.time` | `utc` | `utc` | P0 |
| | `lat` / `lon` | pyubx2 已给出十进制度，**不要再除以 1e7** | `lat` / `lon` | `lat` / `lon` | P0 |
| | `hMSL` / `height` | `/1000`（mm→m） | `alt` / `hae` | `height_ell` / `hae` | P0 |
| | `hAcc` / `vAcc` | `/1000` | `hacc` / `vacc` | `h_acc` / `v_acc` | P0 |
| | `pDOP` | 原值 | `pdop` | `pdop` | P0 |
| | `numSV` | 原值 | `sip` | `num_sats` | P0 |
| | `gSpeed` | `/1000`（mm/s→m/s） | `speed` | `speed_ms` | P1 |
| | `headMot` | 原值（度） | `track` | `track_deg` | P1 |
| | `fixType` + `carrSoln` | `carrSoln>0` 时用 `carrSoln+5` 覆盖 `fixType` | `fix` | `fix`（文本）+ `quality`（见下表 2） | **P0** |
| | `diffSoln`（旧版 pyubx2 为 `difSoln`） | 0/1 → bool | `diff_corr` | `diff_corr` | P0 |
| | `lastCorrectionAge` | **稀疏枚举**，经 `LASTCORRECTIONAGE` 映射成秒（0/1/2/5/10/15/20/30/45/60/90/120…）；`0` 时不更新 | `diff_age` | `diff_age` | P0 |
| | `headVehValid` / `headVeh` | 有效时 `hdg2yaw()` 把航向转 yaw | `imu_data` | 可不做（无 IMU 业务） | P2 |
| `NAV-POSLLH` / `NAV-HPPOSLLH` | `iTOW`、`lat`、`lon`、`hMSL`、`hAcc`、`vAcc`、`height` | 同 PVT 的换算 | 同上各键 | 同上 | P1 |
| `NAV-STATUS` | `diffSoln`、`gpsFix`、`carrSoln` | `carrSoln>0` → `+5` | `diff_corr` / `fix` | `diff_corr` / `fix` | P1 |
| `NAV-DOP` | `pDOP`、`hDOP`、`vDOP` | 原值 | `pdop`/`hdop`/`vdop` | 同名 | P1 |
| `NAV-SOL` | `pDOP`、`numSV`、`gpsFix` | 无 `carrSoln`，**不能判 RTK** | `pdop`/`sip`/`fix` | 仅作兜底，标 `quality` 时按 fixType | P2 |
| `NAV-SAT`（含 `NAV2-SAT`） | `numSvs`、`gnssId_i`、`svId_i`、`elev_i`、`azim_i`、`cno_i` | GLONASS `gnssId==6 && svId<25` → **+64**；`elev` 不在 −90…90（典型 −91）→ elev/azim 置空；`cno==0` 丢弃 | `gsv_data[(gnssId,svid)]` | `sats[]` 六元组 | P1 |
| `NAV-SIG`（含 `NAV2-SIG`） | `numSigs`、`gnssId_i`、`svId_i`、`sigId_i`、`cno_i`、`corrSource_i`、`qualityInd_i` | 同样的 GLONASS 归一与 `cno==0` 丢弃；`sigflags` 恒 0（占位未用） | `sig_data[(gnssId,svid,sigid)]` | `sigs[]`（可选） | P2 |
| `NAV-SVIN` | **只取** `dur`、`valid`、`active`，喂给基站倒计时 | 源码**不解** `meanX/Y/Z/meanAcc` | `svin_countdown()` | **本项目更强**：继续用现有 `meanX/Y/Z`+`meanAcc` 解析，此处不抄 | P0（保持现状） |
| `NAV-SVINFO` | `numCh`、`svid_i`、`elev_i`、`azim_i`、`cno_i` | 靠 `svid2gnssid(svid)` 反推星座；Gen8 起已废弃 | `gsv_data` | 不做（只认 NAV-SAT） | P2 |
| `NAV-RELPOSNED` | `version`、`relPosN/E/D`、`relPosHPN/E/D`、`accN/E/D`、`relPosLength`、`relPosHeading`、`accLength`、`accHeading`、`gnssFixOK`、`diffSoln`、`relPosValid`、`carrSoln`、`isMoving`、`refPosMiss`、`refObsMiss`、`relPosHeadingValid`、`relPosNormalized` | v0 **无长度/航向字段**，靠 `ned2vector()` 由 NED 推；`relPosHP` 按 mm 解析，总长 `= relPos + HP*1e-1`（cm） | `rel_pos_*` / `rel_pos_flags` | 基准站不使用（罗盘/定向场景再开） | P2 |
| `NAV-DAHEADING` | `version`、`relPosLength`、`relPosHeading`、`accLength`、`accHeading` | **v1 单位 cm，v2 单位 mm**（v2 `/10`） | 同上 | 不做 | P2 |
| `NAV-VELNED` | `gSpeed`、`heading` | `/100`（**cm/s**，与 PVT 的 mm/s 不同） | `speed` / `track` | 可选 | P2 |
| `NAV-PVAT` | `vehRoll`、`vehPitch`、`vehHeading` + 位置字段 | `hdg2yaw()`；`status` 由三个 valid 位拼成整数 | `imu_data` | 不做 | P2 |
| `HNR-PVT` | `iTOW`、`lat/lon`、`hMSL`、`hAcc/vAcc`、`gSpeed`、`headMot`、`gpsFix`、`DiffSoln` | 注意属性名是 **`DiffSoln`（大写 D）** | 同上 | 不做（高刷新率场景） | P2 |
| `MON-VER` | `swVersion`；`extension_01..09` | 解码后按前缀取 `FWVER=`→固件、`PROTVER=`/`PROTVER `→协议、`MOD=`→型号；再扫 `GPS/GLO/GAL/BDS/SBAS/IMES/QZSS/NAVIC` 生成支持星座串；型号 `00060000/00070000/…` → "6th/7th/… Gen" | `version_data`（5 键） | `sw/fw/rom/hw/gnss` | **P0**（补真机诊断信息） |
| `MON-SYS` | `bootType`、`cpuLoad(+Max)`、`memUsage(+Max)`、`ioUsage(+Max)`、`runTime`、`noticeCount`、`warnCount`、`errorCount`、`tempValue` | 原值 | `sysmon_data` | `load`/`temp`/`runtime` 三组即可 | P1 |
| `MON-COMMS` | `nPorts`、`portId_i`、`txUsage/txPeak/txBytes/txPending`、`rxUsage/rxPeak/rxBytes/rxPending` | 按端口号聚成 8 元组 | `comms_data[portId]` | 端口拥塞诊断（本项目的误帧率可对照） | P2 |
| `MON-SPAN` | `numRfBlocks`、`spectrum_i`、`span_i`、`res_i`、`center_i`、`pga_i` | 原值 | `spectrum_data` | 不做（频谱是桌面工具的事） | P2 |
| `RXM-RTCM` | `msgUsed`、`refStation` | `msgUsed>=1` → 差分在用 | `diff_corr` / `diff_station` | `diff_corr` / `station_id` | **P0** |
| `ACK-*` / `CFG-*` | `identity`、`clsID`、`msgID` | 只更新"待确认"状态，不写状态字典 | `update_pending()` | 沿用现有 `Channel.cache` 的 ACK 等待 | 保持现状 |

> 报文 ID 一律以 pyubx2 `UBX_MSGIDS` 为准，本文不硬编码（避免手册版本差异带来假事实）。

**表 2｜`quality`（GGA 口径）桥接表 —— PyGPSClient 只给文本，数字是我们自己的口径 `[推导]`**

| 场景 | `fixType` / `carrSoln` | PyGPSClient `fix` 文本 | 建议 `quality` | 说明 |
| --- | --- | --- | --- | --- |
| 无解 | 0 | NO FIX | 0 | 不能开工 |
| 仅时间 | 5 | TIME ONLY | 0 | 不能开工 |
| 2D / 3D 单点 | 2 / 3（`diffSoln=0`） | 2D / 3D | 1 | 单点，非差分 |
| 差分（SBAS/DGPS） | 3（`diffSoln=1`） | 3D | 2 | 米级 |
| 载波浮点 | `carrSoln=1` | RTK FLOAT | 5 | 不能开工 |
| 载波固定 | `carrSoln=2` | RTK FIXED | 4 | 可开工 |
| 航位推算 | 1 / 4 | DR / GNSS+DR | 6 | 不能开工 |

> **口径冲突需人工裁决**：本项目 N4 的 `_quality_from_pos_type()` 把 `SOL_FIXEDPOS(16)`、`SOL_FIXEDHEIGHT(34)` 也映射成 `4`，
> 与上表"只有载波固定才算 4"不一致。两种都"能用"，但意味着**不同机型对同一 `quality=4` 的物理含义不同**。
> 阶段 1 落地前应统一：要么把 N4 那两项改成 `2`（差分），要么在 `quality` 之外再加一个 `rtk` 布尔。
> 这条不改代码，先记录为设计决策点 `[待核]`。

**抄这张表时最容易错的 8 个点**

1. `NAV-PVT` 的 `lat/lon` **不要**再 `/1e7`——pyubx2 已转成度；`hMSL/height` 才 `/1000`。
2. `NAV-VELNED.gSpeed` 是 **cm/s**，`NAV-PVT.gSpeed` 是 **mm/s**，同一个名字两种量纲。
3. `lastCorrectionAge` 是**稀疏枚举**，不是秒数：`0→0、1→1、2→2、3→5、4→10、5→15、6→20、7→30、8→45、9→60、10→90、11→120`（s，完整表见 pyubx2 `ubxtypes_decodes.py::LASTCORRECTIONAGE`）；直接当秒用会把差分龄期看错。
4. `carrSoln` 覆盖 `fixType` 的规则（`+5`）只对 `NAV-PVT`/`NAV-STATUS` 成立，`NAV-SOL` 没有 `carrSoln`。
5. `NAV-RELPOSNED` v0 没有 `relPosLength`，必须由 NED 反算；`accN/E/D` 源码按 `*1e-2` 处理（见 §10 待核项）。
6. `NAV-DAHEADING` v1/v2 单位差 10 倍，按 `version` 分支。
7. `HNR-PVT` 的差分标志属性名是 `DiffSoln`（大写），与 `NAV-PVT.diffSoln` 拼写不同，`getattr` 会静默取不到。
8. `MON-VER` 扩展只读 `extension_01..09`（9 条）；`PROTVER=` 与 `PROTVER `（带空格）两种写法都要匹配。

### 6.5 NMEA 层：抄"用法"，不引 `pynmeagps` 做热路径

> 源码已克隆到 `E:\GitHub\pynmeagps`（v1.2.0 线，commit `f045f5a`，BSD-3-Clause，零依赖，
> `requires-python >=3.10`）。下面结论基于**源码 + 本机实测**（Python 3.13，5 组报文）。

**先分清标定阶段的两种 NMEA 用途**：①测量取平均（只要 GGA，字段见 `service.py::_gga_summary`）；
②现场看星/排障（GSV 星表、GSA 的 PDOP）。两者需求完全不同，不要用"要不要引库"一个问题打包。

**表 A｜标定测量真正消费的字段与现状**

| 字段 | 语句 | 项目现状 `[项目]` | 结论 |
| --- | --- | --- | --- |
| `quality` / `num_sats` / `hdop` / `height` / `geoid_sep` / `age` / `station_id` / `lat` / `lon` / `utc` | GGA | 全部已在 `_parse_gga`，`_gga_summary` 直接消费 | **不缺，别动** |
| `pdop` / `vdop`（唯一来源） | GSA | 已解析（`_parse_gsa`） | 够用 |
| 速度/航向、日期 | RMC/VTG | RMC 已有；VTG 缺 | 标定不需要 VTG |
| 星表（elev/azim/cno，跨句累积） | GSV | **缺**（`_PARSERS` 只有 GGA/RMC/GLL/GSA） | **唯一真缺口**，但它只服务"看星"，不参与取平均 |
| 版本/型号兜底 | TXT | 靠 `PQTMVERNO` / UBX `MON-VER`；TXT 无 | 可加，作为"两套都没有"时的兜底 |
| u-blox 私有定位/星 | `$PUBX,00/03` | 缺 | 可加，但 F9P 走 UBX `NAV-PVT/SAT` 更准，优先级低 |

**表 B｜`pynmeagps 1.2.0` 实测行为（本机跑出来的，不是文档抄的）**

| 用例 | 实测结果 | 对我们意味着什么 |
| --- | --- | --- |
| 标准 GGA（68 字符） | 全字段解析；`lat=48.1173` 已是**度**；`time` 变成 `datetime.time` | 语义与项目一致，只是键名不同（`numSV`/`alt`/`sep`/`diffAge`/`diffStation`） |
| GGA 空字段（`quality=0`,`numSV=00`,`alt/sep` 空） | 解析成功，但空字段返回 **`''`（空串）而不是 `None`** | **必须做 '' → None 适配**；否则 `num_sats > 0` 这类比较会 TypeError |
| 校验和故意错（`*00`） | 默认 `validate=1` **抛 `NMEAParseError`**（异常里带"期望校验和 77"） | 串口噪声下"每句一个异常"；用它就必须 `validate=0` 或逐句 try |
| `$PUBX,03`（字段组不完整） | **抛 `NMEATypeError: Incorrect type for attribute groupSV_grp`** | 强类型、不容错；厂商变体/半截句会直接炸，不如自研分支宽容 |
| `$PQTMVERNO,...` | `identity='PQTMVERNO'` 认得出，但**取不到任何字段属性** | 你项目 `parse_line` 的 `fields` 兜底反而更实用 |
| 83 字符 GGA | 照常解析（**没有 82 字符上限**） | 比项目宽松；但项目靠 82 上限判噪声，这一条是有意为之 |

**表 C｜三条路线对比**

| 方案 | 代价 | 收益 | 结论 |
| --- | --- | --- | --- |
| A 把 `proto/nmea.py` 换成 `pynmeagps` | Python 下限抬到 3.10；异常语义、`''` 适配、字段改名；与 `cors.py`/`rtcm.py`/`base.py` 的 `valid/error/raw` 契约全断 | 全标准句 + 组帧/POLL 能力 | **不做**（为 4 个低频语句动整条热路径，不划算） |
| B 只在标定页挂"第二解析器" | 依赖 + 两套口径并存（同一 GGA 两个来源，排障时先要判断谁对） | 多支持 VTG/ZDA/TXT | 不划算 |
| C 抄用法、自研补语句 | 约 100–150 行，零依赖，契约不变 | 星表 + 私有句，正好补缺口 | **推荐** |

**落地清单（阶段 1 的一部分，仍不写代码）**

1. `proto/nmea.py::_PARSERS` 增 `GSV`/`VTG`/`ZDA`/`TXT` 四个分支；GSV 单句只解析 4 个星槽（`svid/elv/az/cno`），**不在解析函数里做跨句状态**。
2. 新增 `calibration/sat_tracker.py`（纯状态机，无 IO）：键 `(gnss,svid)`，值 `(gnss,svid,elev,azim,cno,ts)`；`cno==0` 丢弃；`GN/GP` 下 `120≤svid≤158` 归 SBAS(gnss=1)；每次更新后清掉超过 **10 s** 未再出现的星；输出 `len()` 供页面"可见星数"。这一条整套逻辑直接对应 `nmea_handler.py::_process_GSV`。
3. `base.py::parse_line` 增 TXT 兜底：`HW`/`ROM CORE`/`EXT CORE`/`FWVER=`/`PROTVER=` 五种前缀 → 版本字段；只在 `PQTMVERNO`、`MON-VER` 都没拿到时启用。
4. 若要 `$PUBX`：只做 `PUBX,00`（定位）与 `PUBX,03`（星），svid 按 **Galileo −210 / BDS −32** 修正，且**只对 u-blox 型号启用**（避免其它模块误判）。
5. 验收（要真日志）：同一份现场日志喂新旧两套解析器——同一条 GGA 的 10 个字段值逐一相等；空字段仍是 `None` 而不是 `''`；坏校验句 `valid=False` 但 `fields` 保留；GSV 在 10 s 后自动缩表。

**什么时候才该引 `pynmeagps`（写死这三条，避免以后反复讨论）**

1. 项目 Python 下限抬到 **3.10**（现在声明 3.8+）；
2. 需要**生成** NMEA 下行命令（SET/POLL）给第三方设备，而不是只解析；
3. 需要 `userdefined` 机制解析"任意私有语句"（现在只有 Quectel/Unicore/u-blox 三家）。

三条都不成立时，`pynmeagps` 带来的净收益是负的——它把"永不抛异常、空值即 None、保留原始字段"这三条我们已经踩稳的契约，换成了"强类型、会抛异常、空值为空串"。

---

## 7. 风险清单（按严重度）

| # | 风险 | 说明 | 处置 |
| --- | --- | --- | --- |
| 1 | **Python 版本下限** | `pyubx2 1.4.1` 要 ≥3.10；本项目声明 3.8+ | 可选依赖 + 版本探测；或锁旧版并 `[待核]` 其 `requires-python` |
| 2 | **TTY 应答误判** | `TTYOK` 含 `"OK"` 子串——任何含 OK 的输出都会被当确认 | 本项目实现时改为"整行前缀匹配"（`OK\r\n` / `$R:\r\n`） |
| 3 | **配方无手册依据** | `setRTCMv3Formatting, 1234` 等参数语义 PyGPSClient 未注明 | 落地前逐条核官方手册，标注来源 |
| 4 | **layer 编号混用** | SET 用 1/2/4，GET 用 0/1/2/7 | 项目已命名两套常量（`LAYER_*` / `POLL_LAYER_*`）；新代码一律走常量，禁写字面值 |
| 5 | **GLONASS 编号** | 两种编号混用会造成"卫星数忽多忽少" | 统一在解析入口归一，页面只认 NMEA 编号 |
| 6 | **Quectel 多次重启** | LG 固件部分配置需重启两次才生效 | 沿用本项目"重连后重新下发"的重试逻辑，勿抄 PyGPSClient 的单次重试 |
| 7 | **串口独占** | 专家命令台与标定流程抢同一串口 | 命令台必须走 `driver_manager` 的租约（`calibration/lease.py` 已有） |
| 8 | **许可与署名** | BSD 代码摘入 GPL 项目 | 保留版权头；派生文件在文件头注明来源与版本（v1.8.1 / commit） |

---

## 8. 附录：可直接抄的常量与配方

### 8.1 值得原样保留的常量

```text
SAT_EXPIRY = 10                      # GSV 未再出现的卫星保留秒数
TKGN      = {GN:0, GP:0, GA:2, GB:3, BD:3, GQ:5, GL:6, GI:7}
TTYOK     = (OK, $R:, $R;, HWPLATFORM)
TTYERR    = (ERROR, $R?, FAIL, CAN'T FOUND DEVICE)
RTCMTYPES = {1002:5, 1006:5, 1010:5, 1077:1, 1087:1, 1097:1, 1127:1, 1230:1}
CARRSOLN  = {4:2, 7:2, 5:1, 8:1, 2:3, 6:4, 10:5}     # SBF Type → 载波解状态
SBF DNU   = -2e10；SBF 精度哨兵 = 65535 / 100
```

### 8.2 UBX preset 摘要（已核源码，可直接用于专家台测试）

| 描述 | 报文 | payload | mode（0=GET/1=SET/2=POLL） |
| --- | --- | --- | --- |
| 恢复出厂 | CFG-CFG | `1f1f0000000000001f1f000007` | 1 |
| 存到 Flash | CFG-CFG | `000000001f1f00000000000002` | 1 |
| 热启动 | CFG-RST | `00000000` | 1 |
| 冷启动 | CFG-RST | `ffff0000` | 1 |
| 停 GNSS | CFG-RST | `00000800` | 1 |
| USB 开 UBX 协议 | CFG-VALSET | `000100000100781001` | 1 |
| UART1 关 NMEA 协议 | CFG-VALSET | `000100000200741000` | 1 |
| UART1 波特率 115200 | CFG-VALSET | `000100000100524000c20100` | 1 |
| 回读 UART1/2 波特率 | CFG-VALGET | `000000000100524001005340` | 2 |
| 开 NAV PVT/SAT/DOP（UART1） | CFG-VALSET | `00010000070091200116009120013900912001` | 1 |

> payload 头部三字节固定为 `version(1) + layers(1) + transaction(1)`（上表均为 `00 01 00`），
> 之后是若干组 `keyID(u32 LE) + value`；`CFG-VALGET` 则是 `version + layer + position`，其后只跟 keyID。
> 抄用前建议在模拟器（`pyubxutils.UBXSimulator`）里过一遍，再上真机。

### 8.3 本项目可直接采用的 Septentrio 最小可用指令集

```text
SSSSSSSSSS                                     # 打断二进制流，进命令模式
setDataInOut, COM1, auto, RTCMv3+SBF           # 只出 RTCMv3 + SBF
setRTCMv3Formatting, 1234                      # [待核] 手册校验
setRTCMv3Output, COM1, RTCM1006+RTCM1013+RTCM1019+RTCM1020+RTCM1033+MSM7+RTCM1230
setRTCMv3Interval, MSM7+RTCM1230, 1
setRTCMv3Interval, RTCM1005|6+RTCM1013+RTCM1019+RTCM1020+RTCM1033, 5
setPVTMode, Static, all, auto                  # Survey-In 版
# 或：setStaticPosGeodetic, Geodetic1, <lat>,<lon>,<h> + setPVTMode, Static, , Geodetic1
eccf, Current, Boot                            # 保存
lstInternalFile, Identification                 # 版本 XML
```

---

## 9. 结论一句话

PyGPSClient 的正确用法是**当"协议字典"和"配方参考"读**，不是当可以整体移植的库：
命令层面本项目已经更细、更真机校验；解析层面它更全、更系统。
先补"状态解码 + Septentrio 配方"（阶段 1–2），专家命令台按现场需要再开（阶段 3），
这样既拿到它的信息密度，又不把它那套桌面工具的重依赖与线程模型搬进基准站服务。

---

## 10. 审核记录（2026-11-25 逐条对位）

审核方法：每条断言回到源头文件核对——PyGPSClient 源码、`E:\GitHub\pyubx2` 源码、本项目 `rtkserver/` 源码，
不看 README、不凭记忆。下表只列"核对过并改变了结论"的项与关键一致项。

| # | 断言 | 核对位置 | 结果 |
| --- | --- | --- | --- |
| 1 | 仓库为 v1.8.1 / `fc79ef4` | `git log` / `git describe` | 一致 |
| 2 | pyubx2 键库 1343 个 | `ubxtypes_configdb.py` 计数 `0x……` | 1343，一致 |
| 3 | preset 的 `msgmode` 是 `0=SET/1=POLL/2=GET` | `pyubx2/ubxtypes_core.py` | **写反了**：实为 `GET=0 / SET=1 / POLL=2`，已改（§3.7） |
| 4 | "单条 VALSET 上限 64 键" 标为 `[源码]` | PyGPSClient 全仓无此校验 | **归属错**：PyGPSClient 一次只发 1 键；64 是项目 `MAX_KEYS_PER_VALSET` 记录的模块限制，已改标注 |
| 5 | "以后加回读要按 0/1/2/7" | `ubx_keys.py` 已有 `POLL_LAYER_*` 四常量 | **结论过时**：项目早已分离两套编号，改为"已处理，仅作复核"；风险 #4 重写 |
| 6 | "UBX 应答只解 ACK / MON-VER / NAV-SVIN" | `ublox_zed_f9p.py::_valget_batched`（`VALGET_BATCH=12`） | **漏项**：还有 `CFG-VALGET` 键值回读，已改（§5） |
| 7 | `dynamic_config_frame` = legacy CFG 面板 | 该文件头注释 | **不准**：它是 UBX+NMEA **通用**动态配置（先 POLL 回读再生成表单），已改（§1） |
| 8 | `CFG_*INPROT` 是配方用到的键 | 全仓 grep `INPROT` → 0 命中 | **误列**：配方只写 `OUTPROT`，已改（§3.1） |
| 9 | LC 系列"Fixed 模式不落地坐标" | `config_fixed_quectel_lcseries` 与 `config_svin_...` 函数体 | 一致，并补上"两函数逐行相同、坐标参数未使用"作证据（§3.3） |
| 10 | Septentrio 查询命令含 `grg` | 全仓 grep `grg` → 0 命中 | **臆造**：仓内只有 `grc`/`gno`/`lcf, Current`/`help`/`esoc,...`，已替换（§3.5） |
| 11 | GLL 与 RMC 的 posMode 映射等价 | `globals.py::FIXLOOKUP` 只有 GLLA/GLLD/GLLE | **不成立**：GLL 无 F/R 键，已拆行（§4.2） |
| 12 | 精度分级在 `calibration/service.py` | `calibration/writer.py` | **文件错**：`ACCURACY_GRADE_*` 在 `writer.py`，已改（§4.2） |
| 13 | "4 厂商驱动" | `drivers/` 目录 | 说法不完整：4 厂商 + `passive` 兜底，已改（§5） |
| 14 | u-blox 配方用 1006 而非 1005 | `RTCMTYPES` 键值 | 一致（无 1005，含 1002/1006/1010+MSM7+1230） |
| 15 | §8.2 preset 十条 hex 与 mode | `init_presets.py` 逐字符对照 | 一致（含 `CFG-VALGET` 那条 mode=2 即 POLL，正好印证第 3 条） |
| 16 | `SAT_EXPIRY=10`、`TKGN`、`TTYOK/TTYERR`、`CARRSOLN`、SBF `DNU=-2e10` / 65535 | `globals.py` / `sbf_handler.py` | 一致 |
| 17 | pyubx2 要求 Python ≥3.10 | `E:\GitHub\pyubx2\pyproject.toml` | 一致（项目 3.8+ 的冲突结论成立） |
| 18 | PyGPSClient 基站配方覆盖"6 类机型" | `serverconfig_dialog.py::RECVTYPES` 共 7 个常量 | **数错**：7 类机型 × 3 动作 = 21 组，已改（§5） |
| 19 | 命令流"send_to_device → outqueue" | `app.py::send_to_device` | 机制缺失：实为 `gnss_outqueue` + `after(pause + interval*i)` 分期入队，已补（§2.2） |
| 20 | "N4 已有同类 postype 映射" | `unicore_n4.py::_quality_from_pos_type` | 方向相反（N4 `sol_status` → GGA `quality`），不是同一件事，已改（§4.2） |
| 21 | §6.4 字段映射表 | `ubx_handler.py` 全文逐函数 + `proto/nmea.py::_parse_*` 键名 | 新增；字段名与换算全部取自源码，未引用任何厂商手册；`quality` 数字部分明确标 `[推导]` |
| 22 | §6.5 `pynmeagps` 评估 | `E:\GitHub\pynmeagps` 源码 + 本机 5 组报文实测（Python 3.13） | 新增；空字段返回空串、坏校验抛异常、PQTM 取不到字段、无 82 上限，均为实测结果而非推测 |

**仍然待核（2 条，不进方案假设）**

1. `setRTCMv3Formatting, 1234` 的参数位定义 —— PyGPSClient 只发不解释，必须查 Septentrio 手册。
2. `NAV-RELPOSNED.accN/accE/accD` 的原始单位 —— 源码用 `*1e-2`（视作 cm），与 u-blox 接口文档的常见口径需对齐后再落地。

> 22 条核对项里（#21、#22 是新增内容，不计入纠错）：**事实错误 4 条**（#3 模式编号写反、#10 臆造 `grg`、#12 精度分级归错文件、#18 机型数量数错），
> **归属或覆盖度不准 7 条**（#4、#5、#6、#8、#11、#13、#20），其余为机制补充（#19）与表述收敛。
> 方案结构、三阶段路线与厂商配方结论均未受影响。
