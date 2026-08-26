"""真实 App 登录流比特级自测：严格按 Room.loginToLoginServer + GetServerInfoPDU.encode
手工构造发送字节（不借用服务端 encode，独立验证 decode/响应）。

运行： PYTHONPATH=. python tests/test_login_flow.py
"""
from __future__ import annotations

import asyncio
import os
import struct
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import commands as CMD     # noqa: E402
from backend import config              # noqa: E402
from backend.handlers import build_handlers  # noqa: E402
from backend.scenario import Scenario         # noqa: E402
from backend.server import SimContext, _handle_conn          # noqa: E402
from backend.web import WebState                                   # noqa: E402

PASS = 0


def check(cond: bool, name: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)


def gbk(s: str) -> bytes:
    return s.encode("gbk")


def put_str(buf: bytearray, s: str) -> None:
    b = gbk(s)
    buf += struct.pack("<h", len(b))
    buf += b


def put_int16(buf: bytearray, v: int) -> None:
    buf += struct.pack("<h", v)


def put_int32(buf: bytearray, v: int) -> None:
    buf += struct.pack("<i", int(v) & 0xFFFFFFFF)


def put_int64(buf: bytearray, v: int) -> None:
    buf += struct.pack("<q", v)


def build_get_server_info_pdu(meeting_id: int, nick: str, web_uid: int, role: int) -> bytes:
    """逐字段镜像 GetServerInfoPDU.encode（Java 端）。"""
    buf = bytearray()
    put_int16(buf, CMD.CMD_GETSERVERINFOEX2_PDU)
    put_int32(buf, config.PDU_VERSION)           # dwVersion
    buf.append(0)                                # proxyid set: count=0
    put_int32(buf, meeting_id)                   # dwMeetingID
    put_str(buf, nick)                           # szNickName
    put_int64(buf, web_uid)                      # ullWebUserID
    put_int32(buf, 0)                            # dwUserID
    buf.append(1)                                # LanguageID
    buf.append(1)                                # bClientUseServerType
    put_int32(buf, 1)                            # dwClientType
    put_int16(buf, role)                         # wUserRole
    info = {"CODE2": "TEST-USER-CODE", "XPP": "ABCDEF1234567890",
            "KSM": "", "PAT": "1", "LIP": "192.168.3.10", "MAC": "AA:BB:CC:DD:EE:FF"}
    buf.append(len(info))                        # infocount
    for k in sorted(info):                       # TreeMap 自然序
        put_str(buf, k)
        put_str(buf, info[k])
    return bytes(buf)



def build_join_meeting_pdu(meeting_id: int, nick: str, web_uid: int, role: int, times_id: int = 1) -> bytes:
    buf = bytearray()
    put_int16(buf, CMD.CMD_JoinMeeting)
    put_int32(buf, 825569331)          # PDU_VERSION
    put_int32(buf, meeting_id)
    put_int32(buf, 0)                  # dwUserID=0（由服务器分配）
    put_str(buf, nick)
    put_int32(buf, 0)                  # dwProxyServerID
    put_int64(buf, web_uid)
    put_int32(buf, 0)                  # dwCompanyID
    put_int16(buf, role)               # wUserRole
    put_int32(buf, 0)                  # dwMeetingAttrib
    put_int16(buf, times_id)           # wtimesId
    put_int32(buf, 1)                  # dwClientType
    buf.append(0)                      # ExtraInfo count=0
    return bytes(buf)


def build_data_frame(payload: bytes) -> bytes:
    """镜像 WCPConnection.lenSend -> buildDataPdu：02 02 <short len> <[1]+payload>。"""
    body = b"\x01" + payload
    return b"\x02\x02" + struct.pack("<h", len(body)) + body


