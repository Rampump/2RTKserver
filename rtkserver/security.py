# -*- coding: utf-8 -*-
"""口令哈希、会话密钥、登录态与登录限速。

只依赖标准库 + Flask，不 import 项目内的 core.config，
所以 core.config 可以安全地 import 本模块（单向依赖）。
"""
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from functools import wraps

from flask import jsonify, redirect, request, session, url_for

from .paths import SECRET_KEY_FILE
from .core.constants import (LOGIN_LOCKOUT_SECONDS, LOGIN_MAX_FAILURES,
                             LOGIN_MAX_FAILURES_PER_IP, PASSWORD_SCHEME,
                             PBKDF2_ITERATIONS)


def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 加盐哈希，格式：pbkdf2_sha256$轮数$盐hex$哈希hex"""
    if password is None:
        password = ''
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        'sha256', password.encode('utf-8'), bytes.fromhex(salt), PBKDF2_ITERATIONS
    )
    return f"{PASSWORD_SCHEME}${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """校验口令。兼容历史明文存储，便于迁移期平滑升级。"""
    if not stored:
        return False
    if password is None:
        return False
    if stored.startswith(PASSWORD_SCHEME + '$'):
        try:
            _, iterations, salt, expected = stored.split('$', 3)
            digest = hashlib.pbkdf2_hmac(
                'sha256', password.encode('utf-8'), bytes.fromhex(salt), int(iterations)
            )
            return hmac.compare_digest(digest.hex(), expected)
        except (ValueError, TypeError):
            return False
    # 历史明文口令（仅在尚未迁移时命中）
    return hmac.compare_digest(str(password), str(stored))


# 出厂默认管理员。登录页要靠这两个常量判断"该不该提示默认口令"，
# 所以只能有一处定义 —— 写在模板里一份、写在 core/config.py 里一份，
# 早晚会出现"提示说默认、实际已改过"或反过来的情况。
DEFAULT_ADMIN_USER = 'admin'
DEFAULT_ADMIN_PASSWORD = 'admin'


def is_default_admin(cfg) -> bool:
    """管理员是否仍在用出厂默认的用户名+口令（只读判断，不改任何状态）。

    登录页据此决定要不要显示「默认账号 admin / admin」的提示条：
      - 还开着默认口令 → 显示，并提醒正式部署前必须改；
      - 已经改过       → 不显示，否则等于在登录页上贴一个错误的账号密码。
    口令可能以 PBKDF2 哈希或历史明文两种形式存放，一律交给 verify_password 判。
    """
    try:
        user = str((cfg or {}).get('admin_user') or '')
        stored = str((cfg or {}).get('admin_password') or '')
    except AttributeError:
        return False
    if user != DEFAULT_ADMIN_USER:
        return False
    return verify_password(DEFAULT_ADMIN_PASSWORD, stored)


def rotate_session_key() -> bool:
    """改密后轮换会话签名密钥，让所有旧 cookie（含被盗的）立即失效。

    只轮换「文件来源」的密钥；显式设置 SECRET_KEY 环境变量时以部署者为准，
    不擅自改变（但那种模式下改密踢不掉旧会话，属预期权衡）。
    返回是否真的换掉了 app.secret_key。
    """
    from flask import current_app
    if os.environ.get('SECRET_KEY'):
        return False
    try:
        new_key = secrets.token_hex(32)
        with open(SECRET_KEY_FILE, 'w', encoding='utf-8') as f:
            f.write(new_key)
        try:
            os.chmod(SECRET_KEY_FILE, 0o600)
        except OSError:
            pass
        current_app.secret_key = new_key
        logging.info("管理员密码已修改，会话签名密钥已轮换，旧会话全部失效")
        return True
    except Exception as e:                              # noqa: BLE001 - 轮换失败不能拦住改密
        logging.error(f"轮换会话密钥失败: {e}")
        return False


def get_or_create_secret_key() -> str:
    """session 签名密钥：环境变量优先，否则首次启动随机生成并写入独立文件。

    不写进 2RTKserver.db —— 那个文件是被 Git 跟踪的，
    密钥一旦跟着提交上去，就等于又把固定密钥公开了一遍。
    """
    env_key = os.environ.get('SECRET_KEY')
    if env_key and len(env_key) >= 16:
        logging.info("使用环境变量 SECRET_KEY 作为会话签名密钥")
        return env_key
    try:
        if os.path.exists(SECRET_KEY_FILE):
            with open(SECRET_KEY_FILE, 'r', encoding='utf-8') as f:
                key = f.read().strip()
            if len(key) >= 32:
                return key
        key = secrets.token_hex(32)
        with open(SECRET_KEY_FILE, 'w', encoding='utf-8') as f:
            f.write(key)
        try:
            os.chmod(SECRET_KEY_FILE, 0o600)
        except OSError:
            pass
        logging.info(f"已生成新的会话签名密钥并写入 {SECRET_KEY_FILE}（权限 600）")
        return key
    except Exception as e:
        # 文件不可写时退化为进程内随机密钥：重启后已登录的会话会失效，但不会留下固定密钥
        logging.error(f"读写会话密钥文件失败，使用临时密钥（重启后需重新登录）: {e}")
        return secrets.token_hex(32)


# ==================== 登录态 ====================
def login_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not session.get('logged_in'):
            # 接口请求不能重定向到登录页，原因有两个：
            #   1. 前端 fetch 拿到的是登录页 HTML，JSON 解析必然失败，还多一次白跑；
            #   2. 更麻烦的是下面那句 session['next_url'] = request.path 会把
            #      /api/load_config 记下来，用户随后登录就被弹到一个裸 JSON 页面。
            # 首页在未登录时就会 fetch 这个接口，等于每次登录都会踩一遍。
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'error': '未登录或登录已过期'}), 401
            session['next_url'] = request.path
            return redirect(url_for('login'))
        return func(*args, **kwargs)
    return wrapper


def safe_next_url(next_url):
    """登录后的跳转目标必须是站内页面。

    挡两类：`//evil.com` 这种协议相对地址（开放重定向），以及 /api/* 接口路径
    （跳过去只会看到一串 JSON）。
    """
    if not next_url:
        return None
    if not next_url.startswith('/') or next_url.startswith('//'):
        return None
    if next_url.startswith('/api/'):
        return None
    return next_url


# ==================== 登录失败限速 ====================
_login_failures = {}          # 限速键 -> (连续失败次数, 最后一次失败时间)
_login_failures_lock = threading.Lock()


def client_ip_for_rate_limit():
    """反代下按真实客户端 IP 而非 127.0.0.1 限速。

    只有 remote_addr 在可信代理名单里时才解析 X-Forwarded-For，
    取最左侧地址（链上第一个代理写入的客户端 IP）。直连时忽略该头，
    避免客户端伪造 XFF 绕过限速。
    """
    from .core.constants import TRUSTED_PROXY_IPS
    remote = request.remote_addr or ''
    trusted = {ip.strip() for ip in
               os.environ.get('TRUSTED_PROXY_IPS', TRUSTED_PROXY_IPS).split(',')
               if ip.strip()}
    if remote in trusted:
        xff = request.headers.get('X-Forwarded-For', '')
        for candidate in xff.split(','):
            candidate = candidate.strip()
            if candidate:
                return candidate[:64]
    return remote or 'unknown'


def rate_limit_key(ip, username):
    """细粒度键：IP + 用户名。避免一人错密拖垮同 NAT 后的其他管理员。"""
    return f'{ip}|{(username or "")[:64]}'


def ip_rate_limit_key(ip):
    """粗粒度键：只看 IP。

    为什么两级都要：细粒度键可以被"每次换一个用户名"绕过——每个用户名各有
    一份 5 次的独立配额，换名就等于换了新桶，暴力破解不再有上限。这一档
    阈值放宽到 LOGIN_MAX_FAILURES_PER_IP，只兜住"单台机器总尝试次数"。
    加 `ip:` 前缀是为了和 `ip|user` 键区分，两者不会互相覆盖。
    """
    return f'ip:{ip}'


def login_locked_seconds(key: str, max_failures: int = LOGIN_MAX_FAILURES) -> int:
    """返回还需等待的秒数，0 表示可以尝试登录。"""
    with _login_failures_lock:
        record = _login_failures.get(key)
        if not record:
            return 0
        count, last_time = record
        if count < max_failures:
            return 0
        remain = LOGIN_LOCKOUT_SECONDS - (time.time() - last_time)
        if remain <= 0:
            _login_failures.pop(key, None)
            return 0
        return int(remain) + 1


# 计数器容量上限。攻击者可以用随机用户名把 `ip|user` 键刷爆，所以必须有
# 上限；但**绝不能像原来那样 `clear()` 全表**——键里带上用户名之后，发 1000
# 个不同用户名就能把所有人的失败计数（包括自己的 IP 桶）一并清零，限速直
# 接失效。这里只淘汰"过期"和"最旧"的条目，正在被攻击的 IP 桶时间戳一直在
# 更新，不会被自己的新键挤掉。
_LOGIN_FAILURE_MAX_KEYS = 4096


def _prune_login_failures_locked():
    """调用方必须已持有 _login_failures_lock。"""
    now = time.time()
    for key in [k for k, (_n, ts) in _login_failures.items()
                if now - ts > LOGIN_LOCKOUT_SECONDS]:
        _login_failures.pop(key, None)
    overflow = len(_login_failures) - _LOGIN_FAILURE_MAX_KEYS
    if overflow <= 0:
        return
    # 优先淘汰细粒度键（`ip|user`，带竖线）。IP 粗粒度桶（`ip:` 前缀）是防
    # "换用户名绕过"的最后一道闸，不能被攻击者用随机用户名挤掉。
    candidates = sorted(((k, v) for k, v in _login_failures.items() if '|' in k),
                        key=lambda kv: kv[1][1])
    for key, _rec in candidates[:overflow]:
        _login_failures.pop(key, None)
    # 极端情况下（数千个不同源地址同时失败）才退化为淘汰最旧，包括 IP 桶
    overflow = len(_login_failures) - _LOGIN_FAILURE_MAX_KEYS
    if overflow > 0:
        oldest = sorted(_login_failures.items(), key=lambda kv: kv[1][1])[:overflow]
        for key, _rec in oldest:
            _login_failures.pop(key, None)


def record_login_failure(key: str):
    with _login_failures_lock:
        _prune_login_failures_locked()
        count, _ = _login_failures.get(key, (0, 0.0))
        _login_failures[key] = (count + 1, time.time())


def clear_login_failures(key: str):
    with _login_failures_lock:
        _login_failures.pop(key, None)
