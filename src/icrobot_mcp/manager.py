"""统一管理串口和 BLE 的扫描缓存、连接状态、程序下载和超时清理。"""

import asyncio
import logging
import math
import time
from typing import Literal
from uuid import uuid4

from .bluetooth import TARGET_SERVICE_UUID, Backend, Client, Discovery
from .download import DownloadChannel
from .serial_transport import (
    TARGET_VID, MockSerialBackend, SerialBackend, SerialClient, SerialDownloadChannel, SerialPort, SerialReplyError,
)
from .transfer import Channel, DownloadError, DownloadProgress, encode_program, validate_slot
from .enums import (
    BackendMode, ConnectionStage, ConnectionState, DeviceStatus,
    DownloadStage, ErrorCode, Transport,
)
from .schemas import (
    ConnectionsResult, ConnectResult, DeviceSnapshot, DisconnectResult, DownloadResult,
    ScannedDevice, ScannedPort, ScanResult, SerialScanResult, StatusResult, ToolResult,
)


logger = logging.getLogger(__name__)

class ConnectionManager:
    """扫描、连接、下载和断开共用一把锁，状态查询无需等待下载完成。"""

    CACHE_TTL = 120.0
    CLEANUP_TIMEOUT = 5.0
    VERIFY_DELAY = 0.5

    def __init__(self, backend: Backend, serial_backend: SerialBackend | MockSerialBackend | None = None):
        self.instance_id = uuid4().hex
        self.backend = backend
        if serial_backend is None:
            serial_backend = MockSerialBackend() if backend.mode == BackendMode.MOCK else SerialBackend()
        if serial_backend.mode != backend.mode:
            raise ValueError("串口和蓝牙必须同时使用真机或模拟模式。")
        self.serial_backend = serial_backend
        self._serial_cache: dict[str, tuple[SerialPort, float]] = {}
        self._lock = asyncio.Lock()
        self._cache: dict[str, tuple[Discovery, float]] = {}
        self._clients: dict[str, Client | SerialClient] = {}
        self._records: dict[str, DeviceSnapshot] = {}
        self._channel: Channel | None = None  # 只允许一台活动设备。
        self._closed = False
        self._verify_since: float | None = None

    def _error(self, code: ErrorCode, message: str, retryable: bool = False) -> ToolResult:
        return {
            "mode": self.backend.mode, "instance_id": self.instance_id, "ok": False,
            "error": {"code": code, "message": message, "retryable": retryable},
        }

    @staticmethod
    def _valid_timeout(value: float, upper: float) -> bool:
        return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and 1 <= value <= upper

    @staticmethod
    def _classify(exc: Exception, operation: Literal["SCAN", "CONNECT"]) -> tuple[ErrorCode, str, bool]:
        if isinstance(exc, TimeoutError):
            code = ErrorCode.SCAN_TIMEOUT if operation == "SCAN" else ErrorCode.CONNECT_TIMEOUT
            return code, "操作超时；请检查设备和蓝牙状态。", True
        if isinstance(exc, PermissionError):
            return ErrorCode.PERMISSION_DENIED, "系统拒绝蓝牙访问，请检查权限。", False
        # Bleak 会在蓝牙不可用时提供具体原因，优先识别权限不足。
        reason = getattr(exc, "reason", None)
        reason_name = getattr(reason, "name", str(reason)).upper()
        if "DENIED" in reason_name or "PERMISSION" in reason_name:
            return ErrorCode.PERMISSION_DENIED, "系统拒绝蓝牙访问，请检查权限。", False
        if "BluetoothNotAvailable" in type(exc).__name__:
            return ErrorCode.BLUETOOTH_UNAVAILABLE, "蓝牙不可用，请检查适配器、电源和系统权限。", True
        if "DeviceNotFound" in type(exc).__name__:
            return ErrorCode.DEVICE_NOT_FOUND, "设备未找到，请重新扫描。", True
        code = ErrorCode.SCAN_FAILED if operation == "SCAN" else ErrorCode.CONNECT_FAILED
        return code, "蓝牙操作失败，请检查设备、适配器及其他连接程序。", True

    def _set_state(self, device_id: str, state: ConnectionState) -> None:
        self._records[device_id]["state"] = state
        if state != ConnectionState.BUSY:
            self._verify_since = None

    def _connection_lost(self, device_id: str, client: Client | SerialClient) -> None:
        # 只清理当前连接，防止重连后旧客户端的延迟回调影响新下载。
        if self._clients.get(device_id) is not client:
            return
        if self._channel is not None:
            self._channel.connection_lost()
            self._channel = None
        del self._clients[device_id]
        self._set_state(device_id, ConnectionState.DISCONNECTED)

    def _refresh(self) -> None:
        for device_id, client in list(self._clients.items()):
            record = self._records[device_id]
            if self._channel is None:
                continue
            if record["transport"] == Transport.SERIAL:
                if not client.is_connected:
                    self._connection_lost(device_id, client)
                continue

            # BLE 断开回调立即生效。轮询时必须得到相隔一段时间的两次明确否定；
            # 驱动异常只能说明状态不明，不能据此丢掉原句柄或放开连接名额。
            try:
                online = client.is_connected
            except Exception:
                online = None
            if online:
                if record["state"] == ConnectionState.BUSY:
                    self._set_state(device_id, ConnectionState.CONNECTED)
            elif online is None:
                self._verify_since = None
                self._set_state(device_id, ConnectionState.BUSY)
            elif self._verify_since is None:
                self._verify_since = time.monotonic()
                self._set_state(device_id, ConnectionState.BUSY)
            elif time.monotonic() - self._verify_since >= self.VERIFY_DELAY:
                self._connection_lost(device_id, client)

    def _snapshot(self, device_id: str, *, querying: bool = False) -> DeviceSnapshot:
        device = self._records[device_id].copy()
        if querying and self._lock.locked() and device_id in self._clients:
            device["state"] = ConnectionState.BUSY
        return device

    async def scan_devices(self, timeout: float = 5.0, name_contains: str | None = None) -> ScanResult:
        """仅缓存本次扫描中服务 UUID 和可选名称条件都匹配的设备。"""
        if not self._valid_timeout(timeout, 30):
            return ScanResult(**self._error(ErrorCode.INVALID_ARGUMENT, "扫描 timeout 必须在 1–30 秒之间。"))
        if name_contains is not None and (not isinstance(name_contains, str) or len(name_contains) > 128):
            return ScanResult(**self._error(ErrorCode.INVALID_ARGUMENT, "name_contains 必须为不超过 128 字符的字符串。"))
        async with self._lock:
            if self._closed:
                return ScanResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            return await self._scan_ble(timeout, name_contains)

    async def _scan_ble(self, timeout: float = 5.0, name_contains: str | None = None) -> ScanResult:
        # 开始新扫描即清空旧列表，防止扫描失败后仍能用旧记录发起连接。
        self._cache.clear()
        try:
            found = await asyncio.wait_for(self.backend.discover(timeout), timeout + 5)
        except Exception as exc:
            return ScanResult(**self._error(*self._classify(exc, "SCAN")))
        self._refresh()
        now = time.monotonic()
        name_filter = (name_contains or "").casefold()
        devices: list[ScannedDevice] = []
        for device in found:
            # 入缓存前统一校验，避免不同平台或模拟后端忽略扫描条件。
            if not device.advertises_target_service:
                continue
            if name_filter and name_filter not in (device.name or "").casefold():
                continue
            self._cache[device.device_id] = (device, now)
            devices.append({
                "device_id": device.device_id, "transport": Transport.BLE,
                "name": device.name,
                "rssi": device.rssi,
                "service_uuids": device.service_uuids,
                "connected": device.device_id in self._clients,
            })
        # 信号强的排在前面，缺少 RSSI 的排在最后。信号相同时按 ID 稳定排序。
        devices.sort(key=lambda d: (d["rssi"] is None, -(d["rssi"] or 0), d["device_id"]))
        if devices:
            message = f"找到 {len(devices)} 台符合条件的设备，请核对设备标识。"
        else:
            message = f"未找到匹配设备。请确认设备广播了服务 UUID {TARGET_SERVICE_UUID}。"
            if name_filter:
                message += "也可以清空名称筛选条件后重新扫描。"
        return ScanResult(
            mode=self.backend.mode, instance_id=self.instance_id, ok=True, devices=devices, count=len(devices),
            cache_ttl_seconds=self.CACHE_TTL, message=message,
        )

    async def list_serial_ports(self) -> SerialScanResult:
        """枚举不打开端口；两种通道的扫描缓存互不覆盖。"""
        async with self._lock:
            if self._closed:
                return SerialScanResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            return await self._scan_serial()

    async def _scan_serial(self) -> SerialScanResult:
        self._serial_cache.clear()
        try:
            ports = await asyncio.wait_for(self.serial_backend.discover(), timeout=5)
        except Exception as exc:
            return SerialScanResult(**self._error(*self._serial_error(exc, "SCAN")))
        self._refresh()
        now = time.monotonic()
        devices: list[ScannedPort] = []
        for item in sorted(ports, key=lambda p: p.port):
            if item.vid != TARGET_VID or not item.port or item.device_id in self._serial_cache:
                continue
            self._serial_cache[item.device_id] = (item, now)
            devices.append(ScannedPort(
                device_id=item.device_id, transport=Transport.SERIAL, name=item.name, port=item.port,
                vid=f"{item.vid:04X}", pid=f"{item.pid:04X}" if item.pid is not None else None,
                serial_number=item.serial_number, connected=item.device_id in self._clients,
            ))
        return SerialScanResult(
            mode=self.backend.mode, instance_id=self.instance_id, ok=True, devices=devices, count=len(devices),
            cache_ttl_seconds=self.CACHE_TTL, message=f"找到 {len(devices)} 个 VID 为 {TARGET_VID:04X} 的串口。",
        )

    @staticmethod
    def _serial_error(exc: Exception, operation: Literal["SCAN", "CONNECT"]) -> tuple[ErrorCode, str, bool]:
        if isinstance(exc, DownloadError):
            return exc.code, str(exc), False
        if isinstance(exc, TimeoutError):
            code = ErrorCode.SCAN_TIMEOUT if operation == "SCAN" else ErrorCode.CONNECT_TIMEOUT
            return code, "串口操作超时，请检查数据线、设备供电和文件模式回执。", True
        if isinstance(exc, PermissionError):
            return ErrorCode.PERMISSION_DENIED, "无法访问串口，请检查权限和端口占用。", False
        if isinstance(exc, FileNotFoundError):
            return ErrorCode.DEVICE_NOT_FOUND, "串口设备已变化，请重新扫描。", True
        if operation == "SCAN":
            return ErrorCode.SCAN_FAILED, "串口枚举失败，请检查系统驱动。", True
        return ErrorCode.CONNECT_FAILED, "打开串口失败，请检查连接、驱动及端口占用。", True

    async def _cleanup(self, client: Client | SerialClient) -> bool:
        try:
            await asyncio.wait_for(client.disconnect(), self.CLEANUP_TIMEOUT)
        except Exception:
            # 不能因清理异常后的一次否定读数就声称成功。
            return False
        try:
            return not client.is_connected
        except Exception:
            return False

    async def connect_auto(self) -> ConnectResult:
        """在同一把锁内完成选路和连接；只有成功的空扫描才允许降级。"""
        async with self._lock:
            if self._closed:
                return ConnectResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            self._refresh()
            if self._clients:
                current = next(iter(self._clients))
                return self._reuse(current)
            for transport, scan in ((Transport.SERIAL, self._scan_serial), (Transport.BLE, self._scan_ble)):
                result = await scan()
                if not result["ok"]:
                    return ConnectResult(
                        mode=self.backend.mode, instance_id=self.instance_id, ok=False, transport=transport, error=result["error"])
                devices = result["devices"]
                if len(devices) > 1:
                    return ConnectResult(
                        **self._error(ErrorCode.MULTIPLE_DEVICES, "找到多个候选，请选择要连接的设备。"),
                        transport=transport, candidates=devices)
                if devices:
                    return await self._connect(devices[0]["device_id"], transport, 15.0)
            return ConnectResult(
                **self._error(ErrorCode.NO_DEVICES, "未发现串口或蓝牙设备。请问要使用 USB 串口还是蓝牙连接？"),
                candidates=[])

    async def connect_device(self, device_id: str, timeout: float = 15.0) -> ConnectResult:
        if not self._valid_timeout(timeout, 60) or not isinstance(device_id, str) or not device_id:
            return ConnectResult(**self._error(
                ErrorCode.INVALID_ARGUMENT, "需要扫描返回的 device_id，timeout 为 1–60 秒。"))
        async with self._lock:
            return await self._connect(device_id, Transport.BLE, timeout)

    async def connect_serial(self, port: str, timeout: float = 15.0) -> ConnectResult:
        if not self._valid_timeout(timeout, 60) or not isinstance(port, str) or not port.strip():
            return ConnectResult(**self._error(
                ErrorCode.INVALID_ARGUMENT, "需要串口列表中的 port，timeout 为 1–60 秒。"))
        async with self._lock:
            return await self._connect(f"serial:{port}", Transport.SERIAL, timeout)

    def _reuse(self, device_id: str) -> ConnectResult:
        record = self._snapshot(device_id)
        if record["state"] != ConnectionState.CONNECTED:
            return ConnectResult(**self._error(ErrorCode.BUSY, "设备忙，请稍后重试。", True), device=record)
        return ConnectResult(mode=self.backend.mode, instance_id=self.instance_id, ok=True,
                             already_connected=True, device=record)

    async def _connect(
        self, device_id: str, transport: Transport, timeout: float,
    ) -> ConnectResult:
        """调用者持锁。连接时选定一次协议通道，下载阶段不再重新选择设备。"""
        if self._closed:
            return ConnectResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
        self._refresh()
        if device_id in self._clients and self._records[device_id]["transport"] == transport:
            return self._reuse(device_id)
        if self._clients:
            return ConnectResult(**self._error(
                ErrorCode.CONNECTION_LIMIT, "串口和蓝牙共用一个连接名额；请先断开当前设备。"))
        serial = transport == Transport.SERIAL
        entry = (self._serial_cache if serial else self._cache).get(device_id)
        if entry is None or time.monotonic() - entry[1] > self.CACHE_TTL:
            return ConnectResult(**self._error(
                ErrorCode.SCAN_REQUIRED, "设备不在有效扫描列表中，请重新扫描并选择。", True))
        device = entry[0]
        self._records[device_id] = DeviceSnapshot(
            device_id=device_id, transport=transport, state=ConnectionState.BUSY)

        def disconnected(client: Client | SerialClient) -> None:
            self._connection_lost(device_id, client)

        client = None
        stage = ConnectionStage.CONNECT
        try:
            if isinstance(device, SerialPort):
                client = self.serial_backend.client(device, disconnected, timeout)
                channel = SerialDownloadChannel(client)
            else:
                client = self.backend.client(device, disconnected, timeout)
                channel = DownloadChannel(client)
                message = "BLE 已连接，已订阅 FFF2 并发出切换下载模式指令。"
            self._clients[device_id] = client
            async with asyncio.timeout(timeout):
                await client.connect()
                stage = ConnectionStage.DOWNLOAD_MODE
                await channel.open()
                if not client.is_connected or self._clients.get(device_id) is not client:
                    raise ConnectionError("切换下载模式时连接已断开。")
            self._channel = channel
            if isinstance(channel, SerialDownloadChannel):
                message = ("串口已连接，收到持续上报，可尝试下载。"
                           if channel.mode_via_telemetry else "串口已连接，设备已确认文件下载模式。")
            self._set_state(device_id, ConnectionState.CONNECTED)
            return ConnectResult(
                mode=self.backend.mode, instance_id=self.instance_id, ok=True, already_connected=False,
                device=self._snapshot(device_id), message=message)
        except (Exception, asyncio.CancelledError) as exc:
            cleaned = client is None or await self._cleanup(client)
            if cleaned:
                self._clients.pop(device_id, None)
            elif client is not None:
                self._clients[device_id] = client
            self._set_state(device_id, ConnectionState.DISCONNECTED if cleaned else ConnectionState.BUSY)
            if isinstance(exc, asyncio.CancelledError):
                raise
            error = self._serial_error(exc, "CONNECT") if serial else self._classify(exc, "CONNECT")
            if stage == ConnectionStage.DOWNLOAD_MODE and error[0] == ErrorCode.CONNECT_FAILED:
                message = "串口切换文件模式失败。" if serial else "请检查设备是否支持 FFF2 通知和 FFF4 写入。"
                error = (ErrorCode.DOWNLOAD_MODE_FAILED, message, False)
            if serial and stage == ConnectionStage.DOWNLOAD_MODE and error[0] in (
                ErrorCode.CONNECT_TIMEOUT, ErrorCode.DOWNLOAD_MODE_FAILED,
            ):
                if error[0] != ErrorCode.CONNECT_TIMEOUT:
                    message = error[1] + "未上传程序。"
                elif isinstance(channel, SerialDownloadChannel) and channel.waiting_for_power:
                    message = "串口持续提示「等待1上电」，未上传程序。请确认机器人主机已开机并完成启动后重试。"
                else:
                    message = "串口等待下载就绪超时，未上传程序。请检查 USB 连接后重试。"
                error = (error[0], message, False)
            return ConnectResult(**self._error(*error), stage=stage, cleanup_complete=cleaned,
                                 device=self._snapshot(device_id))

    async def download_program(
        self, program: str, slot: int = 1, timeout: float = 30.0,
        expected_device_id: str | None = None,
    ) -> DownloadResult:
        """向当前唯一连接下载程序。只统计已收到成功回执的数据包。"""
        if not self._valid_timeout(timeout, 300):
            return DownloadResult(**self._error(ErrorCode.INVALID_ARGUMENT, "下载 timeout 必须在 1–300 秒之间。"))
        try:
            data = encode_program(program)
            validate_slot(slot)
            if expected_device_id is not None and (not isinstance(expected_device_id, str) or not expected_device_id):
                raise ValueError("expected_device_id 必须是完整非空的设备 ID。")
        except ValueError as exc:
            return DownloadResult(**self._error(ErrorCode.INVALID_ARGUMENT, str(exc)))

        # 不排队执行覆盖写入，避免等待期间发生设备切换、重复下载。
        if self._lock.locked():
            return DownloadResult(**self._error(ErrorCode.BUSY, "设备正在执行其他操作，本次下载未开始。"))
        async with self._lock:
            if self._closed:
                return DownloadResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            self._refresh()
            if not self._clients:
                return DownloadResult(**self._error(ErrorCode.NOT_CONNECTED, "当前实例没有可用连接，请核对目标设备及服务实例。"))
            device_id = next(iter(self._clients))
            if expected_device_id is not None and expected_device_id != device_id:
                return DownloadResult(**self._error(
                    ErrorCode.TARGET_MISMATCH, "当前连接已变化，未写入程序。请重新核对目标设备。"))
            transport = self._records[device_id]["transport"]
            channel = self._channel
            if channel is None or self._records[device_id]["state"] != ConnectionState.CONNECTED:
                return DownloadResult(**self._error(ErrorCode.BUSY, "设备忙，请稍后重试。", True),
                                      device=self._snapshot(device_id))

            progress = DownloadProgress()
            try:
                async with asyncio.timeout(timeout):
                    await channel.upload(data, slot, progress)
                return DownloadResult(
                    mode=self.backend.mode, instance_id=self.instance_id, ok=True, device_id=device_id,
                    slot=slot, transport=transport, bytes_sent=progress.bytes_sent, packets_sent=progress.packets_sent,
                    device=self._snapshot(device_id), device_status=DeviceStatus.SUCCESS,
                    message="设备已确认程序下载成功。")
            except Exception as exc:
                self._refresh()
                if isinstance(exc, DownloadError):
                    failure = exc
                elif device_id not in self._clients:
                    failure = DownloadError(ErrorCode.CONNECTION_LOST, "设备连接已断开。")
                elif isinstance(exc, TimeoutError):
                    failure = DownloadError(ErrorCode.DOWNLOAD_TIMEOUT, "等待设备确认超时。")
                else:
                    failure = DownloadError(ErrorCode.DOWNLOAD_WRITE_FAILED, "向设备写入命令失败。")
                message = str(failure)
                if failure.code in (ErrorCode.DOWNLOAD_TIMEOUT, ErrorCode.INVALID_STATUS,
                                    ErrorCode.DEVICE_DOWNLOAD_TIMEOUT):
                    message = "下载失败，未收到有效确认。若机器人正在运行程序，请先手动停止。"
                result = DownloadResult(
                    **self._error(failure.code, message, True), device_id=device_id, slot=slot,
                    device=self._snapshot(device_id), transport=transport, bytes_sent=progress.bytes_sent,
                    packets_sent=progress.packets_sent, stage=progress.stage, device_status=failure.status)
                if isinstance(exc, SerialReplyError):
                    result["serial_reply_diagnostic"] = exc.diagnostic
                elif (isinstance(channel, SerialDownloadChannel) and progress.stage == DownloadStage.UPLOAD
                      and failure.code == ErrorCode.DOWNLOAD_TIMEOUT):
                    diagnostic = channel.upload_timeout_diagnostic
                    if diagnostic is not None:
                        result["serial_reply_diagnostic"] = diagnostic
                return result

    async def disconnect_device(self, device_id: str) -> DisconnectResult:
        async with self._lock:
            # 主动断开不要先用轮询清掉待核实的客户端。
            return await self._disconnect(device_id)

    async def _disconnect(self, device_id: str) -> DisconnectResult:
        if device_id not in self._records:
            return DisconnectResult(**self._error(ErrorCode.UNKNOWN_DEVICE, "本实例没有此设备的连接记录。"))
        client = self._clients.get(device_id)
        if client is None:
            return DisconnectResult(mode=self.backend.mode, instance_id=self.instance_id,
                                    ok=True, already_disconnected=True, device=self._snapshot(device_id))
        self._channel = None
        self._set_state(device_id, ConnectionState.BUSY)
        cleaned = await self._cleanup(client)
        if not cleaned and self._clients.get(device_id) is client:
            self._set_state(device_id, ConnectionState.BUSY)
            return DisconnectResult(
                **self._error(ErrorCode.DISCONNECT_FAILED, "无法确认断开，仍保留连接句柄，请重试。", True),
                device=self._snapshot(device_id))
        self._clients.pop(device_id, None)
        self._set_state(device_id, ConnectionState.DISCONNECTED)
        return DisconnectResult(mode=self.backend.mode, instance_id=self.instance_id,
                                ok=True, already_disconnected=False, device=self._snapshot(device_id))

    async def get_device_status(self, device_id: str) -> StatusResult:
        # 读取期间不挂起协程，在连接尚未完成时也能看到 busy 状态。
        self._refresh()
        if device_id not in self._records:
            return StatusResult(**self._error(ErrorCode.UNKNOWN_DEVICE, "本实例没有此设备的连接记录，无法判断设备是否离线。"))
        return StatusResult(mode=self.backend.mode, instance_id=self.instance_id, ok=True, device=self._snapshot(device_id, querying=True))

    async def list_connections(self) -> ConnectionsResult:
        self._refresh()
        device_id = next(iter(self._clients), None)
        current = self._snapshot(device_id, querying=True) if device_id else None
        return ConnectionsResult(
            mode=self.backend.mode, instance_id=self.instance_id, ok=True,
            device_id=device_id, transport=current["transport"] if current else None,
            state=current["state"] if current else ConnectionState.DISCONNECTED)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._channel = None
            for device_id, client in list(self._clients.items()):
                if await self._cleanup(client) or device_id not in self._clients:
                    self._clients.pop(device_id, None)
                    self._set_state(device_id, ConnectionState.DISCONNECTED)
                else:
                    self._set_state(device_id, ConnectionState.BUSY)
                    logger.warning("服务关闭时未能确认设备连接已断开。")
