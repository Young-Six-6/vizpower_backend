"""TCP 会话：WCP 握手、收帧拆包、发帧、命令解析回调（含详细收发日志）。"""
from __future__ import annotations

import asyncio
import io
import logging
import struct

from . import commands as CMD
from .codec import (
    CONNECTION_TYPE_CMD,
    SERVER_HANDSHAKE_REPLY,
    WCP_DATA_TYPE_DATA,
    make_data_payload,
    wrap_frame,
)
from .logx import PduLog

log = logging.getLogger("vizpower.session")


class Session:
    """一次 TCP 连接，负责 WCP 握手与帧级收发。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 on_pdu, prepend: bytes = b"", on_connection_type=None) -> None:
        self.reader = reader
        self.writer = writer
        self.on_pdu = on_pdu
        self.on_connection_type = on_connection_type
        self._buf = bytearray()
        self._prepend = bytes(prepend or b"")  # 混合端口已读出的首字节（如 0x31）
        self.peer = writer.get_extra_info("peername")
        self.handshake_done = False
        self.con_type: int | None = None
        self._rx_chunks = 0
        self._bulk_frames = 0

    async def run(self) -> None:
        try:
            if self._prepend:
                self._buf += self._prepend
                self._prepend = b""
                if not self.handshake_done and not self._try_handshake():
                    return
            while True:
                chunk = await self.reader.read(4096)
                if not chunk:
                    break
                self._rx_chunks += 1
                # 白板打开后可能每秒产生上百个小包。逐 TCP chunk 写 hex 会让
                # 同步日志本身成为 I/O 瓶颈；仅保留首包和周期采样。
                if self._rx_chunks <= 3 or self._rx_chunks % 1000 == 0:
                    log.info("rx %s %d B chunks=%d hex=%s", self.peer, len(chunk),
                             self._rx_chunks,
                             chunk.hex()[:160] + ("..." if len(chunk) > 80 else ""))
                self._buf += chunk
                if not self.handshake_done:
                    if not self._try_handshake():
                        return
                self._drain_frames()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("session error from %s", self.peer)
        finally:
            try:
                self.writer.close()
            except Exception:
                pass

    def _try_handshake(self) -> bool:
        if len(self._buf) < 1:
            return False
        first = self._buf[0]
        if first == CONNECTION_TYPE_CMD:  # 0x31
            del self._buf[0]
            self.send_raw(SERVER_HANDSHAKE_REPLY)
            self.handshake_done = True
            log.info("handshake ok with %s (reply WCP 200.)", self.peer)
            return True
        log.warning("handshake: first byte 0x%02x != 0x31 from %s (proceed without WCP reply)",
                   first, self.peer)
        self.handshake_done = True
        return True

    def _drain_frames(self) -> None:
        data = bytes(self._buf)
        bio = io.BytesIO(data)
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
            ftype = hdr[0]
            length = int.from_bytes(hdr[1:3], "little")
            payload = bio.read(length)
            if len(payload) < length:
                bio.seek(start)
                break
            consumed = bio.tell()
            if ftype == 2:
                self._on_frame(payload)
        if consumed:
            del self._buf[:consumed]

    def _on_frame(self, payload: bytes) -> None:
        if not payload:
            return
        if payload[0] == WCP_DATA_TYPE_DATA:
            body = payload[1:]
        else:
            body = payload
        # 连接类型只在握手后的第一条 DATA 中出现。媒体通道的后续数据
        # 也可能是极短的控制包，不能再次当成连接类型吞掉。
        if len(body) == 1 and self.con_type is None:
            self.con_type = body[0]
            log.info("connection type %d (0x%02x) from %s", self.con_type, self.con_type, self.peer)
            if self.on_connection_type is not None:
                self.on_connection_type(self.con_type)
            return
        if len(body) < 2:
            log.warning("short frame body len=%d from %s", len(body), self.peer)
            return
        try:
            cmd = struct.unpack("<h", body[:2])[0]
            if cmd in (CMD.CMD_KeepAliveData,):
                PduLog.recv(log, cmd, body)
            elif cmd in (CMD.CMD_SearchUser, CMD.CMD_StatComputeInfo,
                          CMD.CMD_Notify_SyncObjectByCMD):
                # SearchUser 会为客户端尚未清掉的旧 userID 周期重试；设备
                # 性能统计、白板窗口同步同样可能是周期包。具体处理器会做必要的低频摘要，帧层
                # 不再逐包写 hex，避免日志 I/O 反过来拖慢 App。
                pass
            elif cmd == CMD.CMD_SendBulkData:
                self._bulk_frames += 1
                if self._bulk_frames <= 5 or self._bulk_frames % 250 == 0:
                    log.info("[C→S] %s (%d) len=%d frames=%d (bulk hex suppressed)",
                             "CMD_SendBulkData", cmd, len(body), self._bulk_frames)
            elif cmd < 0:
                # 详细日志在 handler 里按命令再打字段；这里仅打帧级
                PduLog.recv(log, cmd, body)
            else:
                log.info("[C→S] raw cmd=0x%04x len=%d hex=%s", cmd & 0xFFFF, len(body), body.hex()[:120])
            self.on_pdu(body)
        except Exception as e:  # noqa: BLE001
            log.exception("pdu handler error: %s", e)

    def send_raw(self, data: bytes) -> None:
        try:
            self.writer.write(data)
        except Exception:
            pass

    def send_pdu(self, pdu: bytes) -> None:
        """pdu 已含 cmd short 头。"""
        frame = wrap_frame(make_data_payload(pdu))
        self.send_raw(frame)

    def close(self) -> None:
        try:
            self.writer.close()
        except Exception:
            pass
