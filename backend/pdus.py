"""各 PDU 的序列化（服务端→客户端）与反序列化（客户端→服务端），只覆盖 MVP 链路需要的字段。

注意：原版 IPDU.BaseDecode 用 getShort() 读命令号（2 字节），因此所有 encode 一律先写
short 命令头；字段则按各 PDU 的 decode/encode 逐一对齐（全部小端，字符串 GBK）。
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field

from . import commands as CMD
from .codec import Stream
from .config import PDU_VERSION, PROXY_ID, SERVER_TYPE


# ===================== 服务端→客户端 =====================


def encode_get_server_info_res(ip_int: int, cmd_port: int,
                               audio_port: int | None = None,
                               video_port: int | None = None,
                               net_disk_param: str = "") -> bytes:
    """返回命令/音频/视频三个连接端口；旧调用未传媒体端口时复用命令端口。"""
    audio_port = cmd_port if audio_port is None else audio_port
    video_port = cmd_port if video_port is None else video_port
    s = Stream()
    s.write_int16(CMD.CMD_GETSERVERINFORESEX_PDU)
    s.write_int16(0)  # response OK
    s.write_int32(ip_int)
    s.write_int16(cmd_port)
    s.write_int16(audio_port)
    s.write_int16(video_port)
    s.write_int32(PROXY_ID)
    s.write_int32(0)  # dwUserID 0
    s.write_str_set([])  # Provider
    s.write_str(SERVER_TYPE)  # szType
    # WebDAVServerMgr 解析格式：server_id<TAB>ip<TAB>port<TAB>。
    s.write_str(net_disk_param)  # NetDiskParam
    s.write_str_str_map({})  # m_Info
    return s.getvalue()


def encode_notify_join_meeting(user_id: int, meeting_id: int, role: int, server_time: int | None = None) -> bytes:
    if server_time is None:
        server_time = int(time.time())
    s = Stream()
    s.write_int16(CMD.CMD_Notify_JoinMeeting)
    s.write_int32(0)  # dwResult=0
    s.write_int32(user_id)
    s.write_int32(meeting_id)
    s.write_int32(0)  # dwPublicIP
    s.write_byte(0)  # bMeetingMode
    s.write_int32(server_time)
    s.write_int16(role)
    s.write_int32(0)  # dwNextOpt
    s.write_int64(server_time * 1000)  # ullRoomSvrStartTime (ms)
    s.write_byte_str_map({})  # ExtInfo
    return s.getvalue()


def encode_notify_user_join_ex(total: int, members: list[tuple[int, int, str, int]]) -> bytes:
    """members: [(user_id, role, nick, web_user_id)]"""
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserJoinEX)
    s.write_int32(total)
    s.write_int32(len(members))
    for uid, role, nick, wid in members:
        s.write_int32(uid)
        s.write_int16(role)
        s.write_int32(0)  # status
        s.write_str(nick)
        s.write_int64(wid)
        s.write_int32(PROXY_ID)
    return s.getvalue()


def encode_notify_user_join(total: int, member: tuple[int, int, str, int],
                            status: int = 0) -> bytes:
    """SearchUser 命中时返回单成员 NotifyUserJoinPDU。"""
    uid, role, nick, wid = member
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserJoin)
    s.write_int32(total)
    s.write_int32(uid)
    s.write_int16(role)
    s.write_int32(status)
    s.write_str(nick)
    s.write_int64(wid)
    s.write_int32(PROXY_ID)
    return s.getvalue()


def encode_notify_user_join_ex_order(total: int, members: list[tuple[int, int, str, int]]) -> bytes:
    """NotifyUserJoinExOrderPDU(-32217)：结构与 EX 一致，教师端用于排序。"""
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserJoinExOrder)
    s.write_int32(total)
    s.write_int32(len(members))
    for uid, role, nick, wid in members:
        s.write_int32(uid)
        s.write_int16(role)
        s.write_int32(0)
        s.write_str(nick)
        s.write_int64(wid)
        s.write_int32(PROXY_ID)
    return s.getvalue()


def encode_notify_leave_meeting(user_id: int, total: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_LeaveMeeting)
    s.write_int32(user_id)
    s.write_int32(total)
    return s.getvalue()


def encode_notify_user_status_ex(entries: list[tuple[int, int, int]]) -> bytes:
    """NotifyUserStatusInfoEXPDU(-32218)：entries=[(uid, status, mask)]"""
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserStatusInfoEX)
    s.write_int32(len(entries))
    for uid, status, mask in entries:
        s.write_int32(uid)
        s.write_int32(status & 0xFFFFFFFF)
        s.write_int32(mask & 0xFFFFFFFF)
    return s.getvalue()


def encode_notify_user_status_info(source_uid: int, uid: int, status: int, mask: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserStatusInfo)
    s.write_int32(source_uid)
    s.write_int32(uid)
    s.write_int32(status & 0xFFFFFFFF)
    s.write_int32(mask & 0xFFFFFFFF)
    return s.getvalue()


def encode_notify_user_status_mass(source_uid: int, status: int, mask: int, uids: list[int]) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_UserStatusInfoMass)
    s.write_int32(source_uid)
    s.write_int32(status & 0xFFFFFFFF)
    s.write_int32(mask & 0xFFFFFFFF)
    s.write_int32(len(uids))
    for uid in uids:
        s.write_int32(uid)
    return s.getvalue()


def encode_notify_allow_speak(user_id: int, target_id: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_AllowSpeak)
    s.write_int32(user_id)
    s.write_int32(target_id)
    return s.getvalue()


def encode_notify_deny_speak(user_id: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_DenySpeak)
    s.write_int32(user_id)
    return s.getvalue()


def decode_allow_video(data: bytes) -> tuple[int, int, int]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_AllowVideo, cmd
    return s.read_int32(), s.read_int32(), s.read_int16()


def encode_notify_allow_video(request_uid: int, source_uid: int, result: int = 0) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_AllowVideo)
    s.write_int32(result)
    s.write_int32(request_uid)
    s.write_int32(source_uid)
    return s.getvalue()


def decode_deny_video(data: bytes) -> tuple[int, int]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_DenyVideo, cmd
    return s.read_int32(), s.read_int32()


def encode_notify_deny_video(request_uid: int, source_uid: int, result: int = 0) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_Notify_DenyVideo)
    s.write_int32(result)
    s.write_int32(request_uid)
    s.write_int32(source_uid)
    return s.getvalue()


def encode_server_notify(wtype: int, info_map: dict[str, str]) -> bytes:
    """ServerNotifyPDU(-32663)：m_wType(short) + byte count + (GBK key, GBK value)。"""
    s = Stream()
    s.write_int16(CMD.CMD_SERVER_NOTIFY_PDU)
    s.write_int16(wtype)
    s.write_byte(len(info_map))
    for k, v in info_map.items():
        s.write_str(k)
        s.write_str(v)
    return s.getvalue()


def encode_server_notify_client(code: int, text: str) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_SERVER_NOTIFY_CLIENT_PDU)
    s.write_int32(code)
    s.write_str(text)
    return s.getvalue()


def encode_notify_request_all_students(
    entries: list[tuple[int, str, int]],
    complete: bool = True,
    name_times: int = 0,
) -> bytes:
    """NotifyRequestAllStudentsInfoForClassPDU(-32211)。
    entries=[(web_user_id, nick, client_type)]（其余统计字段给默认值）。"""
    s = Stream()
    s.write_int16(CMD.CMD_Notify_RequestAllStudentsInfoForClass)
    s.write_int32(len(entries))
    for wid, nick, ctype in entries:
        s.write_int64(wid)
        s.write_int16(0)  # wUserAbsent
        s.write_int16(0)  # wUserAttend
        s.write_int16(0)  # wUserRollCallAttendTime
        s.write_int16(0)  # wUserRollCallSucessTime
        s.write_str(nick)
        s.write_int32(ctype)
    s.write_bool(complete)
    s.write_int16(name_times)
    return s.getvalue()


def encode_request_naming_res(response: int, naming_times: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_RequestNamingRes)
    s.write_int32(response)
    s.write_int64(naming_times)
    return s.getvalue()


def encode_request_naming_relay(teacher_uid: int, b_time: int, naming_times: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_RequestNaming)
    s.write_int32(teacher_uid)
    s.write_byte(b_time & 0xFF)
    s.write_byte_str_map({1: str(naming_times)})
    return s.getvalue()


def encode_reply_naming_res(result: int) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_ReplyNamingRes)
    s.write_int32(result)
    return s.getvalue()


def encode_notify_naming_info(
    b_type: int,
    start_tm: int,
    complete: bool,
    cur_times: int,
    max_times: int,
    total: int,
    confirmed: int,
    timeout: int,
    naming_map: dict[int, int],
) -> bytes:
    """对齐 NotifyNamingInfoPDU.decode：bType/ullStartTM/bComplete 后用 getInt 读
    lCurNamingTimes/lMaxNamingTimes（int32），随后三个 int，最后 ReadMap(Integer,Byte)。"""
    s = Stream()
    s.write_int16(CMD.CMD_NotifyNamingInfo)
    s.write_byte(b_type)
    s.write_int64(start_tm)
    s.write_bool(complete)
    s.write_int32(cur_times)
    s.write_int32(max_times)
    s.write_int32(total)
    s.write_int32(confirmed)
    s.write_int32(timeout)
    s.write_int32_byte_map(naming_map)
    return s.getvalue()


def encode_keep_alive_res(user_id: int, result: int = 0) -> bytes:
    s = Stream()
    s.write_int16(CMD.CMD_NOTIFY_KeepAliveData)
    s.write_int32(user_id)
    s.write_int32(result)
    return s.getvalue()



# ===================== 权限下发 / 同步对象（App 登录收尾必需） =====================

def encode_notify_privilege_info_ex(infos: list[tuple[int, int, int]]) -> bytes:
    """NotifyPrivilegeInfoEXPDU(-32228)：infos=[(TargetUserID, UserPrivilege, UserPrivilegeMask)]
    App 端 PrivilegeMgr.onNotifyPrivilegeInfoEx 迭代该数组。"""
    s = Stream()
    s.write_int16(CMD.CMD_Notify_PrivilegeInfoEX)
    s.write_int32(len(infos))
    for target, priv, mask in infos:
        s.write_int32(target)
        s.write_int32(priv & 0xFFFFFFFF)
        s.write_int32(mask & 0xFFFFFFFF)
    return s.getvalue()


def decode_request_privilege(data: bytes) -> tuple[int, int]:
    """RequestPrivilegePDU(-32230)：ReqSourceUserID + ReqTargetUserID(-1=全部)。"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_RequestPrivilege, cmd
    return s.read_int32(), s.read_int32()


