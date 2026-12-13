"""Cross-platform (macOS / Windows / Linux) environment and browser diagnostics."""
from __future__ import annotations

import os
import shutil
import struct
import sys
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


BROWSER_NAMES = {"chrome": "Google Chrome", "msedge": "Microsoft Edge", "chromium": "Chromium"}


def browser_path(channel, *, platform=None, env=None, which=shutil.which):
    plat = platform or sys.platform
    environ = env if env is not None else os.environ
    if plat == "darwin":
        app = {"chrome": "Google Chrome.app", "msedge": "Microsoft Edge.app"}.get(channel)
        if not app:
            return None
        for base in (Path("/Applications"), Path.home() / "Applications"):
            candidate = base / app
            if candidate.exists():
                return candidate
        return None
    if plat == "win32":
        relative = {
            "chrome": Path("Google") / "Chrome" / "Application" / "chrome.exe",
            "msedge": Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
        }.get(channel)
        if relative is None:
            return None
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = environ.get(key)
            if base:
                candidate = Path(base) / relative
                if candidate.is_file():
                    return candidate
        return None
    if plat.startswith("linux"):
        names = {
            "chrome": ("google-chrome", "google-chrome-stable"),
            "msedge": ("microsoft-edge", "microsoft-edge-stable"),
            "chromium": ("chromium", "chromium-browser"),
        }.get(channel, ())
        for name in names:
            found = which(name)
            if found:
                return Path(found)
        return None
    return None


def venv_python(root, *, platform=None):
    plat = platform or sys.platform
    root = Path(root)
    if plat == "win32":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def environment_issues(channel="chrome", timezone_name="Asia/Shanghai", *, platform=None, env=None, which=shutil.which):
    plat = platform or sys.platform
    environ = env if env is not None else os.environ
    issues = []
    if plat == "win32" and struct.calcsize("P") != 8:
        issues.append("Windows 请使用 64 位 Python（建议 Python 3.12）安装项目环境。")
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        issues.append("缺少时区数据（%s），请运行 python scripts/setup_live.py 安装 tzdata。" % timezone_name)
    if channel in ("chrome", "msedge") and not browser_path(channel, platform=plat, env=environ, which=which):
        issues.append("未在常见位置找到 %s，请安装或运行 python -m xhs_research browser 切换浏览器。" % BROWSER_NAMES[channel])
    if plat.startswith("linux") and not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        issues.append("未检测到图形桌面会话（DISPLAY/WAYLAND_DISPLAY 为空）；实采需在图形桌面中扫码登录。")
    return issues
