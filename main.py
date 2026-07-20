# main.py 完整全量代码
import os
import sys
import re
import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Tuple, Optional

# ====================== Windows事件循环强制修复（解决NotImplementedError核心）======================
if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# ====================== 插件基础元配置（ElainaBot V2规范）======================
__plugin_meta__ = {
    "name": "Agently邮箱管理",
    "version": "1.1.0",
    "author": "Custom",
    "description": "基于Agent Mail CLI实现邮箱授权、收发邮件+Web管理面板，Windows使用本地exe，Linux全局CLI",
    "usage": "发送【邮箱帮助】查看指令列表，后台进入AgentlyMail Web面板管理",
    "keywords": ["邮箱", "邮件", "agently", "mail"],
    "priority": 10,
}

# ====================== 路径全局定义 ======================
PLUGIN_DIR = Path(__file__).parent
WIN_CLI_EXE = PLUGIN_DIR / "tencent-channel-cli.exe"
CLI_SHELL_PREFIX: Optional[str] = None

# ====================== 初始化CLI命令（跨平台自动判断）======================
def init_cli_shell() -> str:
    if sys.platform.startswith("win"):
        if not WIN_CLI_EXE.exists():
            raise FileNotFoundError(f"Windows缺失执行程序！请将 tencent-channel-cli.exe 放置于：{WIN_CLI_EXE}")
        # Windows带空格路径加引号包裹
        return f'"{str(WIN_CLI_EXE)}"'
    else:
        # Linux/Mac环境检测全局命令
        cli_path = shutil.which("agently-cli")
        if cli_path is None:
            raise RuntimeError(
                "当前为Linux/Unix系统，禁止使用Windows exe！\n"
                "请前往 https://agent.qq.com/doc/cli-setup.md 下载Linux版agently-cli部署到系统全局，"
                "终端执行 agently-cli -v 验证可用后重启机器人"
            )
        return "agently-cli"

# 加载CLI前缀
try:
    CLI_SHELL_PREFIX = init_cli_shell()
    print(f"[AgentlyMail插件初始化成功] CLI调用前缀：{CLI_SHELL_PREFIX}")
except Exception as e:
    print(f"[AgentlyMail插件初始化失败] {str(e)}")
    CLI_SHELL_PREFIX = None

# ====================== 通用CLI执行封装函数（全局统一调用，兼容所有系统）======================
async def exec_cli_cmd(args: list[str], timeout: int = 30) -> Tuple[str, str, int]:
    if not CLI_SHELL_PREFIX:
        raise RuntimeError("CLI工具初始化失败，无法执行命令，查看控制台报错")
    full_cmd = f"{CLI_SHELL_PREFIX} {' '.join(args)}"
    proc = await asyncio.create_subprocess_shell(
        full_cmd,
        stdout=asyncio.PIPE,
        stderr=asyncio.PIPE,
        cwd=str(PLUGIN_DIR),
        encoding="utf-8",
        errors="replace"
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"命令执行超时{timeout}秒：{full_cmd}")
    return stdout.strip(), stderr.strip(), proc.returncode

# ====================== 业务功能函数 ======================
## 1. 获取授权登录链接/二维码
async def get_auth_url() -> str:
    stdout, stderr, code = await exec_cli_cmd(["auth", "login"])
    if code != 0:
        raise RuntimeError(f"授权启动失败：{stderr or stdout}")
    # 正则提取HTTP授权链接
    url_reg = re.compile(r"https?://[a-zA-Z0-9_\-./?&=]+")
    match_res = url_reg.search(stdout)
    if not match_res:
        raise RuntimeError(f"未识别到授权链接，CLI完整输出：\n{stdout}")
    return match_res.group(0)

## 2. 获取当前绑定邮箱账号信息
async def get_my_mail_info() -> dict:
    stdout, stderr, code = await exec_cli_cmd(["me"])
    if code != 0:
        raise RuntimeError(f"获取邮箱信息失败：{stderr}")
    # 简易解析输出，可根据CLI实际返回JSON优化
    mail_reg = re.compile(r"([a-zA-Z0-9_\-.]+@[a-zA-Z0-9_\-.]+)")
    mail_match = mail_reg.search(stdout)
    return {
        "raw_output": stdout,
        "email": mail_match.group(1) if mail_match else None,
        "is_login": bool(mail_match)
    }

## 3. 获取邮件列表
async def list_mails(count: int = 10) -> str:
    stdout, stderr, code = await exec_cli_cmd(["list", "-n", str(count)])
    if code != 0:
        raise RuntimeError(f"拉取邮件列表失败：{stderr}")
    return stdout

