# LC29H(BS) 驱动命令 vs 官方协议文档 —— 逐条比对清单

> 对象：`rtkserver/calibration/drivers/quectel_lc29hbs.py`（1098 行）
> 参照：①《LC29H (BS) GNSS Protocol Specification》V1.1（2023-05-18，27 页，英文）
> 　　　②《LC29H (BS) GNSS 协议规范》V1.0（2023-12-20 受控版本，27 页，中文）
> 方式：只读。**本轮未修改任何代码**，只出清单。
> 结论口径：`已确认`＝文档原文或代码原文可直接复核；`决策项`＝文档之间互相矛盾、需实测定口径；`风险`＝不违反文档但有实际后果。

---

## 0 一页结论

1. **命令覆盖：13/13，没有遗漏命令**。文档全部 PQTM 命令（7 条）与 PAIR 命令（7 条 + PAIR001 应答）驱动都有对应实现，没有"文档里有、驱动里没有"的命令。
2. **7 处可校验的校验和全部与文档示例逐字一致**（`58 / 26 / 3E / 38 / 3A / 5A / 13`）。
3. **真正需要处理的只有 3 条**：
   - **A1** `PQTMCFGSVIN` 第二个字段的单位：中文文档写"最少定位次数"，英文文档写 **Second**，驱动按"次数"实现且写进了界面文案。两份官方文档本身冲突，必须先定口径（§7 给了实测判定法）。
   - **A3** `reboot()` 的注释与实现自相矛盾，且注释提到的 `PQTMHOT` 在两份文档里都不存在。
   - **B1** `PQTMEPE`（模块自报的定位误差 N/E/D/2D/3D）能配速率、**但从不解析**，等于白开。
4. 另有 6 条表述/引用错误（A2、A4–A8）、7 条遗漏项（B2–B8）、8 条合规但存在后果的风险项（C1–C8）。
5. **已核对无误 12 条**（§6），包括 MSM 档位、波特率十档、PAIR 结果码、表 5 判读等。

---

## 1 比对范围与依据

| 材料 | 范围 |
|---|---|
| 驱动全文 | `rtkserver/calibration/drivers/quectel_lc29hbs.py` 1–1098 行 |
| 基类相关段 | `drivers/base.py`：`parse_svin_status`(223–276)、`request`(1280–1308)、`ERROR_TEXT`(196–205)、cache 写入(760–772) |
| 英文文档 | V1.1 全文 27 页：§1、§2.1、§2.2.1–2.2.7、§2.3.1–2.3.8、§3 表 5、§4 附录 A |
| 中文文档 | V1.0 全文 27 页：同章节结构（两版目录一致） |
| 流程侧传导 | `writer.py` 中用到 `count` / `obs` 的判定与超时（100–120、1868–1973、2043、4719–4754） |

判定方法：文档每条命令的**字段数、字段顺序、取值范围、应答格式、备注（NOTE）**逐项对照驱动的命令模板与解析索引；不带"看起来像"的经验判断。

---

## 2 命令覆盖矩阵（13 条，逐条）

