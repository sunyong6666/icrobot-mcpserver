import asyncio
from unittest.mock import AsyncMock

import pytest

from icrobot_mcp.bluetooth import TARGET_SERVICE_UUID, Discovery, MockBackend, MockClient
from icrobot_mcp.manager import ConnectionManager


class TestBackend(MockBackend):
    __test__ = False

    def __init__(self):
        self.scan_error = None
        self.connect_error = None
        self.disconnect_fails = False
        self.connect_gate = None
        self.clients = []

    async def discover(self, timeout):
        if self.scan_error:
            raise self.scan_error
        return await super().discover(timeout)

    def client(self, device, callback, timeout):
        backend = self

        class TestClient(MockClient):
            async def connect(self):
                if backend.connect_gate is not None:
                    await backend.connect_gate.wait()
                if backend.connect_error:
                    # 模拟连接已部分建立后才发生的错误。
                    self._connected = True
                    raise backend.connect_error
                await super().connect()

            async def disconnect(self):
                if backend.disconnect_fails:
                    raise OSError("adapter error")
                await super().disconnect()

        client = TestClient(callback)
        self.clients.append(client)
        return client


@pytest.fixture
def backend():
    return TestBackend()


@pytest.fixture
def manager(backend):
    return ConnectionManager(backend)


async def first_id(manager):
    return (await manager.scan_devices())["devices"][0]["device_id"]


async def test_lifecycle(manager):
    device_id = await first_id(manager)
    result = await manager.connect_device(device_id)
    assert result["ok"] and result["mode"] == "mock"
    assert result["device"]["state"] == "connected"
    assert result["device"]["protocol_verified"] is False
    assert (await manager.list_connections())["connected_count"] == 1
    assert (await manager.disconnect_device(device_id))["ok"]
    status = await manager.get_device_status(device_id)
    assert status["device"]["connected"] is False
    assert status["device"]["disconnect_reason"] == "user_requested"


async def test_scan_filter(manager):
    result = await manager.scan_devices(name_contains="icrobot-02")
    assert result["count"] == 1
    assert result["devices"][0]["device_id"] == "mock:icrobot:02"
    assert (await manager.scan_devices(name_contains="no-match"))["devices"] == []


async def test_scan_only_caches_matching_services_and_names(manager, backend):
    # 模拟蓝牙后端返回混合结果，包括同名设备和仅有相似 UUID 的设备。
    other = "0000fff1-0000-1000-8000-00805f9b34fb"
    wrong_base = "0000fff0-0000-1000-8000-00805f9b34fc"
    backend.discover = AsyncMock(return_value=[
        Discovery("weak", "ICRobot", -80, [TARGET_SERVICE_UUID], None),
        Discovery("empty", "ICRobot", -30, [], None),
        Discovery("other", "ICRobot", -31, [other], None),
        Discovery("hidden", "Another", -32, [TARGET_SERVICE_UUID], None),
        Discovery("wrong-base", "ICRobot", -33, [wrong_base], None),
        Discovery("strong", "ICRobot", -40, [other, TARGET_SERVICE_UUID.upper()], None),
    ])

    result = await manager.scan_devices(name_contains="icrobot")
    assert result["ok"] and result["count"] == 2
    assert [d["device_id"] for d in result["devices"]] == ["strong", "weak"]
    for device_id in ("empty", "other", "hidden", "wrong-base"):
        assert (await manager.connect_device(device_id))["error"]["code"] == "SCAN_REQUIRED"
    assert not backend.clients
    assert (await manager.connect_device("strong"))["ok"]


async def test_rescan_without_target_service_revokes_previous_device(manager, backend):
    device_id = await first_id(manager)
    backend.discover = AsyncMock(return_value=[Discovery(device_id, "ICRobot", -40, [], None)])

    result = await manager.scan_devices()
    assert result["ok"] and result["count"] == 0 and result["devices"] == []
    assert (await manager.connect_device(device_id))["error"]["code"] == "SCAN_REQUIRED"
    assert not backend.clients


