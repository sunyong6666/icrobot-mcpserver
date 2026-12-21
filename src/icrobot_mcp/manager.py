"""管理 BLE 扫描缓存、连接状态、程序下载和超时清理。"""

import asyncio
import logging
import math
import time
from typing import Literal

from .bluetooth import TARGET_SERVICE_UUID, Backend, Client, Discovery
from .download import (
    CHUNK_SIZE,
    END_PACKET,
    DownloadChannel,
    DownloadError,
    data_packet,
    encode_program,
    start_packet,
)
from .enums import (
    ConnectionStage, ConnectionState, DeviceStatus, DisconnectReason, DownloadStage,
    DownloadState, ErrorCode,
)
from .schemas import (
    ConnectionsResult, ConnectResult, DeviceSnapshot, DisconnectResult, DownloadResult,
    ScannedDevice, ScanResult, StatusResult, ToolResult,
)


class ConnectionManager:
    """扫描、连接、下载和断开共用一把锁，状态查询无需等待下载完成。"""

    CACHE_TTL = 120.0
    CLEANUP_TIMEOUT = 5.0

    def __init__(self, backend: Backend):
        self.backend = backend
        self._lock = asyncio.Lock()
        self._cache: dict[str, tuple[Discovery, float]] = {}
        self._clients: dict[str, Client] = {}
        self._records: dict[str, DeviceSnapshot] = {}
        self._channel: DownloadChannel | None = None  # 只允许一台活动设备。
        self._closed = False

    def _error(self, code: ErrorCode, message: str, retryable: bool = False) -> ToolResult:
        return {
            "mode": self.backend.mode, "ok": False,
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

    def _connection_lost(self, device_id: str, client: Client) -> None:
        # 只清理当前连接，防止重连后旧客户端的延迟回调影响新下载。
        if self._clients.get(device_id) is not client:
            return
        if self._channel is not None:
            self._channel.connection_lost()
            self._channel = None
        del self._clients[device_id]
        self._records[device_id].update(
            state=ConnectionState.DISCONNECTED, connected=False, download_mode_sent=False,
            disconnect_reason=DisconnectReason.CONNECTION_LOST,
        )

    def _refresh(self) -> None:
        for device_id, client in list(self._clients.items()):
            if self._records[device_id]["state"] == ConnectionState.CONNECTING:
                continue
            if not client.is_connected:
                self._connection_lost(device_id, client)

    def _snapshot(self, device_id: str) -> DeviceSnapshot:
        return self._records[device_id].copy()

    async def scan_devices(self, timeout: float = 5.0, name_contains: str | None = None) -> ScanResult:
        """仅缓存本次扫描中服务 UUID 和可选名称条件都匹配的设备。"""
        if not self._valid_timeout(timeout, 30):
            return ScanResult(**self._error(ErrorCode.INVALID_ARGUMENT, "扫描 timeout 必须在 1–30 秒之间。"))
        if name_contains is not None and (not isinstance(name_contains, str) or len(name_contains) > 128):
            return ScanResult(**self._error(ErrorCode.INVALID_ARGUMENT, "name_contains 必须为不超过 128 字符的字符串。"))
        async with self._lock:
            if self._closed:
                return ScanResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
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
                    "device_id": device.device_id,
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
                mode=self.backend.mode, ok=True, devices=devices, count=len(devices),
                cache_ttl_seconds=self.CACHE_TTL, message=message,
            )

    async def _cleanup(self, client: Client) -> bool:
        try:
            await asyncio.wait_for(client.disconnect(), self.CLEANUP_TIMEOUT)
        except Exception:
            return not client.is_connected
        return not client.is_connected

    async def connect_device(self, device_id: str, timeout: float = 15.0) -> ConnectResult:
        if not self._valid_timeout(timeout, 60) or not isinstance(device_id, str) or not device_id:
            return ConnectResult(**self._error(
                ErrorCode.INVALID_ARGUMENT, "需要扫描返回的 device_id，timeout 为 1–60 秒。"))
        async with self._lock:
            if self._closed:
                return ConnectResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            self._refresh()
            if device_id in self._clients:
                record = self._snapshot(device_id)
                if record["state"] == ConnectionState.CONNECTED and self._channel is not None:
                    return ConnectResult(mode=self.backend.mode, ok=True, already_connected=True, device=record)
                return ConnectResult(
                    **self._error(ErrorCode.DISCONNECT_REQUIRED, "请先断开此设备再重新连接。"), device=record)
            if self._clients:
                return ConnectResult(**self._error(
                    ErrorCode.CONNECTION_LIMIT, "第一版仅允许一个连接；请先断开当前设备。"))
            entry = self._cache.get(device_id)
            if entry is None or time.monotonic() - entry[1] > self.CACHE_TTL:
                return ConnectResult(**self._error(
                    ErrorCode.SCAN_REQUIRED, "设备不在有效扫描列表中，请重新扫描并选择。", True))
            device = entry[0]
            self._records[device_id] = DeviceSnapshot(
                device_id=device_id, name=device.name,
                state=ConnectionState.CONNECTING, connected=False,
                protocol_verified=False, disconnect_reason=None,
                download_mode_sent=False, download_state=DownloadState.IDLE,
            )

            def disconnected(client: Client) -> None:
                self._connection_lost(device_id, client)

            client = None
            stage = ConnectionStage.CONNECT
            try:
                client = self.backend.client(device, disconnected, timeout)
                self._clients[device_id] = client
                async with asyncio.timeout(timeout):
                    await client.connect()
                    stage = ConnectionStage.DOWNLOAD_MODE
                    channel = DownloadChannel(client)
                    await channel.open()
                    if not client.is_connected or self._clients.get(device_id) is not client:
                        raise ConnectionError("切换下载模式时蓝牙连接已断开。")
                self._channel = channel
                self._records[device_id].update(
                    state=ConnectionState.CONNECTED, connected=True, download_mode_sent=True)
                return ConnectResult(
                    mode=self.backend.mode, ok=True, already_connected=False, device=self._snapshot(device_id),
                    message="BLE 已连接，已订阅 FFF2 并发出切换下载模式指令。")
            except (Exception, asyncio.CancelledError) as exc:
                cleaned = client is None or await self._cleanup(client)
                if cleaned:
                    self._clients.pop(device_id, None)
                elif client is not None:
                    self._clients[device_id] = client
                self._records[device_id].update(
                    state=ConnectionState.DISCONNECTED if cleaned else ConnectionState.DISCONNECT_FAILED,
                    connected=bool(client and client.is_connected), disconnect_reason=DisconnectReason.CONNECT_FAILED)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                error = self._classify(exc, "CONNECT")
                if stage == ConnectionStage.DOWNLOAD_MODE and error[0] == ErrorCode.CONNECT_FAILED:
                    error = (ErrorCode.DOWNLOAD_MODE_FAILED, "请检查设备是否支持 FFF2 通知和 FFF4 写入。", False)
                return ConnectResult(**self._error(*error), stage=stage, cleanup_complete=cleaned,
                                     device=self._snapshot(device_id))

    async def download_program(
        self, program: str, slot: int = 1, timeout: float = 30.0,
    ) -> DownloadResult:
        """向当前唯一连接下载程序。只统计已收到成功回执的数据包。"""
        if not self._valid_timeout(timeout, 300):
            return DownloadResult(**self._error(ErrorCode.INVALID_ARGUMENT, "下载 timeout 必须在 1–300 秒之间。"))
        try:
            data = encode_program(program)
            start = start_packet(slot, len(data))
        except ValueError as exc:
            return DownloadResult(**self._error(ErrorCode.INVALID_ARGUMENT, str(exc)))

        # 不排队执行覆盖写入，避免等待期间发生设备切换、重复下载。
        if self._lock.locked():
            return DownloadResult(**self._error(ErrorCode.BUSY, "蓝牙正在执行其他操作，本次下载未开始。"))
        async with self._lock:
            if self._closed:
                return DownloadResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            self._refresh()
            if not self._clients:
                return DownloadResult(**self._error(ErrorCode.NOT_CONNECTED, "请先连接目标设备。"))
            device_id, client = next(iter(self._clients.items()))
            record = self._records[device_id]
            channel = self._channel
            if channel is None or record["state"] != ConnectionState.CONNECTED:
                return DownloadResult(**self._error(
                    ErrorCode.DISCONNECT_REQUIRED, "请先断开并重新连接设备，再下载程序。"))

            bytes_sent = packets_sent = 0
            record["download_state"] = DownloadState.DOWNLOADING
            stage = DownloadStage.START
            try:
                # 总截止时间覆盖所有写入与回执，不能因某一包成功而重置。
                async with asyncio.timeout(timeout):
                    await channel.exchange(start)
                    stage = DownloadStage.DATA
                    for offset in range(0, len(data), CHUNK_SIZE):
                        chunk = data[offset:offset + CHUNK_SIZE]
                        await channel.exchange(data_packet(chunk))
                        bytes_sent += len(chunk)
                        packets_sent += 1
                    stage = DownloadStage.END
                    await channel.exchange(END_PACKET)
                record.update(download_state=DownloadState.SUCCEEDED, protocol_verified=True)
                return DownloadResult(
                    mode=self.backend.mode, ok=True, device_id=device_id, slot=slot,
                    bytes_sent=bytes_sent, packets_sent=packets_sent,
                    device_status=DeviceStatus.SUCCESS, message="设备已确认程序下载成功。")
            except (Exception, asyncio.CancelledError) as exc:
                # 回执不带包序号。失败后禁止复用此通道，防止迟到的成功通知确认新包。
                self._channel = None
                record["download_state"] = DownloadState.FAILED
                self._refresh()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if not client.is_connected or device_id not in self._clients:
                    error = DownloadError(ErrorCode.CONNECTION_LOST, "下载时蓝牙连接已断开。")
                elif isinstance(exc, DownloadError):
                    error = exc
                elif isinstance(exc, TimeoutError):
                    error = DownloadError(ErrorCode.DOWNLOAD_TIMEOUT, "本机等待写入或设备回执超时。")
                else:
                    error = DownloadError(ErrorCode.DOWNLOAD_WRITE_FAILED, "写入设备 FFF4 特征失败。")
                return DownloadResult(
                    **self._error(error.code, str(error)), device_id=device_id, slot=slot,
                    bytes_sent=bytes_sent, packets_sent=packets_sent, stage=stage,
                    device_status=error.status, reconnect_required=True)

    async def disconnect_device(self, device_id: str) -> DisconnectResult:
        async with self._lock:
            self._refresh()
            if device_id not in self._records:
                return DisconnectResult(**self._error(ErrorCode.UNKNOWN_DEVICE, "没有此设备的连接记录。"))
            client = self._clients.get(device_id)
            if client is None:
                return DisconnectResult(mode=self.backend.mode, ok=True, already_disconnected=True,
                                        device=self._snapshot(device_id))
            cleaned = await self._cleanup(client)
            self._channel = None
            if not cleaned:
                self._records[device_id].update(state=ConnectionState.DISCONNECT_FAILED, connected=True)
                return DisconnectResult(
                    **self._error(ErrorCode.DISCONNECT_FAILED, "无法确认断开，仍保留连接句柄，请重试。", True),
                    device=self._snapshot(device_id))
            self._clients.pop(device_id, None)
            self._records[device_id].update(
                state=ConnectionState.DISCONNECTED, connected=False, download_mode_sent=False,
                disconnect_reason=DisconnectReason.USER_REQUESTED)
            return DisconnectResult(mode=self.backend.mode, ok=True, already_disconnected=False,
                                    device=self._snapshot(device_id))

    async def get_device_status(self, device_id: str) -> StatusResult:
        # 读取期间不挂起协程，在连接尚未完成时也能看到 connecting 状态。
        self._refresh()
        if device_id not in self._records:
            return StatusResult(**self._error(ErrorCode.UNKNOWN_DEVICE, "没有此设备的连接记录。"))
        return StatusResult(mode=self.backend.mode, ok=True, device=self._snapshot(device_id))

    async def list_connections(self) -> ConnectionsResult:
        self._refresh()
        return ConnectionsResult(
            mode=self.backend.mode, ok=True, devices=[self._snapshot(key) for key in self._records],
            connected_count=sum(c.is_connected for c in self._clients.values()), max_connections=1)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._channel = None
            for device_id, client in list(self._clients.items()):
                if await self._cleanup(client):
                    self._clients.pop(device_id, None)
                    self._records[device_id].update(
                        state=ConnectionState.DISCONNECTED, connected=False, download_mode_sent=False,
                        disconnect_reason=DisconnectReason.SERVER_SHUTDOWN)
                else:
                    self._records[device_id].update(state=ConnectionState.DISCONNECT_FAILED, connected=True)
                    logging.getLogger(__name__).warning("服务关闭时未能确认 BLE 连接已断开。")
