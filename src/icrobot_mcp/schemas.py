"""MCP 输入、设备快照及输出契约。内部通信句柄不属于对外数据。"""

from typing import Annotated

from pydantic import Field
from typing_extensions import NotRequired, TypedDict

from .enums import (
    BackendMode, ConnectionStage, ConnectionState, DeviceStatus,
    DownloadStage, ErrorCode, Transport,
)


# 输入保留原有参数名、类型和中文说明，具体业务边界仍由管理器校验。
ScanTimeout = Annotated[float, Field(description="扫描时长，单位为秒，范围 1–30。")]
NameFilter = Annotated[
    str | None, Field(description="可选的设备名称片段，忽略大小写，最多 128 个字符。")
]
ScannedDeviceId = Annotated[
    str, Field(description="最近一次扫描返回的完整 device_id，不能填设备名称或列表序号。")
]
PortName = Annotated[str, Field(description="最近一次串口列表中的 port 原值，如 COM5，不是 serial:COM5。")]
ExpectedDeviceId = Annotated[
    str | None, Field(description="建议传入核对过的完整 device_id；当前连接不一致时拒绝写入。")
]
ConnectTimeout = Annotated[float, Field(description="连接超时时间，单位为秒，范围 1–60。")]
KnownDeviceId = Annotated[str, Field(description="本次服务运行期间尝试连接过的设备 ID。")]
Program = Annotated[str, Field(description="完整程序原文，按 UTF-8 发送，最多 65535 字节。")]
ProgramSlot = Annotated[int, Field(
    strict=True, description="下载坑位 1–5。新任务默认 1，可能覆盖原程序。仅用户明确选择时使用 2–5，不自动递增或沿用上一任务的坑位。")]
DownloadTimeout = Annotated[float, Field(description="整次下载的超时时间，单位为秒，范围 1–300。")]


class ScannedDevice(TypedDict):
    """扫描到的广播信息，设备名称不是可信身份。"""

    device_id: str
    name: str | None
    transport: Transport
    rssi: int | None
    service_uuids: list[str]
    connected: bool


class ScannedPort(TypedDict):
    """只返回 USB VID 匹配的候选；不等于机器人已确认下载模式。"""

    device_id: str
    transport: Transport
    port: str
    name: str | None
    vid: str
    pid: str | None
    serial_number: str | None
    connected: bool


class DeviceSnapshot(TypedDict):
    device_id: str
    transport: Transport
    state: ConnectionState


class ErrorInfo(TypedDict):
    code: ErrorCode
    message: str
    retryable: bool


class ToolResult(TypedDict):
    """不同结果分支缺失的键用 NotRequired；只有明确允许空值的字段使用 None。"""

    mode: BackendMode
    instance_id: Annotated[str, Field(description="当前 MCP 连接管理实例标识。实例变化时不能沿用旧连接记录。")]
    ok: bool
    error: NotRequired[ErrorInfo]


class ScanResult(ToolResult, total=False):
    devices: list[ScannedDevice]
    count: int
    cache_ttl_seconds: float
    message: str


class SerialScanResult(ToolResult, total=False):
    devices: list[ScannedPort]
    count: int
    cache_ttl_seconds: float
    message: str


class StatusResult(ToolResult, total=False):
    device: DeviceSnapshot


class ConnectResult(StatusResult, total=False):
    candidates: list[ScannedPort | ScannedDevice]
    transport: Transport
    already_connected: bool
    message: str
    stage: ConnectionStage
    cleanup_complete: bool


class DisconnectResult(StatusResult, total=False):
    already_disconnected: bool


class DownloadResult(StatusResult, total=False):
    serial_reply_diagnostic: Annotated[str, Field(description="串口异常行的脱敏结构或上传超时的收包统计；仅用于排障，不代表下载成功。")]
    device_id: str
    transport: Transport
    slot: int
    bytes_sent: Annotated[int, Field(description="设备已确认的数据字节数。")]
    packets_sent: Annotated[int, Field(description="BLE 为已确认数据包数；串口整份脚本确认计 1。")]
    device_status: DeviceStatus | None
    message: str
    stage: DownloadStage


class ConnectionsResult(ToolResult):
    device_id: str | None
    transport: Transport | None
    state: ConnectionState
