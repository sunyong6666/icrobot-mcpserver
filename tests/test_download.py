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
    assert result["reconnect_required"] == (code == "INVALID_STATUS")
    assert result["device"]["connected"] and result["device"]["recovery_required"]
    assert not result["device"]["download_ready"]
    assert result["device"]["last_download_error"] == code
    assert result["device"]["last_download_stage"] == stage
    assert len(client.frames) == when + 1
    if code == "DEVICE_DOWNLOAD_TIMEOUT":
        assert "手动停止" in result["error"]["message"]
        assert "核对目标坑位" in result["error"]["message"]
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
    assert (await manager.download_program("retry"))["error"]["code"] == "RECOVERY_REQUIRED"
    assert (await manager.connect_device(device_id))["error"]["code"] == "RECOVERY_REQUIRED"
    assert len(client.frames) == 2
    await manager.disconnect_device(device_id)
    assert (await manager.connect_device(device_id))["ok"]
    assert (await manager.download_program("retry"))["ok"]


@pytest.mark.parametrize("recheck,state,code", [
    (True, "connected", "DOWNLOAD_INTERRUPTED"),
    (False, "verifying", "CONNECTION_VERIFYING"),
])
async def test_transient_link_read_after_ack_does_not_report_disconnect(target, monkeypatch, recheck, state, code):
    manager, device_id, client = target
    # 下载前在线、开始包回执后读到离线、管理器复核。
    readings = iter([True, False, recheck])
    with monkeypatch.context() as patch:
        patch.setattr(type(client), "is_connected", property(lambda _: next(readings)))
        result = await manager.download_program("test")
    assert result["error"]["code"] == code and "已断开" not in result["error"]["message"]
    assert result["device"]["state"] == state and result["device"]["connected"]
    assert result["device"]["recovery_required"] and not result["device"]["download_ready"]
    assert (await manager.list_connections())["active_device_id"] == device_id
    assert len(client.frames) == 2
    assert (await manager.recover_download(device_id))["ok"]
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
    assert result["reconnect_required"]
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
    assert ("尚未发送" if stage == "start" else "核对目标坑位") in failure["error"]["message"]
    assert "手动停止" in failure["error"]["message"]
    assert "重连" not in failure["error"]["message"]
    assert not failure["reconnect_required"] and failure["device"]["connected"]
    assert failure["device"]["recovery_required"] and failure["device"]["download_state"] == "failed"
    written = list(client.frames)
    assert written == before + [
        download.start_packet(1, 6), download.data_packet(b"second"), download.END_PACKET,
    ][:when]
    manager.backend.discover = AsyncMock(return_value=[])
    assert (await manager.scan_devices())["count"] == 0
    assert (await manager.list_connections())["active_device_id"] == device_id
    assert (await manager.connect_auto())["error"]["code"] == "RECOVERY_REQUIRED"
    if timeout_kind == "local":
        emit(b"\x00")
    assert (await manager.get_device_status(device_id))["device"] == failure["device"]
    assert client.frames == written
    # 即使已有迟到回执或重连许可，也要先等用户确认停止。
    for kwargs in ({}, {"allow_reconnect": True}):
        blocked = await manager.recover_download(device_id, **kwargs)
        assert not blocked["ok"] and blocked["error"]["code"] == "STOP_CONFIRMATION_REQUIRED"
        assert "手动停止" in blocked["error"]["message"]
        assert blocked["device"] == failure["device"]
        assert RootModel[ConnectResult](blocked).model_dump(mode="json") == blocked
        assert client.frames == written and client.is_connected
    recovered = await manager.recover_download(device_id, program_stopped_confirmed=True)
    assert recovered["ok"] and recovered["already_connected"] and recovered["device"]["download_ready"]
    assert recovered["device"]["last_download_error"] == failure["error"]["code"]
    assert not recovered["device"]["recovery_required"]
    assert client.frames == written
    client.start_notify.assert_awaited_once()
    client.emit_status = emit
    success = await manager.download_program("third", expected_device_id=device_id)
    assert success["ok"] and success["device"]["last_download_error"] is None
    assert success["device"]["last_download_stage"] is None
    assert client.frames == written + [
        download.start_packet(1, 5), download.data_packet(b"third"), download.END_PACKET,
    ]
    assert client.frames.count(DOWNLOAD_MODE) == 1
    manager.backend.discover.assert_awaited_once()