## 4. 读取单封邮件详情
async def read_mail(mail_id: str) -> str:
    stdout, stderr, code = await exec_cli_cmd(["read", mail_id])
    if code != 0:
        raise RuntimeError(f"读取邮件{mail_id}失败：{stderr}")
    return stdout

## 5. 发送邮件
async def send_mail(to: str, subject: str, content: str) -> str:
    stdout, stderr, code = await exec_cli_cmd([
        "send",
        "--to", to,
        "--subject", subject,
        "--body", content
    ])
    if code != 0:
        raise RuntimeError(f"发送邮件失败：{stderr}")
    return stdout

## 6. 搜索邮件
async def search_mail(keyword: str) -> str:
    stdout, stderr, code = await exec_cli_cmd(["search", keyword])
    if code != 0:
        raise RuntimeError(f"搜索邮件失败：{stderr}")
    return stdout

# ====================== ElainaBot V2 指令处理器注册 ======================
from bot.core.handler import handler
from bot.core.context import Context

@handler(command="邮箱帮助", owner_only=True)
async def cmd_help(ctx: Context):
    help_text = """【Agently邮箱管理 全部指令】
1. 邮箱授权 —— 获取扫码/网页授权链接登录邮箱
2. 邮箱状态 —— 查看已登录邮箱账号
3. 邮件列表 [数量] —— 查看收件箱邮件，默认10条
4. 读邮件 <邮件ID> —— 查看指定ID邮件详情
5. 发邮件 收件人|主题|正文 —— 示例：发邮件 test@xxx.com|测试邮件|你好
6. 搜邮件 关键词 —— 全局搜索邮件
⚠️ 仅机器人主人可使用所有指令，同时支持后台Web面板可视化操作"""
    await ctx.send(help_text)

@handler(command="邮箱授权", owner_only=True)
async def cmd_auth(ctx: Context):
    try:
        auth_link = await get_auth_url()
        await ctx.send(f"✅ 请打开以下链接完成QQ邮箱授权登录：\n{auth_link}\n授权完成后发送【邮箱状态】查看是否绑定成功")
    except Exception as e:
        await ctx.send(f"❌ 授权失败：{str(e)}")

@handler(command="邮箱状态", owner_only=True)
async def cmd_status(ctx: Context):
    try:
        info = await get_my_mail_info()
        if info["email"]:
            await ctx.send(f"✅ 已登录邮箱：{info['email']}\n完整信息：\n{info['raw_output']}")
        else:
            await ctx.send("⚠️ 暂未登录邮箱，请先执行【邮箱授权】")
    except Exception as e:
        await ctx.send(f"❌ 获取状态失败：{str(e)}")

@handler(command="邮件列表", owner_only=True)
async def cmd_list(ctx: Context):
    raw_args = ctx.raw_message.strip().replace("邮件列表", "").strip()
    num = int(raw_args) if raw_args.isdigit() else 10
    try:
        res = await list_mails(num)
        await ctx.send(f"📩 最新{num}封邮件列表：\n{res}")
    except Exception as e:
        await ctx.send(f"❌ 获取列表失败：{str(e)}")

@handler(command="读邮件", owner_only=True)
async def cmd_read(ctx: Context):
    mail_id = ctx.raw_message.strip().replace("读邮件", "").strip()
    if not mail_id:
        await ctx.send("⚠️ 用法：读邮件 邮件ID")
        return
    try:
        res = await read_mail(mail_id)
        await ctx.send(f"📄 邮件{mail_id}详情：\n{res}")
    except Exception as e:
        await ctx.send(f"❌ 读取失败：{str(e)}")

@handler(command="发邮件", owner_only=True)
async def cmd_send(ctx: Context):
    content_raw = ctx.raw_message.strip().replace("发邮件", "").strip()
    sp = content_raw.split("|")
    if len(sp) != 3:
        await ctx.send("⚠️ 正确格式：发邮件 收件人邮箱|邮件主题|邮件正文")
        return
    to_addr, subj, body = sp
    try:
        res = await send_mail(to_addr, subj, body)
        await ctx.send(f"✅ 邮件发送成功：\n{res}")
    except Exception as e:
        await ctx.send(f"❌ 发送失败：{str(e)}")

