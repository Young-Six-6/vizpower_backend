"""命令分发：登录服/会议服分别处理；会议服覆盖入会/离会、多会议室、点名、心跳、成员列表、
状态位(举手/麦)、禁言、成员统计、服务端通知等。会话按当前所在 room 归属广播。"""
from __future__ import annotations

import ipaddress
import logging
import os
import struct
import time
import uuid
from urllib.parse import unquote, urlparse

from . import commands as CMD
from . import auth as auth_mod
from . import pdus
from . import config
from . import netobj
from .logx import PduLog
from .room import (Room, STATUS_HAND_UP, STATUS_AUDIO_OPEN,
                       ROLE_BASE, ROLE_ATTENDEE, ROLE_PRESENTER, ROLE_HOST,
                       ROLE_USER_HELPER)
from .rooms import RoomManager
from .session import Session

log = logging.getLogger("vizpower.handler")


class LoginServerHandler:
    """登录服：处理 GetServerInfo，返回会议服地址。"""

    def __init__(self, meeting_ip: str, meeting_port: int,
                 sessions: dict[Session, str]) -> None:
        self.meeting_ip = meeting_ip
        self.meeting_port = meeting_port
        self.sessions = sessions

    def set_meeting_ip(self, value: str) -> None:
        """热更新会议服地址（IP 或域名，空=回退自动探测）。"""
        value = (value or "").strip()
        if not value:
            value = config.PUBLIC_SERVER_IP
        self.meeting_ip = value

    def ip_int(self) -> int:
        resolved = config.resolve_host(self.meeting_ip) or "127.0.0.1"
        return int(ipaddress.ip_address(resolved))

    def on_frame(self, sess: Session, pdu: bytes) -> None:
        cmd = struct.unpack("<h", pdu[:2])[0]
        if cmd == CMD.CMD_GETSERVERINFOEX2_PDU:
            req = pdus.decode_get_server_info(pdu)
            PduLog.fields(log, meeting_id=req.meeting_id, nick=req.nick,
                          web=req.web_user_id, role=req.user_role,
                          client_type=req.client_type, version=req.version)
            # 原版下发命令、音频、视频三个端口；本模拟器三者共用同一个 WCP 监听端口，
            # 由连接类型帧 49/52/53 在 dual/meeting 入口分流。
            # svrport[1]/[2] 在原版并非音视频端口，而是文档页 HTTP/HTTPS
            # helper 端口；音视频仍连接 svrport[0] 并用连接类型 52/53 分流。
            resp = pdus.encode_get_server_info_res(self.ip_int(), self.meeting_port,
                                                   config.UPDATE_HTTP_PORT,
                                                   config.UPDATE_HTTP_PORT,
                                                   net_disk_param="1\t%s\t%d\t" % (
                                                       self.meeting_ip, config.UPDATE_HTTP_PORT))
            PduLog.send(log, CMD.CMD_GETSERVERINFORESEX_PDU, resp,
                        f"svrip={self.meeting_ip} port={self.meeting_port}")
            sess.send_pdu(resp)
        else:
            log.warning("login-server unknown cmd %s (%d)", PduLog.hex_only(pdu[:2]).replace(" ", ""), cmd)