async def main() -> None:
    cfg = {"server": {"bind_ip": "0.0.0.0", "login_ports": [0], "meeting_port": 0,
                      "public_server_ip": "127.0.0.1", "control_port": 0, "update_http_port": 0},
           "replay": {"enabled": False, "count": 0, "dir": tempfile.mkdtemp(prefix="simvz_lf_")}}
    scenario = Scenario.from_config(cfg)
    sessions: dict = {}
    handlers = build_handlers(sessions, "127.0.0.1", 0, scenario=scenario)
    ctx = SimContext(sessions=sessions, handlers=handlers, cfg=cfg, scenario=scenario)

    state = WebState(cfg, ctx_getter=lambda: ctx)
    login_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "login", handlers, sessions, state),
        "127.0.0.1", 0)
    meeting_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "meeting", handlers, sessions), "127.0.0.1", 0)
    login_port = login_server.sockets[0].getsockname()[1]
    meeting_port = meeting_server.sockets[0].getsockname()[1]
    handlers["login"].meeting_port = meeting_port

    r, w = await asyncio.open_connection("127.0.0.1", login_port)
    buf = bytearray()

    # 1) 握手：raw 0x31 -> 精确 8 字节 "WCP 200."
    w.write(b"\x31")
    await w.drain()
    reply = await r.readexactly(8)
    check(reply == b"WCP 200.", f"握手收到 8 字节 WCP 200. ({reply!r})")

    # 2) 连接类型 65 帧
    w.write(build_data_frame(bytes([65])))
    await w.drain()
    await asyncio.sleep(0.1)

    # 3) GetServerInfoPDU（含真实 m_Info 映射）
    pdu = build_get_server_info_pdu(55, "比特测试学生", 8088, 2)
    w.write(build_data_frame(pdu))
    await w.drain()

    # 4) 等待 GetServerInfoResPDU(-32731)
    res_pdu = None
    for _ in range(10):
        try:
            chunk = await asyncio.wait_for(r.read(4096), 1.0)
        except asyncio.TimeoutError:
            break
        if not chunk:
            break
        buf += chunk
        # 解析 02 02 <len> body
        while True:
            if len(buf) < 4:
                break
            if buf[0] != 2:
                del buf[0]
                continue
            ln = struct.unpack("<h", bytes(buf[2:4]))[0]
            if len(buf) < 4 + ln:
                break
            body = bytes(buf[4:4 + ln])
            del buf[:4 + ln]
            if body and body[0] == 1:
                body = body[1:]
            if len(body) >= 2:
                cmd = struct.unpack("<h", body[:2])[0]
                if cmd == CMD.CMD_GETSERVERINFORESEX_PDU:
                    res_pdu = body

    check(res_pdu is not None, "收到 GetServerInfoResPDU(-32731)")

    if res_pdu:
        s = res_pdu[2:]
        response = struct.unpack("<h", s[:2])[0]
        s = s[2:]
        svrip_raw = struct.unpack("<I", s[:4])[0]
        s = s[4:]
        # Java 端 getIPString 反转
        ip_bytes = bytearray(4)
        for i in range(4):
            ip_bytes[i] = (svrip_raw >> (8 * (3 - i))) & 0xFF
        svrip = ".".join(str(x) for x in ip_bytes)
        svrport = struct.unpack("<hhh", s[:6])
        s = s[6:]
        proxyid = struct.unpack("<i", s[:4])[0]
        check(response == 0, f"response=0 ({response})")
        check(svrip == "127.0.0.1", f"svrip 反转后={svrip}")
        check(svrport[0] == meeting_port, f"svrport[0]={svrport[0]} (会议服端口)")
        check(proxyid == 1, f"proxyid={proxyid}")

    w.close()

    # ---- 混合端口：登录端口直接应答 Web 登录 HTTP ----
    r2, w2 = await asyncio.open_connection("127.0.0.1", login_port)
    req = (f"GET /courseList.action?uid=hybrid&needReplayInfo=LoginAndCourseList HTTP/1.0\r\n"
           f"Host: 127.0.0.1:{login_port}\r\n\r\n").encode("utf-8")
    w2.write(req)
    await w2.drain()
    chunks = []
    while True:
        try:
            part = await asyncio.wait_for(r2.read(4096), 3)
        except asyncio.TimeoutError:
            break
        except (ConnectionResetError, OSError):
            break  # 服务器侧主动断开：视为响应结束
        if not part:
            break
        chunks.append(part)
    body = b"".join(chunks).decode("utf-8", errors="replace")
    check("HTTP/1.0 200" in body and "[result]" in body and "result=1" in body,
          "登录端口混合 HTTP：GET /courseList.action -> 200 + [result]")
    check("MeetId=55" in body and "mtid=1001" in body and "[userinfo2]" in body,
          "登录端口混合 HTTP：INI 含会议段/列表/用户段")
    w2.close()
    # 无 0x31 首字节也会走 Web（再次确认非 WCP 字节不挂起）

    # ---- TLS(0x16) 首字节：立即断开，App 快速回退 http ----
    r3, w3 = await asyncio.open_connection("127.0.0.1", login_port)
    w3.write(b"\x16\x03\x01\x00\x01")
    await w3.drain()
    try:
        got = await asyncio.wait_for(r3.read(1), 2)
    except asyncio.TimeoutError:
        got = None
    check(got == b"", f"TLS 首字节 0x16 立即断开（got={got!r}）")
    w3.close()

    # ---- 双协议端口(dual)：默认 7000，模拟原版“登录服/会议服同端口”拓扑 ----
    dual_server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, "dual", handlers, sessions, state),
        "127.0.0.1", 0)
    dual_port = dual_server.sockets[0].getsockname()[1]

    async def wait_frame(reader, buf: bytearray, want_cmd: int, timeout: float = 2.0):
        # 容错拆帧：仅接受 02 02 帧头，锚点字节非法/长度非法时逐字节跳过重新同步；
        # 半帧则读更多数据，超时/EOF 返回 None。任何路径都不会死循环。
        while True:
            while len(buf) >= 4 and buf[0] == 2:
                if buf[1] != 2:
                    del buf[:1]
                    continue
                ln = struct.unpack("<h", bytes(buf[2:4]))[0]
                if ln <= 0 or ln > 0xFFF0:
                    del buf[:1]
                    continue
                if len(buf) < 4 + ln:
                    break
                body = bytes(buf[4:4 + ln])
                del buf[:4 + ln]
                if body and body[0] == 1:
                    body = body[1:]
                if len(body) >= 2 and struct.unpack("<h", body[:2])[0] == want_cmd:
                    return body
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout)
            except asyncio.TimeoutError:
                return None
            if not chunk:
                return None
            buf += chunk

    # dual 登录服连接（con_type 65 -> GetServerInfo）
    rd, wr = await asyncio.open_connection("127.0.0.1", dual_port)
    b1 = bytearray()
    wr.write(b"\x31")
    await wr.drain()
    check(await rd.readexactly(8) == b"WCP 200.", "dual 端口握手 WCP 200.")
    wr.write(build_data_frame(bytes([65])))
    await wr.drain()
    wr.write(build_data_frame(build_get_server_info_pdu(55, "双端口学生", 8088, 2)))
    await wr.drain()
    res = await wait_frame(rd, b1, CMD.CMD_GETSERVERINFORESEX_PDU)
    check(res is not None and struct.unpack("<h", res[2:4])[0] == 0,
          "dual 端口 con_type=65 -> GetServerInfoRes(response=0)")
    wr.close()

    # dual 会议服连接（con_type 49 -> JoinMeeting）
    rd2, wr2 = await asyncio.open_connection("127.0.0.1", dual_port)
    b2 = bytearray()
    wr2.write(b"\x31")
    await wr2.drain()
    await rd2.readexactly(8)
    wr2.write(build_data_frame(bytes([49])))
    await wr2.drain()
    wr2.write(build_data_frame(build_join_meeting_pdu(55, "双端口学生", 8088, 2)))
    await wr2.drain()
    nj = await wait_frame(rd2, b2, CMD.CMD_Notify_JoinMeeting)
    if nj is not None:
        s = nj[2:]
        result = struct.unpack("<i", s[:4])[0]
        uid = struct.unpack("<i", s[4:8])[0]
        mid = struct.unpack("<i", s[8:12])[0]
        check(result == 0 and mid == 55 and uid > 0,
              f"dual 端口 con_type=49 -> NotifyJoinMeeting(result={result} uid={uid})")
    else:
        check(False, "dual 端口 con_type=49 -> NotifyJoinMeeting 超时")
    wr2.close()
    dual_server.close()
    await dual_server.wait_closed()

    login_server.close()
    meeting_server.close()
    await login_server.wait_closed()
    await meeting_server.wait_closed()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
