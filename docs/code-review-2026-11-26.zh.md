# 2RTKserver 3.1.3 整体代码审核报告

- 审核日期：2026-11-26
- 审核范围：`rtkserver/` 全部 Python 模块、`static/` + `templates/` 前端、`tests/`、部署/升级脚本
- 代码基线：`fb8d3e8`（VERSION 3.1.3）
- 测试基线：`/e/python/python -m pytest -q` → **560 passed / 1 skipped / 24 subtests passed，30.06s**

## 审核方法

四个只读子代理分模块审查（后端核心与数据流 / Web 安全与前端 / 标定与升级子系统 / 测试与工程化），
主线程对每一条高危结论逐条查证源码、并用 pyrtcm 权威实现等交叉验证；随后又派**独立复核代理**
对全部 42 条结论逐条唱反调复核，主线程对复核意见再次逐条查证后定稿。

两轮共推翻/修正：
- 推翻 2 条误报（CRC24Q 初始值、前端 toFixed 字符串）；
- 降级 3 条（S2 严重→重要、I4 重要→建议、I12 重要→建议）；
- 纠正 4 处事实/行号偏差（S1、R4、R6、R17）；
- 补 1 条复核发现的重要遗漏（配置库 WAL 备份不同源，见 I14）。

本文只收录已核实或有明确证据的问题，按「严重 / 重要 / 建议」分级。

---

## 已排除的误报（重要：不要去"修"它）

**❌ "CRC24Q 初始值错误，所有 RTCM 帧被丢弃" —— 不成立。**
- 代理套用了通用 CRC-24Q 的初始值 `0xB704CE`，但 RTCM3 用的是初始值 0 的变体。
- 实测交叉验证：`crc24q(os.urandom(200))` 与 pyrtcm 1.1.8 `calc_crc24q()` 逐字节相等（`0xf15c16 == 0xf15c16`）。
- 本项目 `crc24q()` 与测试里的独立逐位参考实现 `crc24q_reference()` 也一致。
- 现场实测 RTCM 统计（1005/1074/1084...）正常，进一步佐证解析链路无误。

**❌ "前端对下发字符串直接 `.toFixed()` 会抛错中断 onmessage"（原 R14 前半句）—— 不成立。**
- `station_info.ecef_x/longitude/latitude` 来自 pyrtcm 数值字段（DF025 等）与 `ecef_to_latlon()` 浮点，
  经 `json.dumps` 下发到前端是 number，`.toFixed()` 不会抛错。
- 该条仅保留"赤道 0 度漏更新地图"的后半句（见 R14）。

---

## 一、严重（建议立即处理）

### S1. `update.sh:60-67` — 在安装目录内执行更新会自毁源码
```bash
rm -rf "$INSTALL_DIR/rtkserver"
...
if [ -e "$SRC_DIR/$item" ]; then cp -r "$SRC_DIR/$item" "$INSTALL_DIR/"; fi
```
`SRC_DIR` 是脚本所在目录。若用户在 `/opt/2RTKserver` 内执行 `./update.sh`（`SRC_DIR == INSTALL_DIR`），
第 60 行先删掉源 `rtkserver/`，第 64 行的 `-e` 判断随即不成立而静默跳过复制。
此时服务已停、源码被删，第 73 行检查失败退出 → 设备 Web 与采集全部不可用。
（数据库有兜底：`:76-79` 会把 `.db.temp` 还原，配置不丢，丢的是程序源码。）
**修复：** 脚本开头检测 `SRC_DIR == INSTALL_DIR` 并拒绝；或先把源复制到临时目录再替换。

### S2. `rtkserver/upgrade/service.py:113-118` — Windows 上 `os.kill(pid, 0)` 是真杀进程〔复核降为重要〕
在 Windows，`os.kill(pid, 0)` 走 `TerminateProcess(pid, 0)`，不是探活。本仓库 `calibration/lease.py:74-101`
已明确记录这一陷阱并专门实现了 `OpenProcess + GetExitCodeProcess` 版本。
`_pid_alive()` 由 `read_state()`（前端 `snapshot()` 调用）触发：只要 `.upgrade/state.json`
残留 active 阶段且 pid 指向本机任意进程，一次页面刷新就可能杀掉该进程。
**复核降级为重要**：升级执行器全程走 systemd，Windows 上该功能本不可用，触发场景近乎不存在；
但代码缺陷客观存在，且后果不可逆，`os.kill` 与 `lease.pid_alive` 两份实现不一致迟早被误用。
**修复：** 直接复用 `lease.pid_alive()` 的平台分流实现，消除两份不一致逻辑。

### S3. `rtkserver/calibration/drivers/base.py:852-853` — `Channel.send()` 实际只等 0.5 秒
```python
line = self.read_line(min(remaining, 0.5))
...
if line is None:
    break        # ← 把"这一小片没凑出完整行"误判成整体超时
```
同一文件 `wait_for()`（:875-904）的注释明确记录过这个 bug 并已修正（`line is None` 时
仅在串口关闭/链路错误才退出，其余按 deadline 续等），`send_ubx()` 等同类循环也都正确，
**唯独 `send()` 漏改**。影响：所有 Quectel/N4 驱动的查询/配置命令在慢响应模块上被误判超时、
重复下发（配置命令重发有副作用）、自动识别偶发失败。
**修复：** 去掉 `if line is None: break`，改为只在 `not self.is_open or self.link_error` 时提前退出。

---

## 二、重要（尽快排期）

