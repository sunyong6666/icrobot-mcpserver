"""两种通道共用的程序校验、下载进度与错误；不包含任何硬件协议。"""

from dataclasses import dataclass
from typing import Final, Protocol

from .enums import DeviceStatus, DownloadStage, ErrorCode


MAX_PROGRAM_BYTES: Final = 0xFFFF


def encode_program(program: str) -> bytes:
    """保留程序原文和换行，禁止截断长度后写入设备。"""
    if not isinstance(program, str) or not program:
        raise ValueError("program 必须是非空程序文本。")
    try:
        data = program.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("program 无法编码为 UTF-8。") from exc
    if len(data) > MAX_PROGRAM_BYTES:
        raise ValueError("程序长度超过 65535 个 UTF-8 字节。")
    return data


def validate_slot(slot: int) -> None:
    if type(slot) is not int or not 1 <= slot <= 5:
        raise ValueError("slot 必须是 1–5 之间的整数。")


@dataclass
class DownloadProgress:
    """只累计已经收到有效确认的程序字节和数据包。"""

    stage: DownloadStage = DownloadStage.START
    bytes_sent: int = 0
    packets_sent: int = 0


class DownloadError(Exception):
    """设备报错或回执格式错误。没有收到有效回执时不虚构状态码。"""

    def __init__(self, code: ErrorCode, message: str, status: DeviceStatus | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


class Channel(Protocol):
    @property
    def can_attempt_recovery(self) -> bool: ...
    async def recover(self) -> bool: ...
    async def open(self) -> None: ...
    async def upload(self, data: bytes, slot: int, progress: DownloadProgress) -> None: ...
    def connection_lost(self) -> None: ...
