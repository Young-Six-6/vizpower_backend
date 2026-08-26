"""回放数据源：按配置生成 N 条模拟课程回放，每条产出真实 .wrf 文件（App 可播放）。

- 数量/文件位置/前缀可配置（replay.count / replay.dir / replay.prefix）
- 每条回放调用 backend/wrf_gen.build_wrf 生成可被原版 WrfPlayer 解析的二进制
- 生成 replays.json 索引（webui/工具用），并附 file_url 下载地址与 keygen_url（KeyGen 编码后的播放 URL）
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import zlib

from . import wrf_gen

log = logging.getLogger("vizpower.replay")

_PROGRESS_LOCK = threading.Lock()
_GENERATE_LOCK = threading.Lock()
_PROGRESS = {
    "running": False, "done": True, "current": 0, "total": 0,
    "percent": 100, "message": "空闲", "error": "",
}

REPLAY_DEFAULTS: dict = {
    "enabled": True,
    "count": 6,
    "dir": "wrf_courses",
    "prefix": "replay",
    "duration_s": 120,      # 演示模式时长（秒）
    "width": 640,
    "height": 360,
    "video_dir": "",        # 置为含 mp4 的目录 → 用 ffmpeg 转真实视频 WRF
    "ffmpeg": "ffmpeg",     # ffmpeg 可执行文件路径（PATH 或绝对路径）
    "user_id": 8088,        # 旧配置兼容：实时会议 userId
    "video_user_id": 490103574,  # WRF 视频帧 userId（原版可播放样品的媒体源 ID）
    "duration_cap_s": 0,    # 单个视频最长截取秒数（0=不截）
    "force_flip": False,    # 普通视频手动翻转；桌面共享会自动写入客户端需要的 FLIP 标志
    # 以下 video_* 均对应 build_wrf_from_mp4；默认复刻已验证可播放的原版 WRF 样品。
    "video_replace_existing": False,  # True 才允许视频重新生成覆盖已有可播放 .wrf
    "video_width": 360,
    "video_height": 480,
    "video_scale": True,
    "video_fps": 25,
    "video_crf": 23,
    # cpu 为兼容性默认值；可选 nvenc / qsv / amf，失败时生成器自动回退 cpu。
    "video_encoder": "cpu",
    # 单个视频交给 FFmpeg/libx264 的编码线程数；0=FFmpeg 自动使用全部可用核心。
    "video_threads": 0,
    "video_gop_frames": 0,          # 0 = primary interval * fps
    "video_primary_interval_s": 20,
    # 首个 IDR 留给 Android AV 引擎完成 StartVideoRenderExt；过早的首帧会被
    # 启动队列吞掉而永久停在“视频加载中”。
    "video_offset_ms": 1000,
    "video_version": 1503,
    "video_attrib": 0x4947,
    "video_audio_sample_rate": 48000,
    "video_audio_channels": 2,
    "video_audio_bit_rate": 32000,
    "video_include_audio": True,  # MP4 音轨转为 WRF event 240 裸 Opus 包
    "video_codec": 4804688,
    # 2 → 客户端 WRFMODE_ONEVIDEO。3 会进入双视频筛选模式，必须另行下发
    # VM_SYNC / Sync2Video；单路 MP4 回放不能使用 3。
    "video_window_count": 2,
    "video_bit_rate": 500,
    "video_keyframe_event": 227,
    "video_user_role": 4,
    # False=普通摄像头视频；True=桌面共享渲染路径（更适合课件/录屏）。
    "video_desktop_share": False,
    # 原生 WRF 初始化段：默认不读取样品、模板或 probe_opening.bin。
    # template 仅在显式设置 video_opening_mode=template 时使用。
    "video_include_opening": True,
    "video_opening_mode": "native",      # native | template | none
    "video_opening_template": "",
    "video_with_chat": False,
    "seed_from": "",        # 有效 WRF 模板：回放生成时复制它（保证客户端可播放），空=演示模式
}

# WRF/原版播放器协议常量。video_version 与 video_user_id 仍保留为可调兼容项；
# 其余字段不应被业务配置改变。
WRF_FIXED = {
    "attrib": 0x4947,
    "audio_sample_rate": 48000,
    "audio_channels": 2,
    "audio_bit_rate": 32000,
    "video_codec": 4804688,
    "window_count": 2,
    "keyframe_event": 227,
    "video_user_role": 4,
}

TITLES = ("课堂1班 第%d讲 函数与图像", "课堂2班 第%d讲 二次方程", "课堂3班 第%d讲 电路实验",
          "课堂4班 第%d讲 光合作用", "课堂5班 第%d讲 历史事件梳理", "课堂6班 第%d讲 英语听力")
TEACHERS = ("赵老师", "钱老师", "孙老师", "李老师", "周老师", "吴老师")


def replay_dir(cfg: dict) -> str:
    d = str((cfg.get("replay", {}) or {}).get("dir", REPLAY_DEFAULTS["dir"]) or "replay_files")
    if not os.path.isabs(d):
        d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), d)
    return d


def index_path(cfg: dict) -> str:
    return os.path.join(replay_dir(cfg), "replays.json")


def make_wrf_dir(cfg: dict) -> str:
    """生成器专用产物目录，独立于课程目录。"""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "make_wrf")


def generation_progress() -> dict:
    with _PROGRESS_LOCK:
        return dict(_PROGRESS)


def _set_progress(**values) -> None:
    with _PROGRESS_LOCK:
        _PROGRESS.update(values)


def _course_id(course_dir: str, index: int) -> int | str:
    """优先沿用 course_9000 目录中的数字；普通目录名也可作为课程 ID。"""
    name = os.path.basename(course_dir.rstrip(os.sep))
    match = re.search(r"(?:^|[_-])(\d+)$", name)
    return int(match.group(1)) if match else 900000 + (zlib.crc32(name.encode("utf-8")) % 100000)


def _scan_root(cfg: dict) -> str:
    """课程列表只扫描 replay.dir；生成器的 make_wrf 不参与课程展示。"""
    return replay_dir(cfg)


def scan_wrf_courses(cfg: dict) -> list[dict]:
    """扫描真实 WRF 文件并按一级课程目录分组，不依赖 JSON 数量配置。"""
    root = _scan_root(cfg)
    if not os.path.isdir(root):
        return []
    groups: dict[str, dict] = {}
    root_abs = os.path.abspath(root)
    for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {"backups", ".git"}]
        for name in sorted(names):
            if not name.lower().endswith(".wrf"):
                continue
            path = os.path.join(current, name)
            rel = os.path.relpath(path, root_abs).replace("\\", "/")
            parts = rel.split("/")
            course_dir = parts[0] if len(parts) > 1 else "_root"
            key = course_dir
            if key not in groups:
                groups[key] = {
                    "course_id": _course_id(course_dir, len(groups)),
                    "title": ("课程 " + course_dir) if course_dir != "_root" else "未分类课程",
                    "teacher": "",
                    "course_dir": "" if course_dir == "_root" else course_dir,
                    "files": [],
                }
            meta = wrf_gen.wrf_meta(path) or {}
            groups[key]["files"].append({
                "id": rel,
                "title": os.path.splitext(name)[0],
                "course_title": groups[key]["title"],
                "teacher": groups[key]["teacher"],
                "course_id": groups[key]["course_id"],
                "course_dir": groups[key]["course_dir"],
                "file": rel,
                "filename": name,
                "start_time": int(meta.get("start_time", 0) or 0),
                "duration_s": _duration_from_meta(meta, 1),
                "size": os.path.getsize(path),
                "status": "finished",
                "wrf": meta | {"size": os.path.getsize(path)},
                "file_url": "%s/%s" % (replays_base_url(cfg), rel),
                "mode": "scan",
            })
    for course in groups.values():
        course["files"].sort(key=lambda item: item["file"])
    return list(groups.values())


def _records_from_courses(courses: list[dict]) -> list[dict]:
    records: list[dict] = []
    for course in courses:
        records.extend(course.get("files", []) or [])
    return records


def refresh_index(cfg: dict) -> list[dict]:
    """按磁盘现状重建索引；不会生成、删除或改写任何 WRF。"""
    courses = scan_wrf_courses(cfg)
    records = _records_from_courses(courses)
    os.makedirs(replay_dir(cfg), exist_ok=True)
    with open(index_path(cfg), "w", encoding="utf-8") as f:
        json.dump({"layout_version": 3, "count": len(records),
                   "course_count": len(courses), "courses": courses,
                   "records": records}, f, ensure_ascii=False, indent=1)
    return records


def replays_base_url(cfg: dict) -> str:
    """对外可访问的回放下载根路径（IP 来自 server 配置）。"""
    server = cfg.get("server", {}) or {}
    ip = server.get("public_server_ip") or "127.0.0.1"
    port = server.get("update_http_port", 8080) or 8080
    return "http://%s:%s/replays" % (ip, port)


def is_valid_playable_wrf(path: str) -> bool:
    """是否是可播放的完整 WRF：FRW 魔数 + 文件 >= 10240B（客户端按 10KB 块下载）。"""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 10240:
            return False
        with open(path, "rb") as f:
            return f.read(4) == b"FRW\x00"
    except OSError:
        return False


def _int_cfg(rc: dict, key: str) -> int:
    """从回放配置取整数；错误配置回退到 REPLAY_DEFAULTS。"""
    default = REPLAY_DEFAULTS[key]
    try:
        return int(rc.get(key, default) if rc.get(key, default) is not None else default)
    except (TypeError, ValueError):
        return int(default)


def _float_cfg(rc: dict, key: str) -> float:
    default = REPLAY_DEFAULTS[key]
    try:
        return float(rc.get(key, default) if rc.get(key, default) is not None else default)
    except (TypeError, ValueError):
        return float(default)


def _video_options(rc: dict) -> dict:
    """将 replay.video_* 配置映射到 WRF 生成器参数。

    ``video_primary_interval_s`` 的单位是秒（原版 WRF Header 的 primary_interval
    也是秒）；生成器保留旧参数名 ``primary_interval_ms`` 以兼容之前的脚本。
    """
    return {
        "version": _int_cfg(rc, "video_version"),
        "attrib": WRF_FIXED["attrib"],
        "width": _int_cfg(rc, "video_width"),
        "height": _int_cfg(rc, "video_height"),
        "scale": bool(rc.get("video_scale", REPLAY_DEFAULTS["video_scale"])),
        "target_fps": _float_cfg(rc, "video_fps"),
        "crf": _int_cfg(rc, "video_crf"),
        "video_encoder": str(rc.get("video_encoder", REPLAY_DEFAULTS["video_encoder"]) or "cpu"),
        "video_threads": _int_cfg(rc, "video_threads"),
        "gop_frames": _int_cfg(rc, "video_gop_frames"),
        "primary_interval_s": _int_cfg(rc, "video_primary_interval_s"),
        "video_offset_ms": _int_cfg(rc, "video_offset_ms"),
        "audio_sample_rate": WRF_FIXED["audio_sample_rate"],
        "audio_channels": WRF_FIXED["audio_channels"],
        "audio_bit_rate": WRF_FIXED["audio_bit_rate"],
        "include_audio": bool(rc.get("video_include_audio", REPLAY_DEFAULTS["video_include_audio"])),
        "video_codec": WRF_FIXED["video_codec"],
        "window_count": WRF_FIXED["window_count"],
        "video_bit_rate": _int_cfg(rc, "video_bit_rate"),
        "keyframe_event": WRF_FIXED["keyframe_event"],
        "video_user_role": WRF_FIXED["video_user_role"],
        "desktop_share": bool(rc.get("video_desktop_share",
                                      REPLAY_DEFAULTS["video_desktop_share"])),
        # 新键是独立生成语义；保留旧键读取兼容旧 settings_overrides.json，
        # 但旧键不会令生成器自动读取任何样品。
        "include_opening": bool(rc.get(
            "video_include_opening",
            rc.get("video_include_sample_opening",
                   REPLAY_DEFAULTS["video_include_opening"]))),
        "opening_mode": str(rc.get(
            "video_opening_mode", REPLAY_DEFAULTS["video_opening_mode"]) or "native"),
        "opening_template_path": str(rc.get(
            "video_opening_template", REPLAY_DEFAULTS["video_opening_template"]) or ""),
        "with_chat": bool(rc.get("video_with_chat", REPLAY_DEFAULTS["video_with_chat"])),
    }


def _duration_from_meta(meta: dict, fallback: int) -> int:
    """由 WRF 头导出列表显示时长，兼容两种历史时间轴单位。

    旧演示/录制 WRF 的 start/end 是 Unix 秒；视频生成器和原版媒体样品使用
    从约 100000 起步的毫秒时间轴。不能无条件除以 1000。
    """
    try:
        start = int(meta.get("start_time", 0))
        end = int(meta.get("end_time", 0))
        delta = end - start
        if delta > 0:
            if start >= 10_000_000:  # Unix 秒时间轴
                return max(1, delta)
            return max(1, (delta + 999) // 1000)  # 媒体毫秒时间轴
    except (TypeError, ValueError):
        pass
    return max(1, int(fallback or 1))


def _seed_records(cfg: dict, rc: dict, records: list[dict], d: str,
                  seed: str, ffmpeg: str, video_dir_abs: str,
                  user_id: int, cap_s: int | None, force_flip: bool) -> None:
    """回放文件填充策略：
    1) 已存在且可播放的 .wrf → 保留（不覆盖，避免把 26MB 原版样品覆盖成几百字节 demo）；
    2) video_dir 有 mp4 → ffmpeg 转真实视频（按 index 轮询）；
    3) seed_from 模板 → 复制成完整可播放文件；
    4) 兜底 → 演示 WRF。
    """
    videos: list[str] = []
    if video_dir_abs and os.path.isdir(video_dir_abs):
        videos = sorted(f for f in os.listdir(video_dir_abs)
                        if f.lower().endswith((".mp4", ".mov", ".m4v"))
                        and os.path.isfile(os.path.join(video_dir_abs, f)))
    video_opts = _video_options(rc)
    video_user_id = _int_cfg(rc, "video_user_id")
    rebuild_existing = bool(rc.get("video_replace_existing",
                                    REPLAY_DEFAULTS["video_replace_existing"]))
    for idx, rec in enumerate(records):
        fp = os.path.join(d, *str(rec["file"]).split("/"))
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        if is_valid_playable_wrf(fp) and not (videos and rebuild_existing):
            log.info("replay[%s] keep existing playable %s (%d B)",
                     rec["id"], rec["file"], os.path.getsize(fp))
            rec["size"] = os.path.getsize(fp)
            rec["wrf"] = wrf_gen.wrf_meta(fp) | {"size": os.path.getsize(fp)}
            rec["duration_s"] = _duration_from_meta(rec["wrf"], rec["duration_s"])
            rec["mode"] = "copy"
            continue
        # 从旧版平铺目录迁移同编号 WRF。输入目录与新输出目录分开时也支持
        # 从 video_dir 读取旧文件；只复制，不删除旧资产，便于回滚。
        legacy_candidates = [os.path.join(d, rec.get("legacy_file", ""))]
        if video_dir_abs:
            legacy_candidates.append(os.path.join(video_dir_abs, rec.get("legacy_file", "")))
        legacy = next((p for p in legacy_candidates if is_valid_playable_wrf(p)), "")
        if legacy and not rebuild_existing:
            shutil.copy2(legacy, fp)
            rec["size"] = os.path.getsize(fp)
            rec["wrf"] = wrf_gen.wrf_meta(fp) | {"size": rec["size"]}
            rec["duration_s"] = _duration_from_meta(rec["wrf"], rec["duration_s"])
            rec["mode"] = "migrated"
            log.info("replay[%s] migrated %s -> %s", rec["id"], legacy, fp)
            continue
        info = None
        mode = "demo"
        if videos:
            vff = os.path.join(video_dir_abs, videos[idx % len(videos)])
            try:
                info = wrf_gen.build_wrf_from_mp4(
                    fp, vff, title=rec["title"], teacher=rec["teacher"],
                    user_id=video_user_id, start_time=rec["start_time"],
                    ffmpeg=ffmpeg, force_flip=force_flip, duration_cap_s=cap_s,
                    **video_opts)
                mode = "video"
                rec["source_video"] = os.path.basename(vff)
                log.info("replay[%s] video wrf from %s", rec["id"], vff)
            except Exception as e:
                log.warning("replay[%s] video conversion failed (%s), fallback", rec["id"], e)
                info = None
        if info is None and seed and os.path.isfile(seed):
            try:
                with open(seed, "rb") as fsrc, open(fp, "wb") as fdst:
                    fdst.write(fsrc.read())
                info = wrf_gen.wrf_meta(fp) | {"size": os.path.getsize(fp)}
                mode = "copy"
                log.info("replay[%s] seeded from %s -> %s (%d B)",
                         rec["id"], seed, rec["file"], os.path.getsize(fp))
            except OSError as e:
                log.warning("replay[%s] seed copy failed: %s", rec["id"], e)
                info = None
        if info is None:
            info = wrf_gen.build_wrf(
                fp, title=rec["title"], teacher=rec["teacher"],
                duration_s=int(rc.get("duration_s", REPLAY_DEFAULTS["duration_s"]) or 120),
                start_time=rec["start_time"],
                width=int(rc.get("width", REPLAY_DEFAULTS["width"]) or 640),
                height=int(rc.get("height", REPLAY_DEFAULTS["height"]) or 360),
                user_id=user_id,
                extra_chats=max(0, min(3, (idx % 3) + (1 if idx % 2 else 0))))
        rec["size"] = os.path.getsize(fp)
        rec["wrf"] = info
        rec["duration_s"] = _duration_from_meta(info, rec["duration_s"])
        rec["mode"] = mode

def _files_per_course(cfg: dict) -> int:
    raw = (cfg.get("weblogin", {}) or {}).get("replay_files_per_course", 3)
    try:
        return max(1, int(raw or 3))
    except (TypeError, ValueError):
        return 3


def _record(i: int, total: int, prefix: str, cfg: dict) -> dict:
    rc = (cfg.get("replay", {}) or {})
    per_course = _files_per_course(cfg)
    course_index = i // per_course
    file_index = i % per_course
    course_id = 9000 + course_index
    course_title = TITLES[course_index % len(TITLES)] % (course_index + 1)
    teacher = TEACHERS[course_index % len(TEACHERS)]
    start = int(time.time()) - (total - i) * 86400 - 3600 * (i % 8)
    dur = int(rc.get("duration_s", REPLAY_DEFAULTS["duration_s"]) or 0) or 120
    course_dir = "course_%d" % course_id
    filename = "%s_%04d.wrf" % (prefix, file_index + 1)
    return {
        "id": "%s_%d_%04d" % (prefix, course_id, file_index + 1),
        "title": "%s · 第%d节" % (course_title, file_index + 1),
        "course_title": course_title,
        "teacher": teacher,
        "course_id": course_id,
        "course_index": course_index,
        "file_index": file_index,
        "room_id": 55 + (course_index % 4),
        "start_time": start,
        "duration_s": dur,
        "course_dir": course_dir,
        "file": "%s/%s" % (course_dir, filename),
        "filename": filename,
        "legacy_file": "%s_%04d.wrf" % (prefix, i),
        "size": 0,
        "status": "finished",
    }


def group_courses(records: list[dict]) -> list[dict]:
    """把扁平索引记录整理为原版 App 的一级课程/二级回放结构。"""
    grouped: dict[str, dict] = {}
    for rec in records:
        key = str(rec.get("course_id", ""))
        if key not in grouped:
            grouped[key] = {
                "course_id": rec.get("course_id"),
                "title": rec.get("course_title") or rec.get("title") or "回放课程",
                "teacher": rec.get("teacher", "老师"),
                "course_dir": rec.get("course_dir", ""),
                "files": [],
            }
        grouped[key]["files"].append(rec)
    return list(grouped.values())


def _single_generate(func):
    """防止浏览器重复点击触发并发转码并写同一批 WRF 文件。"""
    def wrapped(cfg: dict) -> list[dict]:
        if not _GENERATE_LOCK.acquire(blocking=False):
            raise RuntimeError("WRF 生成任务正在进行，请等待当前任务完成")
        try:
            return func(cfg)
        finally:
            _GENERATE_LOCK.release()
    return wrapped


@_single_generate
def generate(cfg: dict) -> list[dict]:
    """把输入视频生成到 ``<目标目录>/make_wrf``，再扫描真实文件建索引。"""
    rc = (cfg.get("replay", {}) or {})
    count = max(0, int(rc.get("count", REPLAY_DEFAULTS["count"]) or 0))
    prefix = str(rc.get("prefix", REPLAY_DEFAULTS["prefix"]) or "replay")
    d = replay_dir(cfg)
    os.makedirs(d, exist_ok=True)
    output_root = make_wrf_dir(cfg)
    os.makedirs(output_root, exist_ok=True)
    video_dir = str(rc.get("video_dir", "") or "").strip()
    if video_dir:
        if not os.path.isabs(video_dir):
            video_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), video_dir)
    ffmpeg = str(rc.get("ffmpeg", REPLAY_DEFAULTS["ffmpeg"]) or "ffmpeg")
    user_id = int(rc.get("user_id", REPLAY_DEFAULTS["user_id"]) or 8088)
    cap_s = int(rc.get("duration_cap_s", 0) or 0) or None
    # 原版播放器仅从 EX3(229/228) 的扩展字段读取 bFlip。桌面共享画面需要
    # 同时声明 FROMDS|FLIP，才能按正确方向进入桌面渲染通道。
    force_flip = bool(rc.get("force_flip", False)) or bool(rc.get("video_desktop_share", False))
    videos: list[str] = []
    if video_dir and os.path.isdir(video_dir):
        for current, _dirs, names in os.walk(video_dir):
            for name in sorted(names):
                if name.lower().endswith((".mp4", ".mov", ".m4v")):
                    videos.append(os.path.join(current, name))
    _set_progress(running=True, done=False, current=0, total=len(videos),
                  percent=0, message="准备生成", error="")
    try:
        if videos:
            video_opts = _video_options(rc)
            rebuild = bool(rc.get("video_replace_existing", REPLAY_DEFAULTS["video_replace_existing"]))
            for index, source in enumerate(videos, start=1):
                rel = os.path.relpath(source, video_dir).replace("\\", "/")
                target = os.path.join(output_root, os.path.splitext(rel)[0] + ".wrf")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if not rebuild and is_valid_playable_wrf(target):
                    message = "已存在，跳过 " + rel
                else:
                    def on_file_progress(stage: str, local_percent: int,
                                         file_index: int = index) -> None:
                        overall = int(((file_index - 1) * 100 + local_percent) / max(1, len(videos)))
                        _set_progress(current=file_index - 1, total=len(videos),
                                      percent=overall,
                                      message="[%d/%d] %s" % (file_index, len(videos), stage))

                    wrf_gen.build_wrf_from_mp4(
                        target, source, title=os.path.splitext(os.path.basename(source))[0],
                        user_id=_int_cfg(rc, "video_user_id"), ffmpeg=ffmpeg,
                        force_flip=force_flip, duration_cap_s=cap_s,
                        progress_callback=on_file_progress, **video_opts)
                    message = "已生成 " + rel
                percent = int(index * 100 / max(1, len(videos)))
                _set_progress(current=index, percent=percent, message=message)
        elif not scan_wrf_courses(cfg) and count > 0:
            # 兼容旧测试/演示配置：无输入视频且目录为空时生成少量合法演示 WRF。
            seed = str(rc.get("seed_from", "") or "").strip()
            if seed and not os.path.isabs(seed):
                seed = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), seed)
            records = [_record(i, count, prefix, cfg) for i in range(count)]
            _seed_records(cfg, rc, records, d, seed if os.path.isfile(seed) else "",
                          ffmpeg, video_dir, user_id, cap_s, force_flip)
            _set_progress(current=count, total=count, percent=100, message="演示 WRF 已生成")
        records = refresh_index(cfg)
        _set_progress(running=False, done=True, current=len(videos), total=len(videos),
                      percent=100, message="完成")
        log.info("replay generated count=%d dir=%s", len(records), output_root)
        return records
    except Exception as exc:
        _set_progress(running=False, done=True, error=str(exc), message="生成失败")
        raise

def ensure_generated(cfg: dict) -> int:
    """按磁盘现状刷新索引，返回实际 WRF 文件数。"""
    return len(refresh_index(cfg))


def load_records(cfg: dict) -> list[dict]:
    records = refresh_index(cfg)
    # 兼容旧的无视频演示配置；一旦目录中存在真实 WRF，数量完全由扫描结果决定。
    if not records and int((cfg.get("replay", {}) or {}).get("count", 0) or 0) > 0:
        return generate(cfg)
    return records


def load_index(cfg: dict) -> dict:
    records = refresh_index(cfg)
    try:
        with open(index_path(cfg), "r", encoding="utf-8") as f:
            data = json.load(f)
        records = data.get("records", []) or records
        if not data.get("courses"):
            data["courses"] = group_courses(records)
        data["course_count"] = len(data["courses"])
        data["count"] = len(records)
        return data
    except (OSError, ValueError):
        return {"layout_version": 2, "count": 0, "course_count": 0,
                "courses": [], "records": []}




