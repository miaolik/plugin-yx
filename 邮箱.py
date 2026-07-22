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
import secrets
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


def api_send_enabled() -> bool:
    return bool(load_config().get("api_send_enabled", False))


def api_send_token() -> str:
    return str(load_config().get("api_send_token") or "")


def set_api_send(enabled: bool) -> str:
    """开关对外发信 API；开启时自动生成密钥（已有则沿用），返回当前密钥。"""
    cfg = load_config()
    cfg["api_send_enabled"] = bool(enabled)
    token = str(cfg.get("api_send_token") or "")
    if enabled and not token:
        token = secrets.token_hex(16)
        cfg["api_send_token"] = token
    save_config(cfg)
    return token


def regen_api_send_token() -> str:
    cfg = load_config()
    token = secrets.token_hex(16)
    cfg["api_send_token"] = token
    save_config(cfg)
    return token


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


# ==================== MD 消息排版 ====================
# 聊天消息统一用原生 Markdown（msg_type=2）发送，列表/详情用表格一行一条，
# 配合按钮快捷操作：btn_send 点击直接发送指令，btn_fill 点击填入输入框。

def _md_cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "｜").replace("\n", " ").strip()


def md_table(headers: List[str], rows: List[List[Any]]) -> str:
    lines = ["|" + "|".join(_md_cell(h) for h in headers) + "|",
             "|" + "|".join(["---"] * len(headers)) + "|"]
    lines += ["|" + "|".join(_md_cell(c) for c in row) + "|" for row in rows]
    return "\n".join(lines)


def btn_send(text: str, command: str) -> Dict[str, Any]:
    """点击后以用户身份直接发送指令。"""
    return {"text": text, "data": command, "type": 2, "enter": True}


def btn_fill(text: str, command: str) -> Dict[str, Any]:
    """点击后把指令填入输入框，用户补充内容后发送。"""
    return {"text": text, "data": command, "type": 2}


def chunk_buttons(buttons: List[Dict[str, Any]], per_row: int = 4) -> List[List[Dict[str, Any]]]:
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


async def reply_md(event, text: str, buttons: Optional[List[List[Dict[str, Any]]]] = None) -> None:
    kwargs: Dict[str, Any] = {"msg_type": 2}
    if buttons:
        kwargs["buttons"] = buttons
    await event.reply(text, **kwargs)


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


def _mail_brief(msg: Dict[str, Any]) -> Dict[str, str]:
    sender = msg.get("from") or msg.get("sender") or {}
    if isinstance(sender, dict):
        sender = sender.get("email") or sender.get("address") or sender.get("name") or ""
    return {
        "id": str(msg.get("message_id") or msg.get("id") or ""),
        "subject": str(msg.get("subject") or "(无主题)"),
        "sender": str(sender or ""),
        "date": str(msg.get("created_at") or msg.get("date") or msg.get("time") or msg.get("received_at") or "")[:19],
        "unread": "🔵" if msg.get("is_unread") or msg.get("unread") or msg.get("is_read") is False else "⚪",
    }


async def fetch_mails(count: int = 10, folder: str = "inbox", user: str = "") -> Tuple[bool, Any]:
    """拉取邮件列表。成功返回 (True, [邮件dict])，失败 (False, 错误信息)。"""
    count = min(max(int(count or 10), 1), 50)
    args = ["message", "+list", "--limit", str(count)]
    if folder and folder != "inbox":
        args += ["--dir", folder]
    ok, data, err = await _cli_json(args, user)
    if not ok:
        return False, err
    return True, _messages_of(data)


async def list_mails(count: int = 10, folder: str = "inbox", user: str = "") -> Tuple[bool, str]:
    ok, res = await fetch_mails(count, folder, user)
    if not ok:
        return False, res
    if not res:
        return True, "（没有邮件）"
    lines = [_fmt_mail_line(i + 1, m) for i, m in enumerate(res)]
    return True, "\n".join(lines)