| # | 文档命令 | 章节 | 驱动实现 | 代码位置 | 结论 |
|---|---|---|---|---|---|
| 1 | `PQTMCFGSVIN` Set/Get | §2.2.1 | `get_svin` / `set_svin` / `set_fixed` / `disable_svin` | 62–67、460–586 | 字段数与顺序正确；**单位语义见 A1** |
| 2 | `PQTMSAVEPAR` | §2.2.2 | `save` | 93、954–958 | 一致（无参数，`*5A` 正确） |
| 3 | `PQTMRESTOREPAR` | §2.2.3 | `factory_reset` | 94、971–1001 | 一致（`*13` 正确）；**重启表述见 A3** |
| 4 | `PQTMVERNO` | §2.2.4 | `identify` | 59、311–336 | 一致（`*58`；取"版本串/日期/时间"三段正确） |
| 5 | `PQTMCFGMSGRATE` Set/Get | §2.2.5 | `msg_rate_ver` / `get_msg_rate_ver` / `rate_svin` / `rate_epe` | 70–78、838–895 | 一致（必须带 `<MsgVer>`，与文档一致）；**rate=0 在批量路径被拒 → A8** |
| 6 | `PQTMEPE`（输出） | §2.2.6 | 只有速率开关，**无解析** | 78、869 | **遗漏 → B1** |
| 7 | `PQTMSVINSTATUS`（输出） | §2.2.7 | 基类 `parse_svin_status` + `cache['svin']` | base 223–276、770；驱动 588–598 | 字段索引与文档一致（`Valid`=state、`Obs`、`CfgDur`、`MeanX/Y/Z`、`MeanAcc`）；**单位见 A1** |
| 8 | `PAIR001`（应答） | §2.3.1 | `request()` 覆写 + `parse_line` | 255–308、1018–1030 | 按 `CommandID` 过滤正确（不会把 ACK 当查询值）；**`Result=1` 处理见 B3** |
| 9 | `PAIR432` RTCM 模式 | §2.3.2 | `rtcm_mode` | 81、664–692 | 一致（-1/0/1 三值） |
| 10 | `PAIR433` 查模式 | §2.3.3 | `get_rtcm_mode` | 82、711–727 | 一致（`*3E`；`-1` 也能解析） |
| 11 | `PAIR434` 1005 开关 | §2.3.4 | `ant_pnt` / `_set_coord_msg` | 83、815–835 | 一致（0/1 两态，无速率） |
| 12 | `PAIR435` 查 1005 | §2.3.5 | `get_ant_pnt` / `_get_coord_msg` | 84、794–813 | 一致（`*38`；`fields=[名字, 值]` 形状与流程层约定一致） |
| 13 | `PAIR436` 星历开关 | §2.3.6 | `ephemeris` | 85、684 | 一致 |
| 14 | `PAIR437` 查星历 | §2.3.7 | `get_ephemeris` | 86、723–725 | 一致（`*3A`）；**`info()` 未读它 → B6** |
| 15 | `PAIR864` 改波特率 | §2.3.8 | `set_baud` | 90、928–951 | 一致（`PortType=0, PortIndex=0`；十档） |

> 说明：文档里没有 `PQTMCFGRCVRMODE`、没有 `PQTMSN`、没有 `PQTMSRR`、没有 `PQTMHOT`、没有 1033 天线信息命令、没有星座开关命令。驱动对这些的"不支持"处理（`set_mode` 空操作、`detect` 用版本串、`reboot` 返回 False、`set_antenna_info` 拒绝、`MSM_CONSTELLATIONS=()`）与文档事实一致 —— 见 §6 D11。

---

## 3 A 类：与文档冲突 / 注释表述错误

### A1（决策项）`PQTMCFGSVIN` 第二字段：秒 还是 次数 —— 两份官方文档不一致

| 项 | 英文 V1.1 §2.2.1 | 中文 V1.0 §2.2.1（p9/27） |
|---|---|---|
| 字段名 | `<MinDur>` | `<CFG_CNT>` |
| 单位栏 | **Second** | **`-`（无单位）** |
| 描述 | "Survey-in minimum duration." | "测量模式下**最少定位次数**。" |
| 范围/默认 | 0–86400 / 43200 | 0~86400 / 43200 |
| 对应状态字段 | `<Obs>` 次数、`<CfgDur>`"通过 `<MinDur>` 配置的时长" | `<CurrentCNT>` 当前观测量、`<CFG_CNT>` 配置的最少定位次数 |

驱动的实现（`quectel_lc29hbs.py`）：

- `:63` `# Mode=1 测量模式：CFG_CNT=最少定位次数`
- `:64` `'set_svin': 'PQTMCFGSVIN,W,1,{count},{acc},0,0,0'`
- `:538` "`count` 是**最少定位次数**（不是秒）—— 1Hz 下 43200 次约等于 12 小时"
- `:586` 界面文案 `f'已启动 Survey-in（{n} 次 / 精度 {a:.1f} m）'`
- `base.py:250-252` "…是**次数**，不是秒。字段名里的 Dur 是厂家历史包袱，按秒算超时会得出'已配 3600 秒'的错误结论（基站模式 1 Hz 时才恰好等价）"
- `base.py:227` 注释引"§2.3.23"——**LC29HBS 文档里没有 §2.3.23**（那是 LG290P 的章节号，本机 `docs` 里 LG290P 驱动同样引它）

