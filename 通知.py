#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""新邮件私聊通知 + 定时发信（5 段 Cron）+ 快捷回复。

通知：每个账号槽位起一个 `agently-cli message +watch` 长驻子进程（NDJSON，
每行一封新邮件），收到后主动私聊 admins.txt 里的每个管理员；图片附件直接
发图，其它附件下载后作为文件上传，超大附件（仅有 download_url）发链接。
定时：data/schedules.json 里的任务由分钟级循环按 Cron 匹配触发发信。
"""

import asyncio
import json
import mimetypes
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.plugin.decorators import on_load, on_unload

from .邮箱 import (
    BASE_DIR,
    _cli_env,
    _cli_json,
    _load_admins,
    _load_users,
    _read_json_file,
    _resolve_cli,
    _write_json_file,
    admin_handler,
    btn_fill,
    btn_send,
    get_current_user,
    load_config,
    md_table,
    reply_mail,
    reply_md,
    save_config,
    send_mail,
)

SCHEDULES_FILE = BASE_DIR / "data" / "schedules.json"
DOWNLOAD_DIR = BASE_DIR / "data" / "downloads"
WATCH_RETRY_DELAY = 60
BODY_PREVIEW_LIMIT = 800
MAX_SCHEDULES = 50

# 槽位 -> 最近一封通知过的邮件 ID（快捷回复用）
_LAST_MAIL: Dict[str, str] = {}
_WATCHERS: Dict[str, subprocess.Popen] = {}
_STOPPING = False
_TASKS: List[asyncio.Task] = []


# ==================== 发送器 ====================

def _get_sender():
    import core.bot.manager as _mgr
    ref = getattr(_mgr, "_bot_manager_ref", None)
    if not ref or not getattr(ref, "_bots", None):
        return None
    try:
        return next(iter(ref._bots.values())).sender
    except Exception:
        return None


def notify_enabled() -> bool:
    return bool(load_config().get("mail_notify", True))


def set_notify_enabled(value: bool) -> None:
    cfg = load_config()
    cfg["mail_notify"] = bool(value)
    save_config(cfg)


async def _dm_admins(text: str, buttons: Optional[List[List[Dict[str, Any]]]] = None,
                     md: bool = False) -> None:
    sender = _get_sender()
    if not sender:
        return
    kwargs: Dict[str, Any] = {}
    if md or buttons:
        kwargs["msg_type"] = 2
    if buttons:
        kwargs["buttons"] = buttons
    for admin in _load_admins():
        try:
            await sender.send_to_user(admin, text, **kwargs)
        except Exception:
            pass


# ==================== 附件处理 ====================

def _is_image(att: Dict[str, Any]) -> bool:
    ctype = str(att.get("content_type") or "").lower()
    if ctype.startswith("image/"):
        return True
    name = str(att.get("filename") or att.get("name") or "")
    guessed = mimetypes.guess_type(name)[0] or ""
    return guessed.startswith("image/")


async def _download_attachment(msg_id: str, att: Dict[str, Any], user: str) -> Optional[Path]:
    """用 CLI 下载普通附件（有 attachment_id 的），返回本地路径。"""
    att_id = str(att.get("attachment_id") or "")
    if not att_id:
        return None
    out_dir = DOWNLOAD_DIR / att_id
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return None
    rel = str(out_dir.relative_to(BASE_DIR))
    ok, _, _ = await _cli_json(
        ["attachment", "+download", "--msg", msg_id, "--att", att_id, "--output", rel], user
    )
    if not ok:
        return None
    files = [p for p in out_dir.iterdir() if p.is_file()]
    return files[0] if files else None


async def _send_attachments_to_admins(msg_id: str, atts: List[Dict[str, Any]], user: str) -> None:
    sender = _get_sender()
    if not sender:
        return
    admins = _load_admins()
    for att in atts:
        if not isinstance(att, dict):
            continue
        name = str(att.get("filename") or att.get("name") or "附件")
        url = str(att.get("download_url") or "")
        if not att.get("attachment_id"):
            if url:
                await _dm_admins(f"📎 大附件「{name}」请通过链接下载：\n{url}")
            continue
        path = await _download_attachment(msg_id, att, user)
        if not path:
            await _dm_admins(f"📎 附件「{name}」下载失败")
            continue
        for admin in admins:
            try:
                if _is_image(att):
                    await sender.reply_image(None, path.read_bytes(), f"🖼 {name}", target_user_id=admin)
                else:
                    await sender.reply_file(None, str(path), f"📎 {name}", file_name=name, target_user_id=admin)
            except Exception:
                pass


# ==================== 新邮件通知 ====================

def _slot_label(user: str) -> str:
    return f"｜槽位：{user}" if user else ""

def _mail_notify_message(msg: Dict[str, Any], user: str, msg_id: str) -> Tuple[str, List[List[Dict[str, Any]]]]:
    """新邮件通知 → MD 表格（一行一项区分开）+ 快捷回复按钮。"""
    sender = msg.get("from") or {}
    if isinstance(sender, dict):
        sender = sender.get("email") or sender.get("name") or ""
    subject = str(msg.get("subject") or "(无主题)")
    date = str(msg.get("created_at") or msg.get("date") or msg.get("time") or "")[:19]
    body = msg.get("body") or msg.get("snippet") or ""
    body = re.sub(r"<[^>]+>", "", str(body)).strip()
    if len(body) > BODY_PREVIEW_LIMIT:
        body = body[:BODY_PREVIEW_LIMIT] + "\n……（正文过长已截断）"
    rows = [["发件人", sender], ["主题", subject]]
    if date:
        rows.append(["时间", date])
    if user:
        rows.append(["槽位", user])
    text = ("# 📬 收到新邮件\n" + md_table(["项目", "内容"], rows) +
            "\n\n" + (body or "（无正文）") +
            "\n\n> 💬 点「快速回复」后补充内容，或发「回复」+ 回车 + 内容")
    buttons = [[btn_fill("💬 快速回复", f"回邮件 {msg_id}|"),
                btn_send("📄 查看详情", f"读邮件 {msg_id}"),
                btn_send("📩 邮件列表", "邮件列表")]]
    return text, buttons


async def _handle_watch_line(line: str, user: str) -> None:
    try:
        data = json.loads(line)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    msg = data.get("message") if isinstance(data.get("message"), dict) else data
    msg_id = str(msg.get("message_id") or "")
    if not msg_id or str(msg.get("dir") or "inbox").lower() == "sent":
        return
    _LAST_MAIL[user or "__default__"] = msg_id
    if not notify_enabled():
        return
    text, buttons = _mail_notify_message(msg, user, msg_id)
    await _dm_admins(text, buttons, md=True)
    atts = msg.get("attachments")
    if isinstance(atts, list) and atts:
        await _send_attachments_to_admins(msg_id, atts, user)


def _watch_thread(user: str, loop: asyncio.AbstractEventLoop) -> None:
    """长驻线程：跑 `message +watch` 并把每行 NDJSON 派回事件循环处理。"""
    key = user or "__default__"
    while not _STOPPING:
        cli = _resolve_cli()
        if not cli:
            time.sleep(WATCH_RETRY_DELAY)
            continue
        try:
            proc = subprocess.Popen(
                [cli, "message", "+watch"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=str(BASE_DIR),
                env=_cli_env(user),
            )
        except Exception:
            time.sleep(WATCH_RETRY_DELAY)
            continue
        _WATCHERS[key] = proc
        try:
            for raw in iter(proc.stdout.readline, b""):
                if _STOPPING:
                    break
                text = raw.decode("utf-8", "replace").strip()
                if text:
                    asyncio.run_coroutine_threadsafe(_handle_watch_line(text, user), loop)
        except Exception:
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            _WATCHERS.pop(key, None)
        if not _STOPPING:
            time.sleep(WATCH_RETRY_DELAY)


def _start_watchers(loop: asyncio.AbstractEventLoop) -> None:
    users = _load_users()["users"] or [""]
    for user in users:
        threading.Thread(target=_watch_thread, args=(user, loop), daemon=True).start()


# ==================== 快捷回复 ====================

@admin_handler(r"^回复\s*[\r\n]+([\s\S]+)$", ignore_at_check=True)
async def cmd_quick_reply(event, match):
    user = get_current_user()
    mail_id = _LAST_MAIL.get(user or "__default__", "")
    if not mail_id:
        await reply_md(event, "⚠️ 暂无可回复的邮件（还没有收到过新邮件通知）",
                       [[btn_send("📩 邮件列表", "邮件列表")]])
        return
    body = match.group(1).strip()
    if not body:
        await reply_md(event, "⚠️ 回复内容不能为空")
        return
    ok, res = await reply_mail(mail_id, body, user=user)
    await reply_md(event, f"✅ {res}" if ok else f"❌ 回复失败：{res}",
                   [[btn_send("📩 邮件列表", "邮件列表")]] if ok else None)


@admin_handler(r"^邮件通知\s*(开启|关闭)$", ignore_at_check=True)
async def cmd_notify_toggle(event, match):
    enable = match.group(1) == "开启"
    set_notify_enabled(enable)
    await reply_md(event, f"✅ 新邮件私聊通知已{'开启' if enable else '关闭'}",
                   [[btn_send(f"⇄ 点此{'关闭' if enable else '开启'}", f"邮件通知 {'关闭' if enable else '开启'}")]])


# ==================== 5 段 Cron ====================

def _parse_cron_field(expr: str, lo: int, hi: int) -> Optional[set]:
    values: set = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            return None
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                return None
            step = int(step_s)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                return None
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
        else:
            return None
        if start < lo or end > hi or start > end:
            return None
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expr: str) -> Optional[List[set]]:
    """解析 5 段 Cron（分 时 日 月 周；周 0-7，7=周日）。非法返回 None。"""
    fields = str(expr or "").split()
    if len(fields) != 5:
        return None
    ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    parsed = []
    for f, (lo, hi) in zip(fields, ranges):
        vals = _parse_cron_field(f, lo, hi)
        if vals is None:
            return None
        parsed.append(vals)
    if 7 in parsed[4]:
        parsed[4].discard(7)
        parsed[4].add(0)
    return parsed


def cron_match(parsed: List[set], dt: datetime) -> bool:
    return (
        dt.minute in parsed[0]
        and dt.hour in parsed[1]
        and dt.day in parsed[2]
        and dt.month in parsed[3]
        and (dt.isoweekday() % 7) in parsed[4]
    )


def load_schedules() -> List[Dict[str, Any]]:
    data = _read_json_file(SCHEDULES_FILE, [])
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def save_schedules(items: List[Dict[str, Any]]) -> None:
    _write_json_file(SCHEDULES_FILE, items)


def add_schedule(cron: str, to: List[str], subject: str, body: str, user: str) -> Tuple[bool, str]:
    if parse_cron(cron) is None:
        return False, f"Cron 表达式无效：{cron}（格式：分 时 日 月 周，如 0 9 * * 1-5）"
    items = load_schedules()
    if len(items) >= MAX_SCHEDULES:
        return False, f"定时任务最多 {MAX_SCHEDULES} 个"
    items.append({"cron": cron, "to": to, "subject": subject, "body": body, "user": user})
    save_schedules(items)
    return True, f"已添加定时邮件 #{len(items)}：{cron} → {', '.join(to)}"


async def _run_schedules(dt: datetime) -> None:
    for i, item in enumerate(load_schedules(), 1):
        parsed = parse_cron(str(item.get("cron") or ""))
        if not parsed or not cron_match(parsed, dt):
            continue
        to = [str(x) for x in (item.get("to") or []) if str(x).strip()]
        subject = str(item.get("subject") or "")
        body = str(item.get("body") or "")
        user = str(item.get("user") or "")
        if not to or not subject or not body:
            continue
        ok, res = await send_mail(to, subject, body, user=user)
        mark = "✅" if ok else "❌"
        await _dm_admins(f"⏰ 定时邮件 #{i}（{item.get('cron')}{_slot_label(user)}）\n"
                         f"{mark} {', '.join(to)}｜{subject}｜{res}")


async def _scheduler_loop() -> None:
    last_minute = None
    while not _STOPPING:
        now = datetime.now()
        minute = (now.year, now.month, now.day, now.hour, now.minute)
        if minute != last_minute:
            last_minute = minute
            try:
                await _run_schedules(now)
            except Exception:
                pass
        await asyncio.sleep(60 - datetime.now().second or 1)


@admin_handler(r"^定时邮件添加\s+(.+)$", ignore_at_check=True)
async def cmd_schedule_add(event, match):
    parts = match.group(1).split("|")
    if len(parts) < 4:
        await reply_md(event, "⚠️ 格式：定时邮件添加 分 时 日 月 周｜收件人｜主题｜正文\n"
                          "例：定时邮件添加 0 9 * * 1-5|a@qq.com|早报|该起床了")
        return
    cron = parts[0].strip()
    to = [x.strip() for x in parts[1].replace("，", ",").split(",") if x.strip()]
    subject, body = parts[2].strip(), "|".join(parts[3:]).strip()
    if not to or not subject or not body:
        await reply_md(event, "⚠️ 收件人、主题、正文都不能为空")
        return
    ok, msg = add_schedule(cron, to, subject, body, get_current_user())
    await reply_md(event, ("✅ " if ok else "❌ ") + msg,
                   [[btn_send("⏰ 定时邮件列表", "定时邮件列表")]] if ok else None)


@admin_handler(r"^定时邮件列表$", ignore_at_check=True)
async def cmd_schedule_list(event, match):
    items = load_schedules()
    if not items:
        await reply_md(event, "暂无定时邮件，用「定时邮件添加 分 时 日 月 周｜收件人｜主题｜正文」创建",
                       [[btn_fill("➕ 添加定时邮件", "定时邮件添加 ")]])
        return
    rows = [
        [i, x.get("cron"), str(x.get("user") or "") or "—",
         ", ".join(x.get("to") or []), x.get("subject")]
        for i, x in enumerate(items, 1)
    ]
    text = "# ⏰ 定时邮件\n" + md_table(["#", "Cron", "槽位", "收件人", "主题"], rows) + \
           "\n\n> 用「定时邮件删除 序号」删除"
    await reply_md(event, text,
                   [[btn_fill("➕ 添加", "定时邮件添加 "), btn_fill("🗑 删除", "定时邮件删除 ")]])


@admin_handler(r"^定时邮件删除\s*(\d+)$", ignore_at_check=True)
async def cmd_schedule_remove(event, match):
    idx = int(match.group(1))
    items = load_schedules()
    if not 1 <= idx <= len(items):
        await reply_md(event, f"❌ 序号 {idx} 不存在（当前共 {len(items)} 个）",
                       [[btn_send("⏰ 定时邮件列表", "定时邮件列表")]])
        return
    removed = items.pop(idx - 1)
    save_schedules(items)
    await reply_md(event, f"✅ 已删除定时邮件 #{idx}：{removed.get('cron')} → {', '.join(removed.get('to') or [])}",
                   [[btn_send("⏰ 定时邮件列表", "定时邮件列表")]])


# ==================== 生命周期 ====================

@on_load
async def start_background():
    loop = asyncio.get_running_loop()
    _start_watchers(loop)
    _TASKS.append(asyncio.create_task(_scheduler_loop()))


@on_unload
def stop_background():
    global _STOPPING
    _STOPPING = True
    for proc in list(_WATCHERS.values()):
        try:
            proc.kill()
        except Exception:
            pass
    for task in _TASKS:
        try:
            task.cancel()
        except Exception:
            pass