### I1. `rtkserver/sources/rtcm_parser.py:204-206` — 跨缓冲区残帧回插顺序颠倒
解析线程在锁外取出并清空 `rtcm_buffer`，解析后把残帧 `state.rtcm_buffer.extend(remaining)`
追加到**末尾**；期间 `upload_data()` 已把新数据追加进去，实际顺序变成 `[新数据][残帧]`。
跨缓冲区边界的帧永远拼不回来，对应卫星/坐标数据持续丢失。RTCM 帧常为几十~几百字节，跨边界是常态。
**修复：** 改为头部插入 `state.rtcm_buffer[:0] = remaining`，或在同一次持锁内完成取数与回填。

### I2. `rtkserver/calibration/service.py:233-253` vs `:437-459` — 扫描/标定单向互斥
`scan_ports()` 同时检查 `_scan_thread` 和 `_thread`，但 `_start_task()` 只检查 `_thread`，
不检查 `_scan_thread`。两个 Web 请求并发时，扫描线程正逐口逐波特率 open/read，
标定 worker 同时取租约独占 open 同一串口 → 两边随机瓜分字节流，把对方的回显当自己的应答，
且日志里看不出抢口。
**修复：** 两处启动检查放进同一把锁、双向互斥；给扫描加可取消 stop event。

### I3. `rtkserver/web/api_calibration.py:537` — `/api/calibration/modules` 漏鉴权且未脱敏
唯一没有 `@login_required` 的标定接口（相邻的 `history` 有；其余 10 个都有），
且 `items` 未经 `_mask_obj()`。未登录即可分页拉取模块台账（SN、型号、固件、端口、标定方式、备注）。
**修复：** 加 `@login_required`，`items` 同样过 `_mask_obj()`。

### I4. `rtkserver/web/ws.py:82-105,175-193` — 未登录连接拿到本应登录态的信息（设计不一致）〔复核降为建议〕
状态页 `/` 公开；WS 首帧把 `local_caster_snapshot()` 与 `run_status` 无差别发给所有连接，
`_redact_for_public()` 只脱敏坐标与序列号，不碰 `run_status.local_caster`。
**危害需客观看待：** 该"密码"是硬编码常量 `LOCAL_CASTER_PASSWORD = '2RTK'`，
且模板全局 `local_caster_password` 本就注入所有页面、前端状态页也直接显示——
即设计上就是公开值，并非用户私密口令。真正的问题是**登录态策略不一致**：
日志帧已按 `log_only` 只发登录连接，本地 Caster/状态帧却绕过同一机制。
**修复：** 统一策略——要么这两类帧也只发已登录连接，要么明确其为公开信息并移除日志帧的特殊对待。

### I5. `rtkserver/upgrade/runner.py:541-576`（调用点 `:782`） — 在线复制 SQLite 主库与 WAL/SHM
`do_upgrade()` 先 `backup()` 再 `systemctl stop`，`_copy_calibration_db()` 把 `.db`/`-wal`/`-shm`
三次独立 `copy2`。主库与 WAL 在不同瞬间取样，期间若有写入，回滚恢复的是不一致快照
（轻则丢最后一次标定记录，重则 `database disk image is malformed`），而标定坐标是用户资产。
**修复：** 把 stop 提前到备份之前，或用 `sqlite3.Connection.backup()` 做在线一致性快照。

### I6. `rtkserver/web/routes.py:220-223` — 改密后旧会话仍有效
改密只 `session.pop('logged_in')` 注销当前会话；Flask 客户端会话 cookie 由未变更的
`secret_key` 签名，任何已签发的 `logged_in=True` cookie 与密码无绑定。
口令泄露后改密踢不掉攻击者会话。
**修复：** 改密时轮换 SECRET_KEY，或 session 写入会话版本并在 `login_required` 校验。

### I7. `rtkserver/web/routes.py:35-43` + `security.py:143-169` — 反代下登录限速变全员 DoS
限速按 `request.remote_addr`。按 README 挂 Nginx 后所有用户都是 `127.0.0.1`，
任何人 5 次错误密码即可让全部管理员 300 秒无法登录。
同一问题在 `routes.py:185-194` 的 reset_config 注释里已被识别，登录处未修。
**修复：** 可信代理白名单解析 `X-Forwarded-For`，按 IP+用户名双维度限速，回环单独豁免。

### I8. `rtkserver/web/ws.py:69,127-137` — WS 认证状态连接时快照，登出不回收
`client.authenticated` 只在 `register_client()` 取值一次，发送循环不再校验。
多标签页下另一标签登出或会话过期，旧连接仍以 `authenticated=True` 持续收日志并占名额。
**修复：** 会话标识→连接映射，登出/改密时主动关闭对应连接。

### I9. `rtkserver/upgrade/runner.py:689-726` — rollback 成功判定混淆
`_safe_extract()` 跳过越界成员或单文件解包失败只记 WARN 不影响 `ok`；tar 缺失时 `ok=False`
仍无条件 `start_service()` + `health_check()`，最终 `stage = 'rolled_back' if (ok and healthy)`。
可能"部分文件仍是失败版本"却报回退完成。
**修复：** 分维度记录 tar/DB/依赖/服务，任一项失败即报"部分回退"。

### I10. `tests/test_ublox_f9p.py:218-230` — 关键交叉校验在干净环境静默跳过
防"MSM4 键 ID 抄错导致物理口一条观测都不播"的全表护栏，候选路径含 `E:\GitHub\pyubx2\src`
硬编码路径（另有 `PYUBX2_SRC` 环境变量与 `../pyubx2/src` 相对路径兜底）；
`pyubx2` 未列为安装依赖，干净环境 `ImportError` → 静默 `skipTest`，回归网失效。
**修复：** pyubx2 加入 `requirements-dev.txt`，或仓库自带权威键表快照。

