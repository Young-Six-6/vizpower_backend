"""按登录账号过滤直播会议室；会议定义仍集中保存于 rooms 配置。"""
from __future__ import annotations

from . import auth as auth_mod


DEFAULTS = {
    "enabled": True,
    "default_policy": "all",       # all | none
    "teacher_all_meetings": True,
    "users": {},                    # {uid: [meeting_id, ...]}；显式项优先于默认策略
}


def _cfg(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("meeting_access", {}) or {})}


def _meeting_ids(value) -> set[str]:
    if value == "*":
        return {"*"}
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(v).strip() for v in value if str(v).strip()}


def visible_meeting_ids(cfg: dict, user: str, available_ids) -> set[str]:
    """返回账号可在 Web 登录课程列表中看到的会议 ID。"""
    available = {str(v) for v in available_ids}
    ac = _cfg(cfg)
    if not bool(ac.get("enabled", True)):
        return available
    uid = str(user or "").strip()
    users = ac.get("users", {}) or {}
    if uid in users:
        assigned = _meeting_ids(users.get(uid))
        return available if "*" in assigned else available & assigned
    if bool(ac.get("teacher_all_meetings", True)) and auth_mod.user_role(cfg, uid) == "teacher":
        return available
    return available if str(ac.get("default_policy", "all")).lower() == "all" else set()