**判断**：这不是"驱动写错"这么简单，是**两份官方文档对同一字段给了不同语义**。驱动选了中文版口径，理由是它与 `<Obs>`（次数）配对更自洽；但英文版明确写 Second，且 `<CfgDur>`（Duration）与 `<Obs>`（Observations）**两个字段并存**，说明 V1.1 的意图是"时长=秒、观测=次数"。

**后果（不写代码也能说清的量）**：当前所有档位（`writer.py:101-105` 600/1800/3600）与超时（`:1966-1967` `count*3` 秒、`:1919-1929` `obs/count` 进度）都是按"1 Hz 时次数=秒"这个巧合成立的。一旦模块定位率不是 1 Hz（例如 5 Hz 输出），"次数"解释会提前 5 倍完成、"秒"解释不会，两者的完成时刻相差 5 倍。**判据本身（`Valid==2`）由模块自己给，谁的语义都不会让结果错，但进度、超时、界面文案会错**。

→ 定口径的方法见 §7.1（真机 2 分钟试验，不下发新代码）。

### A2（已确认）`<Rate>` 被文案写成 "Hz"，文档是"每 N 次定位输出一次"

- 文档 §2.2.5：`N = Output once per every N position fix(es)`；`0 = Not output`；Table 4：两条语句均为 1–20。
- 驱动 `:624`：`f'已打开收敛状态输出（$PQTMSVINSTATUS {value} Hz），…'`
- 驱动 `:870` docstring 却写对了："`rate` 取值 1~20，0 表示关闭"。

→ `rate=2` 的真实含义是"每 2 次定位播一次"（频率减半），不是"2 Hz"，方向正好相反。界面文案会误导现场。

### A3（已确认）重启语义：注释与实现矛盾，且引用了文档里不存在的命令

两处：

**(a) `reboot()` `:960-969`**
```
"""LC29H(BS) 没有 PQTMSRR（那是 LG290P 的），用热启动代替。
   `PQTMHOT` 会重启 GNSS 引擎但**不断串口**，对"让新配置生效"足够…"""
return False, ('…没有 PQTMSRR 软重启命令…'), {'error': 'no reboot command'}
```
- 函数体**没有发任何命令**，直接返回不支持 —— 行为正确（两份文档的命令表里确实没有 `PQTMHOT`/`PQTMSRR`）。
- 但注释宣称"用热启动代替"，会让后来人去找一条**不存在的命令**。这是典型的"注释比代码乐观"。

**(b) `factory_reset()` `:972`、`:997-999`**
- 驱动："**必须断电才生效**"。
- 文档英文 §2.2.3："**Reset the module after executing this command**"；中文："该命令**重启后生效**"。
- 文档只说"要复位"，没说"必须断电"。"断电重插"是 2026-11-13 的 COM10 实测结论（下发后 mode/坐标/RTCM 全未变），属**实测推断**，不应写成文档原文。当前文案把两者混在一起，后续排查时无法区分"文档要求"和"我们实测到的"。

**附带**：`:585` `note = '' if self.RESTART_REQUIRED else '（本型号无软重启命令，配置即时生效）'` —— "配置即时生效"在文档里**没有依据**（§2.2.1 未说明生效时机），也是实测推断。

### A4（已确认）文件头版本日期错：`2022-08-31` 是固件编译日期，不是文档发布日

- 驱动 `:4-5`："命令来源：《LC29H (BS) GNSS 协议规范》（Rev. LC29H(BS)_Protocol_Specification_V1.0，**2022-08-31**）"
- 英文 V1.1 的 Revision History（p3）：`-` 2022-09-19 Creation；**`1.0` 2022-11-25 First official release**；`1.1` 2023-05-18。
- `2022/08/31 15:22:59` 是 §2.2.4 `PQTMVERNO` **示例里的固件编译时间**（`$PQTMVERNO,LC29HBSNR01A01S,2022/08/31,15:22:59*27`）。

