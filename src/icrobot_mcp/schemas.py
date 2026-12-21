"""MCP 输入、设备快照及输出契约。内部蓝牙句柄不属于对外数据。"""

from typing import Annotated

from pydantic import Field
from typing_extensions import NotRequired, TypedDict

from .enums import (
    BackendMode, ConnectionStage, ConnectionState, DeviceStatus, DisconnectReason,
    DownloadStage, DownloadState, ErrorCode,
)


# 输入保留原有参数名、类型和中文说明，具体业务边界仍由管理器校验。
ScanTimeout = Annotated[float, Field(description="扫描时长，单位为秒，范围 1–30。")]
NameFilter = Annotated[
    str | None, Field(description="可选的设备名称片段，忽略大小写，最多 128 个字符。")
]
ScannedDeviceId = Annotated[
    str, Field(description="最近一次扫描返回的完整 device_id，不能填设备名称或列表序号。")
]
ConnectTimeout = Annotated[float, Field(description="连接超时时间，单位为秒，范围 1–60。")]
KnownDeviceId = Annotated[str, Field(description="本次服务运行期间尝试连接过的设备 ID。")]
Program = Annotated[str, Field(description="完整程序原文，按 UTF-8 发送，最多 65535 字节。")]
ProgramSlot = Annotated[int, Field(strict=True, description="写入的程序坑位，1–5，默认 1，可能覆盖原程序。")]
DownloadTimeout = Annotated[float, Field(description="整次下载的超时时间，单位为秒，范围 1–300。")]


class ScannedDevice(TypedDict):
    """扫描到的广播信息，设备名称不是可信身份。"""

    device_id: str
    name: str | None
    rssi: int | None
    service_uuids: list[str]
    connected: bool


class DeviceSnapshot(TypedDict):
    """连接管理器的单台设备记录，也是状态查询和连接列表共用的快照。"""

    device_id: str
    name: str | None
    state: ConnectionState
    connected: bool
    protocol_verified: Annotated[bool, Field(description="本次连接曾完整下载成功，不代表程序已运行。")]
    disconnect_reason: DisconnectReason | None
    download_mode_sent: Annotated[bool, Field(description="已发出切换下载模式指令，无设备回执。")]
    download_state: DownloadState


class ErrorInfo(TypedDict):
    code: ErrorCode
    message: str
    retryable: bool


class ToolResult(TypedDict):
    """不同结果分支缺失的键用 NotRequired；只有明确允许空值的字段使用 None。"""

    mode: BackendMode
    ok: bool
    error: NotRequired[ErrorInfo]


class ScanResult(ToolResult, total=False):
    devices: list[ScannedDevice]
    count: int
    cache_ttl_seconds: float
    message: str


class StatusResult(ToolResult, total=False):
    device: DeviceSnapshot


class ConnectResult(StatusResult, total=False):
    already_connected: bool
    message: str
    stage: ConnectionStage
    cleanup_complete: bool


class DisconnectResult(StatusResult, total=False):
    already_disconnected: bool


class DownloadResult(ToolResult, total=False):
    device_id: str
    slot: int
    bytes_sent: Annotated[int, Field(description="设备已确认的数据字节数。")]
    packets_sent: Annotated[int, Field(description="已确认的数据包数，不含开始包和结束包。")]
    device_status: DeviceStatus | None
    message: str
    stage: DownloadStage
    reconnect_required: bool


class ConnectionsResult(ToolResult):
    devices: list[DeviceSnapshot]
    connected_count: int
    max_connections: int
