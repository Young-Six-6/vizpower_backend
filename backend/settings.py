"""设置覆盖层：图形页/管理台的设置写入 settings_overrides.json，重启后仍生效（覆盖 sim_config.json）。

分层合并顺序（后者覆盖前者）：
    scenario.DEFAULTS < sim_config.json < 环境变量(server/logging) < settings_overrides.json(网页)
运行时热应用：updater 路径/APK、会议室数量、回放数量与目录、日志、心跳/录制/禁言等场景参数。
"""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("vizpower.settings")

OVERRIDES_FILENAME = "settings_overrides.json"

# 网页可编辑段（POST /api/settings 白名单；server 段端口只读展示，不走 overrides）
EDITABLE_SECTIONS = (
    "updater", "rooms", "replay", "logging", "weblogin", "auth",
    "keepalive", "record", "mute", "status", "speak", "memberlist",
    "course_access", "meeting_access",
)

# server 段仅开放 IP/域名自定义（端口/监听仍由 sim_config.json / 环境变量控制，网页不可改）
EDITABLE_SERVER_KEYS = ("public_server_ip", "use_http_8081")

# 原版协议/文件结构常量：不作为业务设置暴露。保留 replay.video_version 与
# replay.video_user_id，因为它们仍用于兼容样品版本和视频源标识的实验。
FIXED_SETTING_KEYS = {
    "status": {"handsup_bit", "mic_bit", "video_bit"},
    "record": {"notify_type"},
    "replay": {
        "video_attrib", "video_audio_sample_rate", "video_audio_channels",
        "video_audio_bit_rate", "video_codec", "video_window_count",
        "video_keyframe_event", "video_user_role",
    },
    "weblogin": {"charset", "content_type"},
}


def strip_fixed_settings(section: str, value: dict) -> dict:
    """从网页配置中移除协议固定字段，避免旧前端/旧 overrides 改写它们。"""
    out = dict(value or {})
    for key in FIXED_SETTING_KEYS.get(section, set()):
        out.pop(key, None)
    return out

def server_editable(cfg: dict) -> dict:
    """网页可编辑的 server 子集：仅 public_server_ip（填 IP 或域名，空=自动探测）。"""
    srv = cfg.get("server", {}) or {}
    return {k: srv.get(k) for k in EDITABLE_SERVER_KEYS}



def project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def overrides_path() -> str:
    env = os.environ.get("SIM_SETTINGS_OVERRIDES", "").strip()
    if env:
        return env
    return os.path.join(project_root(), OVERRIDES_FILENAME)


def load_overrides(path: str | None = None) -> dict:
    path = path or overrides_path()
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        log.warning("cannot load overrides %s: %s", path, e)
        return {}


def save_overrides(overrides: dict, path: str | None = None) -> str:
    path = path or overrides_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(overrides, f, ensure_ascii=False, indent=2)
    log.info("overrides saved -> %s (%d sections)", path, len(overrides))
    return path


def merge_dict(base: dict, override: dict) -> dict:
    """递归深合并：override 中 dict 就地合并，其余整体替换；返回新 dict。"""
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def sanitize_editable(payload: dict) -> dict:
    """只保留网页可编辑段，丢弃未知字段，避免把只读 server 段写坏。"""
    out = {}
    for sec in EDITABLE_SECTIONS:
        if sec in payload and isinstance(payload[sec], dict):
            out[sec] = strip_fixed_settings(sec, payload[sec])
    srv = payload.get("server")
    if isinstance(srv, dict):
        keep = {k: srv[k] for k in EDITABLE_SERVER_KEYS if k in srv}
        if keep:
            out["server"] = keep
    return out


def apply_runtime(ctx, overrides: dict) -> list[str]:
    """把 overrides 热应用到运行中的服务。返回已生效项说明列表。"""
    applied: list[str] = []
    if not ctx:
        return applied
    cfg = ctx.cfg or {}
    meeting = getattr(ctx, "meeting", None)
    # 0) server：public_server_ip（IP 或域名）→ 登录服 GetServerInfo 回给客户端的会议服地址
    srv = overrides.get("server")
    if srv is not None and isinstance(srv, dict) and "public_server_ip" in srv:
        new_ip = str(srv.get("public_server_ip") or "").strip()
        handlers = getattr(ctx, "handlers", None) or {}
        login = handlers.get("login")
        if login is not None and hasattr(login, "set_meeting_ip"):
            login.set_meeting_ip(new_ip)
        cfg.setdefault("server", {})["public_server_ip"] = new_ip
        applied.append("server: public_server_ip=%s" % (new_ip or "(自动探测)"))
    if srv is not None and isinstance(srv, dict) and "use_http_8081" in srv:
        applied.append("server: HTTP=%d (%s)" % (
            int(cfg.get("server", {}).get("update_http_port") or 8080),
            "8081替代8080" if cfg.get("server", {}).get("use_http_8081") else "原8080模式"))
    # 1) updater：APK 文件名/目录/版本（web 状态对象按每次请求读取 cfg，更新即生效）
    up = overrides.get("updater")
    if up:
        applied.append("updater: apk=%s dir=%s enabled=%s" % (
            (up.get("ini", {}).get("apkinfo", {}).get("APKFileName", "-")),
            up.get("apk_dir", "-"), up.get("enabled", True)))

    # 2) rooms：会议室数量/ID/溢出策略
    rc = overrides.get("rooms")
    if rc is not None and meeting is not None:
        before = len(meeting.rooms.rooms)
        meeting.rooms.apply_cfg(cfg)
        applied.append("rooms: count=%d (was %d) list=%s overflow=%s" % (
            meeting.rooms.count, before,
            [r.meeting_id for r in meeting.rooms.rooms], meeting.rooms.overflow))

    # 3) replay：目录变化后只扫描真实 WRF；数量不再由网页手工维护
    rp = overrides.get("replay")
    if rp is not None:
        from . import replay
        try:
            n = replay.ensure_generated(cfg)
        except Exception as e:  # 目录不可写等
            log.warning("replay generate failed: %s", e)
            n = -1
        applied.append("replay: actual_files=%d dir=%s" % (
            max(n, 0), cfg.get("replay", {}).get("dir", "-")))

    # 4) 场景参数：心跳/录制/禁言/状态位/notify_pushes
    sc = getattr(ctx, "scenario", None)
    if sc is not None:
        sc.apply_cfg(cfg)
        changed = [k for k in ("keepalive", "record", "mute", "notify_pushes", "status", "speak")
                   if k in overrides]
        if changed:
            applied.append("scenario: " + ", ".join(changed))

    # 5) 日志
    lc = overrides.get("logging")
    if lc is not None:
        from .logx import setup as setup_logging
        setup_logging(level=str(lc.get("level", "INFO")),
                      log_file=str(lc.get("file", "") or None),
                      hex_dump=bool(lc.get("hex_dump", False)))
        applied.append("logging: level=%s file=%s hex=%s" % (
            lc.get("level"), lc.get("file", "") or "(stdout)", lc.get("hex_dump", False)))
    return applied


def effective_cfg(ctx) -> dict:
    """当前生效配置（运行时）。"""
    return getattr(ctx, "cfg", {}) or {}