class MeetingServerHandler:
    """会议服：多会议室（RoomManager），入会/离开、成员名单、状态位、禁言、点名、心跳、服务端通知。"""

    def __init__(self, sessions: dict[Session, str], scenario=None) -> None:
        self.sessions = sessions
        self.scenario = scenario
        self.meeting: int = 0
        self.rooms = RoomManager((scenario.cfg if scenario else {}) or {})
        self.active_room_idx = 0  # 管理台当前操作的房间索引
        self.sync_state: dict[int, dict[str, tuple[int, int, str]]] = {}  # room_id -> {WND_NAME: (d1,d2,str)}
        self.media_sessions: dict[int, set[Session]] = {52: set(), 53: set()}
        self.chat_serial: dict[int, int] = {}  # room_id -> 最近一次服务端聊天序号(cin)
        self.netobj_stores: dict[int, netobj.Store] = {}
        self.netobj_call_last: dict[tuple[int, bytes, str], float] = {}
        self.netobj_call_payload: dict[tuple[int, bytes, str], bytes] = {}
        self.netobj_call_counts: dict[tuple[int, str], int] = {}
        self.search_user_counts: dict[Session, int] = {}
        self.sync_object_counts: dict[Session, int] = {}

    def _cfg(self) -> dict:
        return (self.scenario.cfg if self.scenario else {}) or {}

    # ---------- 广播/查找辅助 ----------
    def _flag(self, name: str, default: bool = True) -> bool:
        """memberlist 开关：无 scenario 时按 default 处理（保持旧行为=全开）。"""
        if self.scenario is None:
            return default
        return bool(self.scenario.cfg.get("memberlist", {}).get(name, default))


    def joined_sessions(self) -> list[Session]:
        out: list[Session] = []
        for s, kind in list(self.sessions.items()):
            if kind != "meeting":
                continue
            if getattr(s, "member", None) is None or getattr(s.member, "hidden", False):
                continue
            out.append(s)
        return out

    def room_of(self, sess: Session) -> Room | None:
        return getattr(sess, "room", None)

    def current_room(self) -> Room | None:
        """管理台上下文房间：优先 active_room_idx，否则选最忙房间。"""
        rooms = self.rooms.rooms
        if not rooms:
            return None
        if 0 <= self.active_room_idx < len(rooms):
            return rooms[self.active_room_idx]
        return self.rooms.busiest() or rooms[0]

    def session_of_uid(self, uid: int, room: Room | None = None) -> Session | None:
        # 通用转发必须能找到 ROLE_USER_HELPER（桌面共享辅助连接）；它在普通
        # 成员名单中隐藏，不能复用 joined_sessions() 的过滤结果。
        for s, kind in list(self.sessions.items()):
            m = getattr(s, "member", None)
            if kind not in ("meeting", "dual") or m is None:
                continue
            if m.user_id == uid and (room is None or self.room_of(s) is room):
                return s
        return None

    def command_sessions(self, room: Room | None = None) -> list[Session]:
        """返回房间内全部命令连接，包含不显示在名单中的桌面共享辅助连接。"""
        out: list[Session] = []
        for s, kind in list(self.sessions.items()):
            if kind not in ("meeting", "dual") or getattr(s, "member", None) is None:
                continue
            if room is not None and self.room_of(s) is not room:
                continue
            out.append(s)
        return out

    def broadcast(self, payload: bytes, room: Room | None = None,
                  only_attendee: bool = False, exclude: Session | None = None) -> None:
        """room 为 None 时广播到所有已入会会话（场景级推送）；否则只推该房间。"""
        for s in self.joined_sessions():
            if s is exclude:
                continue
            if room is not None and self.room_of(s) is not room:
                continue
            member = s.member  # type: ignore[attr-defined]
            if only_attendee and not member.is_attendee():
                continue
            s.send_pdu(payload)

    def on_media(self, sess: Session, payload: bytes, media_type: int) -> None:
        """转发原版 WCP 音/视频媒体帧。

        媒体连接使用 52(音频)/53(视频) 连接类型，不带负数 PDU 命令头；
        之前被当作会议 PDU 解析后直接丢弃，客户端因此只能看到名单而无媒体。
        当前先按媒体类型做透明转发，保留原始编码包和 PACKETHEADER。
        """
        peers = self.media_sessions.setdefault(int(media_type), set())
        peers.add(sess)
        count = int(getattr(sess, "_media_packets", 0)) + 1
        sess._media_packets = count  # type: ignore[attr-defined]
        if not getattr(sess, "_media_seen", False):
            sess._media_seen = True  # type: ignore[attr-defined]
            log.info("media first packet type=%d peer=%s len=%d peers=%d head=%s",
                     int(media_type), getattr(sess, "peer", None), len(payload), len(peers),
                     payload[:16].hex())
        elif count in (10, 100) and int(media_type) == 53:
            log.info("media packets type=53 peer=%s count=%d last_len=%d peers=%d",
                     getattr(sess, "peer", None), count, len(payload), len(peers))
        for target in tuple(peers):
            if target is sess:
                continue
            try:
                target.send_pdu(payload)
            except Exception:
                peers.discard(target)

    def on_forward_message(self, sess: Session, pdu: bytes) -> None:
        """解包原版 Room.forwardByCommand，并把内层 PDU 广播或定向转发。"""
        room = self.room_of(sess)
        if room is None or len(pdu) < 13:
            log.warning("forward message malformed len=%d", len(pdu))
            return
        broadcast_flag = bool(pdu[2])
        declared_source, target_uid = struct.unpack_from("<ii", pdu, 3)
        inner = pdu[11:]
        inner_cmd = struct.unpack_from("<h", inner, 0)[0]
        member = getattr(sess, "member", None)
        source_uid = int(member.user_id if member is not None else declared_source)
        PduLog.recv(log, CMD.CMD_ForwardMessage, pdu,
                    f"room={room.meeting_id} source={source_uid} target={target_uid} "
                    f"broadcast={broadcast_flag} inner={inner_cmd}")
        if broadcast_flag:
            targets = [target for target in self.command_sessions(room) if target is not sess]
        else:
            target = self.session_of_uid(target_uid, room)
            targets = [target] if target is not None else []
        for target in targets:
            target.send_pdu(inner)

    def on_desktop_share_request(self, sess: Session, pdu: bytes) -> None:
        """响应 DS 辅助连接的开始/停止请求。"""
        room = self.room_of(sess)
        member = getattr(sess, "member", None)
        if room is None or member is None or len(pdu) < 16:
            log.warning("desktop share request malformed len=%d", len(pdu))
            return
        # 外层 cmd+source 后是 BufferPDU 自己的 cmd，再跟 rfbControllCmd。
        inner_cmd = struct.unpack_from("<h", pdu, 6)[0]
        control_type = pdu[8]
        PduLog.recv(log, CMD.CMD_DS, pdu,
                    f"room={room.meeting_id} uid={member.user_id} inner={inner_cmd} type={control_type}")
        if control_type == 54:  # SCD_ClientRequestShareDesktop
            notify = struct.pack("<hBBHi", CMD.CMD_Notify_DS, 58, 1, 0, member.user_id)
            PduLog.send(log, CMD.CMD_Notify_DS, notify,
                        f"allow desktop share uid={member.user_id}")
            sess.send_pdu(notify)
        elif control_type == 55:  # SCD_ClientAbandonShareDesktop
            notify = struct.pack("<hBBHi", CMD.CMD_Notify_DS, 58, 2, 0, member.user_id)
            for target in self.command_sessions(room):
                target.send_pdu(notify)

    def on_bulk_data(self, sess: Session, pdu: bytes) -> None:
        """处理 BulkData：Channel 1 走 NetObj 状态机；Channel 2 透明转发桌面共享。"""
        room = self.room_of(sess)
        member = getattr(sess, "member", None)
        if room is None or member is None or len(pdu) < 14:
            log.warning("bulk data malformed len=%d", len(pdu))
            return
        packed_total, packed_start = struct.unpack_from("<II", pdu, 6)
        channel = packed_total & 0xFF
        total_bytes = (packed_total >> 8) & 0xFFFFFF
        start_pos = (packed_start >> 8) & 0xFFFFFF
        # 下行格式：cmd + BULKCONTROLDATA(8B) + fragment，不含上行 source uid。
        downlink = bytearray(pdu[:2] + pdu[6:])
        data_offset = 10
        if channel in (1, 11):
            fragment = pdu[14:]
            # 当前 App 的 NetObj 控制/白板对象包通常单包完成。若后续出现大对象
            # 分片，宁可丢弃并记录，也不能把半包交给客户端解码。
            if start_pos != 0 or len(fragment) != total_bytes:
                log.warning("NetObj fragmented packet unsupported uid=%d pos=%d total=%d len=%d",
                            member.user_id, start_pos, total_bytes, len(fragment))
                return
            self._handle_netobj(sess, room, fragment)
            return
        # DS FUNC_SHARE_START: short(4) + sharedUserId(int) + recvId/method。
        # 客户端上行占位 uid=0，服务器必须写入辅助连接的真实 user id。
        if channel in (2, 12) and start_pos == 0 and len(downlink) >= data_offset + 6:
            ds_function = struct.unpack_from("<h", downlink, data_offset)[0]
            if ds_function == 4:
                struct.pack_into("<i", downlink, data_offset + 2, member.user_id)
        include_sender = channel in (2, 12)
        targets = self.command_sessions(room)
        if not include_sender:
            targets = [target for target in targets if target is not sess]
        log.info("bulk relay room=%d uid=%d channel=%d pos=%d/%d len=%d targets=%d",
                 room.meeting_id, member.user_id, channel, start_pos, total_bytes,
                 len(pdu) - 14, len(targets))
        for target in targets:
            target.send_pdu(bytes(downlink))

    def _bulk_downlink(self, data: bytes, channel: int = 1) -> bytes:
        packed_total = (len(data) << 8) | (channel & 0xFF)
        return struct.pack("<hII", CMD.CMD_SendBulkData, packed_total, 0) + data

    def _main_command_sessions(self, room: Room) -> list[Session]:
        """NetObj 只属于主会议连接，不送桌面共享隐藏辅助连接。"""
        return [s for s in self.command_sessions(room)
                if not getattr(getattr(s, "member", None), "hidden", False)]

    def _send_netobj(self, target: Session, data: bytes) -> None:
        target.send_pdu(self._bulk_downlink(data, 1))

    def _purge_netobj_owner(self, room: Room, owner_uid: int,
                            exclude: Session | None = None) -> None:
        """成员离线时回收其未主动关闭的白板/文档，防止重进后累积。"""
        store = self.netobj_stores.get(room.meeting_id)
        if store is None:
            return
        removed = store.drop_owner(owner_uid)
        if not removed:
            return
        peers = [s for s in self._main_command_sessions(room) if s is not exclude]
        for guid in removed:
            event = struct.pack("<hii", netobj.EV_DROPPED, owner_uid, 0) + guid
            for peer in peers:
                self._send_netobj(peer, event)
            for key in [key for key in self.netobj_call_last if key[1] == guid]:
                self.netobj_call_last.pop(key, None)
                self.netobj_call_payload.pop(key, None)
        log.info("NetObj owner cleanup room=%d uid=%d objects=%d peers=%d",
                 room.meeting_id, owner_uid, len(removed), len(peers))

    def _handle_netobj(self, sess: Session, room: Room, data: bytes) -> None:
        if len(data) < 2:
            return
        msg = struct.unpack_from("<h", data, 0)[0]
        store = self.netobj_stores.setdefault(room.meeting_id, netobj.Store())
        member = getattr(sess, "member", None)
        uid = int(getattr(member, "user_id", 0) or 0)
        peers = [s for s in self._main_command_sessions(room) if s is not sess]
        try:
            if msg == netobj.F_GET_OBJECTS:
                responses = store.get_type(data)
                for response in responses:
                    self._send_netobj(sess, response)
            elif msg == netobj.F_GET_TYPE_LIST:
                self._send_netobj(sess, store.get_type_list(data))
            elif msg == netobj.F_GET_ONE:
                self._send_netobj(sess, store.get_one(data))
            elif msg == netobj.F_CREATE:
                obj, ack, event = store.create(data, uid)
                # 先通知其他客户端，使其有机会请求完整对象，再确认创建者发布成功。
                for peer in peers:
                    self._send_netobj(peer, event)
                self._send_netobj(sess, ack)
                log.info("NetObj create room=%d uid=%d type=%s guid=%s peers=%d bytes=%d",
                         room.meeting_id, uid, obj.class_name, obj.guid.hex(),
                         len(peers), len(obj.encoded))
            elif msg == netobj.F_CALL:
                # F_CALL 的请求与客户端接收结构一致；对象状态由创建包保存，实时
                # 笔迹/翻页调用只发给其他主会议连接，避免本地重复执行。
                func_name, guid = netobj.call_identity(data)
                count_key = (room.meeting_id, func_name or "<invalid>")
                count = self.netobj_call_counts.get(count_key, 0) + 1
                self.netobj_call_counts[count_key] = count
                if count <= 3 or count % 500 == 0:
                    log.info("NetObj call room=%d uid=%d func=%s count=%d peers=%d",
                             room.meeting_id, uid, func_name or "<invalid>", count,
                             len(peers))
                # 原版主讲端会高频重复发送视图状态。相同载荷最多每 2 秒
                # 兜底同步一次；即使载荷持续变化也限制为 4Hz。笔迹、对象
                # 增删等内容调用不受影响。
                state_call = func_name in ("NetViewPage", "SyncToNet")
                key = (room.meeting_id, guid, func_name)
                now = time.monotonic()
                last = self.netobj_call_last.get(key, 0.0)
                if state_call:
                    same_payload = self.netobj_call_payload.get(key) == data
                    if (same_payload and now - last < 2.0) or now - last < 0.25:
                        return
                self.netobj_call_last[key] = now
                self.netobj_call_payload[key] = bytes(data)
                for peer in peers:
                    self._send_netobj(peer, data)
            elif msg == netobj.F_DROP:
                guid, event = store.drop(data)
                for key in [key for key in self.netobj_call_last if key[1] == guid]:
                    self.netobj_call_last.pop(key, None)
                    self.netobj_call_payload.pop(key, None)
                for peer in peers:
                    self._send_netobj(peer, event)
                log.info("NetObj drop room=%d uid=%d guid=%s peers=%d",
                         room.meeting_id, uid, guid.hex(), len(peers))
            elif msg == netobj.F_GET_OBJ_LIST:
                log.info("NetObj object-list request ignored room=%d uid=%d", room.meeting_id, uid)
            else:
                log.warning("NetObj unknown request room=%d uid=%d msg=%d len=%d",
                            room.meeting_id, uid, msg, len(data))
        except (ValueError, struct.error) as exc:
            log.warning("NetObj malformed room=%d uid=%d msg=%d: %s",
                        room.meeting_id, uid, msg, exc)

    def register_media(self, sess: Session, media_type: int) -> None:
        if int(media_type) in self.media_sessions:
            self.media_sessions[int(media_type)].add(sess)

    def remove_media(self, sess: Session) -> None:
        for peers in self.media_sessions.values():
            peers.discard(sess)

    def media_summary(self) -> dict:
        return {"audio": len(self.media_sessions.get(52, set())),
                "video": len(self.media_sessions.get(53, set()))}

    def broadcast_members(self, room: Room | None = None) -> None:
        room = room or self.current_room()
        if not room:
            return
        payload = pdus.encode_notify_user_join_ex(len(room.roster_tuples()), room.roster_tuples())
        PduLog.send(log, CMD.CMD_Notify_UserJoinEX, payload,
                    f"room={room.meeting_id} total={len(room.roster_tuples())}")
        self.broadcast(payload, room=room)

    def broadcast_members_order(self, room: Room | None = None) -> None:
        room = room or self.current_room()
        if not room:
            return
        payload = pdus.encode_notify_user_join_ex_order(len(room.roster_tuples()), room.roster_tuples())
        PduLog.send(log, CMD.CMD_Notify_UserJoinExOrder, payload,
                    f"room={room.meeting_id} total={len(room.roster_tuples())}")
        self.broadcast(payload, room=room)

    def broadcast_status(self, room: Room | None = None) -> None:
        room = room or self.current_room()
        if not room:
            return
        entries = room.status_entries()
        payload = pdus.encode_notify_user_status_ex(entries)
        PduLog.send(log, CMD.CMD_Notify_UserStatusInfoEX, payload,
                    f"room={room.meeting_id} n={len(entries)}")
        self.broadcast(payload, room=room)

    # ---------- 会议元数据 / 主讲(host) / 窗口状态（2026-08-16）----------

    MIM_MEETING_MODE = 1
    MIM_HOST_USER_ID = 2
    MIM_SYNC_USER_ID = 4
    MIM_BIG_VIDEO_USER_ID = 8
    MIM_WRF_PLAYING_USER_ID = 16

    def _room_meta(self, room: Room) -> dict:
        if room is None:
            return {}
        for m in (self._cfg().get("rooms", {}) or {}).get("meetings", []) or []:
            try:
                if isinstance(m, dict) and int(m.get("meeting_id", -1)) == room.meeting_id:
                    return m
            except (TypeError, ValueError):
                continue
        return {}

    def _meeting_privilege_pdu(self, room: Room | None, mask: int | None = None) -> bytes:
        # 原版把主讲同时设为 HostUserID 和 SyncUserID。仅设置 Host 会让教师
        # 看起来已经是主讲，但 hasPrivilegeToSync() 仍为 false，白板、课件同步
        # 以及部分共享入口会在客户端本地被禁用。
        mask = mask if mask is not None else (
            self.MIM_MEETING_MODE | self.MIM_HOST_USER_ID |
            self.MIM_SYNC_USER_ID | self.MIM_WRF_PLAYING_USER_ID
        )
        host = room.host_user_id if room else 0
        return pdus.encode_notify_meeting_privilege_info(
            0, mask, 0, host, sync_user_id=host, wrf_playing_user_id=0
        )

    def push_meeting_privilege(self, room: Room | None = None, to: Session | None = None) -> None:
        """广播/定向 NotifyMeetingPrivilegeInfo(-32227)：向客户端下发主讲(HostUserID)。"""
        room = room or self.current_room()
        if room is None:
            return
        pdu = self._meeting_privilege_pdu(room)
        PduLog.send(log, CMD.CMD_Notify_MeetingPrivilegeInfo, pdu,
                    f"room={room.meeting_id} host={room.host_user_id} mode=0")
        if to is not None:
            to.send_pdu(pdu)
        else:
            self.broadcast(pdu, room=room)

    def push_sync_state(self, room: Room | None, to: Session | None = None,
                        from_user: int = 1) -> None:
        """推送房间当前窗口状态（AAQ 提问权限等）。

        - to 为 None：广播到全房间（from_user 非 0 → App 应用到 UI）。
        - to 指定：定向给新入会者（同样 from_user 非 0 → 直接应用 UI）。
        """
        room = room or self.current_room()
        if room is None:
            return
        items = []
        for name, (d1, d2, str_data) in (self.sync_state.get(room.meeting_id, {}) or {}).items():
            items.append((name, d1, d2, str_data))
        if not items:
            return
        pdu = pdus.encode_meeting_control_info(3, from_user=from_user, total=len(items),
                                               pos=0, current_num=len(items), timestamp=0,
                                               sync_list=items)
        PduLog.send(log, CMD.CMD_Notify_SyncObjectByCMD, pdu,
                    f"room={room.meeting_id} push_state n={len(items)} from_user={from_user}")
        if to is not None:
            to.send_pdu(pdu)
        else:
            self.broadcast(pdu, room=room)

    def ensure_presenter_video_sync(self, room: Room | None) -> bool:
        """保证 Sync2Video 指向在线主讲，否则学生端会用 UID=0 判断视频。"""
        if room is None or not room.host_user_id:
            return False
        state = self.sync_state.setdefault(room.meeting_id, {})
        old = state.get("Sync2Video")
        old_uid = 0
        if old is not None:
            try:
                old_uid = int(str(old[2]).split(":", 1)[0] or 0)
            except (TypeError, ValueError):
                old_uid = 0
        old_member = room.get(old_uid) if old_uid else None
        if old_member is not None and old_member.connected and not old_member.hidden:
            return False
        state["Sync2Video"] = (1, 0, str(room.host_user_id))
        log.info("Sync2Video initialized room=%d presenter_uid=%d",
                 room.meeting_id, room.host_user_id)
        return True

    # ---------- 命令处理 ----------

    def on_frame(self, sess: Session, pdu: bytes) -> None:
        cmd = struct.unpack("<h", pdu[:2])[0]
        fn = self._handlers.get(cmd)
        if fn:
            try:
                fn(sess, pdu)
            except Exception:
                log.exception("handler error cmd=%d hex=%s", cmd, pdu.hex())
        else:
            log.info("[C→S] unhandled %s (%d) len=%d hex=%s", cmd_name(cmd), cmd, len(pdu), pdu.hex()[:120])

    def on_search_user(self, sess: Session, pdu: bytes) -> None:
        """完成客户端旧成员查找，避免缺少响应造成永久重试风暴。"""
        room = self.room_of(sess)
        if room is None or len(pdu) < 16:
            return
        source_uid, target_uid, search_type = struct.unpack_from("<iii", pdu, 2)
        count = self.search_user_counts.get(sess, 0) + 1
        self.search_user_counts[sess] = count
        roster = room.roster_tuples()
        if search_type == 1:
            member = room.get(target_uid)
            if member is not None and member.connected and not member.hidden:
                payload = pdus.encode_notify_user_join(
                    len(roster),
                    (member.user_id, member.role, member.nick, member.web_user_id),
                    member.status,
                )
            else:
                # 明确告诉客户端该旧 UID 已离开，使 UserMgr 清除本地残留，
                # 否则 getUserDataByID() 会每次访问都重新 SearchUser。
                payload = pdus.encode_notify_leave_meeting(target_uid, len(roster))
            sess.send_pdu(payload)
        elif search_type == 3:
            # 全量/下一页查询；当前模拟房间规模无需分页。
            sess.send_pdu(pdus.encode_notify_user_join_ex(len(roster), roster))
            sess.send_pdu(pdus.encode_notify_user_join_ex_order(len(roster), roster))
        if count <= 3 or count % 100 == 0:
            log.info("SearchUser resolved room=%d source=%d target=%d type=%d count=%d",
                     room.meeting_id, source_uid, target_uid, search_type, count)

    def on_stat_compute_info(self, sess: Session, pdu: bytes) -> None:
        """客户端设备性能遥测仅供真实平台统计，模拟后端无需响应。"""
        count = int(getattr(sess, "_stat_compute_count", 0)) + 1
        sess._stat_compute_count = count  # type: ignore[attr-defined]
        if count == 1 or count % 100 == 0:
            log.info("client compute telemetry sampled peer=%s count=%d bytes=%d",
                     getattr(sess, "peer", None), count, len(pdu))

    _handlers: dict[int, callable] = {}

    def _reg(self, cmd: int, func: callable) -> None:
        self._handlers[cmd] = func

    # ----- 权限下发 / 同步对象（App 登录收尾必需） -----
    # 未收到教师明确下发的 IMP2 前，按“课堂权限关闭”处理（原版成员基础
    # 权限 2）。这样新成员入会不会因客户端尚未同步权限而短暂获得开麦权；
    # 教师开启课堂权限后，IMP2 会实时下发包含 bit16 的 27。
    MEMBER_DEFAULT_PRIV = 2

    def attendee_default_privilege(self, room: Room | None) -> int:
        """课堂权限窗口 IMP2；关闭麦克风权限时通常为 2/3，不含 bit16。"""
        if room is not None:
            item = self.sync_state.get(room.meeting_id, {}).get("IMP2")
            if item is not None:
                try:
                    return int(str(item[2]).strip(), 0)
                except (TypeError, ValueError):
                    log.warning("invalid IMP2 attendee privilege=%r", item[2])
        return self.MEMBER_DEFAULT_PRIV

    def push_member_privileges(self, room: Room | None) -> None:
        if room is None:
            return
        priv = self.attendee_default_privilege(room)
        # PrivilegeMgr.initRolePrivilege() 对 Presenter/Host 使用 -1（全权限）。
        # 下发 1 会覆盖客户端的角色初值，导致打开课件/桌面共享等权限丢失。
        infos = [(m.user_id, -1 if m.is_teacher() else priv, 0xFFFFFFFF)
                 for m in room.connected_members()]
        if infos:
            payload = pdus.encode_notify_privilege_info_ex(infos)
            for s in self.joined_sessions():
                if self.room_of(s) is room:
                    s.send_pdu(payload)

    # ----- 聊天（公聊/私聊/问师/答师/撤回/删除）转发 -----
    CHAT_TYPE_PUBLIC = 1
    CHAT_TYPE_TO_ONE = 2
    CHAT_TYPE_TO_TEACHER = 3
    CHAT_TYPE_TEACHER_ANSWER = 4
    CHAT_TYPE_RECALL = 98
    CHAT_TYPE_DELETE = 99

    def on_chat(self, sess: Session, pdu: bytes) -> None:
        """ChatPDU(-32198)：同房间转发。
        公聊/问师/答师 → 学生发送时排除本人（客户端已本地显示），教师保留回显；
        撤回/删除 → 广播给房内所有成员（含发送者，用于应用服务端状态）；
        私聊(type=2) → 只转给 ReqTargetUserID。
        """
        try:
            msg = pdus.decode_chat_pdu(pdu)
        except ValueError as e:
            log.warning("chat decode failed: %s hex=%s", e, pdu.hex()[:120])
            return
        room = self.room_of(sess)
        sender = getattr(sess, "member", None)
        content = "".join(c for _, c in msg["chats"])
        # 原版 App 每次入场都会发送一个 type=1、target=self、仅含 cin=0 且
        # 正文为空的聊天初始化包。它不是用户消息，不能广播成空白气泡。
        # 撤回/删除(98/99)本身允许没有正文，因此只过滤普通聊天类型。
        if msg["msg_type"] in (self.CHAT_TYPE_PUBLIC, self.CHAT_TYPE_TO_ONE,
                               self.CHAT_TYPE_TO_TEACHER, self.CHAT_TYPE_TEACHER_ANSWER) \
                and not content.strip():
            log.info("chat empty initialization dropped type=%d src=%d dst=%d props=%s",
                     msg["msg_type"], msg["source"], msg["target"], msg["props"])
            return
        relay_pdu = pdu
        props_override: dict[str, str] = {}
        # 原版聊天服务为每条正文分配递增 cin，客户端撤回/删除公聊时只按
        # 这个非零序号定位。客户端上行固定带 cin=0，不能直接原样回显。
        if room is not None and msg["msg_type"] in (
                self.CHAT_TYPE_PUBLIC, self.CHAT_TYPE_TO_ONE,
                self.CHAT_TYPE_TO_TEACHER, self.CHAT_TYPE_TEACHER_ANSWER):
            current = self.chat_serial.get(room.meeting_id, 0) + 1
            self.chat_serial[room.meeting_id] = current
            props_override["cin"] = str(current)
            props_override["tms"] = str(int(time.time()))
        elif msg["msg_type"] in (self.CHAT_TYPE_RECALL, self.CHAT_TYPE_DELETE):
            # 撤回回执的 tms 会被客户端保存为 rcltms，用于状态和重编辑时限。
            props_override["tms"] = str(int(time.time()))
        if props_override:
            relay_pdu = pdus.rebuild_chat_pdu(pdu, props_override)
            msg = pdus.decode_chat_pdu(relay_pdu)
        PduLog.recv(log, CMD.CMD_Chat_New, relay_pdu,
                    f"type={msg['msg_type']} src={msg['source']} dst={msg['target']} "
                    f"from={msg['props'].get('swd', '')} content={content!r}")
        if room is None:
            return
        if msg["msg_type"] == self.CHAT_TYPE_TO_ONE:
            t_sess = self.session_of_uid(msg["target"], room)
            if t_sess is not None:
                PduLog.send(log, CMD.CMD_Chat_New, pdu,
                            f"private relay uid={msg['target']}")
                t_sess.send_pdu(relay_pdu)
            else:
                log.warning("chat private target uid=%d not in room, dropped", msg["target"])
        else:
            # 学生端发送普通正文后会立即本地插入气泡；再收到服务器回传就会
            # 显示两次。教师端没有可靠的本地回显，因此教师仍包含在广播中。
            # 撤回/删除必须回传本人，让客户端按服务端 cin/tms 更新消息状态。
            exclude_sender = (
                sess if sender is not None and sender.is_attendee()
                and msg["msg_type"] in (
                    self.CHAT_TYPE_PUBLIC,
                    self.CHAT_TYPE_TO_TEACHER,
                    self.CHAT_TYPE_TEACHER_ANSWER,
                ) else None
            )
            PduLog.send(log, CMD.CMD_Chat_New, pdu,
                        f"broadcast n={len(room.connected_members())} "
                        f"sender_echo={exclude_sender is None}")
            self.broadcast(relay_pdu, room=room, exclude=exclude_sender)

    def on_ask_question(self, sess: Session, pdu: bytes) -> None:
        """AskQuestionPDU(-32199)：提问请求/应答，暂只记账不转发/不回显。"""
        room = self.room_of(sess)
        try:
            q = pdus.decode_ask_question(pdu)
            desc = (f"type={q['b_type']} req={q['req_uid']} total={q['total']} "
                    f"items={[(i['qid'], i['nick'], i['content'][:20]) for i in q['items']]}")
        except Exception:
            desc = f"pdu={pdu.hex()[:60]}"
        PduLog.recv(log, CMD.CMD_ASK_QUESTION, pdu,
                    f"room={getattr(room, 'meeting_id', None)} {desc} (log-only)")

    def on_request_privilege(self, sess: Session, pdu: bytes) -> None:
        """RequestPrivilege(-32230)：回 NotifyPrivilegeInfoEX(-32228)，把房间成员默认权限发给请求者。"""
        source, target = pdus.decode_request_privilege(pdu)
        room = self.room_of(sess)
        PduLog.fields(log, source=source, target=target, room=getattr(room, "meeting_id", None))
        infos: list[tuple[int, int, int]] = []
        if room is not None:
            for m in room.connected_members():
                if target in (-1, 0, m.user_id) or m.user_id == source:
                    priv = -1 if m.is_teacher() else self.attendee_default_privilege(room)
                    infos.append((m.user_id, priv, 0xFFFFFFFF))
        if not infos:
            m0 = getattr(sess, "member", None)
            priv = -1 if (m0 is not None and m0.is_teacher()) else self.attendee_default_privilege(room)
            infos.append((source, priv, 0xFFFFFFFF))
        resp = pdus.encode_notify_privilege_info_ex(infos)
        PduLog.send(log, CMD.CMD_Notify_PrivilegeInfoEX, resp, f"n={len(infos)}")
        sess.send_pdu(resp)

    def on_notify_privilege_info(self, sess: Session, pdu: bytes) -> None:
        """NotifyPrivilegeInfo(-32229)：App 上报自身权限，记账即可。"""
        source, target, priv, mask, active = pdus.decode_notify_privilege_info(pdu)
        room = self.room_of(sess)
        m = self.session_of_uid(source, room) if room else None
        if m is not None:
            m.priv = priv
        PduLog.fields(log, source=source, target=target, priv=priv, mask=mask, active=active)

    def on_server_doc_query_status(self, sess: Session, pdu: bytes) -> None:
        """没有进行中的服务端转换时返回空状态表，客户端无需持续等待。"""
        resp = struct.pack("<hB", CMD.CMD_SERVERDOC_QUERY_STATUS_RES_PDU, 0)
        PduLog.send(log, CMD.CMD_SERVERDOC_QUERY_STATUS_RES_PDU, resp,
                    "empty document status")
        sess.send_pdu(resp)

    def on_server_doc_convert(self, sess: Session, pdu: bytes) -> None:
        """把已上传的单张图片发布为 CRemoteDocument，并由 HTTP 提供背景图。"""
        try:
            s = pdus.Stream(pdu)
            s.read_int16(); op_type = s.read_int16(); uid = s.read_int32()
            s.read_int64(); doc_len = s.read_int32()
            creator_name = s.read_str(); url = s.read_str()
            doc_dbid = s.read_str(); doc_guid = s.read_str()
            doc_name = s.read_str()
        except Exception as exc:
            log.warning("server doc convert malformed: %s", exc)
            return
        room = self.room_of(sess)
        parsed = urlparse(url)
        rel = unquote(parsed.path or "").replace("\\", "/")
        root = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                            "work", "uploads"))
        local_file = ""
        if rel.startswith("/uploads/"):
            parts = [part for part in rel[len("/uploads/"):].split("/") if part]
            candidate = os.path.abspath(os.path.join(root, *parts))
            if (parts and all(part not in (".", "..") for part in parts)
                    and candidate.startswith(root + os.sep) and os.path.isfile(candidate)):
                local_file = candidate
        success = bool(op_type == 1 and room is not None and local_file)
        published_guid = b""
        if success:
            published_guid = netobj.guid_bytes(doc_guid)
            page_guid = uuid.uuid4().bytes
            try:
                numeric_dbid = int(doc_dbid)
            except (TypeError, ValueError):
                numeric_dbid = 0
            creator_web_id = netobj.DOCCONVERT_WEBID + (numeric_dbid & 0x0FFFFFFFFFFFFFFF)
            encoded = netobj.remote_image_document(
                published_guid, page_guid, creator_web_id,
                doc_name or os.path.basename(local_file), creator_name,
            )
            netobj.register_bk_image(page_guid, local_file)
            store = self.netobj_stores.setdefault(room.meeting_id, netobj.Store())
            obj, event = store.add_server_object("CRemoteDocument", encoded, uid)
            _img_obj, image_event = store.add_image_metadata(
                page_guid, uid, os.path.getsize(local_file), published_guid)
            for target in self._main_command_sessions(room):
                self._send_netobj(target, event)
                self._send_netobj(target, image_event)
            log.info("server image document published room=%d uid=%d doc=%s page=%s bytes=%d image_bytes=%d peers=%d",
                     room.meeting_id, uid, obj.guid.hex(), page_guid.hex(),
                     len(encoded), os.path.getsize(local_file),
                     len(self._main_command_sessions(room)))
        out = pdus.Stream()
        out.write_int16(CMD.CMD_SERVERDOC_CONVERT_OPERATOR_RES_PDU)
        out.write_int32(3 if success else 6)  # CONVERT_OK / FAILED
        out.write_str(doc_dbid)
        out.write_str(doc_guid)
        resp = out.getvalue()
        PduLog.send(log, CMD.CMD_SERVERDOC_CONVERT_OPERATOR_RES_PDU, resp,
                    f"uid={uid} op={op_type} name={doc_name!r} bytes={doc_len} "
                    f"uploaded={url!r} success={success} doc={published_guid.hex()}")
        sess.send_pdu(resp)

    def on_sync_object(self, sess: Session, pdu: bytes) -> None:
        """SyncObjectByCMD(-32210)：同步对象/窗口状态。
        - dwCommand==1 (GET)：回 dwCommand=3 + dwFromUser=0 + 房间当前状态（登录完成 + 初始状态）
        - dwCommand==2 (SET 全量)：记账并以 dwCommand=3 发给其他成员
        - dwCommand 4/6 (SET status)：记账并以 dwCommand=5/7 发给其他成员

        发送端在 setWindowStatus() 时已经更新本地状态；若服务器再回显给发送端，
        D-DOC/D-FBAR/W_PAGENUM 的监听器会互相触发，形成持续反馈环。
        """
        dw_command, from_user, _total, _pos, current_num, _ts, sync_list = pdus.decode_meeting_control_info(pdu)
        room = self.room_of(sess)
        sync_count = self.sync_object_counts.get(sess, 0) + 1
        self.sync_object_counts[sess] = sync_count
        sampled = sync_count <= 3 or sync_count % 500 == 0
        if sampled:
            log.info("SyncObject sampled command=%d from=%d n=%d room=%s count=%d names=%s",
                     dw_command, from_user, current_num,
                     getattr(room, "meeting_id", None), sync_count,
                     [name for name, *_ in sync_list])
        state = self.sync_state.setdefault(room.meeting_id, {}) if room is not None else {}
        if dw_command == 1:  # FUNCTION_GET_SYNCOBJECT → SEND(3) 带存量状态
            items = [(name, d1, d2, str_data) for name, (d1, d2, str_data) in state.items()]
            resp = pdus.encode_meeting_control_info(3, from_user=0, total=len(items), pos=0,
                                                    current_num=len(items), timestamp=0,
                                                    sync_list=items)
            if sampled:
                PduLog.send(log, CMD.CMD_Notify_SyncObjectByCMD, resp,
                            f"GET_SYNCOBJECT -> SEND_SYNCOBJECT n={len(items)} login-complete")
            sess.send_pdu(resp)
        elif dw_command == 2:  # FUNCTION_SET_SYNCOBJECT（全量替换）
            changed = False
            for name, d1, d2, str_data in sync_list:
                if state.get(name) != (d1, d2, str_data):
                    changed = True
                state[name] = (d1, d2, str_data)
            if not changed:
                return
            items = [(name, d1, d2, str_data) for name, (d1, d2, str_data) in state.items()]
            pdu3 = pdus.encode_meeting_control_info(3, from_user=1, total=len(items), pos=0,
                                                    current_num=len(items), timestamp=0,
                                                    sync_list=items)
            if sampled:
                PduLog.send(log, CMD.CMD_Notify_SyncObjectByCMD, pdu3,
                            f"SET full relay n={len(items)} peers-only")
            self.broadcast(pdu3, room=room, exclude=sess)
            if "IMP2" in state:
                self.push_member_privileges(room)
        elif dw_command in (4, 6):  # SET_SYNCOBJECT_STATUS / STATUSEX
            changed_items = []
            for name, d1, d2, str_data in sync_list:
                value = (d1, d2, str_data)
                if state.get(name) != value:
                    state[name] = value
                    changed_items.append((name, d1, d2, str_data))
            if changed_items:
                reply_cmd = 7 if dw_command == 6 else 5
                relay = pdus.encode_meeting_control_info(reply_cmd, from_user=from_user, total=1, pos=0,
                                                         current_num=len(changed_items), timestamp=0,
                                                         sync_list=changed_items)
                if sampled:
                    PduLog.send(log, CMD.CMD_Notify_SyncObjectByCMD, relay,
                                f"SET status relay cmd={reply_cmd} n={len(changed_items)} peers-only")
                self.broadcast(relay, room=room, exclude=sess)
                if any(name == "IMP2" for name, *_ in changed_items):
                    self.push_member_privileges(room)
        else:
            log.warning("sync object dw_command=%d unhandled", dw_command)

    def on_sync_control(self, sess: Session, pdu: bytes) -> None:
        """SyncControlByCMD(-32209)：定向转发客户端实时控制事件。

        教师点击学生摄像头时，App 发送 event=10047；学生收到后才真正调用
        openSelfVideo。此前该 PDU 未注册，因而按钮有动作但学生摄像头不启动。
        同一通道还承载 10048/10049/10056/10057/10099 等音视频协商事件。
        """
        dw_command, from_user, to_user, user_data, timestamp, string_data = \
            pdus.decode_meeting_control_command(pdu)
        room = self.room_of(sess)
        actual_from = int(getattr(getattr(sess, "member", None), "user_id", 0) or 0)
        PduLog.recv(log, CMD.CMD_Notify_SyncControlByCMD, pdu,
                    f"command={dw_command} from={from_user} to={to_user} event={user_data}")
        if room is None or not actual_from:
            log.warning("sync control ignored before join from=%d to=%d event=%d",
                        from_user, to_user, user_data)
            return
        if dw_command != 8:
            log.warning("sync control dw_command=%d unhandled", dw_command)
            return
        if from_user != actual_from:
            log.warning("sync control source corrected claimed=%d actual=%d event=%d",
                        from_user, actual_from, user_data)
            from_user = actual_from
        target = self.session_of_uid(to_user, room)
        if target is None:
            log.info("sync control target offline room=%d to=%d event=%d",
                     room.meeting_id, to_user, user_data)
            return
        relay = pdus.encode_meeting_control_command(
            dw_command, from_user, to_user, user_data, timestamp, string_data)
        PduLog.send(log, CMD.CMD_Notify_SyncControlByCMD, relay,
                    f"room={room.meeting_id} from={from_user} to={to_user} event={user_data}")
        target.send_pdu(relay)
        if user_data == 10047:  # 教师要求目标用户打开视频
            # 接收端依赖 Sync2Video 创建目标用户的 renderer。部分 App 构建
            # 没有在远程开启路径写入该状态，由服务端补齐。
            state = self.sync_state.setdefault(room.meeting_id, {})
            state["Sync2Video"] = (1, 0, str(to_user))
            self.push_sync_state(room=room, from_user=1)
        elif user_data == 10099:  # 关闭当前显示的视频
            state = self.sync_state.setdefault(room.meeting_id, {})
            current = state.get("Sync2Video")
            if current and str(current[2]).split(":", 1)[0] == str(to_user):
                fallback = room.host_user_id if room.host_user_id != to_user else 0
                state["Sync2Video"] = (1, 0, str(fallback))
                self.push_sync_state(room=room, from_user=1)

    # ----- 入会/离会 -----

    def on_join(self, sess: Session, pdu: bytes) -> None:
        req = pdus.decode_join_meeting(pdu)
        self.sessions[sess] = "meeting"
        room = self.rooms.get_or_create(req.meeting_id)
        if room is None:
            log.warning("join refused meeting_id=%d (rooms full / auto_create off) -> close", req.meeting_id)
            sess.close()
            return
        sess.room = room  # type: ignore[attr-defined]
        self.meeting = room.meeting_id
        # 服务端按注册表覆盖角色：teacher->1 / student->2；未注册保留客户端提交值
        base_role = auth_mod.resolve_role_for_webuid(self._cfg(), req.web_user_id, req.user_role)
        if base_role != req.user_role:
            log.info("role override webuid=%s role=%s -> %s", req.web_user_id, req.user_role, base_role)
        # ---- 主讲/助教角色位分配 ----
        is_teacher = Room.is_teacher_role(base_role)
        is_helper = int(base_role or 0) == ROLE_USER_HELPER
        if is_helper:
            member_role = ROLE_USER_HELPER
        elif is_teacher:
            if room.host_user_id == 0 or room.get(room.host_user_id) is None:
                member_role = ROLE_BASE | ROLE_PRESENTER  # 5：主讲
            else:
                member_role = ROLE_BASE | ROLE_HOST  # 9：助教
        else:
            member_role = ROLE_ATTENDEE  # 2：学生
        member = room.enroll(req.nick, req.web_user_id, member_role)
        member.hidden = is_helper
        if member.web_user_id and self.scenario and self.scenario.is_muted_webuid(member.web_user_id):
            member.muted = True
        sess.member = member  # type: ignore[attr-defined]
        if is_teacher and (member_role & ROLE_PRESENTER):
            room.assign_host(member.user_id)
            self.ensure_presenter_video_sync(room)
        PduLog.fields(log, uid=member.user_id, nick=member.nick, role=member.role,
                      web=member.web_user_id, meeting=room.meeting_id)
        resp = pdus.encode_notify_join_meeting(member.user_id, room.meeting_id, member.role)
        PduLog.send(log, CMD.CMD_Notify_JoinMeeting, resp, f"uid={member.user_id} role={member.role}")
        sess.send_pdu(resp)
        if member.muted:
            deny = pdus.encode_notify_deny_speak(member.user_id)
            PduLog.send(log, CMD.CMD_Notify_DenySpeak, deny, f"uid={member.user_id} (初始禁言)")
            sess.send_pdu(deny)
        if self._flag("broadcast_join", True):
            self.broadcast_members(room)
        if self._flag("broadcast_join_order", True):
            self.broadcast_members_order(room)
        # ---- 广播 NotifyMeetingPrivilegeInfo（主讲 HostUserID）+ 同步当前 AAQ 窗口状态 ----
        self.push_meeting_privilege(room=room)
        self.push_sync_state(room=room, to=sess, from_user=1)
        # 入会时立即同步课堂成员权限（尤其是 IMP2 的学生开麦权限），
        # 避免客户端先按本地默认值显示，随后才被服务端状态纠正。
        self.push_member_privileges(room)

    def on_leave_meeting(self, sess: Session, pdu: bytes) -> None:
        uid = pdus.decode_leave_meeting(pdu)
        room = self.room_of(sess)
        member = getattr(sess, "member", None)
        if not room or not member or member.user_id != uid:
            log.warning("LeaveMeeting uid=%d not matched, ignore", uid)
            return
        PduLog.fields(log, uid=uid, nick=member.nick, room=room.meeting_id)
        was_host = (room.host_user_id == uid)
        self._purge_netobj_owner(room, uid, exclude=sess)
        member.connected = False
        room.remove(uid)
        sess.member = None  # type: ignore[attr-defined]
        if was_host:
            promoted = room.promote_next_host()
            if promoted:
                log.info("host promoted uid=%d (was %d) room=%d", promoted, uid, room.meeting_id)
                self.sync_state.setdefault(room.meeting_id, {})["Sync2Video"] = (1, 0, str(promoted))
                self.push_sync_state(room=room, from_user=1)
        total = len(room.roster_tuples())
        leave_pdu = pdus.encode_notify_leave_meeting(uid, total)
        PduLog.send(log, CMD.CMD_Notify_LeaveMeeting, leave_pdu, f"uid={uid} total={total}")
        self.broadcast(leave_pdu, room=room, exclude=sess)
        if self._flag("broadcast_leave", True):
            self.broadcast_members(room)
            if self._flag("broadcast_join_order", True):
                self.broadcast_members_order(room)
        self.push_meeting_privilege(room=room)

    def on_disconnect(self, sess: Session) -> None:
        """会话断开：从所在房间移除成员，并向该房间重发名单。"""
        self.remove_media(sess)
        room = self.room_of(sess)
        member = getattr(sess, "member", None)
        if room and member is not None:
            log.info("disconnect uid=%d nick=%s room=%d", member.user_id, member.nick, room.meeting_id)
            was_host = (room.host_user_id == member.user_id)
            self._purge_netobj_owner(room, member.user_id, exclude=sess)
            member.connected = False
            room.remove(member.user_id)
            sess.room = None  # type: ignore[attr-defined]
            sess.member = None  # type: ignore[attr-defined]
            if was_host:
                promoted = room.promote_next_host()
                if promoted:
                    log.info("host promoted uid=%d (was %d) room=%d", promoted, member.user_id, room.meeting_id)
                    self.sync_state.setdefault(room.meeting_id, {})["Sync2Video"] = (1, 0, str(promoted))
                    self.push_sync_state(room=room, from_user=1)
            total = len(room.roster_tuples())
            leave_pdu = pdus.encode_notify_leave_meeting(member.user_id, total)
            self.broadcast(leave_pdu, room=room)
            if self._flag("broadcast_leave", True):
                self.broadcast_members(room)
                if self._flag("broadcast_join_order", True):
                    self.broadcast_members_order(room)
            self.push_meeting_privilege(room=room)

    # ----- 心跳 -----

    def on_keep_alive(self, sess: Session, pdu: bytes) -> None:
        uid, web_id, status = pdus.decode_keep_alive(pdu)
        PduLog.recv(log, CMD.CMD_KeepAliveData, pdu, f"uid={uid} web={web_id} status={status}")
        if self.scenario is None or self.scenario.keepalive_reply:
            resp = pdus.encode_keep_alive_res(uid)
            PduLog.send(log, CMD.CMD_NOTIFY_KeepAliveData, resp, f"uid={uid}")
            sess.send_pdu(resp)

    # ----- 状态位（举手/麦/摄像头）-----

    def on_status_info(self, sess: Session, pdu: bytes) -> None:
        source_uid, uid, status, mask = pdus.decode_notify_user_status_info(pdu)
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_Notify_UserStatusInfo, pdu,
                    f"source={source_uid} uid={uid} status=0x{status & 0xFFFFFFFF:08x} mask=0x{mask & 0xFFFFFFFF:08x}")
        if not room:
            return
        actor = getattr(sess, "member", None)
        # 学生自助开麦必须同时具备课堂权限 IMP2 的 bit16；教师/主持人
        # 远程打开学生麦克风不受此限制。
        if (actor is not None and actor.user_id == uid and actor.is_attendee()
                and (status & 1) and not (self.attendee_default_privilege(room) & 16)):
            status &= ~1
            log.info("reject self microphone uid=%d: classroom privilege disabled", uid)
            sess.send_pdu(pdus.encode_notify_deny_speak(uid))
        m = room.apply_status(uid, status, mask)
        if m:
            log.info("status change uid=%d -> 0x%08x (%s)", uid, m.status, m.describe_status())
            if (m.user_id == room.host_user_id and (mask & 2) and (status & 2)
                    and self.ensure_presenter_video_sync(room)):
                self.push_sync_state(room=room, from_user=1)
            if self._flag("auto_status_sync", False):
                self.broadcast_status(room)

    def on_status_mass(self, sess: Session, pdu: bytes) -> None:
        source_uid, status, mask, uids = pdus.decode_notify_user_status_mass(pdu)
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_Notify_UserStatusInfoMass, pdu,
                    f"source={source_uid} status=0x{status & 0xFFFFFFFF:08x} mask=0x{mask & 0xFFFFFFFF:08x} n={len(uids)}")
        if not room:
            return
        changed = 0
        for uid in uids:
            if room.apply_status(uid, status, mask):
                changed += 1
        if changed and self.scenario and self.scenario.cfg.get("memberlist", {}).get("auto_status_sync", True):
            self.broadcast_status(room)

    # ----- 禁言/发言 -----

    def on_allow_speak(self, sess: Session, pdu: bytes) -> None:
        uid, source = pdus.decode_allow_speak(pdu)
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_AllowSpeak, pdu, f"uid={uid} source={source}")
        if room:
            m = room.set_muted(uid, False)
            if m:
                log.info("allow speak uid=%d nick=%s", uid, m.nick)
        if self.scenario is None or self.scenario.cfg.get("speak", {}).get("relay_notify", True):
            target = self.session_of_uid(uid, room) or sess
            resp = pdus.encode_notify_allow_speak(uid, source)
            PduLog.send(log, CMD.CMD_Notify_AllowSpeak, resp, f"uid={uid} target={source}")
            target.send_pdu(resp)

    def on_deny_speak(self, sess: Session, pdu: bytes) -> None:
        uid, source = pdus.decode_deny_speak(pdu)
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_DenySpeak, pdu, f"uid={uid} source={source}")
        if room:
            m = room.set_muted(uid, True)
            if m:
                log.info("deny speak uid=%d nick=%s", uid, m.nick)
        if self.scenario is None or self.scenario.cfg.get("speak", {}).get("relay_notify", True):
            target = self.session_of_uid(uid, room) or sess
            resp = pdus.encode_notify_deny_speak(uid)
            PduLog.send(log, CMD.CMD_Notify_DenySpeak, resp, f"uid={uid}")
            target.send_pdu(resp)

    # ----- 视频权限/请求 -----

    def on_allow_video(self, sess: Session, pdu: bytes) -> None:
        video_uid, requester_uid, channel = pdus.decode_allow_video(pdu)
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_AllowVideo, pdu,
                    f"video={video_uid} requester={requester_uid} channel={channel}")
        # 回执应发给观看请求者；旧实现反向发给了被观看的视频源。
        requester = self.session_of_uid(requester_uid, room) or sess
        resp = pdus.encode_notify_allow_video(requester_uid, video_uid)
        requester.send_pdu(resp)
        PduLog.send(log, CMD.CMD_Notify_AllowVideo, resp,
                    f"requester={requester_uid} video={video_uid}")

    def on_deny_video(self, sess: Session, pdu: bytes) -> None:
        video_uid, requester_uid = pdus.decode_deny_video(pdu)
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_DenyVideo, pdu,
                    f"video={video_uid} requester={requester_uid}")
        requester = self.session_of_uid(requester_uid, room) or sess
        resp = pdus.encode_notify_deny_video(requester_uid, video_uid)
        requester.send_pdu(resp)
        PduLog.send(log, CMD.CMD_Notify_DenyVideo, resp,
                    f"requester={requester_uid} video={video_uid}")

    # ----- 成员统计 -----

    def on_request_all_students(self, sess: Session, pdu: bytes) -> None:
        room = self.room_of(sess)
        PduLog.recv(log, CMD.CMD_RequestAllStudentsInfoForClass, pdu)
        if not room:
            return
        entries = [(m.web_user_id, m.nick, 1) for m in room.connected_members()
                  if m.is_attendee() and m.web_user_id]
        resp = pdus.encode_notify_request_all_students(entries, complete=True)
        PduLog.send(log, CMD.CMD_Notify_RequestAllStudentsInfoForClass, resp,
                    f"room={room.meeting_id} n={len(entries)}")
        sess.send_pdu(resp)

    # ----- 点名 ----------

    def on_request_naming(self, sess: Session, pdu: bytes) -> None:
        uid, b_time, info = pdus.decode_request_naming(pdu)
        room = self.room_of(sess)
        if not room:
            return
        member = sess.member  # type: ignore[attr-defined]
        if not member or member.user_id != uid:
            return
        ns = room.start_naming(uid)
        PduLog.recv(log, CMD.CMD_RequestNaming, pdu, f"uid={uid} bTime={b_time}")
        PduLog.send(log, CMD.CMD_RequestNamingRes, b"",
                    f"response=1 times={ns.naming_times}")
        sess.send_pdu(pdus.encode_request_naming_res(1, ns.naming_times))
        relay = pdus.encode_request_naming_relay(uid, b_time, ns.naming_times)
        PduLog.send(log, CMD.CMD_RequestNaming, relay, f"转发给学生 bTime={b_time} times={ns.naming_times}")
        self.broadcast(relay, room=room, only_attendee=True)

    def on_reply_naming(self, sess: Session, pdu: bytes) -> None:
        uid, b_time, string_info, mem_info = pdus.decode_reply_naming(pdu)
        room = self.room_of(sess)
        if not room or not room.naming or not room.naming.active:
            return
        member = room.members.get(uid)
        if not member or not member.is_attendee():
            return
        if not member.confirmed:
            member.confirmed = True
            member.reply_time = int(time.time())
        PduLog.recv(log, CMD.CMD_ReplyNaming, pdu,
                    f"uid={uid} bTime={b_time} traj={len(mem_info.get(2, b''))}B")
        sess.send_pdu(pdus.encode_reply_naming_res(1))
        ns = room.naming
        total, confirmed, timeout = room.summary(ns)
        payload = pdus.encode_notify_naming_info(
            # 过程更新使用 bType=0 + bComplete=false；原版客户端只累积
            # PendingMap，不会提前把当前轮计入 RollCallAllInfoMap。
            0, ns.start_tm, False, ns.naming_times, ns.naming_times,
            total, confirmed, timeout, ns.as_byte_map(room.ordered_members()),
        )
        PduLog.send(log, CMD.CMD_NotifyNamingInfo, payload,
                    f"total={total} confirmed={confirmed} timeout={timeout}")
        self.broadcast(payload, room=room)

    def on_request_end_naming(self, sess: Session, pdu: bytes) -> None:
        uid = pdus.decode_request_end_naming(pdu)
        room = self.room_of(sess)
        if not room or not room.naming:
            return
        room.end_naming(uid)
        PduLog.recv(log, CMD.CMD_RequestEndNaming, pdu, f"uid={uid}")
        ns = room.naming
        total, confirmed, timeout = room.summary(ns)
        payload = pdus.encode_notify_naming_info(
            0, ns.start_tm, True, ns.naming_times, ns.naming_times,
            total, confirmed, timeout, ns.as_byte_map(room.ordered_members()),
        )
        self.broadcast(payload, room=room)

    def on_request_naming_info(self, sess: Session, pdu: bytes) -> None:
        uid, naming_times = pdus.decode_request_naming_info(pdu)
        room = self.room_of(sess)
        if not room or not room.naming:
            return
        PduLog.recv(log, CMD.CMD_REQUEST_NAMINGINFO, pdu, f"uid={uid} times={naming_times}")
        ns = room.naming
        # lNamingTimes=0 表示刷新最新结果列表，只需摘要(type=1)；指定当前
        # 轮次则返回可直接展示的完整明细(type=0)。绝不能用当前轮冒充其他轮次。
        if naming_times not in (0, ns.naming_times):
            log.info("naming info unavailable requested=%d current=%d", naming_times, ns.naming_times)
            return
        total, confirmed, timeout = room.summary(ns)
        sess.send_pdu(pdus.encode_notify_naming_info(
            1 if naming_times == 0 else 0,
            ns.start_tm, True, ns.naming_times, ns.naming_times,
            total, confirmed, timeout, ns.as_byte_map(room.ordered_members()),
        ))