→ 驱动把示例里的固件日期当成了文档版本日期；而且引的是 V1.0，实际还有 V1.1（2023-05-18，新增 4 条命令）。

### A5（已确认）表号引用错：`表 7` 应为 `表 4`

- `:149` `# 本型号能配速率的语句（§2.2.5 表 7），其它一律不支持`
- `:171` `# （\`W,GGA,1,1\` 则是实打实的 \`ERROR,1\`：这个型号只认表 7 里的两句话。）`
- 文档目录：**Table 4 = Supported Messages**（`$PQTMSVINSTATUS` 1–20、`$PQTMEPE` 1–20）；**Table 7 = Special Characters**（附录 B）。

### A6（已确认）`base.py` 引用错章节：`§2.3.23` 不属于本型号文档

- `base.py:227`："字段顺序见官方《GNSS 协议规范》§2.3.23"
- `base.py:250`："官方协议规范 §2.3.23：`<CfgDur>` 的说明是…"
- LC29H(BS)：§2.2.7 才是 `PQTMSVINSTATUS`；§2.3.23 是 LG290P 的编号。基类是共用代码，但注释会让人在 LC29HBS 文档里翻不到。

### A7（已确认）`Mode=0` 被判成 `rover`，与文档和驱动自身矛盾

- 文档 §2.2.1：`<Mode>` `0 = Disable`（禁用），`1 = Survey-in`，`2 = Fixed`。全文**没有"流动站"概念**（模块是单基站）。
- 驱动 `:1079-1081`：`if mode == 'disabled': return 'rover'`
- 而驱动 `:424-425` 明确拒绝 rover："是单基站模块，不支持流动站模式"；`:440-442` 又说"当前是 disabled / survey_in 都算已经是基站侧"。

→ 同一个"disabled"，`set_mode` 说"无需切换"，`_role_from_svin` 说"是 rover"。`get_mode()` 在出厂态（Mode=0）会返回 `role='rover'`，页面/诊断可能显示"流动站"，与事实相反。

### A8（已确认）`config_messages` 拒绝 `rate=0`，同一个驱动出现两套口径

- 文档：`0 = Not output` 是合法值。
- `:648` `if not (RATE_RANGE[0] <= value <= RATE_RANGE[1])` → `0` 落进"out of range"，批量配置**无法关闭**输出。
- `:886` `if value != 0 and not (…)` → 单条配置**允许 0**。

→ 同一个 `<Rate>` 参数，两条代码路径口径不同；批量关输出会失败。

---

## 4 B 类：遗漏（文档有、驱动没做）

### B1（重点）`PQTMEPE` 只配速率，不解析、不缓存、无人消费

- 文档 §2.2.6：`$PQTMEPE,<MsgVer>,<EPE_North>,<EPE_East>,<EPE_Down>,<EPE_2D>,<EPE_3D>`，`MsgVer` 恒为 2，单位米。这是模块自己算好的**定位误差估计**。
- 驱动：`rate_epe`（`:78`）能下发速率，`MSG_VER['PQTMEPE']=2` 也正确；
- 但 `parse_line`（`:1004-1047`）只处理 `PAIR001` 与 `PAIR433/435/437`，其余交给基类；基类只认 `GGA/RMC/GLL/GSA/SVINSTATUS/VER`（`base.py:279-323`）。**全库 grep `PQTMEPE` 只有速率与注释，没有任何解析或取用**（`cache` 里也没有 `epe` 键）。

→ 对"标定取值"这件事，EPE 是**现成的质量判据**：现场可以直接看到"模块自认为水平/垂直误差多少"，与采集器的 σ 互为校验。现在这条数据被完整丢弃。

### B2（风险）能力位没有按固件版本降级：V1.1 才新增的四条命令被无条件声明为可用

- 英文 V1.1 的 Revision History 明写：`PQTMCFGMSGRATE`、`PQTMEPE`、`PQTMSVINSTATUS`、`PAIR864` **是 V1.1（2023-05-18）才加入文档的**。
- 而文档 §2.2.4 的示例固件是 `LC29HBSNR01A01S`（编译日期 2022/08/31）—— 早于这四条命令进文档的时间。
- 驱动 `CAPS['svin_has_status']=True` 是**无条件**的（`:131`），而 `writer._step_svin_cfg()` 在 `svin_has_status=True` 时把"打开状态输出失败"当**致命错误**（`:1826` 附近、驱动 `:609-613` 注释也这么写）。

