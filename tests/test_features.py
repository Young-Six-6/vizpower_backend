"""功能扩展自测：心跳主动推送、成员列表(EX/EXOrder)、举手/状态位、禁言/发言、录制课、
服务端通知(ServerNotifyPDU)、成员统计、离会广播、App更新HTTP、管理控制台、详细日志。

运行： PYTHONPATH=. python tests/test_features.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD          # noqa: E402
from backend import admin as admin_mod       # noqa: E402
from backend import http_update              # noqa: E402
from backend import pdus                     # noqa: E402
from backend.codec import Stream             # noqa: E402
from backend.handlers import build_handlers  # noqa: E402
from backend.logx import CapturingHandler, setup as setup_logging  # noqa: E402
from backend.scenario import Scenario, load_config  # noqa: E402
from backend.server import SimContext, _handle_conn  # noqa: E402
from tests.wcpclient import (                # noqa: E402
    Client,
    build_allow_speak,
    build_deny_speak,
    build_get_server_info,
    build_join_meeting,
    build_keep_alive,
    build_leave_meeting,
    build_request_all_students,
    build_status_info,
)

PASS = 0


def check(cond: bool, name: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)


async def main() -> None:
    cap = setup_logging(level="INFO", hex_dump=True, capture=True)  # 接收 capture handler 供日志断言


    cfg = load_config()
    for m in (cfg.get("rooms", {}).get("meetings") or []):
        m.pop("presenter_name", None)  # 该字段仅用于课程列表主讲小字；本测试无需覆盖
    cfg["keepalive"]["push_interval_s"] = 0.4
    cfg["record"]["push_interval_s"] = 0.3
    cfg["record"]["default_state"] = "off"
    cfg["mute"]["initial_muted_webuids"] = [7002]
    cfg["notify_pushes"] = [{
        "start_delay_s": 0.2, "interval_s": 0.0, "type": 2,
        "info_map": {"mtid": "55", "tid": "2", "msj": "自动推送课程"},
    }]
    scenario = Scenario.from_config(cfg)
    sessions: dict = {}
    handlers = build_handlers(sessions, "127.0.0.1", 0, scenario=scenario)
    ctx = SimContext(sessions=sessions, handlers=handlers, cfg=cfg, scenario=scenario)

    login_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "login", handlers, sessions), "127.0.0.1", 0)
    meeting_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "meeting", handlers, sessions), "127.0.0.1", 0)
    login_port = login_server.sockets[0].getsockname()[1]
    meeting_port = meeting_server.sockets[0].getsockname()[1]
    handlers["login"].meeting_port = meeting_port

    scenario_task = asyncio.create_task(scenario.run(ctx))

    # ---- App 更新 HTTP ----
    updater = http_update.start_update_thread(cfg, "127.0.0.1", 0)
    http_port = updater.server_address[1]

    # ---- 管理控制台 ----
    admin_srv = await asyncio.start_server(
        lambda r, w: admin_mod.on_admin_conn(ctx, r, w), "127.0.0.1", 0)
    admin_port = admin_srv.sockets[0].getsockname()[1]

    async def login_and_join(nick: str, web: int, role: int) -> tuple[int, Client]:
        c = Client("127.0.0.1", login_port)
        await c.connect(65)
        await c.send_pdu(build_get_server_info(55, nick, web, role))
        pdu = await c.wait_cmd(CMD.CMD_GETSERVERINFORESEX_PDU)
        s = Stream(pdu[2:])
        s.read_int16()
        s.read_int32()
        port = s.read_int16()
        c.close()
        s2 = Client("127.0.0.1", port)
        await s2.connect(49)
        await s2.send_pdu(build_join_meeting(55, nick, web, role))
        pdu2 = await s2.wait_cmd(CMD.CMD_Notify_JoinMeeting)
        s3 = Stream(pdu2[2:])
        s3.read_int32()
        return s3.read_int32(), s2

    # 1) 老师 + 两个学生入会
    teacher_uid, teacher = await login_and_join("赵老师", 7001, 1)
    stu1_uid, stu1 = await login_and_join("小明", 7002, 2)   # 初始禁言(web=7002)
    stu2_uid, stu2 = await login_and_join("小红", 7003, 2)
    check(teacher_uid > 0 and stu1_uid > 0 and stu2_uid > 0, "三人入会成功")

    await teacher.wait_cmd(CMD.CMD_Notify_UserJoinEX)
    await teacher.wait_cmd(CMD.CMD_Notify_UserJoinExOrder)
    check(True, "老师收到成员名单 EX")
    check(True, "老师收到成员名单 EXOrder")
    await teacher.flush()
    roster = teacher.last_of(CMD.CMD_Notify_UserJoinEX)
    s = Stream(roster[2:])
    total = s.read_int32()
    n = s.read_int32()
    nicks = []
    for _ in range(n):
        s.read_int32(); s.read_int16(); s.read_int32()
        nicks.append(s.read_str())
        s.read_int64(); s.read_int32()
    check(total == 3 and "赵老师" in nicks and "小明" in nicks and "小红" in nicks,
          f"名单含三人 {nicks}")

    # 2) 初始禁言：web=7002 的学生入会即收到 NotifyDenySpeak
    deny = await stu1.wait_cmd(CMD.CMD_Notify_DenySpeak)
    s = Stream(deny[2:])
    check(s.read_int32() == stu1_uid, "初始禁言学生收到 NotifyDenySpeak")

    # 3) 心跳：客户端主动发 + 服务端主动推送
    await stu2.send_pdu(build_keep_alive(stu2_uid, 7003, 1))
    pdu = await stu2.wait_cmd(CMD.CMD_NOTIFY_KeepAliveData)
    s = Stream(pdu[2:])
    check(s.read_int32() == stu2_uid, "心跳应答(回执) uid 正确")
    # 服务端主动推送（学生未再发包，仅靠 keepalive push）
    before = stu2.count_of(CMD.CMD_NOTIFY_KeepAliveData)
    await stu2.flush(rounds=6, timeout=0.5)
    await asyncio.sleep(0.9)
    await stu2.flush(rounds=6, timeout=0.5)
    after = stu2.count_of(CMD.CMD_NOTIFY_KeepAliveData)
    check(after > before, f"服务端主动心跳推送 {before} -> {after}")

    # 4) 举手/状态位：学生发状态(举手 bit32) -> 老师收到 EX 广播
    await stu2.send_pdu(build_status_info(stu2_uid, stu2_uid, 32, 32))
    pdu = await teacher.wait_cmd(CMD.CMD_Notify_UserStatusInfoEX)
    s = Stream(pdu[2:])
    ecnt = s.read_int32()
    found = False
    for _ in range(ecnt):
        uid = s.read_int32()
        status = s.read_int32()
        mask = s.read_int32()
        if uid == stu2_uid and (status & 32):
            found = True
    check(found, "老师收到举手状态 EX(bit32)")
    resp = await admin_mod.handle_line(ctx, "members")
    check("小红" in resp and "status=举手" in resp, "admin members 显示举手状态")

    # 5) 禁言/发言：老师禁言 stu2 -> stu2 收到 NotifyDenySpeak；解除 -> NotifyAllowSpeak
    await teacher.send_pdu(build_deny_speak(stu2_uid, teacher_uid))
    pdu = await stu2.wait_cmd(CMD.CMD_Notify_DenySpeak)
    s = Stream(pdu[2:])
    check(s.read_int32() == stu2_uid, "被禁言学生收到 NotifyDenySpeak")
    await teacher.send_pdu(build_allow_speak(stu2_uid, teacher_uid))
    pdu = await stu2.wait_cmd(CMD.CMD_Notify_AllowSpeak)
    s = Stream(pdu[2:])
    uid = s.read_int32()
    target = s.read_int32()
    check(uid == stu2_uid, "解除禁言学生收到 NotifyAllowSpeak")

    # 6) 录制课：开录 -> 全员收到 ServerNotifyPDU(type=3 RECORD_INFO)
    await admin_mod.handle_line(ctx, "record on")
    pdu = await teacher.wait_cmd_where(
        CMD.CMD_SERVER_NOTIFY_PDU,
        lambda p: Stream(p[2:]).read_int16() == 3)
    s = Stream(pdu[2:])
    wtype = s.read_int16()
    info = s.read_str_str_map()
    check(wtype == 3 and "RS" in info, f"录制课通知 type={wtype} map={info}")
    await admin_mod.handle_line(ctx, "record off")

    # 7) 自动服务端通知（MEETINFO type=2 计划推送）
    pdu = await teacher.wait_cmd(CMD.CMD_SERVER_NOTIFY_PDU)
    s = Stream(pdu[2:])
    wtype = s.read_int16()
    info = s.read_str_str_map()
    check(wtype == 2 and info.get("msj") == "自动推送课程", f"计划推送 type={wtype}")

    # 8) 成员统计：老师查询 -> 收到两个学生的统计
    await teacher.send_pdu(build_request_all_students())
    pdu = await teacher.wait_cmd(CMD.CMD_Notify_RequestAllStudentsInfoForClass)
    s = Stream(pdu[2:])
    n = s.read_int32()
    nicks2 = []
    for _ in range(n):
        s.read_int64()
        s.read_int16(); s.read_int16(); s.read_int16(); s.read_int16()
        nicks2.append(s.read_str())
        s.read_int32()
    complete = s.read_bool()
    check(n == 2 and "小明" in nicks2 and "小红" in nicks2 and complete,
          f"成员统计 n={n} {nicks2}")

    # 9) 离会：老师离开 -> 学生收到 NotifyLeaveMeeting + 新名单
    await teacher.send_pdu(build_leave_meeting(teacher_uid))
    pdu = await stu1.wait_cmd(CMD.CMD_Notify_LeaveMeeting)
    s = Stream(pdu[2:])
    uid = s.read_int32()
    left_total = s.read_int32()
    check(uid == teacher_uid and left_total == 2, f"离会广播 uid={uid} total={left_total}")
    await stu1.wait_cmd(CMD.CMD_Notify_UserJoinEX)  # 新名单（重发）
    check(True, "离会后收到刷新名单")

    # 10) App 更新 HTTP：android.ini + APK 下载 + 404
    def http_get(path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}{path}", timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""
    st, body = http_get("/android.ini")
    ini_text = body.decode("gbk", errors="replace")
    check(st == 200 and "APKFileName=vizpower_sim.apk" in ini_text
          and "NewVersionCode=" in ini_text and "SupportVersionCode=" in ini_text,
          "HTTP 更新模块返回 android.ini")
    st2, body2 = http_get("/vizpower_sim.apk")
    check(st2 == 200 and len(body2) > 0, f"HTTP 更新模块返回 APK({len(body2)}B)")
    st3, _ = http_get("/missing.file")
    check(st3 == 404, "HTTP 未知文件 404")

    # 11) 管理控制台 TCP 冒烟
    r, w = await asyncio.open_connection("127.0.0.1", admin_port)
    banner = (await r.readline()).decode()
    check("SimVizpower console" in banner, "管理台 banner")
    w.write(b"members\n")
    await w.drain()
    member_lines = []
    try:
        while len(member_lines) < 8:
            line = (await asyncio.wait_for(r.readline(), 1.0)).decode()
            if not line:
                break
            member_lines.append(line)
    except asyncio.TimeoutError:
        pass
    w.write(b"quit\n")
    await w.drain()
    bye = (await asyncio.wait_for(r.readline(), 2)).decode()
    w.close()
    joined_members = "".join(member_lines)
    check(len(member_lines) >= 2 and "小红" in joined_members and "小明" in joined_members
          and bye.startswith("bye"), "管理台 members + quit 正常")

    # 12) 详细日志断言
    joined = "\n".join(cap.lines)
    check("[S→C] CMD_Notify_UserStatusInfoEX" in joined, "日志含[S→C]状态广播")
    check("[C→S] CMD_Notify_UserStatusInfo" in joined, "日志含[C→S]状态上报")
    check("hex=" in joined, "日志含 hex 转储")
    check("fields: uid=" in joined, "日志含字段明细")

    scenario_task.cancel()
    login_server.close()
    meeting_server.close()
    admin_srv.close()
    await login_server.wait_closed()
    await meeting_server.wait_closed()
    await admin_srv.wait_closed()
    updater.shutdown()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())

