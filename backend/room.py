"""会议室状态：成员、角色、状态位（举手/麦/禁言）、点名会话、结果统计。"""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field


# 状态位（来自原版 UserStatusMgr / HandsUpMgr）
STATUS_AUDIO_OPEN = 1          # 麦克风开
STATUS_VIDEO_OPEN = 2          # 摄像头开
STATUS_HAS_VIDEO_DEV = 4       # 有视频设备
STATUS_HAS_AUDIO_DEV = 64      # 有音频设备
STATUS_HAND_UP = 32            # 举手
STATUS_TEACHER_VIDEO = 0x400000  # 教师画面

# ---- 会议角色位（对齐原版 PrivilegeMgr.ROLE_* 位掩码）----
ROLE_BASE       = 1     # bit0 教师基础身份
ROLE_ATTENDEE   = 2     # bit1 参会者(学生)
ROLE_PRESENTER  = 4     # bit2 主讲（isPresenter() = role & 4）
ROLE_HOST       = 8     # bit3 助教（app 中 isHost() 对应 ChatMgr srn="助教"）
ROLE_USER_HELPER = 512  # 原版桌面共享辅助连接，不作为课堂成员显示


@dataclass
class Member:
    user_id: int
    web_user_id: int
    nick: str
    role: int  # 位判断：bit1(2)=参会者(学生), 1=老师
    connected: bool = True
    confirmed: bool = False
    reply_time: int = 0
    status: int = 0
    muted: bool = False       # 禁言（发言被禁止）
    hand_up: bool = False     # 举手中
    hidden: bool = False      # 桌面共享等辅助连接不显示在成员名单

    def is_attendee(self) -> bool:
        return (self.role & 2) == 2

    def is_teacher(self) -> bool:
        return (self.role & 2) != 2

    def describe_status(self) -> str:
        bits = []
        if self.status & STATUS_HAND_UP:
            bits.append("举手")
        if self.status & STATUS_AUDIO_OPEN:
            bits.append("麦开")
        if self.status & STATUS_HAS_AUDIO_DEV:
            bits.append("有麦")
        if self.status & STATUS_VIDEO_OPEN:
            bits.append("摄像头开")
        if self.status & STATUS_HAS_VIDEO_DEV:
            bits.append("有摄像头")
        if self.muted:
            bits.append("禁言")
        return ",".join(bits) or "无"


@dataclass
class NamingSession:
    teacher_user_id: int
    naming_times: int
    start_tm: int = 0
    confirmed: dict[int, bool] = field(default_factory=dict)
    active: bool = True

    def as_byte_map(self, ordered_members: list[Member]) -> dict[int, int]:
        out: dict[int, int] = {}
        for m in ordered_members:
            out[m.user_id] = 1 if m.confirmed else 0
        return out


class Room:
    def __init__(self, meeting_id: int) -> None:
        self.meeting_id = meeting_id
        self.members: dict[int, Member] = {}
        self._uid = itertools.count(1001)
        self.host_user_id: int = 0  # 主讲(第一个老师) user_id；0=暂无主讲
        self.naming: NamingSession | None = None
        self.naming_seq = itertools.count(1)
        self.created = time.time()

    def enroll(self, nick: str, web_user_id: int, role: int) -> Member:
        user_id = next(self._uid)
        m = Member(user_id=user_id, web_user_id=web_user_id or (web_user_id or user_id),
                   nick=nick or f"用户{user_id}", role=role or 2)
        self.members[user_id] = m
        return m

    def get(self, user_id: int) -> Member | None:
        return self.members.get(user_id)

    def remove(self, user_id: int) -> Member | None:
        return self.members.pop(user_id, None)

    def ordered_members(self) -> list[Member]:
        # 老师在前，其余按入会顺序
        return sorted((m for m in self.members.values() if not m.hidden),
                      key=lambda m: (not m.is_teacher(), m.user_id))

    def connected_members(self) -> list[Member]:
        return [m for m in self.members.values() if m.connected and not m.hidden]

    def roster_tuples(self) -> list[tuple[int, int, str, int]]:
        return [(m.user_id, m.role, m.nick, m.web_user_id) for m in self.connected_members()]

    def apply_status(self, user_id: int, status: int, mask: int) -> Member | None:
        """按原版语义：mask 指定的位被覆盖为 status 对应位。返回变动的成员。"""
        m = self.members.get(user_id)
        if not m:
            return None
        new_status = (m.status & ~mask) | (status & mask)
        if new_status != m.status:
            m.status = new_status & 0xFFFFFFFF
        m.hand_up = bool(m.status & STATUS_HAND_UP)
        return m

    def status_entries(self) -> list[tuple[int, int, int]]:
        out = []
        for m in self.connected_members():
            out.append((m.user_id, m.status, 0xFFFFFFFF))  # 全量同步
        return out

    def set_muted(self, user_id: int, muted: bool) -> Member | None:
        m = self.members.get(user_id)
        if m:
            m.muted = bool(muted)
        return m

    # ---------- 点名 ----------

    def start_naming(self, teacher_user_id: int, duration_s: int = 20) -> NamingSession:
        seq = next(self.naming_seq)
        ns = NamingSession(teacher_user_id=teacher_user_id, naming_times=seq,
                           start_tm=int(time.time()))
        self.naming = ns
        for m in self.connected_members():
            m.confirmed = False
            m.reply_time = 0
        return ns

    def end_naming(self, user_id: int) -> None:
        if self.naming and self.naming.teacher_user_id == user_id:
            self.naming.active = False

    # ---- 主讲/助教角色管理（2026-08-16）----

    @staticmethod
    def is_teacher_role(role: int) -> bool:
        """角色不含 ROLE_ATTENDEE(2) → 教师类。"""
        return (role & ROLE_ATTENDEE) != ROLE_ATTENDEE

    def teacher_members(self) -> list[Member]:
        return [m for m in self.connected_members() if self.is_teacher_role(m.role)]

    def assign_host(self, uid: int) -> None:
        """设置主讲 user_id 并分配角色位。"""
        self.host_user_id = uid
        m = self.members.get(uid)
        if m:
            m.role = ROLE_BASE | ROLE_PRESENTER  # 主讲

    def promote_next_host(self) -> int:
        """当主讲离线时，提升第一位在线教师为主讲。返回新的 host uid（0=无可提升）。"""
        for m in self.connected_members():
            if self.is_teacher_role(m.role) and m.user_id != self.host_user_id:
                self.assign_host(m.user_id)
                return m.user_id
        self.host_user_id = 0
        return 0
    def summary(self, ns: NamingSession) -> tuple[int, int, int]:
        total = sum(1 for m in self.members.values() if m.is_attendee())
        confirmed = sum(1 for m in self.members.values() if m.is_attendee() and m.confirmed)
        timeout = total - confirmed
        return total, confirmed, timeout


