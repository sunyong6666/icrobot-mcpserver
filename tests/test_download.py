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
    assert client.frames.count(DOWNLOAD_MODE) == 1
    status = (await manager.get_device_status(device_id))["device"]
    assert status["state"] == "connected"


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
        assert status["state"] == "busy"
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
    assert result["device"]["state"] == "connected"
    assert result["error"]["retryable"]
    assert len(client.frames) == when + 1
    if code == "DEVICE_DOWNLOAD_TIMEOUT":
        assert "手动停止" in result["error"]["message"]
        assert "核对目标坑位" not in result["error"]["message"]
        assert "尚未发送" not in result["error"]["message"]


async def test_local_ack_timeout_does_not_reuse_late_reply(target, monkeypatch):
    manager, device_id, client = target
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.02)
    emit = client.emit_status
    client.emit_status = Mock()
    result = await manager.download_program("test")
    assert result["error"]["code"] == "DOWNLOAD_TIMEOUT"
    assert result["device_status"] is None and result["stage"] == "start"
    emit(b"\x00")
    assert (await manager.connect_device(device_id))["already_connected"]
    assert len(client.frames) == 2
    assert (await manager.download_program("retry"))["error"]["code"] == "DOWNLOAD_TIMEOUT"
    assert len(client.frames) == 3
    await manager.disconnect_device(device_id)
    assert (await manager.connect_device(device_id))["ok"]
    assert (await manager.download_program("retry"))["ok"]


@pytest.mark.parametrize("recheck,state,code", [
    (True, "connected", "DOWNLOAD_INTERRUPTED"),
    (False, "busy", "DOWNLOAD_INTERRUPTED"),
])
async def test_transient_link_read_after_ack_does_not_report_disconnect(target, monkeypatch, recheck, state, code):
    manager, device_id, client = target
    # 下载前在线、开始包回执后读到离线、管理器复核。
    readings = iter([True, False, recheck])
    with monkeypatch.context() as patch:
        patch.setattr(type(client), "is_connected", property(lambda _: next(readings)))
        result = await manager.download_program("test")
    assert result["error"]["code"] == code and "已断开" not in result["error"]["message"]
    assert result["device"]["state"] == state
    assert (await manager.list_connections())["device_id"] == device_id
    assert len(client.frames) == 2
    assert (await manager.connect_auto())["ok"]
    assert client.frames == [DOWNLOAD_MODE, download.start_packet(1, 4)]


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


@pytest.mark.parametrize("timeout_kind", ["device", "local"])
@pytest.mark.parametrize("when,stage", [(1, "start"), (2, "data"), (3, "end")])
async def test_recover_after_timeout_without_advertisement(target, monkeypatch, timeout_kind, when, stage):
    manager, device_id, client = target
    assert (await manager.download_program("first"))["ok"]
    before = list(client.frames)
    emit = client.emit_status

    def interrupt(ack):
        if len(client.frames) != len(before) + when:
            emit(ack)
        elif timeout_kind == "device":
            emit(b"\x02")

    client.emit_status = interrupt
    with monkeypatch.context() as patch:
        if timeout_kind == "local":
            patch.setattr(download, "PACKET_TIMEOUT", 0.05)
        failure = await manager.download_program("second")
    assert failure["error"]["code"] == ("DEVICE_DOWNLOAD_TIMEOUT" if timeout_kind == "device" else "DOWNLOAD_TIMEOUT")
    assert failure["stage"] == stage
    assert "下载失败" in failure["error"]["message"]
    assert "手动停止" in failure["error"]["message"]
    assert "重连" not in failure["error"]["message"]
    assert failure["device"]["state"] == "connected"
    written = list(client.frames)
    assert written == before + [
        download.start_packet(1, 6), download.data_packet(b"second"), download.END_PACKET,
    ][:when]
    manager.backend.discover = AsyncMock(return_value=[])
    assert (await manager.scan_devices())["count"] == 0
    assert (await manager.list_connections())["device_id"] == device_id
    assert (await manager.connect_auto())["already_connected"]
    if timeout_kind == "local":
        emit(b"\x00")
    assert (await manager.get_device_status(device_id))["device"] == failure["device"]
    assert client.frames == written
    client.start_notify.assert_awaited_once()
    client.emit_status = emit
    success = await manager.download_program("third", expected_device_id=device_id)
    assert success["ok"]
    assert client.frames == written + [
        download.start_packet(1, 5), download.data_packet(b"third"), download.END_PACKET,
    ]
    assert client.frames.count(DOWNLOAD_MODE) == 1
    manager.backend.discover.assert_awaited_once()


async def test_each_user_request_attempts_one_upload(target):
    manager, device_id, client = target
    emit = client.emit_status
    client.emit_status = lambda _: emit(b"\x02")
    for attempt in range(2):
        assert (await manager.download_program("pass"))["error"]["code"] == "DEVICE_DOWNLOAD_TIMEOUT"
        assert client.frames == [DOWNLOAD_MODE] + [download.start_packet(1, 4)] * (attempt + 1)
    client.emit_status = emit
    assert (await manager.download_program("pass", expected_device_id=device_id))["ok"]


@pytest.mark.parametrize("confirmed", [True, False])
async def test_retry_does_not_reconnect_or_rescan(target, monkeypatch, confirmed):
    manager, device_id, client = target
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.05)
    emit = client.emit_status
    client.emit_status = Mock()
    assert not (await manager.download_program("lost"))["ok"]
    manager.backend.discover = AsyncMock()
    manager.serial_backend.discover = AsyncMock()
    if confirmed:
        client.emit_status = emit
    retry = await manager.download_program("new", expected_device_id=device_id)
    assert retry["ok"] is confirmed
    assert manager._clients[device_id] is client and client.is_connected
    assert client.frames == [DOWNLOAD_MODE, download.start_packet(1, 4), download.start_packet(1, 3)] + (
        [download.data_packet(b"new"), download.END_PACKET] if confirmed else [])
    manager.backend.discover.assert_not_awaited()
    manager.serial_backend.discover.assert_not_awaited()
    manager.backend.client.assert_called_once()
    client.start_notify.assert_awaited_once()


async def test_recovery_concurrency_and_cancel(target, monkeypatch):
    manager, device_id, client = target
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.05)
    client.emit_status = Mock()
    assert (await manager.download_program("test"))["error"]["code"] == "DOWNLOAD_TIMEOUT"
    written = list(client.frames)
    recovery = asyncio.create_task(manager.download_program("retry"))
    await asyncio.sleep(0)  # 新请求尚未发送开始包。
    snap = (await manager.get_device_status(device_id))["device"]
    assert snap["state"] == "busy"
    assert (await manager.download_program("other"))["error"]["code"] == "BUSY"
    recovery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recovery
    snap = (await manager.get_device_status(device_id))["device"]
    assert snap["state"] == "connected"
    assert client.frames == written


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
        assert (await manager.list_connections())["state"] == "connected"
    else:
        await client.disconnect()
        result = await asyncio.wait_for(task, 1)
        assert result["error"]["code"] == "CONNECTION_LOST"
        assert (await manager.list_connections())["state"] == "disconnected"
    assert (await manager.get_device_status(device_id))["device"]["state"] == (
        "connected" if cancel else "disconnected")
    assert len(client.frames) == 2
