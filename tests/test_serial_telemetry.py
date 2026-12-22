"""用真机周期上报的 37 个整数模拟串口字节流，不打开硬件。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from icrobot_mcp.serial_transport import MockSerialClient, SerialDownloadChannel
from icrobot_mcp.transfer import DownloadError, DownloadProgress


REPORT = (
    b"[1, 1, 1, 42, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, "
    b"0, 0, 0, 0, 0, 228, 100, 0, 0, 0, 0, 0]\r\n"
)
ACK = b"{[0]}\r\n"


@pytest.fixture
async def serial_link():
    client = MockSerialClient(Mock())
    await client.connect()
    try:
        yield client, SerialDownloadChannel(client), DownloadProgress()
    finally:
        await client.disconnect()


@pytest.mark.parametrize("chunks", [
    [REPORT, ACK],
    [REPORT + ACK + REPORT],
    [REPORT[:46], REPORT[46:] + ACK[:-1], ACK[-1:] + REPORT[:57], REPORT[57:]],
])
async def test_periodic_reports_around_mode_and_upload_ack(serial_link, chunks):
    client, channel, progress = serial_link
    client.read = AsyncMock(side_effect=[REPORT + b"[0]\r\n" + REPORT, *chunks])
    await channel.open()
    await channel.upload(b"pass", 1, progress)
    assert progress.bytes_sent == 4 and progress.packets_sent == 1


@pytest.mark.parametrize("phase", ["mode", "upload"])
async def test_periodic_reports_alone_never_confirm_a_command(serial_link, phase):
    client, channel, progress = serial_link
    if phase == "upload":
        await channel.open()
    client.read = AsyncMock(side_effect=[REPORT, REPORT, TimeoutError()])
    with pytest.raises(TimeoutError):
        if phase == "mode":
            await channel.open()
        else:
            await channel.upload(b"pass", 1, progress)
    assert progress.bytes_sent == progress.packets_sent == 0


async def test_continuous_reports_do_not_reset_timeout(serial_link):
    client, channel, progress = serial_link
    await channel.open()
    client.read = AsyncMock(return_value=REPORT)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(channel.upload(b"pass", 1, progress), timeout=0.03)
    assert not progress.bytes_sent and channel.can_attempt_recovery


@pytest.mark.parametrize("reply,code", [
    (REPORT + b"[1]\r\n", "SERIAL_REJECTED"),
    (ACK + REPORT + b"[1]\r\n", "INVALID_STATUS"),
    (REPORT + b"[0,0]\r\n" + ACK, "INVALID_STATUS"),
])
async def test_periodic_reports_cannot_hide_failed_or_conflicting_ack(serial_link, reply, code):
    client, channel, progress = serial_link
    await channel.open()
    client.read = AsyncMock(side_effect=[reply])
    with pytest.raises(DownloadError) as err:
        await channel.upload(b"pass", 1, progress)
    assert err.value.code == code and not progress.bytes_sent


async def test_recovery_ignores_reports_but_waits_for_new_mode_and_upload(serial_link):
    client, channel, progress = serial_link
    await channel.open()
    client.read = AsyncMock(side_effect=[
        TimeoutError(), REPORT + ACK, REPORT + b"[0]\r\n" + REPORT, REPORT, TimeoutError(), REPORT + ACK,
    ])
    with pytest.raises(TimeoutError):
        await channel.upload(b"old", 1, progress)
    assert await channel.recover(new_download=True)
    assert not progress.bytes_sent
    await channel.upload(b"new", 1, progress)
    assert progress.bytes_sent == 3 and client.read.await_count == 6
