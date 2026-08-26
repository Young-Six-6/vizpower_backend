"""管理控制台：TCP 行命令，运行时可查看/触发成员、禁言、举手、录制、服务端通知、心跳等。"""
from __future__ import annotations

import asyncio
import logging
import shlex

from . import pdus
from .room import Room, ROLE_BASE, ROLE_HOST
from .logx import cmd_name

log = logging.getLogger("vizpower.admin")

HELP = """管理命令（每行一条，回车执行）:
  help                          显示本帮助
  list                          会话/成员概览
  rooms                        列出全部会议室(数量/ID/在线成员)
  room <idx|id>                切换管理操作的目标会议室(默认最忙房间)
  members                       成员列表(uid/web/nick/角色/状态)
  status <uid>                  查看某成员详细状态
  handsup <uid|all>             设置举手(广播状态位)
  handdown <uid|all>            取消举手
  mute <uid|all>                禁言(向目标发 NotifyDenySpeak)
  unmute <uid|all>              解除禁言(向目标发 NotifyAllowSpeak)
  pushstatus <uid> <status> [mask]  强制广播某成员状态位(默认全量)
  record on|off                 开/关「录制课」模拟(推送 RECORD_INFO(-32663 type=3))
  notify <type> <k=v,k2=v2...>  推送 ServerNotifyPDU 给全员
  meetinfo                      推送会议信息(type=2，模板取自配置)
  servernotify <code> <text>    推送 ServerNotifyClientPDU(注意 code!=43 会触发重连)
  keepalive on|off              启停服务端主动心跳推送
  roles                         成员角色一览(主讲/助教/学生)
  host <uid|web>                指定成员为主讲(广播角色+特权)
  hostoff                       清空主讲(房间自动提升规则恢复)
  roster                        重新广播成员名单(EX + EXOrder)
  quit                          断开
"""


def _fail(msg: str) -> str:
    return f"ERROR: {msg}"