def decode_notify_privilege_info(data: bytes) -> tuple[int, int, int, int, int]:
    """NotifyPrivilegeInfoPDU(-32229)：ReqSourceUserID + (Target,Priv,Mask) + bActiveAction。"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_Notify_PrivilegeInfo, cmd
    source = s.read_int32()
    target = s.read_int32()
    priv = s.read_int32()
    mask = s.read_int32()
    active = s.read_byte()
    return source, target, priv, mask, active


def encode_meeting_control_info(dw_command: int, from_user: int = 0, total: int = 0,
                                pos: int = 0, current_num: int = 0, timestamp: int = 0,
                                sync_list: list[tuple[str, int, int, str]] | None = None) -> bytes:
    """MeetingControlInfoPDU(-32210)：同步对象/窗口状态。
    sync_list=[(Name, dwUserData1, dwUserData2, StringData)]，ControlInfo 顺序 Name/d1/d2/StringData。
    登录收尾关键：GET_SYNCOBJECT(1) 必须回 dwCommand=3 + dwFromUser=0 + total=0 + 空列表，
    触发 App recvSyncObjComplete -> postMsgToMainUIThread(1,49,0) -> onLoginOK。"""
    s = Stream()
    s.write_int16(CMD.CMD_Notify_SyncObjectByCMD)
    s.write_byte(dw_command)
    s.write_int32(from_user)
    s.write_int32(total)
    s.write_int32(pos)
    s.write_int32(current_num)
    s.write_int32(timestamp)
    for name, d1, d2, str_data in (sync_list or []):
        s.write_str(name)
        s.write_int32(d1)
        s.write_int32(d2)
        s.write_str(str_data)
    return s.getvalue()


def decode_meeting_control_info(data: bytes) -> tuple[int, int, int, int, int, int, list[tuple[str, int, int, str]]]:
    """MeetingControlInfoPDU(-32210) 客户端->服务端：命令字节 + 5 个 int + ControlInfo 列表。"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_Notify_SyncObjectByCMD, cmd
    dw_command = s.read_byte()
    from_user = s.read_int32()
    total = s.read_int32()
    pos = s.read_int32()
    current_num = s.read_int32()
    timestamp = s.read_int32()
    sync_list = []
    for _ in range(current_num):
        name = s.read_str()
        d1 = s.read_int32()
        d2 = s.read_int32()
        str_data = s.read_str()
        sync_list.append((name, d1, d2, str_data))
    return dw_command, from_user, total, pos, current_num, timestamp, sync_list


