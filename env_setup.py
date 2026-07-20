#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""环境自检：自动补全 agently-cli。

查找顺序：插件目录内置二进制（如 agently-cli-linux-x64 / agently-cli.exe）→
插件目录本地 npm 安装（.cli）→ PATH。缺失时优先 npm 安装到插件目录（无需
root，npm 包会按当前平台自动下载对应二进制，Windows/Linux/macOS 通用），
失败再尝试 npm install -g；没有 Node.js/npm 时直接从 npm registry 下载
当前平台的二进制包解压（无需安装 Node.js）。
"""

import asyncio
import io
import json
import os
import platform
import shutil
import sys
import tarfile
import urllib.request

from core.plugin.decorators import on_load

from .邮箱 import BASE_DIR, CLI_NAME, NPM_PACKAGE, _cli_env, _resolve_cli

LOCAL_PREFIX = BASE_DIR / ".cli"
NPM_INSTALL_TIMEOUT = 600
REGISTRY = "https://registry.npmjs.org"
DOWNLOAD_TIMEOUT = 300


async def _run_npm(npm: str, args: list) -> tuple:
    proc = await asyncio.create_subprocess_exec(
        npm, *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_cli_env(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=NPM_INSTALL_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return None, b""
    return proc.returncode, out or b""


def _platform_package() -> str:
    """当前平台对应的 agently-cli 二进制 npm 包名，不支持时返回空串。"""
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else ("x64" if machine in ("amd64", "x86_64", "x64") else "")
    if not arch:
        return ""
    if sys.platform.startswith("win"):
        osname = "win32"
    elif sys.platform == "darwin":
        osname = "darwin"
    elif sys.platform.startswith("linux"):
        osname = "linux"
    else:
        return ""
    return f"{NPM_PACKAGE}-{osname}-{arch}"


def _download_cli_binary() -> bool:
    """无 npm 环境回退：从 npm registry 直接下载平台二进制包 tgz 解压到
    .cli/node_modules 下（_resolve_cli 会命中），无需安装 Node.js。"""
    pkg = _platform_package()
    if not pkg:
        print(f"[AgentlyMail] 当前平台（{sys.platform}/{platform.machine()}）没有预编译二进制，请手动安装 {CLI_NAME}")
        return False
    try:
        with urllib.request.urlopen(f"{REGISTRY}/{pkg.replace('/', '%2F')}/latest", timeout=60) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        tarball = str(meta["dist"]["tarball"])
        version = str(meta.get("version") or "")
        print(f"[AgentlyMail] 正在下载 {pkg}@{version} ...")
        with urllib.request.urlopen(tarball, timeout=DOWNLOAD_TIMEOUT) as resp:
            data = resp.read()
        target_dir = LOCAL_PREFIX / "node_modules" / pkg  # 如 @tencent-qqmail/agently-cli-win32-x64
        target_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                name = member.name
                if not name.startswith("package/") or ".." in name or not (member.isfile() or member.isdir()):
                    continue
                rel = name[len("package/"):]
                if not rel:
                    continue
                out_path = target_dir / rel
                if member.isdir():
                    out_path.mkdir(parents=True, exist_ok=True)
                    continue
                out_path.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if src is None:
                    continue
                out_path.write_bytes(src.read())
                if not sys.platform.startswith("win") and "bin/" in rel:
                    os.chmod(out_path, 0o755)
        cli = _resolve_cli()
        if cli:
            print(f"[AgentlyMail] {CLI_NAME} 下载安装成功: {cli}")
            return True
        print(f"[AgentlyMail] 下载解压完成但未找到可执行文件，请检查 {target_dir}")
        return False
    except Exception as e:
        print(f"[AgentlyMail] 从 npm registry 下载 {pkg} 失败: {e}")
        return False


async def _npm_install_cli() -> None:
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        print(f"[AgentlyMail] 未找到 npm，改为直接从 npm registry 下载 {CLI_NAME} 平台二进制 ...")
        ok = await asyncio.to_thread(_download_cli_binary)
        if not ok:
            print(
                f"[AgentlyMail] 自动补全失败；可安装 Node.js/npm 后重启插件，"
                f"或手动将 {CLI_NAME} 二进制放入插件目录 {BASE_DIR}"
            )
        return
    print(f"[AgentlyMail] 检测到 {CLI_NAME} 缺失，正在安装到插件目录 {LOCAL_PREFIX} ...")
    attempts = [
        ["install", "--prefix", str(LOCAL_PREFIX), NPM_PACKAGE],
        ["install", "-g", NPM_PACKAGE],
    ]
    for args in attempts:
        try:
            code, out = await _run_npm(npm, args)
        except Exception as e:
            print(f"[AgentlyMail] 执行 npm {' '.join(args)} 出错: {e}")
            continue
        if code is None:
            print(f"[AgentlyMail] npm {' '.join(args)} 超时（{NPM_INSTALL_TIMEOUT}s）")
            continue
        if code == 0 and _resolve_cli():
            print(f"[AgentlyMail] {CLI_NAME} 安装成功: {_resolve_cli()}")
            return
        tail = out.decode("utf-8", "ignore").strip().splitlines()[-5:]
        print(f"[AgentlyMail] npm {' '.join(args)} 失败 (exit={code}): " + " | ".join(tail))
    print("[AgentlyMail] npm 安装失败，改为直接从 npm registry 下载平台二进制 ...")
    if not await asyncio.to_thread(_download_cli_binary):
        print(
            f"[AgentlyMail] {CLI_NAME} 自动安装失败；可手动执行 npm install -g {NPM_PACKAGE}，"
            f"或将 {CLI_NAME} 二进制放入插件目录 {BASE_DIR}"
        )


@on_load
async def ensure_cli_env():
    """插件加载时检测环境：缺少 CLI 时后台自动补全（全平台）。"""
    if _resolve_cli():
        return
    asyncio.create_task(_npm_install_cli())