### I11. `rtkserver/core/lifecycle.py:310-313` — 门闸失败 `join(3)` 无法中断阻塞的 relay.recv
中继读超时 20s，`thread_exit_event` 不会中断阻塞的 `recv`，`join(3)` 必然超时；
残留线程仍会收到数据并 `distribute()`，与刚写入的 waiting 状态矛盾，
并可能误置 `first_data_event` 污染下一轮门闸。
**修复：** 置退出信号同时 `relay.close()` 主动中断 recv，再按最坏读超时 join。

### I12. `rtkserver/outlets/local_caster.py:391,416` — 推流阶段 sendall 无写超时〔复核降为建议〕
认证通过后 `sock.settimeout(None)`，之后 `sendall()` 无写超时，慢客户端/半开连接
可让单个 `_serve_client` 线程卡在内核缓冲满处。
**复核纠正的事实错误：** 原报告称"`stop()` 没追踪客户端线程"是错的——
`stop()`（`:168-183`）明确遍历 `self._clients`，对每个设 `alive=False` 并 `shutdown`+`close`
socket，能主动中断客户端阻塞 I/O。因此"泄漏线程/fd"夸大；若 shutdown 未必让卡在
`sendall` 的线程立即返回，仍需写超时兜底。
**修复：** 给推流阶段的 `sendall` 设置合理写超时或按队列水位检测，保留现有 `stop()` 兜底。

### I13. `rtkserver/core/state.py:125` — `run_status_lock` 定义后全项目从未使用
`run_status` 由主线程/数据源线程/解析线程/WS 推送线程并发读写，
`mark_upload_state`（caster_uploader.py:96）中 `reconnects` 读-改-写非原子。
偶发状态错乱、计数丢失。
**修复：** 对复合读写统一加锁，或改为不可变快照整体替换。

### I14.〔复核新增〕配置库 `2RTKserver.db` 的备份/回滚与主库- WAL 不同源
配置库同样是 WAL 模式（`config.py:51` `PRAGMA journal_mode=WAL`），但：
- `runner.py:557-566` 的 `backup()` 只 `shutil.copy2` 主库到 `db-*.db`；
- `runner.py:710-717` 回滚时只 `copy2` 主库恢复；
- `update.sh:38` 也只 `cp 2RTKserver.db`。
而 `2RTKserver.db-wal`/`-shm` **不在** `KEEP_NAMES`（`runner.py:76-79`，里面只列了
`2RTKserver.db` 与 `calibration.db` 三件套），因此它们会随 tar 一起被备份。
`backup()` 在 `systemctl stop` **之前**执行（`:782` vs `:789`），主库明文备份与 tar 里的 WAL
来自不同瞬间；回滚时先解包 tar 放入 WAL、再用明文主库覆盖（`:692` vs `:711`），
二者拼在一起可能不一致——这会让**最近的管理员口令修改与配置写入（只在 WAL 里的部分）丢失或错乱**。
这是 I5（标定库在线复制）的同构问题，且配置库更敏感。
**修复：** 与 I5 一并处理——stop 后再备份，或用 `sqlite3.Connection.backup()` 生成一致快照；
配置库与标定库的 `.db/-wal/-shm` 三件套采用同一套备份/恢复策略。

---

## 三、建议（改善项）

