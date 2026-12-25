"""只使用模拟后端验证串口优先、跨通道互斥、目标核对及失败恢复。"""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import RootModel

from icrobot_mcp.bluetooth import MockBackend
from icrobot_mcp.manager import ConnectionManager
from icrobot_mcp.schemas import ConnectResult, DownloadResult
from icrobot_mcp.serial_transport import TARGET_VID, MockSerialBackend, MockSerialClient, SerialBackend, SerialPort


@pytest.fixture
async def manager():
    ble, serial = MockBackend(), MockSerialBackend()
    ble.discover = AsyncMock(wraps=ble.discover)
    serial.discover = AsyncMock(wraps=serial.discover)
    service = ConnectionManager(ble, serial)
    yield service
    await service.close()


async def test_serial_filter_cache_and_single_connection(manager):
    assert (await manager.connect_serial("COM5"))["error"]["code"] == "SCAN_REQUIRED"
    port = SerialPort("COM3", "robot", TARGET_VID, 0x7523, "abc")
    manager.serial_backend.discover.return_value = [SerialPort("COM2", None, 0x1234), port, port]
    found = await manager.list_serial_ports()
    assert found["count"] == 1
    assert found["devices"][0] == {
        "port": "COM3", "name": "robot", "device_id": "serial:COM3", "vid": "1A86",
        "pid": "7523", "serial_number": "abc", "connected": False, "transport": "serial",
    }
    ble = (await manager.scan_devices())["devices"][0]["device_id"]
    assert (await manager.connect_serial("COM2"))["error"]["code"] == "SCAN_REQUIRED"
    assert (await manager.connect_serial("COM3"))["device"]["state"] == "connected"
    assert (await manager.connect_serial("COM3"))["already_connected"]
    assert (await manager.connect_device(ble))["error"]["code"] == "CONNECTION_LIMIT"
    assert (await manager.list_serial_ports())["devices"][0]["connected"]
    assert (await manager.disconnect_device(port.device_id))["ok"]
    assert (await manager.connect_device(ble))["ok"]
    assert (await manager.connect_serial("COM3"))["error"]["code"] == "CONNECTION_LIMIT"
    assert (await manager.list_connections())["transport"] == "ble"


async def test_invalid_expired_and_revoked_serial_ports(manager):
    assert (await manager.connect_serial(""))["error"]["code"] == "INVALID_ARGUMENT"
    assert (await manager.connect_serial("COM5", timeout=0))["error"]["code"] == "INVALID_ARGUMENT"
    await manager.list_serial_ports()
    port, seen = manager._serial_cache["serial:COM5"]
    manager._serial_cache["serial:COM5"] = (port, seen - 121)
    assert (await manager.connect_serial("COM5"))["error"]["code"] == "SCAN_REQUIRED"
    await manager.list_serial_ports()
    manager.serial_backend.discover.side_effect = PermissionError()
    assert (await manager.connect_auto())["error"]["code"] == "PERMISSION_DENIED"
    assert (await manager.connect_serial("COM5"))["error"]["code"] == "SCAN_REQUIRED"
    manager.backend.discover.assert_not_awaited()


@pytest.mark.parametrize("serial_count,ble_count,expected", [
    (1, 1, "serial"), (2, 1, "MULTIPLE_DEVICES"), (0, 1, "ble"),
    (0, 2, "MULTIPLE_DEVICES"), (0, 0, "NO_DEVICES"),
])
async def test_auto_priority(manager, serial_count, ble_count, expected):
    manager.serial_backend.discover.return_value = [
        SerialPort(f"COM{i}", None, TARGET_VID) for i in range(serial_count)]
    manager.backend.discover.return_value = (await MockBackend().discover(1))[:ble_count]
    result = await manager.connect_auto()
    assert RootModel[ConnectResult](result).model_dump(mode="json") == result
    assert manager.backend.discover.await_count == (0 if serial_count else 1)
    if expected in ("serial", "ble"):
        assert result["ok"] and result["device"]["transport"] == expected
        assert (await manager.connect_auto())["already_connected"]
        manager.serial_backend.discover.assert_awaited_once()
    else:
        assert result["error"]["code"] == expected
        assert len(result["candidates"]) == (serial_count or ble_count)
        assert (await manager.list_connections())["state"] == "disconnected"
        if result["candidates"]:
            target = result["candidates"][-1]
            if serial_count:
                connected = await manager.connect_serial(target["port"])
            else:
                connected = await manager.connect_device(target["device_id"])
            assert connected["device"]["device_id"] == target["device_id"]


