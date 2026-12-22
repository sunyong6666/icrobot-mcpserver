"""通过真实的 MCP 子进程验证两个入口，蓝牙和串口均使用模拟设备。"""

import asyncio
import json
import sys
from datetime import datetime, timedelta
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
        config_file = Path(__file__).resolve().parents[1] / "workbuddy.mcp.json"
        config = json.loads(config_file.read_text(encoding="utf-8"))
        assert set(config["mcpServers"]) == {"icrobot-connect"}
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "icrobot_mcp.server", "--mock"])

    async with asyncio.timeout(30):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.serverInfo.name == "icrobot-connect"
                assert TARGET_SERVICE_UUID in init.instructions
                tools = await session.list_tools()
                by_name = {tool.name: tool for tool in tools.tools}
                assert set(by_name) == {
                    "scan_devices", "connect_device", "disconnect_device",
                    "list_serial_ports", "connect_serial", "connect_auto",
                    "get_device_status", "list_connections", "download_program", "recover_download"}
                # 验证客户端实际收到中文说明，防止不同入口丢失参数描述。
                for tool in tools.tools:
                    assert "设备" in tool.description
                    assert tool.outputSchema and tool.outputSchema.get("type") == "object"
                    for param in tool.inputSchema["properties"].values():
                        assert param["description"]
                assert TARGET_SERVICE_UUID in by_name["scan_devices"].description
                assert by_name["connect_serial"].inputSchema["required"] == ["port"]
                assert by_name["download_program"].inputSchema["required"] == ["program"]
                assert by_name["download_program"].inputSchema["properties"]["slot"]["default"] == 1
                assert "expected_device_id" in by_name["download_program"].inputSchema["properties"]
                recovery_schema = by_name["recover_download"].inputSchema
                assert recovery_schema["required"] == ["device_id"]
                assert recovery_schema["properties"]["allow_reconnect"]["default"] is False
                confirmation = recovery_schema["properties"]["program_stopped_confirmed"]
                assert confirmation["type"] == "boolean" and confirmation["default"] is False
                assert "蓝牙" in confirmation["description"]

                # 客户端已按 outputSchema 验证真实响应；再用反例排除只声明宽泛 dict 的情况。
                # 验证整份结果，兼容两种入口的内联定义和 $ref 引用。
                def assert_rejected(name, result, **changes):
                    schema = by_name[name].outputSchema
                    assert not Draft202012Validator(schema).is_valid({**result, **changes})

                instance_id = None

                async def call(name, args=None):
                    nonlocal instance_id
                    result = await session.call_tool(name, args or {})
                    assert not result.isError
                    data = json.loads(result.content[0].text)
                    assert data == result.structuredContent
                    assert data["mode"] == "mock"
                    if instance_id is None:
                        instance_id = data["instance_id"]
                        assert isinstance(instance_id, str) and instance_id
                    assert data["instance_id"] == instance_id
                    return data

                scan = await call("scan_devices", {"timeout": 1})
                assert scan["count"] == len(scan["devices"]) == 2
                assert all(TARGET_SERVICE_UUID in item["service_uuids"] for item in scan["devices"])
                assert_rejected("scan_devices", scan, devices=[{**scan["devices"][0], "connected": "yes"}])
                device_id = scan["devices"][0]["device_id"]
                connected = await call("connect_device", {"device_id": device_id})
                assert connected["device"]["connected"]
                assert connected["device"]["transport"] == "ble" and connected["device"]["download_ready"]
                assert connected["device"]["serial_retry_ready"] is False
                assert "serial_reopen_ready" not in connected["device"]
                assert connected["device"]["download_mode_sent"]
                assert not connected["device"]["protocol_verified"]
                assert connected["device"]["disconnect_reason"] is None
                assert not connected["device"]["recovery_required"]
                assert connected["device"]["last_download_error"] is None
                assert connected["device"]["last_download_stage"] is None
                assert datetime.fromisoformat(connected["device"]["state_changed_at"]).utcoffset() == timedelta(0)
                assert_rejected("connect_device", connected, device={**connected["device"], "state": "other"})
                listing = await call("list_connections")
                assert listing["connected_count"] == 1
                assert listing["active_transport"] == "ble" and listing["active_device_id"] == device_id
                # 即使有可用串口，自动连接也不能替换已经选定的蓝牙设备。
                reused = await call("connect_auto")
                assert reused["ok"] and reused["already_connected"] and reused["device"]["device_id"] == device_id
                assert_rejected("list_connections", listing, devices=[{**listing["devices"][0], "state": "other"}])
                status = await call("get_device_status", {"device_id": device_id})
                assert set(status) == {"ok", "mode", "device", "instance_id"}
                assert status["ok"] and status["device"]["download_state"] == "idle"
                assert_rejected("get_device_status", status, device={**status["device"], "download_state": "other"})
                assert_rejected("get_device_status", status, device={**status["device"], "last_download_error": "OTHER"})
                assert_rejected("get_device_status", status, device={**status["device"], "last_download_stage": "other"})
                status_validator = Draft202012Validator(by_name["get_device_status"].outputSchema)
                for fields in ({"state": "verifying"}, {"download_state": "recovering"}):
                    status_validator.validate({**status, "device": {**status["device"], **fields, "download_ready": False}})

                # 恢复工具既不能切换目标，也不应重置已就绪的连接。
                other = scan["devices"][1]["device_id"]
                assert not (await call("recover_download", {"device_id": other, "allow_reconnect": True}))["ok"]
                ready = await call("recover_download", {"device_id": device_id})
                assert ready["ok"] and ready["device"] == status["device"]
                invalid = await session.call_tool("recover_download", {
                    "device_id": device_id, "program_stopped_confirmed": "true"})
                assert invalid.isError

                # 167 个汉字共 501 个 UTF-8 字节，恰好需要两个数据包。
                program = "教" * 167
                downloaded = await call("download_program", {"program": program})
                assert set(downloaded) == {"ok", "mode", "message", "device_id", "slot", "instance_id", "device",
                                           "bytes_sent", "packets_sent", "device_status", "transport"}
                assert downloaded["transport"] == "ble"
                assert downloaded["ok"] and downloaded["device_status"] == 0
                assert downloaded["device"]["download_state"] == "succeeded"
                assert downloaded["device"]["last_download_error"] is None
                assert downloaded["device"]["last_download_stage"] is None
                assert downloaded["device"] == (await call("get_device_status", {"device_id": device_id}))["device"]
                assert_rejected("download_program", downloaded, device_status=99)
                assert downloaded["slot"] == 1
                assert downloaded["bytes_sent"] == len(program.encode("utf-8"))
                assert downloaded["packets_sent"] == 2

                # 同一设备连续下载不同程序，未指定坑位时仍然写入 1 号。
                next_ble = await call("download_program", {
                    "program": "icrobot.display.clear()", "expected_device_id": device_id})
                assert next_ble["ok"] and next_ble["slot"] == 1

                disconnected = await call("disconnect_device", {"device_id": device_id})
                assert disconnected["ok"] and disconnected["device"]["disconnect_reason"] == "user_requested"
                assert_rejected("disconnect_device", disconnected,
                                device={**disconnected["device"], "disconnect_reason": "other"})
                assert not (await call("recover_download", {"device_id": device_id, "allow_reconnect": True}))["ok"]
                assert (await call("list_connections"))["connected_count"] == 0
                offline = await call("download_program", {"program": program})
                assert set(offline) == {"ok", "mode", "error", "instance_id"}
                assert not offline["ok"] and offline["error"]["code"] == "NOT_CONNECTED"
                assert_rejected("download_program", offline, stage="connect")
                assert_rejected("download_program", offline, error={**offline["error"], "code": "OTHER"})
                failed = await call("connect_device", {"device_id": "unknown"})
                assert not failed["ok"]
                assert failed["error"]["code"] == "SCAN_REQUIRED"
                assert_rejected("connect_device", failed, stage="data")
                assert_rejected("connect_device", failed, mode="other")

                # 有两台模拟 BLE 和一个串口。无活动连接时，串口应优先于蓝牙。
                auto = await call("connect_auto")
                assert auto["ok"] and auto["device"]["transport"] == "serial"
                assert auto["device"]["device_id"] == "serial:COM5" and auto["device"]["download_ready"]
                assert (await call("disconnect_device", {"device_id": "serial:COM5"}))["ok"]
                ports = await call("list_serial_ports")
                assert ports["ok"] and ports["count"] == len(ports["devices"]) == 1
                port = ports["devices"][0]
                assert port["vid"] == "1A86" and port["port"] == "COM5" and port["transport"] == "serial"
                serial_id = port["device_id"]
                assert serial_id == "serial:COM5"
                serial = await call("connect_serial", {"port": port["port"]})
                assert serial["ok"] and serial["device"]["device_id"] == serial_id
                assert serial["device"]["download_mode_sent"] and serial["device"]["download_ready"]
                assert serial["device"]["serial_retry_ready"] is False
                assert serial["device"]["serial_reopen_ready"] is False
                assert_rejected("connect_serial", serial, device={**serial["device"], "transport": "other"})
                wrong = await call("recover_download", {"device_id": device_id, "allow_reconnect": True})
                assert not wrong["ok"] and wrong["error"]["code"] == "TARGET_MISMATCH"
                ready = await call("recover_download", {"device_id": serial_id, "allow_reconnect": True})
                assert ready["ok"] and ready["already_connected"] and ready["device"] == serial["device"]
                listing = await call("list_connections")
                assert listing["connected_count"] == 1 and listing["active_transport"] == "serial"
                assert listing["active_device_id"] == serial_id
                assert_rejected("list_connections", listing, active_transport="other")

                # 切换后，使用旧目标的下载必须拒绝，且不改变新设备的下载状态。
                mismatch = await call("download_program", {"program": program, "expected_device_id": device_id})
                assert not mismatch["ok"]
                status = await call("get_device_status", {"device_id": serial_id})
                assert status["device"]["download_state"] == "idle"
                uploaded = await call("download_program", {
                    "program": program, "slot": 5, "expected_device_id": serial_id})
                assert uploaded["ok"] and uploaded["device_status"] == 0 and uploaded["slot"] == 5
                assert uploaded["device_id"] == serial_id and uploaded["transport"] == "serial"
                assert uploaded["packets_sent"] == 1 and uploaded["bytes_sent"] == len(program.encode("utf-8"))
                status = await call("get_device_status", {"device_id": serial_id})
                assert status["device"]["download_state"] == "succeeded" and status["device"]["protocol_verified"]
                assert not status["device"]["serial_retry_ready"]
                assert uploaded["device"] == status["device"]
                # 上一个任务明确写入 5 号，新任务省略坑位时不继承。
                second = await call("download_program", {
                    "program": "icrobot.display.clear()", "expected_device_id": serial_id})
                assert second["ok"] and second["device_status"] == 0 and second["slot"] == 1
                assert second["device_id"] == serial_id and second["transport"] == "serial"
                assert not second["device"]["serial_reopen_ready"]
                assert not second["device"]["serial_retry_ready"]
                closed = await call("disconnect_device", {"device_id": serial_id})
                assert closed["ok"] and not closed["device"]["download_ready"]
                listing = await call("list_connections")
                assert listing["connected_count"] == 0
                assert listing["active_transport"] is None and listing["active_device_id"] is None
