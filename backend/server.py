
"""启动入口：登录服(多端口) + 会议服(多会议室) + 管理控制台 + Web(设置页/更新/回放) + 场景引擎。"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field

from . import config
from .admin import serve_admin
from .handlers import build_handlers, dispatch
from .logx import setup as setup_logging
from .scenario import Scenario, load_config
from .session import Session
from . import weblogin as weblogin_mod
from . import auth as auth_mod
from .http_update import build_ini
from .settings import overrides_path
from .web import WebState, open_settings_browser, start_web_thread

log = logging.getLogger("vizpower.server")

def _dual_dispatch(sess, handlers, pdu):
    """双协议端口（默认 7000）：按 WCP 连接类型分流。
    65(LOGINSERVER_CONNECTION_TYPE_CLIENT) -> 登录服（GetServerInfo）
    49(CMD)                                 -> 会议服（JoinMeeting/点名/心跳等）
    连接类型帧在握手后立即发送（WCPConnection.lenConnect），因此首个 PDU 前已就绪。
    """
    if sess.con_type == 0x41:
        dispatch(sess, "login", handlers, pdu)
    elif sess.con_type == 0x31:
        dispatch(sess, "meeting", handlers, pdu)
    elif sess.con_type in (0x34, 0x35):  # 52=音频，53=视频
        handlers["meeting"].on_media(sess, pdu, sess.con_type)
    else:
        log.warning("dual unknown con_type=%s from %s", sess.con_type, sess.peer)




@dataclass
class SimContext:
    """把会话表、处理器、场景、配置聚合起来，供管理台/场景引擎/Web设置页使用。"""
    sessions: dict
    handlers: dict
    cfg: dict
    scenario: Scenario
    log: logging.Logger = field(default_factory=lambda: log)

    @property
    def meeting(self):
        return self.handlers.get("meeting")  # 测试桩/未挂载会议服时为 None


_HTTP_METHOD_FIRST = b"GPHOD"  # GET/POST/HEAD/OPTIONS/DELETE 首字母


async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       kind: str, handlers: dict, sessions: dict,
                       http_state=None) -> None:
    """统一入口：登录端口同时应答 WCP 与 Web 登录（HTTP），靠首字节嗅探分流。

    - 0x31          -> WCP（Session 握手）
    - G/P/H/O/D     -> 纯 asyncio 迷你 HTTP（courseList.action 等），填 4100 也能登录
    - 其它（TLS 0x16 等）-> 立即断开，App 自动回退 http:// 重试
    """
    peer = writer.get_extra_info("peername")
    prepend = b""
    if kind in ("login", "dual") and http_state is not None:
        # Python 3.10 无 StreamReader.peek，用 read(1) 读首字节；0x31 交还 Session，
        # HTTP 首字母则拼回请求行（首字节不丢）。
        try:
            first = await asyncio.wait_for(reader.read(1), timeout=10)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            first = b""
        if not first:  # 空连接/EOF
            writer.close()
            await writer.wait_closed()
            return
        if first[0] != 0x31:
            if first[0] in _HTTP_METHOD_FIRST:
                log.info("http-on-login-port: %s -> async web handler (hybrid)", peer)
                await _serve_http_on_login_port(reader, writer, http_state, first)
            else:
                log.info("first byte 0x%02x from %s (TLS/其它)，立即断开，App 将回退 http", first[0], peer)
                writer.close()
                await writer.wait_closed()
            return
        prepend = first  # 0x31：交还 Session 做 WCP 握手
    if kind == "dual":
        on_pdu = lambda pdu: _dual_dispatch(sess, handlers, pdu)  # noqa: E731  # sess 在调用时已赋值
    else:
        on_pdu = lambda pdu: (
            handlers["meeting"].on_media(sess, pdu, sess.con_type)
            if kind == "meeting" and sess.con_type in (0x34, 0x35)
            else dispatch(sess, kind, handlers, pdu)
        )  # noqa: E731
    on_connection_type = lambda c: (
        handlers["meeting"].register_media(sess, c)
        if kind in ("meeting", "dual") and c in (0x34, 0x35) else None
    )
    sess = Session(reader, writer, on_pdu=on_pdu, prepend=prepend,
                   on_connection_type=on_connection_type)
    sessions[sess] = kind
    log.info("conn %s kind=%s", sess.peer, kind)
    try:
        await sess.run()
    finally:
        sessions.pop(sess, None)
        if kind in ("meeting", "dual"):
            handlers["meeting"].on_disconnect(sess)
        log.info("conn closed %s kind=%s", sess.peer, kind)


async def _http_resp(writer: asyncio.StreamWriter, code: int, body: bytes,
                     ctype: str = "application/octet-stream") -> None:
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found",
              405: "Method Not Allowed", 500: "Internal Server Error"}.get(code, "")
    head = ("HTTP/1.0 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
            "Connection: close\r\n\r\n" % (code, reason, ctype, len(body))).encode("ascii")
    writer.write(head + body)
    await writer.drain()


async def _serve_http_on_login_port(reader: asyncio.StreamReader,
                                    writer: asyncio.StreamWriter, state, first: bytes) -> None:
    """登录端口的迷你 HTTP：App 只在这里拉 courseList.action；android.ini/设置页顺带支持。"""
    from urllib.parse import parse_qs
    from .web import PAGE_HTML
    try:
        # 请求行 = 已读首字节 + 后续（readline 在首字节已被 read(1) 吃掉后从第 2 字节开始）
        request_line = first + await asyncio.wait_for(reader.readline(), timeout=10)
        parts = request_line.rstrip(b"\r\n").split(b" ")
        if len(parts) < 2:
            await _http_resp(writer, 400, b"bad request line")
            return
        method = parts[0].decode("ascii", "replace").upper()
        target = parts[1].decode("ascii", "replace")
        host = ""
        while True:  # 请求头
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
            except (asyncio.TimeoutError, ConnectionError):
                break
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("ascii", "replace").partition(":")
            if k.strip().lower() == "host":
                host = v.strip()
        cfg = state.ctx.cfg if state.ctx else state.cfg
        if method != "GET":
            await _http_resp(writer, 405, b"method not allowed")
            return
        path = target.split("?", 1)[0]
        if path == "/courseList.action":
            qs = parse_qs(target.partition("?")[2])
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
            auth_res = auth_mod.authenticate(cfg, user, pwd2, pwd3, salt)
            if not auth_res["ok"]:
                text = weblogin_mod.error_ini(auth_res["message"] or "用户名或密码错误")
                log.info("http-on-login-port courseList DENY uid=%s mode=%s reason=%s", user, mode, auth_res["reason"])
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
            await _http_resp(writer, 200, body, "%s; charset=%s" % (ctype, charset))
            log.info("http-on-login-port courseList mode=%s uid=%s -> %d B", mode, user, len(body))
        elif path == "/android.ini":
            await _http_resp(writer, 200, build_ini(cfg), "text/plain; charset=GBK")
            log.info("http-on-login-port android.ini served")
        elif path == "/settings":
            await _http_resp(writer, 200, PAGE_HTML.encode("utf-8"),
                             "text/html; charset=utf-8")
        else:
            await _http_resp(writer, 404, b"not found")
            log.warning("http-on-login-port 404 %s", target)
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    except Exception:
        log.exception("http-on-login-port handler crashed")
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def _serve(host: str, port: int, kind: str, handlers: dict, sessions: dict,
                 http_state=None) -> None:
    server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, kind, handlers, sessions, http_state),
        host, port,
    )
    log.info("listening kind=%s on %s:%d%s", kind, host, port,
             " (含 Web 登录 HTTP 回退)" if kind == "login" and http_state is not None else "")
    async with server:
        await server.serve_forever()


def main() -> None:
    cfg = load_config()
    setup_logging(
        level=cfg.get("logging", {}).get("level", config.LOG_LEVEL),
        log_file=cfg.get("logging", {}).get("file") or config.LOG_FILE,
        hex_dump=cfg.get("logging", {}).get("hex_dump", config.HEX_DUMP),
    )
    sessions: dict = {}
    scenario = Scenario.from_config(cfg)
    bind_ip = cfg["server"]["bind_ip"] or config.BIND_IP
    meeting_port = cfg["server"]["meeting_port"]
    public_ip = cfg["server"]["public_server_ip"] or config.PUBLIC_SERVER_IP
    handlers = build_handlers(sessions, public_ip, meeting_port, scenario=scenario)
    ctx = SimContext(sessions=sessions, handlers=handlers, cfg=cfg, scenario=scenario)

    log.info("PUBLIC_SERVER_IP=%s MEETING_PORT=%d LOGIN_PORTS=%s CONTROL_PORT=%d HTTP_PORT=%d ROOMS=%d",
             public_ip, meeting_port, cfg["server"]["login_ports"],
             cfg["server"]["control_port"], cfg["server"]["update_http_port"],
             handlers["meeting"].rooms.count)

    # Web 服务：/settings 设置页 + /api/settings + /android.ini + /replays.json（独立线程）
    web_state = WebState(cfg, ctx_getter=lambda: ctx, overrides_path=overrides_path())
    web_srv = None
    try:
        web_srv = start_web_thread(web_state, bind_ip, cfg["server"]["update_http_port"])
        web_state.current_http_port = int(web_srv.server_address[1])
    except OSError as e:
        log.warning("web HTTP failed to start: %s", e)
    web_switch_lock = threading.Lock()

    def switch_web_http_port(new_port: int) -> None:
        """先监听新端口，再延迟关闭旧端口，保证保存响应与页面跳转完成。"""
        nonlocal web_srv
        new_port = int(new_port)
        with web_switch_lock:
            current = int(web_state.current_http_port or 0)
            if current == new_port:
                return
            replacement = start_web_thread(web_state, bind_ip, new_port)
            old = web_srv
            web_srv = replacement
            web_state.current_http_port = new_port

            def retire_old() -> None:
                time.sleep(2.0)
                if old is not None:
                    old.shutdown()
                    old.server_close()
                log.info("web HTTP switched %d -> %d", current, new_port)

            threading.Thread(target=retire_old, daemon=True,
                             name="http-port-switch").start()

    web_state.http_port_switcher = switch_web_http_port
    if web_srv is not None:
        # 打开脚本 → 自动浏览器打开图形设置页（SIM_NO_BROWSER=1 或 web.auto_open_browser=false 可关）
        if os.environ.get("SIM_NO_BROWSER", "").strip() not in ("1", "true", "TRUE")                 and bool(cfg.get("web", {}).get("auto_open_browser", True)):
            open_settings_browser(
                str(cfg.get("web", {}).get("browser_host", "127.0.0.1") or "127.0.0.1"),
                cfg["server"]["update_http_port"])

    def login_http_state():
        if web_srv is None:
            return None
        if not bool(cfg.get("server", {}).get("http_fallback_on_login", True)):
            return None
        return web_state

    async def amain() -> None:
        tasks = [
            asyncio.create_task(_serve(bind_ip, port, "login", handlers, sessions,
                                       login_http_state()))
            for port in cfg["server"]["login_ports"]
        ]
        tasks.append(asyncio.create_task(
            _serve(bind_ip, meeting_port, "meeting", handlers, sessions)))
        dual_port = int(os.environ.get("DUAL_PORT", "").strip() or cfg["server"].get("dual_port") or 7000)
        if dual_port > 0:
            tasks.append(asyncio.create_task(
                _serve(bind_ip, dual_port, "dual", handlers, sessions, login_http_state())))
        if cfg["server"].get("control_port", 0) > 0:
            tasks.append(asyncio.create_task(
                serve_admin(ctx, bind_ip, cfg["server"]["control_port"])))
        tasks.append(asyncio.create_task(scenario.run(ctx)))
        await asyncio.gather(*tasks)

    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        log.info("exit")
        sys.exit(0)
    finally:
        if web_srv is not None:
            web_srv.shutdown()


if __name__ == "__main__":
    main()
