#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2RTK NTRIP Server 升级 / 卸载执行器（独立进程，自包含单文件）。

为什么必须是一个「独立于服务的进程」：
    Web 进程自己执行升级，第一件事就是 `systemctl stop 2rtkserver`——把自己杀掉，
    后面的复制、启动、回滚全部不会发生，设备会停在一个半新半旧、服务已停的状态。
    所以升级动作必须交给服务之外的进程。由 Web 侧用 `systemd-run` 拉起一个
    transient unit（--collect），它不在 2rtkserver.service 的 cgroup 里，
    停服务不会波及它。

为什么是单文件、只用标准库：
    升级过程中 `rtkserver/` 整个目录会被替换。执行器若 import 项目内模块，
    替换后这些模块的源码已变，后续 import 会拿到新代码甚至 ModuleNotFoundError。
    本文件只依赖 Python 标准库，且由 Web 侧复制到 `<安装目录>/.upgrade/runner.py` 后执行，
    自身不参与替换，全程稳定。

状态协议：
    `<安装目录>/.upgrade/state.json` 是执行器与 Web 前端之间唯一的通道，
    原子写入（tmp + rename）。字段：
        stage     当前阶段（见 STAGE_TEXT）
        progress  0-100
        message   给用户看的一句话
        error     失败原因（成功时为空）
        rolled_back 是否已回退到升级前的版本
        from/to   版本信息
        finished_at 结束时间，非空即代表本次任务已终结
    服务在升级期间会停止，前端靠轮询这个文件（经 Web API）得知进度。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

# ==================== 常量 ====================
STAGE_TEXT = {
    'queued': '排队中',
    'fetching': '正在获取新版本',
    'verifying': '正在校验新版本',
    'backing_up': '正在备份当前版本',
    'stopping': '正在停止服务并释放端口',
    'applying': '正在替换程序文件',
    'deps': '正在更新依赖',
    'starting': '正在启动服务',
    'health': '正在等待服务就绪',
    'success': '升级完成',
    # 源上的提交与本地相同：没换任何文件，所以不能说"升级完成"
    'up_to_date': '无需升级',
    'failed': '升级失败',
    'rolling_back': '正在回退到升级前的版本',
    'rolled_back': '已回退到升级前的版本',
    'uninstalling': '正在卸载',
    'uninstalled': '卸载完成',
}

# 需要从新版本复制到安装目录的条目（与 update.sh 的白名单保持一致）
# 不含 `tests`：测试套件不随发布包分发（见 .gitignore），升级验证只做
# 语法编译 + 导入冒烟；`verify()` 对 tests 目录有 isdir 判断，缺失时自动跳过。
SYNC_ITEMS = [
    'server.py', 'rtkserver', 'reset_config.py', 'requirements.txt',
    'install.sh', 'uninstall.sh', 'update.sh', '2rtkserver.service.in',
    'README.md', 'README.zh.md', 'USAGE.zh.md', 'LICENSE',
    'templates', 'static', 'docs', 'VERSION',
]

# 升级时绝对不能被覆盖的东西：虚拟环境、配置库、会话密钥、升级工作目录、日志
# `calibration.db` 是**用户的标定资产**（天线相位中心坐标），升级一次弄丢就等于
# 让所有下游流动站失去基准。它和 `.calibration/`（租约/备份/状态）都必须显式列出，
# 否则哪天 SYNC_ITEMS 里多一个通配就会把它覆盖掉（方案 §12.1.1）。
KEEP_NAMES = {'venv', '2RTKserver.db', '2RTKserver.db.bak', '2RTKserver.db.temp',
              # 配置库的 WAL/SHM 也必须排除出 tar：它们由 sqlite backup API
              # 统一 snapshot 到 db-*.db 单文件里。若随 tar 一起进备份，
              # 回滚时会先解包旧 WAL、再用单文件快照覆盖主库，两者不同源。
              '2RTKserver.db-wal', '2RTKserver.db-shm',
              '.secret_key', '.upgrade', 'server.log', '__pycache__',
              'calibration.db', 'calibration.db-wal', 'calibration.db-shm',
              '.calibration'}

CALIBRATION_DB = 'calibration.db'

BACKUP_KEEP = 3          # 最多保留几份备份
PROBE_TIMEOUT = 15       # 单个升级源探活超时（并发探测，取最先可用的源）
CLONE_TIMEOUT = 300      # git clone 超时（秒）
PORT_FREE_TIMEOUT = 30   # 停服后等端口释放的超时
HEALTH_TIMEOUT = 90      # 启动后等 Web 端口可访问的超时

# 源与本地提交的关系
REL_NEWER = 'newer'      # 与本地不同 —— 这才是真正"有更新"
REL_SAME = 'same'        # 与本地相同 —— 拉下来等于什么都没换


def same_commit(a, b):
    """两个提交串是否指向同一个提交（按前缀比，最多 12 位）。

    与 `service.same_commit()` 是同一份逻辑，**故意重复**：本文件会被复制到
    `.upgrade/` 独立运行，不能 import 项目内模块（否则升级替换 `rtkserver/`
    之后 import 会拿到新代码甚至 ModuleNotFoundError）。改这里时记得同步另一处。

    `git rev-parse --short` 默认 7 位、`git ls-remote` 我们取 12 位，
    直接 `==` 会让"本地 1916a22 / 远端 1916a2262fde"永远不相等。
    """
    a = (a or '').strip().lower()
    b = (b or '').strip().lower()
    if not a or not b:
        return False
    n = min(len(a), len(b), 12)
    return a[:n] == b[:n]


