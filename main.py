#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Agently Mail 邮箱插件入口：聊天指令 / Web 管理面板 / 多账号槽位。"""

from . import env_setup  # noqa: F401
from . import 邮箱  # noqa: F401
from . import 通知  # noqa: F401
from . import web_panel  # noqa: F401

__plugin_meta__ = {
    "name": "Agently邮箱管理",
    "description": "Agent Mail 邮箱：授权/收发/搜索 + Web 管理面板 + 多账号槽位，仅限插件管理员使用",
    "version": "2.0.0",
    "author": "miaolik",
}