→ 如果现场那块模块是早期固件，`PQTMCFGMSGRATE` 会回 `ERROR` 或 `PAIR001,864/…,3`（不支持），整条"自收敛"链路会在参数已写进模块之后被判死。**驱动没有"查版本 → 降级能力位"这一步**。这是文档版本历史直接推出来的风险，不是猜测。

### B3（风险）`PAIR001` 的 `Result=1`（处理中）被当成成功返回

- 文档 §2.3.1：`1 = Command is being processed. Please wait for the result.`
- 驱动 `:302-305`：`if code == 1: return True, f'{raw}（模块报告"处理中"）'`
- 调用方 `config_rtcm`（`:776-782`）拿到 `ok=True` 后**立刻 `save()` 写 NVM**。

→ 模块说"还在处理"时就把当前值存进 NVM，可能存的是**改之前**的档位。文档明确要求"等待结果"，驱动选择"先当成功"。

### B4（风险）`reboot_required` / `needs_power_cycle` 没有任何消费方

- 文档 §2.3.8 NOTE 1：改完波特率**必须重启**；§2.2.3：`PQTMRESTOREPAR` 后**要复位**。
- 驱动 `:948` 置 `data['reboot_required']=True`；`:995` 置 `payload['needs_power_cycle']=True`。
- 全库 grep：这两个键**只在 3 个驱动里被写入**（lc29hbs / lg290p / unicore），`writer.py`、`service.py`、前端**零读取**。`writer.py:2715` 调 `factory_reset()` 只取 `ok/message/data`，`needs_power_cycle` 没进 `result`、没上界面。

→ "改完要重启/要断电"这条文档要求，在流程上**没有落地**：用户不会被告知，下一次连不上时也无从判断是波特率改了没生效。

### B5（风险）覆盖文档默认值，且无记录、无恢复路径

- 文档 §2.2.1 NOTE（英文 p10）："If none of the settings has been overwritten by a user command, you can use the get command to review the default configuration. **If the user overwrites the default configuration and you need to determine the default values, please contact Quectel Technical Support**."
- 驱动会主动覆盖：
  - `set_fixed` `:66`：`W,2,**0,0**,{x},{y},{z}` → 把 `<3D_AccLimit>` 写成 0，而文档 0 的含义是 **"there is no limit"**（不是"恢复默认"）；
  - `disable_svin` `:67`：`W,0,**0,0**,0,0,0` → `MinDur`/`AccLimit` 一起归零。
- 驱动里没有任何"这一步会永久改掉出厂默认、且读不回来"的提示，也没有"恢复 43200/15.0"的路径（`PQTMRESTOREPAR` 又要断电才生效）。

→ 实际后果：一块被本项目改过 `Mode=2` 的模块，若之后有人只用 QGNSS 把 Mode 改回 1（Survey-in），拿到的是 `MinDur=0 / AccLimit=0` → **立即"收敛"、精度门不设防**。这正是"看起来在收敛、其实没收敛"的经典坑。

### B6（小）`info()` 漏读 `PAIR437`（星历开关）

- `:370-380` 读了 `PAIR433`（模式）与 `PAIR435`（1005），没读 `PAIR437`；
- 而 `get_rtcm_output()`（`:723-725`）读了。
- 文档 §2.3.6/§2.3.7 是成对的 Set/Get 三件套之一。

→ 诊断页/`info()` 输出里缺"星历开关"这一项，三件套只显示两件。

### B7（小）`set_rtcm_output()` 在全库没有调用点；星历默认关

- `:664-692` 定义了三件套一次配好（`ephemeris=False` 默认）；
- grep `set_rtcm_output(` 在 `rtkserver` 内**只有定义、无调用**（LC29HBS 这条链路实际用的是 `config_rtcm` + `set_message_rate('RTCM3-1005')`）。

→ 文档表 5 里 1019/1020/1042/1044/1046（星历）是可选输出，驱动有开关但流程没入口；"要不要给流动站播星历"这个决定目前没有落点。