def rank_sources(probed, local_commit, order):
    """把探测结果排成尝试顺序：**先"与本地不同"的，再"与本地相同"的**。

    2026-11-13 真机事故（192.168.1.71）：GitCode 镜像停在 a8d6469，GitHub 已有
    1916a22，本地也是 a8d6469。源顺序是 gitcode 优先，于是`fetch()` 克隆了第一个
    可达源 —— **停服务、换文件、重启，装回来的还是 a8d6469**，却报"升级成功"。
    下次检查依旧提示有更新，用户看到的就是"明明版本一样还让我升级"。

    所以选源不能只看"能不能连上"，必须看"这个源上的提交和本地是不是同一个"。
    返回 `[(url, commit, relation), ...]`，同组内保持配置顺序（sort 是稳定的）。
    探测失败或没有提交信息的源直接剔除。
    """
    ranked = []
    for url in order or []:
        ok, commit, _err = (probed or {}).get(url, (False, '', '未探测'))
        if not ok or not commit:
            continue
        if not local_commit:
            # 本机没记录安装提交：无从判断，按配置顺序试（保持老行为）
            ranked.append((url, commit, REL_NEWER))
        elif same_commit(commit, local_commit):
            ranked.append((url, commit, REL_SAME))
        else:
            ranked.append((url, commit, REL_NEWER))
    ranked.sort(key=lambda item: 0 if item[2] == REL_NEWER else 1)
    return ranked


def backup_db_online(src, dst):
    """用 SQLite 在线备份 API 生成**单一一致快照**，返回是否成功。

    为什么不用 shutil.copy2 逐个拷 .db / -wal / -shm：
    两个库都跑在 WAL 模式，最近的事务可能只在 -wal 里，而 backup() 发生在
    systemctl stop **之前**（服务仍可能写入）。三次独立 copy 会在不同瞬间
    取样，拼出来的主库+WAL 可能互相矛盾，回滚后轻则丢最新配置/标定记录，
    重则 `database disk image is malformed`。

    sqlite3.Connection.backup() 在源库有并发写时也能拿到事务一致的快照，
    且目标文件已包含 WAL 内容，不需要再带 -wal/-shm。
    做成模块级函数而非实例方法：_copy_calibration_db 会被测试用替身对象调用，
    不依赖 self 才能让替身保持简单。
    """
    if not os.path.exists(src):
        return False
    try:
        import sqlite3
        src_conn = sqlite3.connect(src)
        dst_conn = sqlite3.connect(dst)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return True
    except Exception:                                 # noqa: BLE001 - 备份失败不该中断升级
        return False


