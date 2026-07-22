#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Web 管理面板：账号槽位 / 授权 / 收件箱 / 发信 / 搜索 / 管理员配置。

除对外发信 API（开关 + 密钥校验）外，所有路由复用后台登录鉴权。
"""

import hmac
import re
from typing import Any, Dict

from aiohttp import web

from core.plugin.decorators import on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page

from .邮箱 import (
    BASE_DIR,
    _cli_json,
    _load_admins,
    _load_users,
    _save_admins,
    add_user,
    api_send_enabled,
    api_send_token,
    get_auth_status,
    get_me,
    list_mails,
    load_config,
    read_mail,
    remove_user,
    reply_mail,
    save_config,
    search_mail,
    send_mail,
    start_auth_login,
    switch_user,
)

PAGE_KEY = "agentlymail-panel"


async def _json_body(request: web.Request) -> Dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _user_of(body: Dict[str, Any]) -> str:
    return str(body.get("user") or "").strip()


def _addrs_of(body: Dict[str, Any], key: str):
    raw = body.get(key) or ""
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [x.strip() for x in str(raw).replace("，", ",").split(",") if x.strip()]


# ==================== 账号槽位 ====================

@register_route("GET", "/api/ext/agentlymail/users")
async def api_get_users(request: web.Request):
    return web.json_response({"success": True, "data": _load_users()})


@register_route("POST", "/api/ext/agentlymail/users")
async def api_manage_users(request: web.Request):
    body = await _json_body(request)
    op = str(body.get("op") or "").strip()
    name = str(body.get("name") or "").strip()
    if op == "add":
        ok, msg = add_user(name)
    elif op == "delete":
        ok, msg = remove_user(name)
    elif op == "switch":
        ok, msg = switch_user(name)
    else:
        ok, msg = False, "未知操作"
    return web.json_response({"success": ok, "message": msg, "data": _load_users()})


@register_route("POST", "/api/ext/agentlymail/users/status")
async def api_user_status(request: web.Request):
    """查询指定槽位的登录状态与邮箱地址。"""
    body = await _json_body(request)
    name = _user_of(body)
    if name and name not in _load_users()["users"]:
        return web.json_response({"success": False, "message": f"槽位「{name}」不存在"})
    status = await get_auth_status(name)
    email = ""
    if status.get("logged_in"):
        ok, data, _ = await get_me(name)
        if ok and isinstance(data, dict):
            payload = data.get("data") if isinstance(data.get("data"), dict) else data
            if isinstance(payload, dict):
                email = str(payload.get("email") or payload.get("address") or "")
        if not email:
            email = _load_users()["emails"].get(name, "")
    return web.json_response({"success": True, "data": {"name": name, "status": status, "email": email}})


# ==================== 授权 ====================

@register_route("POST", "/api/ext/agentlymail/auth/login")
async def api_auth_login(request: web.Request):
    body = await _json_body(request)
    ok, msg = await start_auth_login(_user_of(body))
    return web.json_response({"success": ok, "message" if not ok else "url": msg})


@register_route("POST", "/api/ext/agentlymail/auth/logout")
async def api_auth_logout(request: web.Request):
    body = await _json_body(request)
    ok, _, err = await _cli_json(["auth", "logout"], _user_of(body))
    return web.json_response({"success": ok, "message": "已退出登录" if ok else err})


# ==================== 邮件 ====================

@register_route("POST", "/api/ext/agentlymail/list")
async def api_list(request: web.Request):
    body = await _json_body(request)
    count = int(body.get("count") or 10)
    folder = str(body.get("folder") or "inbox")
    args = ["message", "+list", "--limit", str(min(max(count, 1), 50))]
    if folder and folder != "inbox":
        args += ["--dir", folder]
    cursor = str(body.get("cursor") or "").strip()
    if cursor:
        args += ["--cursor", cursor]
    ok, data, err = await _cli_json(args, _user_of(body))
    return web.json_response({"success": ok, "data": data, "message": err})


@register_route("POST", "/api/ext/agentlymail/read")
async def api_read(request: web.Request):
    body = await _json_body(request)
    mail_id = str(body.get("id") or "").strip()
    if not mail_id:
        return web.json_response({"success": False, "message": "缺少邮件ID"})
    ok, data, err = await _cli_json(["message", "+read", "--id", mail_id], _user_of(body))
    return web.json_response({"success": ok, "data": data, "message": err})


@register_route("POST", "/api/ext/agentlymail/send")
async def api_send(request: web.Request):
    body = await _json_body(request)

    to = _addrs_of(body, "to")
    subject = str(body.get("subject") or "").strip()
    content = str(body.get("body") or "").strip()
    if not to or not subject or not content:
        return web.json_response({"success": False, "message": "收件人、主题、正文不能为空"})
    ok, msg = await send_mail(to, subject, content, _addrs_of(body, "cc"), _addrs_of(body, "bcc"), _user_of(body))
    return web.json_response({"success": ok, "message": msg})


# ==================== 对外发信 API（免后台登录，开关 + 密钥校验） ====================

@register_route("POST", "/api/ext/agentlymail/api/send", auth=False)
async def api_external_send(request: web.Request):
    """外部发信接口：聊天发「发信API 开启」后可用，密钥放 body.token 或
    X-API-Token / Authorization: Bearer 请求头，成功返回 message_id。"""
    if not api_send_enabled():
        return web.json_response({"success": False, "code": "disabled",
                                  "message": "发信 API 未开启（管理员发送「发信API 开启」启用）"}, status=403)
    body = await _json_body(request)
    expected = api_send_token()
    provided = str(body.get("token") or request.headers.get("X-API-Token") or "").strip()
    if not provided:
        auth_header = str(request.headers.get("Authorization") or "")
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
    if not expected or not hmac.compare_digest(provided, expected):
        return web.json_response({"success": False, "code": "unauthorized", "message": "密钥错误或缺失"}, status=401)
    to = _addrs_of(body, "to")
    subject = str(body.get("subject") or "").strip()
    content = str(body.get("body") or "").strip()
    if not to or not subject or not content:
        return web.json_response({"success": False, "code": "bad_request",
                                  "message": "收件人(to)、主题(subject)、正文(body)不能为空"}, status=400)
    user = _user_of(body)
    if user and user not in _load_users()["users"]:
        return web.json_response({"success": False, "code": "bad_request",
                                  "message": f"账号槽位「{user}」不存在"}, status=400)
    ok, msg = await send_mail(to, subject, content, _addrs_of(body, "cc"), _addrs_of(body, "bcc"), user)
    m = re.search(r"ID: (\S+?)）", msg) if ok else None
    return web.json_response({
        "success": ok,
        "code": "ok" if ok else "send_failed",
        "message": msg,
        "message_id": m.group(1) if m else "",
    }, status=200 if ok else 500)


@register_route("POST", "/api/ext/agentlymail/reply")
async def api_reply(request: web.Request):
    body = await _json_body(request)
    mail_id = str(body.get("id") or "").strip()
    content = str(body.get("body") or "").strip()
    if not mail_id or not content:
        return web.json_response({"success": False, "message": "邮件ID 和正文不能为空"})
    ok, msg = await reply_mail(mail_id, content, bool(body.get("reply_all")), _user_of(body))
    return web.json_response({"success": ok, "message": msg})


@register_route("POST", "/api/ext/agentlymail/search")
async def api_search(request: web.Request):
    body = await _json_body(request)
    keyword = str(body.get("q") or "").strip()
    if not keyword:
        return web.json_response({"success": False, "message": "缺少关键词"})
    args = ["message", "+search", "--q", keyword, "--limit", str(min(max(int(body.get("count") or 10), 1), 50))]
    cursor = str(body.get("cursor") or "").strip()
    if cursor:
        args += ["--cursor", cursor]
    ok, data, err = await _cli_json(args, _user_of(body))
    return web.json_response({"success": ok, "data": data, "message": err})


# ==================== 管理员 / 配置 ====================

@register_route("GET", "/api/ext/agentlymail/admins")
async def api_get_admins(request: web.Request):
    return web.json_response({"success": True, "data": {"admins": _load_admins()}})


@register_route("POST", "/api/ext/agentlymail/admins")
async def api_save_admins(request: web.Request):
    body = await _json_body(request)
    raw = body.get("admins")
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list):
        return web.json_response({"success": False, "message": "参数格式错误"})
    admins = [str(x).strip() for x in raw if str(x or "").strip() and not str(x).strip().startswith("#")]
    if not admins:
        return web.json_response({"success": False, "message": "管理员列表不能为空（至少保留一个）"})
    if not _save_admins(admins):
        return web.json_response({"success": False, "message": "保存失败"})
    return web.json_response({"success": True, "message": f"已保存 {len(admins)} 个管理员", "data": {"admins": _load_admins()}})


@register_route("GET", "/api/ext/agentlymail/config")
async def api_get_config(request: web.Request):
    return web.json_response({"success": True, "data": load_config()})


@register_route("POST", "/api/ext/agentlymail/config")
async def api_save_config(request: web.Request):
    body = await _json_body(request)
    cfg = load_config()
    try:
        cfg["mail_list_limit"] = min(max(int(body.get("mail_list_limit") or 10), 1), 50)
    except Exception:
        return web.json_response({"success": False, "message": "参数格式错误"})
    save_config(cfg)
    return web.json_response({"success": True, "message": "已保存"})


# 简易文本接口（聊天式渲染，便于面板快速查看）
@register_route("POST", "/api/ext/agentlymail/quick")
async def api_quick(request: web.Request):
    body = await _json_body(request)
    op = str(body.get("op") or "").strip()
    user = _user_of(body)
    if op == "list":
        ok, res = await list_mails(int(body.get("count") or 10), str(body.get("folder") or "inbox"), user)
    elif op == "read":
        ok, res = await read_mail(str(body.get("id") or ""), user)
    elif op == "search":
        ok, res = await search_mail(str(body.get("q") or ""), int(body.get("count") or 10), user)
    else:
        ok, res = False, "未知操作"
    return web.json_response({"success": ok, "text": res})


# ==================== 页面注册 ====================

@on_load
def _register_panel():
    register_page(
        key=PAGE_KEY,
        label="Agently 邮箱",
        source="plugin",
        source_name="plugin-yx",
        html_file=str(BASE_DIR / "web" / "page.html"),
        icon="mail",
    )


@on_unload
def _unregister_panel():
    try:
        unregister_page(PAGE_KEY)
    except Exception:
        pass