### B8（提示）表 5 的两个前置条件没有暴露到上层

- 文档 §3 NOTE 1："`PAIR432` 只有在**对应星座启用**时才使能 MSM（1074/1077/…/1127）"；
- 文档里**没有星座开关命令**（驱动 `MSM_CONSTELLATIONS=()` 注释已说明），但"星座未启用 → MSM 不播"这个前提**没有出现在能力矩阵或界面**；
- 表 5 **没有 1230**（GLONASS 码相位偏差），也没有 1006/1033。这会让部分流动站在 GLONASS 上难以固定 —— 这是模块限制，不是驱动错，但项目作为基准站对外播发时，能力矩阵里应有这条声明。

---

## 5 C 类：与文档一致，但实现有实际后果

| 编号 | 位置 | 现象 | 后果 |
|---|---|---|---|
| C1 | `:526` | `set_fixed_ecef` 回读容差 **0.01 m（1 cm）** | 文档 ECEF 给到 4 位小数（0.1 mm）。1 cm 的写入偏差查不出来，而现场问题正是 4 cm 级 —— 用 1 cm 的门去验 4 cm 的错，等于不验 |
| C2 | `:67`、`:66` | `disable_svin` / `set_fixed` 把 `MinDur`、`AccLimit` 写 0 | 见 B5：`AccLimit=0` 是"无限制"，会被永久写进 NVM |
| C3 | `:556-559` | `count<=0` 直接拒绝 | 文档 Range 0–86400 含 0；驱动比文档严。属于保守选择，但要在注释里标"本驱动不接受 0"，否则后来人会以为是文档行为 |
| C4 | `store.py:330-336` vs 驱动 `:119-137` | 种子能力矩阵 `lc29hbs` 写的是 `set_mode=True, ant_info=True, ant_delta=True`，驱动 CAPS 是**三个全 False** | `save_profile()` 只在连上硬件后覆盖；**未连硬件时页面按错的能力矩阵渲染**（会以为能写 1033、能切模式） |
| C5 | `:746` | `read_rtcm_config`：`msm = {0:4, 1:7}.get(mode)`，`mode=-1`（禁用）得到 `msm_type=None` | 上层把"已关闭"读成"未知档位"，备份/还原时容易误判 |
| C6 | `store.py:333` | 种子 `match_prefix='LC29H'`，驱动是 `'LC29HB'` | 种子会误认 LC29H(AA)（驱动 `:332-334` 专门排除的就是它） |
| C7 | `:928` | `set_baud(self, baud, port=None)` 的 `port` 参数**被静默丢弃**（`PAIR864,0,0,{baud}` 写死 UART1） | 文档目前只有 `PortType=0/PortIndex=0`，行为正确；但与同文件里 `config_survey_in(distance=…)` 的"记 `ignored` 并如实上报"处理不一致 —— 一个说清、一个不说 |
| C8 | `:794-813` | 1005 的"速率"用 `PAIR435` 的 0/1 冒充，`fields=[名字,"0"/"1"]` | 备份/还原侧若把 `rate=1` 当"每 1 次定位播一次"恰好对；但 `rate=0` 是"关闭"，与"未配置"在语义上分不开 |

---

## 6 D 类：已核对无误（可以放心的部分）