class Runner:
    def __init__(self, plan_path):
        with open(plan_path, 'r', encoding='utf-8') as f:
            self.plan = json.load(f)
        self.install_dir = self.plan['install_dir'].rstrip('/')
        self.service = self.plan.get('service', '2rtkserver')
        self.work_dir = os.path.join(self.install_dir, '.upgrade')
        self.state_path = os.path.join(self.work_dir, 'state.json')
        self.log_path = os.path.join(self.work_dir, 'upgrade.log')
        # 健康检查固定打 Web 端口。不能拿 ports[0] 糊弄：
        # 端口列表里还有本地 Caster（2102），一旦顺序变了就会去敲错端口。
        self.web_port = int(self.plan.get('web_port') or 5757)
        self.staging = os.path.join(self.work_dir, 'staging')
        self.backup_dir = os.path.join(self.work_dir, 'backups')
        self.python = os.path.join(self.install_dir, 'venv', 'bin', 'python3')
        if not os.path.exists(self.python):
            self.python = sys.executable
        self.state = {}
        self._log_to_file = True

    # ---------- 状态与日志 ----------
    def log(self, msg, level='INFO'):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level}] {msg}"
        print(line, flush=True)
        if not self._log_to_file:
            return
        try:
            os.makedirs(self.work_dir, exist_ok=True)
            with open(self.log_path, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except OSError:
            pass

    def set_state(self, stage, progress=None, message=None, **extra):
        self.state.update({
            'stage': stage,
            'stage_text': STAGE_TEXT.get(stage, stage),
            'pid': os.getpid(),
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        })
        if progress is not None:
            self.state['progress'] = progress
        if message is not None:
            self.state['message'] = message
        self.state.update(extra)
        try:
            os.makedirs(self.work_dir, exist_ok=True)
            tmp = self.state_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except OSError as e:
            self.log(f"写状态文件失败: {e}", 'WARN')

    # ---------- 系统命令 ----------
    def run(self, cmd, timeout=60, cwd=None, env=None, check=False):
        """执行命令，返回 (rc, 输出)。异常一律转成 rc=-1，不向上抛。"""
        full_env = os.environ.copy()
        full_env.setdefault('LC_ALL', 'C')
        if env:
            full_env.update(env)
        self.log('执行: ' + ' '.join(cmd) if isinstance(cmd, list) else f'执行: {cmd}')
        try:
            p = subprocess.run(cmd, cwd=cwd, env=full_env, timeout=timeout,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            out = p.stdout.decode('utf-8', 'replace').strip()
            if out:
                for line in out.splitlines()[-40:]:
                    self.log('  | ' + line)
            if check and p.returncode != 0:
                self.log(f"命令返回非零: {p.returncode}", 'ERROR')
            return p.returncode, out
        except subprocess.TimeoutExpired:
            self.log(f"命令超时({timeout}s): {cmd}", 'ERROR')
            return -1, 'timeout'
        except Exception as e:  # noqa: BLE001
            self.log(f"命令执行异常: {e}", 'ERROR')
            return -1, str(e)

    # ---------- 端口 ----------
    def port_owners(self, port):
        """返回监听该端口的 pid 列表。"""
        rc, out = self.run(['ss', '-H', '-ltnp', f'sport = :{int(port)}'], timeout=10)
        if rc != 0 or not out:
            return []
        return [int(m) for m in re.findall(r'pid=(\d+)', out)]

    def wait_ports_free(self, ports, timeout=PORT_FREE_TIMEOUT):
        """等端口真正释放——这是升级最容易翻车的地方。

        服务进程退出 ≠ 端口立刻可用：线程还在收尾、socket 还在 TIME_WAIT、
        或者旧进程根本没退干净。不确认就复制文件、再启动，就会在 bind 时拿到
        EADDRINUSE，表现为「升级完打不开网页，但 systemctl 显示 active」。
        """
        ports = [int(p) for p in ports if p]
        deadline = time.time() + timeout
        while time.time() < deadline:
            busy = {p: self.port_owners(p) for p in ports}
            busy = {p: pids for p, pids in busy.items() if pids}
            if not busy:
                self.log(f"端口已全部释放: {ports}")
                return True
            time.sleep(0.5)
        # 超时：说明有残留进程还占着，直接按 pid 强清
        self.log(f"端口仍被占用 {busy}，开始强制清理", 'WARN')
        for port, pids in busy.items():
            for pid in pids:
                self.run(['kill', '-TERM', str(pid)], timeout=10)
        time.sleep(3)
        busy2 = {p: self.port_owners(p) for p in ports}
        busy2 = {p: pids for p, pids in busy2.items() if pids}
        for port, pids in busy2.items():
            for pid in pids:
                self.run(['kill', '-9', str(pid)], timeout=10)
        time.sleep(1.5)
        left = {p: self.port_owners(p) for p in ports}
        left = {p: pids for p, pids in left.items() if pids}
        if left:
            self.log(f"强制清理后仍被占用: {left}", 'ERROR')
            return False
        self.log("强制清理后端口已释放")
        return True

    # ---------- 服务 ----------
    def stop_service(self):
        # stop 之后必须再确认一次进程真的没了：systemd 的 stop 在超时后
        # 会升级为 SIGKILL，但 20 秒的 TimeoutStopSec 内它仍返回成功。
        self.run(['systemctl', 'stop', self.service], timeout=90)
        for _ in range(40):
            rc, out = self.run(['systemctl', 'is-active', self.service], timeout=10)
            if out.strip() not in ('active', 'activating', 'deactivating'):
                self.log(f"服务状态: {out.strip()}")
                return True
            time.sleep(0.5)
        return False

    def start_service(self):
        rc, _ = self.run(['systemctl', 'start', self.service], timeout=90)
        return rc == 0

    def health_check(self, port, timeout=HEALTH_TIMEOUT):
        """等 Web 端口返回 HTTP 响应，才算真的起来了。"""
        deadline = time.time() + timeout
        url = f'http://127.0.0.1:{int(port)}/login'
        while time.time() < deadline:
            rc, out = self.run(['systemctl', 'is-active', self.service], timeout=10)
            if out.strip() == 'failed':
                self.log("服务处于 failed 状态", 'ERROR')
                return False
            try:
                with urllib.request.urlopen(url, timeout=4) as r:
                    if r.status in (200, 302):
                        self.log(f"健康检查通过（HTTP {r.status}）")
                        return True
            except urllib.error.HTTPError as e:
                if e.code in (200, 302, 401, 403):
                    self.log(f"健康检查通过（HTTP {e.code}）")
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)
        self.log(f"健康检查超时（{timeout}s 内 Web 端口未就绪）", 'ERROR')
        return False

    # ---------- 获取新版本 ----------
    def probe_sources(self, sources, branch):
        """并发探测所有源，返回 {url: (ok, commit, err)}。

        必须并发：国内设备访问 GitHub 往往是"能连上但要等到超时"，
        串行探测会让用户白等 2-3 分钟才轮到可用的镜像。
        """
        import concurrent.futures

        def one(url):
            env = {**os.environ, 'LC_ALL': 'C', 'GIT_TERMINAL_PROMPT': '0'}
            try:
                p = subprocess.run(['git', 'ls-remote', '--heads', url, branch],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=PROBE_TIMEOUT, env=env)
                out = p.stdout.decode('utf-8', 'replace').strip()
                if p.returncode == 0 and out:
                    return url, True, out.split()[0][:12], ''
                err = p.stderr.decode('utf-8', 'replace').strip().splitlines()
                return url, False, '', (err[-1] if err else f'无 {branch} 分支')
            except subprocess.TimeoutExpired:
                return url, False, '', f'连接超时（{PROBE_TIMEOUT}s）'
            except FileNotFoundError:
                return url, False, '', '系统未安装 git'
            except Exception as e:  # noqa: BLE001
                return url, False, '', str(e)

        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(sources))) as ex:
            for url, ok, commit, err in ex.map(one, sources):
                results[url] = (ok, commit, err)
                self.log(f"源探测 {url}: {'可用 ' + commit if ok else '不可用 ' + err}")
        return results

    def fetch(self):
        self.set_state('fetching', 10, '正在从远程仓库获取新版本…',
                       attempted_sources=self.plan.get('sources', []))
        sources = [s for s in self.plan.get('sources', []) if s]
        branch = self.plan.get('branch') or 'main'
        if os.path.isdir(self.staging):
            shutil.rmtree(self.staging, ignore_errors=True)
        os.makedirs(self.staging, exist_ok=True)

        probed = self.probe_sources(sources, branch)
        local_commit = self.plan.get('from_commit', '') or ''
        ranked = rank_sources(probed, local_commit, sources)
        if not ranked:
            errors = [f'{u} → {probed.get(u, (False, "", "未探测"))[2]}' for u in sources]
            self.state['fetch_errors'] = errors
            self.log('所有升级源均不可用: ' + '; '.join(errors), 'ERROR')
            return 'fail', None, None, ''

        fresh = [item for item in ranked if item[2] != REL_SAME]
        if not fresh:
            # 每个可达源都和本地同一个提交：拉下来只是把同样的文件再抄一遍，
            # 却要停服、换文件、重启。老代码在这里报"升级成功"，害得用户
            # 下次检查还以为有更新（横幅永远消不掉）。直接收工，不动任何文件。
            url, commit, _rel = ranked[0]
            self.state['source'] = url
            self.state['new_commit'] = commit
            self.log(f'所有可达源的提交都与本地相同（{commit}），无需升级')
            return 'same', url, commit, ''

        errors = []
        for url, commit, _rel in fresh:
            self.log(f"使用源: {url} @ {commit}")
            rc, _ = self.run(
                ['git', '-c', 'http.lowSpeedLimit=1000', '-c', 'http.lowSpeedTime=30',
                 'clone', '--depth', '1', '--branch', branch, url, self.staging],
                timeout=CLONE_TIMEOUT)
            if rc != 0:
                shutil.rmtree(self.staging, ignore_errors=True)
                os.makedirs(self.staging, exist_ok=True)
                errors.append(f'{url} → clone 失败')
                continue
            date = ''
            rc, out = self.run(['git', '-C', self.staging, 'log', '-1', '--format=%ci'], timeout=20)
            if rc == 0:
                date = out.strip()
            # clone 拿到的才是真正落盘的版本：探测到 clone 之间上游可能又推进了
            # 一个提交，此时若仍用探测值，升级后"当前版本"显示的是旧 commit，
            # 下次检查会误判"又有更新"（或反过来漏掉）。以本地 HEAD 为准。
            rc, head = self.run(['git', '-C', self.staging, 'rev-parse', '--short=12', 'HEAD'],
                                timeout=20)
            if rc == 0 and head.strip():
                commit = head.strip()
            self.state['source'] = url
            self.state['new_commit'] = commit
            self.state['new_date'] = date
            self.log(f"获取成功: {url} @ {commit} ({date})")
            return 'ok', url, commit, date
        self.state['fetch_errors'] = errors
        self.log('所有升级源均不可用: ' + '; '.join(errors), 'ERROR')
        return 'fail', None, None, ''

    # ---------- 校验 ----------
    def verify(self):
        self.set_state('verifying', 22, '正在校验新版本的完整性…')
        required = ['server.py', os.path.join('rtkserver', '__init__.py'),
                    'templates', 'static']
        for item in required:
            if not os.path.exists(os.path.join(self.staging, item)):
                self.log(f"新版本缺少必要文件: {item}", 'ERROR')
                return False, f'新版本缺少必要文件: {item}'
        # VERSION 是版本号的唯一来源（rtkserver/version.py 从它读）。
        # 缺失不致命（会显示 0.0.0），但必须留下痕迹，否则发版漏打包没人发现。
        if not self.staged_app_version():
            self.log("新版本缺少 VERSION 文件，升级后版本号会显示为 0.0.0", 'WARN')

        # 1) 语法编译：整包编译一遍，语法错误在这里就拦住，绝不带上线
        py = self.python
        rc, out = self.run([py, '-m', 'compileall', '-q',
                            os.path.join(self.staging, 'rtkserver'),
                            os.path.join(self.staging, 'server.py')], timeout=180)
        if rc != 0:
            return False, '新版本存在语法错误'

        # 2) 冒烟测试：能 import 出 Flask app 工厂，说明依赖关系没断
        rc, out = self.run(
            [py, '-c', 'import server; print("ok")'],
            timeout=120, cwd=self.staging,
            env={'PYTHONPATH': self.staging})
        if rc != 0 or 'ok' not in out:
            return False, '新版本无法导入（依赖或包结构有问题）'

        # 3) 契约测试：仓库自带的断言，覆盖路由表/默认配置/解帧等
        tests_dir = os.path.join(self.staging, 'tests')
        if os.path.isdir(tests_dir):
            rc, out = self.run(
                [py, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.', '-q'],
                timeout=300, cwd=self.staging,
                env={'PYTHONPATH': self.staging})
            if rc != 0:
                return False, '新版本未通过自带测试'
        return True, ''

    # ---------- 备份 ----------
    def _safe_extract(self, tar, dest):
        """把 tar 解到 dest，拒绝任何会跑出 dest 的成员。

        `tarfile.extractall` 在 Python 3.12 之前不做路径校验：一个名为
        `../../etc/passwd` 的成员会直接写到安装目录之外。这里解的是我们自己
        生成的备份，正常不会有这种条目——但备份目录和 state.json 都在可写的
        `.upgrade/` 下，一旦被替换，回滚就是一次任意文件写入。
        只跳过越界成员、不抛异常：回滚是救命路径，宁可少还原一个文件，
        也不能让整个回滚在这里中断。
        """
        root = os.path.realpath(dest)
        for member in tar.getmembers():
            target = os.path.realpath(os.path.join(root, member.name))
            if target != root and not target.startswith(root + os.sep):
                self.log(f"备份含越界路径，已跳过: {member.name}", 'ERROR')
                continue
            try:
                tar.extract(member, root)
            except (OSError, tarfile.TarError) as e:
                self.log(f"还原 {member.name} 失败: {e}", 'WARN')

    # ---------- 标定库（calibration.db）：备份 / 还原 / 迁移 ----------
    def _copy_calibration_db(self, dst_base):
        """把 calibration.db 连同 `-wal` / `-shm` 一起复制到 `dst_base`。

        为什么必须带上这两个附属文件：库跑在 WAL 模式，最近的标定记录**可能还只在
        `-wal` 里**（checkpoint 不是每条事务都做）。只拷主库文件，等于把用户
        最后一两次标定丢掉——而那条恰恰是"刚测完还没用"的那条。

        返回实际复制成功的主库路径，失败或不存在返回 ''。
        """
        src = os.path.join(self.install_dir, CALIBRATION_DB)
        if not backup_db_online(src, dst_base):
            self.log("标定库在线备份失败（SQLite backup API）", 'WARN')
            return ''
        return dst_base

    def _restore_calibration_db(self, backup_base):
        """回滚时把标定库还原回去（升级期间服务已停，不存在并发写入）。"""
        if not backup_base or not os.path.exists(backup_base):
            return False
        target = os.path.join(self.install_dir, CALIBRATION_DB)
        try:
            # 先删附属文件：留着旧 -wal 会让 sqlite 认为"主库内容还没合并"，
            # 打开后看到的是旧库里的一半数据，比不还原更难查。
            for suffix in ('-wal', '-shm'):
                stale = target + suffix
                if os.path.exists(stale):
                    os.remove(stale)
            shutil.copy2(backup_base, target)
            for suffix in ('-wal', '-shm'):
                extra = backup_base + suffix
                if os.path.exists(extra):
                    shutil.copy2(extra, target + suffix)
            self.log("已还原标定库（calibration.db）")
            return True
        except OSError as e:
            self.log(f"还原标定库失败: {e}", 'WARN')
            return False

    def migrate_calibration_db(self):
        """升级后按 `PRAGMA user_version` 做增量迁移（方案 §12.1.1）。

        必须在**新代码就位之后**跑，否则用的是旧版本的迁移函数。
        失败只记 WARN：迁移会在下次进程启动时由 `service.on_startup()` 重试，
        这里失败不该把一次成功的升级判成失败。
        """
        db = os.path.join(self.install_dir, CALIBRATION_DB)
        if not os.path.exists(db):
            return True
        rc, out = self.run(
            [self.python, '-c',
             'import sys; sys.path.insert(0, ".");'
             'store = __import__("rtkserver.calibration.store", fromlist=["store"]);'
             'store.init_db(); print("schema ok")'],
            timeout=60, cwd=self.install_dir,
            env={'PYTHONPATH': self.install_dir})
        if rc != 0 or 'schema ok' not in out:
            self.log(f"标定库结构迁移未完成（下次启动会自动重试）: {out[-200:]}", 'WARN')
            return False
        self.log("标定库结构已校验/迁移")
        return True

    def _calibration_db_rows(self):
        """读标定记录条数，用于卸载提示"已备份多少条"（失败返回 -1）。"""
        db = os.path.join(self.install_dir, CALIBRATION_DB)
        if not os.path.exists(db):
            return -1
        try:
            import sqlite3
            conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5)
            try:
                return int(conn.execute('SELECT COUNT(*) FROM calibration_records')
                           .fetchone()[0])
            finally:
                conn.close()
        except Exception:                            # noqa: BLE001 - 只是提示信息
            return -1

    def backup(self):
        self.set_state('backing_up', 30, '正在备份当前版本…')
        os.makedirs(self.backup_dir, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        tar_path = os.path.join(self.backup_dir, f'backup-{stamp}.tar.gz')

        try:
            with tarfile.open(tar_path, 'w:gz') as tar:
                for name in sorted(os.listdir(self.install_dir)):
                    if name in KEEP_NAMES:
                        continue
                    tar.add(os.path.join(self.install_dir, name), arcname=name)
        except Exception as e:  # noqa: BLE001
            self.log(f"备份失败: {e}", 'ERROR')
            return False, str(e)

        service_path = f'/etc/systemd/system/{self.service}.service'
        service_bak = ''
        if os.path.isfile(service_path):
            service_bak = os.path.join(self.backup_dir, f'service-{stamp}.service')
            try:
                shutil.copy2(service_path, service_bak)
            except OSError as e:
                self.log(f"systemd 单元备份失败: {e}", 'WARN')
                service_bak = ''

        # 配置库单独留一份明文备份：回滚时哪怕 tar 出问题也能把配置捞回来。
        # 和配置库一样跑在 WAL 模式，必须用在线备份 API 拿一致快照，
        # 不能 copy2 主库——最近的管理员口令修改/配置写入可能只在 -wal 里。
        db = os.path.join(self.install_dir, '2RTKserver.db')
        db_bak = ''
        if os.path.exists(db):
            db_bak = os.path.join(self.backup_dir, f'db-{stamp}.db')
            if not backup_db_online(db, db_bak):
                self.log("配置库在线备份失败（SQLite backup API）", 'WARN')
                db_bak = ''

        size = os.path.getsize(tar_path) if os.path.exists(tar_path) else 0
        self.log(f"备份完成: {tar_path} ({size} 字节)")

        # 标定库单独留一份（与配置库同款时间戳命名，避免两次备份互相覆盖）。
        # 它不在 tar 里（tar 会跳过 KEEP_NAMES），所以必须在这里显式复制。
        calib_bak = self._copy_calibration_db(
            os.path.join(self.backup_dir, f'calibration-{stamp}.db'))
        self.state.update({'backup_tar': tar_path, 'backup_db': db_bak,
                           'backup_calibration': calib_bak,
                           'backup_service': service_bak})
        self.save_state()

        # 只保留最近 N 份，避免反复升级把 1.9G 的根分区塞满。
        # service-* 也必须参与轮转，否则每次都多留一个单元副本。
        for prefix in ('backup-', 'service-'):
            backups = sorted(f for f in os.listdir(self.backup_dir)
                             if f.startswith(prefix))
            for old in backups[:-BACKUP_KEEP]:
                try:
                    os.remove(os.path.join(self.backup_dir, old))
                except OSError:
                    pass
        return True, tar_path

    def save_state(self):
        try:
            tmp = self.state_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    # ---------- 应用 ----------
    def _install_service_unit(self):
        """把版本包里的 systemd 模板渲染成当前安装目录对应的单元。"""
        template = os.path.join(self.install_dir, '2rtkserver.service.in')
        if not os.path.isfile(template):
            return False, '安装目录缺少 2rtkserver.service.in'
        try:
            with open(template, 'r', encoding='utf-8') as handle:
                text = handle.read().replace('@INSTALL_DIR@', self.install_dir)
            target = f'/etc/systemd/system/{self.service}.service'
            tmp = target + '.2rtk.tmp'
            with open(tmp, 'w', encoding='utf-8', newline='\n') as handle:
                handle.write(text)
            os.chmod(tmp, 0o644)
            os.replace(tmp, target)
        except OSError as e:
            self.log(f'同步 systemd 单元失败: {e}', 'ERROR')
            return False, f'同步 systemd 单元失败: {e}'
        rc, out = self.run(['systemctl', 'daemon-reload'], timeout=60)
        if rc != 0:
            return False, f'systemctl daemon-reload 失败: {out}'
        self.log('已同步 systemd 服务单元')
        return True, ''

    def apply(self):
        self.set_state('applying', 55, '正在替换程序文件…')
        # rtkserver/ 必须先删再复制：模块会增删改名，直接覆盖会留下指向已删除源码的
        # .pyc，表现为「改了代码不生效」或随机 ModuleNotFoundError
        for name in ('rtkserver',):
            p = os.path.join(self.install_dir, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
        for root, dirs, _files in os.walk(self.install_dir):
            if '__pycache__' in dirs:
                shutil.rmtree(os.path.join(root, '__pycache__'), ignore_errors=True)
                dirs.remove('__pycache__')

        service_bak = self.state.get('backup_service')
        service_path = f'/etc/systemd/system/{self.service}.service'
        try:
            if service_bak and os.path.isfile(service_bak):
                shutil.copy2(service_bak, service_path)
                os.chmod(service_path, 0o644)
                self.run(['systemctl', 'daemon-reload'], timeout=60)
                restore_details['service'] = True
            else:
                ok_unit, err_unit = self._install_service_unit()
                restore_details['service'] = bool(ok_unit)
                if not ok_unit:
                    self.log(f"回退 systemd 单元失败: {err_unit}", 'ERROR')
        except Exception as e:  # noqa: BLE001
            self.log(f"回退 systemd 单元失败: {e}", 'ERROR')
            restore_details['service'] = False

        copied = []
        for item in SYNC_ITEMS:
            src = os.path.join(self.staging, item)
            if not os.path.exists(src):
                continue
            dst = os.path.join(self.install_dir, item)
            try:
                if os.path.isdir(src):
                    if os.path.isdir(dst):
                        shutil.rmtree(dst, ignore_errors=True)
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
                copied.append(item)
            except Exception as e:  # noqa: BLE001
                self.log(f"复制 {item} 失败: {e}", 'ERROR')
                return False, f'复制 {item} 失败: {e}'
        self.log(f"已替换 {len(copied)} 个条目")
        self.state['copied'] = copied
        ok, err = self._install_service_unit()
        if not ok:
            return False, err
        return True, ''

    def staged_app_version(self):
        """读新版本自带的 VERSION（纯文本，标准库直读，绝不 import 项目模块）。"""
        try:
            with open(os.path.join(self.staging, 'VERSION'), 'r', encoding='utf-8') as f:
                text = f.read().strip()
            return text.splitlines()[0].strip() if text else ''
        except (OSError, IndexError):
            return ''

    def write_version(self):
        ver = {
            # 语义化版本与提交号都记：只记 commit 用户看不出"这版新不新"，
            # 只记版本号又无法确认装的是不是同一个提交。
            'app': self.staged_app_version(),
            'commit': self.state.get('new_commit', ''),
            'date': self.state.get('new_date', ''),
            'source': self.state.get('source', ''),
            'installed_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'channel': 'upgrade',
        }
        self.state['new_app'] = ver['app']
        try:
            with open(os.path.join(self.install_dir, '.version'), 'w', encoding='utf-8') as f:
                json.dump(ver, f, ensure_ascii=False)
        except OSError as e:
            self.log(f"写版本文件失败: {e}", 'WARN')

    def install_deps(self):
        self.set_state('deps', 70, '正在更新 Python 依赖…')
        req = os.path.join(self.install_dir, 'requirements.txt')
        if not os.path.exists(req):
            return True, ''
        pip = os.path.join(self.install_dir, 'venv', 'bin', 'pip')
        if not os.path.exists(pip):
            self.log("未找到 venv 内的 pip，跳过依赖安装", 'WARN')
            return True, ''
        rc, _ = self.run([pip, 'install', '-r', req], timeout=600)
        if rc != 0:
            self.log("常规安装失败，尝试 PIP_BREAK_SYSTEM_PACKAGES=1", 'WARN')
            rc, _ = self.run([pip, 'install', '-r', req], timeout=600,
                             env={'PIP_BREAK_SYSTEM_PACKAGES': '1'})
        if rc != 0:
            return False, '依赖安装失败'
        return True, ''

    # ---------- 回滚 ----------
    def rollback(self, reason):
        self.set_state('rolling_back', 85, f'升级失败，正在回退：{reason}', error=reason)

        # 回滚第一步必须是「把失败的版本停下来」。
        # systemctl start 对已经在运行的服务是 no-op：新版本虽然健康检查不通过，
        # 进程本身是活着的（只是没监听预期端口），不先 stop 就直接 start，
        # 回滚后的文件根本不会被加载，服务会继续跑在坏版本上——
        # 真机实测就是这样：回滚「成功」了，端口却还是新版本那个。
        self.run(['systemctl', 'stop', self.service], timeout=120)
        self.wait_ports_free(self.plan.get('ports') or [self.web_port], PORT_FREE_TIMEOUT)

        tar_path = self.state.get('backup_tar')
        ok = True
        # I9：分维度记录回退结果。原来 ok 只反映 tar 解包，DB/标定库还原
        # 失败只记 WARN 不影响 ok，最终只看 ok and healthy —— 于是"部分文件
        # 仍停在失败版本、服务却健康"时也会报"已完整回退"。
        restore_details = {}
        if tar_path and os.path.exists(tar_path):
            try:
                with tarfile.open(tar_path, 'r:gz') as tar:
                    self._safe_extract(tar, self.install_dir)
                self.log("已从备份还原程序文件")
            except Exception as e:  # noqa: BLE001
                self.log(f"还原备份失败: {e}", 'ERROR')
                ok = False
        else:
            self.log("没有可用备份，无法回退", 'ERROR')
            ok = False

        # 备份里不含 __pycache__，但坏版本跑过之后会在目录里留下自己的 .pyc。
        # 源码回退后 mtime 变旧，某些情况下仍可能命中这些残留字节码。
        for root, dirs, _files in os.walk(self.install_dir):
            if '__pycache__' in dirs:
                shutil.rmtree(os.path.join(root, '__pycache__'), ignore_errors=True)
                dirs.remove('__pycache__')

        db_bak = self.state.get('backup_db')
        db = os.path.join(self.install_dir, '2RTKserver.db')
        if db_bak and os.path.exists(db_bak):
            try:
                # 先删陈旧附属文件：备份是 sqlite backup API 生成的一致快照，
                # 已含 WAL 内容且不带 -wal/-shm。若留着坏版本跑出来的旧 -wal，
                # sqlite 会把它当成"未合并的事务"叠加到主库上，回滚出的配置
                # 既不是升级前也不是升级后，口令/配置写入可能凭空消失。
                for suffix in ('-wal', '-shm'):
                    stale = db + suffix
                    if os.path.exists(stale):
                        os.remove(stale)
                shutil.copy2(db_bak, db)
                self.log("已还原配置库")
                restore_details['db'] = True
            except OSError as e:
                self.log(f"还原配置库失败: {e}", 'WARN')
                restore_details['db'] = False
        else:
            # 本来就备份不出配置库（首次安装时库还不存在，或备份步骤失败没记下
            # 路径）：这不等于"还原失败"，标 None 表示跳过、不参与部分回退判定。
            # 若这里记 False，全新安装首次升级回滚时会永远报"部分回退失败"，
            # 把真正该看的人工核对提示淹没在误报里。
            restore_details['db'] = None
            self.log("没有可用的配置库备份，配置可能停留在升级后状态", 'WARN')

        # 标定库也要还原：坏版本可能已经把 schema 迁移到新版本，
        # 退回旧代码后旧代码读不了新列（"no such column"），标定页会整页报错。
        restore_details['calibration'] = self._restore_calibration_db(
            self.state.get('backup_calibration'))

        self.install_deps()
        self.start_service()
        healthy = self.health_check(self.web_port, timeout=60)
        # 任一关键维度**明确失败** = 部分回退；None 是"无需还原"，不算失败。
        failed_parts = [k for k, v in restore_details.items() if v is False]
        partial = bool(failed_parts)
        stage = 'rolled_back' if (ok and healthy and not partial) else 'failed'
        # 版本号可能为空（离线包/未记录安装提交），空值时不要拼出"退回 升级前的版本"
        old = self.state.get('from_version') or self.state.get('old_commit') or ''
        if healthy and partial:
            msg = (f'升级失败，程序与服务已退回 {old}，但以下数据未完全还原：'
                   f'{", ".join(failed_parts)}。请 SSH 登录人工核对。' if old
                   else f'升级失败，程序与服务已回退，但以下数据未完全还原：'
                        f'{", ".join(failed_parts)}。请 SSH 登录人工核对。')
        elif healthy:
            msg = (f'升级失败，已自动退回 {old}，服务运行正常。' if old
                   else '升级失败，已自动退回升级前的版本，服务运行正常。')
        else:
            msg = (f'升级失败，回退后服务仍未就绪（{old}），请 SSH 登录检查。' if old
                   else '升级失败，回退后服务仍未就绪，请 SSH 登录检查。')
        self.set_state(stage, 100, msg, rolled_back=ok,
                       restore_details=restore_details,
                       finished_at=time.strftime('%Y-%m-%d %H:%M:%S'))
        self.log(f"回退结束: stage={stage}, healthy={healthy}, details={restore_details}")
        return ok and healthy and not partial

    # ---------- 主流程 ----------
    def do_upgrade(self):
        started = time.strftime('%Y-%m-%d %H:%M:%S')
        self.state = {
            'mode': 'upgrade', 'stage': 'queued', 'stage_text': STAGE_TEXT['queued'],
            'progress': 0, 'message': '任务已受理', 'error': '', 'rolled_back': False,
            'started_at': started, 'finished_at': '', 'pid': os.getpid(),
            'from_version': self.plan.get('from_version', ''),
            'old_commit': self.plan.get('from_commit', ''),
        }
        self.save_state()
        self.log("=== 升级任务开始 ===")
        self.log("计划: " + json.dumps({k: v for k, v in self.plan.items() if k != 'plan_path'},
                                       ensure_ascii=False))

        # 给 Web 一点时间把「已启动」的响应发回浏览器，再动手停服务
        time.sleep(int(self.plan.get('delay', 2)))

        status, url, commit, date = self.fetch()
        if status == 'fail':
            self.set_state('failed', 100, '所有升级源均不可用，未做任何改动',
                           error='; '.join(self.state.get('fetch_errors', [])),
                           finished_at=time.strftime('%Y-%m-%d %H:%M:%S'))
            return 1

        if status == 'same':
            # 源上的提交和本地是同一个：不停服务、不换文件，只如实告诉用户。
            # 这里必须走 success 且带 `already_latest`，前端才能把"升级完成"
            # 和"本来就不用升级"分开说，而不是又弹一个"升级成功"让人以为变了。
            self.set_state('up_to_date', 100,
                           f'已是最新版本（{commit}），无需升级；服务未改动',
                           finished_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                           new_version=commit, already_latest=True)
            self.log("=== 已是最新，未做任何改动 ===")
            return 0

        ok, err = self.verify()
        if not ok:
            self.set_state('failed', 100, f'{err}，已中止升级（当前版本未受影响，服务仍在运行）',
                           error=err, finished_at=time.strftime('%Y-%m-%d %H:%M:%S'))
            return 1

        ok, err = self.backup()
        if not ok:
            self.set_state('failed', 100, '备份失败，为安全起见已中止：' + err,
                           error=err, finished_at=time.strftime('%Y-%m-%d %H:%M:%S'))
            return 1

        self.set_state('stopping', 40, '正在停止服务并等待端口释放…')
        self.run(['systemctl', 'stop', self.service], timeout=120)
        ports = self.plan.get('ports') or [5757]
        if not self.wait_ports_free(ports, PORT_FREE_TIMEOUT):
            self.set_state('failed', 100,
                           f'端口 {ports} 在 {PORT_FREE_TIMEOUT}s 内未能释放，已中止（旧版本仍在）',
                           error='port busy', finished_at=time.strftime('%Y-%m-%d %H:%M:%S'))
            self.start_service()
            return 1

        ok, err = self.apply()
        if not ok:
            return 0 if self.rollback(err) else 1

        self.write_version()

        # 标定库按 user_version 增量迁移（方案 §12.1.1）。放在"文件已换、服务未起"
        # 这个窗口里：迁移用的就是刚复制进来的新代码；失败也不回滚——库结构
        # 不兼容时新版本的 on_startup 还会再试一次，把升级整体判失败代价太大。
        self.migrate_calibration_db()

        ok, err = self.install_deps()
        if not ok:
            return 0 if self.rollback(err) else 1

        self.set_state('starting', 85, '正在启动服务…')
        self.start_service()
        self.set_state('health', 92, '正在等待服务就绪…')
        if not self.health_check(self.web_port):
            return 0 if self.rollback('新版本启动后 Web 端口无响应') else 1

        self.set_state('success', 100, f'升级完成：{self._version_label(commit)}',
                       finished_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                       new_version=commit)
        self.log("=== 升级成功 ===")
        return 0

    def _version_label(self, commit=''):
        """给用户看的版本串：优先「2.2.2（abc1234）」，缺哪个就只显示另一个。"""
        app = self.state.get('new_app') or self.staged_app_version()
        commit = commit or self.state.get('new_commit', '')
        if app and commit:
            return f'{app}（{commit}）'
        return app or commit or '新版本'

    def do_uninstall(self):
        self.state = {
            'mode': 'uninstall', 'stage': 'uninstalling', 'stage_text': STAGE_TEXT['uninstalling'],
            'progress': 10, 'message': '正在卸载…', 'error': '', 'rolled_back': False,
            'started_at': time.strftime('%Y-%m-%d %H:%M:%S'), 'finished_at': '',
            'pid': os.getpid(),
        }
        self.save_state()
        self.log("=== 卸载任务开始 ===")
        time.sleep(int(self.plan.get('delay', 2)))

        # 配置库先备份到 /root，卸载删掉的是一整套连接参数和管理员口令，不能悄悄丢弃
        db = os.path.join(self.install_dir, '2RTKserver.db')
        if os.path.exists(db) and self.plan.get('backup_db', True):
            dst = f"/root/2RTKserver-{time.strftime('%Y%m%d-%H%M')}.db"
            try:
                shutil.copy2(db, dst)
                self.log(f"配置库已备份到 {dst}")
                self.state['db_backup'] = dst
            except OSError as e:
                self.log(f"配置库备份失败: {e}", 'WARN')

        # 标定库是**资产**，与配置库同级对待：备份到 /root 并明确告诉用户有多少条。
        # 站点坐标丢了，下游所有流动站都得重新去现场测一次——这比丢配置严重得多。
        rows = self._calibration_db_rows()
        calib_dst = f"/root/2RTKserver-calibration-{time.strftime('%Y%m%d-%H%M')}.db"
        calib_bak = self._copy_calibration_db(calib_dst)
        if calib_bak:
            self.state['calibration_backup'] = calib_bak
            detail = f'（含标定记录 {rows} 条）' if rows >= 0 else ''
            self.log(f"标定库已备份到 {calib_bak}{detail}")
        elif os.path.exists(os.path.join(self.install_dir, CALIBRATION_DB)):
            self.log("标定库备份失败——卸载后这份坐标将无法恢复", 'ERROR')

        self.run(['systemctl', 'stop', self.service], timeout=120)
        self.run(['systemctl', 'disable', self.service], timeout=60)
        ports = self.plan.get('ports') or [5757]
        self.wait_ports_free(ports, PORT_FREE_TIMEOUT)

        self.state['progress'] = 55
        self.save_state()
        self.run(['rm', '-f', f'/etc/systemd/system/{self.service}.service'], timeout=20)
        self.run(['systemctl', 'daemon-reload'], timeout=60)
        self.run(['rm', '-f', '/usr/local/bin/2rtkserver'], timeout=20)

        # 删自己所在的目录：本进程在 <安装目录>/.upgrade/ 下运行，
        # 直接 rm -rf 会连带删掉正在执行的脚本。先把自身复制到 /tmp 再从这个副本干活，
        # 但此刻已经在运行了，Linux 允许删除正在执行的文件（inode 仍被引用），
        # 所以这里可以安全地整目录删除。
        self.state['progress'] = 80
        self.save_state()
        # 关键：删目录之前必须关掉文件日志。
        # log() 每次都会 makedirs + open(append)，删完之后再写一条，
        # 就会把刚删掉的 .upgrade/ 和 upgrade.log 原地重建出来，
        # 真机实测卸载完目录里还剩 .upgrade/upgrade.log 就是这么来的。
        self._log_to_file = False
        self.run(['rm', '-rf', self.install_dir], timeout=120)
        removed = not os.path.exists(self.install_dir)
        self.log(f"安装目录已删除: {removed}（此后日志只输出到 journal）")
        # 状态文件随目录一起没了，这就是"最后一个状态"——前端看到 404 即代表卸载完成
        return 0 if removed else 1


def main():
    plan_path = None
    for i, a in enumerate(sys.argv):
        if a == '--plan' and i + 1 < len(sys.argv):
            plan_path = sys.argv[i + 1]
    if not plan_path or not os.path.exists(plan_path):
        print('用法: runner.py --plan <plan.json>', file=sys.stderr)
        return 2
    r = Runner(plan_path)
    mode = r.plan.get('mode', 'upgrade')
    try:
        if mode == 'uninstall':
            return r.do_uninstall()
        return r.do_upgrade()
    except Exception as e:  # noqa: BLE001
        r.log(f"执行器异常: {e}", 'ERROR')
        import traceback
        r.log(traceback.format_exc(), 'ERROR')
        try:
            r.set_state('failed', 100, f'执行器异常：{e}', error=str(e),
                        finished_at=time.strftime('%Y-%m-%d %H:%M:%S'))
            if mode != 'uninstall':
                r.start_service()
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == '__main__':
    sys.exit(main())