def encode_meeting_control_command(dw_command: int, from_user: int, to_user: int,
                                   user_data: int, timestamp: int = 0,
                                   string_data: str = "") -> bytes:
    """MeetingControlCommandPDU(-32209)：用户间实时控制事件。

    原版 ``SyncMgr.sendEventMessage`` 使用 dwCommand=8；摄像头远程开启/关闭、
    麦克风远程控制等事件号存放在 user_data 中，并定向发送给 to_user。
    """
    s = Stream()
    s.write_int16(CMD.CMD_Notify_SyncControlByCMD)
    s.write_byte(dw_command)
    s.write_int32(from_user)
    s.write_int32(to_user)
    s.write_int32(user_data)
    s.write_int32(timestamp)
    s.write_str(string_data or "")
    return s.getvalue()


def decode_meeting_control_command(data: bytes) -> tuple[int, int, int, int, int, str]:
    """解码原版 MeetingControlCommandPDU(-32209)。"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_Notify_SyncControlByCMD, cmd
    return (s.read_byte(), s.read_int32(), s.read_int32(), s.read_int32(),
            s.read_int32(), s.read_str())



# ===================== 客户端→服务端 =====================


@dataclass
class GetServerInfoRequest:
    version: int = PDU_VERSION
    proxy_ids: list[int] = field(default_factory=list)
    meeting_id: int = 0
    nick: str = ""
    web_user_id: int = 0
    user_id: int = 0
    lang: int = 1
    client_use_server_type: int = 0
    client_type: int = 1
    user_role: int = 0
    info: dict[str, str] = field(default_factory=dict)


def decode_get_server_info(data: bytes) -> GetServerInfoRequest:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_GETSERVERINFOEX2_PDU, cmd
    r = GetServerInfoRequest()
    r.version = s.read_int32()
    r.proxy_ids = s.read_int_set()
    r.meeting_id = s.read_int32()
    r.nick = s.read_str()
    r.web_user_id = s.read_int64()
    r.user_id = s.read_int32()
    r.lang = s.read_byte()
    r.client_use_server_type = s.read_byte()
    r.client_type = s.read_int32()
    r.user_role = s.read_int16()
    r.info = s.read_str_str_map()
    return r


@dataclass
class JoinMeetingRequest:
    version: int = PDU_VERSION
    meeting_id: int = 0
    user_id: int = 0
    nick: str = ""
    proxy_server_id: int = 0
    web_user_id: int = 0
    company_id: int = 0
    user_role: int = 0
    meeting_attrib: int = 0
    times_id: int = 0
    client_type: int = 1
    extra: dict[int, str] = field(default_factory=dict)


def decode_join_meeting(data: bytes) -> JoinMeetingRequest:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_JoinMeeting, cmd
    r = JoinMeetingRequest()
    r.version = s.read_int32()
    r.meeting_id = s.read_int32()
    r.user_id = s.read_int32()
    r.nick = s.read_str()
    r.proxy_server_id = s.read_int32()
    r.web_user_id = s.read_int64()
    r.company_id = s.read_int32()
    r.user_role = s.read_int16()
    r.meeting_attrib = s.read_int32()
    r.times_id = s.read_int16()
    r.client_type = s.read_int32()
    r.extra = s.read_byte_str_map()
    return r


def decode_request_naming(data: bytes) -> tuple[int, int, dict[int, str]]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_RequestNaming, cmd
    user_id = s.read_int32()
    b_time = s.read_byte()
    info = s.read_byte_str_map()
    return user_id, b_time, info


def decode_reply_naming(data: bytes) -> tuple[int, int, dict[int, str], dict[int, bytes]]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_ReplyNaming, cmd
    user_id = s.read_int32()
    b_time = s.read_byte()
    string_info = s.read_byte_str_map()
    mem_info = s.read_byte_bytes_map()
    return user_id, b_time, string_info, mem_info


def decode_request_end_naming(data: bytes) -> int:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_RequestEndNaming, cmd
    user_id = s.read_int32()
    return user_id


def decode_request_naming_info(data: bytes) -> tuple[int, int]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_REQUEST_NAMINGINFO, cmd
    user_id = s.read_int32()
    naming_times = s.read_int64()
    return user_id, naming_times


def decode_keep_alive(data: bytes) -> tuple[int, int, int]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_KeepAliveData, cmd
    user_id = s.read_int32()
    web_id = s.read_int64()
    status = s.read_int16()
    return user_id, web_id, status


def decode_leave_meeting(data: bytes) -> int:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_LeaveMeeting, cmd
    return s.read_int32()


def decode_notify_user_status_info(data: bytes) -> tuple[int, int, int, int]:
    """NotifyUserStatusInfoPDU(-32219) C→S：source_uid, uid, status, mask"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_Notify_UserStatusInfo, cmd
    source_uid = s.read_int32()
    uid = s.read_int32()
    status = s.read_int32()
    mask = s.read_int32()
    return source_uid, uid, status, mask


