"""按登录账号过滤回放课程，不复制或改动课程目录中的 WRF 文件。"""
from __future__ import annotations

from . import auth as auth_mod


DEFAULTS = {
    "enabled": True,
    "default_policy": "all",       # all | none
    "teacher_all_courses": True,
    "users": {},                    # {uid: [CourseID, ...]}；显式项优先于默认策略
}


def _cfg(cfg: dict) -> dict:
    raw = cfg.get("course_access", {}) or {}
    return {**DEFAULTS, **raw}


def _course_ids(value) -> set[str]:
    if value == "*":
        return {"*"}
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(v).strip() for v in value if str(v).strip()}


def visible_course_ids(cfg: dict, user: str, available_ids) -> set[str]:
    """返回账号可见的 CourseID 字符串集合。"""
    available = {str(v) for v in available_ids}
    ac = _cfg(cfg)
    if not bool(ac.get("enabled", True)):
        return available
    uid = str(user or "").strip()
    users = ac.get("users", {}) or {}
    if uid in users:
        assigned = _course_ids(users.get(uid))
        return available if "*" in assigned else available & assigned
    if bool(ac.get("teacher_all_courses", True)) and auth_mod.user_role(cfg, uid) == "teacher":
        return available
    return available if str(ac.get("default_policy", "all")).lower() == "all" else set()


def filter_courses(cfg: dict, user: str, courses: list[dict]) -> list[dict]:
    allowed = visible_course_ids(cfg, user, (c.get("course_id") for c in courses))
    return [c for c in courses if str(c.get("course_id")) in allowed]

