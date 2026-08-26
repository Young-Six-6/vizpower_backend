"""Web 服务：App 更新(android.ini+APK) + 图形设置页(/settings) + 设置API(/api/settings) + 回放数据。

- GET  /settings           图形设置页（纯 HTML/CSS/JS，无外部依赖）
- GET  /api/settings       返回当前生效配置 + 运行状态（房间/回放/更新/日志）
- POST /api/settings       保存设置到 settings_overrides.json 并热应用（覆盖 sim_config.json）
- POST /api/replay/generate 按当前回放配置重新生成数据文件
- GET  /replays.json       回放索引；GET /replays/<file> 回放文件
- GET  /courseList.action App 登录/课程列表/回放列表（INI，VPWebLoginMgr 格式）
- GET  /android.ini        App 更新检测文件（GBK，VPUpgradeMgr 格式）
- GET  /<APKFileName>      APK 下载（真实包或假包）
"""
from __future__ import annotations

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote

from . import replay as replay_mod
from . import keygen as keygen_mod
from . import weblogin as weblogin_mod
from . import settings as settings_mod
from . import auth as auth_mod
from . import netobj as netobj_mod
from .http_update import build_ini

log = logging.getLogger("vizpower.updater")

# 独立前端构建产物目录（webgui/ 自研 Vue 项目，MIT；与 GPL-3.0 的 webui/ 目录完全隔离，后端仅静态托管产物）
WEBUI_DIST = os.path.join(settings_mod.project_root(), "webgui-dist")

_WEBUI_CTYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".map": "application/json; charset=utf-8",
}


def _webui_file(rel: str):
    """返回 WEBUI_DIST 下 (绝对路径, content_type)；不存在或路径越界返回 None。"""
    if not os.path.isdir(WEBUI_DIST):
        return None
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel or rel in ("", "."):
        rel = "index.html"
    parts = rel.split("/")
    if any(part in ("..", "") for part in parts):
        return None
    full = os.path.abspath(os.path.join(WEBUI_DIST, *parts))
    if not full.startswith(os.path.abspath(WEBUI_DIST) + os.sep) and full != os.path.abspath(WEBUI_DIST):
        return None
    if not os.path.isfile(full):
        return None
    ext = os.path.splitext(full)[1].lower()
    return full, _WEBUI_CTYPES.get(ext, "application/octet-stream")


# 页面只读的 server 信息键（端口/IP 由 sim_config.json/环境变量控制，不改写）
_SERVER_KEYS = ("login_ports", "meeting_port", "control_port", "update_http_port",
                "public_server_ip", "bind_ip", "use_http_8081")


class WebState:
    """运行时可变的 Web 状态：持有当前 cfg 与 ctx 获取器，每次请求读取最新值。"""

    def __init__(self, cfg: dict, ctx_getter, overrides_path: str | None = None) -> None:
        self.cfg = cfg
        self.ctx_getter = ctx_getter  # callable -> SimContext | None
        self.overrides_path = overrides_path or settings_mod.overrides_path()
        self.current_http_port: int | None = None
        self.http_port_switcher = None

    @property
    def ctx(self):
        try:
            return self.ctx_getter()
        except Exception:
            return None

    def absolutize(self, path: str) -> str:
        if not path:
            return ""
        if not os.path.isabs(path):
            return os.path.abspath(os.path.join(settings_mod.project_root(), path))
        return os.path.abspath(path)


def _status_payload(state: WebState) -> dict:
    ctx = state.ctx
    cfg = ctx.cfg if ctx else state.cfg
    meeting = ctx.meeting if ctx else None
    status: dict = {
        "server": {k: cfg.get("server", {}).get(k) for k in _SERVER_KEYS},
        "rooms": (meeting.rooms.summary() if meeting and getattr(meeting, "rooms", None) else []),
        "media": (meeting.media_summary() if meeting and hasattr(meeting, "media_summary") else {"audio": 0, "video": 0}),
        "updater": {
            "enabled": bool(cfg.get("updater", {}).get("enabled", True)),
            "apk_name": cfg.get("updater", {}).get("ini", {}).get("apkinfo", {}).get("APKFileName", ""),
            "apk_dir": state.absolutize(cfg.get("updater", {}).get("apk_dir", "update_files") or "update_files"),
            "apk_exists": False,
            "apk_size": 0,
        },
        "replay": {
            "enabled": bool(cfg.get("replay", {}).get("enabled", True)),
            "count": 0,
            "dir": state.absolutize(cfg.get("replay", {}).get("dir", "replay_files") or "replay_files"),
            "files": [],
        },
        "logging": {
            "level": cfg.get("logging", {}).get("level", "INFO"),
            "file": state.absolutize(cfg.get("logging", {}).get("file", "") or "") or "(stdout)",
            "hex_dump": bool(cfg.get("logging", {}).get("hex_dump", False)),
        },
        "scenario": {},
    }
    apk_full = os.path.join(status["updater"]["apk_dir"], status["updater"]["apk_name"])
    if status["updater"]["apk_name"] and os.path.isfile(apk_full):
        status["updater"]["apk_exists"] = True
        status["updater"]["apk_size"] = os.path.getsize(apk_full)
    rdir = status["replay"]["dir"]
    scanned_courses = replay_mod.scan_wrf_courses(cfg)
    scanned_records = [r for c in scanned_courses for r in (c.get("files", []) or [])]
    status["replay"]["count"] = len(scanned_records)
    status["replay"]["files"] = sorted(r.get("file", "") for r in scanned_records)
    status["replay"]["index"] = os.path.isfile(os.path.join(rdir, "replays.json"))
    status["replay"]["courses"] = [
        {"course_id": c.get("course_id"), "title": c.get("title", ""),
         "course_dir": c.get("course_dir", ""),
         "files": [r.get("file", "") for r in (c.get("files", []) or [])]}
        for c in scanned_courses
    ]
    status["replay"]["course_count"] = len(scanned_courses)
    if ctx is not None and getattr(ctx, "scenario", None):
        sc = ctx.scenario
        status["scenario"] = {
            "keepalive_enabled": sc.keepalive_enabled,
            "keepalive_interval_s": sc.keepalive_interval,
            "record_state": sc.record_state,
            "muted_webuids": sorted(sc.muted_webuids),
        }
    return status


