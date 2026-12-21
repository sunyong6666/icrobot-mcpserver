from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from icrobot_mcp.bluetooth import (
    DOWNLOAD_MODE,
    STATUS_UUID,
    TARGET_SERVICE_UUID,
    WRITE_UUID,
    BleakBackend,
    Discovery,
    MockClient,
)


async def test_scan_uses_advertisement_data_and_preserves_native_device():
    native = SimpleNamespace(address="device-id", name="fallback-name")
    adv = SimpleNamespace(local_name="advertised-name", rssi=-42, service_uuids=[TARGET_SERVICE_UUID])
    discover = AsyncMock(return_value={"device-id": (native, adv)})
    with patch("bleak.BleakScanner.discover", discover):
        result = await BleakBackend().discover(3)
    discover.assert_awaited_once_with(
        timeout=3, return_adv=True, service_uuids=["0000fff0-0000-1000-8000-00805f9b34fb"]
    )
    assert result[0].native is native
    assert result[0].name == "advertised-name"
    assert result[0].rssi == -42
    assert result[0].service_uuids == [TARGET_SERVICE_UUID]


def test_client_uses_scanned_native_device_not_implicit_scan():
    native = object()
    callback = Mock()
    device = Discovery("id", "name", -45, [TARGET_SERVICE_UUID], native)
    with patch("bleak.BleakClient") as constructor:
        result = BleakBackend().client(device, callback, 10)
    constructor.assert_called_once_with(native, disconnected_callback=callback, timeout=10)
    assert result is constructor.return_value


async def test_mock_notifies_each_packet_and_resets_on_disconnect():
    assert WRITE_UUID == "0000fff4-0000-1000-8000-00805f9b34fb"
    assert STATUS_UUID == "0000fff2-0000-1000-8000-00805f9b34fb"
    assert DOWNLOAD_MODE == b"\xcc\x02"
    client = MockClient(Mock())
    notify = Mock()
    await client.connect()
    await client.start_notify(STATUS_UUID, notify)
    await client.write_gatt_char(WRITE_UUID, DOWNLOAD_MODE, response=True)

    # 这里只验证特征、帧顺序和通知时机，不依赖长度和校验字段的编码。
    notify.assert_not_called()
    packets = (b"\xbb\x01", b"\xaa\x02a", b"\xaa\x02b", b"\xbb\x02")
    for count, packet in enumerate(packets, 1):
        await client.write_gatt_char(WRITE_UUID, packet, response=True)
        assert notify.call_count == count
        sender, status = notify.call_args.args
        assert sender.uuid == STATUS_UUID
        assert isinstance(status, bytearray) and status == b"\x00"

    await client.disconnect()
    await client.connect()
    client.emit_status(b"\x01")
    assert notify.call_count == len(packets)
    with pytest.raises(RuntimeError):
        await client.write_gatt_char(WRITE_UUID, DOWNLOAD_MODE, response=True)
    await client.start_notify(STATUS_UUID, notify)
    with pytest.raises(ValueError):
        await client.write_gatt_char(WRITE_UUID, b"\xbb\x01", response=True)


async def test_mock_rejects_invalid_characteristic_and_packet_sequence():
    client = MockClient(Mock())
    with pytest.raises(ConnectionError):
        await client.start_notify(STATUS_UUID, Mock())
    await client.connect()
    with pytest.raises(ValueError):
        await client.start_notify(WRITE_UUID, Mock())
    await client.start_notify(STATUS_UUID, Mock())
    with pytest.raises(ValueError):
        await client.write_gatt_char(STATUS_UUID, DOWNLOAD_MODE, response=True)
    with pytest.raises(ValueError):
        await client.write_gatt_char(WRITE_UUID, DOWNLOAD_MODE, response=False)
    await client.write_gatt_char(WRITE_UUID, DOWNLOAD_MODE, response=True)
    with pytest.raises(ValueError):
        await client.write_gatt_char(WRITE_UUID, b"\xaa\x02a", response=True)
    await client.write_gatt_char(WRITE_UUID, b"\xbb\x01", response=True)
    with pytest.raises(ValueError):
        await client.write_gatt_char(WRITE_UUID, b"\xbb\x02", response=True)