async def test_mode_confirmation_required_no_ble_fallback(manager):
    client = MockSerialClient(Mock())
    gate = asyncio.Event()

    async def reject():
        await gate.wait()
        return b"{[1]}\r\n"

    client.read = reject
    manager.serial_backend.client = Mock(return_value=client)
    await manager.list_serial_ports()
    task = asyncio.create_task(manager.connect_serial("COM5"))
    await asyncio.sleep(0)
    pending = await manager.list_connections()
    assert pending["transport"] == "serial" and pending["state"] == "busy"
    gate.set()
    failed = await task
    assert failed["stage"] == "download_mode" and failed["cleanup_complete"]
    assert failed["error"]["code"] == "DOWNLOAD_MODE_FAILED"
    assert failed["device"]["state"] == "disconnected"
    assert (await manager.connect_auto())["error"]["code"] == "DOWNLOAD_MODE_FAILED"
    assert (await manager.list_connections())["device_id"] is None
    manager.backend.discover.assert_not_awaited()


async def test_serial_initial_mode_timeout_closes_unconfirmed_port(manager):
    client = MockSerialClient(Mock())
    manager.serial_backend.client = Mock(return_value=client)
    await manager.list_serial_ports()
    client.read = AsyncMock(return_value=b"")
    result = await manager.connect_serial("COM5", timeout=1)
    assert result["stage"] == "download_mode" and result["cleanup_complete"]
    assert result["error"]["code"] == "CONNECT_TIMEOUT"
    assert "未上传程序" in result["error"]["message"] and "手动停止" not in result["error"]["message"]
    assert not client.is_connected
    manager.backend.discover.assert_not_awaited()


async def test_serial_invalid_status_returns_shape_without_echoing_data(manager):
    target = (await manager.connect_auto())["device"]["device_id"]
    client = manager._clients[target]
    client.read = AsyncMock(return_value=b'{[12345,"private-output"]}\r\n')
    result = await manager.download_program("print('private-script')", expected_device_id=target)
    assert result["error"]["code"] == "INVALID_STATUS" and result["stage"] == "upload"
    assert "下载失败" in result["error"]["message"]
    diagnostic = result["serial_reply_diagnostic"]
    assert "wrapped=True" in diagnostic and "shape='[#,*]'" in diagnostic
    assert "private" not in str(result) and "12345" not in diagnostic
    assert RootModel[DownloadResult](result).model_dump(mode="json") == result


async def test_serial_upload_timeout_preserves_port_and_consumes_late_reply(manager):
    target = (await manager.connect_auto())["device"]["device_id"]
    client = manager._clients[target]
    client.write = AsyncMock(wraps=client.write)
    read = client.read
    client.read = AsyncMock(return_value=b"")
    result = await manager.download_program("123", timeout=1)
    assert RootModel[DownloadResult](result).model_dump(mode="json") == result
    assert result["error"]["code"] == "DOWNLOAD_TIMEOUT" and "手动停止" in result["error"]["message"]
    assert result["stage"] == "upload" and result["device_status"] is None
    assert result["serial_reply_diagnostic"] == "write_complete=true, rx_bytes=0, reports=0, pending_bytes=0"
    assert not result["bytes_sent"]
    assert result["device"]["state"] == "connected"
    assert (await manager.list_connections())["device_id"] == target
    assert (await manager.connect_auto())["already_connected"]
    client.write.assert_awaited_once()
    client.read = read
    retry = await manager.download_program("456", expected_device_id=target)
    assert retry["ok"] and manager._clients[target] is client
    assert client.write.await_count == 2 and json.loads(client.write.await_args.args[0])["params"]["script"] == "456"
    manager.serial_backend.discover.assert_awaited_once()
    manager.backend.discover.assert_not_awaited()


@pytest.mark.parametrize("extra", [b"", b"[0]\r\n", b"{[0"])
async def test_serial_new_request_after_silent_upload(manager, extra):
    target = (await manager.connect_auto())["device"]["device_id"]
    client = manager._clients[target]
    client.write = AsyncMock(wraps=client.write)
    client.read = AsyncMock(side_effect=TimeoutError)
    failed = await manager.download_program("old")
    assert failed["error"]["code"] == "DOWNLOAD_TIMEOUT"
    assert failed["device"]["state"] == "connected"
    replies = iter([extra])
    client.read = AsyncMock(side_effect=lambda: next(replies, b"") if client.write.await_count == 1 else client._reply)
    retry = await manager.download_program("new", expected_device_id=target)
    assert retry["ok"] and retry["device_id"] == target
    commands = [json.loads(call.args[0]) for call in client.write.await_args_list]
    assert manager._clients[target] is client
    assert commands[1]["params"]["script"] == "new"
    client.read.assert_awaited_once()


