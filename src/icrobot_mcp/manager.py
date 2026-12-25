"""统一管理串口和 BLE 的扫描缓存、连接状态、程序下载和超时清理。"""

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from .bluetooth import TARGET_SERVICE_UUID, Backend, Client, Discovery
from .download import DownloadChannel
from .serial_transport import (
    TARGET_VID, MockSerialBackend, SerialBackend, SerialClient, SerialDownloadChannel, SerialPort, SerialReplyError,
)
from .transfer import Channel, DownloadError, DownloadProgress, encode_program, validate_slot
from .enums import (
    BackendMode, ConnectionStage, ConnectionState, DeviceStatus, DisconnectReason,
    DownloadStage, DownloadState, ErrorCode, Transport,
)
from .schemas import (
    ConnectionsResult, ConnectResult, DeviceSnapshot, DisconnectResult, DownloadResult,
    ScannedDevice, ScannedPort, ScanResult, SerialScanResult, StatusResult, ToolResult,
)


logger = logging.getLogger(__name__)

_DOWNLOAD_TIMEOUTS = (ErrorCode.DOWNLOAD_TIMEOUT, ErrorCode.DEVICE_DOWNLOAD_TIMEOUT)
_STOP_PROMPT = "机器人还在运行程序吗？如果在运行，请先手动停止。请等待用户确认已停止或未运行并要求重试，再继续。"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        # 独立于临时扫描缓存，仅用于用户允许的原设备恢复。
        self._target: Discovery | SerialPort | None = None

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

    def _transition(
        self, device_id: str, state: ConnectionState, *, connected: bool,
        reason: DisconnectReason | None = None,
    ) -> None:
        record = self._records[device_id]
        if state != ConnectionState.VERIFYING:
            self._verify_since = None
        if state == ConnectionState.DISCONNECTED:
            self._target = None
            record["download_mode_sent"] = False
        if record["state"] != state or record["disconnect_reason"] != reason:
            record["state_changed_at"] = _now()
            logger.info("连接变化 instance=%s device=%s %s -> %s reason=%s at=%s",
                        self.instance_id, device_id, record["state"], state, reason, record["state_changed_at"])
        record.update(state=state, connected=connected, disconnect_reason=reason)

    def _connection_lost(self, device_id: str, client: Client | SerialClient) -> None:
        # 只清理当前连接，防止重连后旧客户端的延迟回调影响新下载。
        if self._clients.get(device_id) is not client:
            return
        if self._channel is not None:
            self._channel.connection_lost()
            self._channel = None
        del self._clients[device_id]
        self._transition(device_id, ConnectionState.DISCONNECTED, connected=False,
                         reason=DisconnectReason.CONNECTION_LOST)

    def _refresh(self) -> None:
        for device_id, client in list(self._clients.items()):
            record = self._records[device_id]
            if record["state"] in (ConnectionState.CONNECTING, ConnectionState.DISCONNECT_FAILED):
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
                if record["state"] == ConnectionState.VERIFYING:
                    self._transition(device_id, ConnectionState.CONNECTED, connected=True)
            elif online is None:
                self._verify_since = None
                self._transition(device_id, ConnectionState.VERIFYING, connected=True)
            elif self._verify_since is None:
                self._verify_since = time.monotonic()
                self._transition(device_id, ConnectionState.VERIFYING, connected=True)
            elif time.monotonic() - self._verify_since >= self.VERIFY_DELAY:
                self._connection_lost(device_id, client)

    def _snapshot(self, device_id: str) -> DeviceSnapshot:
        record = self._records[device_id].copy()
        # 串口打开不等于文件模式就绪；下载中、下载失败和断开中都不能重新写入。
        record["download_ready"] = (
            record["connected"] and record["state"] == ConnectionState.CONNECTED
            and record["download_state"] in (DownloadState.IDLE, DownloadState.SUCCEEDED)
            and self._channel is not None and device_id in self._clients
        )
        record["recovery_required"] = record["connected"] and record["download_state"] == DownloadState.FAILED
        if record["transport"] == Transport.SERIAL:
            channel = self._channel
            record["serial_reopen_ready"] = False
            if (record["state"] == ConnectionState.CONNECTED and record["recovery_required"]
                    and isinstance(channel, SerialDownloadChannel) and isinstance(self._target, SerialPort)):
                record["serial_retry_ready"] = not channel.needs_reopen
                record["serial_reopen_ready"] = channel.needs_reopen
        return record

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
        if record["download_ready"]:
            return ConnectResult(mode=self.backend.mode, instance_id=self.instance_id, ok=True, already_connected=True, device=record)
        code, message = self._blocked(record)
        return ConnectResult(**self._error(code, message), device=record)

    @staticmethod
    def _blocked(record: DeviceSnapshot) -> tuple[ErrorCode, str]:
        if record["state"] == ConnectionState.VERIFYING:
            return ErrorCode.CONNECTION_VERIFYING, "蓝牙连接待核实，请稍后复查本设备，不要重新扫描。"
        if record["state"] == ConnectionState.CONNECTED and record["recovery_required"]:
            if record["serial_retry_ready"]:
                return ErrorCode.RECOVERY_REQUIRED, "串口仍打开。再次要求下载时可直接调用 download_program，服务会先恢复文件模式。"
            if record["transport"] == Transport.SERIAL:
                return ErrorCode.DISCONNECT_REQUIRED, "串口仍打开，无法确认回执归属。可授权服务重新打开原串口，无需拔插数据线。"
            if record["last_download_error"] in _DOWNLOAD_TIMEOUTS:
                return ErrorCode.RECOVERY_REQUIRED, "上次蓝牙下载超时，蓝牙仍在线。" + _STOP_PROMPT
            return ErrorCode.RECOVERY_REQUIRED, "蓝牙仍在线，等待用户要求恢复或重新下载。"
        return ErrorCode.DISCONNECT_REQUIRED, "请先断开此设备再重新连接。"

    async def _connect(
        self, device_id: str, transport: Transport, timeout: float, *, original: Discovery | SerialPort | None = None,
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
        if original is not None:
            # 只连接刚刚断开的原目标。串口驱动打开前还会复核原端口、VID、PID 和序列号。
            assert serial == isinstance(original, SerialPort) and original.device_id == device_id
            entry = (original, time.monotonic())
        else:
            entry = (self._serial_cache if serial else self._cache).get(device_id)
        if entry is None or time.monotonic() - entry[1] > self.CACHE_TTL:
            return ConnectResult(**self._error(
                ErrorCode.SCAN_REQUIRED, "设备不在有效扫描列表中，请重新扫描并选择。", True))
        device = entry[0]
        self._records[device_id] = DeviceSnapshot(
            device_id=device_id, name=device.name, transport=transport,
            state=ConnectionState.CONNECTING, state_changed_at=_now(), connected=False, download_ready=False,
            recovery_required=False, serial_retry_ready=False, last_download_error=None, last_download_stage=None,
            protocol_verified=False, disconnect_reason=None,
            download_mode_sent=False, download_state=DownloadState.IDLE,
        )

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
            self._target = device
            if isinstance(channel, SerialDownloadChannel):
                message = ("串口已连接，收到持续上报，可尝试下载。"
                           if channel.mode_via_telemetry else "串口已连接，设备已确认文件下载模式。")
            self._records[device_id]["download_mode_sent"] = True
            self._transition(device_id, ConnectionState.CONNECTED, connected=True)
            return ConnectResult(
                mode=self.backend.mode, instance_id=self.instance_id, ok=True, already_connected=False,
                device=self._snapshot(device_id), message=message)
        except (Exception, asyncio.CancelledError) as exc:
            cleaned = client is None or await self._cleanup(client)
            if cleaned:
                self._clients.pop(device_id, None)
            elif client is not None:
                self._clients[device_id] = client
            self._transition(
                device_id, ConnectionState.DISCONNECTED if cleaned else ConnectionState.DISCONNECT_FAILED,
                connected=not cleaned, reason=DisconnectReason.CONNECT_FAILED)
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
            record = self._records[device_id]
            channel = self._channel
            snapshot = self._snapshot(device_id)
            if snapshot.get("serial_reopen_ready") and expected_device_id == device_id:
                # 仅在下一次明确指定原设备的下载中重开一次。此时还未发送本次脚本。
                assert isinstance(self._target, SerialPort)
                deadline = time.monotonic() + timeout
                record["download_state"] = DownloadState.RECOVERING
                try:
                    async with asyncio.timeout(timeout):
                        opened = await self._reopen_original(device_id, self._target, min(timeout, 5.0))
                except TimeoutError:
                    opened = ConnectResult(**self._error(ErrorCode.DOWNLOAD_TIMEOUT, "重开原串口超时。"))
                finally:
                    record["download_state"] = DownloadState.FAILED
                timeout = deadline - time.monotonic()
                if not opened["ok"] or timeout <= 0:
                    error = opened.get("error")
                    return DownloadResult(
                        **self._error(error["code"] if error else ErrorCode.DOWNLOAD_TIMEOUT,
                                      error["message"] if error else "重开原串口超时，本次未上传。"),
                        device_id=device_id, slot=slot,
                        device=self._snapshot(device_id), transport=Transport.SERIAL, bytes_sent=0,
                        packets_sent=0, stage=DownloadStage.DOWNLOAD_MODE, device_status=None)
                # 重开替换了记录、客户端及通道，绝不沿用旧对象。
                record = self._records[device_id]
                channel = self._channel
                snapshot = self._snapshot(device_id)
            if channel is None or not (snapshot["download_ready"] or snapshot["serial_retry_ready"]):
                return DownloadResult(**self._error(*self._blocked(snapshot)), device=snapshot)

            progress = DownloadProgress()
            try:
                # 总截止时间覆盖所有写入与回执，不能因某一包成功而重置。
                async with asyncio.timeout(timeout):
                    if snapshot["serial_retry_ready"]:
                        # 这是新的下载请求，不是失败时自动重放。全程持锁，目标不变。
                        progress.stage = DownloadStage.DOWNLOAD_MODE
                        record["download_state"] = DownloadState.RECOVERING
                        assert isinstance(channel, SerialDownloadChannel)
                        async with asyncio.timeout(5.0):
                            recovered = await channel.recover(new_download=True)
                        if not recovered or self._channel is not channel:
                            raise DownloadError(ErrorCode.DISCONNECT_REQUIRED, "原串口下载通道未就绪。")
                    record["download_state"] = DownloadState.DOWNLOADING
                    await channel.upload(data, slot, progress)
                record.update(download_state=DownloadState.SUCCEEDED, protocol_verified=True,
                              last_download_error=None, last_download_stage=None)
                return DownloadResult(
                    mode=self.backend.mode, instance_id=self.instance_id, ok=True, device_id=device_id, slot=slot,
                    transport=record["transport"], bytes_sent=progress.bytes_sent,
                    packets_sent=progress.packets_sent,
                    device=self._snapshot(device_id), device_status=DeviceStatus.SUCCESS,
                    message="设备已确认程序下载成功。")
            except (Exception, asyncio.CancelledError) as exc:
                # 上传失败不等于物理断线。保留通道核对迟到回执，恢复前禁止再次上传。
                record["download_state"] = DownloadState.FAILED
                self._refresh()
                if isinstance(exc, asyncio.CancelledError):
                    error = DownloadError(ErrorCode.DOWNLOAD_CANCELLED, "下载请求被取消，设备写入结果未知。")
                elif device_id not in self._clients:
                    error = DownloadError(ErrorCode.CONNECTION_LOST, "下载时连接已断开。")
                elif isinstance(exc, DownloadError):
                    error = exc
                    if exc.code == ErrorCode.DOWNLOAD_INTERRUPTED and record["state"] == ConnectionState.VERIFYING:
                        error = DownloadError(ErrorCode.CONNECTION_VERIFYING, "下载中断，蓝牙连接待核实。")
                elif isinstance(exc, TimeoutError):
                    error = DownloadError(ErrorCode.DOWNLOAD_TIMEOUT, "本机等待写入或设备回执超时。")
                else:
                    error = DownloadError(ErrorCode.DOWNLOAD_WRITE_FAILED, "向设备写入命令失败。")
                record.update(last_download_error=error.code, last_download_stage=progress.stage)
                logger.warning("下载中断 instance=%s device=%s state=%s stage=%s code=%s bytes=%d",
                               self.instance_id, device_id, record["state"], progress.stage,
                               error.code, progress.bytes_sent)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                snapshot = self._snapshot(device_id)
                message = str(error)
                if progress.stage == DownloadStage.DOWNLOAD_MODE:
                    message += "本次未上传程序。"
                elif progress.stage == DownloadStage.UPLOAD:
                    message += "写入结果未确认。"
                if snapshot["state"] == ConnectionState.CONNECTED:
                    message += "串口仍打开。" if record["transport"] == Transport.SERIAL else "蓝牙仍在线。"
                    if record["transport"] == Transport.SERIAL and progress.stage == DownloadStage.DOWNLOAD_MODE:
                        if error.code == ErrorCode.DOWNLOAD_TIMEOUT:
                            message += "请检查 USB 连接后重试。"
                    elif record["transport"] == Transport.SERIAL and error.code == ErrorCode.INVALID_STATUS:
                        if progress.stage == DownloadStage.UPLOAD:
                            message += "请先核对目标坑位，已写入则无需重发。"
                    elif snapshot["serial_retry_ready"]:
                        message += "若设备正在运行程序，请手动停止，再直接要求重新下载。"
                    elif record["transport"] == Transport.SERIAL:
                        message += "若设备正在运行程序，请手动停止。再次指定原设备下载时会重开原串口。"
                    elif error.code in _DOWNLOAD_TIMEOUTS:
                        message += ("程序正文尚未发送。" if progress.stage == DownloadStage.START
                                    else "写入结果未确认，请先核对目标坑位。")
                        message += _STOP_PROMPT
                    else:
                        message += "若设备正在运行程序，请手动停止，再要求恢复下载。"
                result = DownloadResult(
                    **self._error(error.code, message), device_id=device_id, slot=slot,
                    device=snapshot, transport=record["transport"], bytes_sent=progress.bytes_sent,
                    packets_sent=progress.packets_sent, stage=progress.stage,
                    device_status=error.status, reconnect_required=bool(snapshot.get("serial_reopen_ready")) or not (
                        self._channel is channel and channel.can_attempt_recovery))
                if isinstance(error, SerialReplyError):
                    result["serial_reply_diagnostic"] = error.diagnostic
                elif (isinstance(channel, SerialDownloadChannel) and progress.stage == DownloadStage.UPLOAD
                      and error.code == ErrorCode.DOWNLOAD_TIMEOUT):
                    diagnostic = channel.upload_timeout_diagnostic
                    if diagnostic is not None:
                        result["serial_reply_diagnostic"] = diagnostic
                return result

    async def recover_download(
        self, device_id: str, allow_reconnect: bool = False, *, program_stopped_confirmed: bool = False,
    ) -> ConnectResult:
        """只恢复原设备的串口或 BLE 下载通道，不改选设备，不保存或重放程序。"""
        if not isinstance(device_id, str) or not device_id or type(allow_reconnect) is not bool:
            return ConnectResult(**self._error(ErrorCode.INVALID_ARGUMENT, "需要设备 ID 和布尔类型的重连许可。"))
        if type(program_stopped_confirmed) is not bool:
            return ConnectResult(**self._error(ErrorCode.INVALID_ARGUMENT, "停止确认必须为布尔值。"))
        if self._lock.locked():
            return ConnectResult(**self._error(ErrorCode.BUSY, "其他设备操作进行中，未开始恢复。"))
        async with self._lock:
            if self._closed:
                return ConnectResult(**self._error(ErrorCode.SERVER_CLOSED, "服务正在关闭。"))
            self._refresh()
            if not self._clients:
                return ConnectResult(**self._error(ErrorCode.NOT_CONNECTED, "本实例没有可恢复的活动连接。"))
            if device_id not in self._clients:
                return ConnectResult(**self._error(ErrorCode.TARGET_MISMATCH, "当前连接不是原设备，未操作。"))
            record = self._records[device_id]
            if record["state"] != ConnectionState.CONNECTED or record["download_state"] != DownloadState.FAILED:
                return self._reuse(device_id)

            # 重连许可不能代替用户对本次超时的答复；确认只用于本次调用。
            if (record["transport"] == Transport.BLE and record["last_download_error"] in _DOWNLOAD_TIMEOUTS
                    and not program_stopped_confirmed):
                return ConnectResult(**self._error(ErrorCode.STOP_CONFIRMATION_REQUIRED, _STOP_PROMPT),
                                     device=self._snapshot(device_id))

            channel = self._channel
            original = self._target
            transport = record["transport"]
            recovered = False
            record["download_state"] = DownloadState.RECOVERING
            try:
                if channel is not None and channel.can_attempt_recovery:
                    async with asyncio.timeout(5.0):
                        recovered = await channel.recover()
            except Exception as exc:
                logger.warning("下载通道恢复失败 instance=%s device=%s error=%s",
                               self.instance_id, device_id, type(exc).__name__)
            finally:
                record["download_state"] = DownloadState.FAILED
                self._refresh()
            if record["state"] == ConnectionState.DISCONNECTED:
                return ConnectResult(**self._error(ErrorCode.CONNECTION_LOST, "恢复下载通道时连接已断开。"),
                                     device=self._snapshot(device_id))
            if record["state"] != ConnectionState.CONNECTED:
                return self._reuse(device_id)
            if recovered and channel is self._channel:
                record.update(download_state=DownloadState.IDLE)
                logger.info("原连接恢复下载通道 instance=%s device=%s", self.instance_id, device_id)
                message = ("原串口下载通道已就绪，未发送程序。" if transport == Transport.SERIAL
                           else "原蓝牙下载通道已就绪，未重新切换模式或发送程序。")
                return ConnectResult(mode=self.backend.mode, instance_id=self.instance_id, ok=True,
                                     already_connected=True, device=self._snapshot(device_id), message=message)
            if not allow_reconnect or original is None:
                return ConnectResult(**self._error(
                    ErrorCode.DISCONNECT_REQUIRED, "无法安全复用下载通道，原连接仍保留。请确认是否允许重连原设备。"),
                    device=self._snapshot(device_id))
            return await self._reopen_original(device_id, original, 15.0)

    async def _reopen_original(
        self, device_id: str, original: Discovery | SerialPort, timeout: float,
    ) -> ConnectResult:
        """调用者持锁，使用原设备信息而非最近扫描缓存。"""
        transport = self._records[device_id]["transport"]
        try:
            disconnected = await self._disconnect(device_id)
        except asyncio.CancelledError:
            if isinstance(original, SerialPort) and device_id in self._clients:
                self._transition(device_id, ConnectionState.DISCONNECT_FAILED, connected=True)
            raise
        if not disconnected["ok"]:
            return ConnectResult(**self._error(ErrorCode.DISCONNECT_FAILED, "未确认旧连接已断开，未尝试重连。"),
                                 device=self._snapshot(device_id))
        return await self._connect(device_id, transport, timeout, original=original)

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
        cleaned = await self._cleanup(client)
        if not cleaned and self._clients.get(device_id) is client:
            self._transition(device_id, ConnectionState.DISCONNECT_FAILED, connected=True)
            return DisconnectResult(
                **self._error(ErrorCode.DISCONNECT_FAILED, "无法确认断开，仍保留连接句柄，请重试。", True),
                device=self._snapshot(device_id))
        self._clients.pop(device_id, None)
        self._transition(device_id, ConnectionState.DISCONNECTED, connected=False,
                         reason=DisconnectReason.USER_REQUESTED)
        return DisconnectResult(mode=self.backend.mode, instance_id=self.instance_id,
                                ok=True, already_disconnected=False, device=self._snapshot(device_id))

    async def get_device_status(self, device_id: str) -> StatusResult:
        # 读取期间不挂起协程，在连接尚未完成时也能看到 connecting 状态。
        self._refresh()
        if device_id not in self._records:
            return StatusResult(**self._error(ErrorCode.UNKNOWN_DEVICE, "本实例没有此设备的连接记录，无法判断设备是否离线。"))
        return StatusResult(mode=self.backend.mode, instance_id=self.instance_id, ok=True, device=self._snapshot(device_id))

    async def list_connections(self) -> ConnectionsResult:
        self._refresh()
        # connecting 时即使系统已打开串口，握手完成前也没有可用活动设备。
        active = next((r for r in self._records.values() if r["connected"]), None)
        return ConnectionsResult(
            active_device_id=active["device_id"] if active else None,
            active_transport=active["transport"] if active else None,
            mode=self.backend.mode, instance_id=self.instance_id, ok=True, devices=[self._snapshot(key) for key in self._records],
            connected_count=int(active is not None), max_connections=1)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._channel = None
            for device_id, client in list(self._clients.items()):
                if await self._cleanup(client) or device_id not in self._clients:
                    self._clients.pop(device_id, None)
                    self._transition(device_id, ConnectionState.DISCONNECTED, connected=False,
                                     reason=DisconnectReason.SERVER_SHUTDOWN)
                else:
                    self._transition(device_id, ConnectionState.DISCONNECT_FAILED, connected=True)
                    logger.warning("服务关闭时未能确认设备连接已断开。")
