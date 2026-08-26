
"""Web 登录（courseList.action）响应生成：按原版 App 的 VPWebLoginMgr 解析格式构造 INI。

原版登录不是 WCP 协议，而是 HTTP GET /courseList.action，返回 INI 文本：
[result] result=1 / resultend=1            —— 必须，否则 "登录地址错或服务器应答错误"
[MiscInfo] NeedReplayInfo=<模式>            —— 决定 checkINIData 的返回类型
[update] updatedirurl=<8080 或替代端口 8081> —— 微信版登录后还要下 android.ini
[list] mtid=<序号列表> + [mt<序号>] 段       —— 课程列表（MeetId 才是入会会议ID）
[userinfo1]/[userinfo2]                      —— 用户信息（name 非空，否则 OneUserResult）
[ReplayCourseList]+[ReplayCourse<n>]         —— 回放课程
[ReplayFileList]+[ReplayFile<n>]             —— 回放文件（点进课程后按页拉取）
"""
from __future__ import annotations

import logging
import time

from . import replay as replay_mod
from . import auth as auth_mod
from . import keygen as keygen_mod

log = logging.getLogger("vizpower.weblogin")

WEBSITE_LOGIN_DEFAULTS: dict = {
    "enabled": True,
    "charset": "gbk",            # gbk / utf-8（原版 App 按 GBK 读 INI；实测 UTF-8 会整页乱码）
    "content_type": "application/octet-stream",  # 原版 App 只看字节不看头；保守起见默认 octet-stream
    "meeting_user_id": 8088,     # [mt<idx>] userId（App 用 WebUserID==0 过滤，随意）
    "userid_prefix": 1001,       # [list] mtid 序号起点（App 按序号找 [mt1001] 段）
    "user_name": "调试学生",      # 仅无账号时的兼容回退；登录账号姓名来自 auth.display_names
    "user_project": "演示学校",   # [userinfo1/2] projectname
    "user_unit": "演示学校",      # unit
    "user_class": "调试一班",     # classname
    "meeting_prefix": "模拟课堂",  # 课程标题前缀（+编号）
    "meeting_chairman": "模拟老师",
    "meeting_duration_s": 2400,   # 时长（秒），写进 Meeting-Total-time/Course-Total-time/Meeting-Duration
    "meeting_before_s": 600,      # 开课前可进入秒数：Meeting-BeforeTime
    "listen_type": 0,             # 学生收听类型 listenType：0=学生/2=学员版本；-2=主讲(教师)
    "replay_files_per_course": 3, # 每个回放课程生成的文件数
}

MODES = ("LoginAndCourseList", "CourseListAndReplayCourseList",
         "MeetingListOnly", "ReplayCourseList", "ReplayFileList")

RIGHT_NOW = None  # 测试可注入（秒级 epoch）


def error_ini(message: str = "用户名或密码错误", errid: str = "0") -> str:
    """登录失败应答：result=1/resultend=1 + [error] message。

    对齐原版 checkINIData()（VPWebLoginMgr.java 2203-2224 行）：
    result/resultend 必须为 1，否则报“登录地址错或服务器应答错误”；
    errid 非 9/13 且 message 非空 → ResultWithError，App 直接显示 message。
    """
    return ("[result]\nresult=1\nresultend=1\n\n"
            "[resultend]\nresultend=1\n\n"
            "[error]\nerrid=%s\nmessage=%s\n" % (errid, message))


def _now() -> int:
    return int(time.time()) if RIGHT_NOW is None else int(RIGHT_NOW)


