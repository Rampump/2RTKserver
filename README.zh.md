# 2RTK NTRIP Server

`v3.1.4` · `GPLv3` · `Linux / Armbian` · `Python 3.8+` · `UI: 中文 / English` · `705 Tests`

[English](README.md) · **中文**

> **一个 RTK 模块 + 一台 Armbian 小主机 + 宽带 = 你自己的 GNSS RTK 基准站。**

将支持基准站模式的 GNSS/RTK 模块通过 USB 或 UART 接入刷有 Armbian 的旧机顶盒、玩客云、树莓派、香橙派或任意 x86 小主机，即可零编译部署一台独立运行的 RTK 基准站主机：

1. **云端 NTRIP 上传**：将 RTCM3 差分流推送到自建 NTRIP Caster（如 [Rampump/NTRIPcaster](https://github.com/Rampump/NTRIPcaster)）、[2RTK 测试 Caster](https://2rtk.com/test-caster/) 或 RTK2GO 等平台，同时支持 **NTRIP 1.0 (`SOURCE`)** 与 **NTRIP 2.0 (`POST` + chunked)**。
2. **局域网内置 Caster**：在同一台设备上开启本地 NTRIP Caster，供同一局域网内的手簿、无人机地面站或流动站直连取流，无需经过公网。
3. **无线电数传透传**：通过第二路 USB 串口将差分数据单向透传至 433 MHz / 900 MHz 透明数传电台，满足野外无网络作业。
4. **中继转发模式**：也可不接硬件模块，直接拉取上游 NTRIP Caster 的差分流并在本地再分发。

![实物接线参考](docs/images/RTKBASE.webp)

> 按上图接好硬件，并将测量型 RTK 天线稳固安装于视野开阔的室外位置。

---

## 核心特性

- **两种数据源（二选一）**
  - **串口模式（`serial`）**：三级候选自动扫描（用户配置 → 标定确认速率 → 全档位扫描），RTCM3 优先、NMEA 校验和兜底；默认 `115200` 起扫，内置可中途取消的共享串口扫描器。
  - **中继模式（`relay`）**：支持 NTRIP v1/v2 自动协商（`auto` 优先 v2 降级 v1），配置页支持一键拉取上游 `SOURCETABLE` 下拉选择挂载点。
- **三大独立出口（1:N 扇出，互不阻塞）**
  - 任意勾选组合，亦可全部关闭仅做本地信号与星图监控。
  - 每个出口拥有独立线程与有界队列背压策略；任意出口断线、超时或被拒都不会拖慢数据源或其他出口。
- **工程级数据面加固**
  - **两级数据源门闸 + 15 秒断流熔断**：先确认数据源存活再开出口，确认解出合法 RTCM3 帧再放行云端认证；模块拔出或上游停流超过 15 秒时上传端主动退场，避免云端反复踢源。
  - **RTCM3 帧级 CRC24Q 完整性闸**：上传出口默认开启（`caster_crc_gate=1`），在发往上游前逐帧校验 CRC24Q 并剔除坏帧，不误伤非 RTCM 透传流。
  - **三套独立指数退避**：网络类（`2→30s`）、认证类（`30→300s`）、中继 EOF（`2→60s`）分开调度，带随机抖动。
- **网页端一键标定（`/calibrate`）**
  - 无需厂家 Windows 上位机，直接在浏览器完成天线相位中心（APC）测量与写入。
  - 通过进程内串口租约（`Port Lease` + 2s 心跳 / 30s 看门狗兜底）让数据面安全让位，标定结束或异常退出自动恢复推流。
  - 四种互斥路径：**CORS 差分标定**（厘米级，含 GGA 位置冻结 + 60s 静置预热 + 分箱主簇中位数求解 + RTCM 1005 播发比对）、**Survey-in 自收敛**（固件托管，下发确认即结束）、**只写已知坐标 / 复用历史**、**只测坐标**。
  - 写类标定对 LG290P 自动统一串口至 `115200 bps`，避免 Amlogic S905L3b + CH340 等主机在 460800 下产生约 40% 坏帧的问题。
- **零门槛运维与安全设计**
  - **非侵入式引导条**：配置页与标定页内置「下一步」引导，自动提示当前待完成操作。
  - **Web 在线升级（`/upgrade`）**：并发探测 GitCode 镜像与 GitHub 官方源，自动执行语法/导入/契约测试校验、SQLite 在线备份、替换重启与健康检查，任一步骤失败自动回滚。
  - **安全边界**：PBKDF2-SHA256 口令存储、IP+用户名双桶登录限速、跨站写请求拦截、未登录状态页自动脱敏精确坐标与日志；卸载与密码重置刻意只保留 SSH 命令行入口。
  - **局域网固定地址（mDNS）**：自动广播 `http://2rtk.local:5757`（冲突自动退让为 `2rtk-2.local`），DHCP 换 IP 无需重找。

---

## 实机界面预览

**状态首页（`/`）** —— 数据源、观测卫星与星座、RTCM 电文频率、三大出口实时状态、系统日志、高德/OSM 地图与多频段信号柱状图一目了然：

![状态首页](docs/images/manual/04-status-live.png)

**运行设置（`/config`）** —— 数据源串口扫描、NTRIP v1/v2 凭据配置与三大独立出口开关：

![运行设置](docs/images/manual/03-config-filled.png)

**一键标定（`/calibrate`）** —— 扫描识别模块后按硬件能力解锁对应的四种互斥标定路径：

![一键标定](docs/images/manual/06-calibrate.png)

---

## 一键安装

SSH 或直接登录 Linux / Armbian 设备（Debian / Ubuntu 系，Python 3.8+），粘贴**这一整行**回车执行：

```bash
sudo apt-get install -y git && sudo rm -rf /tmp/2rtk-install && (sudo git clone --depth 1 https://gitcode.com/rampump/NTRIPserver.git /tmp/2rtk-install || (sudo rm -rf /tmp/2rtk-install && sudo git clone --depth 1 https://github.com/Rampump/2RTKserver.git /tmp/2rtk-install)) && sudo bash /tmp/2rtk-install/install.sh
```

- 优先从国内 GitCode 镜像拉取，连不上自动回退 GitHub；自动创建独立虚拟环境 `/opt/2RTKserver/venv` 并注册 `2rtkserver.service` 开机自启。
- 安装完成后，在浏览器打开：
  - **本机 IP**：`http://<设备IP>:5757`
  - **固定地址**：`http://2rtk.local:5757`（Windows / macOS / iOS / Linux；安卓与鸿蒙请用 IP）
- 默认管理员账号密码均为 **`admin`**，首次登录后请立即在顶部导航「修改密码」中更换。

> **完整图文操作手册**：请阅读 **[使用手册（USAGE.zh.md）](USAGE.zh.md)** —— 涵盖登录、串口扫描、配置推流、三大出口、网页标定、流动站接入、在线升级与故障排查。

---

## 系统架构与数据流

```text
   [ 室外测量型 GNSS 天线（稳固安装） ]
                    │ 馈线
                    ▼
   [ RTK 接收机模块：USB / UART 串口 ]   （或中继模式：上游 NTRIP Caster）
                    │
                    ▼
   ┌──────────────────────────────────────────────────────────────┐
   │  2RTK NTRIP Server (Armbian / Linux, Web :5757)              │
   │                                                              │
   │  Source (serial / relay) ──▶ 数据源门闸 & 流分类             │
   │                                    │                         │
   │                                    ▼  1:N 非阻塞扇出          │
   │         ┌──────────────────┬───────┴────────┬─────────────┐  │
   │         ▼                  ▼                ▼             ▼  │
   │   ② 本地 Caster      ③ 无线电数传      ① 云端上传     RTCM 解析 │
   │   :2102 / 2RTK       第二 USB 串口     CRC24Q 闸     星图/地图  │
   │   (NTRIP v1/v2)      (透明广播)        (v1/v2)       WebSocket│
   └─────────┼──────────────────┼────────────────┼────────────────┘
             ▼                  ▼                ▼
      局域网流动站/手簿     野外电台流动站    云端 Caster (2rtk.net 等)
```

### 三个出口对比

| 出口 | 协议与作用 | 默认配置 | 凭据说明 |
|---|---|---|---|
| **① 上传上游 Caster** | NTRIP 1.0 `SOURCE` / NTRIP 2.0 `POST` (chunked)，自动重连 + CRC24Q 闸 | 对端 `host:2101/mount`（不占本机端口） | v1 填「挂载点上传密码」；v2 填「用户名 + 用户密码」；两套互不混用 |
| **② 本地 NTRIP Caster** | 本机监听，供局域网流动站直连，支持 NTRIP v1/v2 与源表 | 本机 `0.0.0.0:2102`（最多 16 客户端） | 固定品牌凭据：挂载点 `2RTK`，账号 `2RTK`，密码 `2RTK` |
| **③ 无线电数传透传** | 单向透明字节透传到 USB 数传电台，无网络直连 | 独立串口 `@ 115200` | 无需账号密码，两端电台频点与空口速率一致即可 |

---

## 硬件要求与 GNSS 模块支持矩阵

### 基础硬件
- **天线**：测量型 / 大地型 GNSS 天线，必须稳固安装于视野开阔处。差分精度直接取决于**天线相位中心（APC）坐标**的准确度；天线一旦移位，必须重新标定。
- **主机**：刷有 Armbian / Debian / Ubuntu 的旧机顶盒、玩客云、树莓派、香橙派或任意 x86 小主机，512 MB 内存即可流畅运行。
- **串口速率建议**：优先使用 **`115200 bps`**（MSM4/MSM7 带宽占用低于 10%，且规避 Amlogic S905L3b + CH340 在 460800 下的硬件级高坏帧率问题）。

### 网页标定内置驱动支持矩阵

> **任意能通过串口输出 RTCM3 的基站模块**（如 Septentrio、Trimble、各类板卡等）都可以直接作为数据源推流；下表仅针对 `/calibrate` **网页一键标定**的内置命令驱动：

| 模块型号 | 驱动角色 | 支持的标定方式 | 默认波特率 | 验证状态 |
|---|---|---|---|---|
| **Quectel LG290P** | 双模（基站/流动站） | CORS / Survey-in / 写入已知坐标 / 只测坐标 | `115200`（写类自动统一） | **已深度真机验证**（Windows + Armbian 全链路） |
| **u-blox ZED-F9P** | 双模（UBX 二进制） | CORS / Survey-in / 写入已知坐标 / 只测坐标 | `38400` | **已真机验证**（全套 UBX 键表经快照交叉校验） |
| **Quectel LC29H(BS)** | 单模（纯基准站） | Survey-in / 写入已知坐标 | `115200` | **已真机联调**（内置 12 条跨型号隔离契约测试） |
| **Unicore N4 系列**（UM960 / UM980 / UM960L） | 双模（UM960L 为单模） | UM960/980 全 4 种；UM960L 为 Survey-in / 写入已知坐标 | `115200` | **按 R1.4 官方手册实现，尚未真机验证** |
| **如般微 M216Q / M210Q**（千寻 QX 平台） | 流动站（只读驱动） | 只测坐标（`external_rover`） | `115200` | **查询命令已真机实测**（写命令未开放） |
| **其他 / 未知模块**（`PassiveDriver`） | 只读 NMEA | 只测坐标（不发送任何写命令） | 自动扫描 | 通用兜底 |

> **关于「只测坐标」的重要说明**：若连接的是已知双模模块且当前处于基准站模式，选择「只测坐标」时程序会先执行**恢复出厂**清空 NVM 以切回流动站，且不保留原配置备份；未知模块则仅被动读 NMEA，不改模块配置。

---

## 日常运维速查

### 服务管理与日志

```bash
sudo 2rtkserver start | stop | restart | status
journalctl -u 2rtkserver -f            # 实时查看 systemd 日志
tail -f /opt/2RTKserver/server.log     # 查看本地轮转日志（1 MB × 3）
```

### 升级（推荐网页一键升级）

- **网页升级**：登录 Web → 顶部导航「检查更新」（`/upgrade`）→ 检查更新 → 一键升级（全自动备份、测试验证、失败自动回滚）。
- **命令行升级**（请勿使用 `install.sh` 升级，也不要在 `/opt/2RTKserver` 目录内直接执行 `update.sh`）：

```bash
sudo rm -rf /tmp/2rtk-update && (sudo git clone --depth 1 https://gitcode.com/rampump/NTRIPserver.git /tmp/2rtk-update || (sudo rm -rf /tmp/2rtk-update && sudo git clone --depth 1 https://github.com/Rampump/2RTKserver.git /tmp/2rtk-update)) && sudo bash /tmp/2rtk-update/update.sh
```

### 卸载与忘记密码（仅限 SSH）

```bash
# 卸载（卸载前自动询问并将配置库、标定库与运行资料备份到 /root/）
sudo bash /opt/2RTKserver/uninstall.sh

# 重置管理员密码回 admin/admin 与默认连接配置（默认保留标定坐标库）
sudo systemctl stop 2rtkserver
sudo /opt/2RTKserver/venv/bin/python /opt/2RTKserver/reset_config.py --yes --restart
```

---

## 工程质量与维护

- **零编译、零容器**：纯 Python（Flask + flask-sock + pyserial + pyrtcm + zeroconf）+ 双 SQLite WAL 库（`2RTKserver.db` 配置库 + `calibration.db` 测绘资产库）。
- **模块化隔离**：删除 `rtkserver/calibration/` 标定包后核心推流程序依然完整可运行；各 GNSS 驱动完全自治，禁止跨型号逻辑渗透。
- **705 条自动化测试**：覆盖核心门闸、CRC 完整性、NTRIP v1/v2 线协议、本地 Caster 兼容性、串口波特率规范化、UBX 键表校验、标定状态机与安全鉴权；GitHub Actions 持续验证 Linux（Python 3.8 / 3.9 / 3.11 / 3.12）与 Windows（Python 3.12）及全部 Shell 脚本语法。
- **操作指南**：详见 **[USAGE.zh.md（完整图文使用手册）](USAGE.zh.md)**。

---

## 许可与致谢

本项目以 [GNU GPLv3](LICENSE) 开源发布，任何分发的衍生作品必须保持 GPLv3 许可。

- **作者**：文七（Wen Qi）— `i@jia.by`
- 感谢 **RTKBase** 项目展示了自建基准站的优秀范式，感谢 **RTKLIB** 与 **pyrtcm** 社区提供的协议细节。
- 欢迎提交 Issue 与 PR，尤其欢迎不同开发板与更多 GNSS 接收机型号的实机测试反馈。
