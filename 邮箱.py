#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Agently Mail 邮箱插件核心：CLI 跨平台解析、多账号槽位、聊天指令。

CLI: @tencent-qqmail/agently-cli（agently-cli），登录态默认存 ~/.agently-cli，
多账号模式下每个槽位用独立 HOME + AGENTLY_CLI_CONFIG_DIR 隔离。
"""

import asyncio
import functools
import json
import os
import re
import shutil
import subprocess
import threading
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.plugin.decorators import handler

BASE_DIR = Path(__file__).resolve().parent
IS_WINDOWS = sys.platform.startswith("win")
CLI_NAME = "agently-cli"
NPM_PACKAGE = "@tencent-qqmail/agently-cli"
LOCAL_NPM_DIR = BASE_DIR / ".cli" / "node_modules"
LOCAL_CLI_BINS = (
    LOCAL_NPM_DIR / "@tencent-qqmail" / "agently-cli-linux-x64" / "bin" / "agently-cli",
    LOCAL_NPM_DIR / "@tencent-qqmail" / "agently-cli-linux-arm64" / "bin" / "agently-cli",
    LOCAL_NPM_DIR / "@tencent-qqmail" / "agently-cli-darwin-x64" / "bin" / "agently-cli",
    LOCAL_NPM_DIR / "@tencent-qqmail" / "agently-cli-darwin-arm64" / "bin" / "agently-cli",
    LOCAL_NPM_DIR / "@tencent-qqmail" / "agently-cli-win32-x64" / "bin" / "agently-cli.exe",
    LOCAL_NPM_DIR / "@tencent-qqmail" / "agently-cli-win32-arm64" / "bin" / "agently-cli.exe",
)

ADMINS_FILE = BASE_DIR / "admins.txt"
DEFAULT_ADMINS = ["538389445D765D2988BFE31506C54799"]
USERS_DIR = BASE_DIR / "users"
USERS_FILE = BASE_DIR / "users.json"
CONFIG_FILE = BASE_DIR / "data" / "config.json"

CLI_TIMEOUT = 90
AUTH_URL_TIMEOUT = 30
AUTH_LOGIN_TIMEOUT = 300


# ==================== 基础文件读写 ====================

def _read_json_file(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_file(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_config() -> Dict[str, Any]:
    data = _read_json_file(CONFIG_FILE, {})
    return data if isinstance(data, dict) else {}


def save_config(data: Dict[str, Any]) -> None:
    _write_json_file(CONFIG_FILE, data)


def mail_list_limit() -> int:
    try:
        n = int(load_config().get("mail_list_limit", 10))
        return min(max(n, 1), 50)
    except Exception:
        return 10


# ==================== CLI 跨平台解析 ====================

def _ensure_executable(path: Path) -> None:
    try:
        if not os.access(path, os.X_OK):
            path.chmod(path.stat().st_mode | 0o755)
    except Exception:
        pass


def _resolve_cli() -> Optional[str]:
    """CLI 查找顺序：插件目录内置二进制（Windows: agently-cli.exe；
    Linux/macOS: agently-cli-linux-x64 等）→ 插件目录本地 npm 安装（.cli）
    → PATH（npm install -g @tencent-qqmail/agently-cli）。"""
    if IS_WINDOWS:
        local_names = ("agently-cli.exe", "agently-cli.cmd", "agently-cli")
        path_names = ("agently-cli", "agently-cli.cmd")
    else:
        local_names = (
            "agently-cli-linux-x64",
            "agently-cli-linux-arm64",
            "agently-cli-macos-x64",
            "agently-cli-macos-arm64",
            "agently-cli",
        )
        path_names = ("agently-cli",)
    for name in local_names:
        p = BASE_DIR / name
        if p.is_file():
            if not IS_WINDOWS:
                _ensure_executable(p)
            return str(p)
    for p in LOCAL_CLI_BINS:
        if p.is_file():
            if not IS_WINDOWS:
                _ensure_executable(p)
            return str(p)
    for name in path_names:
        found = shutil.which(name)
        if found and not found.lower().endswith(".ps1"):
            return found
    return None


def _cli_env(user: Optional[str] = None) -> Dict[str, str]:
    """CLI 子进程环境。多账号模式下每个账号槽位用独立 HOME/USERPROFILE 与
    AGENTLY_CLI_CONFIG_DIR（users/槽位名）隔离登录态；未创建任何槽位时保持
    单账号行为：Windows 用系统环境，Linux/macOS 在 HOME 缺失或不可写时回退
    到插件目录 .home。"""
    env = dict(os.environ)
    name = _safe_user_name(user) or get_current_user()
    if name:
        home = _user_home(name)
        try:
            home.mkdir(parents=True, exist_ok=True)
        except Exception:
            return env
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["AGENTLY_CLI_CONFIG_DIR"] = str(home / ".agently-cli")
        return env
    if IS_WINDOWS:
        return env
    home = env.get("HOME", "")
    if not home or not os.path.isdir(home) or not os.access(home, os.W_OK):
        fallback = BASE_DIR / ".home"
        try:
            fallback.mkdir(exist_ok=True)
        except Exception:
            return env
        env["HOME"] = str(fallback)
        env["AGENTLY_CLI_CONFIG_DIR"] = str(fallback / ".agently-cli")
    return env


def _run_cli(args: List[str], user: Optional[str] = None, timeout: int = CLI_TIMEOUT) -> Tuple[bool, str]:
    cli = _resolve_cli()
    if not cli:
        return False, (
            "未找到 agently-cli，请将 CLI 放入插件目录"
            + ("（agently-cli.exe）" if IS_WINDOWS else "（如 agently-cli-linux-x64 二进制）")
            + f"，或安装 Node.js/npm 后执行 npm install -g {NPM_PACKAGE}"
        )
    try:
        proc = subprocess.run(
            [cli, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(BASE_DIR),
            env=_cli_env(user),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, "命令执行超时"
    except Exception as e:
        return False, f"命令执行失败：{e}"
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, stderr or stdout or f"命令执行失败，退出码 {proc.returncode}"
    return True, stdout or stderr or ""


def _extract_json(text: str) -> Optional[Any]:
    body = str(text or "").strip()
    if not body:
        return None
    try:
        return json.loads(body)
    except Exception:
        pass
    m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", body)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def _cli_error(data: Any, output: str) -> str:
    if isinstance(data, dict) and not data.get("ok", True):
        err = data.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "").strip()
            if err.get("type") == "auth" or "authorization required" in msg:
                return "邮箱未授权或授权已过期，请先发送「邮箱授权」完成登录"
            return msg or "CLI 返回错误"
        return "CLI 返回错误"
    return "" if data is not None else str(output or "").strip()[:500] or "无输出"


async def _cli_json(args: List[str], user: Optional[str] = None) -> Tuple[bool, Any, str]:
    """执行 CLI 并解析 JSON。返回 (ok, data, error_message)。"""
    ok, output = await asyncio.to_thread(_run_cli, args, user)
    data = _extract_json(output)
    if not ok:
        err = _cli_error(data, output)
        return False, data, err or output[:500]
    if isinstance(data, dict) and not data.get("ok", True):
        return False, data, _cli_error(data, output)
    return True, data, ""


# ==================== 账号槽位（多账号登录） ====================
# 每个槽位对应 users/<槽位名>/ 目录，作为 CLI 子进程的 HOME，
# 登录态（.agently-cli）按槽位隔离。没有任何槽位时保持单账号行为。

def _safe_user_name(name: Any) -> str:
    """槽位名校验：去除路径分隔符等危险字符，最长 32 字。非法返回空串。"""
    value = str(name or "").strip()
    if not value or value in (".", ".."):
        return ""
    if re.search(r'[\\/:*?"<>|\x00-\x1f]', value):
        return ""
    return value[:32]


def _load_users() -> Dict[str, Any]:
    data = _read_json_file(USERS_FILE, {})
    users = data.get("users") if isinstance(data.get("users"), list) else []
    users = [u for u in (_safe_user_name(x) for x in users) if u]
    current = _safe_user_name(data.get("current"))
    if current not in users:
        current = users[0] if users else ""
    emails = data.get("emails") if isinstance(data.get("emails"), dict) else {}
    return {"current": current, "users": users, "emails": emails}


def _save_users(data: Dict[str, Any]) -> None:
    _write_json_file(USERS_FILE, data)


def list_users() -> List[str]:
    return _load_users()["users"]


def get_current_user() -> str:
    """当前账号槽位名；空字符串表示未创建任何槽位（单账号模式）。"""
    return _load_users()["current"]


def _user_home(user: str) -> Path:
    return USERS_DIR / user


def add_user(name: Any) -> Tuple[bool, str]:
    user = _safe_user_name(name)
    if not user:
        return False, '槽位名无效（不能含 \\ / : * ? " < > | 等字符，最长 32 字）'
    data = _load_users()
    if user in data["users"]:
        return False, f"槽位「{user}」已存在"
    if len(data["users"]) >= 20:
        return False, "账号槽位最多 20 个，请先删除不用的槽位"
    try:
        _user_home(user).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return False, f"创建槽位目录失败：{e}"
    first = not data["users"]
    data["users"].append(user)
    if not data["current"]:
        data["current"] = user
    _save_users(data)
    if first:
        _migrate_legacy_login(user)
    return True, f"已创建账号槽位「{user}」" + ("（已设为当前槽位，并尝试迁移原有登录态）" if first else "")


def remove_user(name: Any) -> Tuple[bool, str]:
    user = _safe_user_name(name)
    data = _load_users()
    if not user or user not in data["users"]:
        return False, f"槽位「{name}」不存在"
    data["users"].remove(user)
    data["emails"].pop(user, None)
    if data["current"] == user:
        data["current"] = data["users"][0] if data["users"] else ""
    _save_users(data)
    try:
        shutil.rmtree(_user_home(user), ignore_errors=True)
    except Exception:
        pass
    return True, f"已删除账号槽位「{user}」，当前槽位：{data['current'] or '无'}"


def switch_user(name: Any) -> Tuple[bool, str]:
    user = _safe_user_name(name)
    data = _load_users()
    if not user or user not in data["users"]:
        return False, f"槽位「{name}」不存在，先用「邮箱添加账号 名称」创建"
    data["current"] = user
    _save_users(data)
    return True, f"已切换到账号槽位「{user}」"


def set_user_email(user: str, email: str) -> None:
    data = _load_users()
    if user in data["users"] and str(email or "").strip():
        data["emails"][user] = str(email).strip()
        _save_users(data)


def _migrate_legacy_login(user: str) -> None:
    """创建第一个槽位时，把单账号登录态（~/.agently-cli）复制进槽位，
    避免升级后需要重新授权。失败不影响使用（重新授权即可）。"""
    home = _user_home(user)
    try:
        if IS_WINDOWS:
            legacy_homes = [os.environ.get("USERPROFILE", ""), os.environ.get("HOME", "")]
        else:
            legacy_homes = [os.environ.get("HOME", ""), str(BASE_DIR / ".home")]
        for legacy in legacy_homes:
            src = Path(legacy) / ".agently-cli" if legacy else None
            if src and src.is_dir():
                dst = home / ".agently-cli"
                if not dst.exists():
                    shutil.copytree(src, dst)
                break
    except Exception:
        pass


# ==================== 插件管理员 ====================

def _load_admins() -> List[str]:
    """读取插件管理员列表（一行一个，# 开头为注释），文件不存在时用默认管理员初始化。"""
    try:
        if not ADMINS_FILE.exists():
            ADMINS_FILE.write_text("\n".join(DEFAULT_ADMINS) + "\n", encoding="utf-8")
        lines = ADMINS_FILE.read_text(encoding="utf-8").splitlines()
        admins = [x.strip() for x in lines if x.strip() and not x.strip().startswith("#")]
        return admins or list(DEFAULT_ADMINS)
    except Exception:
        return list(DEFAULT_ADMINS)