| # | 项 | 依据 |
|---|---|---|
| D1 | 13 条命令全覆盖，无"文档有、驱动没有"的命令 | 两份文档目录 + 全文 |
| D2 | 7 个校验和逐字一致：`identify=58`、`get_svin=26`、`get_rtcm_mode=3E`、`get_ant_pnt=38`、`get_ephemeris=3A`、`save=5A`、`factory_reset=13` | 文档每条命令的 Example 段 |
| D3 | 波特率十档 `4800/9600/19200/38400/57600/115200/230400/460800/921600/3000000` 与 §2.3.8 完全一致；`DEFAULT_BAUD=115200` 与"默认 115200 bps"一致 | §2.3.8 参数表 + 标题句 |
| D4 | `MSG_VER`：`PQTMSVINSTATUS=1`、`PQTMEPE=2`，与"此版本始终为 1/2"一致 | §2.2.7、§2.2.6 |
| D5 | `RATE_RANGE=(1,20)` 与表 4 两行完全一致 | §2.2.5 表 4 |
| D6 | `PAIR432` 三值 `-1/0/1`、`PAIR001` 结果码 `0–5` 语义逐条一致（含"3=该命令不支持"） | §2.3.1、§2.3.2 |
| D7 | 表 5 判读正确：只有 `1005` + `1019/1020/1042/1044/1046` + MSM4/MSM7，**没有 1006/1033/1230**。因此 `COORD_MSG_UNSUPPORTED=('RTCM3-1006',)`、`ant_info=False`、`ant_delta=False` 三个结论都成立 | §3 表 5 全文 |
| D8 | `Mode=2` 写 ECEF 必须是 **ARP**：与 §2.2.1 "ARP position is given in ECEF" + 表 5 1005 "Stationary RTK Reference Station ARP" 一致 | §2.2.1、表 5 |
| D9 | `get_svin_config` 字段索引正确：`request()` 已剥掉语句名与 `OK`（`base.py:1305-1307`），剩下正好 6 段 `Mode/MinDur/AccLimit/X/Y/Z`，索引 0–5 对上 | 驱动 470–484 + base 1304–1308 |
| D10 | 小数格式一致：`set_fixed` 用 `.4f`（示例 `-2472446.4619`）、`set_svin` 的 `acc` 用 `.1f`（示例 `0.0`） | §2.2.1 Example |
| D11 | "没有 SN / 没有 RCVRMODE / 没有软重启"三个判断正确：`detect` 用版本串前缀、`set_mode` 对 base 空操作、`reboot` 返回 False，都是文档约束下唯一可行的做法 | 全文无 `PQTMSN`/`PQTMCFGRCVRMODE`/`PQTMSRR`/`PQTMHOT` |
| D12 | `PAIR433` 的"ACK 先于数据"顺序已被正确处理：`request()` 覆写按 `CommandID` 过滤，不会把 `$PAIR001,433,0` 当成查询值 | 文档 §2.3.3 示例顺序（`$PAIR433*3E` → `$PAIR001,433,0*3F` → `$PAIR433,-1*0E`） |

---

## 7 两份文档互相矛盾的地方（必须先定口径）

### 7.1 `PQTMCFGSVIN` 第二字段（唯一影响行为的矛盾）

摘要见 A1。**真机判定法（不改代码，2 分钟）**：

1. 下发 `$PQTMCFGSVIN,W,1,60,3.0,0,0,0`（把最小"时长/次数"配成 60）；
2. 打开 `$PQTMSVINSTATUS` 输出（`PQTMCFGMSGRATE,W,PQTMSVINSTATUS,1,1`）；
3. 记下发时刻 `t0`，等 `$PQTMSVINSTATUS` 里 `<Valid>` 从 1 变 2，记 `t1`；同时读该帧的 `<Obs>`（英文版）/`<CurrentCNT>`（中文版）。
   - `t1 - t0 ≈ 60 s` 且届时 `Obs ≈ 60` → **1 Hz 下两种解释等价**，当前实现无实际偏差（但文案仍要选一边）；
   - `t1 - t0 ≈ 60 s` 而 `Obs ≫ 60`（如 300）→ 模块按**秒**解释，`obs/count` 进度与 `obs>=count` 判据都要改成时间判据；
   - `t1 - t0 ≈ 60/Hz`（如 5 Hz 时 12 s）→ 模块按**次数**解释，中文版正确，英文版单位栏是写错的。

> 关键：`<Valid>=2` 是模块自己给的，无论哪种解释**最终结果都不会错**；错的只是进度百分比、超时上限、以及界面上的"次"。

### 7.2 其余字段命名差异（不影响行为，但影响注释可读性）