def decode_notify_user_status_mass(data: bytes) -> tuple[int, int, int, list[int]]:
    """NotifyUserStatusInfoMassPDU(-32180) C→S：source_uid, status, mask, [uids]"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_Notify_UserStatusInfoMass, cmd
    source_uid = s.read_int32()
    status = s.read_int32()
    mask = s.read_int32()
    n = s.read_int32()
    uids = [s.read_int32() for _ in range(n)]
    return source_uid, status, mask, uids


def decode_allow_speak(data: bytes) -> tuple[int, int]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_AllowSpeak, cmd
    return s.read_int32(), s.read_int32()


def decode_deny_speak(data: bytes) -> tuple[int, int]:
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_DenySpeak, cmd
    return s.read_int32(), s.read_int32()

# ---------------------------------------------------------------------------
# 聊天（ChatPDU = CMD_Chat_New -32198，小端；对齐 mtmgr/PDU/ChatPDU.java）
#   字段：cmd(short) + ReqSourceUserID(int) + ReqTargetUserID(int)
#         + bMessageType(byte) + PropMap(byte计数 + (len2 GBK键,len2 GBK值)...)
#         + ChatList(byte计数 + 每项 [PropMap + len2 GBK内容])
# ---------------------------------------------------------------------------


def _gbk_str(pdu: bytes, off: int):
    """读 WriteString（GBK）：返回 (字符串, 新偏移)。"""
    (n,) = struct.unpack_from("<h", pdu, off)
    off += 2
    if n < 0 or off + n > len(pdu):
        raise ValueError("chat string out of range")
    return pdu[off:off + n].decode("gbk", "replace"), off + n


def _gbk_map(pdu: bytes, off: int):
    """读 WriteMap：byte 计数 + (短串键, 短串值)。"""
    (count,) = struct.unpack_from("<B", pdu, off)
    off += 1
    out = {}
    for _ in range(count):
        k, off = _gbk_str(pdu, off)
        v, off = _gbk_str(pdu, off)
        out[k] = v
    return out, off


def decode_chat_pdu(pdu: bytes) -> dict:
    """解析 ChatPDU → {cmd, source, target, msg_type, props, chats:[(props,content)]}。

    msg_type: 1=公聊 2=私聊 3=问师 4=答师 98=撤回 99=删除 0=系统通知。
    """
    if len(pdu) < 11:
        raise ValueError("chat pdu too short")
    cmd = struct.unpack_from("<h", pdu, 0)[0]
    (source, target) = struct.unpack_from("<ii", pdu, 2)
    msg_type = pdu[10]
    off = 11
    props, off = _gbk_map(pdu, off)
    (chat_count,) = struct.unpack_from("<B", pdu, off)
    off += 1
    chats = []
    for _ in range(chat_count):
        cprops, off = _gbk_map(pdu, off)
        content, off = _gbk_str(pdu, off)
        chats.append((cprops, content))
    return {"cmd": cmd, "source": source, "target": target,
            "msg_type": msg_type, "props": props, "chats": chats}


def build_chat_pdu(source: int, target: int, msg_type: int, props: dict,
                   contents: list[str], encode: str = "gbk") -> bytes:
    """构造 ChatPDU（测试/下发用）：字段对齐 ChatPDU.encode()。"""
    def w_str(v: str) -> bytes:
        raw = v if isinstance(v, bytes) else v.encode(encode)
        return struct.pack("<h", len(raw)) + raw

    def w_map(m: dict) -> bytes:
        out = struct.pack("<B", len(m))
        for k, v in sorted(m.items()):
            out += w_str(str(k)) + w_str(str(v))
        return out

    body = struct.pack("<iib", source, target, msg_type)
    body += w_map(props)
    body += struct.pack("<B", len(contents))
    for c in contents:
        body += struct.pack("<B", 0) + w_str(c)  # 每条 ChatInfo 带空 PropMap
    return struct.pack("<h", CMD.CMD_Chat_New) + body



# ===================== 会议特权 / 角色变更 / 人数（2026-08-16）=====================


def encode_notify_meeting_privilege_info(req_source_uid: int, meeting_info_mask: int,
                                         meeting_mode: int, host_user_id: int,
                                         sync_user_id: int = 0, big_video_user_id: int = 0,
                                         wrf_playing_user_id: int = 0) -> bytes:
    """NotifyMeetingPrivilegeInfoPDU(-32227)：会议级状态。

    对齐原版 encode：ReqSourceUserID + MeetingInfoMask + MeetingMode + HostUserID
    + SyncUserID + BigVideoUserID + WRFPlayingUserID（7 个 int）。
    mask 位：1=MeetingMode 2=HostUserID 4=SyncUserID 8=BigVideoUserID 16=WRFPlayingUserID。
    """
    s = Stream()
    s.write_int16(CMD.CMD_Notify_MeetingPrivilegeInfo)
    s.write_int32(req_source_uid)
    s.write_int32(meeting_info_mask)
    s.write_int32(meeting_mode)
    s.write_int32(host_user_id)
    s.write_int32(sync_user_id)
    s.write_int32(big_video_user_id)
    s.write_int32(wrf_playing_user_id)
    return s.getvalue()


def decode_user_role_change(data: bytes) -> tuple[int, int]:
    """UserRoleChangePDU(-32220)：UserID(int) + UserRole(short)。"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_UserRoleChange, cmd
    uid = s.read_int32()
    role = s.read_int16()
    return uid, role