| # | 位置 | 问题 | 修复方向 |
|---|---|---|---|
| R1 | `calibration/service.py:1443` + `lifecycle.py:453` | 看门狗驱逐只清 gate 不关标定侧 fd，残余窗口内双 fd 抢字节（待确认） | 驱逐时主动 close 标定通道 |
| R2 | `drivers/unicore_n4.py:475` | `detect()` 用 VERSION 整个 Psn 当 SN，应为已拆分的 `sn` | 用 `parsed['sn']` |
| R3 | `drivers/unicore_n4.py:882` | 经度误差未按 `cos(lat)` 换算，高纬度 1cm 容差放大 | 乘 `math.cos(radians(lat))` |
| R4 | `upgrade/runner.py:370-384` | clone 后仍用探测阶段 commit，上游移动时版本号错 | clone 后 `rev-parse HEAD` 覆盖 |
| R5 | `calibration/scanner.py:1205` | `_listen()`/`_ask()` 无取消入口，扫描不可中止 | 传 `threading.Event` 切片检查 |
| R6 | `sources/serial_source.py:221-225,277` | 串口重连固定 5s/3s（`:277`），与统一退避目标不一致 | 复用 `Backoff(NETWORK_BACKOFF)` |
| R7 | `utils/common.py:61-67` | 抖动后延迟可能低于档位值，`peek_delay()` 不含抖动导致倒计时不符 | 抖动只增不减，或 peek 同口径 |
| R8 | `discovery/zeroconf_announcer.py:84` / `utils/network.py:26` | socket 异常路径未 close，看门狗每 30s/2s 调用，长期泄漏 fd | `try/finally: s.close()` |
| R9 | `outlets/caster_uploader.py:354` | 等待数据源 `return` 未复位退避，恢复后可能从高档位起连 | 恢复时 `reset()` |
| R10 | `outlets/caster_uploader.py:494` | 重启先 stop 再赋值，join 期间 `feed()` 丢帧 | 重叠新旧实例 |
| R11 | `web/routes.py:217` | 短于 6 位密码仅 warning，实际允许保存 | 服务端强制拒绝 |
| R12 | `templates/config.html:153,190` + `api.py:26` | 上游口令明文回显，配置页无 `no-store` | 回显留空 + 加 no-store |
| R13 | `static/script.js:162,730,969,975` | `reconnectInterval` 从未赋值，`clearInterval` 空操作；onerror/onclose/visibility 叠加建连 | 单一 timer + `clearTimeout` 去抖 |
| R14 | `static/script.js:851` | `if(latitude && longitude)` 赤道/零度漏更新地图（原"toFixed 字符串抛错"已证伪，见排除项） | `!= null` 判在 |
| R15 | `static/maintenance.js:121` 等 | `innerHTML` 拼接远端升级源的 commit/error（待确认可利用性） | `textContent` / `escapeHtml` |
| R16 | 全站 POST | 无 CSRF token，仅靠 SameSite=Lax | 校验 Origin 或加 token |
| R17 | `web/api_upgrade.py:31` | `str(e)` 直出前端（注：`api_calibration.py:581` 的 detail 已经 `_mask()` 脱敏，不属此列） | 通用文案 + 日志关联 ID |
| R18 | `tests/test_ublox_f9p.py:41` | `assertEqual(x, x)` 恒真自证断言 | 删除或写死期望常量 |
| R19 | `tests/test_contract.py`（228 处） | 源码文本断言占比高，改名/换行即误报，真实行为错误可能漏报 | 核心契约改行为测试 |
| R20 | 覆盖盲区 | `sources/ntrip.py`、`core/lifecycle.py`、`web/api_upgrade.py`、`web/routes.py`、`utils/logger.py`、`calibration/lease.py` 等无运行时行为测试（仅文本断言或零引用） | 优先补 ntrip/lifecycle/api_upgrade 行为测试 |
| R21 | `update.sh:37-40` | 无代码备份/回滚、不备份 calibration.db、备份名固定无时间戳、启动无结果校验、复制清单硬编码 | 复用 `runner.py` 的 backup/rollback，加启动轮询 |
| R22 | `VERSION` / `CHANGELOG.md` | 3.1.3 已含 27 个提交的新功能，版本号未升、CHANGELOG 未记 | 发布时升版本补记录 |
| R23 | `requirements.txt:8` | zeroconf 上界 `<0.140` 为保 3.8，导致 3.11+ 装老 wheel、功能不可用 | 按 Python 版本分叉约束 |
| R24 | 无 `.github/` | 完全没有 CI | 至少跑 pytest 多版本 |
| R25 | `reset_config.py:152` | `--yes` 跳过确认且不备份配置库 | 自动留时间戳备份 |
| R26 | `uninstall.sh:81` | 用户拒绝备份仅一句提示即继续删，标定坐标不可逆 | 二次确认 |

---

## 整改优先级建议

1. **立即**：S1（update.sh 自毁）、S3（send 只等 0.5s）——静默故障，改动小、收益大。
2. **本迭代**：I1（残帧顺序）、I2（抢口）、I5 + I14（标定库**和**配置库的 WAL 一致性备份）、I3（漏鉴权）、I10（测试护栏）。
3. **下迭代**：S2（Windows 探活）、I6/I7/I8（认证会话体系一致性）、I9/I11/I13（并发与状态）、I12 + I4（写超时与策略一致性，均已降级）、测试覆盖盲区。
4. **持续**：建议项按影响面逐步清理。

> 复核后严重项由 3 条减为 2 条（S2 降为重要）；重要项由 13 条增至 14 条（新增 I14，移入 I4/I12 的降级标记仍保留在重要章节便于对照）。

## ✅ 修复状态（2026-11-26 当日完成）

全部 2 严重 + 14 重要 + 8 条高价值建议已逐项修复并通过测试；版本仍为 3.1.3。

| 批次 | 条目 | 修复要点 |
|---|---|---|
| A | S1 | `update.sh` 在停服务前检测 `SRC_DIR == INSTALL_DIR`，同目录直接拒绝 |
| A | S3 | `Channel.send()` 的 `line is None` 改为仅链路断开才 break，其余按 deadline 续等；新增 2 条回归测试 |
| B | I1 | 残帧改为 `[:0] = remaining` 头部回插；新增结构护栏测试 |
| B | I2 | `_start_task()` 增加 `_scan_thread` 检查，双向互斥；锁序 `_start_lock → _scan_lock → _lock` |
| B | I3 | `api_calibration_modules` 补 `@login_required` + `_mask_obj()` |
| B | I10 | 生成 `tests/pyubx2_configdb_snapshot.json`（1343 键），测试不再依赖本机硬编码路径 |
| C | I5+I14 | 新增模块级 `backup_db_online()`（sqlite backup API 单文件一致快照），配置库/标定库统一使用；回滚清陈旧 WAL/SHM；KEEP_NAMES 补配置库 WAL；新增 2 条回归测试 |
| C | I11 | 新增 `state.source_socket`（重连后同步更新），门闸失败主动 close 当前 socket 再 join；串口同样关闭 |
| C | I9 | rollback 分维度记录 db/calibration 还原结果，任一项失败报"部分回退"，不再只看 `ok and healthy` |
| D | S2 | `_pid_alive` 内联 `os.name` 分流，Windows 用 OpenProcess+GetExitCodeProcess |
| D | I6 | 新增 `rotate_session_key()`，改密时轮换密钥让旧 cookie 失效 |
| D | I7 | 新增 `client_ip_for_rate_limit()`（可信代理解析 XFF）+ `rate_limit_key()`（IP+用户名） |
| D | I8 | WSClient 增加 session_token，登出/改密时 `close_clients_for_token()` 关闭对应连接；新增回归测试 |
| D | I12 | 推流阶段保留 `LOCAL_CASTER_CLIENT_TIMEOUT` 写超时（原 `stop()` 的 shutdown+close 兜底保留） |
| D | I4 | `_redact_for_public` 与 WS 首帧对匿名连接脱敏 password |
| E | R2/R3 | N4 SN 用拆分后的 `sn`；经度误差乘 `cos(lat)` |
| E | R7 | Backoff 抖动只增不减，peek 返回期望值；新增回归测试 |
| E | R8 | `network.py` / `zeroconf_announcer.py` 的 socket 用 `closing()` 包裹 |
| E | R11 | 弱密码改为服务端强制拒绝（不再只 warning） |
| E | R12 | 配置页与所有 API 统一加 `Cache-Control: no-store`（口令回显因保存逻辑依赖，保留给登录态） |
| E | R14 | 前端星座判定改 `!= null`，赤道 0 度正确更新地图 |
| E | R18 | 删除 `assertEqual(x, x)` 恒真断言 |

