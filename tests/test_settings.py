"""图形设置页/设置覆盖/多会议室/回放数据源自测。

运行： PYTHONPATH=. python tests/test_settings.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD          # noqa: E402
from backend import replay as replay_mod     # noqa: E402
from backend import settings as settings_mod # noqa: E402
from backend.codec import Stream             # noqa: E402
from backend.handlers import build_handlers  # noqa: E402
from backend.scenario import Scenario, load_config  # noqa: E402
from backend.server import SimContext, _handle_conn  # noqa: E402
from backend.web import WebState, start_web_thread   # noqa: E402
from tests.wcpclient import Client, build_get_server_info, build_join_meeting  # noqa: E402

PASS = 0


def check(cond: bool, name: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)


async def login_and_join(login_port: int, meeting_id: int, nick: str,
                         web: int, role: int, sessions: dict, handlers: dict) -> tuple[int, Client]:
    c = Client("127.0.0.1", login_port)
    await c.connect(65)
    await c.send_pdu(build_get_server_info(meeting_id, nick, web, role))
    pdu = await c.wait_cmd(CMD.CMD_GETSERVERINFORESEX_PDU)
    s = Stream(pdu[2:])
    s.read_int16(); s.read_int32()
    port = s.read_int16()
    c.close()
    m = Client("127.0.0.1", port)
    await m.connect(49)
    await m.send_pdu(build_join_meeting(meeting_id, nick, web, role))
    pdu2 = await m.wait_cmd(CMD.CMD_Notify_JoinMeeting)
    s3 = Stream(pdu2[2:])
    s3.read_int32()
    uid = s3.read_int32()
    got_mid = s3.read_int32()
    return uid, got_mid, m


async def main() -> None:
    tmp = tempfile.mkdtemp(prefix="simvz_cfg_")
    ov_file = os.path.join(tmp, "settings_overrides.json")
    replay_dir = os.path.join(tmp, "replays")
    os.makedirs(replay_dir, exist_ok=True)
    for index in (1, 2):
        with open(os.path.join(replay_dir, f"replay{index}.wrf"), "wb") as replay_file:
            replay_file.write(b"FRW\x00" + bytes(32))
    cfg = load_config(overrides_path=ov_file)
    cfg["rooms"] = {"count": 2, "meeting_ids": [55, 56], "base_meeting_id": 55,
                    "auto_create": True, "overflow": "reuse_first"}
    cfg["replay"] = {"enabled": True, "count": 2, "dir": replay_dir, "prefix": "replay"}
    cfg["updater"] = {"enabled": True, "apk_dir": tmp,
                      "ini": {"apkinfo": {"APKFileName": "vizpower_sim.apk"},
                              "versioninfo": {"NewVersionName": "9.9.9",
                                              "NewVersionCode": 9999, "SupportVersionCode": 9000}}}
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

    state = WebState(cfg, ctx_getter=lambda: ctx, overrides_path=ov_file)
    web = start_web_thread(state, "127.0.0.1", 0)
    http_port = web.server_address[1]
    state.current_http_port = http_port
    switched_ports = []
    state.http_port_switcher = lambda port: (
        switched_ports.append(int(port)), setattr(state, "current_http_port", int(port)))

    def http_get(path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}{path}", timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    def http_post(path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{http_port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    # 1) 图形页可达 + API 返回配置与状态
    #    /settings 优先返回独立前端构建产物 webgui-dist/index.html（Vue SPA），缺失时回退旧内置单页
    st, body = http_get("/settings")
    html = body.decode("utf-8", "replace")
    # 框架版 SPA：index.html 为应用壳（标题由 JS 动态设置）；旧兜底单页含内置标题
    check(st == 200 and ('<div id="app">' in html or "SimVizpower 后端设置" in html),
          "图形设置页 /settings 200")
    m_src = re.search(r'src="(/assets/[^"]+\.js)"', html)
    if m_src:  # SPA：index.html 引用的静态资源需由后端正确托管
        st_js, body_js = http_get(m_src.group(1))
        check(st_js == 200 and len(body_js) > 2048, "webgui 静态资源可加载 " + m_src.group(1))
    st, body = http_get("/api/settings")
    api0 = json.loads(body.decode("utf-8"))
    check(st == 200 and api0["status"]["rooms"] and api0["status"]["rooms"][0]["meeting_id"] == 55,
          "GET /api/settings 返回房间状态")
    check(api0["status"]["replay"]["count"] == 2, "GET /api/settings 返回实际回放数量")

    # 2) 多会议室：55/56 两个房间名单隔离
    uid1, mid1, t1 = await login_and_join(login_port, 55, "王老师", 7001, 1, sessions, handlers)
    await t1.wait_cmd(CMD.CMD_Notify_UserJoinEX)
    await t1.flush()
    r1 = t1.last_of(CMD.CMD_Notify_UserJoinEX)
    s1 = Stream(r1[2:]); s1.read_int32(); n1 = s1.read_int32()
    check(uid1 > 0 and mid1 == 55 and n1 == 1, f"房间55老师入会 meeting={mid1} 名单n={n1}")
    uid2, mid2, t2 = await login_and_join(login_port, 56, "李老师", 8002, 1, sessions, handlers)
    await t2.wait_cmd(CMD.CMD_Notify_UserJoinEX)
    await t2.flush()
    r2 = t2.last_of(CMD.CMD_Notify_UserJoinEX)
    s2 = Stream(r2[2:]); s2.read_int32(); n2 = s2.read_int32()
    check(uid2 > 0 and mid2 == 56 and n2 == 1, f"房间56老师入会 meeting={mid2} 名单n={n2}")
    await t1.flush()
    got_foreign = t1.count_of(CMD.CMD_Notify_UserJoinEX)
    check(got_foreign == 1, "房间55未收到房间56的名单广播(隔离)")

    # 3) 设置覆盖：POST /api/settings 保存 + 热应用（会议室扩容 + APK + 回放 + 日志）
    with open(os.path.join(replay_dir, "replay3.wrf"), "wb") as replay_file:
        replay_file.write(b"FRW\x00" + bytes(32))
    st, res = http_post("/api/settings", {
        "rooms": {"count": 8, "meeting_ids": [55, 56, 57, 58, 59, 60, 61, 62]},
        "updater": {"enabled": True, "apk_dir": tmp,
                    "ini": {"apkinfo": {"APKFileName": "custom.apk"},
                            "versioninfo": {"NewVersionName": "9.9.9", "NewVersionCode": 8888,
                                            "SupportVersionCode": 9000}}},
        "replay": {"enabled": True, "count": 3, "dir": replay_dir},
        "logging": {"level": "DEBUG", "file": "", "hex_dump": True},
    })
    check(st == 200 and res["ok"], f"POST /api/settings 保存生效 ({res.get('message')})")
    check(ctx.meeting.rooms.count == 8 and len(ctx.meeting.rooms.rooms) >= 8,
          "会议室数量热应用 count=8")
    st_port, res_port = http_post("/api/settings", {
        "server": {"public_server_ip": "192.168.3.3", "use_http_8081": True}
    })
    check(st_port == 200 and res_port["cfg"]["server"]["use_http_8081"] is True
          and res_port["status"]["server"]["update_http_port"] == 8081
          and switched_ports[-1:] == [8081],
          "替代端口开启：配置热应用并请求监听切换到 8081")
    st, body = http_get("/android.ini")
    check(st == 200 and b"APKFileName=custom.apk" in body and b"NewVersionCode=8888" in body,
          "APK 设置生效：android.ini 含 custom.apk/8888")
    st, body = http_get("/replays.json")
    rj = json.loads(body.decode("utf-8"))
    check(st == 200 and rj["count"] == 3
          and all(":8081/replays/" in str(record.get("file_url", ""))
                  for record in rj["records"]),
          f"回放数量热应用且下载 URL 使用 8081 (files={rj['count']})")
    st, body = http_get(f"/replays/{rj['records'][0]['file']}")
    check(st == 200 and body[:4] == b"FRW\x00"
          and str(rj["records"][0].get("file_url", "")).endswith(rj["records"][0]["file"]),
          "回放文件可下载（真实 .wrf 二进制）")
    check(os.path.isfile(ov_file) and json.load(open(ov_file, encoding="utf-8"))["rooms"]["count"] == 8,
          "设置已持久化到 settings_overrides.json")

    # 认证页提交的是完整映射：删除账号/姓名/教师身份后，旧键不得因深合并复活。
    http_post("/api/settings", {"auth": {
        "users": {"old": "111", "keep": "222"},
        "display_names": {"old": "旧学生", "keep": "保留学生"},
        "roles": {"old": "teacher", "keep": "teacher"},
        "webuids": {"old": 9001, "keep": 9002},
    }})
    st_auth, res_auth = http_post("/api/settings", {"auth": {
        "users": {"keep": "222"},
        "display_names": {"keep": "保留学生"},
        "roles": {"keep": "teacher"},
        "webuids": {"keep": 9002},
    }})
    saved_auth = json.load(open(ov_file, encoding="utf-8"))["auth"]
    check(st_auth == 200 and res_auth["ok"]
          and all("old" not in saved_auth[key]
                  for key in ("users", "display_names", "roles", "webuids"))
          and ctx.cfg["auth"]["users"] == {"keep": "222"}
          and ctx.cfg["auth"]["roles"] == {"keep": "teacher"},
          "认证完整映射删除后不从 overrides 或 sim_config 基础配置复活")

    # 4) 重启等价性：load_config 合并 overrides 后房间数=8、APK名=custom.apk、回放=3
    reloaded = load_config(overrides_path=ov_file)
    check(reloaded["rooms"]["count"] == 8
           and reloaded["updater"]["ini"]["apkinfo"]["APKFileName"] == "custom.apk"
           and reloaded["replay"]["count"] == 3
           and reloaded["auth"]["users"] == {"keep": "222"},
          "覆盖重启仍生效（load_config 合并 overrides）")

    # 5) 管理台 rooms/room 命令
    from backend import admin as admin_mod
    out = await admin_mod.handle_line(ctx, "rooms")
    check("meeting_id=55" in out and "meeting_id=56" in out and "count=8" in out,
          f"管理台 rooms 列出全部房间")
    out2 = await admin_mod.handle_line(ctx, "room 56")
    check("meeting_id=56" in out2, "管理台 room 切换目标房间")

    # 6) 设置页状态含最新房间（POST 后重新读取）
    st, body = http_get("/api/settings")
    api1 = json.loads(body.decode("utf-8"))
    check(len(api1["status"]["rooms"]) >= 8 and api1["status"]["replay"]["count"] == 3
          and api1["status"]["updater"]["apk_name"] == "custom.apk",
          "GET /api/settings 反映最新设置")

    st_off, res_off = http_post("/api/settings", {"server": {"use_http_8081": False}})
    st_r0, body_r0 = http_get("/replays.json")
    rj0 = json.loads(body_r0.decode("utf-8"))
    check(st_off == 200 and res_off["status"]["server"]["update_http_port"] == 8080
          and switched_ports[-1:] == [8080] and st_r0 == 200
          and all(":8080/replays/" in str(record.get("file_url", ""))
                  for record in rj0["records"]),
          "替代端口关闭：监听与所有回放 URL 恢复原 8080")

    t1.close(); t2.close()
    login_server.close(); meeting_server.close()
    await login_server.wait_closed(); await meeting_server.wait_closed()
    web.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
