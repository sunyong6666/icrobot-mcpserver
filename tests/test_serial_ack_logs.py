"""模拟上传回执前后混入固件日志，不打开真实串口。"""

from unittest.mock import AsyncMock, Mock

import pytest

from icrobot_mcp.serial_transport import MockSerialClient, SerialDownloadChannel
from icrobot_mcp.transfer import DownloadError, DownloadProgress


@pytest.fixture
async def link():
    client = MockSerialClient(Mock())
    await client.connect()
    channel = SerialDownloadChannel(client)
    await channel.open()
    try:
        yield client, channel, DownloadProgress()
    finally:
        await client.disconnect()


@pytest.mark.parametrize("log", [b"[INFO]: uploaded\r\n", b"[DEBUG]message\r\n"])
@pytest.mark.parametrize("order", ["before", "separate", "after"])
async def test_log_near_upload_ack(link, log, order):
    client, channel, progress = link
    ack = b"{[0]}\r\n"
    chunks = {"before": [log + ack], "separate": [log, ack], "after": [ack + log]}[order]
    client.read = AsyncMock(side_effect=chunks)
    await channel.upload(b"pass", 1, progress)
    assert client.read.await_count == len(chunks)
    assert progress.bytes_sent == 4 and progress.packets_sent == 1


async def test_log_cannot_mask_rejected_upload(link):
    client, channel, progress = link
    client.read = AsyncMock(side_effect=[b"[DEBUG]message [0]\r\n", b"[1]\r\n"])
    with pytest.raises(DownloadError) as err:
        await channel.upload(b"pass", 1, progress)
    assert err.value.code == "SERIAL_REJECTED"
    assert progress.bytes_sent == progress.packets_sent == 0


async def test_log_alone_never_confirms_upload(link):
    client, channel, progress = link
    client.read = AsyncMock(side_effect=[b"[INFO]: uploaded {[0]}\r\n", TimeoutError()])
    with pytest.raises(TimeoutError):
        await channel.upload(b"pass", 1, progress)
    assert progress.bytes_sent == progress.packets_sent == 0