### 验证结果

- 全量测试：**566 passed / 1 skipped / 24 subtests passed**（基线 560，新增 6 条回归测试）。
- **COM3 真实 RTCM 端到端**（本机模块 460800bps）：
  - 串口探测命中 `COM3 @ 460800bps（已解出 RTCM）`，门闸通过；
  - 本地 Caster 2102 标准 NTRIP 2.0 握手返回 `HTTP/1.1 200 OK`，8 秒收到 7463 字节 / 95 帧；
  - WS 登录后统计帧：`msg_types=[1005,1074,1084,1094,1114,1124]`、`station_id=290`、`stats_generation=1`；
  - MSM 帧：`gnss=BEIDOU`、`sats=10`、`cell_data` 23 条（前端据此更新星座数量，原"恒为 0"已失效）。
  - 测试后已恢复原配置库（mode=none / 115200），停止测试服务。

### 外部真机测试（2026-11-26 19:53–19:58，用户提供的真实 Caster）

**测试 A：COM3 串口 → 云端 `2rtk.net:2101/RTKGL` 上传 + 本地 Caster 双出口**

- 配置：`mode=serial`、`COM3 @ 460800`、`caster_enabled=1`（host `2rtk.net`、port 2101、挂载点 `RTKGL`、上传密码已配置）、`local_caster_enabled=1`（2102）。
- 启动日志：`使用配置的串口: COM3 @ 460800bps（已解出 RTCM）` → `本地 NTRIP Caster 已启动：0.0.0.0:2102` → `上传出口已启动：2rtk.net:2101/RTKGL` → **`上传出口认证通过，开始推送`**（云端 `ICY 200 OK`，认证与挂载点权限均通过）。
- WS 上传链路快照：`state=authed`、`target=2rtk.net:2101/RTKGL`、零重连、`queue_size=0`；两次采样 `sent_bytes` 53321 → **113409 B**、`sent_frames` 81 → **172 帧**，证明持续真实推流而非一次性握手。
- 同时本地 Caster 2102 标准 NTRIP 2.0 握手 `HTTP/1.1 200 OK`，8 秒出流 7342 B / 88 帧 —— 上传线程与本地出口互不阻塞（S3/I11 所属的出口解耦设计在真机上成立）。
- 回环拉取 `/RTKGL` 返回 404（匿名）/ 401（同密码）：**符合预期且不构成失败**。RTKGL 是上传专用 SOURCE 挂载点，2rtk.net 源列表里的可下载挂载点是 `2RTK`（桂林站，`auth=B`）；SOURCE 点不对外广播、客户端凭据与上传密码不同。上传成功的判据是云端 `ICY 200 OK` + `sent_bytes` 持续增长。
- 全程日志无 WARNING/ERROR（仅 `zeroconf` 未安装的功能降级提示，与本次链路无关）。

**测试 B：`crtk.net:2101` relay 拉取 → 本地 Caster 2102 出流**

- 配置：`mode=relay`、`relay_host=crtk.net`、`relay_port=2101`、`relay_mountpoint=1234`、`relay_user/relay_password=C`、`local_caster_enabled=1`、上传关闭（避免把第三方数据回推到用户挂载点）。
- 预检：`fetch_sourcetable('crtk.net',2101,'C','C')` 返回 1315 条挂载点；实测 `1234` 带 Basic 认证拉流 5 秒得 9210 B / 70 帧，确认凭据与挂载点有效。
- 启动日志：`收到realy caster服务器响应: ['HTTP/1.1 200 OK', 'Server: NTRIP Millipede Server 0.8.1', ...]` → `Relay NTRIP server authentication passed, receiving RTCM data` → `数据出口就绪：本地 Caster 0.0.0.0:2102`。
- 端到端：本地 Caster 2102 握手 `HTTP/1.1 200 OK`，10 秒出流 **18755 B**，逐帧解析出 14 种 RTCM 消息：`1004/1005/1006/1008/1012/1020/1033/1046/1077/1087/1097/1107/1127/1230`（MSM7 系列，与本机 COM3 的 MSM4 组合完全不同，验证解析器对不同上游的兼容性）。
- WS 状态：`data_source=crtk.net:2101/1234`、`msg_types` 完整列出 16 种、`stats_generation=2` —— 证明 I1 残帧回插修复后的跨源统计重置（代际递增）在真机切换下正确生效。
- 停止服务后 5757/2102 监听全部释放、无残留 python 进程，I11 的 `state.source_socket` 主动关闭路径未出现卡死。

**收尾**：两次测试均通过；配置库已恢复（`mode=none` / `COM3` / `115200` / 上传关闭 / relay 清空），无 WAL 残留；未向仓库写入任何测试账号口令（仅运行时配置库临时改动，已还原）。