async def handle_line(ctx, line: str) -> str:
    """返回响应文本；line 为空返回 ''。"""
    line = line.strip()
    if not line or line.startswith("#"):
        return ""
    try:
        args = shlex.split(line)
    except Exception:
        return _fail("bad quoting")
    cmd = args[0].lower()
    rest = args[1:]
    meeting = ctx.meeting
    room = meeting.current_room()
    sc = ctx.scenario

    try:
        if cmd == "help":
            return HELP
        if cmd in ("quit", "exit"):
            return "bye"
        if cmd == "list":
            rows = []
            for sess in list(ctx.sessions.keys()):
                m = getattr(sess, "member", None)
                rows.append(f"  session peer={sess.peer} kind={ctx.sessions[sess]}"
                            + (f" uid={m.user_id} nick={m.nick}" if m else ""))
            return "\n".join(rows) or "  (no sessions)"
        if cmd == "rooms":
            rows = []
            for i, r in enumerate(meeting.rooms.rooms):
                rows.append(f"  #{i} meeting_id={r.meeting_id} members={len(r.members)} "
                            f"connected={len(r.connected_members())} "
                            f"nicks={','.join(m.nick for m in r.connected_members())}")
            rows.append(f"  active=#{meeting.active_room_idx} count={len(meeting.rooms.rooms)}")
            return "\n".join(rows) or "  (no rooms)"
        if cmd == "room":
            cur = meeting.current_room()
            if not rest:
                return f"  active room=#{meeting.active_room_idx} meeting_id={cur.meeting_id if cur else '-'}"
            idx = None
            try:
                idx = int(rest[0])
                if not (0 <= idx < len(meeting.rooms.rooms)):
                    idx = None  # 越界的数字按会议ID再匹配一次
            except ValueError:
                pass
            if idx is None:
                for i, r in enumerate(meeting.rooms.rooms):
                    if str(r.meeting_id) == rest[0]:
                        idx = i
                        break
            if idx is not None and 0 <= idx < len(meeting.rooms.rooms):
                meeting.active_room_idx = idx
                r = meeting.rooms.rooms[idx]
                return f"  active room=#{idx} meeting_id={r.meeting_id}"
            return _fail(f"room '{rest[0]}' not found")
        if cmd == "members":
            if not room:
                return "  (room not created)"
            rows = [f"  uid={m.user_id} web={m.web_user_id} nick={m.nick} role={m.role} "
                    f"status={m.describe_status()}" for m in room.ordered_members()]
            return "\n".join(rows) or "  (no members)"
        if cmd == "status":
            if not rest:
                return _fail("usage: status <uid|web>")
            uid = _resolve_uid(room, rest[0])
            m = room.get(uid) if room else None
            if not m:
                return _fail(f"member {rest[0]} not found")
            return (f"  uid={m.user_id} web={m.web_user_id} nick={m.nick} role={m.role}\n"
                    f"  status=0x{m.status:08x} ({m.describe_status()}) muted={m.muted} "
                    f"hand_up={m.hand_up} connected={m.connected}")
        if cmd in ("handsup", "handdown"):
            targets = _resolve_targets(room, rest[0] if rest else "all")
            bit = sc.handsup_bit
            for m in targets:
                if cmd == "handsup":
                    room.apply_status(m.user_id, bit, bit)
                else:
                    room.apply_status(m.user_id, 0, bit)
            meeting.broadcast_status(room)
            return f"  {cmd}: {len(targets)} member(s), bit=0x{bit:x}"
        if cmd in ("mute", "unmute"):
            targets = _resolve_targets(room, rest[0] if rest else "all")
            for m in targets:
                room.set_muted(m.user_id, cmd == "mute")
                sess = meeting.session_of_uid(m.user_id, room)
                if sess is not None:
                    if cmd == "mute":
                        sess.send_pdu(pdus.encode_notify_deny_speak(m.user_id))
                    else:
                        sess.send_pdu(pdus.encode_notify_allow_speak(m.user_id, m.user_id))
            log.info("admin %s -> %s", cmd, [m.user_id for m in targets])
            return f"  {cmd}: {len(targets)} member(s)"
        if cmd == "pushstatus":
            if len(rest) < 2:
                return _fail("usage: pushstatus <uid> <status> [mask]")
            uid = _resolve_uid(room, rest[0])
            status = int(rest[1], 0)
            mask = int(rest[2], 0) if len(rest) > 2 else 0xFFFFFFFF
            if not room or not room.get(uid):
                return _fail(f"member {rest[0]} not found")
            room.apply_status(uid, status, mask)
            meeting.broadcast_status(room)
            return f"  pushstatus uid={uid} status=0x{status:08x} mask=0x{mask:08x}"
        if cmd == "record":
            if not rest or rest[0] not in ("on", "off"):
                return _fail("usage: record on|off")
            sc.record_state = rest[0]
            if rest[0] == "on":
                meeting.broadcast(pdus.encode_server_notify(sc.record_type(), sc.record_map()))
            log.info("admin record -> %s", sc.record_state)
            return f"  record={sc.record_state}"
        if cmd == "notify":
            if not rest:
                return _fail("usage: notify <type> <k=v,k2=v2>")
            wtype = int(rest[0])
            info_map = {}
            for kv in rest[1:]:
                for pair in kv.split(","):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        info_map[k] = v
            meeting.broadcast(pdus.encode_server_notify(wtype, info_map))
            log.info("admin notify type=%d map=%s", wtype, info_map)
            return f"  notify type={wtype} map={info_map}"
        if cmd == "meetinfo":
            tpl = sc.cfg.get("notify_meetinfo", {})
            meeting.broadcast(pdus.encode_server_notify(2, tpl))
            return f"  meetinfo type=2 map={tpl}"
        if cmd == "servernotify":
            if len(rest) < 2:
                return _fail("usage: servernotify <code> <text>")
            code = int(rest[0])
            text = " ".join(rest[1:])
            if code != 43:
                log.warning("admin servernotify code=%d != 43：App 会清测试并强制重连", code)
            meeting.broadcast(pdus.encode_server_notify_client(code, text))
            return f"  servernotify code={code} text={text}"
        if cmd == "keepalive":
            if not rest or rest[0] not in ("on", "off"):
                return _fail("usage: keepalive on|off")
            sc.keepalive_enabled = rest[0] == "on"
            return f"  keepalive_push={'on' if sc.keepalive_enabled else 'off'} (interval={sc.keepalive_interval}s)"
        if cmd == "roles":
            if not room:
                return "  (room not created)"
            def _rname(r):
                return "主讲" if (r & 4) else ("助教" if (r & 8) else ("学生" if (r & 2) else f"其他({r})"))
            rows = [f"  uid={m.user_id} web={m.web_user_id} nick={m.nick} role={m.role} [{_rname(m.role)}]"
                    + ("  ←主讲" if room.host_user_id == m.user_id else "")
                    for m in room.ordered_members()]
            rows.insert(0, f"  room={room.meeting_id} host_uid={room.host_user_id or '-'}")
            return "\n".join(rows) or "  (no members)"
        if cmd == "host":
            if not rest:
                return _fail("usage: host <uid|web>")
            uid = _resolve_uid(room, rest[0])
            m = room.get(uid) if room else None
            if not m:
                return _fail(f"member {rest[0]} not found")
            room.assign_host(uid)
            meeting.broadcast_members(room)
            meeting.broadcast_members_order(room)
            meeting.push_meeting_privilege(room=room)
            return f"  host set uid={uid} nick={m.nick} role={m.role}"
        if cmd == "hostoff":
            if not room:
                return _fail("room not created")
            room.host_user_id = 0
            # 把当前主讲角色降为助教位
            for m in room.connected_members():
                if Room.is_teacher_role(m.role) and (m.role & 4):
                    m.role = ROLE_BASE | ROLE_HOST
            meeting.broadcast_members(room)
            meeting.broadcast_members_order(room)
            meeting.push_meeting_privilege(room=room)
            return "  host cleared"
        if cmd == "roster":
            meeting.broadcast_members(room)
            if ctx.cfg.get("memberlist", {}).get("broadcast_join_order", True):
                meeting.broadcast_members_order(room)
            return "  roster re-broadcast"
        return _fail(f"unknown command '{cmd}'，输入 help 查看")
    except Exception as e:
        log.exception("admin command error: %s", line)
        return _fail(str(e))