async def fetch_mail(mail_id: str, user: str = "") -> Tuple[bool, Any]:
    """读取单封邮件。成功返回 (True, 字段dict)，失败 (False, 错误信息)。"""
    ok, data, err = await _cli_json(["message", "+read", "--id", mail_id], user)
    if not ok:
        return False, err
    payload = _msg_payload(data)
    msg = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    brief = _mail_brief(msg)
    to = msg.get("to") or []
    if isinstance(to, list):
        to = ", ".join(
            (x.get("email") or x.get("address") or "") if isinstance(x, dict) else str(x)
            for x in to
        )
    body = msg.get("body") or msg.get("text") or msg.get("content") or ""
    if isinstance(body, dict):
        body = body.get("text") or body.get("plain") or body.get("html") or ""
    body = re.sub(r"<[^>]+>", "", str(body)).strip()
    if len(body) > 1500:
        body = body[:1500] + "\n……（正文过长已截断，完整内容请到 Web 面板查看）"
    atts = msg.get("attachments") or []
    att_text = ""
    if isinstance(atts, list) and atts:
        att_text = "、".join(
            f"{a.get('name') or a.get('filename') or a.get('attachment_id') or ''}({_fmt_size(a.get('size'))})"
            for a in atts if isinstance(a, dict)
        )
    brief.update({"id": brief["id"] or str(mail_id), "to": str(to or ""),
                  "date": str(msg.get("created_at") or msg.get("date") or msg.get("time") or ""),
                  "body": body, "attachments": att_text})
    return True, brief


async def read_mail(mail_id: str, user: str = "") -> Tuple[bool, str]:
    ok, res = await fetch_mail(mail_id, user)
    if not ok:
        return False, res
    att_lines = f"\n📎 附件：{res['attachments']}" if res["attachments"] else ""
    return True, (f"主题：{res['subject']}\n发件人：{res['sender']}\n收件人：{res['to']}\n"
                  f"时间：{res['date']}{att_lines}\n{'-' * 20}\n{res['body']}")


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


async def fetch_search(keyword: str, count: int = 10, user: str = "") -> Tuple[bool, Any]:
    """搜索邮件。成功返回 (True, [邮件dict])，失败 (False, 错误信息)。"""
    count = min(max(int(count or 10), 1), 50)
    ok, data, err = await _cli_json(["message", "+search", "--q", keyword, "--limit", str(count)], user)
    if not ok:
        return False, err
    return True, _messages_of(data)


async def search_mail(keyword: str, count: int = 10, user: str = "") -> Tuple[bool, str]:
    ok, res = await fetch_search(keyword, count, user)
    if not ok:
        return False, res
    if not res:
        return True, "（没有匹配的邮件）"
    lines = [_fmt_mail_line(i + 1, m) for i, m in enumerate(res)]
    return True, "\n".join(lines)


# ==================== 聊天指令 ====================

FOLDER_ALIAS = {"收件箱": "inbox", "已发送": "sent", "回收站": "trash", "垃圾邮件": "spam",
                "inbox": "inbox", "sent": "sent", "trash": "trash", "spam": "spam"}

HELP_TEXT = "# 📨 Agently 邮箱管理\n" + md_table(
    ["指令", "说明"],
    [
        ["邮箱添加账号 名称", "创建账号槽位（登录态按槽位隔离）"],
        ["邮箱切换账号 / 邮箱删除账号 名称", "切换 / 删除槽位"],
        ["邮箱账号列表", "全部槽位与登录状态"],
        ["邮箱授权 / 邮箱状态 / 邮箱退出", "授权链接 / 登录状态 / 退出登录"],
        ["邮件列表 [数量] [文件夹]", "收件箱/已发送/回收站/垃圾邮件"],
        ["读邮件 邮件ID", "查看邮件详情（列表按钮可直达）"],
        ["发邮件 收件人｜主题｜正文", "多收件人用逗号分隔"],
        ["回邮件 邮件ID｜正文", "回复指定邮件"],
        ["搜邮件 关键词", "关键词搜索"],
        ["邮件通知 开启/关闭", "新邮件私聊通知管理员（默认开启）"],
        ["回复（换行）内容", "快速回复最近一封通知的邮件"],
        ["定时邮件添加 分 时 日 月 周｜收件人｜主题｜正文", "Cron 定时发信"],
        ["定时邮件列表 / 定时邮件删除 序号", "管理定时任务"],
        ["发信API 开启/关闭/状态/重置密钥", "对外发邮件 API（默认关闭）"],
    ],
) + "\n\n> ⚠️ 全部指令仅插件管理员可用；后台「Agently 邮箱」面板支持可视化操作"

