"""共享的最小 WCP 客户端 + 各功能模块的 PDU 构造器（对齐原版 encode）。"""
from __future__ import annotations

import asyncio
import io
import os
import struct
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD      # noqa: E402
from backend import config               # noqa: E402
from backend.codec import Stream, make_data_payload, wrap_frame  # noqa: E402


def cmd_of(pdu: bytes) -> int:
    return struct.unpack("<h", pdu[:2])[0]


class Client:
    """最小 WCP 客户端：与服务端相同的线协议，维护收到的 PDU 日志。"""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._buf = bytearray()
        self.log: list[bytes] = []

    async def connect(self, con_type: int) -> None:
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        self.writer.write(b"\x31")
        await self.writer.drain()
        reply = await self.reader.readexactly(8)
        assert reply == b"WCP 200.", reply
        await self._frame(bytes([con_type]))

    async def _frame(self, payload: bytes) -> None:
        self.writer.write(wrap_frame(make_data_payload(payload)))
        await self.writer.drain()

    async def send_pdu(self, pdu: bytes) -> None:
        await self._frame(pdu)

    async def recv_pdus(self, timeout: float = 3.0) -> list[bytes]:
        while True:
            parsed = self._drain()
            if parsed:
                self.log.extend(parsed)
                return parsed
            chunk = await asyncio.wait_for(self.reader.read(4096), timeout)
            if not chunk:
                raise EOFError("closed")
            self._buf += chunk

    async def wait_cmd(self, cmd: int, tries: int = 8, timeout: float = 2.0) -> bytes:
        for _ in range(tries):
            first = self.first_of(cmd)
            if first is not None:
                return first
            await self.recv_pdus(timeout)
        raise AssertionError(f"cmd {cmd} not received; log={[cmd_of(p) for p in self.log]}")

    async def wait_cmd_where(self, cmd: int, pred, tries: int = 8, timeout: float = 2.0) -> bytes:
        """等待日志中出现满足 pred 的指定命令 PDU。"""
        for _ in range(tries):
            for p in self.log:
                if cmd_of(p) == cmd and pred(p):
                    return p
            await self.recv_pdus(timeout)
        raise AssertionError(f"cmd {cmd} satisfying pred not received")

    async def flush(self, rounds: int = 4, timeout: float = 0.4) -> None:
        for _ in range(rounds):
            parsed = self._drain()
            if parsed:
                self.log.extend(parsed)
            try:
                chunk = await asyncio.wait_for(self.reader.read(4096), timeout)
                if not chunk:
                    break
                self._buf += chunk
            except asyncio.TimeoutError:
                break

    def first_of(self, cmd: int) -> bytes | None:
        for p in self.log:
            if cmd_of(p) == cmd:
                return p
        return None

    def last_of(self, cmd: int) -> bytes | None:
        found = None
        for p in self.log:
            if cmd_of(p) == cmd:
                found = p
        return found

    def count_of(self, cmd: int) -> int:
        return sum(1 for p in self.log if cmd_of(p) == cmd)

    def close(self) -> None:
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
            self.writer = None

    def _drain(self) -> list[bytes]:
        bio = io.BytesIO(bytes(self._buf))
        out: list[bytes] = []
        consumed = 0
        while True:
            start = bio.tell()
            head = bio.read(1)
            if not head:
                break
            if head[0] != 2:
                consumed = bio.tell()
                continue
            hdr = bio.read(3)
            if len(hdr) < 3:
                bio.seek(start)
                break
            length = int.from_bytes(hdr[1:3], "little")
            payload = bio.read(length)
            if len(payload) < length:
                bio.seek(start)
                break
            consumed = bio.tell()
            if payload and payload[0] == 1:
                body = payload[1:]
                if len(body) >= 2:
                    out.append(body)
        if consumed:
            del self._buf[:consumed]
        return out


# ---------- PDU 构造器 ----------

def build_get_server_info(meeting_id: int, nick: str, web_uid: int, role: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_GETSERVERINFOEX2_PDU)
    s.write_int32(config.PDU_VERSION)
    s.write_int_set([])
    s.write_int32(meeting_id)
    s.write_str(nick)
    s.write_int64(web_uid)
    s.write_int32(0)
    s.write_byte(1)
    s.write_byte(1)
    s.write_int32(1)
    s.write_int16(role)
    s.write_str_str_map({"CODE2": "", "XPP": "", "KSM": ""})
    return s.getvalue()


def build_join_meeting(meeting_id: int, nick: str, web_uid: int, role: int, uid: int = 0) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_JoinMeeting)
    s.write_int32(config.PDU_VERSION)
    s.write_int32(meeting_id)
    s.write_int32(uid)
    s.write_str(nick)
    s.write_int32(0)
    s.write_int64(web_uid)
    s.write_int32(0)
    s.write_int16(role)
    s.write_int32(0)
    s.write_int16(1)
    s.write_int32(1)
    s.write_byte_str_map({})
    return s.getvalue()


def build_keep_alive(uid: int, web_uid: int = 0, status: int = 0) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_KeepAliveData)
    s.write_int32(uid)
    s.write_int64(web_uid)
    s.write_int16(status)
    return s.getvalue()


def build_status_info(source_uid: int, uid: int, status: int, mask: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserStatusInfo)
    s.write_int32(source_uid)
    s.write_int32(uid)
    s.write_int32(status & 0xFFFFFFFF)
    s.write_int32(mask & 0xFFFFFFFF)
    return s.getvalue()


def build_status_mass(source_uid: int, status: int, mask: int, uids: list[int]) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserStatusInfoMass)
    s.write_int32(source_uid)
    s.write_int32(status & 0xFFFFFFFF)
    s.write_int32(mask & 0xFFFFFFFF)
    s.write_int32(len(uids))
    for uid in uids:
        s.write_int32(uid)
    return s.getvalue()


def build_allow_speak(uid: int, source: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_AllowSpeak)
    s.write_int32(uid)
    s.write_int32(source)
    return s.getvalue()


def build_deny_speak(uid: int, source: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_DenySpeak)
    s.write_int32(uid)
    s.write_int32(source)
    return s.getvalue()


def build_request_all_students() -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_RequestAllStudentsInfoForClass)
    return s.getvalue()


def build_leave_meeting(uid: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_LeaveMeeting)
    s.write_int32(uid)
    return s.getvalue()


def build_request_naming(uid: int, b_time: int = 20) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_RequestNaming)
    s.write_int32(uid)
    s.write_byte(b_time)
    s.write_byte_str_map({})
    return s.getvalue()


def build_reply_naming(uid: int, b_time: int = 2) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_ReplyNaming)
    s.write_int32(uid)
    s.write_byte(b_time)
    s.write_byte_str_map({})
    s.write_byte_bytes_map({2: b"\x01\x02\x03\x04" * 8})
    return s.getvalue()
