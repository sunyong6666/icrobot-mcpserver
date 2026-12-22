"""FastMCP Inspector 调试入口。WorkBuddy 通过包内的 stdio 入口启动。"""

from fastmcp import FastMCP

from icrobot_mcp.bluetooth import BleakBackend, MockBackend
from icrobot_mcp.manager import ConnectionManager
from icrobot_mcp.server import create_server

# 默认使用真实串口和蓝牙；指定 server.py:mock_server 时两个通道都模拟。
mcp = create_server(ConnectionManager(BleakBackend()), server_class=FastMCP)
mock_server = create_server(ConnectionManager(MockBackend()), server_class=FastMCP)