def _save_admins(admins: List[str]) -> bool:
    cleaned: List[str] = []
    for item in admins:
        value = str(item or "").strip()
        if value and value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        return False
    try:
        ADMINS_FILE.write_text("\n".join(cleaned) + "\n", encoding="utf-8")
        return True
    except Exception:
        return False


def _is_plugin_admin(user_id: Any) -> bool:
    uid = str(user_id or "").strip()
    if not uid:
        return False
    return uid.upper() in {a.upper() for a in _load_admins()}


def admin_handler(pattern: str, **kwargs):
    """同 @handler，但仅允许 admins.txt 中的插件管理员触发。"""

    def decorator(func):
        @functools.wraps(func)
        async def wrapped(event, match):
            if not _is_plugin_admin(getattr(event, "user_id", "")):
                return
            return await func(event, match)

        return handler(pattern, **kwargs)(wrapped)

    return decorator


# ==================== 授权登录（OAuth 设备码流程） ====================
# `auth login` 是长驻进程：先输出授权链接，然后轮询直到用户在浏览器完成授权。
# 这里按槽位起后台进程，提取链接返回，进程继续轮询；结果记录在 _LOGIN_STATE。

_LOGIN_STATE: Dict[str, Dict[str, Any]] = {}
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def _login_key(user: str) -> str:
    return user or "__default__"


