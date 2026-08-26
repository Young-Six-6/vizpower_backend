
"""Web 登录（courseList.action）自测：按原版 VPWebLoginMgr/IniReader 语义验证 INI 响应。

运行： PYTHONPATH=. python tests/test_weblogin.py
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import backend.weblogin as wl_mod                       # noqa: E402
from backend import keygen as keygen_mod                  # noqa: E402
from backend.scenario import Scenario, load_config      # noqa: E402
from backend.server import SimContext                   # noqa: E402
from backend.web import WebState, start_web_thread      # noqa: E402

PASS = 0


def check(cond: bool, name: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)


class IniReader:
    """镜像原版 vizpower.common.IniReader 的解析语义（Java Properties 大小写敏感）。"""

    def __init__(self, text: str) -> None:
        self.sections = {}
        section = None
        for raw in text.splitlines():
            line = raw.strip()
            m = re.match(r"\[(.*)\]", line)
            if m:
                section = m.group(1)
                self.sections[section] = {}
            elif section is not None and line and not line.startswith(";"):
                i = line.find("=")
                if i > 0:
                    self.sections[section][line[:i].strip()] = line[i + 1:].strip()

    def getValue(self, section, name, default=""):
        return self.sections.get(section, {}).get(name, default)

    def getSection(self, section):
        return self.sections.get(section)


def make_cfg(tmp: str) -> dict:
    cfg = load_config(overrides_path=os.path.join(tmp, "settings_overrides.json"))
    cfg["rooms"] = {"count": 2, "meeting_ids": [55, 56], "base_meeting_id": 55,
                    "auto_create": True, "overflow": "reuse_first",
                    "meetings": [
                        {"meeting_id": 55, "subject": "定制课程A", "chairman": "定制讲师A",
                         "duration_s": 3600, "before_s": 300, "listen_type": 3, "nick": "小明A"},
                        {"meeting_id": 56, "subject": "定制课程B", "chairman": "定制讲师B",
                         "duration_s": 999, "before_s": 120, "listen_type": 1, "nick": "小明B"},
                    ]}
    cfg["replay"] = {"enabled": True, "count": 2, "dir": os.path.join(tmp, "replays"), "prefix": "replay"}
    cfg["server"] = dict(cfg["server"]); cfg["server"]["public_server_ip"] = "192.168.3.3"
    cfg["weblogin"] = dict(cfg.get("weblogin", {}) or {})
    cfg["weblogin"].update({"user_name": "测试张三", "meeting_prefix": "测试课表",
                            "meeting_chairman": "李老师", "charset": "utf-8",
                            "replay_files_per_course": 1})
    cfg["course_access"] = {"enabled": True, "default_policy": "all",
                            "teacher_all_courses": True, "users": {}}
    # 本套件不带真实凭据访问 /courseList.action：不依赖 shipped sim_config 认证段，
    # 且预写 overrides 的 auth=any，保证 POST 后重载配置仍关闭校验（认证细节见 test_auth.py）
    cfg["auth"] = {"enabled": True, "mode": "any"}
    return cfg


def main() -> None:
    tmp = tempfile.mkdtemp(prefix="simvz_wl_")
    cfg = make_cfg(tmp)
    ov_file = os.path.join(tmp, "settings_overrides.json")
    with open(ov_file, "w", encoding="utf-8") as f:
        json.dump({"auth": {"enabled": True, "mode": "any"}}, f, ensure_ascii=False)

    # ---- 1) LoginAndCourseList：关键段与值 ----
    text = wl_mod.build(cfg, ctx=None, mode="LoginAndCourseList",
                        user="zhangsan", host="192.168.3.3:8080")
    r = IniReader(text)
    check(r.getValue("result", "result") == "1" and r.getValue("resultend", "resultend") == "1",
          "[result] result=1 + 独立 [resultend] resultend=1（checkINIData 判定段）")
    check(r.getValue("MiscInfo", "NeedReplayInfo") == "LoginAndCourseList",
          "[MiscInfo] NeedReplayInfo=LoginAndCourseList")
    check(r.getValue("update", "updatedirurl") == "http://192.168.3.3:8080/",
          "[update] updatedirurl 指向 8080 根")
    cfg_8081 = json.loads(json.dumps(cfg))
    cfg_8081["server"]["use_http_8081"] = True
    cfg_8081["server"]["update_http_port"] = 8081
    r_8081 = IniReader(wl_mod.build(
        cfg_8081, ctx=None, mode="LoginAndCourseList",
        user="zhangsan", host="192.168.3.3:4100"))
    check(r_8081.getValue("update", "updatedirurl") == "http://192.168.3.3:8081/" and
          r_8081.getValue("mt1001", "DocURL") == "http://192.168.3.3:8081/documents?",
          "替代端口开启：即使从 4100 登录，updatedirurl/DocURL 仍统一指向 8081")
    check(r.getValue("userinfo2", "name") == "zhangsan",
          "[userinfo2] name 读到登录用户名（checkINIData 判据）")
    cfg["auth"]["display_names"] = {"zhangsan": "名单张三"}
    named = IniReader(wl_mod.build(cfg, ctx=None, mode="LoginAndCourseList",
                                   user="zhangsan", host="192.168.3.3:8080"))
    check(named.getValue("userinfo2", "name") == "名单张三" and
          named.getValue("userinfo1", "username") == "名单张三",
          "Web 登录姓名来自密码认证的学生名单")
    cfg["auth"]["display_names"] = {}
    check(r.getValue("userinfo1", "classname") == "调试一班",
          "[userinfo1] classname 用于顶部用户信息")
    mt = r.getValue("list", "mtid", "")
    check(mt == "1001,1002", "[list] mtid=1001,1002 对应两个房间")
    check(r.getValue("mt1001", "MeetId") == "55" and r.getValue("mt1002", "MeetId") == "56",
          "[mt100*].MeetId = 房间会议ID（入会用）")
    check(r.getValue("mt1001", "Meeting-Subject") == "定制课程A" and
          r.getValue("mt1002", "Meeting-Subject") == "定制课程B",
          "[mt<idx>] Meeting-Subject 按 rooms.meetings 逐房间生效")
    check(r.getValue("mt1001", "Meeting-Subject") == "定制课程A", "rooms.meetings 55 覆盖标题")
    check(r.getValue("mt1001", "Meeting-Chairman") == "定制讲师A", "rooms.meetings 55 覆盖主讲")
    check(r.getValue("mt1001", "listenType") == "3", "rooms.meetings listen_type 覆盖")
    check(r.getValue("mt1001", "NickName") == "小明A", "rooms.meetings nick 覆盖")
    check(r.getValue("mt1002", "Meeting-Duration") == "00:16:39", "rooms.meetings duration_s=999 -> 00:16:39")
    # ---- 入会前置字段（App 端 loadLoginInfoFromProperties/login 依赖，缺一即“toast 后无动作”）----
    check(r.getValue("mt1001", "ServerIP") == "192.168.3.3",
          "[mt<idx>] ServerIP = 入会登录服地址（缺了 MeetingMgr.login() 空串直接 return，不拨号）")
    check(r.getValue("mt1001", "DocURL") == "http://192.168.3.3:8080/documents?",
          "[mt<idx>] DocURL 非空，客户端开放课件/拍照入口")
    check(r.getValue("mt1001", "EastimateTime") == "60",
          "[mt<idx>] EastimateTime 为分钟整数（原版按分钟解析，写日期串会解析成 0）")
    check(r.getValue("mt1001", "Meeting-AddTime") == "0",
          "[mt<idx>] Meeting-AddTime 为结束宽限分钟（原版按分钟解析）")
    try:
        import datetime as _dt
        _start = _dt.datetime.strptime(r.getValue("mt1001", "MeetStartTime")[:19], "%Y-%m-%d %H:%M:%S")
        _stop = _start + _dt.timedelta(minutes=60)
        check(_stop > _dt.datetime.now(), "[mt<idx>] MeetStartTime+EastimateTime 仍在进行中（checkMeetingEnd 不拦截点击）")
    except Exception as _e:  # noqa: BLE001
        check(False, f"[mt<idx>] MeetStartTime/EastimateTime 时间窗解析失败: {_e}")
    check(r.getValue("ReplayCourseList", "List") == "1,2" and
          r.getValue("ReplayCourse1", "CourseID"), "[ReplayCourseList]+[ReplayCourse<N>] 回放课")
    check(r.getSection("ReplayFileList") is None, "LoginAndCourseList 不应带 ReplayFileList")

    # ---- 2) 各模式分支 ----
    t2 = wl_mod.build(cfg, ctx=None, mode="MeetingListOnly", user="u1", host="h:1")
    r2 = IniReader(t2)
    check(r2.getValue("MiscInfo", "NeedReplayInfo") == "MeetingListOnly",
          "MeetingListOnly 模式回显")
    check(r2.getSection("ReplayCourseList") is None, "MeetingListOnly 不带回放段")
    t3 = wl_mod.build(cfg, ctx=None, mode="ReplayCourseList", page=1, user="u1", host="h:1")
    r3 = IniReader(t3)
    check(r3.getValue("MiscInfo", "NeedReplayInfo") == "ReplayCourseList" and
          r3.getValue("ReplayCourseList", "Page") == "1" and
          r3.getValue("ReplayCourseList", "IsLastPage") == "1",
          "ReplayCourseList 分页段")
    check(r3.getSection("mt1001") is None and r3.getSection("list") is None,
          "ReplayCourseList 不带会议段")
    t4 = wl_mod.build(cfg, ctx=None, mode="ReplayFileList", course_id="9001", user="u1", host="h:1")
    r4 = IniReader(t4)
    _enc_url = r4.getValue("ReplayFile1", "URL")
    _dec_url = keygen_mod.decode_url(_enc_url) if _enc_url else ""
    _ft = r4.getValue("ReplayFile1", "FileTime")
    check(r4.getValue("ReplayFileList", "List") == "1" and
          r4.getValue("ReplayFileList", "CourseID") == "9001" and      # 原版按此 key 聚合课程文件
          r4.getValue("ReplayFile1", "CourseID") == "9001" and
          r4.getValue("ReplayFile1", "PlayState") == "2" and
          r4.getValue("ReplayFile1", "Title") and
          _ft.isdigit() and int(_ft) == 120 and                         # FileTime 是视频时长秒数
          _dec_url.endswith(".wrf") and "192.168.3.3" in _dec_url,
          "ReplayFileList 文件段（List/CourseID/PlayState/FileTime/KeyGen URL 指向 192.168.3.3 的 .wrf）")

    # ---- 2b) 学生只保存课程 ID 映射，不复制 WRF，也不能枚举未分配课程 ----
    cfg["course_access"] = {"enabled": True, "default_policy": "none",
                            "teacher_all_courses": True, "users": {"u1": [9000]}}
    limited = IniReader(wl_mod.build(cfg, ctx=None, mode="ReplayCourseList",
                                     page=1, user="u1", host="h:1"))
    check(limited.getValue("ReplayCourseList", "List") == "1" and
          limited.getValue("ReplayCourse1", "CourseID") == "9000" and
          limited.getSection("ReplayCourse2") is None,
          "课程分配：学生只看到映射到自己的 CourseID")
    denied = IniReader(wl_mod.build(cfg, ctx=None, mode="ReplayFileList",
                                    course_id="9001", user="u1", host="h:1"))
    check(denied.getSection("ReplayFileList") is None,
          "课程分配：未授权 CourseID 不返回 ReplayFileList")
    cfg["course_access"] = {"enabled": True, "default_policy": "all",
                            "teacher_all_courses": True, "users": {}}

    # ---- 2c) 直播课按会议 ID 分配；会议定义不复制，只过滤课程列表 ----
    cfg["meeting_access"] = {"enabled": True, "default_policy": "none",
                             "teacher_all_meetings": True, "users": {"u1": [55]}}
    live_limited = IniReader(wl_mod.build(cfg, ctx=None, mode="MeetingListOnly", user="u1", host="h:1"))
    check(live_limited.getValue("list", "mtid") == "1001" and
          live_limited.getValue("mt1001", "MeetId") == "55" and
          live_limited.getSection("mt1002") is None,
          "直播课程分配：学生只看到映射到自己的会议室")
    cfg["meeting_access"] = {"enabled": True, "default_policy": "all",
                             "teacher_all_meetings": True, "users": {}}

    # ---- 3) 编码：utf-8 与 gbk 均可被 ASCII 结构正确解析 ----
    for charset in ("utf-8", "gbk"):
        cfg["weblogin"]["charset"] = charset
        t = wl_mod.build(cfg, ctx=None, mode="LoginAndCourseList", user="张三丰", host="h:1")
        raw = t.encode(charset)
        back = raw.decode(charset)
        rr = IniReader(back)
        check(rr.getValue("result", "result") == "1" and
              rr.getValue("userinfo2", "name") == "张三丰",
              f"charset={charset} 编码往返解析一致")

    # ---- 4) HTTP 冒烟：/courseList.action 真实路由 ----
    # HTTP 路由固定输出 GBK，以兼容原版 Android 客户端。
    cfg["weblogin"]["charset"] = "gbk"
    scenario = Scenario.from_config(cfg)
    ctx = SimContext(sessions={}, handlers={}, cfg=cfg, scenario=scenario)
    state = WebState(cfg, ctx_getter=lambda: ctx, overrides_path=ov_file)
    web = start_web_thread(state, "127.0.0.1", 0)
    http_port = web.server_address[1]

    def http_get(path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}{path}", timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    st, body = http_get("/courseList.action?uid=%E5%BC%A0%E4%B8%89&pwd2=x&salt=1&wxbm=1&needReplayInfo=LoginAndCourseList")
    check(st == 200 and b"[result]" in body and b"MeetId=55" in body,
          "HTTP GET /courseList.action 200 + INI 关键段")
    with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/courseList.action?uid=t&needReplayInfo=LoginAndCourseList", timeout=5) as r0:
        ctype0 = r0.headers.get("Content-Type", "")
    check("octet-stream" in ctype0, f"Content-Type 默认 application/octet-stream (got {ctype0})")
    rr = IniReader(body.decode("gbk"))
    check(rr.getValue("userinfo2", "name") == "张三", "uid 参数 URL 解码后写入 userinfo2")
    st2, body2 = http_get("/courseList.action?uid=a&needReplayInfo=ReplayCourseList&CoursePage=1")
    rr2 = IniReader(body2.decode("gbk"))
    check(st2 == 200 and rr2.getValue("ReplayCourseList", "Page") == "1",
          "HTTP 分页 ReplayCourseList 路由")

    # ---- 5) POST /api/settings 保存 weblogin -> 热生效 ----
    req = urllib.request.Request(
        f"http://127.0.0.1:{http_port}/api/settings",
        data=json.dumps({"weblogin": {"charset": "utf-8", "user_name": "热改学生",
                                     "meeting_prefix": "热改课", "meeting_chairman": "王老师",
                                     "meeting_duration_s": 1800, "meeting_before_s": 60,
                                     "listen_type": 3, "content_type": "text/plain"}}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        api = json.loads(resp.read().decode("utf-8"))
    check(api.get("ok") is True and api.get("cfg", {}).get("weblogin", {}).get("user_name") == "热改学生",
          "POST /api/settings 保存成功（weblogin 入白名单）")
    st3, body3 = http_get("/courseList.action?needReplayInfo=LoginAndCourseList")  # 不带 uid，取配置显示名
    with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/courseList.action?needReplayInfo=LoginAndCourseList", timeout=5) as r3r:
        ctype3 = r3r.headers.get("Content-Type", "")
    rr3 = IniReader(body3.decode("gbk"))
    # 姓名热更新；传输编码和 MIME 固定为原版客户端兼容值。
    # 标题/时长来自 rooms.meetings（同源，不随 weblogin 兜底改）。
    check(rr3.getValue("userinfo2", "name") == "热改学生" and "octet-stream" in ctype3 and
          rr3.getValue("mt1001", "Meeting-Subject") == "模拟课堂 1" and
          rr3.getValue("mt1001", "Meeting-Total-time") == "00:40:00" and
          rr3.getValue("mt1001", "listenType") == "0",
          "保存后：登录名/content_type 热更新，课程展示仍由 rooms.meetings 同源决定")
    web.shutdown()

    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    main()