def _editable_cfg(cfg: dict) -> dict:
    out = {}
    for sec in settings_mod.EDITABLE_SECTIONS:
        if isinstance(cfg.get(sec), dict):
            out[sec] = settings_mod.strip_fixed_settings(sec, cfg[sec])
    # 回放数量是磁盘扫描结果，不再暴露为可手工维护的事实来源。
    if isinstance(out.get("replay"), dict):
        out["replay"] = dict(out["replay"])
        out["replay"]["count"] = sum(
            len(course.get("files", []) or [])
            for course in replay_mod.scan_wrf_courses(cfg)
        )
    # server 段：仅开放 public_server_ip（IP/域名），端口等仍只读
    out["server"] = settings_mod.server_editable(cfg)
    return out


def make_handler(state: WebState):
    cfg_read = lambda: (state.ctx.cfg if state.ctx else state.cfg)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            def _safe(v):
                if isinstance(v, bytes):
                    return v.decode("utf-8", "replace")
                return str(v)
            try:
                line = fmt % tuple(_safe(a) for a in args)
            except Exception:
                line = " ".join(repr(a) for a in args)
            line = line.encode("utf-8", "replace").decode("utf-8", "replace")
            log.info("http %s %s -> %s",
                     _safe(getattr(self, "command", "?")),
                     _safe(getattr(self, "path", "/")), line)

        def _send(self, code: int, body: bytes, ctype: str,
                  extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, obj: dict, code: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send(code, body, "application/json; charset=utf-8", {
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            })

        def _upload_file(self):
            """Resolve an App WebDAV URL inside work/uploads, without traversal."""
            path = unquote(self.path.split("?", 1)[0])
            if not path.startswith("/uploads/"):
                return None
            rel = path[len("/uploads/"):].replace("\\", "/").strip("/")
            parts = [part for part in rel.split("/") if part]
            if not parts or any(part in (".", "..") for part in parts):
                return None
            root = os.path.abspath(state.absolutize(os.path.join("work", "uploads")))
            target = os.path.abspath(os.path.join(root, *parts))
            if not target.startswith(root + os.sep):
                return None
            return target

        def _serve_upload(self, head_only=False):
            target = self._upload_file()
            if not target or not os.path.isfile(target):
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "9")
                self.end_headers()
                if not head_only:
                    self.wfile.write(b"not found")
                return
            size = os.path.getsize(target)
            ext = os.path.splitext(target)[1].lower()
            self.send_response(200)
            self.send_header("Content-Type", _WEBUI_CTYPES.get(ext, "application/octet-stream"))
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            if not head_only:
                with open(target, "rb") as upload:
                    self.wfile.write(upload.read())
            log.info("served WebDAV upload %s (%d B)", target, size)

        def _serve_replay_file(self, head_only=False):
            cfg = cfg_read()
            rel = unquote(self.path.split("?")[0][len("/replays/"):]).replace("\\", "/").lstrip("/")
            parts = rel.split("/") if rel else []
            root = os.path.abspath(replay_mod.replay_dir(cfg))
            fp = os.path.abspath(os.path.join(root, *parts)) if parts else ""
            valid = (parts and all(p not in ("", ".", "..") for p in parts)
                     and fp.startswith(root + os.sep) and os.path.isfile(fp))
            if not valid:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "9")
                self.end_headers()
                if not head_only:
                    self.wfile.write(b"not found")
                return
            file_size = os.path.getsize(fp)
            range_hdr = (self.headers.get("Range") or "").strip()
            if range_hdr.startswith("bytes="):
                rng = range_hdr[6:]
                if "-" in rng:
                    s, e = rng.split("-", 1)
                    start = int(s) if s else 0
                    end = int(e) if e else file_size - 1
                else:
                    start, end = int(rng), file_size - 1
                if start >= file_size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % file_size)
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(length))
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, file_size))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if not head_only:
                    with open(fp, "rb") as f:
                        f.seek(start)
                        self.wfile.write(f.read(length))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if not head_only:
                with open(fp, "rb") as f:
                    self.wfile.write(f.read())

        def do_HEAD(self):
            path = self.path.split("?", 1)[0]
            if path.startswith("/replays/"):
                self._serve_replay_file(head_only=True)
                return
            if path.startswith("/uploads/"):
                self._serve_upload(head_only=True)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()

        def do_PUT(self):
            """最小 WebDAV PUT：供原版 App 上传拍照/相册课件。

            Sardine 对既有目录直接发 PUT；后端按 URL 自动建目录，不把上传文件
            混入课程或 WRF 目录。
            """
            from urllib.parse import unquote
            path = unquote(self.path.split("?", 1)[0])
            if not path.startswith("/uploads/"):
                self._send(404, b"not found", "text/plain")
                return
            rel = path[len("/uploads/"):].replace("\\", "/").strip("/")
            parts = [p for p in rel.split("/") if p]
            if not parts or any(p in (".", "..") for p in parts):
                self._send(400, b"bad upload path", "text/plain")
                return
            root = os.path.abspath(state.absolutize(os.path.join("work", "uploads")))
            target = os.path.abspath(os.path.join(root, *parts))
            if not target.startswith(root + os.sep):
                self._send(400, b"bad upload path", "text/plain")
                return
            try:
                transfer = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in transfer:
                    chunks = []
                    while True:
                        size_line = self.rfile.readline().strip().split(b";", 1)[0]
                        size = int(size_line, 16)
                        if size == 0:
                            # 消费尾部 header 直至空行。
                            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                                pass
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.read(2)  # CRLF
                    body = b"".join(chunks)
                else:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                    body = self.rfile.read(length) if length else b""
                if not body:
                    raise ValueError("empty upload")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as f:
                    f.write(body)
            except (ValueError, OSError) as exc:
                log.warning("WebDAV PUT failed %s: %s", path, exc)
                self._send(500, b"upload failed", "text/plain")
                return
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()
            log.info("WebDAV PUT %s (%d B)", target, len(body))

        def do_MKCOL(self):
            """兼容 Sardine 在上传前显式创建 WebDAV 目录。"""
            from urllib.parse import unquote
            path = unquote(self.path.split("?", 1)[0])
            if not path.startswith("/uploads"):
                self._send(404, b"not found", "text/plain")
                return
            rel = path[len("/uploads"):].replace("\\", "/").strip("/")
            parts = [p for p in rel.split("/") if p]
            if any(p in (".", "..") for p in parts):
                self._send(400, b"bad upload path", "text/plain")
                return
            root = os.path.abspath(state.absolutize(os.path.join("work", "uploads")))
            target = os.path.abspath(os.path.join(root, *parts)) if parts else root
            if target != root and not target.startswith(root + os.sep):
                self._send(400, b"bad upload path", "text/plain")
                return
            os.makedirs(target, exist_ok=True)
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path.startswith("/uploads/"):
                self._serve_upload(head_only=False)
                return
            if path == "/get_bkimg":
                file_id = (parse_qs(self.path.partition("?")[2]).get("file_id") or [""])[0]
                image_path = netobj_mod.bk_image_file(file_id)
                if not image_path:
                    self._send(404, b"not found", "text/plain")
                    return
                try:
                    with open(image_path, "rb") as f:
                        body = f.read()
                except OSError:
                    self._send(404, b"not found", "text/plain")
                    return
                self._send(200, body, "application/octet-stream",
                           {"Cache-Control": "private, max-age=3600"})
                log.info("served document background file_id=%s (%d B)", file_id, len(body))
                return
            if path in ("/", "/index.html"):
                self.send_response(302)
                self.send_header("Location", "/settings")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path in ("/settings", "/settings/"):
                hit = _webui_file("index.html")
                if hit:
                    full, ctype = hit
                    with open(full, "rb") as f:
                        body = f.read()
                    self._send(200, body, ctype, {
                        "Cache-Control": "no-store, no-cache, must-revalidate",
                        "Pragma": "no-cache",
                    })
                    log.info("served webgui/index.html (%d B)", len(body))
                    return
                # 兜底：构建产物缺失时回退到内置单页（功能等价）
                self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8", {
                    "Cache-Control": "no-store, no-cache, must-revalidate",
                    "Pragma": "no-cache",
                })
                return
            # ---- 独立前端构建产物（webgui-dist/）静态托管：/assets/... 等 ----
            hit = _webui_file(path)
            if hit:
                full, ctype = hit
                try:
                    with open(full, "rb") as f:
                        body = f.read()
                    self._send(200, body, ctype)
                    log.info("served webui asset %s (%d B)", full, len(body))
                    return
                except OSError as e:
                    log.warning("webui asset read failed %s: %s", full, e)
            if path in ("/api/settings", "/api/status"):
                self._json({"cfg": _editable_cfg(cfg_read()), "status": _status_payload(state)})
                return
            if path == "/api/replay/progress":
                self._json(replay_mod.generation_progress())
                return
            if path == "/replays.json":
                cfg = cfg_read()
                self._json(replay_mod.load_index(cfg), code=200)
                return
            if path.startswith("/replays/"):
                self._serve_replay_file(head_only=False)
                return
            # ---- App Web 登录 / 课程列表 / 回放列表（VPWebLoginMgr courseList.action）----
            if path == "/courseList.action":
                cfg = cfg_read()
                qs = parse_qs(self.path.partition("?")[2])
                mode = (qs.get("needReplayInfo") or ["LoginAndCourseList"])[0]
                if mode not in weblogin_mod.MODES:
                    mode = "LoginAndCourseList"
                user = (qs.get("uid") or [""])[0]
                pwd2 = (qs.get("pwd2") or [""])[0]
                pwd3 = (qs.get("pwd3") or [""])[0]
                salt = (qs.get("salt") or [""])[0]
                course_id = (qs.get("ReplayCourseID") or [""])[0]
                try:
                    page = int((qs.get("CoursePage") or qs.get("ReplayFilePage") or ["1"])[0])
                except ValueError:
                    page = 1
                host = (self.headers.get("Host") or "").strip()
                auth_res = auth_mod.authenticate(cfg, user, pwd2, pwd3, salt)
                if not auth_res["ok"]:
                    text = weblogin_mod.error_ini(auth_res["message"] or "用户名或密码错误")
                    log.info("web login DENY uid=%s mode=%s reason=%s", user, mode, auth_res["reason"])
                else:
                    text = weblogin_mod.build(cfg, ctx=state.ctx, mode=mode, user=user,
                                              host=host, course_id=course_id, page=page)
                charset = "gbk"
                try:
                    body = text.encode(charset)
                except (LookupError, UnicodeEncodeError):
                    charset = "utf-8"
                    body = text.encode("utf-8", errors="replace")
                ctype = "application/octet-stream"
                self._send(200, body, "%s; charset=%s" % (ctype, charset))
                log.info("web login mode=%s uid=%s -> INI %d B (%s, %s)", mode, user, len(body), ctype, charset)
                return
            # ---- App 更新路由 ----
            path2 = path.lstrip("/")
            cfg = cfg_read()
            if path2 == "android.ini":
                body = build_ini(cfg)
                self._send(200, body, "text/plain; charset=GBK")
                log.info("served android.ini (%d B)", len(body))
                return
            apk_name = cfg.get("updater", {}).get("ini", {}).get("apkinfo", {}).get("APKFileName", "")
            if apk_name and path2 == apk_name:
                apk_dir = state.absolutize(cfg.get("updater", {}).get("apk_dir", "update_files") or "update_files")
                full = os.path.join(apk_dir, apk_name)
                if os.path.isfile(full) and os.path.getsize(full) > 0:
                    with open(full, "rb") as f:
                        body = f.read()
                    log.info("served APK %s (%d B)", full, len(body))
                else:
                    body = b"0000" * 1024
                    log.warning("APK %s missing, dummy %d B", full, len(body))
                self._send(200, body, "application/vnd.android.package-archive")
                return
            self._send(404, b"not found", "text/plain")
            log.warning("404 %s", path)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/settings":
                try:
                    n = int(self.headers.get("Content-Length", 0) or 0)
                    raw = self.rfile.read(n) if n else b"{}"
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as e:
                    self._json({"ok": False, "message": f"bad json: {e}"}, code=400)
                    return
                payload = settings_mod.sanitize_editable(payload or {})
                if not payload:
                    self._json({"ok": False, "message": "no editable fields"}, code=400)
                    return
                existing = settings_mod.load_overrides(state.overrides_path)
                merged = settings_mod.merge_dict(existing, payload)
                # 分配页面提交的是完整的账号映射；账号切换回“使用默认规则”
                # 时，前端会删除该用户键。深度合并会错误地保留旧键，导致保存后
                # 开关重新弹回“单独分配”，因此这两个 users 映射必须整体替换。
                for access_section in ("course_access", "meeting_access"):
                    section = payload.get(access_section)
                    if isinstance(section, dict) and isinstance(section.get("users"), dict):
                        merged.setdefault(access_section, {})["users"] = dict(section["users"])
                # 认证页的几个文本框同样提交完整映射。若继续深度合并，删除账号、
                # 学生姓名或教师身份后，旧键会留在 overrides 并在重新加载时复活。
                auth_section = payload.get("auth")
                if isinstance(auth_section, dict):
                    for mapping_key in ("users", "display_names", "roles", "webuids"):
                        mapping = auth_section.get(mapping_key)
                        if isinstance(mapping, dict):
                            merged.setdefault("auth", {})[mapping_key] = dict(mapping)
                try:
                    settings_mod.save_overrides(merged, state.overrides_path)
                except OSError as e:
                    self._json({"ok": False, "message": f"save failed: {e}"}, code=500)
                    return
                ctx = state.ctx
                if ctx is not None:
                    from . import scenario as scenariomod
                    fresh = scenariomod.load_config(overrides_path=state.overrides_path)
                    ctx.cfg = fresh
                    if getattr(ctx, "scenario", None):
                        ctx.scenario.apply_cfg(fresh)
                target_http_port = int(cfg_read().get("server", {}).get("update_http_port") or 8080)
                if state.http_port_switcher is not None \
                        and state.current_http_port not in (None, target_http_port):
                    try:
                        state.http_port_switcher(target_http_port)
                    except OSError as exc:
                        # 新端口被占用时恢复保存前配置，旧监听继续工作。
                        settings_mod.save_overrides(existing, state.overrides_path)
                        if ctx is not None:
                            from . import scenario as scenariomod
                            ctx.cfg = scenariomod.load_config(overrides_path=state.overrides_path)
                            if getattr(ctx, "scenario", None):
                                ctx.scenario.apply_cfg(ctx.cfg)
                        self._json({"ok": False,
                                    "message": "无法切换到 HTTP 端口 %d: %s" % (
                                        target_http_port, exc)}, code=409)
                        return
                applied = settings_mod.apply_runtime(state.ctx, payload)
                self._json({"ok": True, "applied": applied,
                            "message": "已保存并生效: " + ("; ".join(applied) if applied else "部分项需重启后生效"),
                            "cfg": _editable_cfg(cfg_read()), "status": _status_payload(state)})
                return
            if path == "/api/replay/generate":
                cfg = cfg_read()
                try:
                    records = replay_mod.generate(cfg)
                    self._json({"ok": True, "count": len(records),
                                "dir": state.absolutize(cfg.get("replay", {}).get("dir", "replay_files"))})
                except Exception as e:
                    log.exception("WRF generation failed")
                    self._json({"ok": False, "message": str(e)}, code=500)
                return
            if path == "/api/replay/delete":
                try:
                    n = int(self.headers.get("Content-Length", 0) or 0)
                    payload = json.loads((self.rfile.read(n) if n else b"{}").decode("utf-8"))
                    course_dir = str(payload.get("course_dir", "") or "").replace("\\", "/").strip("/")
                    file_rel = str(payload.get("file", "") or "").replace("\\", "/").strip("/")
                    if course_dir and file_rel.startswith(course_dir + "/"):
                        file_rel = file_rel[len(course_dir) + 1:]
                    root = os.path.abspath(replay_mod.replay_dir(cfg_read()))
                    target_rel = "/".join(x for x in (course_dir, file_rel) if x)
                    target = os.path.abspath(os.path.join(root, *target_rel.split("/")))
                    if not target_rel or any(p in ("", ".", "..") for p in target_rel.split("/")) \
                            or not target.startswith(root + os.sep):
                        raise ValueError("删除目标必须位于课程目录内")
                    if file_rel:
                        if not os.path.isfile(target):
                            raise FileNotFoundError(target_rel)
                        os.remove(target)
                    else:
                        if not os.path.isdir(target):
                            raise FileNotFoundError(target_rel)
                        import shutil
                        shutil.rmtree(target)
                    records = replay_mod.refresh_index(cfg_read())
                    self._json({"ok": True, "count": len(records)})
                except (ValueError, OSError, json.JSONDecodeError) as exc:
                    self._json({"ok": False, "message": str(exc)}, code=400)
                return
            self._send(405, b"method not allowed", "text/plain")

    return Handler