HELP_BUTTONS = [
    [btn_send("📩 邮件列表", "邮件列表"), btn_send("📮 邮箱状态", "邮箱状态"),
     btn_send("👥 账号列表", "邮箱账号列表")],
    [btn_fill("✉️ 发邮件", "发邮件 "), btn_fill("🔍 搜邮件", "搜邮件 "),
     btn_send("⏰ 定时邮件", "定时邮件列表")],
]


@admin_handler(r"^邮箱帮助$", ignore_at_check=True)
async def cmd_help(event, match):
    await reply_md(event, HELP_TEXT, HELP_BUTTONS)


async def _reply_result(event, ok: bool, msg: str,
                        buttons: Optional[List[List[Dict[str, Any]]]] = None) -> None:
    await reply_md(event, ("✅ " if ok else "❌ ") + msg, buttons)


@admin_handler(r"^邮箱添加账号\s*(\S+)$", ignore_at_check=True)
async def cmd_add_user(event, match):
    ok, msg = add_user(match.group(1))
    await _reply_result(event, ok, msg,
                        [[btn_send("👥 账号列表", "邮箱账号列表"), btn_send("🔑 邮箱授权", "邮箱授权")]] if ok else None)


@admin_handler(r"^邮箱删除账号\s*(\S+)$", ignore_at_check=True)
async def cmd_remove_user(event, match):
    ok, msg = remove_user(match.group(1))
    await _reply_result(event, ok, msg,
                        [[btn_send("👥 账号列表", "邮箱账号列表")]] if ok else None)


@admin_handler(r"^邮箱切换账号\s*(\S+)$", ignore_at_check=True)
async def cmd_switch_user(event, match):
    ok, msg = switch_user(match.group(1))
    await _reply_result(event, ok, msg,
                        [[btn_send("📮 邮箱状态", "邮箱状态"), btn_send("📩 邮件列表", "邮件列表")]] if ok else None)


@admin_handler(r"^邮箱账号列表$", ignore_at_check=True)
async def cmd_list_users(event, match):
    data = _load_users()
    if not data["users"]:
        await reply_md(event, "暂无账号槽位，发送「邮箱添加账号 名称」创建（如：邮箱添加账号 主邮箱）",
                       [[btn_fill("➕ 添加账号", "邮箱添加账号 ")]])
        return
    rows = []
    switch_btns = []
    for name in data["users"]:
        status = await get_auth_status(name)
        mark = "✅ 已登录" if status["logged_in"] else "⚪ 未登录"
        cur = "👉 当前" if name == data["current"] else ""
        rows.append([name, mark, data["emails"].get(name, "") or "—", cur])
        if name != data["current"]:
            switch_btns.append(btn_send(f"⇄ {name}", f"邮箱切换账号 {name}"))
    text = "# 👥 邮箱账号槽位\n" + md_table(["槽位", "状态", "邮箱", "当前"], rows) + \
           "\n\n> 点按钮切换槽位，或发「邮箱切换账号 名称」"
    buttons = chunk_buttons(switch_btns[:8], 4)
    buttons.append([btn_fill("➕ 添加账号", "邮箱添加账号 "), btn_send("🔑 邮箱授权", "邮箱授权"),
                    btn_send("📮 邮箱状态", "邮箱状态")])
    await reply_md(event, text, buttons)


@admin_handler(r"^邮箱授权(\s*单账号)?$", ignore_at_check=True)
async def cmd_auth(event, match):
    current = get_current_user()
    force_single = bool(match.group(1))
    if not current and not force_single:
        await reply_md(event,
                       "还没有账号槽位，请先「邮箱添加账号 名称」创建（多账号登录态按槽位隔离）；"
                       "如只用一个邮箱，可发送「邮箱授权 单账号」直接登录",
                       [[btn_fill("➕ 添加账号", "邮箱添加账号 "), btn_send("🔑 单账号授权", "邮箱授权 单账号")]])
        return
    ok, msg = await start_auth_login(current)
    if ok:
        slot = f"（槽位：{current}）" if current else ""
        await reply_md(event,
                       f"✅ 请打开以下链接完成邮箱授权{slot}：\n{msg}\n"
                       f"> 授权完成后点「邮箱状态」确认是否登录成功（链接 {AUTH_LOGIN_TIMEOUT // 60} 分钟内有效）",
                       [[{"text": "🔗 打开授权页", "link": msg}, btn_send("📮 邮箱状态", "邮箱状态")]])
    else:
        await reply_md(event, f"❌ 授权启动失败：{msg}")