def _dur_str(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return "%02d:%02d:%02d" % (h, m, s)


def _fmt_dt(epoch: int) -> str:
    lt = time.localtime(epoch)
    return "%04d-%02d-%02d %02d:%02d:%02d.000" % lt[:6]


def meeting_ids_from_cfg(cfg: dict, ctx) -> list[int]:
    """房间会议ID：优先运行时 RoomManager（含热扩缩容结果），否则按配置推导。"""
    rooms_cfg = cfg.get("rooms", {}) or {}
    ids = [int(x) for x in rooms_cfg.get("meeting_ids", []) if str(x).strip()]
    if not ids:
        base = int(rooms_cfg.get("base_meeting_id", 55) or 55)
        count = max(1, int(rooms_cfg.get("count", 4) or 4))
        ids = [base + i for i in range(count)]
    if ctx is not None:
        try:
            meeting = ctx.meeting
            rm = getattr(meeting, "rooms", None)
            if rm is not None and getattr(rm, "meeting_ids", None):
                ids = list(rm.meeting_ids)
        except Exception:
            pass  # 测试桩/无会议上下文时退回配置推导
    return ids


def _section(lines: list[str], name: str, props: dict) -> None:
    lines.append("[%s]" % name)
    for k in ("userId",):  # 保证 userId 最先出现（对齐原版输出版本）
        if k in props:
            lines.append("%s=%s" % (k, props.pop(k)))
    for k in sorted(props):
        lines.append("%s=%s" % (k, props[k]))
    lines.append("")


def build(cfg: dict, ctx=None, mode: str = "LoginAndCourseList", user: str = "",
          host: str = "", course_id: str = "", page: int = 1) -> str:
    """生成登录/列表 INI 文本。参数对齐原版 URL 的 needReplayInfo / CoursePage / ReplayCourseID。"""
    wl = dict(WEBSITE_LOGIN_DEFAULTS)
    wl.update(cfg.get("weblogin", {}) or {})
    mode = mode or "LoginAndCourseList"
    if mode not in MODES:
        mode = "LoginAndCourseList"

    # ---- [result] 与 [update] ----
    # 注意：checkINIData 读的是 独立 [resultend] 段的 resultend（见源码 2204/2205 行），
    # 缺段会判 InvalidFormat -> "登录地址错或服务器应答错误"。双写兼容两种解析。
    lines: list[str] = []
    lines.append("[result]")
    lines.append("result=1")
    lines.append("resultend=1")
    lines.append("")
    lines.append("[resultend]")
    lines.append("resultend=1")
    lines.append("")
    configured_host = str(cfg.get("server", {}).get("public_server_ip", "") or "").strip()
    request_host = str(host or "").strip()
    # 请求可能来自 4100 混合登录端口，但所有 HTTP URL 必须统一指向专用
    # HTTP 端口，不能把请求端口 4100/旧 8080 原样带回客户端。
    request_hostname = request_host.rsplit(":", 1)[0] if ":" in request_host else request_host
    base_host = configured_host or request_hostname or "127.0.0.1"
    http_port = int(cfg.get("server", {}).get("update_http_port", 8080) or 8080)
    update_root = "http://%s:%d/" % (base_host, http_port)
    lines.append("[update]")
    lines.append("updatedirurl=%s" % update_root)
    lines.append("")
    # [MiscInfo] 原样回显客户端要求的模式，App 据此走对应解析分支
    lines.append("[MiscInfo]")
    lines.append("NeedReplayInfo=%s" % mode)
    lines.append("")

    login_uid = (user or "").strip()
    # 姓名只维护在认证页的账号名单中；Web 登录不再另存一份，避免账号与姓名漂移。
    uid_name = auth_mod.display_name(cfg, login_uid, fallback=str(wl["user_name"]))
    welcome = "欢迎使用模拟后端"

    # ---- 用户信息：userinfo1 用于显示（get(0)），userinfo2 使 checkINIData 返回 MultiUserResult ----
    for sec in ("userinfo1", "userinfo2"):
        lines.append("[%s]" % sec)
        lines.append("username=%s" % uid_name)
        lines.append("name=%s" % uid_name)
        lines.append("projectname=%s" % wl["user_project"])
        lines.append("unit=%s" % wl["user_unit"])
        lines.append("classname=%s" % wl["user_class"])
        lines.append("headimgurl=")
        lines.append("")

    # ---- 会议（课程）列表 ----
    # 「课程列表」与「会议室」同源：会议服务按 rooms 建房间/路由，这里按同一 rooms 出列表。
    # 每间会议室的展示字段（标题/主讲/时长/开课前/先听/昵称）可经 rooms.meetings 按
    # meeting_id 单独覆盖，未覆盖项回退到 weblogin 段的默认值。
    if mode in ("LoginAndCourseList", "CourseListAndReplayCourseList", "MeetingListOnly"):
        mids = meeting_ids_from_cfg(cfg, ctx)
        # 直播课与点播课分别维护账号映射：这里只过滤可见会议室，不复制 rooms 配置。
        from . import meeting_access
        allowed_meetings = meeting_access.visible_meeting_ids(cfg, login_uid, mids)
        mids = [mid for mid in mids if str(mid) in allowed_meetings]
        rooms_cfg = cfg.get("rooms", {}) or {}
        meta_by_id: dict[int, dict] = {}
        for m in (rooms_cfg.get("meetings") or []):
            if isinstance(m, dict) and m.get("meeting_id") is not None:
                meta_by_id[int(m["meeting_id"])] = m
        # 入会登录服地址：优先配置的 public_server_ip，其次请求 Host（去端口），最后回退 base_host
        server_ip = str(cfg.get("server", {}).get("public_server_ip") or "").strip()
        if not server_ip and host:
            server_ip = str(host).split(":")[0].strip()
        if not server_ip:
            server_ip = str(base_host).split(":")[0].strip()
        idx0 = int(wl["userid_prefix"] or 1001)
        mtid_list = []
        now = _now()
        # 注册用户专属 webuid（服务器靠 ullWebUserID 认人，未注册回落 meeting_user_id）
        webuid = auth_mod.registered_webuids(cfg).get(login_uid, int(wl["meeting_user_id"] or 8088))
        is_teacher = auth_mod.user_role(cfg, login_uid) == "teacher"
        for i, mid in enumerate(mids):
            idx = idx0 + i
            mtid_list.append(str(idx))
            meta = meta_by_id.get(mid, {}) or {}
            dur = int(meta.get("duration_s") or wl["meeting_duration_s"] or 2400)
            before = int(meta.get("before_s") or wl["meeting_before_s"] or 600)
            listen = int(meta.get("listen_type") if meta.get("listen_type") is not None else (wl["listen_type"] if wl["listen_type"] is not None else 0))
            if is_teacher:
                listen = -2  # 主讲(教师)——App 端直接进教师 UI/角色
            subject = str(meta.get("subject") or "%s %d" % (wl["meeting_prefix"], i + 1))
            chairman = str(meta.get("presenter_name") or meta.get("chairman") or wl["meeting_chairman"])
            if is_teacher:
                # 教师课程昵称=账号名（主讲名字由会议服 roster 权威下发；避免“演示学生”串名）
                nick = uid_name
            else:
                nick = str(meta.get("nick") or "%s%d" % (uid_name, i + 1))
            start = now - 300 + i * 600  # 已开场 5~35 分钟（全部在课时内，可直接入会）
            _section(lines, "mt%d" % idx, {
                "userId": str(webuid),
                "timesId": "1",
                "Meeting-Total-time": _dur_str(dur),
                "Course-Total-time": _dur_str(dur),
                "Meeting-Duration": _dur_str(dur),
                "Meeting-BeforeTime": str(before),
                "Meeting-AddTime": "0",   # 结束宽限分钟数（App 按分钟解析，写日期串会解析成 0）
                "MeetStartTime": _fmt_dt(start),
                "EastimateTime": str(dur // 60),  # 课时长（分钟整数！App 按分钟解析/展示倒计时）
                "MeetId": str(mid),
                "NickName": nick,
                "Meeting-Subject": subject,
                "Meeting-Chairman": chairman,
                "ProjectName": wl["user_project"],
                "Meeting-Project": wl["user_project"],
                "ServerIP": server_ip,     # 入会登录服地址（App 在 loadLoginInfoFromProperties 里读 getStartParam("ServerIP")，缺了 login() 空串直接 return）
                # 原版客户端用非空 DocURL 判断课堂是否支持打开/拍照课件。
                # 文档列表接口后续可在此地址上扩展；先保持为本后端可达地址。
                "DocURL": "http://%s:%d/documents?" % (
                    server_ip, int(cfg.get("server", {}).get("update_http_port") or 8080)),
                "listenType": str(listen),
                "StuSchool": wl["user_unit"],
                "StuClass": wl["user_class"],
            })
        lines.append("[list]")
        lines.append("mtid=%s" % ",".join(mtid_list))
        lines.append("nsmtid=")
        lines.append("")

    # ---- 回放课程（LoginAndCourseList 一并下发；ReplayCourseOnly 为分页拉取） ----
    if mode in ("LoginAndCourseList", "CourseListAndReplayCourseList", "ReplayCourseList"):
        records = []
        try:
            records = replay_mod.load_records(cfg) or []
        except Exception as e:  # 目录不可达等
            log.warning("replay records unavailable: %s", e)
        from . import course_access as course_access_mod
        courses = course_access_mod.filter_courses(
            cfg, user, replay_mod.group_courses(records))
        course_indexes = []
        for i, course in enumerate(courses):
            cidx = i + 1
            course_indexes.append(str(cidx))
            files = course.get("files", []) or []
            total_min = max(1, sum(int(r.get("duration_s", 0) or 0) for r in files) // 60)
            _section(lines, "ReplayCourse%d" % cidx, {
                "CourseID": str(course.get("course_id", 9000 + i)),
                "CourseName": str(course.get("title", "回放课程 %d" % cidx)),
                "SubjectName": "模拟科目",
                "PresenterName": str(course.get("teacher", "老师")),
                "TotalNum": str(total_min),
                "TotalNum2": str(total_min),
                "UpdateTo": "2026-08-16 12:00:00",
                "LearnedTo": "0",
                "ExpiredTip1": "",
            })
        if course_indexes:
            lines.append("[ReplayCourseList]")
            lines.append("List=%s" % ",".join(course_indexes))
            lines.append("Page=%d" % max(1, int(page or 1)))
            lines.append("IsLastPage=1")
            lines.append("")

    # ---- 回放文件（点进课程后 ReplayFilePage 分页） ----
    if mode == "ReplayFileList":
        qs_records = []
        try:
            qs_records = replay_mod.load_records(cfg) or []
        except Exception as e:  # 目录不可达等
            log.warning("replay records unavailable: %s", e)
        # 原版按 [ReplayFileList] CourseID 为课程聚合文件；严格只返回该课程目录的文件。
        from . import course_access as course_access_mod
        want_cid = str(course_id or "")
        available_ids = {str(r.get("course_id", "")) for r in qs_records}
        allowed_ids = course_access_mod.visible_course_ids(cfg, user, available_ids)
        if want_cid and want_cid not in allowed_ids:
            qs_records = []
        recs = [r for r in qs_records if str(r.get("course_id", "")) == want_cid] if want_cid else qs_records
        if not want_cid and recs:
            first_cid = str(recs[0].get("course_id", ""))
            recs = [r for r in recs if str(r.get("course_id", "")) == first_cid]
        file_indexes = []
        for f, r in enumerate(recs, start=1):
            file_indexes.append(str(f))
            total_min = max(1, int(r.get("duration_s", 120)) // 60)
            file_url = str(r.get("file_url", ""))
            enc_url = ""
            if file_url:
                try:
                    enc_url = keygen_mod.encode_url(file_url)
                except Exception as e:
                    log.warning("keygen encode failed: %s", e)
            _section(lines, "ReplayFile%d" % f, {
                "Index_INI": str(f),                     # createReplayFileParamMap 按它匹配
                "CourseID": want_cid or str(r.get("course_id", 9000)),
                "CourseName": str(r.get("course_title") or r.get("title", "回放文件 %d" % f)),
                "SubjectName": "模拟科目",
                "PresenterName": str(r.get("teacher", wl["meeting_chairman"])),
                "TotalNum": str(total_min),
                "TotalNum2": str(total_min),
                "Title": str(r.get("title", "第%d节 回放片段" % f)),
                "URL": enc_url,                          # KeyGen("VIZPOWER") 编码后的 .wrf 地址
                # 字段名虽叫 FileTime，原版 ReplayFileListViewController 实际
                # 将它按“秒数”传给 VPUtils.formatTime，表示课节视频时长。
                "FileTime": str(max(1, int(r.get("duration_s", 1) or 1))),
                "FileType": "WRF",
                "FileState": "2",
                "PlayState": "2",                        # 1/2 可播；缺失会导致列表项渲染异常
                "ShowChat": "show",
                "UsePlaySpeed": "1",
                "ValidationURL": "",
                "PlayReportURL": "",
                "PlayingReportURL": "",
                "PreviewTime": "0",
                "SeekTo": "0",
                "ExpiredTip2": "",
            })
        if file_indexes:
            first = recs[0]
            lines.append("[ReplayFileList]")
            lines.append("List=%s" % ",".join(file_indexes))
            lines.append("Page=%d" % max(1, int(page or 1)))
            lines.append("IsLastPage=1")
            # 关键：loadReplayFileListInfoOnly 用本段的 CourseID 作为 m_ReplayFileDataList 的 key，
            # 缺了它文件会被存进空 key，课程下文件列表就是空的
            lines.append("CourseID=%s" % (want_cid or str(first.get("course_id", 9000))))
            lines.append("TotalNum=%d" % max(1, int(first.get("duration_s", 120)) // 60))
            lines.append("TotalNum2=%d" % max(1, int(first.get("duration_s", 120)) // 60))
            lines.append("SubjectName=模拟科目")
            lines.append("PresenterName=%s" % str(first.get("teacher", wl["meeting_chairman"])))
            lines.append("CourseName=%s" % str(first.get("course_title") or first.get("title", "回放课程")))
            lines.append("ExpiredTip2=")
            lines.append("")

    return "\r\n".join(lines)
