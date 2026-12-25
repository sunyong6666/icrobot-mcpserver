"""用真机周期上报的 37 个整数模拟串口字节流，不打开硬件。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from icrobot_mcp import serial_transport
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


@pytest.fixture
def timed_reports(monkeypatch, serial_link):
    """独立模拟串口收包时钟，不影响 asyncio 的截止时间。"""
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(serial_transport, "time", clock)
    client, channel, progress = serial_link
    client.write = AsyncMock(wraps=client.write)

    def queue(*events):
        chunks = iter(events)

        async def read():
            event = next(chunks, None)
            if event is None:
                raise TimeoutError
            delay, chunk = event
            clock.now += delay
            return chunk

        client.read = read

    return client, channel, progress, queue


BURST = [(0.0, REPORT), (0.25, REPORT), (0.25, REPORT)]


@pytest.mark.parametrize("events", [
    [(0, REPORT * 12), (0.7, b"[INFO] [0]\r\n")],
    [*BURST, (0.5, REPORT), (0.25, REPORT)],
    [*BURST, (0.25, REPORT + b"[0]\r")],
    [(0.25, b"[DEBUG] " + REPORT)] * 5,
])
async def test_logs_stale_data_and_incomplete_status_do_not_enable_upload(timed_reports, events):
    client, channel, _, queue = timed_reports
    queue(*events)
    with pytest.raises(TimeoutError):
        await channel.open()
    assert not channel.mode_via_telemetry
    client.write.assert_awaited_once()


@pytest.mark.parametrize("tail,code", [
    (b"[1]\r\n", "DOWNLOAD_MODE_FAILED"),
    (b"[0,0]\r\n", "INVALID_STATUS"),
    (REPORT.replace(b"42", b"42.5"), "INVALID_STATUS"),
    (ACK + b"[1]\r\n", "INVALID_STATUS"),
])
async def test_entire_final_batch_checked_before_allowing_upload(timed_reports, tail, code):
    client, channel, _, queue = timed_reports
    queue(*BURST, (0.25, REPORT + tail))
    with pytest.raises(DownloadError) as err:
        await channel.open()
    assert err.value.code == code and not channel.mode_via_telemetry
    client.write.assert_awaited_once()


async def test_delayed_mode_ack_is_not_upload_ack(timed_reports):
    _, channel, progress, queue = timed_reports
    queue(*BURST, (0.25, REPORT + ACK[:2]), (0.01, ACK[2:]))
    await channel.open()
    assert not channel.mode_via_telemetry
    with pytest.raises(TimeoutError):
        await channel.upload(b"pass", 1, progress)
    assert not progress.bytes_sent


@pytest.mark.parametrize("ack", [True, False])
async def test_first_upload_after_telemetry_and_idle_sends_only_script(timed_reports, ack):
    client, channel, progress, queue = timed_reports
    queue(*BURST, (0.25, REPORT))
    await channel.open()
    assert channel.mode_via_telemetry
    serial_transport.time.now += 7.57
    queue((0.1, REPORT + (ACK if ack else b"")))
    if ack:
        await channel.upload(b"pass", 1, progress)
        assert progress.bytes_sent == 4
    else:
        with pytest.raises(TimeoutError):
            await channel.upload(b"pass", 1, progress)
        assert not progress.bytes_sent
    assert client.write.await_count == 2
    assert b'"command":"upload_script"' in client.write.await_args.args[0]


async def test_upload_ack_after_fragmented_reports_allows_direct_upload_after_idle(timed_reports):
    client, channel, progress, queue = timed_reports
    queue(*BURST, (0.2, REPORT[:8]), (0.05, REPORT[8:]), (2.45, REPORT + ACK))
    await channel.open()
    assert channel.mode_via_telemetry
    await channel.upload(b"pass", 1, progress)
    assert progress.bytes_sent == 4
    serial_transport.time.now += 3600
    queue((0.1, b"[1]\r\n"))
    next_progress = DownloadProgress()
    with pytest.raises(DownloadError) as err:
        await channel.upload(b"new", 1, next_progress)
    assert err.value.code == "SERIAL_REJECTED" and not next_progress.bytes_sent
    assert client.write.await_count == 3


async def test_recovery_needs_old_reply_then_fresh_reports_and_upload_ack(timed_reports):
    client, channel, progress, queue = timed_reports
    await channel.open()
    queue()
    with pytest.raises(TimeoutError):
        await channel.upload(b"old", 1, progress)
    queue(*BURST, (0.25, REPORT), (0.01, ACK), *BURST, (0.25, REPORT))
    assert await channel.recover(new_download=True)
    assert channel.mode_via_telemetry and not progress.bytes_sent
    queue((0.1, ACK))
    await channel.upload(b"new", 1, progress)
    assert progress.bytes_sent == 3 and client.write.await_count == 4
