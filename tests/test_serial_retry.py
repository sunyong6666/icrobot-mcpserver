"""模拟 COM3 在运行程序时返回异常行，随后用户再次发起下载。"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from icrobot_mcp.bluetooth import MockBackend
from icrobot_mcp.manager import ConnectionManager
from icrobot_mcp.serial_transport import TARGET_VID, MockSerialBackend, MockSerialClient, SerialPort


TARGET = "serial:COM3"
MODE = {"command": "select_mode", "params": {"mode": "file"}}
FIRST = {"command": "upload_script", "params": {"name": "1.py", "script": "print('first')"}}


class RecordingPort(MockSerialClient):
    def __init__(self, callback):
        super().__init__(callback)
        self.commands = []
        self.reject_mode = False

    async def write(self, data):
        await super().write(data)
        command = json.loads(data)
        self.commands.append(command)
        # 回执随写入产生，空闲轮询不会读到下一条命令的回执。
        if command == FIRST:
            self._reply = b"[0,0]\r\n"
        elif command == MODE and self.reject_mode:
            self._reply = b"[1]\r\n"


@pytest.fixture
async def failed_upload():
    backend = MockSerialBackend()
    backend.discover = AsyncMock(return_value=[SerialPort("COM3", "ICRobot", TARGET_VID)])
    backend.client = lambda device, callback, timeout: RecordingPort(callback)
    manager = ConnectionManager(MockBackend(), backend)
    try:
        assert (await manager.connect_auto())["ok"]
        port = manager._clients[TARGET]
        failure = await manager.download_program(FIRST["params"]["script"], expected_device_id=TARGET)
        assert not failure["ok"] and failure["error"]["code"] == "INVALID_STATUS"
        assert failure["device"]["connected"] and not failure["reconnect_required"]
        assert failure["device"]["serial_retry_ready"] and not failure["device"]["download_ready"]
        assert failure["device"]["serial_reopen_ready"] is False
        assert "写入结果未确认" in failure["error"]["message"]
        assert (await manager.get_device_status(TARGET))["device"]["last_download_error"] == "INVALID_STATUS"
        assert (await manager.list_connections())["active_device_id"] == TARGET
        assert port.commands == [MODE, FIRST]
        yield manager, port
    finally:
        await manager.close()


@pytest.mark.parametrize("target_args", [{}, {"expected_device_id": TARGET}])
async def test_new_download_reuses_com3_and_sends_only_requested_script(failed_upload, target_args):
    manager, port = failed_upload
    wrong = await manager.download_program("wrong", expected_device_id="serial:COM4")
    assert wrong["error"]["code"] == "TARGET_MISMATCH" and port.commands == [MODE, FIRST]

    script = "icrobot.display.clear()\nprint('second')"
    retry = await manager.download_program(script, slot=3, **target_args)
    assert retry["ok"] and retry["device_status"] == 0
    assert retry["device"]["download_ready"] and not retry["device"]["serial_retry_ready"]
    assert manager._clients[TARGET] is port and port.is_connected
    assert port.commands == [
        MODE, FIRST, MODE, {"command": "upload_script", "params": {"name": "3.py", "script": script}},
    ]


async def test_failed_mode_confirmation_does_not_send_script(failed_upload):
    manager, port = failed_upload
    port.reject_mode = True
    retry = await manager.download_program("print('never')", expected_device_id=TARGET)
    assert not retry["ok"] and retry["stage"] == "download_mode"
    assert retry["error"]["code"] == "DOWNLOAD_MODE_FAILED" and "本次未上传" in retry["error"]["message"]
    assert retry["device"]["serial_retry_ready"] and not retry["reconnect_required"]
    assert port.commands == [MODE, FIRST, MODE]
    port.reject_mode = False
    assert (await manager.download_program("pass", expected_device_id=TARGET))["ok"]
    assert port.commands[-1]["params"]["script"] == "pass"


async def test_second_ack_in_another_chunk_blocks_upload(failed_upload):
    manager, port = failed_upload
    port.read = AsyncMock(side_effect=[b"{[0]}\r\n", b"[0]\r\n"])
    retry = await manager.download_program("never", expected_device_id=TARGET)
    assert not retry["ok"] and retry["stage"] == "download_mode"
    assert retry["reconnect_required"] and not retry["device"]["serial_retry_ready"]
    assert port.commands == [MODE, FIRST, MODE]


async def test_second_click_while_confirming_mode_is_not_queued(failed_upload):
    manager, port = failed_upload
    waiting, release = asyncio.Event(), asyncio.Event()
    read = port.read

    async def hold_mode_ack():
        waiting.set()
        await release.wait()
        return await read()

    port.read = hold_mode_ack
    task = asyncio.create_task(manager.download_program("new", expected_device_id=TARGET))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        status = (await manager.get_device_status(TARGET))["device"]
        assert status["download_state"] == "recovering" and not status["serial_retry_ready"]
        assert (await manager.download_program("another"))["error"]["code"] == "BUSY"
        assert port.commands == [MODE, FIRST, MODE]
    finally:
        release.set()
        result = await asyncio.wait_for(task, 2)
    assert result["ok"] and len(port.commands) == 4
    assert port.commands[-1]["params"]["script"] == "new"


async def test_mode_success_cannot_confirm_another_failed_upload(failed_upload):
    manager, port = failed_upload
    retry = await manager.download_program(FIRST["params"]["script"], expected_device_id=TARGET)
    assert not retry["ok"] and retry["stage"] == "upload" and retry["device_status"] is None
    assert not retry["bytes_sent"] and retry["error"]["code"] == "INVALID_STATUS"
    assert port.commands == [MODE, FIRST, MODE, FIRST]


async def test_late_reply_is_consumed_before_new_mode_and_new_upload(failed_upload):
    manager, port = failed_upload
    read = port.read

    async def miss_one_reply():
        if len(port.commands) == 4:
            port.read = read
            raise TimeoutError
        return await read()

    port.read = miss_one_reply
    timeout = await manager.download_program("old", expected_device_id=TARGET)
    assert timeout["error"]["code"] == "DOWNLOAD_TIMEOUT" and timeout["device"]["serial_retry_ready"]
    assert port._reply == b"{[0]}\r\n"
    retry = await manager.download_program("new", expected_device_id=TARGET)
    assert retry["ok"] and retry["device_status"] == 0
    assert port.commands[4:] == [MODE, {"command": "upload_script", "params": {"name": "1.py", "script": "new"}}]


@pytest.fixture
async def serial_session(monkeypatch):
    """记录真实命令顺序，允许模拟设备运行时拒绝上传或不回复。"""
    monkeypatch.setattr("icrobot_mcp.serial_transport.LATE_ACK_TIMEOUT", 0.05)
    commands = []
    original = SerialPort("COM3", "ICRobot", TARGET_VID)

    class Port(MockSerialClient):
        upload_reply = b"[0]\r\n"

        async def write(self, data):
            await super().write(data)
            command = json.loads(data)
            commands.append(command)
            if command["command"] == "upload_script":
                self._reply = self.upload_reply

    def connect(device, callback, timeout):
        assert device == original
        return Port(callback)

    ble, serial = MockBackend(), MockSerialBackend()
    ble.discover = AsyncMock(return_value=[])
    serial.discover = AsyncMock(return_value=[original])
    serial.client = connect
    manager = ConnectionManager(ble, serial)
    try:
        assert (await manager.connect_auto())["ok"]
        yield manager, commands, Port
        ble.discover.assert_not_awaited()
    finally:
        await manager.close()


async def test_success_keeps_same_serial_session_ready_after_idle(serial_session, monkeypatch):
    manager, commands, _ = serial_session
    expected = [MODE]
    for slot, script in [(1, "print('sun')"), (3, "print('moon')"), (5, "print('star')")]:
        if slot == 5:
            # 只推进串口通道的时钟，不影响事件循环和管理器的超时。
            later = SimpleNamespace(monotonic=lambda: time.monotonic() + 3600)
            monkeypatch.setattr("icrobot_mcp.serial_transport.time", later)
        result = await manager.download_program(script, slot=slot, expected_device_id=TARGET)
        assert result["ok"] and result["device_status"] == 0 and result["device_id"] == TARGET
        expected.append({"command": "upload_script", "params": {"name": f"{slot}.py", "script": script}})
        assert commands == expected


async def test_reconnect_to_same_port_requires_new_file_mode(serial_session):
    manager, commands, _ = serial_session
    assert (await manager.download_program(FIRST["params"]["script"], expected_device_id=TARGET))["ok"]
    assert (await manager.disconnect_device(TARGET))["ok"]
    connected = await manager.connect_auto()
    assert connected["ok"] and not connected["device"]["protocol_verified"]
    assert commands == [MODE, FIRST, MODE]


@pytest.mark.parametrize("reply,code", [(b"[1]\r\n", "SERIAL_REJECTED"), (b"", "DOWNLOAD_TIMEOUT")])
async def test_running_after_success_requires_new_upload_ack_and_user_retry(serial_session, reply, code):
    manager, commands, port = serial_session
    assert (await manager.download_program(FIRST["params"]["script"], expected_device_id=TARGET))["ok"]
    port.upload_reply = reply
    failed = await manager.download_program("never", timeout=1, expected_device_id=TARGET)
    assert not failed["ok"] and failed["stage"] == "upload"
    assert failed["error"]["code"] == code and failed["device_status"] is None
    assert failed["bytes_sent"] == failed["packets_sent"] == 0
    assert failed["device"]["connected"] and failed["device"]["serial_retry_ready"]
    assert commands == [MODE, FIRST, {"command": "upload_script", "params": {"name": "1.py", "script": "never"}}]

    port.upload_reply = b"[0]\r\n"
    retried = await manager.download_program("pass", slot=2, expected_device_id=TARGET)
    assert retried["ok"] and retried["device_status"] == 0
    assert (await manager.download_program(FIRST["params"]["script"], expected_device_id=TARGET))["ok"]
    assert commands[3:] == [MODE, {"command": "upload_script", "params": {"name": "2.py", "script": "pass"}}, FIRST]
