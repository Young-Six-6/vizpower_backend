"""公聊/私聊/撤回/删除转发自测：双客户端入会同房间，验证 ChatPDU(-32198) 转发规则。

运行： PYTHONPATH=. python tests/test_chat.py
"""
from __future__ import annotations

import asyncio
import os
import struct
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD                  # noqa: E402
from backend import pdus                             # noqa: E402
from backend.handlers import build_handlers          # noqa: E402
from backend.server import _handle_conn              # noqa: E402
from tests.wcpclient import Client, build_join_meeting  # noqa: E402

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


async def main() -> None:
    sessions: dict = {}
    servers, handlers = [], None
    async def meet_conn(r, w):
        await _handle_conn(r, w, "meeting", handlers, sessions, None)
    meeting_server = await asyncio.start_server(meet_conn, "127.0.0.1", 0)
    meeting_port = meeting_server.sockets[0].getsockname()[1]
    handlers = build_handlers(sessions, "127.0.0.1", meeting_port, scenario=None)

    a = Client("127.0.0.1", meeting_port)
    b = Client("127.0.0.1", meeting_port)
    await a.connect(0x31)
    await b.connect(0x31)
    await a.send_pdu(build_join_meeting(55, "甲同学", 8088, 2))
    await b.send_pdu(build_join_meeting(55, "乙同学", 8089, 1))
    await a.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    await b.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    await a.flush(2); await b.flush(2)

    def nlog(c: Client, cmd: int) -> int:
        return sum(1 for p in c.log if cmd_of(p) == cmd)

    # 1) 学生公聊：其他成员收到服务端权威消息；学生本人不回显，避免与本地气泡重复
    props = {"ofm": "1", "swd": "8088", "nme": "甲同学", "did": "0", "dwd": "0", "srn": "student"}
    pub = pdus.build_chat_pdu(1001, 0, 1, props, ["大家好，这是公聊"])
    await a.send_pdu(pub)
    got = await b.wait_cmd(CMD.CMD_Chat_New, tries=6)
    got_decoded = pdus.decode_chat_pdu(got)
    assigned_cin = int(got_decoded["props"].get("cin", "0"))
    check(got_decoded["chats"][0][1] == "大家好，这是公聊" and assigned_cin > 0
          and int(got_decoded["props"].get("tms", "0")) > 0,
          "公聊：乙收到正文及服务端分配的 cin/tms")
    await asyncio.sleep(0.2); await a.flush(1, 0.2)
    check(nlog(a, CMD.CMD_Chat_New) == 0, "学生公聊：发送者无服务端回显，避免重复消息")

    # 2) 入场聊天初始化包：正文为空、只有 cin=0，不得产生空白消息。
    before_a, before_b = nlog(a, CMD.CMD_Chat_New), nlog(b, CMD.CMD_Chat_New)
    empty = pdus.build_chat_pdu(1001, 1001, 1, {"cin": "0"}, [])
    await a.send_pdu(empty)
    await asyncio.sleep(0.2); await a.flush(1, 0.2); await b.flush(1, 0.2)
    check(nlog(a, CMD.CMD_Chat_New) == before_a and nlog(b, CMD.CMD_Chat_New) == before_b,
          "入场初始化：空正文 ChatPDU 被丢弃，不产生空白消息")

    # 3) 解码验证：内容/字段正确
    d = pdus.decode_chat_pdu(got)
    check(d["source"] == 1001 and d["msg_type"] == 1 and d["props"]["swd"] == "8088"
          and d["chats"][0][1] == "大家好，这是公聊", "解码：来源/类型/昵称/内容正确")

    # 教师端不可靠地本地显示自己的正文，仍需服务端回显。
    teacher_pub = pdus.build_chat_pdu(1002, 0, 1,
                                      {"ofm": "1", "swd": "8089", "nme": "乙同学"},
                                      ["教师自己的公聊"])
    await b.send_pdu(teacher_pub)
    teacher_own = await b.wait_cmd_where(
        CMD.CMD_Chat_New,
        lambda p: pdus.decode_chat_pdu(p)["chats"][0][1] == "教师自己的公聊",
        tries=6,
    )
    teacher_to_student = await a.wait_cmd_where(
        CMD.CMD_Chat_New,
        lambda p: pdus.decode_chat_pdu(p)["chats"][0][1] == "教师自己的公聊",
        tries=6,
    )
    check(teacher_own == teacher_to_student, "教师公聊：本人和学生均收到服务端消息")

    # 4) 撤回/删除也是广播（允许无正文）
    recall = pdus.build_chat_pdu(1001, 1001, 98,
                                 {"swd": "8088", "cin": str(assigned_cin), "tme": "12:00:00 "}, [])
    await a.send_pdu(recall)
    got_r = await b.wait_cmd_where(CMD.CMD_Chat_New, lambda p: pdus.decode_chat_pdu(p)["msg_type"] == 98, tries=6)
    recall_decoded = pdus.decode_chat_pdu(got_r)
    check(recall_decoded["props"].get("cin") == str(assigned_cin)
          and int(recall_decoded["props"].get("tms", "0")) > 0,
          "撤回(98)：乙收到目标 cin 和服务端撤回时间戳")
    got_r_self = await a.wait_cmd_where(CMD.CMD_Chat_New, lambda p: pdus.decode_chat_pdu(p)["msg_type"] == 98, tries=6)
    check(got_r_self == got_r, "撤回(98)：发送者也收到相同回显")

    delete = pdus.build_chat_pdu(1001, 1001, 99,
                                 {"swd": "8088", "cin": str(assigned_cin), "tme": "12:00:00 "}, [])
    await a.send_pdu(delete)
    got_d = await b.wait_cmd_where(CMD.CMD_Chat_New,
                                   lambda p: pdus.decode_chat_pdu(p)["msg_type"] == 99,
                                   tries=6)
    check(pdus.decode_chat_pdu(got_d)["props"].get("cin") == str(assigned_cin),
          "删除(99)：目标成员收到可匹配正文的 cin")

    # 5) 私聊：丙发 -> 只有目标乙收到
    c2 = Client("127.0.0.1", meeting_port)
    await c2.connect(0x31)
    await c2.send_pdu(build_join_meeting(55, "丙同学", 8090, 2))
    await c2.wait_cmd(CMD.CMD_Notify_JoinMeeting, tries=6)
    uid_b = None
    for p in b.log:
        if cmd_of(p) == CMD.CMD_Notify_JoinMeeting:
            uid_b = struct.unpack_from("<i", p, 6)[0]
            break
    priv = pdus.build_chat_pdu(1003, uid_b, 2, {"ofm": "2", "swd": "8090", "nme": "丙同学"}, ["只给乙"])
    before_a = nlog(a, CMD.CMD_Chat_New)
    await c2.send_pdu(priv)
    got_p = await b.wait_cmd_where(CMD.CMD_Chat_New, lambda p: pdus.decode_chat_pdu(p)["msg_type"] == 2, tries=6)
    got_p_decoded = pdus.decode_chat_pdu(got_p)
    check(got_p_decoded["chats"][0][1] == "只给乙"
          and int(got_p_decoded["props"].get("cin", "0")) > assigned_cin,
          "私聊：目标乙收到正文及服务端聊天序号")
    await asyncio.sleep(0.2)
    check(nlog(c2, CMD.CMD_Chat_New) == 0 and nlog(a, CMD.CMD_Chat_New) == before_a,
          "私聊：甲/丙均不收到（只转目标）")

    # 6) -32199 提问：不再 unhandled，记账不回声
    q = struct.pack("<h", CMD.CMD_ASK_QUESTION) + b"\x00" * 12
    await a.send_pdu(q)
    await asyncio.sleep(0.3)
    check(nlog(a, CMD.CMD_ASK_QUESTION) == 0, "提问(-32199)：仅记账，不回显给发送者")

    c2.close(); b.close(); a.close()
    meeting_server.close(); await meeting_server.wait_closed()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
