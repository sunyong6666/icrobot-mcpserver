"""通过模拟 GATT 回执、异常和断线验证每包都要得到设备确认。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import RootModel

from icrobot_mcp import download
from icrobot_mcp.bluetooth import DOWNLOAD_MODE, STATUS_UUID, WRITE_UUID, MockBackend, MockClient
from icrobot_mcp.manager import ConnectionManager
from icrobot_mcp.schemas import ConnectResult, DownloadResult


class RecordingClient(MockClient):
    def __init__(self, callback):
        super().__init__(callback)
        self.frames = []
        self.start_notify = AsyncMock(wraps=self.start_notify)
        self.write_gatt_char = AsyncMock(wraps=self.write_gatt_char)

    async def write_gatt_char(self, char_specifier, data, *, response):
        self.frames.append(data)
        await super().write_gatt_char(char_specifier, data, response=response)


@pytest.fixture
async def target():
    backend = MockBackend()
    backend.client = Mock(side_effect=lambda device, callback, timeout: RecordingClient(callback))
    manager = ConnectionManager(backend)
    device_id = (await manager.scan_devices())["devices"][0]["device_id"]
    assert (await manager.connect_device(device_id))["ok"]
    yield manager, device_id, manager._clients[device_id]
    await manager.close()


async def test_mode_once_then_download_in_exact_order(target):
    manager, device_id, client = target
    assert (await manager.connect_device(device_id))["already_connected"]
    client.start_notify.assert_awaited_once()
    assert client.start_notify.await_args.args[0] == STATUS_UUID
    client.write_gatt_char.assert_awaited_once_with(WRITE_UUID, DOWNLOAD_MODE, response=True)
    program = "教" * 200  # 第 500 字节位于一个 UTF-8 字符内部。
    result = await manager.download_program(program)
    assert result["ok"] and result["device_status"] == 0 and result["slot"] == 1
    assert result["bytes_sent"] == 600 and result["packets_sent"] == 2
    assert client.frames[1] == bytes.fromhex("BB 01 01 02 58 BD 90")
    assert [len(frame) for frame in client.frames] == [2, 7, 504, 104, 4]
    assert b"".join(frame[2:-2] for frame in client.frames[2:4]) == program.encode()
    assert client.frames[4] == bytes.fromhex("BB 02 81 F2")
    assert (await manager.download_program("你好", slot=5))["ok"]
    assert client.frames[5] == bytes.fromhex("BB 01 05 00 06 E4 51")
    status = (await manager.get_device_status(device_id))["device"]
    assert status["download_state"] == "succeeded" and status["protocol_verified"]


@pytest.mark.parametrize("method", ["start_notify", "write_gatt_char"])
async def test_mode_failure_disconnects_and_reports_initialization_error(method):
    backend = MockBackend()
    client = MockClient(Mock())
    setattr(client, method, AsyncMock(side_effect=OSError()))
    backend.client = Mock(return_value=client)
    manager = ConnectionManager(backend)
    device_id = (await manager.scan_devices())["devices"][0]["device_id"]
    failed = await manager.connect_device(device_id)
    assert not failed["ok"] and failed["error"]["code"] == "DOWNLOAD_MODE_FAILED"
    assert RootModel[ConnectResult](failed).model_dump(mode="json") == failed
    assert failed["stage"] == "download_mode"
    assert failed["cleanup_complete"] and not client.is_connected
    assert (await manager.download_program("abc"))["error"]["code"] == "NOT_CONNECTED"


@pytest.mark.parametrize("args", [
    {"slot": 0}, {"slot": 6}, {"slot": True}, {"slot": 1.5},
    {"program": ""}, {"program": "A" * 65536}, {"program": "\ud800"},
    {"timeout": 0}, {"timeout": 301}, {"timeout": float("nan")},
], ids=["slot0", "slot6", "bool", "float", "empty", "large", "utf8", "zero", "long", "nan"])
async def test_invalid_download_never_sends_start(target, args):
    manager, _, client = target
    result = await manager.download_program(**{"program": "abc", **args})
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert client.frames == [DOWNLOAD_MODE]


async def test_wait_for_each_ack_and_reject_parallel_download(target):
    manager, device_id, client = target
    emit = client.emit_status
    emit(b"\x00")  # 空闲通知不能替代开始包的确认。
    ready = asyncio.Event()
    client.emit_status = lambda _: ready.set()
    task = asyncio.create_task(manager.download_program("A" * 501))
    for index in range(4):
        await asyncio.wait_for(ready.wait(), 1)
        ready.clear()
        assert len(client.frames) == index + 2
        assert not task.done()
        status = (await manager.get_device_status(device_id))["device"]
        assert status["download_state"] == "downloading"
        assert (await manager.download_program("other"))["error"]["code"] == "BUSY"
        emit(b"\x00")
        emit(b"\x00")  # 同一回调周期中的重复回执不计入下一包。
    assert (await task)["ok"]


@pytest.mark.parametrize("when,reply,code,stage,sent", [
    (1, b"\x01", "DEVICE_DOWNLOAD_FAILED", "start", 0),
    (2, b"\x02", "DEVICE_DOWNLOAD_TIMEOUT", "data", 0),
    (3, b"\x01", "DEVICE_DOWNLOAD_FAILED", "data", 500),
    (4, b"\x02", "DEVICE_DOWNLOAD_TIMEOUT", "end", 501),
    (1, b"\x00\x01", "INVALID_STATUS", "start", 0),
    (1, b"\x03", "INVALID_STATUS", "start", 0),
    (1, b"", "INVALID_STATUS", "start", 0),
])
async def test_first_bad_ack_stops_download(target, when, reply, code, stage, sent):
    manager, _, client = target
    emit = client.emit_status
    client.emit_status = lambda ack: emit(reply if len(client.frames) == when + 1 else ack)
    result = await manager.download_program("A" * 501)
    assert not result["ok"] and result["error"]["code"] == code
    assert result["stage"] == stage and result["bytes_sent"] == sent
    assert result["device_status"] == (None if code == "INVALID_STATUS" else reply[0])
    # 包括 1、2 和无有效回执时的显式 null，输出校验不能丢失现场信息。
    assert RootModel[DownloadResult](result).model_dump(mode="json") == result
    assert result["reconnect_required"]
    assert len(client.frames) == when + 1


async def test_local_ack_timeout_does_not_reuse_late_reply(target, monkeypatch):
    manager, device_id, client = target
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.02)
    emit = client.emit_status
    client.emit_status = Mock()
    result = await manager.download_program("test")
    assert result["error"]["code"] == "DOWNLOAD_TIMEOUT"
    assert result["device_status"] is None and result["stage"] == "start"
    emit(b"\x00")
    assert (await manager.download_program("retry"))["error"]["code"] == "DISCONNECT_REQUIRED"
    assert (await manager.connect_device(device_id))["error"]["code"] == "DISCONNECT_REQUIRED"
    assert len(client.frames) == 2
    await manager.disconnect_device(device_id)
    assert (await manager.connect_device(device_id))["ok"]
    assert (await manager.download_program("retry"))["ok"]


async def test_total_timeout_includes_blocked_write(target):
    manager, _, client = target

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    client.write_gatt_char = AsyncMock(side_effect=blocked)
    async with asyncio.timeout(2):
        result = await manager.download_program("abc", timeout=1)
    assert result["error"]["code"] == "DOWNLOAD_TIMEOUT"
    assert result["stage"] == "start"
    client.write_gatt_char.assert_awaited_once()


async def test_gatt_write_error_no_implicit_retry(target):
    manager, _, client = target
    client.write_gatt_char = AsyncMock(side_effect=OSError("write failed"))
    result = await manager.download_program("test")
    assert result["error"]["code"] == "DOWNLOAD_WRITE_FAILED"
    assert result["device_status"] is None
    client.write_gatt_char.assert_awaited_once()


@pytest.mark.parametrize("cancel", [False, True])
async def test_interruption_while_waiting_for_device(target, cancel):
    manager, device_id, client = target
    ready = asyncio.Event()
    client.emit_status = lambda _: ready.set()
    task = asyncio.create_task(manager.download_program("test"))
    await asyncio.wait_for(ready.wait(), 1)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await manager.download_program("retry"))["error"]["code"] == "DISCONNECT_REQUIRED"
    else:
        await client.disconnect()
        result = await asyncio.wait_for(task, 1)
        assert result["error"]["code"] == "CONNECTION_LOST"
        assert (await manager.list_connections())["connected_count"] == 0
    assert (await manager.get_device_status(device_id))["device"]["download_state"] == "failed"
    assert len(client.frames) == 2