@pytest.mark.parametrize("timeout", [0, 31, float("nan"), float("inf"), True])
async def test_invalid_scan_timeout(manager, timeout):
    assert (await manager.scan_devices(timeout))["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize("timeout", [0, 61, float("nan"), True])
async def test_invalid_connect_timeout(manager, timeout):
    assert (await manager.connect_device("id", timeout))["error"]["code"] == "INVALID_ARGUMENT"


async def test_scan_required_and_expired(manager):
    assert (await manager.connect_device("unknown"))["error"]["code"] == "SCAN_REQUIRED"
    device_id = await first_id(manager)
    device, seen = manager._cache[device_id]
    manager._cache[device_id] = (device, seen - 121)
    assert (await manager.connect_device(device_id))["error"]["code"] == "SCAN_REQUIRED"


async def test_failed_scan_invalidates_cache(manager, backend):
    device_id = await first_id(manager)
    backend.scan_error = PermissionError()
    assert (await manager.scan_devices())["error"]["code"] == "PERMISSION_DENIED"
    assert (await manager.connect_device(device_id))["error"]["code"] == "SCAN_REQUIRED"


async def test_repeat_connect_and_single_device_limit(manager, backend):
    scan = await manager.scan_devices()
    one, two = [d["device_id"] for d in scan["devices"]]
    await manager.connect_device(one)
    assert (await manager.connect_device(one))["already_connected"]
    assert len(backend.clients) == 1
    assert (await manager.connect_device(two))["error"]["code"] == "CONNECTION_LIMIT"


async def test_timeout_cleans_partial_connection(manager, backend):
    device_id = await first_id(manager)
    backend.connect_error = TimeoutError()
    result = await manager.connect_device(device_id)
    assert result["error"]["code"] == "CONNECT_TIMEOUT"
    assert result["cleanup_complete"]
    assert (await manager.list_connections())["connected_count"] == 0


async def test_real_wait_for_deadline_cleans_connection(manager, backend):
    device_id = await first_id(manager)
    backend.connect_gate = asyncio.Event()
    result = await manager.connect_device(device_id, timeout=1)
    assert result["error"]["code"] == "CONNECT_TIMEOUT"
    assert result["cleanup_complete"]
    assert result["device"]["state"] == "disconnected"


async def test_failed_connect_cleanup_is_not_reported_disconnected(manager, backend):
    device_id = await first_id(manager)
    backend.connect_error = OSError("failed after partial connect")
    backend.disconnect_fails = True
    result = await manager.connect_device(device_id)
    assert result["cleanup_complete"] is False
    assert result["device"]["state"] == "disconnect_failed"
    assert (await manager.connect_device(device_id))["error"]["code"] == "DISCONNECT_REQUIRED"
    backend.disconnect_fails = False
    assert (await manager.disconnect_device(device_id))["ok"]


async def test_failed_disconnect_keeps_handle(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    backend.disconnect_fails = True
    result = await manager.disconnect_device(device_id)
    assert result["error"]["code"] == "DISCONNECT_FAILED"
    assert result["device"]["connected"]
    backend.disconnect_fails = False
    assert (await manager.disconnect_device(device_id))["ok"]


async def test_lost_connection(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    await backend.clients[-1].disconnect()
    status = await manager.get_device_status(device_id)
    assert status["device"]["disconnect_reason"] == "connection_lost"
    assert (await manager.list_connections())["connected_count"] == 0


async def test_status_detects_lost_connection_without_callback(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    backend.clients[-1]._connected = False
    verifying = (await manager.get_device_status(device_id))["device"]
    assert verifying["state"] == "verifying" and not verifying["download_ready"]
    assert (await manager.list_connections())["active_device_id"] == device_id
    manager._verify_since -= manager.VERIFY_DELAY
    assert (await manager.get_device_status(device_id))["device"]["state"] == "disconnected"


async def test_transient_negative_does_not_release_connection(manager, backend):
    device_id = await first_id(manager)
    initial = await manager.connect_device(device_id)
    client = backend.clients[-1]
    client._connected = False
    listing = await manager.list_connections()
    assert listing["active_device_id"] == device_id and listing["connected_count"] == 1
    assert listing["devices"][0]["state"] == "verifying"
    assert not listing["devices"][0]["download_ready"]
    manager.serial_backend.discover = AsyncMock()
    assert (await manager.connect_auto())["error"]["code"] == "CONNECTION_VERIFYING"
    assert (await manager.download_program("pass"))["error"]["code"] == "CONNECTION_VERIFYING"
    assert (await manager.recover_download(device_id, True))["error"]["code"] == "CONNECTION_VERIFYING"
    manager.serial_backend.discover.assert_not_awaited()
    client._connected = True
    status = await manager.get_device_status(device_id)
    assert status["instance_id"] == initial["instance_id"]
    assert status["device"]["state"] == "connected" and status["device"]["download_ready"]
    assert manager._clients[device_id] is client and (await manager.download_program("pass"))["ok"]


async def test_explicit_disconnect_can_release_suspect_client(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    client = backend.clients[-1]
    client._connected = False
    client.disconnect = AsyncMock(wraps=client.disconnect)
    assert (await manager.get_device_status(device_id))["device"]["state"] == "verifying"
    manager._verify_since -= manager.VERIFY_DELAY
    result = await manager.disconnect_device(device_id)
    client.disconnect.assert_awaited_once()
    assert result["ok"] and not result["already_disconnected"]
    assert result["device"]["disconnect_reason"] == "user_requested"


async def test_status_exception_is_not_confirmed_disconnect(manager, backend, monkeypatch):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    client = backend.clients[-1]

    def unreadable(_client):
        raise OSError("driver unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(type(client), "is_connected", property(unreadable))
        for _ in range(3):
            assert (await manager.get_device_status(device_id))["device"]["state"] == "verifying"
    await client.disconnect()
    assert (await manager.list_connections())["active_device_id"] is None


async def test_empty_instance_has_new_identifier_not_original_state(manager):
    device_id = await first_id(manager)
    active = await manager.connect_device(device_id)
    other = ConnectionManager(MockBackend())
    listing = await other.list_connections()
    assert not listing["devices"] and listing["instance_id"] != active["instance_id"]
    status = await other.get_device_status(device_id)
    assert status["instance_id"] == listing["instance_id"] and status["error"]["code"] == "UNKNOWN_DEVICE"
    assert (await manager.list_connections())["active_device_id"] == device_id
    await manager.close()


async def test_old_callback_does_not_remove_new_connection(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    old = backend.clients[-1]
    await manager.disconnect_device(device_id)
    await manager.connect_device(device_id)
    old.callback(old)
    assert (await manager.get_device_status(device_id))["device"]["connected"]


async def test_status_visible_during_connect_and_cancel_cleanup(manager, backend):
    device_id = await first_id(manager)
    backend.connect_gate = asyncio.Event()
    task = asyncio.create_task(manager.connect_device(device_id))
    await asyncio.sleep(0)
    status = await manager.get_device_status(device_id)
    assert status["device"]["state"] == "connecting"
    assert (await manager.list_connections())["connected_count"] == 0
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await manager.list_connections())["connected_count"] == 0
    assert (await manager.get_device_status(device_id))["device"]["state"] == "disconnected"


async def test_unknown_and_idempotent_disconnect(manager):
    assert (await manager.get_device_status("unknown"))["error"]["code"] == "UNKNOWN_DEVICE"
    assert (await manager.disconnect_device("unknown"))["error"]["code"] == "UNKNOWN_DEVICE"
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    await manager.disconnect_device(device_id)
    assert (await manager.disconnect_device(device_id))["already_disconnected"]


async def test_shutdown(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    await manager.close()
    assert not backend.clients[-1].is_connected
    assert (await manager.scan_devices())["error"]["code"] == "SERVER_CLOSED"
    assert (await manager.connect_device(device_id))["error"]["code"] == "SERVER_CLOSED"


async def test_shutdown_failure_is_recorded(manager, backend):
    device_id = await first_id(manager)
    await manager.connect_device(device_id)
    backend.disconnect_fails = True
    await manager.close()
    assert (await manager.get_device_status(device_id))["device"]["state"] == "disconnect_failed"
    backend.disconnect_fails = False
    await manager.disconnect_device(device_id)


async def test_parallel_connects_only_create_one_client(manager, backend):
    device_id = await first_id(manager)
    results = await asyncio.gather(manager.connect_device(device_id), manager.connect_device(device_id))
    assert all(result["ok"] for result in results)
    assert len(backend.clients) == 1