async def test_new_ble_timeout_needs_fresh_stop_confirmation(target):
    manager, device_id, client = target
    emit = client.emit_status
    client.emit_status = lambda _: emit(b"\x02")
    assert (await manager.download_program("pass"))["error"]["code"] == "DEVICE_DOWNLOAD_TIMEOUT"
    assert (await manager.recover_download(device_id, program_stopped_confirmed=True))["ok"]
    assert (await manager.download_program("pass"))["error"]["code"] == "DEVICE_DOWNLOAD_TIMEOUT"
    written = list(client.frames)
    result = await manager.recover_download(device_id)
    assert result["error"]["code"] == "STOP_CONFIRMATION_REQUIRED"
    assert client.is_connected and client.frames == written


@pytest.mark.parametrize("can_close", [True, False])
async def test_reconnect_only_original_with_permission_and_no_replay(target, monkeypatch, can_close):
    manager, device_id, client = target
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.02)
    monkeypatch.setattr(download, "LATE_ACK_TIMEOUT", 0.02)
    client.emit_status = Mock()
    assert not (await manager.download_program("lost"))["ok"]
    manager.backend.discover = AsyncMock(return_value=[])
    manager.serial_backend.discover = AsyncMock()
    await manager.scan_devices()
    assert device_id not in manager._cache
    result = await manager.recover_download(device_id, program_stopped_confirmed=True)
    assert result["error"]["code"] == "DISCONNECT_REQUIRED"
    assert manager._clients[device_id] is client and client.is_connected
    assert len(client.frames) == 2
    if not can_close:
        client.disconnect = AsyncMock(side_effect=OSError())
    blocked = await manager.recover_download(device_id, allow_reconnect=True)
    assert blocked["error"]["code"] == "STOP_CONFIRMATION_REQUIRED"
    assert manager._clients[device_id] is client and client.is_connected
    retry = await manager.recover_download(device_id, allow_reconnect=True, program_stopped_confirmed=True)
    manager.backend.discover.assert_awaited_once()
    manager.serial_backend.discover.assert_not_awaited()
    if can_close:
        assert retry["ok"] and not retry["already_connected"]
        assert retry["device"]["device_id"] == device_id and retry["device"]["download_ready"]
        assert not client.is_connected
        new = manager._clients[device_id]
        assert new is not client and new.frames == [DOWNLOAD_MODE]
        client.callback(client)
        assert (await manager.list_connections())["active_device_id"] == device_id
    else:
        assert retry["error"]["code"] == "DISCONNECT_FAILED"
        assert retry["device"]["state"] == "disconnect_failed"
        manager.backend.client.assert_called_once()
        assert manager._clients[device_id] is client
        client.disconnect = MockClient.disconnect.__get__(client)


async def test_recovery_concurrency_and_cancel(target, monkeypatch):
    manager, device_id, client = target
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.05)
    client.emit_status = Mock()
    assert (await manager.download_program("test"))["error"]["code"] == "DOWNLOAD_TIMEOUT"
    written = list(client.frames)
    recovery = asyncio.create_task(manager.recover_download(device_id, program_stopped_confirmed=True))
    await asyncio.sleep(0)  # 恢复正在等待原包的迟到回执，不重新写入下载模式。
    snap = (await manager.get_device_status(device_id))["device"]
    assert snap["download_state"] == "recovering" and not snap["download_ready"]
    assert (await manager.download_program("other"))["error"]["code"] == "BUSY"
    assert (await manager.recover_download(device_id))["error"]["code"] == "BUSY"
    recovery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recovery
    snap = (await manager.get_device_status(device_id))["device"]
    assert snap["connected"] and snap["recovery_required"] and not snap["download_ready"]
    failed = await manager.recover_download(device_id, program_stopped_confirmed=True)
    assert failed["error"]["code"] == "DISCONNECT_REQUIRED"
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
        assert (await manager.download_program("retry"))["error"]["code"] == "RECOVERY_REQUIRED"
        assert (await manager.get_device_status(device_id))["device"]["last_download_error"] == "DOWNLOAD_CANCELLED"
    else:
        await client.disconnect()
        result = await asyncio.wait_for(task, 1)
        assert result["error"]["code"] == "CONNECTION_LOST"
        assert (await manager.list_connections())["connected_count"] == 0
    assert (await manager.get_device_status(device_id))["device"]["download_state"] == "failed"
    assert len(client.frames) == 2
