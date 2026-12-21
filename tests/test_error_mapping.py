import pytest

from icrobot_mcp.manager import ConnectionManager


@pytest.mark.parametrize("operation", ["SCAN", "CONNECT"])
def test_error_mapping(operation):
    from bleak.exc import BleakBluetoothNotAvailableError, BleakBluetoothNotAvailableReason

    error = BleakBluetoothNotAvailableError(
        "disabled", BleakBluetoothNotAvailableReason.POWERED_OFF)
    assert ConnectionManager._classify(error, operation)[0] == "BLUETOOTH_UNAVAILABLE"
    denied = BleakBluetoothNotAvailableError(
        "denied", BleakBluetoothNotAvailableReason.DENIED_BY_USER)
    assert ConnectionManager._classify(denied, operation)[0] == "PERMISSION_DENIED"
