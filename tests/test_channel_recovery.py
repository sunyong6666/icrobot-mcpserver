"""模拟 BLE 通知和 GATT 写入，只验证失败后的原通道恢复边界。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from icrobot_mcp import download
from icrobot_mcp.bluetooth import DOWNLOAD_MODE, WRITE_UUID, MockClient
from icrobot_mcp.download import DownloadChannel, start_packet
from icrobot_mcp.transfer import DownloadError, DownloadProgress


@pytest.fixture
async def link(monkeypatch):
    monkeypatch.setattr(download, "PACKET_TIMEOUT", 0.1)
    monkeypatch.setattr(download, "LATE_ACK_TIMEOUT", 0.03)
    client = MockClient(lambda _: channel.connection_lost())
    channel = DownloadChannel(client)
    await client.connect()
    client.start_notify = AsyncMock(wraps=client.start_notify)
    client.write_gatt_char = AsyncMock(wraps=client.write_gatt_char)
    await channel.open()
    yield channel, client
    await client.disconnect()


@pytest.mark.parametrize("reply", [b"\x01", b"\x02"])
async def test_device_error_recovers_without_mode_write_resubscribe_or_upload(link, reply):
    channel, client = link
    emit = client.emit_status
    client.emit_status = lambda _: emit(reply)
    with pytest.raises(DownloadError):
        await channel.upload(b"pass", 1, DownloadProgress())
    assert await channel.recover()
    assert not await channel.recover()
    assert [call.args for call in client.write_gatt_char.await_args_list] == [
        (WRITE_UUID, DOWNLOAD_MODE), (WRITE_UUID, start_packet(1, 4))]
    client.start_notify.assert_awaited_once()
    client.emit_status = emit
    progress = DownloadProgress()
    await channel.upload(b"new", 2, progress)
    assert progress.bytes_sent == 3


async def missing_ack(channel, client):
    emit = client.emit_status
    client.emit_status = Mock()
    with pytest.raises(TimeoutError):
        await channel.upload(b"pass", 1, DownloadProgress())
    return emit


@pytest.mark.parametrize("delay", [False, True])
async def test_consumes_late_ack_before_recovery_never_as_next_ack(link, delay):
    channel, client = link
    emit = await missing_ack(channel, client)
    if delay:
        asyncio.get_running_loop().call_soon(emit, b"\x00")
    else:
        emit(b"\x00")
    assert await channel.recover()
    # 下一次开始包没有自己的通知，不能进入数据包阶段。
    with pytest.raises(TimeoutError):
        await channel.upload(b"new", 2, DownloadProgress())
    assert client.write_gatt_char.await_count == 3
    assert client.write_gatt_char.await_args.args[1] == start_packet(2, 3)


@pytest.mark.parametrize("replies", [[], [b""], [b"\x00\x00"], [b"\x03"], [b"\x01", b"\x00"]])
async def test_uncertain_ack_cannot_restore_original_link(link, replies):
    channel, client = link
    emit = await missing_ack(channel, client)
    for reply in replies:
        emit(reply)
    assert not await channel.recover()
    with pytest.raises(DownloadError):
        await channel.upload(b"retry", 1, DownloadProgress())
    assert client.write_gatt_char.await_count == 2


async def test_queued_duplicate_ack_prevents_local_recovery(link):
    channel, client = link
    emit = await missing_ack(channel, client)
    emit(b"\x00")

    asyncio.get_running_loop().call_soon(emit, b"\x00")
    assert not await channel.recover()
    assert not await channel.recover()
    assert client.write_gatt_char.await_count == 2


@pytest.mark.parametrize("stall", [False, True])
async def test_incomplete_write_never_recovers_even_with_notification(link, stall):
    channel, client = link

    async def incomplete(*args, **kwargs):
        client.emit_status(b"\x00")
        if stall:
            await asyncio.Event().wait()
        raise OSError("write failed")

    client.write_gatt_char.side_effect = incomplete
    with pytest.raises(TimeoutError if stall else OSError):
        await channel.upload(b"pass", 1, DownloadProgress())
    assert not await channel.recover()
    assert client.write_gatt_char.await_count == 2


async def test_disconnect_while_collecting_old_ack(link):
    channel, client = link
    await missing_ack(channel, client)
    task = asyncio.create_task(channel.recover())
    await asyncio.sleep(0)
    await client.disconnect()
    assert not await task
    assert client.write_gatt_char.await_count == 2


async def test_repeated_open_does_not_write_mode_again_or_clear_old_packet(link):
    channel, client = link
    await channel.open()
    client.start_notify.assert_awaited_once()
    client.write_gatt_char.assert_awaited_once_with(WRITE_UUID, DOWNLOAD_MODE, response=True)
    emit = await missing_ack(channel, client)
    await channel.open()
    with pytest.raises(DownloadError):
        await channel.upload(b"new", 2, DownloadProgress())
    emit(b"\x02")
    assert await channel.recover()
    client.start_notify.assert_awaited_once()
    assert client.write_gatt_char.await_count == 2