async def test_serial_missing_ack_keeps_original_port_on_retry(manager):
    manager.serial_backend.client = Mock(wraps=manager.serial_backend.client)
    target = (await manager.connect_auto())["device"]["device_id"]
    original = manager.serial_backend.client.call_args.args[0]
    client = manager._clients[target]
    client.read = AsyncMock(return_value=b"")
    client.write = AsyncMock(wraps=client.write)
    assert (await manager.download_program("lost", timeout=1))["error"]["code"] == "DOWNLOAD_TIMEOUT"
    assert manager._clients[target] is client
    client.write.assert_awaited_once()
    manager.serial_backend.client.assert_called_once()
    # 扫描缓存中出现其他候选，恢复不能改选设备。
    manager.serial_backend.discover.return_value = [SerialPort("COM1", "other", TARGET_VID), original]
    await manager.list_serial_ports()
    client.read = MockSerialClient.read.__get__(client)
    reopened = await manager.download_program("new", expected_device_id=target)
    assert reopened["ok"]
    assert reopened["device"]["device_id"] == target
    assert manager.serial_backend.client.call_count == 1
    assert manager.serial_backend.client.call_args.args[0] == original
    assert client.is_connected and manager._clients[target] is client
    manager.backend.discover.assert_not_awaited()


async def test_serial_recovery_rejects_reassigned_port(manager, monkeypatch):
    # 使用生产串口客户端的身份核验逻辑，枚举和打开端口均由替身完成。
    original = (await MockSerialBackend().discover())[0]
    ports = Mock(return_value=[original])
    driver = Mock()
    driver.return_value.write.side_effect = len
    # 显式断开后用缓存重新连接，也必须核验端口身份。
    driver.return_value.read.side_effect = [b"[0]\r\n", b"[0,0]\r\n[0]\r\n"]
    monkeypatch.setattr("icrobot_mcp.serial_transport._ports", ports)
    monkeypatch.setattr("serial.Serial", driver)
    manager.serial_backend.client = SerialBackend().client
    assert (await manager.connect_auto())["ok"]
    failed = await manager.download_program("test")
    assert failed["error"]["code"] == "INVALID_STATUS"
    assert (await manager.disconnect_device(original.device_id))["ok"]
    ports.return_value = [replace(original, serial_number="another")]
    result = await manager.connect_serial(original.port)
    assert result["error"]["code"] == "DEVICE_NOT_FOUND"
    driver.assert_called_once()
    assert driver.return_value.write.call_count == 2
    manager.backend.discover.assert_not_awaited()


@pytest.mark.parametrize("disconnect", [False, True])
async def test_serial_retry_needs_independent_upload_ack(manager, disconnect):
    target = (await manager.connect_auto())["device"]["device_id"]
    client = manager._clients[target]
    client.read = AsyncMock(return_value=b"{[1]}\r\n")
    failed = await manager.download_program("test")
    assert failed["error"]["code"] == "SERIAL_REJECTED"
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_mode_ack():
        started.set()
        await release.wait()
        return b"[0]\r\n"

    client.read = wait_mode_ack
    client.write = AsyncMock(wraps=client.write)
    task = asyncio.create_task(manager.download_program("retry", expected_device_id=target))
    try:
        await asyncio.wait_for(started.wait(), 1)
        snap = (await manager.get_device_status(target))["device"]
        assert snap["state"] == "busy"
        assert (await manager.download_program("other"))["error"]["code"] == "BUSY"
        if disconnect:
            await client.disconnect()
    finally:
        release.set()
        result = await asyncio.wait_for(task, 1)
    client.write.assert_awaited_once()
    assert json.loads(client.write.await_args.args[0])["command"] == "upload_script"
    if disconnect:
        assert result["error"]["code"] == "CONNECTION_LOST" and result["device"]["state"] == "disconnected"
    else:
        assert result["ok"] and result["device"]["state"] == "connected"


