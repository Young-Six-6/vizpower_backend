"""MeetingControlCommandPDU 定向转发专项自测。"""
from __future__ import annotations

import asyncio
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD, pdus
from backend.handlers import build_handlers
from backend.server import _handle_conn
from tests.wcpclient import Client, build_join_meeting


async def join(port: int, name: str, web_uid: int, role: int) -> tuple[Client, int]:
    client = Client("127.0.0.1", port)
    await client.connect(0x31)
    await client.send_pdu(build_join_meeting(55, name, web_uid, role))
    reply = await client.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    s = pdus.Stream(reply[2:])
    assert s.read_int32() == 0
    return client, s.read_int32()


async def main() -> None:
    sessions: dict = {}
    handlers = build_handlers(sessions, "127.0.0.1", 0)
    server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "meeting", handlers, sessions, None),
        "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    teacher, teacher_uid = await join(port, "teacher", 7001, 1)
    student, student_uid = await join(port, "student", 7002, 2)
    outsider, outsider_uid = await join(port, "outsider", 7003, 2)
    await teacher.flush()
    await student.flush()
    await outsider.flush()

    # 教师点击学生摄像头：10047 必须只到目标学生。
    request = pdus.encode_meeting_control_command(
        8, teacher_uid, student_uid, 10047, 0, str(teacher_uid))
    await teacher.send_pdu(request)
    got = await student.wait_cmd_where(
        CMD.CMD_Notify_SyncControlByCMD,
        lambda p: pdus.decode_meeting_control_command(p)[3] == 10047)
    assert pdus.decode_meeting_control_command(got) == (
        8, teacher_uid, student_uid, 10047, 0, str(teacher_uid))
    sync = await teacher.wait_cmd_where(
        CMD.CMD_Notify_SyncObjectByCMD,
        lambda p: any(item[0] == "Sync2Video" and item[3] == str(student_uid)
                      for item in pdus.decode_meeting_control_info(p)[6]))
    assert sync
    await outsider.flush(rounds=2, timeout=0.2)
    assert outsider.count_of(CMD.CMD_Notify_SyncControlByCMD) == 0

    # 不允许伪造 from_user；服务端以实际会话 UID 改写。
    forged = pdus.encode_meeting_control_command(
        8, 999999, teacher_uid, 10048, 0, str(student_uid))
    await student.send_pdu(forged)
    got2 = await teacher.wait_cmd_where(
        CMD.CMD_Notify_SyncControlByCMD,
        lambda p: pdus.decode_meeting_control_command(p)[3] == 10048)
    assert pdus.decode_meeting_control_command(got2)[1] == student_uid

    # 观看 student 的回执必须返回观看者 teacher，字段为 request/video。
    allow = pdus.Stream()
    allow.write_int16(CMD.CMD_AllowVideo)
    allow.write_int32(student_uid)
    allow.write_int32(teacher_uid)
    allow.write_int16(0)
    before_student = student.count_of(CMD.CMD_Notify_AllowVideo)
    await teacher.send_pdu(allow.getvalue())
    notify = await teacher.wait_cmd(CMD.CMD_Notify_AllowVideo)
    decoded = pdus.Stream(notify[2:])
    assert (decoded.read_int32(), decoded.read_int32(), decoded.read_int32()) == (
        0, teacher_uid, student_uid)
    await student.flush(rounds=2, timeout=0.2)
    assert student.count_of(CMD.CMD_Notify_AllowVideo) == before_student

    for client in (teacher, student, outsider):
        client.close()
    server.close()
    await server.wait_closed()
    print("ALL 8 CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
