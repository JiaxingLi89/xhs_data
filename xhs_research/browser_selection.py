"""Cross-platform browser selector preserving database state and profile isolation."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .config import Config
from .errors import SetupError
from .platform_env import BROWSER_NAMES, browser_path
from .runtime import process_lock


def switch_browser(path, channel):
    if channel not in ("chrome", "msedge", "chromium"):
        raise SetupError("请选择 Chrome、Edge 或 Chromium。")
    path = Path(path).resolve()
    config = Config.load(path)
    with process_lock(config.state_dir):
        current = Config.load(path)
        if current.state_dir != config.state_dir:
            raise SetupError("配置目录已改变，请重新运行切换命令。")
        if channel in ("chrome", "msedge") and not browser_path(channel):
            raise SetupError("未找到 %s，请先安装。原配置保持不变。" % BROWSER_NAMES[channel])
        if current.browser_channel == channel:
            print("当前已使用 %s，无需修改。" % BROWSER_NAMES[channel])
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        data["browser_channel"] = channel
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".browser-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        print("已切换为 %s。采集进度、配额和暂停状态保留；首次使用此浏览器可能需要重新登录。" % BROWSER_NAMES[channel])
        if channel == "chromium":
            print("若尚未安装 Playwright Chromium，请先运行：python -m playwright install chromium")
        print("请运行 python -m xhs_research doctor 检查环境。")


def browser_menu(path):
    config = Config.load(path)
    print("当前浏览器：" + BROWSER_NAMES[config.browser_channel])
    for channel in ("chrome", "msedge", "chromium"):
        detected = browser_path(channel)
        hint = str(detected) if detected else ("Playwright 自带渠道" if channel == "chromium" else "未安装或未在常见位置找到")
        print("%s：%s" % (BROWSER_NAMES[channel], hint))
    print("1：Google Chrome；2：Microsoft Edge；3：Playwright Chromium；0 或直接回车：取消")
    while True:
        try:
            answer = input("请选择：").strip()
        except EOFError:
            answer = ""
        if answer in ("", "0"):
            print("已取消，配置未修改。")
            return 0
        if answer in ("1", "2", "3"):
            mapping = {"1": "chrome", "2": "msedge", "3": "chromium"}
            switch_browser(path, mapping[answer])
            return 0
        print("请输入 1、2、3 或 0。")
