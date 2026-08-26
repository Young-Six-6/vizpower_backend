"""端到端自测：纯 Python 客户端模拟「登录→入会→点名→学生滑动回复→回执」。

运行： PYTHONPATH=. python tests/test_proto.py
"""
from __future__ import annotations

import asyncio
import io
import os
import struct
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD                  # noqa: E402
from backend import config                           # noqa: E402
from backend.codec import Stream, make_data_payload, wrap_frame  # noqa: E402
from backend.handlers import build_handlers          # noqa: E402
from backend.server import _handle_conn              # noqa: E402

PASS = 0


def check(cond: bool, name: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)


def cmd_of(pdu: bytes) -> int:
    return struct.unpack("<h", pdu[:2])[0]


class Client:
    """最小 WCP 客户端：仅使用与服务端相同的线协议，并维护收到的 PDU 日志。"""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._buf = bytearray()
        self.log: list[bytes] = []

    async def connect(self, con_type: int) -> None:
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        # WCP 握手：先发 0x31，等服务端回 "WCP 200."
        self.writer.write(b"\x31")
        await self.writer.drain()
        reply = await self.reader.readexactly(8)
        assert reply == b"WCP 200.", reply
        # 连接类型以数据帧形式发送（原版 lenSend 同样会加 0x01 子类型）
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

    async def flush(self, rounds: int = 4, timeout: float = 0.4) -> None:
        """尽力读取一段时间内到达的帧（用于把已写入但尚未读到的广播收齐）。"""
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

    async def wait_cmd(self, cmd: int, tries: int = 6, timeout: float = 2.0) -> bytes:
        """等待日志中出现指定命令的 PDU，返回第一份（幂等，可重复调用）。"""
        for _ in range(tries):
            first = self.first_of(cmd)
            if first is not None:
                return first
            await self.recv_pdus(timeout)
        raise AssertionError(f"cmd {cmd} not received; log={[cmd_of(p) for p in self.log]}")

    async def wait_cmd_where(self, cmd: int, pred, tries: int = 6, timeout: float = 2.0) -> bytes:
        for _ in range(tries):
            for packet in self.log:
                if cmd_of(packet) == cmd and pred(packet):
                    return packet
            await self.recv_pdus(timeout)
        raise AssertionError(f"cmd {cmd} satisfying predicate not received")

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
        return sum(1 for packet in self.log if cmd_of(packet) == cmd)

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


# ---------- 客户端侧编码（对齐原版 PDU encode） ----------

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