def _watch_login(key: str, proc: subprocess.Popen) -> None:
    """后台线程读登录进程输出（用线程而非 asyncio 子进程，兼容 Windows
    SelectorEventLoop 不支持 asyncio 子进程的情况）。"""
    state = _LOGIN_STATE[key]
    try:
        for line in iter(proc.stdout.readline, b""):
            text = line.decode("utf-8", "replace").strip()
            if text:
                state["log"] = (state.get("log") or "") + text + "\n"
                m = _URL_RE.search(text)
                if m and not state.get("url"):
                    state["url"] = m.group(0)
        proc.wait()
        state["done"] = True
        state["ok"] = proc.returncode == 0
    except Exception as e:
        state["done"] = True
        state["ok"] = False
        state["log"] = (state.get("log") or "") + f"登录进程异常：{e}\n"


async def start_auth_login(user: str = "") -> Tuple[bool, str]:
    """启动授权流程，返回 (ok, 授权链接或错误信息)。"""
    key = _login_key(user)
    old = _LOGIN_STATE.get(key)
    if old and not old.get("done"):
        if old.get("url"):
            return True, old["url"]
        return False, "授权流程正在启动中，请稍后再试"
    cli = _resolve_cli()
    if not cli:
        return False, _run_cli(["auth", "status"], user)[1]
    state: Dict[str, Any] = {"done": False, "ok": False, "url": "", "log": "", "start": time.time()}
    _LOGIN_STATE[key] = state
    try:
        # 用 subprocess.Popen + 后台线程读输出：Windows 下框架可能跑在
        # SelectorEventLoop，asyncio.create_subprocess_exec 会抛 NotImplementedError
        proc = subprocess.Popen(
            [cli, "auth", "login"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(BASE_DIR),
            env=_cli_env(user),
        )
    except Exception as e:
        state["done"] = True
        return False, f"启动授权进程失败：{e or type(e).__name__}"
    watcher = threading.Thread(target=_watch_login, args=(key, proc), daemon=True)
    watcher.start()
    state["proc"] = proc

    def _kill_after_timeout():
        time.sleep(AUTH_LOGIN_TIMEOUT)
        if not state.get("done"):
            try:
                proc.kill()
            except Exception:
                pass

    threading.Thread(target=_kill_after_timeout, daemon=True).start()
    deadline = time.time() + AUTH_URL_TIMEOUT
    while time.time() < deadline:
        if state.get("url"):
            return True, state["url"]
        if state.get("done"):
            break
        await asyncio.sleep(0.5)
    log_tail = "\n".join((state.get("log") or "").strip().splitlines()[-5:])
    return False, f"未获取到授权链接：\n{log_tail or '无输出'}"


async def get_auth_status(user: str = "") -> Dict[str, Any]:
    ok, data, err = await _cli_json(["auth", "status"], user)
    payload = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else {}
    key = _login_key(user)
    pending = key in _LOGIN_STATE and not _LOGIN_STATE[key].get("done")
    return {
        "ok": ok,
        "logged_in": bool(payload.get("logged_in")),
        "status": str(payload.get("status") or ""),
        "message": str(payload.get("message") or err or ""),
        "login_pending": pending,
    }


async def get_me(user: str = "") -> Tuple[bool, Any, str]:
    ok, data, err = await _cli_json(["+me"], user)
    if ok and isinstance(data, dict):
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        email = ""
        if isinstance(payload, dict):
            email = str(payload.get("email") or payload.get("address") or "").strip()
            if not email:
                aliases = payload.get("aliases") or payload.get("alias_list")
                if isinstance(aliases, list) and aliases:
                    first = aliases[0]
                    if isinstance(first, dict):
                        email = str(first.get("email") or first.get("address") or "").strip()
                    else:
                        email = str(first).strip()
        if email and user:
            set_user_email(user, email)
    return ok, data, err


# ==================== 邮件业务 ====================

def _fmt_size(n: Any) -> str:
    try:
        size = int(n)
    except Exception:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size}{unit}"
        size //= 1024
    return f"{size}TB"