def serve_web(state: WebState, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    handler = make_handler(state)
    srv = ThreadingHTTPServer((host, port), handler)
    log.info("web HTTP listening %s:%d (/settings[webgui-dist], /api/settings, /courseList.action, /android.ini, /replays.json)",
             host, port)
    return srv


def start_web_thread(state: WebState, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    srv = serve_web(state, host, port)
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="http-web")
    t.start()
    return srv


def open_settings_browser(host: str = "127.0.0.1", port: int = 8080,
                          delay_s: float = 1.0) -> threading.Thread:
    """启动脚本自动打开系统默认浏览器到图形设置页（web.auto_open_browser 控制）。"""
    def _open() -> None:
        import time as _time
        import webbrowser
        _time.sleep(delay_s)
        url = "http://%s:%d/settings" % (host, port)
        log.info("open browser -> %s", url)
        try:
            webbrowser.open(url)
        except Exception as e:
            log.warning("open browser failed: %s", e)
    t = threading.Thread(target=_open, daemon=True, name="open-browser")
    t.start()
    return t


PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SimVizpower 后端设置</title>
<style>
  :root{--bg:#0e1117;--card:#161b26;--line:#2a3142;--tx:#d7dde8;--dim:#8b94a7;
        --acc:#3b82f6;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444}
  *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--tx);
        font:14px/1.6 "Microsoft YaHei","Segoe UI",sans-serif}
  header{padding:18px 26px;border-bottom:1px solid var(--line);
        display:flex;align-items:center;gap:14px;flex-wrap:wrap}
  header h1{font-size:18px;margin:0} header .sub{color:var(--dim);font-size:12px}
  main{max-width:1080px;margin:0 auto;padding:18px 26px 60px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:16px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:10px;
        padding:16px 18px}
  .card h2{font-size:15px;margin:0 0 12px;display:flex;align-items:center;gap:8px}
  .card h2 .tag{font-size:11px;color:var(--dim);font-weight:normal}
  label{display:block;margin:10px 0 3px;color:var(--dim);font-size:12px}
  input[type=text],input[type=number],select,textarea{
        width:100%;background:#0b0f17;border:1px solid var(--line);color:var(--tx);
        border-radius:6px;padding:7px 9px;font-size:13px}
  input:focus,select:focus,textarea:focus{outline:1px solid var(--acc)}
  .row{display:flex;gap:10px} .row>div{flex:1}
  input[type=checkbox]{width:16px;height:16px;accent-color:var(--acc)}
  .chk{display:flex;align-items:center;gap:8px;margin:8px 0}
  .actions{display:flex;gap:10px;margin-top:16px;flex-wrap:wrap}
  button{background:var(--acc);color:#fff;border:0;border-radius:7px;
        padding:9px 18px;font-size:13px;cursor:pointer}
  button.sec{background:#233;background:#223049;color:var(--tx)}
  button.sec:hover{background:#2c3e5f}
  button:disabled{opacity:.45;cursor:not-allowed}
  #toast{position:fixed;right:18px;top:18px;max-width:420px;z-index:9;display:flex;
        flex-direction:column;gap:8px}
  .tmsg{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--ok);
        border-radius:8px;padding:10px 14px;font-size:13px;box-shadow:0 4px 18px #0008}
  .tmsg.err{border-left-color:var(--bad)}
  .mono{font-family:Consolas,monospace;font-size:12px}
  table{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}
  th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
  th{color:var(--dim);font-weight:normal}
  .pill{display:inline-block;border:1px solid var(--line);border-radius:999px;
        padding:0 8px;font-size:11px;color:var(--dim);margin:2px}
  .ok{color:var(--ok)} .warn{color:var(--warn)} .bad{color:var(--bad)} .dim{color:var(--dim)}
  .readonly{opacity:.65}
  .rmedit{display:grid;grid-template-columns:1fr 1fr 1fr 2fr;gap:8px;border:1px solid var(--line);
        border-radius:8px;padding:8px;margin:8px 0}
  .rmedit label{font-size:11px;margin:4px 0 2px}
</style>
</head>
<body>
<header>
  <h1>🎛 SimVizpower 模拟后端 · 设置</h1>
  <span class="sub" id="serverInfo">加载中…</span>
  <span class="sub" style="margin-left:auto">协议按原版 App 反编译源码对齐</span>
</header>
<main>
<div class="grid" id="cards"></div>
<div class="actions">
  <button id="btnSave" onclick="saveAll()">💾 保存并生效</button>
  <button class="sec" onclick="reloadAll()">↻ 重新加载</button>
  <span class="dim" id="saveHint"></span>
</div>
</main>
<div id="toast"></div>
<script>
let S=null;
const $=id=>document.getElementById(id);
function toast(msg,err){const d=document.createElement('div');d.className='tmsg'+(err?' err':'');
  d.textContent=msg;$('toast').appendChild(d);setTimeout(()=>d.remove(),5200);}
async function api(path,opt){const r=await fetch(path,opt);return r.json();}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function absHint(v){return v?` <span class="dim mono">(${esc(v)})</span>`:'';}

function card(title,sub,inner){return `<div class="card"><h2>${title} <span class="tag">${sub||''}</span></h2>${inner}</div>`;}

function roomRowsHtml(){
  const ms=(((S&&S.cfg)||{}).rooms||{}).meetings||[];
  if(!ms.length) return '<div class="dim" style="margin:8px 0">未配置 rooms.meetings（课程/会议展示用默认值）</div>';
  return ms.map((m,i)=>`<div class="rmedit" data-i="${i}">
    <div><label>会议ID</label><input type="text" class="rm_mid" value="${esc(m.meeting_id)}" readonly></div>
    <div><label>课程列表主讲小字</label><input type="text" class="rm_pres" value="${esc(m.presenter_name||'')}" placeholder="回退:课程默认主讲"></div>
    <div><label>演示昵称</label><input type="text" class="rm_nick" value="${esc(m.nick||'')}"></div>
    <div><label>课程标题</label><input type="text" class="rm_subj" value="${esc(m.subject||'')}"></div>
  </div>`).join('');
}

function render(){
  const st=S.status||{},cfg=S.cfg||{};
  const server=st.server||{},up=st.updater||{},rp=st.replay||{},lg=st.logging||{},sc=st.scenario||{},wl=cfg.weblogin||{};
  $('serverInfo').textContent=`局域网IP ${server.public_server_ip||'-'} · 会议服 ${server.meeting_port||'-'} · 控制台 ${server.control_port||'-'} · 设置页 HTTP ${server.update_http_port||'-'}`;
  let cards='';
  // 服务器信息
  cards+=card('🖥 服务器信息','只读','<table>'+
    `<tr><td>登录服端口</td><td class="mono">${(server.login_ports||[]).join(', ')}</td></tr>`+
    `<tr><td>会议服端口</td><td class="mono">${esc(server.meeting_port)}</td></tr>`+
    `<tr><td>管理控制台</td><td class="mono">${esc(server.control_port)}</td></tr>`+
    `<tr><td>设置页/更新 HTTP</td><td class="mono">${esc(server.update_http_port)}</td></tr>`+
    `<tr><td>心跳(场景)</td><td>${sc.keepalive_enabled?'<span class="ok">开</span>':'<span class="bad">关</span>'} / ${esc(sc.keepalive_interval_s)}s · 录制 ${esc(sc.record_state)} · 禁言[${(sc.muted_webuids||[]).join(',')}]</td></tr>`+
    '</table>');

  // Web 登录（courseList.action：登录账号/编码/响应头；课程列表见「会议室」卡片）
  cards+=card('🔐 Web 登录','courseList.action',
    `<div class="row"><div><label>INI 编码</label><div class="dim">GBK（原版固定协议）</div></div>`+
    `<div class="dim" style="align-self:end">学生显示姓名由「密码认证 → 学生名单」统一维护</div></div>`+
    `<label>响应 Content-Type</label><div class="dim">application/octet-stream（原版固定协议）</div>`+
    `<div class="dim" style="margin-top:8px">课程列表由「会议室」卡片生成（同一份 rooms 配置）；手机登录页服务器可填 <span class="mono">${esc((server.public_server_ip||'<本机IP>'))}:${esc(server.update_http_port)}</span>（当前专用 HTTP 端口）或 <span class="mono">:${esc((server.login_ports||[4100])[0])}</span>（4100 混合应答 WCP+HTTP），账号密码需过「密码认证」卡片校验（或在该卡片切到 any）</div>`);

  // App 更新
  const u=cfg.updater||{},ui=(u.ini||{});const ap=(ui.apkinfo||{}),vp=(ui.versioninfo||{});
  cards+=card('📦 App 更新','保存后即时生效',
    `<div class="chk"><input type="checkbox" id="up_enabled" ${u.enabled?'checked':''}><label for="up_enabled" style="margin:0">启用更新模块</label></div>`+
    `<label>APK 文件名（下载路径 /&lt;文件名&gt;）</label><input type="text" id="up_apk" value="${esc(ap.APKFileName||'')}">`+
    `<label>APK 目录（文件位置）</label><input type="text" id="up_dir" value="${esc(u.apk_dir||'update_files')}">${absHint(up.apk_dir)}`+
    `<label>新版本名 / 最新版本号（低于此版本时显示可跳过的更新提示）</label><div class="row"><div><input type="text" id="up_ver" value="${esc(vp.NewVersionName||'')}"></div>`+
    `<div><input type="number" id="up_code" value="${esc(vp.NewVersionCode||'')}"></div></div>`+
    `<label>最低支持版本号（强制更新阈值）</label><input type="number" id="up_support" value="${esc(vp.SupportVersionCode||'')}">`+
    `<div class="dim" style="margin-top:8px">原版判定：当前版本 &lt; 最低支持版本 = 强制更新；最低支持版本 ≤ 当前版本 &lt; 最新版本 = 可跳过的普通更新。</div>`+
    `<label>更新说明</label><input type="text" id="up_notes" value="${esc(vp.NewVersionNotes||'')}">`+
    `<div class="dim" style="margin-top:8px">当前 APK：${up.apk_exists?`<span class="ok">存在 ${up.apk_size} B</span>`:'<span class="warn">未找到（将下发假包）</span>'}</div>`);

  // 会议室
  const rm=cfg.rooms||{};
  let rows=((st.rooms||[]).length?st.rooms:[{index:'-',meeting_id:'-',members:0,connected:0,nicknames:[]}])
    .map(r=>`<tr><td>#${r.index}</td><td class="mono">${esc(r.meeting_id)}</td><td>${r.connected}/${r.members}</td><td class="dim">${(r.nicknames||[]).map(esc).join('、')||'-'}</td></tr>`).join('');
  cards+=card('🏫 会议室 & 课程列表','数量/ID/展示(同源)',
    `<div class="row"><div><label>会议室数量</label><input type="number" id="rm_count" min="1" value="${esc(rm.count||1)}"></div>`+
    `<div><label>预置会议ID（逗号分隔，可空）</label><input type="text" id="rm_ids" value="${esc((rm.meeting_ids||[]).join(','))}"></div></div>`+
    `<div class="row"><div><label>ID 自动起点</label><input type="number" id="rm_base" value="${esc(rm.base_meeting_id||55)}"></div>`+
    `<div><label>满员策略</label><select id="rm_overflow"><option value="reuse_first" ${rm.overflow==='reuse_first'?'selected':''}>复用房间1</option><option value="error" ${rm.overflow==='error'?'selected':''}>拒绝入会</option></select></div></div>`+
    `<div class="chk"><input type="checkbox" id="rm_auto" ${rm.auto_create?'checked':''}><label for="rm_auto" style="margin:0">未预置ID自动建新房（未满数量时）</label></div>`+
    `<table><tr><th>#</th><th>会议ID</th><th>在线/总数</th><th>成员</th></tr>${rows}</table>`+
    `<div class="dim" style="margin-top:10px">▼ 课程展示默认值（课程列表与会议室同源；sim_config.json rooms.meetings 可按会议ID单独覆盖）</div>`+
    `<label>课程标题前缀</label><input type="text" id="wl_prefix" value="${esc(wl.meeting_prefix||'模拟课堂')}">`+
    `<div class="row"><div><label>课程列表主讲（默认）</label><input type="text" id="wl_chair" value="${esc(wl.meeting_chairman||'模拟老师')}"></div>`+
    `<div><label>课时长(秒)</label><input type="number" id="wl_dur" min="60" value="${esc(wl.meeting_duration_s||2400)}"></div></div>`+
    `<div class="row"><div><label>开课前可进(秒)</label><input type="number" id="wl_before" min="0" value="${esc(wl.meeting_before_s||600)}"></div>`+
    `<div><label>listenType</label><input type="number" id="wl_listen" min="-5" max="2" value="${esc(wl.listen_type||0)}"></div></div>`+
    `<div class="dim" style="margin-top:10px">▼ 每间会议室独立配置（主讲人仅为课程列表小字；入会名称始终使用账号用户名）</div>`+
    roomRowsHtml());

  // 密码认证
  const au=cfg.auth||{};
  const auUsers=Object.entries(au.users||{}).map(([u,pv])=>`${u}:${pv}`).join('\n');
  const auNames=Object.entries(au.display_names||{}).map(([u,n])=>`${u}:${n}`).join('\n');
  cards+=card('🔑 密码认证','原版 pwd2/pwd3 验签',
    `<div class="chk"><input type="checkbox" id="au_enabled" ${au.enabled!==false?'checked':''}><label for="au_enabled" style="margin:0">启用登录密码校验</label></div>`+
    `<div class="row"><div><label>校验模式</label><select id="au_mode"><option value="any" ${au.mode==='any'?'selected':''}>any(不校验)</option><option value="pwd2" ${au.mode==='pwd2'?'selected':''}>pwd2(MD5链)</option><option value="pwd3" ${au.mode==='pwd3'?'selected':''}>pwd3(SM4解密)</option><option value="strict" ${au.mode==='strict'?'selected':''}>strict(双验)</option></select></div>`+
    `<div><label>客户端哈希(encodeType)</label><select id="au_enc"><option value="Plain" ${(au.encode_type||'Plain')==='Plain'?'selected':''}>Plain(默认)</option><option value="MD5" ${(au.encode_type||'')==='MD5'?'selected':''}>MD5</option></select></div></div>`+
    `<label>默认密码（未命中账号表时生效）</label><input type="text" id="au_default" value="${esc(au.default_password||'')}">`+
    `<label>账号表（每行 <span class="mono">uid:密码</span>，支持 <span class="mono">md5:&lt;hex&gt;</span>）</label><textarea id="au_users" rows="4" style="white-space:pre">${esc(auUsers)}</textarea>`+
    `<label>学生名单（每行 <span class="mono">uid:姓名</span>；Web 登录自动显示此姓名）</label><textarea id="au_names" rows="4" style="white-space:pre">${esc(auNames)}</textarea>`+
    `<label>教师账号（每行一个 uid，其余注册用户=学生</label><textarea id="au_teachers" rows="3" style="white-space:pre">${esc(Object.keys(au.roles||{}).filter(u=>(au.roles||{})[u]==='teacher').join('\n'))}</textarea>`+
    `<div class="chk"><input type="checkbox" id="au_auto" ${au.auto_register?'checked':''}><label for="au_auto" style="margin:0">pwd3/strict 下未知账号自动注册</label></div>`+
    `<div class="chk"><input type="checkbox" id="au_whitelist" ${au.whitelist_only?'checked':''}><label for="au_whitelist" style="margin:0">仅允许注册用户登录（白名单）</label></div>`+
    `<div class="dim" style="margin-top:8px">原版算法：salt=Unix秒；pwd2=md5(uid+md5(pwd)+salt+WINUPON)；pwd3=SM4-CBC(key=ZDSoft_Winupon01, iv=0, salt_密码)。教师账号入会 listenType=-2 且服务端下发 role=1；webuid 自动 8088+i（按注册顺序）</div>`);

  // 回放
  const rv=cfg.replay||{};
  cards+=card('🎬 回放（调试数据源）','数量/文件位置',
    `<div class="chk"><input type="checkbox" id="rp_enabled" ${rv.enabled?'checked':''}><label for="rp_enabled" style="margin:0">启用回放数据</label></div>`+
    `<div class="row"><div><label>回放数量</label><input type="number" id="rp_count" min="0" value="${esc(rv.count??6)}"></div>`+
    `<div><label>回放目录（文件位置）</label><input type="text" id="rp_dir" value="${esc(rv.dir||'replay_files')}"></div></div>`+
    `${absHint(rp.dir)}`+
    `<div class="actions"><button class="sec" onclick="genReplay()">⚙ 重新生成回放文件</button><span class="dim" style="align-self:center">现有文件 ${(rp.files||[]).length} 个</span></div>`+
    `<div class="dim" style="margin-top:8px">${(rp.files||[]).slice(0,6).map(n=>`<span class="pill">${esc(n)}</span>`).join('')||'暂无'}</div>`);

  // 日志
  const lo=cfg.logging||{};
  cards+=card('📜 日志','级别/落盘/hex',
    `<div class="row"><div><label>级别</label><select id="lg_level"><option ${lo.level==='DEBUG'?'selected':''}>DEBUG</option><option ${lo.level==='INFO'?'selected':''}>INFO</option><option ${lo.level==='WARNING'?'selected':''}>WARNING</option></select></div>`+
    `<div><label>日志文件（文件位置，留空=仅控制台）</label><input type="text" id="lg_file" value="${esc(lo.file||'')}"></div></div>`+
    `<div class="chk"><input type="checkbox" id="lg_hex" ${lo.hex_dump?'checked':''}><label for="lg_hex" style="margin:0">收发帧 hex 转储</label></div>`+
    `<div class="dim">当前落盘：<span class="mono">${esc(lg.file)}</span></div>`);

  // 行为
  const ka=cfg.keepalive||{},rc=cfg.record||{},mu=cfg.mute||{};
  cards+=card('💓 行为开关','心跳/录制/禁言',
    `<div class="chk"><input type="checkbox" id="ka_enabled" ${ka.enabled?'checked':''}><label for="ka_enabled" style="margin:0">心跳回执</label></div>`+
    `<div class="row"><div><label>服务端主动心跳周期(秒)</label><input type="number" id="ka_interval" step="0.5" value="${esc(ka.push_interval_s??5)}"></div>`+
    `<div><label>录制初始状态</label><select id="rc_state"><option value="off" ${rc.default_state==='off'?'selected':''}>off</option><option value="on" ${rc.default_state==='on'?'selected':''}>on</option></select></div></div>`+
    `<label>入会即禁言 webUID（逗号分隔）</label><input type="text" id="mu_uids" value="${esc((mu.initial_muted_webuids||[]).join(','))}">`);

  $('cards').innerHTML=cards;
}

function collect(){const g=id=>$(id);
  const updater={enabled:g('up_enabled').checked,
    apk_dir:g('up_dir').value.trim()||'update_files',
    ini:{apkinfo:{APKFileName:g('up_apk').value.trim()},
         versioninfo:{NewVersionName:g('up_ver').value.trim(),
           NewVersioncDescription:'模拟后端调试版',
           NewVersionNotes:g('up_notes').value.trim(),
           NewVersionCode:parseInt(g('up_code').value||'0'),
           SupportVersionCode:parseInt(g('up_support').value||'0')}}};
  const rooms={count:Math.max(1,parseInt(g('rm_count').value||'1')),
    meeting_ids:g('rm_ids').value.split(',').map(s=>s.trim()).filter(Boolean).map(Number),
    base_meeting_id:parseInt(g('rm_base').value||'55'),
    auto_create:g('rm_auto').checked,overflow:g('rm_overflow').value};
  const rmedits=[...document.querySelectorAll('.rmedit')]
    .filter(el=>parseInt(el.querySelector('.rm_mid').value||'0'))
    .map(el=>{const o={meeting_id:parseInt(el.querySelector('.rm_mid').value||'0')};
      const p=el.querySelector('.rm_pres').value.trim(),
            n=el.querySelector('.rm_nick').value.trim(),
            s=el.querySelector('.rm_subj').value.trim();
      if(p)o.presenter_name=p; if(n)o.nick=n; if(s)o.subject=s; return o;});
  if(rmedits.length)rooms.meetings=rmedits;
  const replay={enabled:g('rp_enabled').checked,
    count:Math.max(0,parseInt(g('rp_count').value||'0')),
    dir:g('rp_dir').value.trim()||'replay_files'};
  const logging={level:g('lg_level').value,file:g('lg_file').value.trim(),
    hex_dump:g('lg_hex').checked};
  const keepalive={enabled:g('ka_enabled').checked,
    reply:g('ka_enabled').checked,push_interval_s:parseFloat(g('ka_interval').value||'5')};
  const record={default_state:g('rc_state').value};
  const mute={initial_muted_webuids:g('mu_uids').value.split(',').map(s=>s.trim()).filter(Boolean).map(Number)};
  const auUsersObj={};g('au_users').value.split('\n').map(l=>l.trim()).filter(Boolean).forEach(l=>{const i=l.indexOf(':');if(i>0)auUsersObj[l.slice(0,i).trim()]=l.slice(i+1).trim();});
  const auNamesObj={};g('au_names').value.split('\n').map(l=>l.trim()).filter(Boolean).forEach(l=>{const i=l.indexOf(':');if(i>0&&l.slice(i+1).trim())auNamesObj[l.slice(0,i).trim()]=l.slice(i+1).trim();});
  const auRoles={};g('au_teachers').value.split('\n').map(l=>l.trim()).filter(Boolean).forEach(u=>{auRoles[u]='teacher';});
  const auth={enabled:g('au_enabled').checked,mode:g('au_mode').value,
    encode_type:g('au_enc').value,default_password:g('au_default').value,
    users:auUsersObj,whitelist_only:g('au_whitelist').checked,
    roles:auRoles,display_names:auNamesObj,auto_register:g('au_auto').checked};
  const weblogin={meeting_prefix:g('wl_prefix').value.trim()||'模拟课堂',
    meeting_chairman:g('wl_chair').value.trim()||'模拟老师',
    meeting_duration_s:Math.max(60,parseInt(g('wl_dur').value||'2400')),
    meeting_before_s:Math.max(0,parseInt(g('wl_before').value||'600')),
    listen_type:parseInt(g('wl_listen').value||'0')};
  return {updater,rooms,replay,logging,keepalive,record,mute,weblogin,auth};
}

async function saveAll(){
  const btn=$('btnSave');btn.disabled=true;$('saveHint').textContent='保存中…';
  try{
    const res=await api('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(collect())});
    if(res.ok){S={cfg:res.cfg,status:res.status};render();toast('✅ '+res.message);}
    else toast('❌ '+res.message,true);
  }catch(e){toast('❌ 请求失败 '+e,true);}
  finally{btn.disabled=false;$('saveHint').textContent='';}
}

async function genReplay(){
  try{
    const res=await api('/api/replay/generate',{method:'POST'});
    toast(res.ok?`✅ 已生成 ${res.count} 条回放 → ${res.dir}`:`❌ ${res.message}`,!res.ok);
    S=await api('/api/settings');render();
  }catch(e){toast('❌ '+e,true);}
}

async function reloadAll(){
  try{S=await api('/api/settings');render();toast('已重新加载');}
  catch(e){toast('❌ 加载失败 '+e,true);}
}

reloadAll();
</script>
</body>
</html>
"""





