"""MCP 对外状态及错误码。枚举值与既有 JSON、FFF2 通知保持一致。"""

from enum import IntEnum, StrEnum


class BackendMode(StrEnum):
    REAL = "real"
    MOCK = "mock"


class ConnectionState(StrEnum):
    """蓝牙连接状态。断开失败时仍保留连接句柄。"""

    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    DISCONNECT_FAILED = "disconnect_failed"


class DownloadState(StrEnum):
    """本次连接的下载进度，不表示程序是否正在运行。"""

    IDLE = "idle"
    DOWNLOADING = "downloading"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class DeviceStatus(IntEnum):
    """FFF2 单字节回执：0 成功、1 下载失败、2 设备超时。无有效回执时用 None。"""

    SUCCESS = 0
    FAILED = 1
    TIMEOUT = 2


class DisconnectReason(StrEnum):
    CONNECTION_LOST = "connection_lost"
    CONNECT_FAILED = "connect_failed"
    USER_REQUESTED = "user_requested"
    SERVER_SHUTDOWN = "server_shutdown"


class ConnectionStage(StrEnum):
    CONNECT = "connect"
    DOWNLOAD_MODE = "download_mode"


class DownloadStage(StrEnum):
    START = "start"
    DATA = "data"
    END = "end"


class ErrorCode(StrEnum):
    """业务错误码，和 MCP 参数校验错误、设备原始回执分开。"""

    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    SERVER_CLOSED = "SERVER_CLOSED"
    BUSY = "BUSY"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    BLUETOOTH_UNAVAILABLE = "BLUETOOTH_UNAVAILABLE"
    DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
    SCAN_TIMEOUT = "SCAN_TIMEOUT"
    SCAN_FAILED = "SCAN_FAILED"
    SCAN_REQUIRED = "SCAN_REQUIRED"
    CONNECTION_LIMIT = "CONNECTION_LIMIT"
    CONNECT_TIMEOUT = "CONNECT_TIMEOUT"
    CONNECT_FAILED = "CONNECT_FAILED"
    DOWNLOAD_MODE_FAILED = "DOWNLOAD_MODE_FAILED"
    UNKNOWN_DEVICE = "UNKNOWN_DEVICE"
    NOT_CONNECTED = "NOT_CONNECTED"
    CONNECTION_LOST = "CONNECTION_LOST"
    DISCONNECT_REQUIRED = "DISCONNECT_REQUIRED"
    DISCONNECT_FAILED = "DISCONNECT_FAILED"
    DOWNLOAD_TIMEOUT = "DOWNLOAD_TIMEOUT"
    DOWNLOAD_WRITE_FAILED = "DOWNLOAD_WRITE_FAILED"
    DEVICE_DOWNLOAD_FAILED = "DEVICE_DOWNLOAD_FAILED"
    DEVICE_DOWNLOAD_TIMEOUT = "DEVICE_DOWNLOAD_TIMEOUT"
    INVALID_STATUS = "INVALID_STATUS"
