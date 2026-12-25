"""模拟 COM25 不确认文件模式、持续上报 37 个整数的固件。"""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from icrobot_mcp.bluetooth import MockBackend
from icrobot_mcp.manager import ConnectionManager
from icrobot_mcp.serial_transport import TARGET_VID, MockSerialBackend, MockSerialClient, SerialPort


REPORT = json.dumps([1, 1, 1, 42, 4] + [0] * 25 + [228, 100] + [0] * 5).encode() + b"\r\n"
MODE = {"command": "select_mode", "params": {"mode": "file"}}
SCRIPT = "icrobot.display.clear()"
UPLOAD = {"command": "upload_script", "params": {"name": "1.py", "script": SCRIPT}}


class ReportingPort(MockSerialClient):
    def __init__(self, callback):
        super().__init__(callback)
        self.commands = []
        self.mode_reply = b""
        self.upload_reply = b"[0]\r\n"
        self.continuous = True

    async def write(self, data):
        await super().write(data)
        command = json.loads(data)
        self.commands.append(command)
        # 只有实际写入脚本后才可能产生上传回执。
        self._reply = self.mode_reply if command == MODE else self.upload_reply

    async def read(self):
        await asyncio.sleep(0.05)
        return await super().read() or (REPORT if self.continuous else b"")


@pytest.fixture
async def com25():
    ble, serial = MockBackend(), MockSerialBackend()
    ble.discover = AsyncMock(return_value=[])
    serial.discover = AsyncMock(return_value=[SerialPort("COM25", "USB-SERIAL CH340 (COM25)", TARGET_VID, 0x7523)])
    port = ReportingPort(Mock())
    serial.client = Mock(return_value=port)
    manager = ConnectionManager(ble, serial)
    try:
        yield manager, port
    finally:
        await manager.close()
        ble.discover.assert_not_awaited()


@pytest.mark.parametrize("ack", [True, False])
async def test_sustained_reports_allow_one_upload_but_only_its_ack_confirms_success(com25, ack):
    manager, port = com25
    if not ack:
        port.upload_reply = b""
    connected = await asyncio.wait_for(manager.connect_auto(), timeout=3)
    assert connected["ok"] and connected["device"]["download_ready"]
    assert not connected["device"]["protocol_verified"]
    assert port.commands == [MODE]

    result = await manager.download_program(SCRIPT, expected_device_id="serial:COM25", timeout=1)
    assert port.commands == [MODE, UPLOAD]
    assert result["device"]["connected"] and result["device"]["protocol_verified"] is ack
    if ack:
        assert result["ok"] and result["device_status"] == 0
        assert result["bytes_sent"] == len(SCRIPT.encode()) and result["packets_sent"] == 1
    else:
        assert not result["ok"] and result["error"]["code"] == "DOWNLOAD_TIMEOUT"
        assert result["stage"] == "upload" and result["device_status"] is None
        assert result["bytes_sent"] == result["packets_sent"] == 0
        fields = dict(item.split("=") for item in result["serial_reply_diagnostic"].split(", "))
        assert fields["write_complete"] == "true" and fields["pending_bytes"] == "0"
        assert int(fields["reports"]) > 0
        assert int(fields["rx_bytes"]) == int(fields["reports"]) * len(REPORT)


@pytest.mark.parametrize("next_line", [b"", REPORT, b"[0]\r\n"])
async def test_power_wait_hint_only_for_persistent_boot_messages(com25, next_line):
    manager, port = com25
    port.mode_reply = "等待1上电... 0\r\n".encode() * 3 + next_line
    port.continuous = False
    await manager.list_serial_ports()
    result = await manager.connect_serial("COM25", timeout=1)
    assert port.commands == [MODE]
    if next_line == b"[0]\r\n":
        assert result["ok"]
    else:
        assert result["error"]["code"] == "CONNECT_TIMEOUT" and result["cleanup_complete"]
        assert ("等待1上电" in result["error"]["message"]) == (not next_line)


@pytest.mark.parametrize("reply,code", [
    (REPORT, "CONNECT_TIMEOUT"),
    (REPORT + b"[1]\r\n", "DOWNLOAD_MODE_FAILED"),
])
async def test_single_report_or_explicit_rejection_blocks_upload(com25, reply, code):
    manager, port = com25
    port.mode_reply = reply
    port.continuous = False
    await manager.list_serial_ports()
    result = await manager.connect_serial("COM25", timeout=1)
    assert not result["ok"] and result["error"]["code"] == code
    assert result["stage"] == "download_mode" and result["cleanup_complete"]
    assert not result["device"]["download_ready"] and not port.is_connected
    assert port.commands == [MODE]
