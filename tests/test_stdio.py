"""通过真实的 MCP 子进程验证两个入口，蓝牙操作仅使用模拟设备。"""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from icrobot_mcp.bluetooth import TARGET_SERVICE_UUID


@pytest.mark.parametrize("entrypoint", ["workbuddy", "inspector"])
async def test_stdio_round_trip(entrypoint):
    if entrypoint == "inspector":
        fastmcp = Path(sys.executable).with_name("fastmcp.exe" if sys.platform == "win32" else "fastmcp")
        server_file = Path(__file__).resolve().parents[1] / "server.py"
        params = StdioServerParameters(
            command=str(fastmcp), args=["run", f"{server_file}:mock_server", "--no-banner"])
    else:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "icrobot_mcp.server", "--mock"])

    async with asyncio.timeout(30):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert TARGET_SERVICE_UUID in init.instructions
                tools = await session.list_tools()
                by_name = {tool.name: tool for tool in tools.tools}
                assert set(by_name) == {
                    "scan_devices", "connect_device", "disconnect_device",
                    "get_device_status", "list_connections", "download_program"}
                # 验证客户端实际收到中文说明，防止不同入口丢失参数描述。
                for tool in tools.tools:
                    assert "设备" in tool.description
                    assert tool.outputSchema and tool.outputSchema.get("type") == "object"
                    for param in tool.inputSchema["properties"].values():
                        assert param["description"]
                assert TARGET_SERVICE_UUID in by_name["scan_devices"].description
                assert by_name["download_program"].inputSchema["required"] == ["program"]

                # 客户端已按 outputSchema 验证真实响应；再用反例排除只声明宽泛 dict 的情况。
                # 验证整份结果，兼容两种入口的内联定义和 $ref 引用。
                def assert_rejected(name, result, **changes):
                    schema = by_name[name].outputSchema
                    assert not Draft202012Validator(schema).is_valid({**result, **changes})

                async def call(name, args=None):
                    result = await session.call_tool(name, args or {})
                    assert not result.isError
                    data = json.loads(result.content[0].text)
                    assert data == result.structuredContent
                    assert data["mode"] == "mock"
                    return data

                scan = await call("scan_devices", {"timeout": 1})
                assert scan["count"] == len(scan["devices"]) == 2
                assert all(TARGET_SERVICE_UUID in item["service_uuids"] for item in scan["devices"])
                assert_rejected("scan_devices", scan, devices=[{**scan["devices"][0], "connected": "yes"}])
                device_id = scan["devices"][0]["device_id"]
                connected = await call("connect_device", {"device_id": device_id})
                assert connected["device"]["connected"]
                assert connected["device"]["download_mode_sent"]
                assert not connected["device"]["protocol_verified"]
                assert connected["device"]["disconnect_reason"] is None
                assert_rejected("connect_device", connected, device={**connected["device"], "state": "other"})
                listing = await call("list_connections")
                assert listing["connected_count"] == 1
                assert_rejected("list_connections", listing, devices=[{**listing["devices"][0], "state": "other"}])
                status = await call("get_device_status", {"device_id": device_id})
                assert set(status) == {"ok", "mode", "device"}
                assert status["ok"] and status["device"]["download_state"] == "idle"
                assert_rejected("get_device_status", status, device={**status["device"], "download_state": "other"})

                # 167 个汉字共 501 个 UTF-8 字节，恰好需要两个数据包。
                program = "教" * 167
                downloaded = await call("download_program", {"program": program})
                assert set(downloaded) == {"ok", "mode", "message", "device_id", "slot",
                                           "bytes_sent", "packets_sent", "device_status"}
                assert downloaded["ok"] and downloaded["device_status"] == 0
                assert_rejected("download_program", downloaded, device_status=99)
                assert downloaded["slot"] == 1
                assert downloaded["bytes_sent"] == len(program.encode("utf-8"))
                assert downloaded["packets_sent"] == 2

                disconnected = await call("disconnect_device", {"device_id": device_id})
                assert disconnected["ok"] and disconnected["device"]["disconnect_reason"] == "user_requested"
                assert_rejected("disconnect_device", disconnected,
                                device={**disconnected["device"], "disconnect_reason": "other"})
                assert (await call("list_connections"))["connected_count"] == 0
                offline = await call("download_program", {"program": program})
                assert set(offline) == {"ok", "mode", "error"}
                assert not offline["ok"] and offline["error"]["code"] == "NOT_CONNECTED"
                assert_rejected("download_program", offline, stage="connect")
                assert_rejected("download_program", offline, error={**offline["error"], "code": "OTHER"})
                failed = await call("connect_device", {"device_id": "unknown"})
                assert not failed["ok"]
                assert failed["error"]["code"] == "SCAN_REQUIRED"
                assert_rejected("connect_device", failed, stage="data")
                assert_rejected("connect_device", failed, mode="other")
