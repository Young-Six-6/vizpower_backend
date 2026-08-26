"""WCP 帧封装 + PDU 二进制原语（GBK 字符串、map/set），对齐原版 IPDU。"""
from __future__ import annotations

import struct
from io import BytesIO
from typing import Any


# --------------- 字节序 ---------------
LE = "<"

# --------------- 常量 ---------------
WCP_MAGIC_VER = 2
WCP_FRAME_TYPE = 2
WCP_DATA_TYPE_DATA = 1

LOGINSERVER_CONNECTION_TYPE_CLIENT = 65
CONNECTION_TYPE_CMD = 49

SERVER_HANDSHAKE_REPLY = b"WCP 200."  # 8 bytes


# --------------- 字节流读写器 ---------------
class Stream:
    def __init__(self, data: bytes = b"") -> None:
        self.buf = BytesIO(data)

    def read_bytes(self, n: int) -> bytes:
        out = self.buf.read(n)
        if len(out) < n:
            raise EOFError(f"need {n}, got {len(out)}")
        return out

    def read_int16(self) -> int:
        return struct.unpack(LE + "h", self.read_bytes(2))[0]

    def read_uint16(self) -> int:
        return struct.unpack(LE + "H", self.read_bytes(2))[0]

    def read_int32(self) -> int:
        return struct.unpack(LE + "i", self.read_bytes(4))[0]

    def read_uint32(self) -> int:
        return struct.unpack(LE + "I", self.read_bytes(4))[0]

    def read_int64(self) -> int:
        return struct.unpack(LE + "q", self.read_bytes(8))[0]

    def read_byte(self) -> int:
        return self.read_bytes(1)[0]

    def read_bool(self) -> bool:
        return self.read_byte() != 0

    def remaining(self) -> int:
        return len(self.buf.getvalue()) - self.buf.tell()

    def write_int16(self, v: int) -> None:
        # Java putShort / getShort：有符号 short，负命令号直接可写
        self.buf.write(struct.pack(LE + "h", int(v)))

    def write_int32(self, v: int) -> None:
        # Java putInt/getInt：按 32 位无符号掩码后可兼容大于 2^31 的 IP 数值
        self.buf.write(struct.pack(LE + "I", int(v) & 0xFFFFFFFF))

    def write_int64(self, v: int) -> None:
        self.buf.write(struct.pack(LE + "q", int(v)))

    def write_byte(self, v: int) -> None:
        self.buf.write(bytes([int(v) & 0xFF]))

    def write_bool(self, v: bool) -> None:
        self.write_byte(1 if v else 0)

    def write_str(self, s: str) -> None:
        data = s.encode("gbk")
        self.write_int16(len(data))
        self.buf.write(data)

    def read_str(self) -> str:
        n = self.read_int16()
        return self.read_bytes(n).decode("gbk", errors="replace")

    def write_int_set(self, seq: list[int]) -> None:
        self.write_byte(len(seq))
        for v in seq:
            self.write_int32(v)

    def read_int_set(self) -> list[int]:
        n = self.read_byte()
        return [self.read_int32() for _ in range(n)]

    def write_str_set(self, seq: list[str]) -> None:
        self.write_byte(len(seq))
        for s in seq:
            self.write_str(s)

    def read_str_set(self) -> list[str]:
        n = self.read_byte()
        return [self.read_str() for _ in range(n)]

    def write_str_str_map(self, m: dict[str, str]) -> None:
        self.write_byte(len(m))
        for k, v in m.items():
            self.write_str(k)
            self.write_str(v)

    def read_str_str_map(self) -> dict[str, str]:
        n = self.read_byte()
        out: dict[str, str] = {}
        for _ in range(n):
            k = self.read_str()
            out[k] = self.read_str()
        return out

    def write_byte_str_map(self, m: dict[int, str]) -> None:
        self.write_byte(len(m))
        for k, v in m.items():
            self.write_byte(k)
            self.write_str(v)

    def write_byte_bytes_map(self, m: dict[int, bytes]) -> None:
        self.write_byte(len(m))
        for k, v in m.items():
            self.write_byte(k)
            self.write_int16(len(v))
            self.buf.write(v)

    def read_byte_str_map(self) -> dict[int, str]:
        n = self.read_byte()
        out: dict[int, str] = {}
        for _ in range(n):
            k = self.read_byte()
            out[k] = self.read_str()
        return out

    def read_byte_bytes_map(self) -> dict[int, bytes]:
        n = self.read_byte()
        out: dict[int, bytes] = {}
        for _ in range(n):
            k = self.read_byte()
            nlen = self.read_int16()
            out[k] = self.read_bytes(nlen)
        return out

    def write_int32_byte_map(self, m: dict[int, int]) -> None:
        self.write_byte(len(m))
        for k, v in m.items():
            self.write_int32(k)
            self.write_byte(v)

    def read_int32_byte_map(self) -> dict[int, int]:
        n = self.read_byte()
        out: dict[int, int] = {}
        for _ in range(n):
            k = self.read_int32()
            out[k] = self.read_byte()
        return out

    def getvalue(self) -> bytes:
        return self.buf.getvalue()


def pdu_bytes(cmd: int, payload: bytes) -> bytes:
    return struct.pack(LE + "h", cmd) + payload


# --------------- WCP 帧 ---------------
def wrap_frame(payload: bytes) -> bytes:
    """构建一帧：version=2 type=2 length(LE uint16) + payload。

    媒体视频关键帧可能超过 32767 字节；WCP 线上的长度字段是无符号
    16 位。旧实现使用有符号 short，音频正常但大视频帧会在转发时失败。
    """
    if len(payload) > 0xFFFF:
        raise ValueError(f"WCP frame too large: {len(payload)} > 65535")
    return struct.pack(LE + "BBH", WCP_MAGIC_VER, WCP_FRAME_TYPE, len(payload)) + payload


def make_data_payload(inner: bytes) -> bytes:
    return bytes([WCP_DATA_TYPE_DATA]) + inner


def read_exact(bio: BytesIO, n: int) -> bytes | None:
    data = bio.read(n)
    return data if len(data) == n else None