_meeting_handler: MeetingServerHandler | None = None


def build_handlers(sessions: dict[Session, str], meeting_ip: str, meeting_port: int,
                   scenario=None) -> dict[str, object]:
    login = LoginServerHandler(meeting_ip, meeting_port, sessions)
    meeting = MeetingServerHandler(sessions, scenario=scenario)
    meeting._reg(CMD.CMD_JoinMeeting, meeting.on_join)
    meeting._reg(CMD.CMD_Chat_New, meeting.on_chat)
    meeting._reg(CMD.CMD_ForwardMessage, meeting.on_forward_message)
    meeting._reg(CMD.CMD_DS, meeting.on_desktop_share_request)
    meeting._reg(CMD.CMD_SendBulkData, meeting.on_bulk_data)
    meeting._reg(CMD.CMD_SERVERDOC_QUERY_STATUS_PDU, meeting.on_server_doc_query_status)
    meeting._reg(CMD.CMD_SERVERDOC_CONVERT_OPERATOR_PDU, meeting.on_server_doc_convert)
    meeting._reg(CMD.CMD_SearchUser, meeting.on_search_user)
    meeting._reg(CMD.CMD_StatComputeInfo, meeting.on_stat_compute_info)
    meeting._reg(CMD.CMD_ASK_QUESTION, meeting.on_ask_question)
    meeting._reg(CMD.CMD_RequestPrivilege, meeting.on_request_privilege)
    meeting._reg(CMD.CMD_Notify_PrivilegeInfo, meeting.on_notify_privilege_info)
    meeting._reg(CMD.CMD_Notify_SyncObjectByCMD, meeting.on_sync_object)
    meeting._reg(CMD.CMD_Notify_SyncControlByCMD, meeting.on_sync_control)
    meeting._reg(CMD.CMD_LeaveMeeting, meeting.on_leave_meeting)
    meeting._reg(CMD.CMD_KeepAliveData, meeting.on_keep_alive)
    meeting._reg(CMD.CMD_Notify_UserStatusInfo, meeting.on_status_info)
    meeting._reg(CMD.CMD_Notify_UserStatusInfoMass, meeting.on_status_mass)
    meeting._reg(CMD.CMD_AllowSpeak, meeting.on_allow_speak)
    meeting._reg(CMD.CMD_DenySpeak, meeting.on_deny_speak)
    meeting._reg(CMD.CMD_AllowVideo, meeting.on_allow_video)
    meeting._reg(CMD.CMD_DenyVideo, meeting.on_deny_video)
    meeting._reg(CMD.CMD_RequestAllStudentsInfoForClass, meeting.on_request_all_students)
    meeting._reg(CMD.CMD_RequestNaming, meeting.on_request_naming)
    meeting._reg(CMD.CMD_ReplyNaming, meeting.on_reply_naming)
    meeting._reg(CMD.CMD_RequestEndNaming, meeting.on_request_end_naming)
    meeting._reg(CMD.CMD_REQUEST_NAMINGINFO, meeting.on_request_naming_info)
    global _meeting_handler
    _meeting_handler = meeting
    return {"login": login, "meeting": meeting}


def dispatch(sess: Session, kind: str, handlers: dict[str, object], pdu: bytes) -> None:
    h = handlers[kind]
    h.on_frame(sess, pdu)


def cmd_name(cmd: int) -> str:
    from .logx import cmd_name as _cn
    return _cn(cmd)














