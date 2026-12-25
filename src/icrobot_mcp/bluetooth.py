"""BLE 适配层。标准输出由 MCP 通信独占，调试信息应写入日志。"""

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Final, Protocol

from .enums import BackendMode, DeviceStatus


# 扫描依据是设备广播的服务 UUID，连接后才能读取的特征 UUID 不参与筛选。
TARGET_SERVICE_UUID: Final = "0000fff0-0000-1000-8000-00805f9b34fb"
WRITE_UUID: Final = "0000fff4-0000-1000-8000-00805f9b34fb"
STATUS_UUID: Final = "0000fff2-0000-1000-8000-00805f9b34fb"
DOWNLOAD_MODE: Final = b"\xcc\x02"
NotifyCallback = Callable[[Any, bytearray], None]


@dataclass
class Discovery:
    """一台设备的广播信息。native 保留底层设备对象，仅供本地建立连接。"""

    device_id: str
    name: str | None
    rssi: int | None
    service_uuids: list[str]
    native: Any

    @property
    def advertises_target_service(self) -> bool:
        """广播可以含多个服务，任一完整 UUID 匹配即可。"""
        return any(uuid.lower() == TARGET_SERVICE_UUID for uuid in self.service_uuids)


class Client(Protocol):
    @property
    def is_connected(self) -> bool: ...
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def start_notify(self, char_specifier: str, callback: NotifyCallback) -> None: ...
    async def write_gatt_char(self, char_specifier: str, data: bytes, *, response: bool) -> None: ...


class Backend(Protocol):
    mode: BackendMode
    async def discover(self, timeout: float) -> list[Discovery]: ...
    def client(self, device: Discovery, callback: Callable[[Client], None], timeout: float) -> Client: ...


class BleakBackend:
    mode = BackendMode.REAL

    async def discover(self, timeout: float) -> list[Discovery]:
        from bleak import BleakScanner

        found = await BleakScanner.discover(
            timeout=timeout,
            return_adv=True,
            service_uuids=[TARGET_SERVICE_UUID],
        )
        return [
            Discovery(
                device_id=device.address,
                name=adv.local_name or device.name,
                rssi=adv.rssi,
                service_uuids=list(adv.service_uuids or []),
                native=device,
            )
            for device, adv in found.values()
        ]

    def client(self, device: Discovery, callback: Callable[[Client], None], timeout: float) -> Client:
        from bleak import BleakClient

        # 复用扫描得到的 BLEDevice，避免按地址连接时触发一次额外扫描。
        return BleakClient(device.native, disconnected_callback=callback, timeout=timeout)


class MockClient:
    """模拟特征订阅和分包顺序，不保存程序内容，也不代替固件校验 CRC。"""

    def __init__(self, callback: Callable[[Client], None]):
        self._connected = False
        self.callback = callback
        self._notify: NotifyCallback | None = None
        self._phase = "idle"

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        self._notify = None
        self._phase = "idle"
        self.callback(self)

    async def start_notify(self, char_specifier: str, callback: NotifyCallback) -> None:
        if not self._connected:
            raise ConnectionError("模拟设备尚未连接。")
        if char_specifier != STATUS_UUID:
            raise ValueError("请订阅 FFF2 状态特征。")
        self._notify = callback

    def emit_status(self, data: bytes) -> None:
        """模拟 FFF2 通知。测试可覆盖此方法以模拟设备拒绝或无回传。"""
        if self._connected and self._notify is not None:
            self._notify(SimpleNamespace(uuid=STATUS_UUID), bytearray(data))

    async def write_gatt_char(self, char_specifier: str, data: bytes, *, response: bool) -> None:
        if not self._connected:
            raise ConnectionError("模拟设备尚未连接。")
        if char_specifier != WRITE_UUID or not response:
            raise ValueError("请使用带响应的写入方式发送至 FFF4。")
        if self._notify is None:
            raise RuntimeError("进入下载模式前需先订阅 FFF2。")

        if data == DOWNLOAD_MODE:
            if self._phase == "idle":
                self._phase = "ready"
            return  # 没有 FFF2 回执；重复切换也不能用来重置传输。
        elif data.startswith(b"\xbb\x01") and self._phase != "idle":
            # 已进入下载模式时，新程序的开始包建立新的传输，不续传旧程序。
            self._phase = "started"
        elif data.startswith(b"\xaa\x02") and self._phase in ("started", "receiving"):
            self._phase = "receiving"
        elif data.startswith(b"\xbb\x02") and self._phase == "receiving":
            self._phase = "ready"
        else:
            raise ValueError("模拟设备收到未知指令或分包顺序错误。")
        # 每个下载包都回执，通知可能早于 write_gatt_char 返回。
        self.emit_status(bytes([DeviceStatus.SUCCESS]))


class MockBackend:
    """仅在显式选择模拟模式时使用。真实蓝牙失败时保留原始失败状态。"""

    mode = BackendMode.MOCK

    async def discover(self, timeout: float) -> list[Discovery]:
        return [
            Discovery("mock:icrobot:01", "SIMULATED-ICRobot-01", -45, [TARGET_SERVICE_UUID], None),
            Discovery("mock:icrobot:02", "SIMULATED-ICRobot-02", -65, [TARGET_SERVICE_UUID], None),
        ]

    def client(self, device: Discovery, callback: Callable[[Client], None], timeout: float) -> Client:
        return MockClient(callback)
