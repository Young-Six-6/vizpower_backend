"""白板/文档 NetObj 与桌面共享共用传输层端到端自测。"""
from __future__ import annotations

import asyncio
import os
import struct
import sys
import uuid

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from backend import commands as CMD
from backend import netobj
from backend import pdus
from backend.handlers import build_handlers
from backend.server import _handle_conn
from tests.wcpclient import Client, build_join_meeting

PASS = 0


def check(cond, name):
    global PASS
    if not cond:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)
    PASS += 1
    print(f"  [PASS] {name}")


def cmd_of(packet: bytes) -> int:
    return struct.unpack_from("<h", packet, 0)[0]


def join_uid(client: Client) -> int:
    packet = client.last_of(CMD.CMD_Notify_JoinMeeting)
    return struct.unpack_from("<i", packet, 6)[0]


def bulk_uplink(uid: int, channel: int, data: bytes) -> bytes:
    total = (len(data) << 8) | (channel & 0xFF)
    return struct.pack("<hiII", CMD.CMD_SendBulkData, uid, total, 0) + data


async def main():
    sessions = {}
    handlers = None

    async def connected(reader, writer):
        await _handle_conn(reader, writer, "meeting", handlers, sessions, None)

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    handlers = build_handlers(sessions, "127.0.0.1", port, scenario=None)

    teacher = Client("127.0.0.1", port)
    student = Client("127.0.0.1", port)
    helper = Client("127.0.0.1", port)
    for client in (teacher, student, helper):
        await client.connect(0x31)
    await teacher.send_pdu(build_join_meeting(55, "老师", 7001, 1))
    await student.send_pdu(build_join_meeting(55, "学生", 7002, 2))
    await helper.send_pdu(build_join_meeting(55, "老师 桌面共享", 7003, 512))
    for client in (teacher, student, helper):
        await client.wait_cmd(CMD.CMD_Notify_JoinMeeting)
        await client.flush(2, 0.2)
    teacher_uid, student_uid, helper_uid = map(join_uid, (teacher, student, helper))
    check(helper_uid > 0 and helper_uid not in (teacher_uid, student_uid), "桌面共享辅助连接获得独立 UID")

    # channel 1 不是透明广播。初始化的 1004 请求只应由服务端回答，绝不能
    # 发给另一客户端按响应解码（原来的闪退根因）。
    req_type = (struct.pack("<hi", netobj.F_GET_OBJECTS, 0)
                + netobj.vp_string("CRemoteDocument") + b"\0")
    before_student = student.count_of(CMD.CMD_SendBulkData)
    await teacher.send_pdu(bulk_uplink(teacher_uid, 1, req_type))
    empty = await teacher.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: struct.unpack_from("<h", packet, 10)[0] == netobj.EV_TYPE_NONE,
        tries=6)
    check(struct.unpack_from("<h", empty, 10)[0] == netobj.EV_TYPE_NONE,
          "NetObj 1004 初始化请求由服务端返回空类型结果")
    await asyncio.sleep(0.1); await student.flush(1, 0.1)
    check(student.count_of(CMD.CMD_SendBulkData) == before_student,
          "NetObj 初始化请求不再广播给其他成员")

    # 创建白板：创建者得 1121 ACK，其他成员得 1113 事件，并可用 1015
    # 拉取服务器保存的完整对象。
    guid = bytes(range(1, 17))
    encoded_obj = b"\x02" + guid + struct.pack("<qi", 7001, 1) + b"whiteboard-body"
    create = (struct.pack("<hii", netobj.F_CREATE, teacher_uid, 0)
              + netobj.vp_string("CWhiteBoardDocument") + encoded_obj)
    await teacher.send_pdu(bulk_uplink(teacher_uid, 1, create))
    ack = await teacher.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: struct.unpack_from("<h", packet, 10)[0] == netobj.EV_CREATE_OK,
        tries=6)
    event = await student.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: struct.unpack_from("<h", packet, 10)[0] == netobj.EV_NEW,
        tries=6)
    check(ack[10:12] == struct.pack("<h", netobj.EV_CREATE_OK)
          and event[10:12] == struct.pack("<h", netobj.EV_NEW),
          "白板创建按 NetObj 服务端 ACK/事件分流")
    get_one = struct.pack("<h", netobj.F_GET_ONE) + guid + b"\0"
    await student.send_pdu(bulk_uplink(student_uid, 1, get_one))
    full = await student.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: struct.unpack_from("<h", packet, 10)[0] == netobj.F_GET_ONE,
        tries=6)
    check(full.endswith(encoded_obj), "其他成员可拉取完整白板对象")

    # 重复视图状态限频，避免 NetViewPage/SyncToNet 风暴拖慢整个 App。
    view_call = (struct.pack("<hBii", netobj.F_CALL, 0, teacher_uid, 0) + guid
                 + netobj.vp_string("NetViewPage") + netobj.vp_string("int")
                 + struct.pack("<i", 1))
    await student.flush(2, 0.1)
    before_view = student.count_of(CMD.CMD_SendBulkData)
    for _ in range(20):
        await teacher.send_pdu(bulk_uplink(teacher_uid, 1, view_call))
    await asyncio.sleep(0.08); await student.flush(3, 0.1)
    check(student.count_of(CMD.CMD_SendBulkData) - before_view == 1,
          "重复白板视图状态在 100ms 窗口内只下发一次")

    # SearchUser 必须有终态响应。旧 UID 不存在时明确通知离场，避免客户端
    # getUserDataByID() 在每次绘制/关闭时永久重试并形成日志与 UI 风暴。
    search_live = struct.pack("<hiiiH", CMD.CMD_SearchUser,
                              student_uid, teacher_uid, 1, 0)
    await student.send_pdu(search_live)
    live_reply = await student.wait_cmd(CMD.CMD_Notify_UserJoin, tries=6)
    check(struct.unpack_from("<i", live_reply, 6)[0] == teacher_uid,
          "SearchUser 命中返回单成员信息")
    stale_uid = 999999
    search_stale = struct.pack("<hiiiH", CMD.CMD_SearchUser,
                               student_uid, stale_uid, 1, 0)
    await student.send_pdu(search_stale)
    stale_reply = await student.wait_cmd(CMD.CMD_Notify_LeaveMeeting, tries=6)
    check(struct.unpack_from("<i", stale_reply, 2)[0] == stale_uid,
          "SearchUser 旧 UID 返回离场终态")

    # 单张图片转换：发布 CRemoteDocument，客户端可随后拉取完整对象；背景图
    # 由 /get_bkimg 使用相同 page GUID 提供。
    upload_dir = os.path.join(BASE, "work", "uploads", "55", "DocConvert")
    os.makedirs(upload_dir, exist_ok=True)
    upload_name = "codex-doc-transport-smoke.jpg"
    upload_path = os.path.join(upload_dir, upload_name)
    with open(upload_path, "wb") as f:
        f.write(b"\xff\xd8\xff\xd9")
    doc_guid_text = uuid.uuid4().hex.upper()
    req = pdus.Stream()
    req.write_int16(CMD.CMD_SERVERDOC_CONVERT_OPERATOR_PDU)
    req.write_int16(1); req.write_int32(teacher_uid); req.write_int64(7001)
    req.write_int32(4); req.write_str("老师")
    req.write_str("http://127.0.0.1:8080/uploads/55/DocConvert/" + upload_name)
    req.write_str(uuid.uuid4().hex.upper()); req.write_str(doc_guid_text)
    req.write_str("图片测试")
    await teacher.send_pdu(req.getvalue())
    converted = await teacher.wait_cmd(CMD.CMD_SERVERDOC_CONVERT_OPERATOR_RES_PDU, tries=6)
    check(struct.unpack_from("<i", converted, 2)[0] == 3,
          "图片转换返回完成状态")
    doc_event = await teacher.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: (struct.unpack_from("<h", packet, 10)[0] == netobj.EV_NEW
                        and b"CRemoteDocument" in packet),
        tries=6)
    event_guid_pos = 12 + 4 + len("CRemoteDocument")
    converted_guid = doc_event[event_guid_pos:event_guid_pos + 16]
    await teacher.send_pdu(bulk_uplink(
        teacher_uid, 1, struct.pack("<h", netobj.F_GET_ONE) + converted_guid + b"\0"))
    converted_obj = await teacher.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: struct.unpack_from("<h", packet, 10)[0] == netobj.F_GET_ONE,
        tries=6)
    check(b"\x07\x00" in converted_obj and len(converted_obj) > 100,
          "转换后的 CRemoteDocument 可完整拉取")
    image_event = await teacher.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: (struct.unpack_from("<h", packet, 10)[0] == netobj.EV_NEW
                        and b"CBKImgNetObj" in packet),
        tries=6)
    image_class_pos = 12
    image_class_len = struct.unpack_from("<i", image_event, image_class_pos)[0]
    image_guid_pos = image_class_pos + 4 + image_class_len
    image_guid = image_event[image_guid_pos:image_guid_pos + 16]
    image_size = struct.unpack_from("<i", image_event, image_guid_pos + 16)[0]
    image_owner = image_event[image_guid_pos + 36:image_guid_pos + 52]
    check(image_size == 4 and image_owner == converted_guid
          and netobj.bk_image_file(image_guid.hex()) == upload_path,
          "CBKImgNetObj 标记页面可从 HTTP helper 下载")
    os.remove(upload_path)

    # 窗口状态只同步给其他成员。发送者本地早已更新；若再自回显，原版
    # D-DOC/D-FBAR/W_PAGENUM 监听器会互相触发形成反馈环。
    await teacher.flush(2, 0.1); await student.flush(2, 0.1)
    teacher_sync_before = teacher.count_of(CMD.CMD_Notify_SyncObjectByCMD)
    sync_status = pdus.encode_meeting_control_info(
        4, from_user=teacher_uid, total=1, current_num=1,
        sync_list=[("D-DOC", 1, 0, "")])
    await teacher.send_pdu(sync_status)
    peer_sync = await student.wait_cmd_where(
        CMD.CMD_Notify_SyncObjectByCMD, lambda packet: packet[2] == 5, tries=6)
    await asyncio.sleep(0.05); await teacher.flush(1, 0.05)
    check(peer_sync[2] == 5 and teacher.count_of(CMD.CMD_Notify_SyncObjectByCMD) == teacher_sync_before,
          "白板窗口状态只发其他成员，不向发送者自回显")
    await teacher.flush(1, 0.05)
    teacher_sync_before = teacher.count_of(CMD.CMD_Notify_SyncObjectByCMD)
    peer_repeat = pdus.encode_meeting_control_info(
        4, from_user=student_uid, total=1, current_num=1,
        sync_list=[("D-DOC", 1, 0, "")])
    await student.send_pdu(peer_repeat)
    await asyncio.sleep(0.08); await teacher.flush(2, 0.08)
    check(teacher.count_of(CMD.CMD_Notify_SyncObjectByCMD) == teacher_sync_before,
          "其他成员重复上报相同白板状态不会反向弹回")

    # ForwardMessage：广播时剥掉服务器外层，只交付内层 PDU。
    inner = struct.pack("<hI", CMD.CMD_SendUserMessage, 0x12345678)
    outer = struct.pack("<hBii", CMD.CMD_ForwardMessage, 1, teacher_uid, 0) + inner
    await teacher.send_pdu(outer)
    forwarded = await student.wait_cmd_where(
        CMD.CMD_SendUserMessage, lambda packet: packet == inner, tries=6)
    check(forwarded == inner, "ForwardMessage 广播正确交付内层 PDU")

    # DS 请求：服务端允许辅助连接启动共享。
    request_control = struct.pack("<BBHi", 54, 0, 2, 0)
    request = struct.pack("<hi", CMD.CMD_DS, helper_uid) + struct.pack("<h", CMD.CMD_DS) + request_control
    await helper.send_pdu(request)
    allowed = await helper.wait_cmd(CMD.CMD_Notify_DS, tries=6)
    check(allowed[2] == 58 and allowed[3] == 1 and struct.unpack_from("<i", allowed, 6)[0] == helper_uid,
          "桌面共享请求收到原版 StartDesktopShare 允许通知")

    # channel 2 start：服务器把占位 sharedUserId=0 改成辅助连接真实 UID，并回传辅助连接自身。
    start = struct.pack("<hiHB", 4, 0, 2, 0)
    await helper.send_pdu(bulk_uplink(helper_uid, 2, start))
    ds_student = await student.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: (struct.unpack_from("<I", packet, 2)[0] & 0xFF) == 2,
        tries=6,
    )
    ds_helper = await helper.wait_cmd_where(
        CMD.CMD_SendBulkData,
        lambda packet: (struct.unpack_from("<I", packet, 2)[0] & 0xFF) == 2,
        tries=6,
    )
    check(struct.unpack_from("<h", ds_student, 10)[0] == 4
          and struct.unpack_from("<i", ds_student, 12)[0] == helper_uid,
          "桌面共享开始包写入真实共享 UID 并转给学生")
    check(ds_helper == ds_student, "桌面共享辅助连接收到自身开始包并可启动采集")

    for client in (teacher, student, helper):
        client.close()
    server.close(); await server.wait_closed()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