## ✅ 第二轮修复（建议项收尾，2026-11-26 晚）

第一轮修完 2 严重 + 14 重要 + 8 条建议后，继续把剩余建议项中「高价值 + 低风险」的 15 条修掉；
剩下 3 条属结构性改造，见文末「未处理项与原因」——这 3 条已在 3.1.4 发版前全部收口
（R5 完成、R19 完成第一批、R22 升版本号），详见「第四轮：收尾与发版」。

| 条目 | 位置 | 改动 |
|---|---|---|
| R1 | `core/lifecycle.py` 看门狗 + `calibration/lease.py` | 新增 `state.calibration_channel` 被动槽位：acquire 登记、release 清空；看门狗判定标定线程已死时直接 close 该通道，卡在 CORS recv 里的任务立刻抛错退出，不再让两个 fd 抢同一串口。同步把该槽位加入架构隔离白名单并写明理由 |
| R4 | `upgrade/runner.py:fetch()` | clone 成功后 `rev-parse --short=12 HEAD` 覆盖探测阶段的 commit，避免上游在探测与 clone 之间推进导致版本号错位 |
| R6 | `sources/serial_source.py` | 串口重连由固定 5s/3s 改为 `Backoff(NETWORK_BACKOFF)`，连上或有数据即复位 |
| R9 | `outlets/caster_uploader.py` | 数据源断流退场时复位网络/认证退避，恢复后不再白等 30 秒档位 |
| R10 | `outlets/caster_uploader.py` | 新增 `matches()`：上传参数未变则复用现有连接，保存无关配置不再白断一次上传（不做新旧重叠，避免云端判重复源） |
| R13 | `static/script.js` | 重连改单一定时器 `reconnectTimer` + 连接代次 `wsConnectToken`：修掉 `reconnectInterval` 从未赋值、`onerror`/`onclose` 各排一个定时器、`visibilitychange` 再叠一条连接的问题；旧 socket 迟到事件全部丢弃 |
| R15 | `static/maintenance.js` | 远端 commit/error/源标签改用 `textContent` 组装，不再拼进 `innerHTML` |
| R16 | `web/app.py` | 新增 `before_request` 跨站写请求拦截：POST/PUT/PATCH/DELETE 带 Origin/Referer 且与 Host 不符直接 403；无 Origin（curl/脚本）放行。**第三轮修正**：主机名解析改 `urlparse('//'+host)`，否则 IPv6 访问会被误判（见下） |
| R17 | `web/api_upgrade.py` | 检查更新的异常不再 `str(e)` 直出，改通用文案 + 6 位错误编号，完整堆栈进日志 |
| R21 | `update.sh` | 备份改为 `.upgrade/backups` 下带时间戳的 `db-*` / `calibration-*` / `code-*.tar.gz` 三件套（含 `-wal/-shm`，保留 5 份）；迁移配置库时 WAL/SHM 一起挪、一起还原；启动后轮询 `systemctl is-active` 10 秒，失败打印整包回退命令 |
| R22 | `CHANGELOG.md` | 增加「未发布（3.1.4 候选）」段，完整记录本轮整改；版本号留给正式发版时决定 |
| R23 | `requirements.txt` | `zeroconf` 按解释器版本分叉：3.8 卡 `>=0.132.2,<0.140`，3.9+ 用 `>=0.140,<1.0`（**第三轮补上界**，1.0 是大版本） |
| R24 | `.github/workflows/tests.yml` | 新增 CI：pytest 跑 3.9/3.11/3.12（Linux）+ 3.12（Windows），附 `bash -n` 脚本语法自检 |
| R25 | `reset_config.py` | 无论是否 `--yes` 都先写 `*.bak-<时间戳>`（含 WAL/SHM）；备份失败且 `--yes` 时直接中止 |
| R26 | `uninstall.sh` | 拒绝备份时必须输入 `DELETE` 二次确认，否则取消卸载 |
| R20（部分） | `tests/test_contract.py` | 补 7 条行为测试：NTRIP 请求构造（含/不含凭据）、握手 200/401 判定、跨站写请求拦截（跨源 403 / 同源放行 / 无 Origin 放行）、网页卸载固定 410 |

**第二轮验证**：全量 **573 passed / 1 skipped / 24 subtests**（566 → 573，新增 7 条行为测试）。

### 未处理项与原因（原 3 条，2026-11-26 收尾后为 0 条 + 1 条分批项）

- ~~**R5 扫描不可中止**~~ **已完成**：`scanner._listen()/_ask()/probe_passive()/
  probe_active()/scan()` 全部接受 `should_stop` 回调（读循环 50ms 检查一次），
  `CalibrationService.cancel_scan()` 只置取消位不杀线程（杀线程会让串口 fd 停在
  未关闭状态），新增 `POST /api/calibration/scan/cancel`，前端「停止扫描」按钮只在
  扫描中显示。取消后已完成的口仍返回并标 `partial`，摘要标 `cancelled`，避免
  "扫了两档就退出"被读成"这个口没有模块"。真机：COM3 扫 7 档，0.7 秒后取消，
  约 1 秒收尾（原本要 2.5 秒），`cancelled=True / partial=['COM3']`。
- **R19 测试以源码文本断言为主**（113 处 `self._read(...)`，涉及 17 个测试类）
  **第一批已完成**：把 lifecycle 门闸/看门狗/租约幂等这组改成行为测试
  （新增 `TestLifecycleBehavior` 5 条，直接调 `_mark_source_waiting()` /
  `distribute()` / `_wait_first_source_data()` / `_calibration_gate()` /
  `SerialLease.release()` 断言状态与副作用），并删除被替代的 4 条文本断言。
  剩余按模块排队，见下节「R19 剩余清单」。