@admin_handler(r"^邮箱状态$", ignore_at_check=True)
async def cmd_status(event, match):
    current = get_current_user()
    status = await get_auth_status(current)
    slot = f"槽位：{current}\n" if current else ""
    if status["logged_in"]:
        ok, data, err = await get_me(current)
        email = _load_users()["emails"].get(current, "") if current else ""
        if ok:
            payload = _msg_payload(data)
            email = str(payload.get("email") or payload.get("address") or email or "")
        rows = [["槽位", current or "（单账号）"], ["状态", "✅ 已登录"]]
        if email:
            rows.append(["邮箱", email])
        await reply_md(event, "# 📮 邮箱状态\n" + md_table(["项目", "内容"], rows),
                       [[btn_send("📩 邮件列表", "邮件列表"), btn_fill("✉️ 发邮件", "发邮件 "),
                         btn_send("👥 账号列表", "邮箱账号列表")]])
    elif status["login_pending"]:
        await reply_md(event, f"⏳ {slot}授权进行中，请在浏览器完成授权后再查询",
                       [[btn_send("🔄 再查一次", "邮箱状态")]])
    else:
        await reply_md(event, f"⚪ {slot}未登录，发送「邮箱授权」获取授权链接",
                       [[btn_send("🔑 邮箱授权", "邮箱授权")]])


@admin_handler(r"^邮箱退出$", ignore_at_check=True)
async def cmd_logout(event, match):
    current = get_current_user()
    ok, _, err = await _cli_json(["auth", "logout"], current)
    slot = f"（槽位：{current}）" if current else ""
    await reply_md(event, f"✅ 已退出登录{slot}" if ok else f"❌ 退出失败：{err}",
                   [[btn_send("🔑 重新授权", "邮箱授权"), btn_send("👥 账号列表", "邮箱账号列表")]] if ok else None)


def _mail_table_message(title: str, msgs: List[Dict[str, Any]], refresh_cmd: str) -> Tuple[str, List[List[Dict[str, Any]]]]:
    """邮件列表 → MD 表格（一行一封）+ 按钮（点序号直达详情）。"""
    briefs = [_mail_brief(m) for m in msgs]
    rows = [[i, b["unread"], b["subject"][:30], b["sender"], b["date"]]
            for i, b in enumerate(briefs, 1)]
    text = f"# {title}\n" + md_table(["#", "状态", "主题", "发件人", "时间"], rows) + \
           "\n\n> 点序号按钮看详情；回复用详情里的「回复此邮件」按钮"
    read_btns = [btn_send(f"📄 {i}", f"读邮件 {b['id']}")
                 for i, b in enumerate(briefs, 1) if b["id"]][:10]
    buttons = chunk_buttons(read_btns, 5)
    buttons.append([btn_send("🔄 刷新", refresh_cmd), btn_fill("✉️ 发邮件", "发邮件 "),
                    btn_fill("🔍 搜邮件", "搜邮件 ")])
    return text, buttons


@admin_handler(r"^邮件列表(?:\s+(\d+))?(?:\s+(\S+))?$", ignore_at_check=True)
async def cmd_list(event, match):
    num = int(match.group(1) or mail_list_limit())
    folder = FOLDER_ALIAS.get((match.group(2) or "").strip(), "inbox")
    ok, res = await fetch_mails(num, folder, get_current_user())
    name = next((k for k, v in FOLDER_ALIAS.items() if v == folder and not k.isascii()), folder)
    if not ok:
        await reply_md(event, f"❌ 获取列表失败：{res}")
        return
    if not res:
        await reply_md(event, f"📩 {name}没有邮件",
                       [[btn_send("🔄 刷新", f"邮件列表 {num} {name}"), btn_fill("✉️ 发邮件", "发邮件 ")]])
        return
    text, buttons = _mail_table_message(f"📩 {name}（最新 {len(res)} 封）", res, f"邮件列表 {num} {name}")
    await reply_md(event, text, buttons)


