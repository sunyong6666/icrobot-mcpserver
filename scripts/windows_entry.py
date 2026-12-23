"""Windows 单文件 stdio 入口。"""

import os
import sys

from icrobot_mcp.server import main

# 模拟模式也验证真实后端和 WinRT 投影表可加载；仅导入，不扫描或连接。
if "--mock" in sys.argv:
    import bleak.backends.winrt.client
    import bleak.backends.winrt.scanner
    import serial.serialwin32
    import serial.tools.list_ports_windows

if __name__ == "__main__":
    # WorkBuddy 按 UTF-8 读取管道，避免使用 Windows 本地代码页输出中文日志。
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        main()
    finally:
        # MCP 对 stdout.buffer 的 UTF-8 包装销毁后，PyInstaller 仍会执行最后一次 flush。
        if sys.stdout.closed:
            sys.stdout = sys.__stdout__ = open(os.devnull, "w")