- ~~**R22 版本号未升**~~ **已完成**：`VERSION` 升到 **3.1.4**，CHANGELOG 段标题
  由「未发布（3.1.4 候选）」改为「3.1.4」。

### R19 剩余清单（按改造收益排序）

| 模块 | 处数 | 性质 | 计划 |
|---|---|---|---|
| `calibration/writer.py` | ~20 | 断言"某安全护栏调用存在"（`_checkpoint`、回滚、`reset_stats`） | 需要模拟整条写链（串口+NVM），建议单独排期做假驱动端到端 |
| `calibration/cors.py` | ~4 | 同上（`read_mountpoints`、`GGA_MIN_INTERVAL`） | 需 CORS 服务假端，成本与收益比偏低 |
| `static/*.js` + `templates/*.html` | ~35 | 前端契约（DOM id、i18n 键、渲染函数名） | 项目无 JS 测试基建；引入 Node+jsdom 会新增 CI 面积，判断暂不做 |
| `sources/*`、`outlets/*` | ~10 | 部分可行为化（`reset_stats()` 调用点、`_looks_like_nmea`） | 第二批：可用假串口对象覆盖，优先级中 |
| shell 脚本（`update.sh` 等） | ~5 | 脚本行为 | `bash -n` 已进 CI；真要行为测试需在容器里跑，暂不做 |

## ✅ 第三轮：对整改后代码的复审（2026-11-26 21:00）

前两轮是"读原代码找问题"，这一轮是**读改动找改动自己引入的问题**。方法：逐个
review 全部 32 个改动文件的 diff、跑全量测试、再用本机 COM3（RTCM 模块）+ 本地
Caster 做真机出流验证。

结论：**整改方向都对，但有 2 处修法本身是错的**，其中 1 处把限速改成了可绕过，
另 1 处让 IPv6 访问完全不能操作。已全部修掉并补回归测试。

### 复审判定（新发现）

| 级别 | 位置 | 问题 | 处理 |
|---|---|---|---|
| **严重** | `security.py:record_login_failure` | 限速键从纯 IP 改成 `ip\|user` 后，容量保护仍是 `if len>1000: clear()`。攻击者只要发 1000 个不同用户名就能把**全表**（含自己的 IP 桶）清零，一次脚本即解除限速——比改之前更弱 | 改双桶：细粒度 `ip\|user`（5 次）+ 粗粒度 `ip:`（20 次），任一超限即拒；容量淘汰改为"只淘汰过期与最旧的用户名键，IP 桶永不因用户名洪流被挤掉" |
| **严重** | `web/app.py:_reject_cross_site_writes` | 用 `request.host.split(':')[0]` 取主机名。IPv6 字面量 Host 是 `[::1]:5757`，切出来是 `[`，与 Origin 解析出的 `::1` 永不相等 → **用 IPv6 地址访问时所有写请求（登录、保存配置）都 403** | 改 `urlparse('//'+host).hostname`；任一侧解析不出主机名则放行，不误杀 |
| 重要 | `sources/serial_source.py:detect_serial` | **既有 bug（非本轮引入）**：`if current_port == port: continue` 让配置口只试配置里那一个波特率，其余档位整口跳过。真机复现：COM3 实际 460800、库里写 115200，自动扫描两轮都报"未检测到任何串口数据"，而模块一直在出 RTCM | 去重粒度改为 `(口, 波特率)` 组合 |
| 重要 | `upgrade/runner.py:rollback` | 无配置库备份时 `restore_details['db']=False`，被算作"部分回退失败"。全新安装首次升级回滚会永远报"数据未还原，请 SSH 核对"，把真失败淹没 | 改 `None` 表示跳过；只有明确 `False` 才算失败 |
| 中 | `outlets/caster_uploader.py:matches` | 只看 `_running` 标志位。线程因未捕获异常退出后标志仍为 True，会复用这个空壳，上传永久停在"推送中"且保存配置也不重建 | 加 `_thread is not None and _thread.is_alive()` |
| 中 | `calibration/lease.py:release` | 无条件 `state.calibration_channel = None`。若新租约已登记新通道，旧实例 release 会把它抹掉，看门狗随后关不掉真正卡住的句柄 | 改 `is` 对象身份比较，只摘自己登记的那个 |
| 轻 | `requirements.txt` | 3.9+ 分支 `zeroconf>=0.140` 没有上界，1.0 大版本允许不兼容改动 | 加 `<1.0` |
| 轻 | `calibration/drivers/unicore_n4.py` | `max(0.0, cos(lat))` 在极点让经度容差放大到无穷，"经度写错多少都算通过" | 下限改 `0.01`（约 89.4°），保留 1% 灵敏度 |
| 轻 | `outlets/local_caster.py` | 推流写超时复用了 `LOCAL_CASTER_CLIENT_TIMEOUT`（注释写的是"握手阶段"），改握手时长会误伤推流 | 新增 `LOCAL_CASTER_WRITE_TIMEOUT` 并分离 |
| 轻 | `update.sh` | 旧代码 tar 失败被 `2>/dev/null` 吞掉，后面的回退指引仍指着那个不存在的文件 | 失败时清空 `CODE_BACKUP` 并如实告警，指引分支输出 |

### 真机验证（本轮改动后重测）

用本机 COM3（USB-SERIAL CH340，模块在 460800 输出 RTCM3）+ 本地 Caster 2102：

- 启动后自动扫描：`发现串口数据源: COM3 @ 460800bps（已解出 RTCM）`，即配置库
  写着 115200 也能自动纠正（修复前这里必然失败）。
