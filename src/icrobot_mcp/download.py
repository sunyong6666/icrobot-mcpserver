"""BLE 专用下载协议。长度按 UTF-8 字节计算，长度和 CRC 均高字节在前。"""

import asyncio
from typing import Final

from .bluetooth import DOWNLOAD_MODE, STATUS_UUID, WRITE_UUID, Client
from .enums import DeviceStatus, DownloadStage, ErrorCode
from .transfer import MAX_PROGRAM_BYTES, DownloadError, DownloadProgress, encode_program, validate_slot


CHUNK_SIZE: Final = 500
PACKET_TIMEOUT: Final = 5.0


def crc16(data: bytes) -> int:
    """从 0xFFFF 开始，逐字节异或并按固件算法向右移位。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def _with_crc(raw: bytes) -> bytes:
    # 校验范围包括指令头，不包含 CRC 自身。
    return raw + crc16(raw).to_bytes(2, "big")


END_PACKET: Final = _with_crc(b"\xbb\x02")


def start_packet(slot: int, length: int) -> bytes:
    validate_slot(slot)
    if type(length) is not int or not 1 <= length <= MAX_PROGRAM_BYTES:
        raise ValueError("程序长度必须在 1–65535 字节之间。")
    return _with_crc(bytes((0xBB, 0x01, slot)) + length.to_bytes(2, "big"))


def data_packet(chunk: bytes) -> bytes:
    if not 1 <= len(chunk) <= CHUNK_SIZE:
        raise ValueError("每个数据包必须包含 1–500 字节的程序数据。")
    return _with_crc(b"\xaa\x02" + chunk)


class DownloadChannel:
    """每条 BLE 连接独享一个通知通道，每次最多等待一个包的回执。"""

    def __init__(self, client: Client):
        self.client = client
        self._mode_sent = False
        self._pending: asyncio.Future[bytes | None] | None = None

    async def open(self) -> None:
        # 每条新连接独享一个通道。已切换模式的设备不会再响应重复的 CC 02。
        if self._mode_sent:
            return
        await self.client.start_notify(STATUS_UUID, self._notify)
        # 模式切换只有两个字节，无 CRC，也无需等 FFF2 通知。
        await self.client.write_gatt_char(WRITE_UUID, DOWNLOAD_MODE, response=True)
        self._mode_sent = True

    async def upload(self, data: bytes, slot: int, progress: DownloadProgress) -> None:
        # 先让已入队的旧通知在没有等待者时处理完。
        await asyncio.sleep(0)
        progress.stage = DownloadStage.START
        await self.exchange(start_packet(slot, len(data)))
        progress.stage = DownloadStage.DATA
        for offset in range(0, len(data), CHUNK_SIZE):
            chunk = data[offset:offset + CHUNK_SIZE]
            await self.exchange(data_packet(chunk))
            progress.bytes_sent += len(chunk)
            progress.packets_sent += 1
        progress.stage = DownloadStage.END
        await self.exchange(END_PACKET)

    def _notify(self, _sender: object, data: bytearray) -> None:
        # 不缓存空闲期间收到的通知，也不让重复通知提前确认下一包。
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(bytes(data))

    def connection_lost(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(None)

    async def exchange(self, packet: bytes) -> None:
        if self._pending is not None:
            raise DownloadError(ErrorCode.BUSY, "蓝牙仍在等待上一个包的回执。")
        # 有些固件会在 GATT 写入返回前就通知，必须先创建等待对象。
        self._pending = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(PACKET_TIMEOUT):
                await self.client.write_gatt_char(WRITE_UUID, packet, response=True)
                reply = await self._pending
        finally:
            self._pending = None

        if reply is None:
            raise DownloadError(ErrorCode.CONNECTION_LOST, "下载时蓝牙连接已断开。")
        # 单次驱动读数异常只中止本次下载，是否断线交由连接管理器复核。
        try:
            online = self.client.is_connected
        except Exception:
            online = False
        if not online:
            raise DownloadError(ErrorCode.DOWNLOAD_INTERRUPTED, "下载时蓝牙状态异常，本次下载结果未确认。")
        # 仅接受完整的单字节通知，不能把多字节消息的首字节误当成成功。
        if reply == bytes([DeviceStatus.SUCCESS]):
            return
        if reply == bytes([DeviceStatus.FAILED]):
            raise DownloadError(ErrorCode.DEVICE_DOWNLOAD_FAILED, "设备报告下载失败。", DeviceStatus.FAILED)
        if reply == bytes([DeviceStatus.TIMEOUT]):
            raise DownloadError(ErrorCode.DEVICE_DOWNLOAD_TIMEOUT, "设备报告下载超时。", DeviceStatus.TIMEOUT)
        raise DownloadError(ErrorCode.INVALID_STATUS, "FFF2 返回的下载状态无效。")
