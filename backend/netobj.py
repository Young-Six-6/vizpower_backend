"""原版白板/文档 NetObj 的最小服务端状态机。

Channel 1 并不是点对点透明广播：1004/1015/1016/1007 等是客户端向
NetObj 服务发出的请求，而 1113/1121/1122 等才是服务端事件。把请求原样
发给另一个 App，会被它按响应格式解码并导致异常甚至闪退。
"""
from __future__ import annotations

import struct
import os
import uuid
from dataclasses import dataclass


F_GET_OBJECTS = 1004
F_CREATE = 1007
F_DROP = 1008
F_CALL = 1013
F_GET_ONE = 1015
F_GET_TYPE_LIST = 1016
F_GET_OBJ_LIST = 1018

EV_NEW = 1113
EV_DROPPED = 1114
EV_TYPE_OK = 1119
EV_CREATE_OK = 1121
EV_TYPE_NONE = 1122
EV_ONE_NONE = 1123

ZERO_GUID = b"\0" * 16
DOCCONVERT_WEBID = 0x4000000000000000
_BK_IMAGE_FILES: dict[str, str] = {}


def vp_string(value: str) -> bytes:
    raw = value.encode("gbk", errors="replace")
    return struct.pack("<i", len(raw)) + raw


def read_vp_string(data: bytes, pos: int) -> tuple[str, int]:
    if pos + 4 > len(data):
        raise ValueError("missing VPString length")
    length = struct.unpack_from("<i", data, pos)[0]
    pos += 4
    if length < 0 or pos + length > len(data):
        raise ValueError("invalid VPString length")
    return data[pos:pos + length].decode("gbk", errors="replace"), pos + length


def call_identity(data: bytes) -> tuple[str, bytes]:
    """解析 F_CALL 的对象 GUID 与函数名，用于状态调用限频。"""
    # short + bool + source(int) + reserved(int) + guid(16) + function(VPString)
    if len(data) < 31:
        return "", b""
    guid = data[11:27]
    try:
        name, _ = read_vp_string(data, 27)
    except ValueError:
        name = ""
    return name, guid


def register_bk_image(guid: bytes, file_path: str) -> None:
    if len(guid) != 16:
        raise ValueError("background image GUID must be 16 bytes")
    _BK_IMAGE_FILES[guid.hex().upper()] = os.path.abspath(file_path)


def bk_image_file(guid_text: str) -> str | None:
    value = _BK_IMAGE_FILES.get((guid_text or "").replace("-", "").upper())
    return value if value and os.path.isfile(value) else None


def unregister_bk_image(guid: bytes) -> None:
    _BK_IMAGE_FILES.pop(guid.hex().upper(), None)


def guid_bytes(value: str) -> bytes:
    try:
        raw = bytes.fromhex((value or "").replace("-", ""))
        if len(raw) == 16:
            return raw
    except ValueError:
        pass
    return uuid.uuid4().bytes


def remote_image_document(doc_guid: bytes, page_guid: bytes, creator_web_id: int,
                          doc_name: str, creator_name: str) -> bytes:
    """序列化原版 CRemoteDocument v7 的单页 JPEG 文档。"""
    if len(doc_guid) != 16 or len(page_guid) != 16:
        raise ValueError("invalid document/page GUID")
    body = bytearray()
    # NetObject v2
    body += b"\x02" + doc_guid + struct.pack("<qi", creator_web_id, 11)
    # RemoteDocument v7: 非白板、非 VPPT、当前第 1 页、100% 显示。
    body += b"\x07\x00" + vp_string(doc_name) + vp_string(creator_name)
    body += b"\x00\x00" + struct.pack("<ih", 1, 100)
    # WSymbol v1，手指标记隐藏在 (-1,-1)。
    body += b"\x01" + struct.pack("<iiii", 0, 0, -1, -1)
    # 一页：WPageObj v3 + WBKImgObj v1 + 无网格 + pageNo 0 + 空笔迹。
    body += struct.pack("<i", 1)
    body += b"\x03\x01" + page_guid + b"\x00\x00" + struct.pack("<h", 0)
    body += struct.pack("<i", 0)
    # FailedImgMap、AttendeeNavigate、DocInfoMap 均为空。
    body += struct.pack("<iBi", 0, 0, 0)
    return bytes(body)