def encode_user_role_change(uid: int, role: int, server_cmd: bool = True) -> bytes:
    """UserRoleChangePDU(-32220)：服务端下发角色变更（cmd 与客户端同号）。"""
    s = Stream()
    s.write_int16(CMD.CMD_UserRoleChange)
    s.write_int32(uid)
    s.write_int16(role & 0xFFFF)
    return s.getvalue()


def encode_user_counts_notify(count: int) -> bytes:
    """UserCountsNotifyPDU(-32728)：房间在线人数（m_usercount）。"""
    s = Stream()
    s.write_int16(CMD.CMD_USERCOUNTS_NOTIFY_PDU)
    s.write_int32(count)
    return s.getvalue()


def rebuild_chat_pdu(pdu: bytes, props_override: dict | None = None) -> bytes:
    """重建 ChatPDU：保持所有字段与逐条 ChatInfo(含各自 PropMap) 不变，仅替换触发
    props_override 中的键（如 nme）。用于服务端对教师发言昵称做权威修正。"""
    d = decode_chat_pdu(pdu)
    props = dict(d["props"])
    if props_override:
        props.update(props_override)

    def w_str(v: str) -> bytes:
        raw = v if isinstance(v, bytes) else v.encode("gbk", "replace")
        return struct.pack("<h", len(raw)) + raw

    def w_map(m: dict) -> bytes:
        out = struct.pack("<B", len(m))
        for k, v in sorted(m.items()):
            out += w_str(str(k)) + w_str(str(v))
        return out

    body = struct.pack("<iib", d["source"], d["target"], d["msg_type"])
    body += w_map(props)
    body += struct.pack("<B", len(d["chats"]))
    for cprops, content in d["chats"]:
        body += w_map(cprops) + w_str(content)
    return struct.pack("<h", CMD.CMD_Chat_New) + body