| 字段位置 | 英文 V1.1 | 中文 V1.0 | 驱动用哪个 |
|---|---|---|---|
| `PQTMCFGSVIN` 第 2 段 | `<MinDur>`（Second） | `<CFG_CNT>`（次数，单位 `-`） | 中文版（`count`） |
| `PQTMSVINSTATUS` 第 6 段 | `<Obs>` | `<CurrentCNT>` | 英文版语义（obs） |
| `PQTMSVINSTATUS` 第 7 段 | `<CfgDur>`（时长） | `<CFG_CNT>`（次数） | 中文版（`cfg_count`） |
| 其余 12 条命令 | 完全一致（含示例校验和） | 完全一致 | — |

驱动的 `parse_line` / `parse_svin_status` 按**位置索引**取字段（不是按名字），所以两种命名都能解析 —— 这一点实现是稳的。

### 7.3 文档版本本身的时间差

- 中文 V1.0：文档创建 2023-09-28、受控版本 2023-12-20；
- 英文 V1.1：2023-05-18 发布，且明说"新增 CFGMSGRATE / EPE / SVINSTATUS / PAIR864"；
- 结果是**中文 V1.0 日期更晚，内容却仍沿用"次数"口径**。谁对谁错，只能靠 §7.1 的实测。

---

## 8 建议的处理顺序（全部"不改代码"前提下可先做的事）

1. **先做 §7.1 的真机判定**（一条命令 + 看两帧），把"秒/次数"钉死。这是唯一会改变行为的矛盾项。
2. **B2 的能力位降级**：先抓一次 `PQTMVERNO` 的版本串（本项目已有 `identify`），确认现场模块是否支持 V1.1 新增的四条命令；不支持就把 `svin_has_status` 降为 False（否则自收敛会"参数写进去之后才失败"）。
3. **B1 的 EPE**：决定是否要"用模块自报误差做交叉校验"。若要，它比任何离线滤波都便宜（模块已经算好了）。
4. **A3 / A4 / A5 / A6 四处注释修正**：纯文案，零功能风险，但会直接影响下一次排查方向（尤其 `PQTMHOT` 这种不存在的命令）。
5. **B3 / B4 两条流程缺口**：`PAIR001=1` 与"改波特率要重启"目前都没落地，属"命令发了、语义没执行完"。
6. **B5 / C2 的默认值覆盖**：建议在所有 `Mode=2` 写入路径上保留 `<MinDur>`/`<AccLimit>` 的原值，而不是写 0；文档没有禁止这样做。

---

## 9 附：文档 ↔ 代码 证据索引

| 结论 | 文档证据 | 代码证据 |
|---|---|---|
| 单位矛盾 A1 | 英文 §2.2.1 参数表 `<MinDur>` Unit=Second；中文 §2.2.1（p9/27）`<CFG_CNT>` 单位 `-`、描述"最少定位次数" | `quectel_lc29hbs.py:63,64,538,586`；`base.py:250-252` |
| 版本日期 A4 | 英文 V1.1 p3 Revision History；§2.2.4 示例 `2022/08/31` | `:4-5` |
| 表号 A5 | 表 4 = Supported Messages；表 7 = Special Characters | `:149,171` |
| 重启语义 A3 | 英文 §2.2.3 "Reset the module after executing this command"；中文"该命令重启后生效" | `:960-969,972,997-999` |
| EPE 遗漏 B1 | §2.2.6 六字段格式 | 全库无 `$PQTMEPE` 解析；`parse_line:1004-1047` |
| 能力位 B2 | V1.1 Revision History 新增四条命令；§2.2.4 示例固件 2022/08 | `:131` `svin_has_status: True`；`writer.py:1826` |
| PAIR001=1 B3 | §2.3.1 "Please wait for the result" | `:302-305`、`:776-782` |
| 重启未落地 B4 | §2.3.8 NOTE 1、§2.2.3 | `:948,995`；全库无读取方；`writer.py:2715` |
| 默认值覆盖 B5 | §2.2.1 NOTE（英文 p10） | `:66,67` |
| 种子能力矩阵 C4 | — | `store.py:330-336` vs `:119-137` |
| 表 5 判读 D7 | §3 表 5 + NOTE 1/2/3 | `:159-161,119-137` |

---

*本清单只做"驱动 ↔ 文档"的逐条核对，不包含标定算法本身的评估（那部分在 `docs/cors-settle-stage-optimization.zh.md`）。本轮未改动任何代码文件。*