@admin_handler(r"^读邮件\s*(\S+)$", ignore_at_check=True)
async def cmd_read(event, match):
    ok, res = await fetch_mail(match.group(1), get_current_user())
    if not ok:
        await reply_md(event, f"❌ 读取失败：{res}")
        return
    rows = [["发件人", res["sender"]], ["收件人", res["to"]], ["时间", res["date"]]]
    if res["attachments"]:
        rows.append(["📎 附件", res["attachments"]])
    text = (f"# 📄 {res['subject']}\n" + md_table(["项目", "内容"], rows) +
            "\n\n" + (res["body"] or "（无正文）"))
    await reply_md(event, text, [
        [btn_fill("↩️ 回复此邮件", f"回邮件 {res['id']}|"), btn_send("📩 返回列表", "邮件列表")],
    ])


@admin_handler(r"^发邮件\s+(.+)$", ignore_at_check=True)
async def cmd_send(event, match):
    parts = match.group(1).split("|")
    if len(parts) < 3:
        await reply_md(event, "⚠️ 格式：发邮件 收件人｜主题｜正文（多收件人用逗号分隔）",
                       [[btn_fill("✉️ 发邮件", "发邮件 ")]])
        return
    to = [x.strip() for x in parts[0].replace("，", ",").split(",") if x.strip()]
    subject, body = parts[1].strip(), "|".join(parts[2:]).strip()
    if not to or not subject or not body:
        await reply_md(event, "⚠️ 收件人、主题、正文都不能为空")
        return
    ok, res = await send_mail(to, subject, body, user=get_current_user())
    await reply_md(event, f"✅ {res}" if ok else f"❌ 发送失败：{res}",
                   [[btn_send("📤 已发送列表", "邮件列表 10 已发送")]] if ok else None)


@admin_handler(r"^回邮件\s+(.+)$", ignore_at_check=True)
async def cmd_reply(event, match):
    parts = match.group(1).split("|")
    if len(parts) < 2:
        await reply_md(event, "⚠️ 格式：回邮件 邮件ID｜正文")
        return
    mail_id, body = parts[0].strip(), "|".join(parts[1:]).strip()
    if not mail_id or not body:
        await reply_md(event, "⚠️ 邮件ID 和正文都不能为空")
        return
    ok, res = await reply_mail(mail_id, body, user=get_current_user())
    await reply_md(event, f"✅ {res}" if ok else f"❌ 回复失败：{res}",
                   [[btn_send("📩 邮件列表", "邮件列表")]] if ok else None)


API_SEND_PATH = "/api/ext/agentlymail/api/send"


def _api_send_status_message() -> Tuple[str, List[List[Dict[str, Any]]]]:
    enabled = api_send_enabled()
    token = api_send_token()
    rows = [["状态", "✅ 已开启" if enabled else "⚪ 已关闭"],
            ["接口", f"POST {API_SEND_PATH}"],
            ["密钥", token or "（开启后自动生成）"]]
    text = ("# 🔌 发信 API\n" + md_table(["项目", "内容"], rows) +
            "\n\n> 外部 POST JSON：to/subject/body（可选 cc/bcc/user/token），"
            "密钥放 token 字段或 X-API-Token 请求头，返回 JSON 结果")
    buttons = [[btn_send(f"⇄ 点此{'关闭' if enabled else '开启'}", f"发信API {'关闭' if enabled else '开启'}"),
                btn_send("🔁 重置密钥", "发信API 重置密钥"),
                btn_send("🔄 刷新", "发信API 状态")]]
    return text, buttons


@admin_handler(r"^发信API\s*(开启|关闭|状态|重置密钥)$", ignore_at_check=True)
async def cmd_api_send(event, match):
    op = match.group(1)
    if op == "开启":
        set_api_send(True)
    elif op == "关闭":
        set_api_send(False)
    elif op == "重置密钥":
        regen_api_send_token()
    text, buttons = _api_send_status_message()
    await reply_md(event, text, buttons)


@admin_handler(r"^搜邮件\s+(.+)$", ignore_at_check=True)
async def cmd_search(event, match):
    keyword = match.group(1).strip()
    ok, res = await fetch_search(keyword, mail_list_limit(), get_current_user())
    if not ok:
        await reply_md(event, f"❌ 搜索失败：{res}")
        return
    if not res:
        await reply_md(event, f"🔍 关键词「{keyword}」没有匹配的邮件",
                       [[btn_fill("🔍 换个关键词", "搜邮件 "), btn_send("📩 邮件列表", "邮件列表")]])
        return
    text, buttons = _mail_table_message(f"🔍 搜索「{keyword}」（{len(res)} 封）", res, f"搜邮件 {keyword}")
    await reply_md(event, text, buttons)
