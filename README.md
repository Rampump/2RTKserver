# 2RTK NTRIP Server

`v3.1.4` · `GPLv3` · `Linux / Armbian` · `Python 3.8+` · `UI: English / 中文` · `705 Tests`

**English** · [中文](README.zh.md)

> **One RTK module + one Armbian mini-host + broadband = your own GNSS RTK base station.**

Connect a base-capable GNSS/RTK receiver over USB or UART to an Armbian TV box, OneCloud, Raspberry Pi, Orange Pi, or any x86 mini PC to run a self-contained, zero-build RTK base station appliance:

1. **Upstream NTRIP Upload**: Push RTCM3 corrections to your own NTRIP caster (e.g. [Rampump/NTRIPcaster](https://github.com/Rampump/NTRIPcaster)), [2RTK Test Caster](https://2rtk.com/test-caster/), or RTK2GO — supporting both **NTRIP 1.0 (`SOURCE`)** and **NTRIP 2.0 (`POST` + chunked)**.
2. **Built-in LAN NTRIP Caster**: Serve the exact same correction stream on your local network so handhelds, rovers, and UAV ground stations connect directly without traversing the internet.
3. **USB Radio Datalink**: Transparently forward raw RTCM3 bytes to a second USB serial port connected to a 433/900 MHz data radio for offline field work.
4. **NTRIP Relay Mode**: Pull a mountpoint from an upstream NTRIP caster and redistribute it locally or over radio without attaching a physical GNSS module.

![Hardware reference](docs/images/RTKBASE.webp)

> Wire the hardware as shown above and mount your survey-grade GNSS antenna firmly outdoors with a clear sky view.

---

## Key Features

- **Two Data Sources (Pick One)**
  - **Serial (`serial`)**: 3-tier candidate auto-scan (configured port → calibration-confirmed baud → full sweep), RTCM3-first with NMEA checksum fallback; defaults to `115200 bps` and includes a cancellable shared port scanner in the Web UI.
  - **Relay (`relay`)**: Supports NTRIP v1/v2 auto-negotiation (`auto` tries v2 then falls back to v1) with one-click upstream `SOURCETABLE` fetching.
- **Three Independent Outlets (1:N Non-Blocking Fan-Out)**
  - Enable any combination — or disable all three for local satellite and signal monitoring only.
  - Each outlet runs on its own thread with bounded queues and backpressure isolation so one stalled upstream never blocks the serial port or other outlets.
- **Hardened Data Plane**
  - **Two-Stage Source Gate & 15s Stall Breaker**: Outlets wait for live source bytes before starting; upstream caster upload waits for CRC-verified RTCM3 frames and gracefully disconnects if the source stalls for >15 seconds.
  - **RTCM3 Frame-Level CRC24Q Gate**: Enabled by default (`caster_crc_gate=1`) on upstream upload to drop corrupted RTCM3 frames before transmission while leaving non-RTCM streams untouched.
  - **Separate Exponential Backoffs**: Distinct backoff schedules for network (`2→30s`), authentication (`30→300s`), and relay EOF (`2→60s`) with jitter.
- **Web Calibration (`/calibrate`)**
  - Survey your antenna phase center (APC) and configure the receiver right from the browser — no Windows vendor software required.
  - Uses an in-process **Port Lease** (2s heartbeat + 30s watchdog) so the data plane yields cleanly and always resumes automatically.
  - Four mutually exclusive modes: **CORS Differential Calibration** (cm-level, with GGA position freeze, 60s warmup settle, binned main-cluster median solver, and RTCM 1005 readback verification), **Survey-in** (firmware-hosted set-and-forget), **Write Known Coordinate / Reuse History**, and **Measure Only**.
  - Write calibrations automatically normalize Quectel LG290P to `115200 bps` to eliminate the ~40% RTCM CRC corruption observed at `460800 bps` on Amlogic S905L3b + CH340 hosts.
- **Operations & Security Built In**
  - **Non-Intrusive Page Guides**: Built-in "Next Step" banners on Config and Calibration pages.
  - **One-Click Web Upgrade (`/upgrade`)**: Probes GitCode and GitHub mirrors in parallel, runs syntax/import/contract tests before swapping files, creates online SQLite snapshots, and rolls back automatically on failure.
  - **Defense in Depth**: PBKDF2-SHA256 password hashing, dual-bucket login rate limiting (IP+user & IP), cross-site write protection, anonymous coordinate/log redaction; uninstall and password reset are intentionally SSH-only.
  - **mDNS Fixed LAN Address**: Announces `http://2rtk.local:5757` (auto-falls back to `2rtk-2.local` on collision).

---

## Screenshots

**Status Dashboard (`/`)** — live source status, constellations & satellite count, RTCM message rates, all three outlets, real-time logs, map, and multi-band C/N0 bars:

![Status page](docs/images/manual/04-status-live.png)

**Configuration (`/config`)** — shared serial port scanner, NTRIP v1/v2 credentials, and three independent outlets:

![Configuration page](docs/images/manual/03-config-filled.png)

**Calibration (`/calibrate`)** — automatic receiver detection unlocking the four mutually exclusive calibration paths:

![Calibration page](docs/images/manual/06-calibrate.png)

---

## One-Line Install

SSH into your Debian / Ubuntu / Armbian host (Python 3.8+) and run:

```bash
sudo apt-get install -y git && sudo rm -rf /tmp/2rtk-install && (sudo git clone --depth 1 https://gitcode.com/rampump/NTRIPserver.git /tmp/2rtk-install || (sudo rm -rf /tmp/2rtk-install && sudo git clone --depth 1 https://github.com/Rampump/2RTKserver.git /tmp/2rtk-install)) && sudo bash /tmp/2rtk-install/install.sh
```

- Tries the GitCode mirror first and falls back to GitHub; creates an isolated `/opt/2RTKserver/venv` and enables `2rtkserver.service`.
- Open the Web UI at:
  - **Device IP**: `http://<device-ip>:5757`
  - **mDNS Address**: `http://2rtk.local:5757` (Windows / macOS / iOS / Linux; use IP on Android)
- Default credentials: **`admin` / `admin`** — change the password immediately after first login.

> **Complete Illustrated User Manual**: see **[USAGE.zh.md](USAGE.zh.md)** (中文) for step-by-step setup, serial scanning, outlet configuration, web calibration, rover connection, and troubleshooting.

---

## Architecture & Data Flow

```text
   [ Outdoor Survey-Grade GNSS Antenna (Fixed Mount) ]
                       │ coax
                       ▼
   [ RTK Receiver Module: USB / UART Serial ]   (or Relay: Upstream NTRIP Caster)
                       │
                       ▼
   ┌─────────────────────────────────────────────────────────────────┐
   │  2RTK NTRIP Server (Armbian / Linux, Web :5757)                 │
   │                                                                 │
   │  Source (serial / relay) ──▶ Source Gate & Stream Classifier    │
   │                                       │                         │
   │                                       ▼  1:N Non-Blocking Fan   │
   │         ┌───────────────────┬─────────┴────────┬─────────────┐  │
   │         ▼                   ▼                  ▼             ▼  │
   │   ② Local Caster      ③ Radio Bridge     ① Upstream Push   Parser│
   │   :2102 / 2RTK        2nd USB Serial     CRC24Q Gate       UI/WS │
   │   (NTRIP v1/v2)       (Transparent)      (NTRIP v1/v2)           │
   └─────────┼───────────────────┼──────────────────┼─────────────────┘
             ▼                   ▼                  ▼
       LAN Rovers/UAVs     Field Radio Rovers   Cloud Caster (2rtk.net, etc.)
```

### Outlets Summary

| Outlet | Role & Protocol | Default | Credentials |
|---|---|---|---|
| **① Upstream Caster Upload** | NTRIP 1.0 `SOURCE` / NTRIP 2.0 `POST` (chunked), auto-reconnect + CRC24Q gate | Remote `host:2101/mount` (outbound only) | v1: mount password; v2: username + user password (strictly separated) |
| **② Local NTRIP Caster** | LAN server supporting NTRIP v1/v2 version mirroring & dynamic `SOURCETABLE` | `0.0.0.0:2102` (up to 16 clients) | Fixed brand credentials: mount `2RTK`, user `2RTK`, pass `2RTK` |
| **③ USB Radio Datalink** | One-way raw byte passthrough to a USB data radio | Separate serial port `@ 115200` | None required (match radio frequency & air rate) |

---

## Hardware & Receiver Support Matrix

- **Antenna**: Geodetic/survey-grade antenna on a rigid outdoor mount. Base corrections are relative to the **Antenna Phase Center (APC)** — moving the antenna invalidates the base coordinate.
- **Host**: Armbian TV box, OneCloud, Raspberry Pi, Orange Pi, or x86 mini PC (512 MB RAM is plenty).
- **Baud Rate**: `115200 bps` is recommended (easily carries MSM4/MSM7 at <10% link utilization while avoiding CH340 high-baud corruption on S905L3b hosts).

### Built-in Web Calibration Drivers

> **Any GNSS receiver that outputs RTCM3 over serial** (Septentrio, Trimble, etc.) works as a data source. The table below covers built-in `/calibrate` command drivers:

| Receiver Model | Role | Supported Calibration Modes | Default Baud | Verification Status |
|---|---|---|---|---|
| **Quectel LG290P** | Dual-mode | CORS / Survey-in / Manual / Measure-only | `115200` (auto-normalized on write) | **Extensively field-tested** (Windows + Armbian) |
| **u-blox ZED-F9P** | Dual-mode (UBX) | CORS / Survey-in / Manual / Measure-only | `38400` | **Field-tested** (UBX key table cross-checked) |
| **Quectel LC29H(BS)** | Base-only | Survey-in / Manual | `115200` | **Field-tested** (12 cross-model isolation tests) |
| **Unicore N4 Series** (UM960 / UM980 / UM960L) | Dual-mode (UM960L base-only) | UM960/980: all 4; UM960L: Survey-in / Manual | `115200` | **Implemented from R1.4 manual, not yet field-tested** |
| **Reborn M216Q / M210Q** (QX) | Rover (read-only) | Measure-only (`external_rover`) | `115200` | **Query commands field-tested** (writes disabled) |
| **Other / Unknown** (`PassiveDriver`) | Read-only NMEA | Measure-only (no write commands sent) | Auto-scan | Generic fallback |

> **Note on Measure-Only**: For a known dual-mode receiver currently in base mode, Measure-Only performs a **factory reset** (clearing NVM) to return to rover mode without keeping a backup. Unknown receivers are read passively via NMEA without modifying settings.

---

## Operations Quick Reference

```bash
# Service management & logs
sudo 2rtkserver start | stop | restart | status
journalctl -u 2rtkserver -f
tail -f /opt/2RTKserver/server.log

# CLI upgrade (prefer Web UI /upgrade; never run update.sh from inside /opt/2RTKserver)
sudo rm -rf /tmp/2rtk-update && (sudo git clone --depth 1 https://gitcode.com/rampump/NTRIPserver.git /tmp/2rtk-update || (sudo rm -rf /tmp/2rtk-update && sudo git clone --depth 1 https://github.com/Rampump/2RTKserver.git /tmp/2rtk-update)) && sudo bash /tmp/2rtk-update/update.sh

# Uninstall (SSH-only; backs up DBs & calibration state to /root/)
sudo bash /opt/2RTKserver/uninstall.sh

# Reset forgotten admin password to admin/admin (keeps calibration.db by default)
sudo systemctl stop 2rtkserver
sudo /opt/2RTKserver/venv/bin/python /opt/2RTKserver/reset_config.py --yes --restart
```

> **Serial permissions**: The installed service runs as root by default, so serial access works out of the box. For manual non-root runs, add that user to the `dialout` group and re-login.

---

## Engineering & Quality

- **Zero build, zero containers**: Pure Python (Flask + flask-sock + pyserial + pyrtcm + zeroconf) + two SQLite WAL databases (`2RTKserver.db` for config, `calibration.db` for surveyed site assets).
- **Decoupled Architecture**: Deleting `rtkserver/calibration/` leaves the core NTRIP server fully functional.
- **705 Automated Tests**: Covering source gates, CRC24Q integrity, NTRIP v1/v2 wire protocol, local caster socket compatibility, baud normalization, UBX key validation, calibration state machine, and web security; CI runs across Linux (Python 3.8–3.12) and Windows (Python 3.12).
- **Operator Manual**: see **[USAGE.zh.md](USAGE.zh.md)**.

---

## License & Credits

Licensed under [GNU GPLv3](LICENSE). Derivative distributions must remain GPLv3.

- **Author**: Wen Qi (文七) — `i@jia.by`
- Thanks to **RTKBase**, **RTKLIB**, and **pyrtcm** for inspiration and protocol references.
- Issues and PRs are welcome — especially field reports from additional boards and GNSS receivers.
