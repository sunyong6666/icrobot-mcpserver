"""使用模拟字节流与替身驱动验证串口协议，不访问电脑上的真实端口。"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
import serial

from icrobot_mcp import serial_transport
from icrobot_mcp.serial_transport import (
    MockSerialClient, SerialBackend, SerialDownloadChannel, SerialPort,
)
from icrobot_mcp.transfer import DownloadError, DownloadProgress


@pytest.fixture
def driver():
    target = SimpleNamespace(
        device="COM12", description="ICRobot", vid=0x1A86, pid=0x7523, serial_number="A1",
    )
    with patch("serial.tools.list_ports.comports", return_value=[
        SimpleNamespace(vid=None), SimpleNamespace(vid=0x1A85), target,
    ]) as ports, patch("serial.Serial") as constructor:
        handle = constructor.return_value
        handle.is_open = True
        handle.write.side_effect = len
        yield ports, constructor, handle


async def test_scan_filter_setup_and_release(driver):
    ports, constructor, handle = driver
    backend = SerialBackend()
    assert (await backend.discover()) == [SerialPort("COM12", "ICRobot", 0x1A86, 0x7523, "A1")]
    constructor.assert_not_called()
    device, = await backend.discover()
    assert device.device_id == "serial:COM12"
    callback = Mock()
    client = backend.client(device, callback, 15)
    await client.connect()
    try:
        assert client.is_connected and ports.call_count == 3
        args = constructor.call_args.kwargs
        assert args["port"] == "COM12" and args["baudrate"] == 115200
        assert (args["bytesize"], args["parity"], args["stopbits"]) == (8, "N", 1)
        handle.read.side_effect = [b"[0]\r\n", b"{[0]}\r\n"]
        channel = SerialDownloadChannel(client)
        await channel.open()
        await channel.upload(b"x=1", 1, DownloadProgress())
        assert handle.reset_input_buffer.call_count == 2
    finally:
        await client.disconnect()
    handle.close.assert_called_once()
    callback.assert_called_once_with(client)
    assert not client.is_connected


async def test_buffered_late_mode_ack_is_discarded_before_upload(driver, monkeypatch):
    _, _, handle = driver
    monkeypatch.setattr(serial_transport, "REPORT_WINDOW", 0)
    report = json.dumps([0] * 37).encode() + b"\r\n"
    incoming = []

    def write(raw):
        if json.loads(raw)["command"] == "select_mode":
            incoming.extend([report, report, report])
        # 模拟上传没有回复，不能借用前一条命令的成功回执。
        return len(raw)

    handle.reset_input_buffer.side_effect = incoming.clear
    handle.write.side_effect = write
    handle.read.side_effect = lambda size: incoming.pop(0) if incoming else b""
    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], Mock(), 15)
    await client.connect()
    try:
        channel = SerialDownloadChannel(client)
        await asyncio.wait_for(channel.open(), 1)
        assert channel.mode_via_telemetry
        incoming.append(b"[0]\r\n")
        progress = DownloadProgress()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(channel.upload(b"pass", 1, progress), 0.2)
        assert handle.write.call_count == handle.reset_input_buffer.call_count == 2
        assert progress.bytes_sent == progress.packets_sent == 0
    finally:
        await client.disconnect()


@pytest.mark.parametrize("attribute,value", [("vid", 0xFFFF), ("serial_number", "A2"), ("pid", 0)])
async def test_open_rechecks_identity_before_sending_anything(driver, attribute, value):
    ports, constructor, _ = driver
    backend = SerialBackend()
    device, = await backend.discover()
    setattr(ports.return_value[-1], attribute, value)
    client = backend.client(device, Mock(), 15)
    with pytest.raises(DownloadError) as err:
        await client.connect()
    assert err.value.code == "DEVICE_NOT_FOUND"
    constructor.assert_not_called()


async def test_busy_port_is_not_empty_scan(driver):
    _, constructor, _ = driver
    constructor.side_effect = serial.SerialException("could not open port: PermissionError(13)")
    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], Mock(), 15)
    with pytest.raises(DownloadError) as err:
        await client.connect()
    assert not client.is_connected and err.value.code == "SERIAL_PORT_BUSY"


async def test_cancel_connect_closes_late_handle(driver):
    _, constructor, handle = driver
    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    def slow_open(**kwargs):
        started.set()
        release.wait(2)
        return handle

    constructor.side_effect = slow_open
    handle.close.side_effect = closed.set
    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], Mock(), 15)
    task = asyncio.create_task(client.connect())
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(closed.wait, 1)
    assert not client.is_connected


async def test_unplug_detected_while_idle(driver):
    _, _, handle = driver
    type(handle).in_waiting = PropertyMock(side_effect=serial.SerialException("unplugged"))
    lost = asyncio.Event()
    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], lambda c: lost.set(), 15)
    await client.connect()
    await asyncio.wait_for(lost.wait(), 2)
    assert not client.is_connected
    handle.close.assert_called_once()


async def test_partial_write_never_counts_as_success(driver):
    _, _, handle = driver
    handle.write.side_effect = lambda data: len(data) - 1
    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], Mock(), 15)
    await client.connect()
    try:
        with pytest.raises(DownloadError) as err:
            await SerialDownloadChannel(client).open()
        assert err.value.code == "DOWNLOAD_WRITE_FAILED"
        handle.read.assert_not_called()
    finally:
        await client.disconnect()


async def test_cancel_before_send_does_not_start_a_late_upload(driver):
    _, _, handle = driver
    waiting, resume = threading.Event(), threading.Event()

    def stall_before_write():
        waiting.set()
        resume.wait(2)

    handle.reset_input_buffer.side_effect = stall_before_write
    handle.cancel_write.side_effect = resume.set
    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], Mock(), 15)
    await client.connect()
    task = asyncio.create_task(client.write(b"test"))
    try:
        assert await asyncio.to_thread(waiting.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        handle.write.assert_not_called()
    finally:
        resume.set()
        await client.disconnect()


async def test_wire_format_unicode_and_crlf_fragments():
    client = MockSerialClient(Mock())
    await client.connect()
    client.write = AsyncMock(wraps=client.write)
    client.read = AsyncMock(side_effect=[
        b"boot [0]\r\n[DEBUG] setup\r\n\r\n[", b"0]\r", b"\n[0]\r\n",
        b"debug\r\n{[", b"0]}", b"\r\n",
    ])
    channel = SerialDownloadChannel(client)
    await channel.open()
    client.write.assert_awaited_once_with(b'{"command":"select_mode","params":{"mode":"file"}}\n')
    assert client.read.await_count == 3
    program = 'while True:\r\n    print("你好\\\\世界")\n' * 32
    progress = DownloadProgress()
    await channel.upload(program.encode(), 5, progress)
    assert client.write.await_count == 2 and client.read.await_count == 6
    raw = client.write.await_args.args[0]
    assert raw.count(b"\n") == 1 and raw.endswith(b"\n") and b"\r" not in raw
    assert "你好".encode() in raw
    assert json.loads(raw) == {"command": "upload_script", "params": {"name": "5.py", "script": program}}
    assert progress.stage == "upload" and progress.packets_sent == 1
    assert progress.bytes_sent == len(program.encode())


@pytest.mark.parametrize("reply,code", [
    (b"{[1]}", "SERIAL_REJECTED"), (b"[2]", "SERIAL_REJECTED"),
    (b"{[false]}", "INVALID_STATUS"), (b"[0,0]", "INVALID_STATUS"),
    (b"[false]", "INVALID_STATUS"), (b"[null]", "INVALID_STATUS"),
    (b"[bad]", "INVALID_STATUS"),
    (b'["0"]', "INVALID_STATUS"), (b"[0.0]", "INVALID_STATUS"),
    (b"[-0]", "INVALID_STATUS"), (b"[0]\n", "INVALID_STATUS"),
    (b"[1] error", "INVALID_STATUS"), (b"[0]extra", "INVALID_STATUS"),
])
async def test_wrong_upload_ack_cannot_be_overridden_by_extra_success(reply, code):
    client = MockSerialClient(Mock())
    await client.connect()
    channel = SerialDownloadChannel(client)
    await channel.open()
    progress = DownloadProgress()
    client.read = AsyncMock(return_value=reply + b"\r\n[0]\r\n")
    with pytest.raises(DownloadError) as err:
        await channel.upload(b"test", 2, progress)
    assert err.value.code == code and err.value.status is None
    assert progress.bytes_sent == progress.packets_sent == 0
    assert not channel.can_attempt_recovery
    assert not await channel.recover()


@pytest.mark.parametrize("status", [b"{[0]}", b"[1]"])
async def test_bracketed_program_logs_are_not_replies(status):
    client = MockSerialClient(Mock())
    await client.connect()
    channel = SerialDownloadChannel(client)
    await channel.open()
    client.read = AsyncMock(side_effect=[
        b"[INFO]\r\n[11:54:54.001]\r\n[11:54:54.001] print [0]\r\n[DEBUG] [0]\r\n[INFO] boot\r",
        b"\n" + status + b"\r\n",
    ])
    progress = DownloadProgress()
    if status == b"[1]":
        with pytest.raises(DownloadError) as err:
            await channel.upload(b"new", 1, progress)
        assert err.value.code == "SERIAL_REJECTED" and not progress.bytes_sent
    else:
        await channel.upload(b"new", 1, progress)
        assert progress.bytes_sent == 3
    assert client.read.await_count == 2


async def test_idle_connection_skips_new_mode_before_first_upload(monkeypatch):
    client = MockSerialClient(Mock())
    await client.connect()
    channel = SerialDownloadChannel(client)
    client.write = AsyncMock(wraps=client.write)
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(serial_transport, "time", clock)
    await channel.open()
    clock.now += 7.57
    await channel.upload(b"pass", 1, DownloadProgress())
    assert [json.loads(c.args[0])["command"] for c in client.write.await_args_list] == [
        "select_mode", "upload_script"]


async def test_success_followed_by_rejection_is_not_a_success():
    client = MockSerialClient(Mock())
    await client.connect()
    channel = SerialDownloadChannel(client)
    await channel.open()
    client.read = AsyncMock(return_value=b"[0]\r\n[INFO]\r\n{[1]}\r\n")
    progress = DownloadProgress()
    with pytest.raises(DownloadError) as err:
        await channel.upload(b"pass", 1, progress)
    assert err.value.code == "INVALID_STATUS" and not progress.bytes_sent


@pytest.mark.parametrize("fragment", [b"[INFO", b"[DEBUG] boo", b"[", b"{[1"])
async def test_fragment_after_upload_confirmation(link, fragment):
    channel, client = link
    client.read = AsyncMock(return_value=b"{[0]}\r\n" + fragment)
    progress = DownloadProgress()
    if fragment in (b"[", b"{[1"):
        with pytest.raises(DownloadError) as err:
            await channel.upload(b"pass", 1, progress)
        assert err.value.code == "INVALID_STATUS" and not progress.bytes_sent
    else:
        await channel.upload(b"pass", 1, progress)
        assert progress.bytes_sent == 4


async def test_log_after_mode_confirmation_does_not_break_recovery(link):
    channel, client = link
    client.read = AsyncMock(side_effect=[b"[1]\r\n", b"[0]\r\n[INFO]\r\n"])
    with pytest.raises(DownloadError):
        await channel.upload(b"old", 1, DownloadProgress())
    assert await channel.recover()


async def test_mode_requires_full_crlf_and_independent_ack():
    client = MockSerialClient(Mock())
    await client.connect()
    channel = SerialDownloadChannel(client)
    client.read = AsyncMock(return_value=b"[1]\r\n")
    with pytest.raises(DownloadError) as err:
        await channel.open()
    assert err.value.code == "DOWNLOAD_MODE_FAILED"
    chunks = iter([b"debug [0]\r\n[0]\r"])
    client.read = AsyncMock(side_effect=lambda: next(chunks, b""))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(channel.open(), 0.05)


@pytest.fixture
async def link(monkeypatch):
    monkeypatch.setattr(serial_transport, "LATE_ACK_TIMEOUT", 0.05)
    client = MockSerialClient(lambda _: channel.connection_lost())
    channel = SerialDownloadChannel(client)
    await client.connect()
    await channel.open()
    client.write = AsyncMock(wraps=client.write)
    yield channel, client
    await client.disconnect()


async def interrupted(channel, client, *, mode=False):
    chunks = iter([b"program log\r\n{[0]}\r"])
    client.read = AsyncMock(side_effect=lambda: next(chunks, b""))
    exchange = channel.open() if mode else channel.upload(b"old", 1, DownloadProgress())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(exchange, 0.04)
    assert channel.can_attempt_recovery


@pytest.mark.parametrize("mode", [True, False])
async def test_recovery_completes_old_line_then_requires_independent_file_ack(link, mode):
    channel, client = link
    await interrupted(channel, client, mode=mode)
    client.read = AsyncMock(side_effect=[b"\n", b"[0]\r", b"\n"])
    assert await channel.recover()
    assert not channel.can_attempt_recovery and not await channel.recover()
    assert client.read.await_count == 3
    assert client.write.await_count == 2
    client.write.assert_awaited_with(b'{"command":"select_mode","params":{"mode":"file"}}\n')
    client.read = AsyncMock(return_value=b"{[0]}\r\n")
    progress = DownloadProgress()
    await channel.upload(b"new", 2, progress)
    assert progress.bytes_sent == 3


@pytest.mark.parametrize("tail", [b"", b"\n[0]\r\n", b"\n[", b"\n{[false]}\r\n", b"x\r\n"])
async def test_recovery_refuses_missing_or_ambiguous_late_reply_without_writing(link, tail):
    channel, client = link
    await interrupted(channel, client)
    chunks = iter([tail])
    client.read = AsyncMock(side_effect=lambda: next(chunks, b""))
    assert not await channel.recover()
    assert client.is_connected
    client.write.assert_awaited_once()


@pytest.mark.parametrize("reply", [b"", b"[1]\r\n", b"[0]\r\n[0]\r\n", b"{[false]}\r\n"])
async def test_recovery_does_not_count_old_success_as_new_file_ack(link, reply):
    channel, client = link
    await interrupted(channel, client)
    chunks = iter([b"\n", reply])
    client.read = AsyncMock(side_effect=lambda: next(chunks, b""))
    if not reply:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(channel.recover(), 0.08)
    else:
        assert not await channel.recover()
    assert not channel.can_attempt_recovery and not await channel.recover()
    assert client.is_connected and client.write.await_count == 2


async def test_rejected_upload_allows_one_new_mode_without_retrying_script(link):
    channel, client = link
    client.read = AsyncMock(side_effect=[b"{[1]}\r\n", b"[0]\r\n"])
    with pytest.raises(DownloadError) as err:
        await channel.upload(b"old", 3, DownloadProgress())
    assert err.value.code == "SERIAL_REJECTED" and channel.can_attempt_recovery
    assert await channel.recover()
    assert [json.loads(c.args[0])["command"] for c in client.write.await_args_list] == [
        "upload_script", "select_mode"]


async def test_unknown_write_result_never_attempts_mode_recovery(link):
    channel, client = link
    client.write.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await channel.upload(b"old", 3, DownloadProgress())
    assert not channel.can_attempt_recovery and not await channel.recover()
    client.write.assert_awaited_once()


async def test_cancelled_driver_read_is_consumed_before_starting_another_read(driver):
    _, _, handle = driver
    entered, release = threading.Event(), threading.Event()

    def delayed_read(size):
        entered.set()
        release.wait(2)
        return b"{[0]}\r\n"

    backend = SerialBackend()
    client = backend.client((await backend.discover())[0], Mock(), 15)
    await client.connect()
    try:
        channel = SerialDownloadChannel(client)
        handle.read.side_effect = [b"[0]\r\n"]
        await channel.open()
        handle.read.side_effect = delayed_read
        upload = asyncio.create_task(channel.upload(b"abc", 1, DownloadProgress()))
        assert await asyncio.to_thread(entered.wait, 1)
        upload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await upload
        handle.read.side_effect = [b"[0]\r\n"]
        release.set()
        assert await channel.recover()
        assert handle.read.call_count == 3 and handle.write.call_count == 3
        assert json.loads(handle.write.call_args.args[0])["command"] == "select_mode"
    finally:
        release.set()
        await client.disconnect()
