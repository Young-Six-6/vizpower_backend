"""会议室管理：支持多会议室（可配置数量/会议ID/溢出策略），会话按 room 归属。"""
from __future__ import annotations

import itertools
import logging
import time
from dataclasses import dataclass, field

from .room import Room

log = logging.getLogger("vizpower.rooms")

ROOMS_DEFAULTS: dict = {
    "count": 4,            # 会议室数量（预置房间数）
    "meeting_ids": [],     # 预置会议ID列表（空则用 base_meeting_id+i 自动生成）
    "base_meeting_id": 55, # 自动生成 ID 的起点
    "auto_create": True,   # 收到未预置的会议ID时是否允许新建房间（未满 count 时）
    "overflow": "reuse_first",  # 满员策略：reuse_first=复用第一个房间 / error=拒绝入会
    "meetings": [],        # 每间会议室的课程展示元数据（课程列表与此同源）：
                           #   [{"meeting_id": 55, "subject": "...", "chairman": "...",
                           #     "duration_s": 2400, "before_s": 600, "listen_type": 2,
                           #     "nick": "..."}, ...]  缺省回退 weblogin 段默认值
}


class RoomManager:
    """按 meeting_id 路由的多房间表。"""

    def __init__(self, cfg: dict) -> None:
        self.cfg = dict(cfg or {})
        self.count: int = 0
        self.meeting_ids: list[int] = []
        self.base_meeting_id: int = 55
        self.auto_create: bool = True
        self.overflow: str = "reuse_first"
        self.rooms: list[Room] = []
        self._mid_seq: itertools.count | None = None
        self.apply_cfg(self.cfg)

    # ---------- 配置 ----------

    def apply_cfg(self, cfg: dict | None) -> None:
        cfg = cfg or {}
        rc = cfg.get("rooms", {}) or {}
        count = max(1, int(rc.get("count", ROOMS_DEFAULTS["count"]) or 1))
        base = int(rc.get("base_meeting_id", ROOMS_DEFAULTS["base_meeting_id"]) or 55)
        ids = [int(x) for x in (rc.get("meeting_ids") or []) if str(x).strip()]
        self.auto_create = bool(rc.get("auto_create", True))
        self.overflow = str(rc.get("overflow", "reuse_first"))
        self.cfg = cfg
        self.base_meeting_id = base
        if not ids:
            ids = [base + i for i in range(count)]
        self.meeting_ids = ids[:count]
        # 生长：未满 count 时补房间
        existing = {r.meeting_id for r in self.rooms}
        hi = max([r.meeting_id for r in self.rooms] + [base], default=base)
        for mid in self.meeting_ids:
            if mid not in existing and len(self.rooms) < count:
                self.rooms.append(Room(mid))
                existing.add(mid)
        nid = itertools.count(hi + 1)
        while len(self.rooms) < count:
            self.rooms.append(Room(next(nid)))
        # 收缩：只删“空房间”，有成员的一律保留（在线会话仍可广播）
        while len(self.rooms) > count and self.rooms and not self.rooms[-1].members:
            self.rooms.pop()
        self.count = count

    # ---------- 查询/路由 ----------

    def get(self, meeting_id: int) -> Room | None:
        for r in self.rooms:
            if r.meeting_id == meeting_id:
                return r
        return None

    def get_or_create(self, meeting_id: int) -> Room | None:
        r = self.get(meeting_id)
        if r:
            return r
        if self.auto_create and len(self.rooms) < self.count:
            r = Room(meeting_id)
            self.rooms.append(r)
            log.info("room auto-created meeting_id=%d (now %d rooms)",
                     meeting_id, len(self.rooms))
            return r
        if self.overflow == "error":
            log.warning("join meeting_id=%d refused (rooms full=%d, auto_create=%s)",
                        meeting_id, len(self.rooms), self.auto_create)
            return None
        r = self.rooms[0] if self.rooms else Room(meeting_id)
        if not self.rooms:
            self.rooms.append(r)
        log.warning("join meeting_id=%d overflow, reuse room meeting_id=%d",
                    meeting_id, r.meeting_id)
        return r

    def remove_empty(self) -> None:
        self.rooms = [r for r in self.rooms if r.members]

    def busiest(self) -> Room | None:
        if not self.rooms:
            return None
        return max(self.rooms, key=lambda r: len(r.connected_members()))

    def summary(self) -> list[dict]:
        out = []
        for i, r in enumerate(self.rooms):
            naming = None
            if r.naming is not None:
                total, confirmed, timeout = r.summary(r.naming)
                naming = {
                    "active": bool(r.naming.active),
                    "teacher_user_id": r.naming.teacher_user_id,
                    "naming_times": r.naming.naming_times,
                    "start_tm": r.naming.start_tm,
                    "total": total,
                    "confirmed": confirmed,
                    "timeout": timeout,
                    "members": [
                        {"user_id": m.user_id, "web_user_id": m.web_user_id,
                         "nick": m.nick, "confirmed": bool(m.confirmed),
                         "connected": bool(m.connected), "attendee": bool(m.is_attendee())}
                        for m in r.ordered_members() if m.is_attendee()
                    ],
                }
            out.append({
                "index": i,
                "meeting_id": r.meeting_id,
                "members": len(r.connected_members()),
                "connected": len(r.connected_members()),
                "nicknames": [m.nick for m in r.connected_members()],
                "created": r.created,
                "naming": naming,
            })
        return out