async def test_target_guard_busy_and_loss(manager):
    target = (await manager.connect_auto())["device"]["device_id"]
    client = manager._clients[target]
    client.write = AsyncMock(wraps=client.write)
    mismatch = await manager.download_program("abc", expected_device_id="wrong")
    assert mismatch["error"]["code"] == "TARGET_MISMATCH"
    client.write.assert_not_awaited()
    client.read = AsyncMock(return_value=b"")
    task = asyncio.create_task(manager.download_program("123", expected_device_id=target))
    await asyncio.sleep(0)
    snap = (await manager.get_device_status(target))["device"]
    assert snap["state"] == "busy"
    assert (await manager.download_program("456"))["error"]["code"] == "BUSY"
    await client.disconnect()
    interrupted = await asyncio.wait_for(task, timeout=1)
    assert interrupted["error"]["code"] == "CONNECTION_LOST"
    assert interrupted["bytes_sent"] == interrupted["packets_sent"] == 0
    snap = (await manager.get_device_status(target))["device"]
    assert snap["state"] == "disconnected"
    client.write.assert_awaited_once()


async def test_disconnecting_is_not_download_ready(manager):
    target = (await manager.connect_auto())["device"]["device_id"]
    client = manager._clients[target]
    disconnect = client.disconnect
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_disconnect():
        started.set()
        await release.wait()
        await disconnect()

    client.disconnect = delayed_disconnect
    task = asyncio.create_task(manager.disconnect_device(target))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert (await manager.get_device_status(target))["device"]["state"] == "busy"
        assert (await manager.list_connections())["state"] == "busy"
    finally:
        release.set()
        result = await task
    assert result["ok"] and result["device"]["state"] == "disconnected"


async def test_serial_shutdown(manager):
    target = (await manager.connect_auto())["device"]["device_id"]
    await manager.close()
    assert (await manager.get_device_status(target))["device"]["state"] == "disconnected"
    for result in (await manager.list_serial_ports(), await manager.connect_auto(),
                   await manager.connect_serial("COM5")):
        assert result["error"]["code"] == "SERVER_CLOSED"


@pytest.mark.parametrize("first_ack,next_ack,expected", [
    (b"[0,0]\r\n[0]\r\n", b"[0]\r\n", None),
    (b"{[0]}\r", b"{[0]}\r\n", None),
    (b"", b"", "DOWNLOAD_TIMEOUT"),
    (b"[0,0]\r\n", b"[1]\r\n", "SERIAL_REJECTED"),
    (b"[0,0]\r\n", b"[0,0]\r\n", "INVALID_STATUS"),
])
async def test_retry_clears_before_write_and_keeps_handle(manager, monkeypatch, first_ack, next_ack, expected):
    original, = await MockSerialBackend().discover()
    handle = Mock()
    driver = Mock(return_value=handle)
    replies, events = [], []
    acks = iter([b"[0]\r\n", first_ack, next_ack])

    def clear():
        events.append("clear")
        replies.clear()

    def write(raw):
        events.append(json.loads(raw)["command"])
        replies.append(next(acks))
        return len(raw)

    handle.reset_input_buffer.side_effect = clear
    handle.write.side_effect = write
    handle.read.side_effect = lambda size: replies.pop(0) if replies else b""
    monkeypatch.setattr("icrobot_mcp.serial_transport._ports", lambda: [original])
    monkeypatch.setattr("serial.Serial", driver)
    manager.serial_backend.client = SerialBackend().client
    target = (await manager.connect_auto())["device"]["device_id"]
    failed = await manager.download_program("old", timeout=1, expected_device_id=target)
    assert failed["error"]["code"] == ("INVALID_STATUS" if first_ack.endswith(b"\n") else "DOWNLOAD_TIMEOUT")
    assert (await manager.download_program("never", expected_device_id="serial:COM4"))["error"]["code"] == "TARGET_MISMATCH"
    replies.append(b"[0]\r\n")
    retry = await manager.download_program("new", slot=4, timeout=1, expected_device_id=target)
    assert RootModel[DownloadResult](retry).model_dump(mode="json") == retry
    assert events == ["clear", "select_mode", "clear", "upload_script", "clear", "upload_script"]
    assert json.loads(handle.write.call_args.args[0])["params"] == {"name": "4.py", "script": "new"}
    driver.assert_called_once()
    handle.close.assert_not_called()
    assert retry["device"]["state"] == "connected"
    if expected:
        assert not retry["ok"] and retry["error"]["code"] == expected
    else:
        assert retry["ok"] and retry["device_status"] == 0
    manager.backend.discover.assert_not_awaited()
