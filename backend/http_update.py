"""App 更新模块兼容层：build_ini + start_update_thread 委托给 web.py（图形设置页共用同一 HTTP 服务）。"""
from __future__ import annotations

import logging

log = logging.getLogger("vizpower.updater")


def build_ini(cfg: dict) -> bytes:
    """按 App VPUpgradeMgr 解析格式生成 android.ini（GBK 编码）。"""
    ini = cfg.get("updater", {}).get("ini", {})
    apkinfo = ini.get("apkinfo", {})
    versioninfo = ini.get("versioninfo", {})
    lines = ["[apkinfo]"]
    for k in ("APKFileName",):
        lines.append(f"{k}={apkinfo.get(k, '')}")
    lines.append("")
    lines.append("[versioninfo]")
    for k in ("NewVersionName", "NewVersioncDescription", "NewVersionNotes",
              "NewVersionCode", "SupportVersionCode"):
        lines.append(f"{k}={versioninfo.get(k, '')}")
    return ("\r\n".join(lines) + "\r\n").encode("gbk", errors="replace")


def start_update_thread(cfg: dict, host: str = "0.0.0.0", port: int | None = None):
    """兼容旧接口：起一个独立 Web 服务（设置页/API/更新/回放共用）。"""
    from .web import WebState, start_web_thread
    state = WebState(cfg, ctx_getter=lambda: None)
    effective_port = int(port if port is not None else
                         (cfg.get("server", {}).get("update_http_port") or 8080))
    return start_web_thread(state, host, effective_port)
