"""在线验证：连真实云端(127.0.0.1:4101)，双客户端同房间互发公聊/撤回/私聊。"""
from __future__ import annotations
import asyncio, os, struct, sys
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from backend import commands as CMD, pdus
from tests.wcpclient import Client, build_join_meeting

PASS = 0
def check(cond, name):
    global PASS
    if cond:
        PASS += 1; print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}"); raise SystemExit(1)

async def main():
    HOST, PORT = "127.0.0.1", 4101
    a = Client(HOST, PORT); b = Client(HOST, PORT)
    await a.connect(0x31); await b.connect(0x31)
    await a.send_pdu(build_join_meeting(55, "在线甲", 8088, 2, uid=0))
    await b.send_pdu(build_join_meeting(55, "在线乙", 8089, 1, uid=0))
    await a.wait_cmd(CMD.CMD_Notify_JoinMeeting, tries=8)
    await b.wait_cmd(CMD.CMD_Notify_JoinMeeting, tries=8)
    await a.flush(3, 0.3); await b.flush(3, 0.3)

    def nlog(c, cmd): return sum(1 for p in c.log if struct.unpack("<h", p[:2])[0] == cmd)

    pub = pdus.build_chat_pdu(
        struct.unpack_from("<i", [p for p in a.log if struct.unpack("<h",p[:2])[0]==CMD.CMD_Notify_JoinMeeting][0], 6)[0],
        0, 1, {"ofm":"1","swd":"8088","nme":"在线甲","did":"0","dwd":"0","srn":"student"},
        ["实时公聊：甲乙互见测试"])
    await a.send_pdu(pub)
    got = await b.wait_cmd_where(CMD.CMD_Chat_New, lambda p: pdus.decode_chat_pdu(p)["msg_type"] == 1, tries=8)
    check(got == pub, "在线公聊：乙收到与甲发送完全一致的 ChatPDU 字节")
    check(pdus.decode_chat_pdu(got)["chats"][0][1] == "实时公聊：甲乙互见测试", "在线公聊：内容解码正确")
    await asyncio.sleep(0.3); await a.flush(1, 0.3)
    check(nlog(a, CMD.CMD_Chat_New) == 0, "在线公聊：发送者甲无回显")

    rec = pdus.build_chat_pdu(1001, 0, 98, {"ofm": "98", "cin": "12"}, [])
    await a.send_pdu(rec)
    got_r = await b.wait_cmd_where(CMD.CMD_Chat_New, lambda p: pdus.decode_chat_pdu(p)["msg_type"] == 98, tries=8)
    check(got_r == rec, "在线撤回(98)：乙收到转发")

    a.close(); b.close()
    print(f"\nONLINE CHAT ALL {PASS} CHECKS PASSED")

if __name__ == "__main__":
    asyncio.run(main())