async def main() -> None:
    sessions: dict = {}
    handlers = build_handlers(sessions, "127.0.0.1", 0)

    login_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "login", handlers, sessions), "127.0.0.1", 0)
    meeting_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "meeting", handlers, sessions), "127.0.0.1", 0)
    login_port = login_server.sockets[0].getsockname()[1]
    meeting_port = meeting_server.sockets[0].getsockname()[1]
    handlers["login"].meeting_port = meeting_port
    print(f"login={login_port} meeting={meeting_port}")

    # 1) 老师登录 + 入会
    teacher = Client("127.0.0.1", login_port)
    await teacher.connect(65)
    await teacher.send_pdu(build_get_server_info(55, "张老师", 7001, 1))
    pdu = await teacher.wait_cmd(CMD.CMD_GETSERVERINFORESEX_PDU)
    check(True, "老师收到 GetServerInfoRes")
    s = Stream(pdu[2:])
    response = s.read_int16()
    svrip = s.read_int32()
    port = s.read_int16()
    _ = s.read_int16(), s.read_int16()
    proxy = s.read_int32()
    check(response == 0 and proxy != 0 and port == meeting_port,
          f"GetServerInfoRes 参数正确 proxy={proxy} port={port}")

    t2 = Client("127.0.0.1", port)
    await t2.connect(49)
    await t2.send_pdu(build_join_meeting(55, "张老师", 7001, 1))
    pdu = await t2.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    check(True, "老师收到 JoinMeetingRes")
    s = Stream(pdu[2:])
    dw_result = s.read_int32()
    teacher_uid = s.read_int32()
    check(dw_result == 0 and teacher_uid > 0, f"老师入会成功 uid={teacher_uid}")

    # 2) 学生登录 + 入会
    student = Client("127.0.0.1", login_port)
    await student.connect(65)
    await student.send_pdu(build_get_server_info(55, "李同学", 7002, 2))
    pdu = await student.wait_cmd(CMD.CMD_GETSERVERINFORESEX_PDU)
    check(True, "学生收到 GetServerInfoRes")
    s = Stream(pdu[2:])
    _ = s.read_int16()
    svrip = s.read_int32()
    port = s.read_int16()
    _ = s.read_int16(), s.read_int16()
    proxy = s.read_int32()
    check(response == 0 and proxy != 0, "学生 GetServerInfoRes 参数正确")

    s2 = Client("127.0.0.1", port)
    await s2.connect(49)
    await s2.send_pdu(build_join_meeting(55, "李同学", 7002, 2))
    pdu = await s2.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    check(True, "学生收到 JoinMeetingRes")
    s = Stream(pdu[2:])
    _ = s.read_int32()
    student_uid = s.read_int32()
    check(student_uid > 0, f"学生入会成功 uid={student_uid}")

    # 3) 双方应收到成员名单广播
    await t2.wait_cmd(CMD.CMD_Notify_UserJoinEX)
    await s2.wait_cmd(CMD.CMD_Notify_UserJoinEX)
    check(True, "老师收到成员名单")
    check(True, "学生收到成员名单")
    # 收齐仍在途中的广播后，名单内容取最后一次（两人均已入会后）
    await t2.flush()
    await s2.flush()
    roster = t2.last_of(CMD.CMD_Notify_UserJoinEX)
    s = Stream(roster[2:])
    total = s.read_int32()
    n = s.read_int32()
    members = []
    for _ in range(n):
        uid = s.read_int32()
        role = s.read_int16()
        status = s.read_int32()
        nick = s.read_str()
        wid = s.read_int64()
        proxy_id = s.read_int32()
        members.append((uid, role, nick))
    check(total >= 2 and n == total, f"名单 total={total} n={n}")
    nicks = [m[2] for m in members]
    check("张老师" in nicks and "李同学" in nicks, f"名单包含双方 {nicks}")

    # 4) 老师发起签到
    await t2.send_pdu(build_request_naming(teacher_uid))
    pdu = await t2.wait_cmd(CMD.CMD_RequestNamingRes)
    s = Stream(pdu[2:])
    resp_code = s.read_int32()
    naming_times = s.read_int64()
    check(resp_code == 1 and naming_times >= 1, f"发起成功 naming_times={naming_times}")

    # 5) 学生收到点名请求（转发）
    pdu = await s2.wait_cmd(CMD.CMD_RequestNaming)
    s = Stream(pdu[2:])
    req_uid = s.read_int32()
    b_time = s.read_byte()
    info = s.read_byte_str_map()
    check(req_uid == teacher_uid and b_time == 20 and info.get(1) == str(naming_times),
          f"学生收到转发点名 times={info.get(1)} bTime={b_time}")

    # 6) 学生滑动回复
    await s2.send_pdu(build_reply_naming(student_uid))
    pdu = await s2.wait_cmd(CMD.CMD_ReplyNamingRes)
    s = Stream(pdu[2:])
    check(s.read_int32() == 1, "学生收到 ReplyNamingRes 且结果为成功")

    # 7) 学生签到时老师只收到未完成进度，不能提前计入历史结果轮数
    pdu = await t2.wait_cmd_where(
        CMD.CMD_NotifyNamingInfo,
        lambda packet: packet[2] == 0 and packet[11] == 0,
    )
    s = Stream(pdu[2:])
    b_type = s.read_byte()
    start_tm = s.read_int64()
    complete = s.read_bool()
    cur = s.read_int32()
    mx = s.read_int32()
    total = s.read_int32()
    confirmed = s.read_int32()
    timeout = s.read_int32()
    n_map = s.read_int32_byte_map()
    check(b_type == 0 and not complete and cur == naming_times and mx == naming_times,
          f"过程广播 cur={cur} max={mx} type={b_type} complete={complete}")
    check(total == 1 and confirmed == 1 and timeout == 0,
          f"统计 total={total} confirmed={confirmed} timeout={timeout}")
    check(n_map.get(student_uid) == 1, f"map 中 {student_uid}=已签到")
    if start_tm <= 0:
        raise AssertionError("ullStartTM invalid")

    # 8) 结束点名后才收到完整结果，客户端可立即结束加载
    end = Stream(); end.write_int16(CMD.CMD_RequestEndNaming); end.write_int32(teacher_uid)
    await t2.send_pdu(end.getvalue())
    pdu = await t2.wait_cmd_where(
        CMD.CMD_NotifyNamingInfo,
        lambda packet: packet[2] == 0 and packet[11] == 1,
    )
    s = Stream(pdu[2:])
    end_type = s.read_byte(); s.read_int64(); end_complete = s.read_bool()
    end_cur = s.read_int32(); end_max = s.read_int32()
    end_total = s.read_int32(); end_confirmed = s.read_int32(); s.read_int32()
    end_map = s.read_int32_byte_map()
    check(end_type == 0 and end_complete and end_cur == naming_times and end_max == naming_times,
          f"结束结果 type={end_type} complete={end_complete} cur={end_cur}")
    check(end_total == 1 and end_confirmed == 1 and end_map.get(student_uid) == 1,
          "结束结果包含完整签到明细")

    # 9) 指定轮次查询返回明细(type=0)，查询 0 返回最新摘要(type=1)
    req = Stream(); req.write_int16(CMD.CMD_REQUEST_NAMINGINFO); req.write_int32(teacher_uid); req.write_int64(naming_times)
    before = t2.count_of(CMD.CMD_NotifyNamingInfo)
    await t2.send_pdu(req.getvalue())
    while t2.count_of(CMD.CMD_NotifyNamingInfo) <= before:
        await t2.recv_pdus()
    detail = t2.last_of(CMD.CMD_NotifyNamingInfo)
    check(detail[2] == 0 and detail[11] == 1, "指定轮次查询返回完整明细")
    req0 = Stream(); req0.write_int16(CMD.CMD_REQUEST_NAMINGINFO); req0.write_int32(teacher_uid); req0.write_int64(0)
    before = t2.count_of(CMD.CMD_NotifyNamingInfo)
    await t2.send_pdu(req0.getvalue())
    while t2.count_of(CMD.CMD_NotifyNamingInfo) <= before:
        await t2.recv_pdus()
    latest = t2.last_of(CMD.CMD_NotifyNamingInfo)
    check(latest[2] == 1 and latest[11] == 1, "查询 0 返回最新结果摘要")

    login_server.close()
    meeting_server.close()
    await login_server.wait_closed()
    await meeting_server.wait_closed()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