@dataclass
class StoredObject:
    class_name: str
    guid: bytes
    encoded: bytes
    owner_uid: int
    parent_guid: bytes = ZERO_GUID
    owner_guid: bytes = ZERO_GUID
    data_size: int = 0

    def info(self) -> bytes:
        size = self.data_size or len(self.encoded)
        return self.guid + struct.pack("<i", size) + self.parent_guid + self.owner_guid

    def event(self) -> bytes:
        return struct.pack("<h", EV_NEW) + vp_string(self.class_name) + self.info()


class Store:
    def __init__(self) -> None:
        self.objects: dict[bytes, StoredObject] = {}

    def by_type(self, class_name: str) -> list[StoredObject]:
        return [obj for obj in self.objects.values()
                if obj.class_name.lower() == class_name.lower()]

    def drop_owner(self, owner_uid: int) -> list[bytes]:
        """删除已离线创建者的对象，返回被删除 GUID。"""
        removed = [guid for guid, obj in self.objects.items()
                   if obj.owner_uid == owner_uid]
        for guid in removed:
            obj = self.objects.pop(guid, None)
            if obj is not None and obj.class_name == "CBKImgNetObj":
                unregister_bk_image(guid)
        return removed

    def create(self, data: bytes, owner_uid: int) -> tuple[StoredObject, bytes, bytes]:
        # short F_CREATE + source(int) + reserved(int) + class(VPString) + object
        class_name, pos = read_vp_string(data, 10)
        encoded = data[pos:]
        if len(encoded) < 17:
            raise ValueError("NetObj object body too short")
        guid = encoded[1:17]  # NetObject: version(byte) + WGuid(16) + ...
        obj = StoredObject(class_name, guid, encoded, owner_uid)
        self.objects[guid] = obj
        ack = struct.pack("<h", EV_CREATE_OK) + vp_string(class_name) + guid
        event = obj.event()
        return obj, ack, event

    def add_server_object(self, class_name: str, encoded: bytes,
                          owner_uid: int) -> tuple[StoredObject, bytes]:
        if len(encoded) < 17:
            raise ValueError("NetObj object body too short")
        guid = encoded[1:17]
        obj = StoredObject(class_name, guid, encoded, owner_uid)
        self.objects[guid] = obj
        event = obj.event()
        return obj, event

    def add_image_metadata(self, guid: bytes, owner_uid: int, data_size: int,
                           doc_guid: bytes) -> tuple[StoredObject, bytes]:
        """发布 CBKImgNetObj 元数据；图像正文由 HTTP helper 提供。"""
        # encoded 只作服务端占位。客户端对 CBKImgNetObj 的 new-event 回调
        # 返回 false，不会把它当普通 NetObject 拉取。
        encoded = b"\x02" + guid + struct.pack("<qi", 0, 0)
        obj = StoredObject("CBKImgNetObj", guid, encoded, owner_uid,
                           parent_guid=guid, owner_guid=doc_guid,
                           data_size=max(0, int(data_size)))
        self.objects[guid] = obj
        return obj, obj.event()

    def get_one(self, data: bytes) -> bytes:
        if len(data) < 18:
            raise ValueError("F_GET_ONE too short")
        guid = data[2:18]
        obj = self.objects.get(guid)
        if obj is None:
            return struct.pack("<h", EV_ONE_NONE) + guid
        return struct.pack("<h", F_GET_ONE) + vp_string(obj.class_name) + obj.encoded

    def get_type(self, data: bytes) -> list[bytes]:
        # request: short + page(int) + class(VPString) + only_base(bool)
        class_name, _ = read_vp_string(data, 6)
        found = self.by_type(class_name)
        if not found:
            return [struct.pack("<h", EV_TYPE_NONE) + vp_string(class_name)]
        events = []
        for obj in found:
            events.append(obj.event())
        events.append(struct.pack("<h", EV_TYPE_OK) + vp_string(class_name))
        return events

    def get_type_list(self, data: bytes) -> bytes:
        class_name, _ = read_vp_string(data, 2)
        found = self.by_type(class_name)
        body = struct.pack("<h", F_GET_TYPE_LIST) + struct.pack("<i", 0)
        body += vp_string(class_name) + struct.pack("<i", len(found))
        return body + b"".join(obj.info() for obj in found)

    def drop(self, data: bytes) -> tuple[bytes, bytes]:
        if len(data) < 26:
            raise ValueError("F_DROP too short")
        guid = data[10:26]
        self.objects.pop(guid, None)
        children = [child_guid for child_guid, obj in self.objects.items()
                    if obj.owner_guid == guid]
        for child_guid in children:
            self.objects.pop(child_guid, None)
            unregister_bk_image(child_guid)
        return guid, struct.pack("<h", EV_DROPPED) + data[2:]