def _msg_payload(data: Any) -> Dict[str, Any]:
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, dict):
            return inner
        return data
    return {}


def _messages_of(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    payload = _msg_payload(data)
    for key in ("data", "messages", "items", "list"):
        arr = payload.get(key)
        if isinstance(arr, list):
            return [x for x in arr if isinstance(x, dict)]
    return []


def _fmt_mail_line(i: int, msg: Dict[str, Any]) -> str:
    mid = str(msg.get("message_id") or msg.get("id") or "")
    subject = str(msg.get("subject") or "(无主题)")[:40]
    sender = msg.get("from") or msg.get("sender") or {}
    if isinstance(sender, dict):
        sender = sender.get("email") or sender.get("address") or sender.get("name") or ""
    date = str(msg.get("created_at") or msg.get("date") or msg.get("time") or msg.get("received_at") or "")[:19]
    unread = "🔵" if msg.get("is_unread") or msg.get("unread") or msg.get("is_read") is False else "⚪"
    return f"{i}. {unread} {subject}\n   {sender}｜{date}\n   ID: {mid}"


async def list_mails(count: int = 10, folder: str = "inbox", user: str = "") -> Tuple[bool, str]:
    count = min(max(int(count or 10), 1), 50)
    args = ["message", "+list", "--limit", str(count)]
    if folder and folder != "inbox":
        args += ["--dir", folder]
    ok, data, err = await _cli_json(args, user)
    if not ok:
        return False, err
    msgs = _messages_of(data)
    if not msgs:
        return True, "（没有邮件）"
    lines = [_fmt_mail_line(i + 1, m) for i, m in enumerate(msgs)]
    return True, "\n".join(lines)


async def read_mail(mail_id: str, user: str = "") -> Tuple[bool, str]:
    ok, data, err = await _cli_json(["message", "+read", "--id", mail_id], user)
    if not ok:
        return False, err
    payload = _msg_payload(data)
    msg = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    subject = str(msg.get("subject") or "(无主题)")
    sender = msg.get("from") or msg.get("sender") or ""
    if isinstance(sender, dict):
        sender = sender.get("email") or sender.get("address") or sender.get("name") or ""
    to = msg.get("to") or []
    if isinstance(to, list):
        to = ", ".join(
            (x.get("email") or x.get("address") or "") if isinstance(x, dict) else str(x)
            for x in to
        )
    date = str(msg.get("created_at") or msg.get("date") or msg.get("time") or "")
    body = msg.get("body") or msg.get("text") or msg.get("content") or ""
    if isinstance(body, dict):
        body = body.get("text") or body.get("plain") or body.get("html") or ""
    body = re.sub(r"<[^>]+>", "", str(body)).strip()
    if len(body) > 1500:
        body = body[:1500] + "\n……（正文过长已截断，完整内容请到 Web 面板查看）"
    atts = msg.get("attachments") or []
    att_lines = ""
    if isinstance(atts, list) and atts:
        att_lines = "\n📎 附件：" + "、".join(
            f"{a.get('name') or a.get('filename') or a.get('attachment_id') or ''}({_fmt_size(a.get('size'))})"
            for a in atts if isinstance(a, dict)
        )
    return True, f"主题：{subject}\n发件人：{sender}\n收件人：{to}\n时间：{date}{att_lines}\n{'-' * 20}\n{body}"


async def _two_phase(args: List[str], user: str = "") -> Tuple[bool, str]:
    """发送/回复/转发的两段式确认：第一次返回 confirmation_token，自动带 token 重发。"""
    ok, data, err = await _cli_json(args, user)
    if not ok:
        return False, err
    payload = _msg_payload(data)
    if payload.get("confirmation_required") and payload.get("confirmation_token"):
        token = str(payload["confirmation_token"])
        ok, data, err = await _cli_json([*args, "--confirmation-token", token], user)
        if not ok:
            return False, err
        payload = _msg_payload(data)
    mid = str(payload.get("message_id") or payload.get("id") or "")
    return True, f"已发送{f'（ID: {mid}）' if mid else ''}"


async def send_mail(to: List[str], subject: str, body: str, cc: Optional[List[str]] = None,
                    bcc: Optional[List[str]] = None, user: str = "") -> Tuple[bool, str]:
    args = ["message", "+send", "--subject", subject, "--body", body]
    for addr in to:
        args += ["--to", addr]
    for addr in cc or []:
        args += ["--cc", addr]
    for addr in bcc or []:
        args += ["--bcc", addr]
    return await _two_phase(args, user)


async def reply_mail(mail_id: str, body: str, reply_all: bool = False, user: str = "") -> Tuple[bool, str]:
    args = ["message", "+reply", "--id", mail_id, "--body", body]
    if reply_all:
        args.append("--reply-all")
    return await _two_phase(args, user)


async def search_mail(keyword: str, count: int = 10, user: str = "") -> Tuple[bool, str]:
    count = min(max(int(count or 10), 1), 50)
    ok, data, err = await _cli_json(["message", "+search", "--q", keyword, "--limit", str(count)], user)
    if not ok:
        return False, err
    msgs = _messages_of(data)
    if not msgs:
        return True, "（没有匹配的邮件）"
    lines = [_fmt_mail_line(i + 1, m) for i, m in enumerate(msgs)]
    return True, "\n".join(lines)


# ==================== 聊天指令 ====================

FOLDER_ALIAS = {"收件箱": "inbox", "已发送": "sent", "回收站": "trash", "垃圾邮件": "spam",
                "inbox": "inbox", "sent": "sent", "trash": "trash", "spam": "spam"}

HELP_TEXT = """【Agently 邮箱管理指令】
📮 账号（多账号槽位，登录态按槽位隔离）
· 邮箱添加账号 名称 —— 创建账号槽位
· 邮箱切换账号 名称 / 邮箱删除账号 名称
· 邮箱账号列表 —— 查看全部槽位与登录状态
📮 授权
· 邮箱授权 —— 获取授权链接（作用于当前槽位）
· 邮箱状态 —— 查看当前槽位登录状态与邮箱地址
· 邮箱退出 —— 退出当前槽位登录
📮 邮件
· 邮件列表 [数量] [收件箱/已发送/回收站/垃圾邮件]
· 读邮件 邮件ID
· 发邮件 收件人|主题|正文（多收件人用逗号分隔）
· 回邮件 邮件ID|正文
· 搜邮件 关键词
📮 通知与定时
· 邮件通知 开启/关闭 —— 新邮件私聊通知全部管理员（默认开启）
· 回复（换行）内容 —— 快速回复最近一封通知的邮件
· 定时邮件添加 分 时 日 月 周|收件人|主题|正文
· 定时邮件列表 / 定时邮件删除 序号
⚠️ 全部指令仅插件管理员可用；后台「Agently 邮箱」面板支持可视化操作"""


@admin_handler(r"^邮箱帮助$", ignore_at_check=True)
async def cmd_help(event, match):
    await event.reply(HELP_TEXT)


@admin_handler(r"^邮箱添加账号\s*(\S+)$", ignore_at_check=True)
async def cmd_add_user(event, match):
    ok, msg = add_user(match.group(1))
    await event.reply(("✅ " if ok else "❌ ") + msg)


@admin_handler(r"^邮箱删除账号\s*(\S+)$", ignore_at_check=True)
async def cmd_remove_user(event, match):
    ok, msg = remove_user(match.group(1))
    await event.reply(("✅ " if ok else "❌ ") + msg)


@admin_handler(r"^邮箱切换账号\s*(\S+)$", ignore_at_check=True)
async def cmd_switch_user(event, match):
    ok, msg = switch_user(match.group(1))
    await event.reply(("✅ " if ok else "❌ ") + msg)


@admin_handler(r"^邮箱账号列表$", ignore_at_check=True)
async def cmd_list_users(event, match):
    data = _load_users()
    if not data["users"]:
        await event.reply("暂无账号槽位，发送「邮箱添加账号 名称」创建（如：邮箱添加账号 主邮箱）")
        return
    lines = []
    for name in data["users"]:
        status = await get_auth_status(name)
        mark = "✅已登录" if status["logged_in"] else "⚪未登录"
        email = data["emails"].get(name, "")
        cur = "👉" if name == data["current"] else "　"
        lines.append(f"{cur}{name}｜{mark}{f'｜{email}' if email else ''}")
    await event.reply("【邮箱账号槽位】\n" + "\n".join(lines) + "\n\n用「邮箱切换账号 名称」切换")


@admin_handler(r"^邮箱授权(\s*单账号)?$", ignore_at_check=True)
async def cmd_auth(event, match):
    current = get_current_user()
    force_single = bool(match.group(1))
    if not current and not force_single:
        await event.reply("还没有账号槽位，请先「邮箱添加账号 名称」创建（多账号登录态按槽位隔离）；"
                          "如只用一个邮箱，可发送「邮箱授权 单账号」直接登录")
        return
    ok, msg = await start_auth_login(current)
    if ok:
        slot = f"（槽位：{current}）" if current else ""
        await event.reply(f"✅ 请打开以下链接完成邮箱授权{slot}：\n{msg}\n"
                          f"授权完成后发送「邮箱状态」确认是否登录成功（链接 {AUTH_LOGIN_TIMEOUT // 60} 分钟内有效）")
    else:
        await event.reply(f"❌ 授权启动失败：{msg}")


@admin_handler(r"^邮箱状态$", ignore_at_check=True)
async def cmd_status(event, match):
    current = get_current_user()
    status = await get_auth_status(current)
    slot = f"槽位：{current}\n" if current else ""
    if status["logged_in"]:
        ok, data, err = await get_me(current)
        email = _load_users()["emails"].get(current, "") if current else ""
        detail = ""
        if ok:
            payload = _msg_payload(data)
            email = str(payload.get("email") or payload.get("address") or email or "")
            detail = f"\n邮箱：{email}" if email else ""
        await event.reply(f"✅ {slot}已登录{detail}")
    elif status["login_pending"]:
        await event.reply(f"⏳ {slot}授权进行中，请在浏览器完成授权后再查询")
    else:
        await event.reply(f"⚪ {slot}未登录，发送「邮箱授权」获取授权链接")


@admin_handler(r"^邮箱退出$", ignore_at_check=True)
async def cmd_logout(event, match):
    current = get_current_user()
    ok, _, err = await _cli_json(["auth", "logout"], current)
    slot = f"（槽位：{current}）" if current else ""
    await event.reply(f"✅ 已退出登录{slot}" if ok else f"❌ 退出失败：{err}")


@admin_handler(r"^邮件列表(?:\s+(\d+))?(?:\s+(\S+))?$", ignore_at_check=True)
async def cmd_list(event, match):
    num = int(match.group(1) or mail_list_limit())
    folder = FOLDER_ALIAS.get((match.group(2) or "").strip(), "inbox")
    ok, res = await list_mails(num, folder, get_current_user())
    name = next((k for k, v in FOLDER_ALIAS.items() if v == folder and not k.isascii()), folder)
    await event.reply(f"📩 {name}最新 {num} 封：\n{res}" if ok else f"❌ 获取列表失败：{res}")


@admin_handler(r"^读邮件\s*(\S+)$", ignore_at_check=True)
async def cmd_read(event, match):
    ok, res = await read_mail(match.group(1), get_current_user())
    await event.reply(f"📄 {res}" if ok else f"❌ 读取失败：{res}")


@admin_handler(r"^发邮件\s+(.+)$", ignore_at_check=True)
async def cmd_send(event, match):
    parts = match.group(1).split("|")
    if len(parts) < 3:
        await event.reply("⚠️ 格式：发邮件 收件人|主题|正文（多收件人用逗号分隔）")
        return
    to = [x.strip() for x in parts[0].replace("，", ",").split(",") if x.strip()]
    subject, body = parts[1].strip(), "|".join(parts[2:]).strip()
    if not to or not subject or not body:
        await event.reply("⚠️ 收件人、主题、正文都不能为空")
        return
    ok, res = await send_mail(to, subject, body, user=get_current_user())
    await event.reply(f"✅ {res}" if ok else f"❌ 发送失败：{res}")


@admin_handler(r"^回邮件\s+(.+)$", ignore_at_check=True)
async def cmd_reply(event, match):
    parts = match.group(1).split("|")
    if len(parts) < 2:
        await event.reply("⚠️ 格式：回邮件 邮件ID|正文")
        return
    mail_id, body = parts[0].strip(), "|".join(parts[1:]).strip()
    if not mail_id or not body:
        await event.reply("⚠️ 邮件ID 和正文都不能为空")
        return
    ok, res = await reply_mail(mail_id, body, user=get_current_user())
    await event.reply(f"✅ {res}" if ok else f"❌ 回复失败：{res}")


@admin_handler(r"^搜邮件\s+(.+)$", ignore_at_check=True)
async def cmd_search(event, match):
    keyword = match.group(1).strip()
    ok, res = await search_mail(keyword, mail_list_limit(), get_current_user())
    await event.reply(f"🔍 关键词「{keyword}」搜索结果：\n{res}" if ok else f"❌ 搜索失败：{res}")