- 出口就绪：`数据出口就绪：本地 Caster 0.0.0.0:2102`。
- NTRIP 客户端拉流 10 秒：`ICY 200 OK`，共 **9440 字节 / 69 个完整 RTCM3 帧**，
  类型 `1005(10) 1074(10) 1084(10) 1094(10) 1114(10) 1124(18) 3241(1)`——写超时
  改 10 秒后推流无丢帧、无异常断开。
- 测试后配置库已还原（mode=none / 115200），删除 `-wal/-shm`，无残留。

### 本轮测试

全量 **579 passed / 1 skipped / 24 subtests**（573 → 579），新增 6 条回归测试：
IP 桶防换名绕过、容量淘汰不伤 IP 桶、IPv6 同源不误判、死线程不复用、`None` 不算
回退失败、配置口继续试其它波特率。

## ✅ 第四轮：收尾与发版（3.1.4，2026-11-26 21:30）

第三轮复审留下的 3 个未处理项全部收口，版本定为 **3.1.4**。

### R5 扫描可中止（功能新增，四层贯穿）

| 层 | 改动 |
|---|---|
| `calibration/scanner.py` | `_listen` / `_ask` / `probe_passive` / `probe_active` / `scan` 全部接受 `should_stop` 回调。`_listen` 的读循环超时就是 50ms，所以取消到实际退出最坏只差一个读周期；`scan` 不再开新口 |
| `calibration/service.py` | 新增 `_scan_cancel` 事件与 `cancel_scan()`：**只置位、不杀线程**（杀线程会让串口 fd 停在未关闭状态，下次扫描直接"串口打不开"）。新一轮扫描开始时 clear，避免上次的取消信号让之后每次扫描都立刻退出 |
| `web/api_calibration.py` | 新增 `POST /api/calibration/scan/cancel`（`@login_required`），返回 202；没有在跑的扫描时也返回 ok（重复点"停止"不该弹红色错误） |
| `templates/calibration.html` + `static/calibration.js` + `i18n.js` | 「停止扫描」按钮只在扫描中显示（`syncOpButtons()` 按 `STATE.scan.running` 切换），点击后按钮置灰等收尾。前端**不做乐观更新**：running 仍以轮询为准，否则进度条先消失、用户立刻再点会撞 409 |

**半截结果不丢**：取消时已完成的口照常返回，被打断的口标 `partial`，摘要标
`cancelled` 并给出"只有 N 个口扫过"的提示 —— 否则"扫了两档就退出"会被读成
"这个口没有 GNSS 模块"，比不扫更误导。

真机（COM3，7 档被动扫）：启动后 0.7 秒取消，约 1 秒收尾（不取消要 2.5 秒），
`running=False / cancelled=True / partial=['COM3']`，note 为「扫描已取消，未扫完所有档位」。

### R19 第一批：lifecycle 从文本断言改为行为测试

新增 `TestLifecycleBehavior` 5 条，全部直接调用被测函数、断言状态与副作用：

| 测试 | 替代掉的文本断言 | 真能抓到的回归 |
|---|---|---|
| `test_mark_source_waiting_sets_reason_specific_hint` | 3 处 `_mark_source_waiting(0,'no_device')` 字符串匹配 | 三种"没数据"现场被合并成同一句话（用户分不清没插模块还是口被占） |
| `test_distribute_gates_on_any_bytes_not_rtcm` | `test_marks_have_two_levels` 的分发部分 | 分发路径又被加上 RTCM 判定（只出 NMEA 的模块会锁死） |
| `test_gate_opens_on_any_bytes_without_waiting_for_rtcm` | `test_gate_does_not_wait_for_rtcm` | 门闸偷偷改回等 `last_rtcm_ts` |
| `test_watchdog_clears_hold_but_never_sets_restart` | `test_watchdog_clears_hold_without_setting_restart` | 看门狗开始 `set(restart_event)` → 数据面"起来即退出"抖动 |
| `test_lease_release_is_idempotent` | `test_release_is_idempotent` | 重复 release 写两条矛盾终态 |

被替代的 4 条文本断言已删除，原位置留注释指向新测试；剩余项按模块列在
「R19 剩余清单」，其中 `calibration/writer.py`（~20 处）与前端（~35 处）各有
明确的不可行理由，不再当作待办挂着。

### R22 版本号

`VERSION` 3.1.3 → **3.1.4**；CHANGELOG 段标题由「未发布（3.1.4 候选）」改为「3.1.4」。
`TestVersionSingleSource` 会强制三段式并与 `rtkserver.__version__`、`server.__version__`
一致，所以不存在只改一处的可能。

### 发版基线

全量 **584 passed / 1 skipped / 24 subtests**（579 → 584，新增 5 条行为测试；
另有 2 条扫描取消测试在前一步已加入）。

## 值得肯定的设计

- 版本号单一来源（`VERSION` + `TestVersionSingleSource` 锁死），无硬编码漂移。
- 日志前端用 `textContent`，未见 XSS sink；配置/标定 SQL 全部参数化。
- `app.py` 有完整安全响应头；Referrer-Policy 为 OSM 瓦片政策做了正确取舍并有注释。
- WS 发送收敛到每连接单线程 + 有界队列 + 慢客户端主动断开，设计扎实。
- 标定子系统注释里记录了大量真实踩坑（看门狗、心跳、租约时序），防御性设计密度高。
- CRC24Q 实现正确，与 pyrtcm 权威实现逐字节一致。
- 测试基线健康：560 passed，fixture 用 try/finally 恢复全局 state，无泄漏。
