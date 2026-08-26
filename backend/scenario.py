"""场景引擎：JSON 配置加载（分层覆盖）+ 可自定义行为（心跳推送、服务端通知、录制状态、初始化禁言等）。

配置分层（后者覆盖前者）：DEFAULTS < sim_config.json < 环境变量(server/logging) < settings_overrides.json(网页)
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

from . import config as CFG
from . import pdus
from . import settings as SETTINGS
from .replay import REPLAY_DEFAULTS
from .weblogin import WEBSITE_LOGIN_DEFAULTS
from .rooms import ROOMS_DEFAULTS

HEARTBEAT_CMD = "heartbeat"
NOTIFY_PUSH = "notify_push"
RECORD_PUSH = "record_push"

# 原版客户端协议位/录制通知类型，不允许网页配置覆盖。
STATUS_HANDSUP_BIT = 32
STATUS_MIC_BIT = 1
STATUS_VIDEO_BIT = 2
RECORD_NOTIFY_TYPE = 3

DEFAULTS: dict = {
    "server": {
        "bind_ip": "0.0.0.0",
        "login_ports": [4100],
        "meeting_port": 4101,
        "public_server_ip": "",
        "control_port": 4199,
        "update_http_port": 8080,
        "use_http_8081": False,
        "http_fallback_on_login": True,  # 登录端口同时应答 Web 登录 HTTP（填 4100/8080 都能登录）
    },
    "logging": {"level": "INFO", "file": "", "hex_dump": False},
    "keepalive": {
        "enabled": True,
        "reply": True,
        "push_interval_s": 5.0,
    },
    "memberlist": {
        "broadcast_join": True,
        "broadcast_join_order": True,
        "broadcast_leave": True,
        "auto_status_sync": True,
    },
    "status": {
        "handsup_bit": 32,
        "mic_bit": 1,
        "video_bit": 2,
    },
    "speak": {"relay_notify": True},
    "mute": {
        "initial_muted_webuids": [],
    },
    "record": {
        "notify_type": 3,
        "default_state": "off",
        "push_interval_s": 0.0,
        "info_map": {"RS": "1", "RE": "0", "mtid": "0"},
    },
    "rooms": dict(ROOMS_DEFAULTS),
    "replay": dict(REPLAY_DEFAULTS),
    "updater": {
        "enabled": True,
        "port": 8080,
        "apk_dir": "update_files",
        "ini": {
            "apkinfo": {"APKFileName": "vizpower_sim.apk"},
            "versioninfo": {
                "NewVersionName": "9.9.9",
                "NewVersioncDescription": "sim backend",
                "NewVersionNotes": "debug build",
                "NewVersionCode": 1,
                "SupportVersionCode": 1,
            },
        },
    },
    "weblogin": dict(WEBSITE_LOGIN_DEFAULTS),
    "web": {
        "auto_open_browser": True,   # 启动脚本后自动用系统浏览器打开 /settings
        "browser_host": "127.0.0.1", # 打开浏览器用的地址（0.0.0.0 绑定时仍用本机回环）
    },
    "notify_pushes": [],
}


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | None = None, overrides_path: str | None = None) -> dict:
    path = path or CFG.SIM_CONFIG or CFG.DEFAULT_CONFIG_PATH
    cfg = json.loads(json.dumps(DEFAULTS))
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
        cfg = _merge(cfg, user)
    # 环境变量覆盖（server / logging）
    cfg["server"]["login_ports"] = CFG.LOGIN_PORTS
    cfg["server"]["meeting_port"] = CFG.MEETING_PORT
    cfg["server"]["control_port"] = CFG.CONTROL_PORT
    cfg["server"]["update_http_port"] = CFG.UPDATE_HTTP_PORT
    cfg["server"]["public_server_ip"] = (os.environ.get("PUBLIC_SERVER_IP", "").strip()
                                         or cfg["server"].get("public_server_ip") or CFG.PUBLIC_SERVER_IP)
    if not cfg["server"].get("bind_ip"):
        cfg["server"]["bind_ip"] = CFG.BIND_IP
    # 网页设置覆盖（settings_overrides.json，最高优先级）
    ov = SETTINGS.load_overrides(overrides_path)
    if ov:
        cfg = _merge(cfg, ov)
        # 这些映射由网页以“完整列表”维护，而不是增量补丁。普通深度合并会让
        # 用户从页面删除的 sim_config.json 基础账号/分配项重新出现。
        auth_override = ov.get("auth")
        if isinstance(auth_override, dict):
            for mapping_key in ("users", "display_names", "roles", "webuids"):
                mapping = auth_override.get(mapping_key)
                if isinstance(mapping, dict):
                    cfg.setdefault("auth", {})[mapping_key] = dict(mapping)
        for access_section in ("course_access", "meeting_access"):
            section_override = ov.get(access_section)
            if isinstance(section_override, dict) and isinstance(section_override.get("users"), dict):
                cfg.setdefault(access_section, {})["users"] = dict(section_override["users"])
    # “替代端口8080”是完整的 HTTP 端口模式，而非仅修改监听端口。所有
    # INI/回放/文档/聊天图片 URL 均统一读取最终的 update_http_port。
    use_http_8081 = bool(cfg.get("server", {}).get("use_http_8081", False))
    cfg.setdefault("server", {})["use_http_8081"] = use_http_8081
    # 此开关是明确的二选一模式：关闭必须回到原版 8080，不能继续继承旧
    # sim_config/环境变量中的其他端口，否则监听与回传 URL 可能再次分叉。
    cfg["server"]["update_http_port"] = 8081 if use_http_8081 else 8080
    cfg.setdefault("updater", {})["port"] = cfg["server"]["update_http_port"]
    return cfg


@dataclass
class Scenario:
    """可运行时修改的模拟行为状态。"""

    cfg: dict = field(default_factory=dict)
    keepalive_enabled: bool = True
    keepalive_reply: bool = True
    keepalive_interval: float = 5.0
    record_state: str = "off"          # on / off
    record_last_push: float = 0.0
    notify_pushes: list[dict] = field(default_factory=list)  # [{start_delay_s, interval_s, type, info_map}]
    notify_next_at: list[float] = field(default_factory=list)
    muted_webuids: set[int] = field(default_factory=set)     # 入会即禁言
    handsup_bit: int = STATUS_HANDSUP_BIT
    _initialized: bool = field(default=False, repr=False)

    @classmethod
    def from_config(cls, cfg: dict) -> "Scenario":
        sc = cls(cfg=cfg)
        sc.apply_cfg(cfg, reset_record=True)
        return sc

    def apply_cfg(self, cfg: dict, reset_record: bool = False) -> None:
        """热应用配置：心跳/录制/禁言/状态位/计划推送。record_state 默认保留当前值。"""
        self.cfg = cfg
        k = cfg.get("keepalive", {})
        r = cfg.get("record", {})
        self.keepalive_enabled = bool(k.get("enabled", True))
        self.keepalive_reply = bool(k.get("reply", True))
        self.keepalive_interval = float(k.get("push_interval_s", 5.0) or 0.0)
        if reset_record or not self._initialized:
            self.record_state = str(r.get("default_state", "off"))
        self.record_last_push = 0.0
        self.notify_pushes = list(cfg.get("notify_pushes", []))
        self.notify_next_at = [time.monotonic() + float(p.get("start_delay_s", 0.0))
                               for p in self.notify_pushes]
        self.muted_webuids = {int(x) for x in cfg.get("mute", {}).get("initial_muted_webuids", [])}
        self.handsup_bit = STATUS_HANDSUP_BIT
        self._initialized = True

    def is_muted_webuid(self, web_uid: int) -> bool:
        return web_uid in self.muted_webuids

    def record_map(self) -> dict[str, str]:
        return dict(self.cfg.get("record", {}).get("info_map", {}))

    def record_type(self) -> int:
        return RECORD_NOTIFY_TYPE

    def record_interval(self) -> float:
        return float(self.cfg.get("record", {}).get("push_interval_s", 0.0) or 0.0)

    # ---------- 周期任务 ----------

    async def run(self, ctx) -> None:
        """周期 tick：心跳主动推送 + 录制状态推送 + 计划通知（推送到所有已入会会话）。"""
        log = ctx.log
        interval = 0.2
        while True:
            await asyncio_sleep(interval)
            now = time.monotonic()
            try:
                if self.keepalive_enabled and self.keepalive_interval > 0:
                    self._tick_keepalive(ctx, now)
                if self.record_state == "on" and self.record_interval() > 0:
                    if now - self.record_last_push >= self.record_interval():
                        self.record_last_push = now
                        ctx.meeting.broadcast(pdus.encode_server_notify(self.record_type(), self.record_map()))
                        log.info("record push RECORD_INFO type=%d map=%s", self.record_type(), self.record_map())
                for i, p in enumerate(self.notify_pushes):
                    if self.notify_next_at[i] <= now:
                        wtype = int(p["type"])
                        info_map = p.get("info_map", {})
                        ctx.meeting.broadcast(pdus.encode_server_notify(wtype, info_map))
                        log.info("scheduled notify push type=%d map=%s next=%ss",
                                 wtype, info_map, float(p.get("interval_s", 0.0)))
                        self.notify_next_at[i] = now + float(p.get("interval_s", 0.0) or 0)
                        if not float(p.get("interval_s", 0.0)):
                            self.notify_next_at[i] = float("inf")
            except Exception:
                log.exception("scenario tick error")

    def _tick_keepalive(self, ctx, now: float) -> None:
        meeting = ctx.meeting
        for sess in list(meeting.joined_sessions()):
            member = getattr(sess, "member", None)
            if member is None:
                continue
            sess.send_pdu(pdus.encode_keep_alive_res(member.user_id, 0))


async def asyncio_sleep(seconds: float) -> None:
    import asyncio
    await asyncio.sleep(seconds)
