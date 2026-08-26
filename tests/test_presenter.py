"""主讲/助教角色 + 提问权限(AAQ)同步 + 入会用户名保持 专项自测。

运行： PYTHONPATH=. python tests/test_presenter.py
"""
from __future__ import annotations
import asyncio, os, struct, sys
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from backend import commands as CMD, pdus
from backend.handlers import build_handlers
from backend.server import _handle_conn
from backend.scenario import Scenario, load_config
from tests.wcpclient import Client, build_join_meeting

PASS = 0
def check(cond, name):
    global PASS
    if cond:
        PASS += 1; print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}"); raise SystemExit(1)

def cmd_of(pdu): return struct.unpack("<h", pdu[:2])[0]
def nlog(c, cmd): return sum(1 for p in c.log if cmd_of(p) == cmd)

def _sync_status_pdu(name, d1, d2=0, str_data="", dw_command=4):
    s = pdus.Stream()
    s.write_int16(CMD.CMD_Notify_SyncObjectByCMD)
    s.write_byte(dw_command)
    s.write_int32(0)   # from_user
    s.write_int32(1)   # total
    s.write_int32(0)   # pos
    s.write_int32(1)   # current_num
    s.write_int32(0)   # timestamp
    s.write_str(name); s.write_int32(d1); s.write_int32(d2); s.write_str(str_data)
    return s.getvalue()

