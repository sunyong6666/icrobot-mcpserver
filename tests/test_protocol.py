"""固定报文由固件配套的 JavaScript 算法独立生成，防止收发两端同时弄错字节序。"""

import pytest

from icrobot_mcp.download import END_PACKET, crc16, data_packet, encode_program, start_packet


def test_firmware_vectors():
    assert crc16(b"123456789") == 0x4B37
    assert start_packet(1, 600) == bytes.fromhex("BB 01 01 02 58 BD 90")
    assert start_packet(5, 65535) == bytes.fromhex("BB 01 05 FF FF 56 D0")
    assert start_packet(1, 6) == bytes.fromhex("BB 01 01 00 06 25 10")
    assert data_packet(encode_program("你好")) == bytes.fromhex("AA 02 E4 BD A0 E5 A5 BD E5 1A")
    assert data_packet(b"A" * 500) == b"\xaa\x02" + b"A" * 500 + b"\xe9\x7e"
    assert END_PACKET == bytes.fromhex("BB 02 81 F2")


def test_program_preserves_source_and_counts_utf8_bytes():
    assert encode_program("  # 示例\r\n") == "  # 示例\r\n".encode("utf-8")
    assert len(encode_program("教" * 21845)) == 65535
    with pytest.raises(ValueError):
        encode_program("教" * 21846)


@pytest.mark.parametrize("length", [0, -1, 65536])
def test_invalid_length(length):
    with pytest.raises(ValueError):
        start_packet(1, length)


@pytest.mark.parametrize("length", [0, 501])
def test_invalid_chunk(length):
    with pytest.raises(ValueError):
        data_packet(b"A" * length)