@handler(command="搜邮件", owner_only=True)
async def cmd_search(ctx: Context):
    key = ctx.raw_message.strip().replace("搜邮件", "").strip()
    if not key:
        await ctx.send("⚠️ 用法：搜邮件 关键词")
        return
    try:
        res = await search_mail(key)
        await ctx.send(f"🔍 关键词【{key}】搜索结果：\n{res}")
    except Exception as e:
        await ctx.send(f"❌ 搜索失败：{str(e)}")

# ====================== ElainaBot V2 Web面板注册 ======================
from bot.core.web import register_page, register_api

# Web页面HTML（内嵌极简管理面板）
WEB_HTML = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>AgentlyMail 邮箱管理面板</title>
    <style>
        .box{margin:20px;padding:20px;border:1px #ccc solid;border-radius:8px;}
        button{padding:6px 12px;margin:5px;cursor:pointer}
        textarea,input{width:90%;padding:8px;margin:5px}
    </style>
</head>
<body>
    <h2>Agently Mail 邮件管理后台</h2>
    <div class="box">
        <h3>1. 授权登录</h3>
        <button onclick="getAuth()">获取授权链接</button>
        <div id="authRes"></div>
    </div>
    <div class="box">
        <h3>2. 查看登录状态</h3>
        <button onclick="getStatus()">刷新邮箱账号</button>
        <div id="statusRes"></div>
    </div>
    <div class="box">
        <h3>3. 发送邮件</h3>
        <input id="to" placeholder="收件人邮箱">
        <input id="subject" placeholder="邮件主题">
        <textarea id="body" rows="4" placeholder="邮件正文"></textarea>
        <button onclick="submitSend()">提交发送</button>
        <div id="sendRes"></div>
    </div>
    <div class="box">
        <h3>4. 邮件列表（数量）</h3>
        <input id="mailCount" value="10">
        <button onclick="getMails()">拉取列表</button>
        <pre id="mailListRes"></pre>
    </div>
<script>
async function reqApi(path,data={}){
    const r = await fetch(path,{method:"POST",body:JSON.stringify(data),headers:{"Content-Type":"application/json"}})
    return await r.text();
}
async function getAuth(){document.getElementById("authRes").innerText=await reqApi("/plugin/agentlymail/api/auth")}
async function getStatus(){document.getElementById("statusRes").innerText=await reqApi("/plugin/agentlymail/api/status")}
async function submitSend(){
    const d={
        to:document.getElementById("to").value,
        subject:document.getElementById("subject").value,
        body:document.getElementById("body").value
    }
    document.getElementById("sendRes").innerText=await reqApi("/plugin/agentlymail/api/send",d);
}
async function getMails(){
    const cnt=document.getElementById("mailCount").value;
    document.getElementById("mailListRes").innerText=await reqApi("/plugin/agentlymail/api/list",{count:cnt});
}
</script>
</body>
</html>
"""

# 注册Web页面路由
@register_page(path="/plugin/agentlymail", title="AgentlyMail邮箱管理", icon="email")
async def mail_web_page():
    return WEB_HTML

# 注册后端API接口
@register_api(path="/plugin/agentlymail/api/auth", method="POST")
async def api_get_auth():
    try:
        link = await get_auth_url()
        return f"授权链接：{link}\n复制到浏览器打开完成登录"
    except Exception as e:
        return f"错误：{str(e)}"

@register_api(path="/plugin/agentlymail/api/status", method="POST")
async def api_get_status():
    try:
        info = await get_my_mail_info()
        if info["email"]:
            return f"已登录：{info['email']}\n详情：{info['raw_output']}"
        return "未登录，请先获取授权链接登录"
    except Exception as e:
        return f"错误：{str(e)}"

@register_api(path="/plugin/agentlymail/api/send", method="POST")
async def api_send_mail(req_data: dict):
    try:
        res = await send_mail(req_data["to"], req_data["subject"], req_data["body"])
        return f"发送成功：{res}"
    except Exception as e:
        return f"发送失败：{str(e)}"

@register_api(path="/plugin/agentlymail/api/list", method="POST")
async def api_list_mail(req_data: dict):
    try:
        num = int(req_data.get("count",10))
        res = await list_mails(num)
        return res
    except Exception as e:
        return f"拉取失败：{str(e)}"

# ====================== 插件生命周期钩子 ======================
from bot.core.lifecycle import on_load, on_unload

@on_load
async def plugin_load():
    if not CLI_SHELL_PREFIX:
        print("[AgentlyMail] 插件加载失败，CLI未初始化")
        return False
    print("[AgentlyMail] 插件成功载入ElainaBot V2")
    return True

@on_unload
async def plugin_unload():
    print("[AgentlyMail] 插件已卸载")
    return True