async def main():
    cfg = load_config()
    for m in cfg.get("rooms", {}).get("meetings") or []:
        if str(m.get("meeting_id")) == "55":
            m["presenter_name"] = "主讲·王老师"
    scenario = Scenario.from_config(cfg)
    sessions = {}
    handlers = build_handlers(sessions, "127.0.0.1", 0, scenario=scenario)
    meeting_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "meeting", handlers, sessions, None),
        "127.0.0.1", 0)
    port = meeting_server.sockets[0].getsockname()[1]
    handlers["meeting"].meeting_port = port

    # 1) 第一位老师 -> 主讲 role=5
    t1 = Client("127.0.0.1", port)
    await t1.connect(0x31)
    await t1.send_pdu(build_join_meeting(55, "teacherA", 8001, 1))
    p = await t1.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    s = pdus.Stream(p[2:]); s.read_int32(); uid1 = s.read_int32(); s.read_int32(); s.read_int32(); s.read_byte(); s.read_int32(); role1 = s.read_int16()
    check(role1 == 5, f"第一位老师 role=5(主讲) got={role1}")

    # 2) 收到 -32227：主讲也是当前同步者，WRF 播放者清零
    p = await t1.wait_cmd(CMD.CMD_Notify_MeetingPrivilegeInfo)
    s = pdus.Stream(p[2:]); s.read_int32(); mask = s.read_int32(); s.read_int32(); host = s.read_int32(); sync = s.read_int32(); s.read_int32(); wrf = s.read_int32()
    check(host == uid1 and sync == uid1 and wrf == 0 and (mask & 22) == 22,
          f"-32227 host/sync=uid1 wrf=0 mask=0x{mask:x}")

    # 主讲的角色初始权限不能被服务端降为 1；原版 Presenter/Host 为 -1。
    await t1.flush(3, 0.3)
    priv_pdu = t1.last_of(CMD.CMD_Notify_PrivilegeInfoEX)
    ps = pdus.Stream(priv_pdu[2:]); pn = ps.read_int32(); teacher_priv = None
    for _ in range(pn):
        puid, pval, _pmask = ps.read_int32(), ps.read_int32(), ps.read_int32()
        if puid == uid1:
            teacher_priv = pval
    check(teacher_priv == -1, f"主讲权限保持全开 -1 got={teacher_priv}")

    # 3) presenter_name 只供课程列表使用，roster 保留账号用户名
    roster = t1.last_of(CMD.CMD_Notify_UserJoinEX)
    s = pdus.Stream(roster[2:]); s.read_int32(); n = s.read_int32()
    nicks = []
    for _ in range(n):
        uid = s.read_int32(); role = s.read_int16(); s.read_int32(); nick = s.read_str(); s.read_int64(); s.read_int32()
        nicks.append(nick)
    check("teacherA" in nicks and "主讲·王老师" not in nicks, f"主讲 roster 保留账号用户名 {nicks}")

    # 4) 第二位老师 -> 助教 role=9；host 仍 uid1
    t2 = Client("127.0.0.1", port)
    await t2.connect(0x31)
    await t2.send_pdu(build_join_meeting(55, "teacherB", 8002, 1))
    p = await t2.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    s = pdus.Stream(p[2:]); s.read_int32(); uid2 = s.read_int32(); s.read_int32(); s.read_int32(); s.read_byte(); s.read_int32(); role2 = s.read_int16()
    check(role2 == 9, f"第二位老师 role=9(助教) got={role2}")
    await t1.wait_cmd(CMD.CMD_Notify_MeetingPrivilegeInfo, tries=6)
    p = t1.last_of(CMD.CMD_Notify_MeetingPrivilegeInfo)
    s = pdus.Stream(p[2:]); s.read_int32(); s.read_int32(); s.read_int32(); host2 = s.read_int32()
    check(host2 == uid1, f"host 不变仍是第一位老师 uid={host2}")

    # 5) 学生入会
    st = Client("127.0.0.1", port)
    await st.connect(0x31)
    await st.send_pdu(build_join_meeting(55, "学生甲", 8010, 2))
    await st.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    await st.flush(4, 0.3)
    check(nlog(st, CMD.CMD_Notify_UserJoinEX) > 0, "学生收到名单")

    # 6) 主讲开提问权限：发 SET(4) AAQ=1 -> 仅其他成员收到 SEND_STATUS(5)。
    # 发送者已经在本地更新；服务端回显会让白板/窗口监听器形成反馈环。
    t1_sync_before = nlog(t1, CMD.CMD_Notify_SyncObjectByCMD)
    aa = _sync_status_pdu("AAQ", 1)
    await t1.send_pdu(aa)
    got5_st = await st.wait_cmd_where(CMD.CMD_Notify_SyncObjectByCMD, lambda p_: pdus.decode_meeting_control_info(p_)[0] == 5, tries=6)
    await t1.flush(1, 0.1)
    check(nlog(t1, CMD.CMD_Notify_SyncObjectByCMD) == t1_sync_before,
          "提问权限:发送者不收到服务端回显")
    check(pdus.decode_meeting_control_info(got5_st)[6][0][:2] == ("AAQ", 1), "提问权限:学生收到 SEND_STATUS(5) AAQ=1")

    # 7) 新学生入会 -> 立即收到状态快照(from_user!=0) 含 AAQ=1
    st2 = Client("127.0.0.1", port)
    await st2.connect(0x31)
    await st2.send_pdu(build_join_meeting(55, "学生乙", 8011, 2))
    await st2.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    got3 = await st2.wait_cmd_where(CMD.CMD_Notify_SyncObjectByCMD, lambda p_: pdus.decode_meeting_control_info(p_)[0] == 3 and pdus.decode_meeting_control_info(p_)[1] != 0, tries=6)
    items = pdus.decode_meeting_control_info(got3)[6]
    check(("AAQ", 1) in [(i[0], i[1]) for i in items], f"新学生入会即得状态快照 AAQ=1 {[(i[0], i[1]) for i in items]}")

    # 8) GET(1) 应答带存量状态
    g = pdus.Stream(); g.write_int16(CMD.CMD_Notify_SyncObjectByCMD); g.write_byte(1)
    for _ in range(5): g.write_int32(0)
    await st2.send_pdu(g.getvalue())
    got3b = await st2.wait_cmd_where(CMD.CMD_Notify_SyncObjectByCMD, lambda p_: pdus.decode_meeting_control_info(p_)[0] == 3 and pdus.decode_meeting_control_info(p_)[1] == 0, tries=6)
    itemsb = pdus.decode_meeting_control_info(got3b)[6]
    check(("AAQ", 1) in [(i[0], i[1]) for i in itemsb], f"GET(1) 应答含存量 AAQ=1 {[(i[0], i[1]) for i in itemsb]}")

    # 9) 主讲聊天也保留账号用户名，不受课程列表主讲小字影响
    await t1.flush(2, 0.3)
    pub = pdus.build_chat_pdu(uid1, 0, 1, {"ofm": "1", "swd": "8001", "nme": "teacherA", "did": "0", "dwd": "0"}, ["主讲发言"])
    await t1.send_pdu(pub)
    gotc = await st.wait_cmd_where(CMD.CMD_Chat_New, lambda p_: pdus.decode_chat_pdu(p_)["msg_type"] == 1, tries=6)
    d = pdus.decode_chat_pdu(gotc)
    check(d["props"].get("nme") == "teacherA" and d["chats"][0][1] == "主讲发言", f"主讲聊天保留账号用户名 (got {d['props'].get('nme')!r})")

    # 10) 助教离会/主讲离会 → 提升第二位为主讲
    await t1.send_pdu(build_leave_meeting(uid1))
    await t2.wait_cmd(CMD.CMD_Notify_LeaveMeeting, tries=6)
    await t2.flush(4, 0.3)
    p = t2.last_of(CMD.CMD_Notify_MeetingPrivilegeInfo)
    s = pdus.Stream(p[2:]); s.read_int32(); s.read_int32(); s.read_int32(); host3 = s.read_int32()
    check(host3 == uid2, f"主讲离会后助教被提升为主讲 host={host3}")

    for c in (t1, t2, st, st2):
        c.close()
    meeting_server.close(); await meeting_server.wait_closed()
    print(f"\nALL {PASS} CHECKS PASSED")

def build_leave_meeting(uid: int) -> bytes:
    s = pdus.Stream(); s.write_int16(CMD.CMD_LeaveMeeting); s.write_int32(uid); return s.getvalue()

if __name__ == "__main__":
    asyncio.run(main())
