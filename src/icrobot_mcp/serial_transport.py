"""ICRobot USB 串口：枚举、连接、切换到文件模式和上传程序。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from threading import Event
from typing import Callable, Final, Literal, Protocol

import serial
from serial.tools import list_ports

from .enums import BackendMode, DownloadStage, ErrorCode
from .transfer import DownloadError, DownloadProgress


TARGET_VID: Final = 0x1A86
BAUDRATE: Final = 115200
REPLY_ENDING: Final = b"\r\n"
MAX_REPLY_BYTES: Final = 8192
LOG_TAGS: Final = (b"[DEBUG]", b"[INFO]", b"[WARN]", b"[WARNING]", b"[ERROR]", b"[TRACE]")
# 实机在文件模式下也会周期性上报 37 个整数。它不是任何命令的回执。
TELEMETRY_FIELDS: Final = 37
# 部分固件不回复 select_mode，但约每 100 ms 上报一次。要求多次读取且持续一段时间，
# 让正常的模式回执优先，排除单批积压和零星数据。
REPORT_WINDOW: Final = 0.6
REPORT_MAX_GAP: Final = 0.35
REPORT_MIN_BATCHES: Final = 3
POWER_WAIT_LINE: Final = "等待1上电... 0".encode("utf-8")
TAIL_TIMEOUT: Final = 0.1


@dataclass(frozen=True)
class SerialPort:
    """只暴露枚举结果，不允许把未扫描的路径直接交给系统打开。"""

    port: str
    name: str | None
    vid: int
    pid: int | None = None
    serial_number: str | None = None

    @property
    def device_id(self) -> str:
        return f"serial:{self.port}"


class SerialClient(Protocol):
    @property
    def is_connected(self) -> bool: ...
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def write(self, data: bytes) -> None: ...
    async def read(self) -> bytes: ...


class SerialDownloadChannel:
    """每条命令独立接收回执，接收缓冲区仅属于本次命令。整次超时由管理器控制。"""

    def __init__(self, client: SerialClient):
        self.client = client
        self._lost = False
        self.upload_timeout_diagnostic: str | None = None
        self._file_mode_ready = False
        self.mode_via_telemetry = False
        self._rx_bytes = 0
        self._reports = 0
        self._power_wait_lines = 0

    @property
    def waiting_for_power(self) -> bool:
        return self._power_wait_lines >= 3

    def connection_lost(self) -> None:
        self._lost = True
        self._file_mode_ready = False

    async def open(self) -> None:
        await self._exchange("select_mode", {"mode": "file"})
        self._file_mode_ready = True

    async def upload(self, data: bytes, slot: int, progress: DownloadProgress) -> None:
        if not self._file_mode_ready:
            raise DownloadError(ErrorCode.DOWNLOAD_MODE_FAILED, "串口未进入文件模式。")
        progress.stage = DownloadStage.UPLOAD
        await self._exchange("upload_script", {"name": f"{slot}.py", "script": data.decode("utf-8")})
        progress.bytes_sent = len(data)
        progress.packets_sent = 1

    async def _exchange(self, command: str, params: dict[str, str]) -> None:
        self.mode_via_telemetry = False
        if self._lost or not self.client.is_connected:
            raise DownloadError(ErrorCode.CONNECTION_LOST, "串口未连接。")
        self.upload_timeout_diagnostic = None
        # 脚本中的换行由 JSON 转义，整条命令只有末尾一个实际的 LF。
        raw = json.dumps({"command": command, "params": params}, ensure_ascii=False, separators=(",", ":"))
        await self.client.write(raw.encode("utf-8") + b"\n")
        self._rx_bytes = self._reports = self._power_wait_lines = 0
        buffer = bytearray()
        try:
            status = await self._read_reply(buffer, allow_reports=command == "select_mode")
        except (TimeoutError, asyncio.CancelledError):
            self.upload_timeout_diagnostic = (
                f"write_complete=true, rx_bytes={self._rx_bytes}, "
                f"reports={self._reports}, pending_bytes={len(buffer)}")
            raise
        if command == "select_mode" and status is None:
            self.mode_via_telemetry = True
            return
        if status == 0:
            return
        if command == "select_mode":
            raise DownloadError(ErrorCode.DOWNLOAD_MODE_FAILED, "串口设备拒绝切换到文件模式。")
        raise DownloadError(ErrorCode.SERIAL_REJECTED, "串口设备未确认上传成功。")

    async def _read_reply(
        self, buffer: bytearray, *, allow_reports: bool = False,
    ) -> int | None:
        """只有本次 select_mode 可凭持续上报返回 None；上传必须有状态码。"""
        first_report = last_report = 0.0
        batches = 0
        while not self._lost and self.client.is_connected:
            chunk = await self.client.read()
            if self._lost or not self.client.is_connected:
                break
            if not chunk:
                await asyncio.sleep(0.01)
                continue
            self._rx_bytes += len(chunk)
            buffer.extend(chunk)
            saw_report = False
            while (end := buffer.find(REPLY_ENDING)) != -1:
                line = bytes(buffer[:end])
                del buffer[:end + len(REPLY_ENDING)]
                if allow_reports:
                    self._power_wait_lines = self._power_wait_lines + 1 if line == POWER_WAIT_LINE else 0
                status = _status(line)
                if status is None:
                    continue
                if status == "report":
                    self._reports += 1
                    saw_report = True
                    continue
                if status != 0:
                    # 明确拒绝立即结束本次请求，后续数据不计入下次上传。
                    return status
                # 一次读可能同时包含日志和多条回复。不能用第一条成功掩盖后一条失败；
                # 允许同一批中重复的相同状态。
                while buffer.strip():
                    tail_end = buffer.find(REPLY_ENDING)
                    if tail_end < 0:
                        fragment = bytes(buffer.lstrip())
                        if (not fragment.startswith((b"[", b"{")) or _log_fragment(fragment)):
                            break
                        # 回执与下一条周期上报可能落在同一批读取中，先收齐再判断。
                        await self._finish_tail(buffer)
                        tail_end = buffer.index(REPLY_ENDING)
                    tail = bytes(buffer[:tail_end])
                    del buffer[:tail_end + len(REPLY_ENDING)]
                    extra = _status(tail)
                    if isinstance(extra, int) and extra != status:
                        raise DownloadError(ErrorCode.INVALID_STATUS, "串口收到多条状态，无法确认回执归属。")
                return status
            if len(buffer) > MAX_REPLY_BYTES:
                raise DownloadError(ErrorCode.INVALID_STATUS, "串口回执过长或缺少 CRLF。")
            # 先解析完本批所有行；后面还有半行时，不能略过可能的失败状态。
            if allow_reports and saw_report:
                now = time.monotonic()
                if not batches or now - last_report > REPORT_MAX_GAP:
                    first_report = now
                    batches = 0
                last_report = now
                batches += 1
                if not buffer and batches >= REPORT_MIN_BATCHES and now - first_report >= REPORT_WINDOW:
                    return None
            # 即使驱动源源不断给出周期上报，也要让外层下载超时有机会生效。
            await asyncio.sleep(0)
        raise DownloadError(ErrorCode.CONNECTION_LOST, "等待回执时串口已断开。")

    async def _finish_tail(self, buffer: bytearray) -> None:
        """只补齐已开始的行；没有尾部数据时不增加等待。"""
        try:
            async with asyncio.timeout(TAIL_TIMEOUT):
                while REPLY_ENDING not in buffer:
                    if self._lost or not self.client.is_connected:
                        raise DownloadError(ErrorCode.CONNECTION_LOST, "等待回执时串口已断开。")
                    if len(buffer) > MAX_REPLY_BYTES:
                        raise DownloadError(ErrorCode.INVALID_STATUS, "串口回执过长或缺少 CRLF。")
                    chunk = await self.client.read()
                    if chunk:
                        self._rx_bytes += len(chunk)
                        buffer.extend(chunk)
                    else:
                        await asyncio.sleep(0.005)
        except TimeoutError as exc:
            raise DownloadError(ErrorCode.INVALID_STATUS, "串口回执后存在未收完整的状态。") from exc


def _log_fragment(fragment: bytes) -> bool:
    """只忽略确定是日志标签的行尾分片；单独的 [ 仍可能是另一条状态。"""
    return fragment.startswith(LOG_TAGS) or (
        len(fragment) > 1 and any(tag.startswith(fragment) for tag in LOG_TAGS)
    )


def _status(line: bytes) -> int | Literal["report"] | None:
    """区分单个整数状态、完整周期上报及其他日志；日志里的 [0] 不是回执。"""
    line = line.strip(b" \t")
    wrapped = line.startswith(b"{") and line.endswith(b"}")
    if wrapped:
        line = line[1:-1].strip(b" \t")
    if not line.startswith(b"["):
        return None
    # 跳过带标签或时间戳的日志，包括日志文本本身含 [0] 的情况。
    # 不跳过 [1] error 等疑似异常回执，以免后续成功行掩盖失败。
    if not wrapped and (
        line.startswith(LOG_TAGS)
        or re.match(rb"\[[^\]\r\n]*\d:\d[^\]\r\n]*\]", line)
        or re.match(rb"\[(?!(?:false|true|null)\])[a-zA-Z][\w .:-]*\][ \t]+\S", line)
    ):
        return None
    if not wrapped and line.count(b",") == TELEMETRY_FIELDS - 1 and line.endswith(b"]"):
        fields = line[1:-1].split(b",")
        if all(re.fullmatch(rb"[ \t]*-?[0-9]+[ \t]*", field) for field in fields):
            return "report"
    # 只认单个整数，排除 JSON 的 false、0.0、-0 及额外换行等伪回执。
    match = re.fullmatch(rb"\[[ \t]*(0|-?[1-9][0-9]{0,9})[ \t]*\]", line)
    if match is None:
        raise SerialReplyError(line, wrapped)
    return int(match[1])


class SerialReplyError(DownloadError):
    """保留定位格式问题所需的结构，不返回程序、日志正文或传感器数值。"""

    def __init__(self, line: bytes, wrapped: bool):
        super().__init__(ErrorCode.INVALID_STATUS, "串口状态回执无效。")
        shape = re.sub(rb"[0-9]+", b"#", line[:64])
        shape = re.sub(rb"[^\[\]{},# \t\r\n]+", b"*", shape)
        self.diagnostic = (
            f"wrapped={wrapped}, inner_bytes={len(line)}, commas={line.count(b',')}, "
            f"shape={ascii(shape.decode('ascii'))}"
        )


def _ports() -> list[SerialPort]:
    try:
        return [
            SerialPort(info.device, info.description, info.vid, info.pid, info.serial_number)
            for info in list_ports.comports() if info.vid == TARGET_VID
        ]
    except OSError as exc:
        raise DownloadError(ErrorCode.SERIAL_UNAVAILABLE, "串口枚举失败，请检查驱动和系统权限。") from exc


class SerialBackend:
    mode = BackendMode.REAL

    async def discover(self) -> list[SerialPort]:
        return await asyncio.to_thread(_ports)

    def client(self, device: SerialPort, callback: Callable[[SerialClient], None], timeout: float) -> SerialClient:
        return _PySerialClient(device, callback)


class _PySerialClient:
    def __init__(self, device: SerialPort, callback: Callable[[SerialClient], None]):
        self.device = device
        self.callback = callback
        self._serial: serial.Serial | None = None
        self._watcher: asyncio.Task | None = None
        self._read_task: asyncio.Task[bytes] | None = None
        self._closing = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        return self._serial is not None and self._serial.is_open

    def _open(self) -> serial.Serial:
        # 端口号可能被重新分配。重新枚举核对 VID、PID 和序列号后才打开。
        if self.device not in _ports():
            raise DownloadError(ErrorCode.DEVICE_NOT_FOUND, "串口设备已移除或变化，请重新扫描。")
        try:
            return serial.Serial(
                port=self.device.port, baudrate=BAUDRATE, bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                timeout=0, write_timeout=60,
            )
        except OSError as exc:
            # Windows 上 pyserial 会将 PermissionError 包在 SerialException 的文本中。
            if isinstance(exc, PermissionError) or "PermissionError" in str(exc) or exc.errno in (13, 16):
                raise DownloadError(ErrorCode.SERIAL_PORT_BUSY, "串口被占用或无权限，请关闭其他串口程序。") from exc
            raise DownloadError(ErrorCode.SERIAL_UNAVAILABLE, "打开串口失败，请检查设备和驱动。") from exc

    async def connect(self) -> None:
        task = asyncio.create_task(asyncio.to_thread(self._open))
        try:
            self._serial = await asyncio.shield(task)
        except asyncio.CancelledError:
            # 取消协程不会中断系统打开操作。若句柄迟到，仍要释放它。
            task.add_done_callback(_close_late_port)
            raise
        self._watcher = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        # 拔线后驱动可能仍报告 is_open，空闲时探测输入队列，不消耗任何回执。
        while self.is_connected:
            await asyncio.sleep(0.5)
            try:
                await asyncio.to_thread(getattr, self._serial, "in_waiting")
            except OSError:
                await self.disconnect()
                return

    async def disconnect(self) -> None:
        # 拔线可能同时触发后台探测失败与读写错误，仅关闭一次。
        async with self._closing:
            if self._watcher is not None and self._watcher is not asyncio.current_task():
                self._watcher.cancel()
            if self._serial is not None:
                if self._read_task is not None:
                    await asyncio.gather(self._read_task, return_exceptions=True)
                    self._read_task = None
                await asyncio.to_thread(self._serial.close)
                self._serial = None
                self.callback(self)

    async def write(self, data: bytes) -> None:
        handle = self._serial
        if handle is None:
            raise DownloadError(ErrorCode.CONNECTION_LOST, "串口未连接。")
        # 超时可能只取消了等待协程。不能让旧读取线程跨过下一次写入，
        # 也不能把它已经取出的字节作为新命令的回复。
        if self._read_task is not None:
            await self.read()  # 丢弃已取消请求的最后一次读取结果。
        cancelled = Event()

        def send() -> int:
            # 回执无序号，不能把残留或空闲时收到的成功回执留给下一条命令。
            handle.reset_input_buffer()
            return 0 if cancelled.is_set() else handle.write(data)

        task = asyncio.create_task(asyncio.to_thread(send))
        try:
            if await asyncio.shield(task) != len(data):
                raise DownloadError(ErrorCode.DOWNLOAD_WRITE_FAILED, "串口写入不完整。")
        except asyncio.CancelledError:
            # 下载超时或被取消后，终止驱动尚未完成的写入。
            cancelled.set()
            if not task.done() and handle.is_open:
                await asyncio.to_thread(handle.cancel_write)
            await asyncio.gather(task, return_exceptions=True)
            raise
        except serial.SerialTimeoutException as exc:
            raise TimeoutError from exc
        except OSError as exc:
            await self.disconnect()
            raise DownloadError(ErrorCode.CONNECTION_LOST, "串口写入时连接已断开。") from exc

    async def read(self) -> bytes:
        if self._serial is None:
            raise DownloadError(ErrorCode.CONNECTION_LOST, "串口未连接。")
        # 协程取消不会终止驱动线程。保留这次非阻塞读取，下次写入前丢弃其结果，
        # 避免和新读取抢字节，或漏掉刚到达的半条 CRLF 回执。
        if self._read_task is None:
            self._read_task = asyncio.create_task(asyncio.to_thread(self._serial.read, 4096))
        try:
            chunk = await asyncio.shield(self._read_task)
            self._read_task = None
            return chunk
        except OSError as exc:
            await self.disconnect()
            raise DownloadError(ErrorCode.CONNECTION_LOST, "串口读取时连接已断开。") from exc


def _close_late_port(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is None:
        asyncio.get_running_loop().run_in_executor(None, task.result().close)


class MockSerialClient:
    """模拟同一套 JSON 行协议，不枚举或打开真实串口。"""

    def __init__(self, callback: Callable[[SerialClient], None]):
        self.callback = callback
        self.is_connected = False
        self._file_mode = False
        self._reply = b""

    async def connect(self) -> None:
        self.is_connected = True

    async def disconnect(self) -> None:
        self.is_connected = self._file_mode = False
        self._reply = b""
        self.callback(self)

    async def write(self, data: bytes) -> None:
        if not self.is_connected:
            raise ConnectionError("模拟串口尚未连接。")
        payload = json.loads(data)
        if not data.endswith(b"\n") or data.count(b"\n") != 1:
            raise ValueError("串口命令应为单行 JSON。")
        if payload == {"command": "select_mode", "params": {"mode": "file"}}:
            self._file_mode = True
            self._reply = b"[0]\r\n"
        elif self._file_mode and payload.get("command") == "upload_script":
            self._reply = b"{[0]}\r\n"
        else:
            raise ValueError("模拟串口收到无效指令或指令顺序错误。")

    async def read(self) -> bytes:
        reply, self._reply = self._reply, b""
        return reply


class MockSerialBackend:
    mode = BackendMode.MOCK

    async def discover(self) -> list[SerialPort]:
        return [SerialPort("COM5", "SIMULATED-ICRobot-Serial", TARGET_VID, 0x7523, "MOCK")]

    def client(self, device: SerialPort, callback: Callable[[SerialClient], None], timeout: float) -> MockSerialClient:
        return MockSerialClient(callback)