def decode_ask_question(data: bytes) -> dict:
    """AskQuestionPDU(-32199)：m_ReqUserID(int) + m_bType(byte) + m_dwQuesTotal(int)
    + ncount(byte) + n×(AskQuestionInfo)。条目字段：m_dwQuesID(int)+m_QuesWebID(int)+
    m_content(短串)+m_szNickName(短串)+m_uStartTime(int)+m_uEndTime(int)+m_bState(byte)。
    bType：1提交 2返回 3追答 4返回追答 5删除 6返回删除 7请求全部 8返回全部
    10状态 11返回状态。"""
    s = Stream(data)
    cmd = s.read_int16()
    assert cmd == CMD.CMD_ASK_QUESTION, cmd
    req_uid = s.read_int32()
    b_type = s.read_byte()
    total = s.read_int32()
    count = s.read_byte()
    items = []
    for _ in range(count & 0xFF):
        try:
            qid = s.read_int32()
            webid = s.read_int64()
            content = s.read_str()
            nick = s.read_str()
            start = s.read_int32()
            end = s.read_int32()
            state = s.read_byte()
            items.append({"qid": qid, "webid": webid, "content": content,
                          "nick": nick, "start": start, "end": end, "state": state})
        except Exception:
            break
    return {"req_uid": req_uid, "b_type": b_type, "total": total, "items": items}