def _resolve_uid(room, key: str) -> int:
    if room is None:
        raise ValueError("room not created")
    key = key.strip()
    if key.lower() == "me":
        return 0
    try:
        return int(key)
    except ValueError:
        pass
    for m in room.members.values():
        if str(m.web_user_id) == key:
            return m.user_id
    raise ValueError(f"cannot resolve '{key}' to uid")


def _resolve_targets(room, key: str):
    if room is None:
        raise ValueError("room not created")
    if key.lower() in ("all", "students", "*"):
        return [m for m in room.members.values() if m.is_attendee()] or list(room.members.values())
    return [room.get(_resolve_uid(room, key))]


async def on_admin_conn(ctx, reader, writer) -> None:
    peer = writer.get_extra_info("peername")
    log.info("admin console connected %s", peer)
    writer.write(b"SimVizpower console. type help\n")
    await writer.drain()
    try:
        while True:
            line_b = await reader.readline()
            if not line_b:
                break
            text = line_b.decode("utf-8", errors="replace").strip("\r\n")
            resp = await handle_line(ctx, text)
            if resp:
                writer.write((resp + "\n").encode("utf-8"))
                await writer.drain()
            if text.strip().lower() in ("quit", "exit"):
                break
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        writer.close()
        log.info("admin console closed %s", peer)


async def serve_admin(ctx, host: str, port: int) -> None:
    sv = await asyncio.start_server(
        lambda r, w: on_admin_conn(ctx, r, w), host, port)
    log.info("admin console listening %s:%d", host, port)
    async with sv:
        await sv.serve_forever()

