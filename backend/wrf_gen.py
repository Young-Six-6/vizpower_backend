"""WRF 生成器 —— 从零构建文件头（全字段可改）+ 可选注入真实 H264 视频帧。

两种模式：
1) build_wrf()            演示 WRF：合法结构 + 时间轴 + 聊天消息元素（无视频帧，ZEROVIDEO）
2) build_wrf_from_mp4()   真视频 WRF：ffmpeg 提取或重编码 H264 AnnexB(+AUD) → 按 AU 注入。
                          默认使用本模块构造的原生初始化事件，不依赖任何 .wrf 模板；
                          关键帧 227 / 普通帧 226，均为 16B 帧头。

文件头可修改性（本模块的核心改进）：
  * WRFHeaderConfig 覆盖 WrfRecordFileHeader 全部 17 个字段（tag/dwSize/version/attrib/
    起止时间/主间隔/音频编码/采样率/声道/视频编码/窗口数/码率/宽高/删除头尾时间）
  * attrib 提供全部 REC_ATTRIB_* 位常量，自由组合（含 REC_ATTRIB_64BIT_FILE）
  * 支持 64 位文件：attrib|131072 → MediaPosInfo 164B、FrameIndex 每条 56B（u64）
  * MediaPosInfo 的 10 个区段（Msg/DocImgIndex/FrameIndex/DocImg/Chat/Describ/Img/Vmg/
    DocImgIndexMobile/DocImgMobile）位置、长度全部自动计算并回填
  * build_wrf / build_wrf_from_mp4 均接受 header 覆盖（dict 或 WRFHeaderConfig）；
    CLI 支持 --set key=value 与 --bit64，无需改代码即可换任意头字段
  * 视频模式原生构建主键、视频开关、FrameIndex、媒体位置与 H264 事件流；
    仅在显式 --opening template 时才读取外部 WRF 前导段。

二进制布局（全部小端，与反编译 WrfRecordReader 逐字段校验对齐）：
  [0,60)   WrfRecordFileHeader（audioCodec 必须 1330664787 "OSSP"；attrib 必须含 2048）
  [60,144) WrfRecordMediaPosInfo（32 位版 84B；64 位版 164B）
  [144,..) 元素流：u32/u64 time + u8 event + u32 len + content
  [..,..)  FrameIndex：32位=timePos(4)+filePos(4)+desc[32]+chatFilePos(4)=44B；
          64位=timePos(8)+filePos(8)+chatFilePos(8)+desc[32]=56B
          （与 WrfRecordReader.readFrameIndexInfo 反编译一致：32位 desc 在 chatFilePos 之前）
"""
from __future__ import annotations
import logging
import os
import re
import struct
import subprocess
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields as dc_fields
from typing import Callable, Optional, Union

log = logging.getLogger("vizpower.wrf")

WRF_TAG = 5722694                     # 0x575246（小端字节 = b"FRW\x00"），读取端硬性要求
AUDIO_CODEC_OSSP = 1330664787         # 0x4F505353 "OSSP"，读取端硬性要求

# ---- WrfRecordFileHeader.m_RecordAttrib 位（来自 WrfRecordFileHeader.java）----
REC_ATTRIB_FLAG = 1                      # == REC_ATTRIB_AUDIO
REC_ATTRIB_AUDIO = 1
REC_ATTRIB_DOC = 2
REC_ATTRIB_VIDEO_NORMAL = 4
REC_ATTRIB_VIDEO_DS = 8
REC_ATTRIB_CHAT = 16
REC_ATTRIB_VOTE = 32
REC_ATTRIB_INCLUDE_IFRAME = 64
REC_ATTRIB_VPPT = 128
REC_ATTRIB_USERLIST = 256
REC_ATTRIB_CLASS_TEST = 512
REC_ATTRIB_SWITCH_VIDEO_WITH_AUDIO = 1024
REC_ATTRIB_VIDEO_DS = 8
REC_ATTRIB_DOC_MOBILE_USE = 2048        # 读取端硬性要求（无此位直接判失败）
REC_ATTRIB_RECORD_ALLVIDEO = 4096
REC_ATTRIB_VIDEO_NEWDS = 8192
REC_ATTRIB_SECTION_INFO = 16384
REC_ATTRIB_FAST_TEST = 32768
REC_ATTRIB_CHAT_MOREINFO = 65536
REC_ATTRIB_64BIT_FILE = 131072          # 置位 → MPI 164B / FrameIndex 56B / 元素时间 8B

# ---- 事件码 ----
REC_FILE_END = 7
REC_KEYVALUE = 10
REC_VIDEO_OPENCLOSE = 14
REC_CHAT = 243
REC_SYNC = 244
REC_PRIMARY_KEY_START = 255
REC_PRIMARY_KEY_STOP = 254
REC_PRIMARY_KEY_TICK = 255
REC_VIDEO_IFRAME = 225    # 关键帧，旧帧头 12B
REC_VIDEO2 = 226          # 非关键帧，EX2 头 16B
REC_VIDEO_IFRAME2 = 227   # 原版样品关键帧，EX2 头 16B
REC_VIDEO3 = 228          # 非关键帧，EX3 头 20B
REC_VIDEO_IFRAME3 = 229   # 关键帧，EX3 头 20B
REC_AUDIO = 240           # 原版 WRF 音频帧，内容为裸 Opus 数据包
REC_AUDIO_MUTE = 242
REC_VIDEO = 241           # 非关键帧，旧帧头 12B
_VIDEO_EVENTS = (REC_VIDEO_IFRAME, REC_VIDEO2, REC_VIDEO_IFRAME2,
                 REC_VIDEO3, REC_VIDEO_IFRAME3, REC_VIDEO)

__all__ = [
    "build_wrf", "build_wrf_from_mp4", "verify_wrf", "wrf_meta",
    "WRFHeaderConfig", "build_header", "parse_wrf_header", "build_mpi",
    "WRF_TAG", "AUDIO_CODEC_OSSP", "REC_ATTRIB_FLAG", "REC_ATTRIB_AUDIO",
    "REC_ATTRIB_DOC", "REC_ATTRIB_VIDEO_NORMAL", "REC_ATTRIB_VIDEO_DS",
    "REC_ATTRIB_CHAT", "REC_ATTRIB_VOTE", "REC_ATTRIB_INCLUDE_IFRAME",
    "REC_ATTRIB_VPPT", "REC_ATTRIB_USERLIST", "REC_ATTRIB_CLASS_TEST",
    "REC_ATTRIB_SWITCH_VIDEO_WITH_AUDIO", "REC_ATTRIB_DOC_MOBILE_USE",
    "REC_ATTRIB_RECORD_ALLVIDEO", "REC_ATTRIB_VIDEO_NEWDS",
    "REC_ATTRIB_SECTION_INFO", "REC_ATTRIB_FAST_TEST",
    "REC_ATTRIB_CHAT_MOREINFO", "REC_ATTRIB_64BIT_FILE",
    "REC_VIDEO2", "REC_VIDEO_IFRAME2", "REC_VIDEO_IFRAME3",
    "REC_AUDIO", "REC_AUDIO_MUTE",
]

HEADER_SIZE = 60          # WrfRecordFileHeader.getSize()
MPI_SIZE_32 = 84          # WrfRecordMediaPosInfo.getSize32()
MPI_SIZE_64 = 164         # WrfRecordMediaPosInfo.getSize()
FRAME_INDEX_ENTRY_32 = 44
FRAME_INDEX_ENTRY_64 = 56


# ---------------- 文件头配置（17 字段全可改）----------------

@dataclass
class WRFHeaderConfig:
    """WrfRecordFileHeader 全字段配置（各偏移对应 60B 头）。

    覆盖任意字段：build_wrf(..., header={"version": 1200, "attrib": ...}) 或
    WRFHeaderConfig(attrib=...).with_overrides({...})。
    """
    file_tag: int = WRF_TAG                        # [0]  必须 5722694
    dw_size: int = 60                              # [4]  读取端要求 nHeaderLeft==0，须为 60
    version: int = 1600                            # [8]  1100..1600
    attrib: int = REC_ATTRIB_DOC_MOBILE_USE | REC_ATTRIB_VIDEO_NORMAL  # [12] 必须含 2048
    start_time: int = 0                            # [16] 录制开始（读端 unSignedInt）
    end_time: int = 0                              # [20] 录制结束（读端 unSignedInt）
    primary_interval: int = 0                      # [24] 主键间隔（原版语义为秒；旧实现写毫秒值，保留）
    audio_codec: int = AUDIO_CODEC_OSSP            # [28] 必须 1330664787 "OSSP"
    audio_sample_rate: int = 16000                 # [32]
    audio_channels: int = 1                        # [36]
    video_codec: int = 0                           # [40]
    window_count: int = 1                          # [44] short
    video_bit_rate: int = 500                      # [46] short
    video_width: int = 0                           # [48] short
    video_height: int = 0                          # [50] short
    deleted_header_times: int = 0                  # [52] unSignedInt
    deleted_tail_times: int = 0                    # [56] unSignedInt

    # 别名：旧 _build_header 的参数名 → 新字段名（兼容旧调用习惯）
    _ALIASES = {
        "interval_ms": "primary_interval",
        "width": "video_width",
        "height": "video_height",
        "bitrate": "video_bit_rate",
        "sample_rate": "audio_sample_rate",
        "channels": "audio_channels",
        "deleted_head_times": "deleted_header_times",
    }

    @property
    def bit64(self) -> bool:
        return bool(self.attrib & REC_ATTRIB_64BIT_FILE)

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in dc_fields(self)}

    def with_overrides(self, d: Optional[dict]) -> "WRFHeaderConfig":
        """用 dict 覆盖字段（支持 _ALIASES 别名，未知键告警）。"""
        if not d:
            return self
        out = WRFHeaderConfig(**self.to_dict())
        for k, v in d.items():
            key = self._ALIASES.get(k, k)
            if key in out.to_dict():
                setattr(out, key, int(v))
            else:
                log.warning("WRFHeaderConfig: 忽略未知头字段 key=%s", k)
        return out

    @classmethod
    def from_dict(cls, d: Optional[dict], base: Optional["WRFHeaderConfig"] = None) -> "WRFHeaderConfig":
        cfg = base if base is not None else cls()
        return cfg.with_overrides(d)


# ---------------- 基础工具 ----------------

def _p32(x: int) -> bytes:
    return struct.pack("<I", x & 0xFFFFFFFF)


def _p64(x: int) -> bytes:
    return struct.pack("<Q", x & 0xFFFFFFFFFFFFFFFF)


def _vp_string(s: str) -> bytes:
    # VPByteStreamImpl.readVPString() 固定按 GBK 解码；WRF 事件（视频状态、
    # 同步对象、聊天等）必须使用相同编码，不能沿用 HTTP/JSON 的 UTF-8。
    b = s.encode("gbk", errors="replace")
    return struct.pack("<i", len(b)) + b


def _chat_element(msg: str, sender: str, chat_id: int = 1000) -> bytes:
    """REC_CHAT(243) 内容 = VPByteStream：caption + msg + type + id + attr + sender。"""
    return (_vp_string("") + _vp_string(msg) + bytes([1])
            + struct.pack("<i", chat_id) + struct.pack("<i", 0) + _vp_string(sender))


def _element(media_time: int, event: int, content: bytes = b"", bit64: bool = False) -> bytes:
    t = _p64(media_time) if bit64 else _p32(media_time)
    return t + bytes([event & 0xFF]) + struct.pack("<I", len(content)) + content


def _frame_header(w: int, h: int, user_id: int, local_time_ms: int,
                  ext_info: Optional[int] = None) -> bytes:
    if ext_info is None:
        return struct.pack("<iiii", w, h, user_id, local_time_ms & 0xFFFFFFFF)  # 16B EX2
    return struct.pack("<iiiii", w, h, user_id, local_time_ms & 0xFFFFFFFF, ext_info & 0xFFFFFFFF)  # 20B EX3


# ---------------- 文件头构建 / 解析 ----------------

def build_header(cfg: Union[WRFHeaderConfig, dict]) -> bytes:
    """按 WRFHeaderConfig 构建 60B WrfRecordFileHeader。"""
    cfg = cfg if isinstance(cfg, WRFHeaderConfig) else WRFHeaderConfig.from_dict(cfg)
    if cfg.dw_size != HEADER_SIZE:
        # 读端会校验 nHeaderLeft == 0，m_dwSize 必须恰好等于头部长度
        raise ValueError("dw_size 必须为 60（读取端硬性要求），收到 %d" % cfg.dw_size)
    if not (1100 <= cfg.version <= 1600):
        log.warning("version=%d 超出支持范围 [1100,1600]，读取端可能拒绝", cfg.version)
    if not (cfg.attrib & REC_ATTRIB_DOC_MOBILE_USE):
        log.warning("attrib=0x%x 缺少 2048(DOC_MOBILE_USE)，读取端会判失败", cfg.attrib)
    if cfg.audio_codec != AUDIO_CODEC_OSSP:
        log.warning("audio_codec=%d != 1330664787(OSSP)，读取端会判失败", cfg.audio_codec)
    h = (struct.pack("<iiii", cfg.file_tag, cfg.dw_size, cfg.version, cfg.attrib)
         + _p32(cfg.start_time) + _p32(cfg.end_time)
         + struct.pack("<i", cfg.primary_interval)
         + struct.pack("<i", cfg.audio_codec)
         + struct.pack("<ii", cfg.audio_sample_rate, cfg.audio_channels)
         + struct.pack("<i", cfg.video_codec)
         + struct.pack("<hhhh", cfg.window_count, cfg.video_bit_rate,
                        cfg.video_width, cfg.video_height)
         + _p32(cfg.deleted_header_times) + _p32(cfg.deleted_tail_times))
    assert len(h) == HEADER_SIZE, "header length %d" % len(h)
    return h


def parse_wrf_header(b: bytes) -> dict:
    """把 60B 头解析回字段 dict（与 WRFHeaderConfig 一一对应，便于 round-trip 校验/调试）。"""
    if len(b) < HEADER_SIZE:
        raise ValueError("头部不足 60B: %d" % len(b))
    return {
        "file_tag": _rd_u32(b, 0), "dw_size": _rd_u32(b, 4),
        "version": _rd_u32(b, 8), "attrib": _rd_u32(b, 12),
        "start_time": _rd_u32(b, 16), "end_time": _rd_u32(b, 20),
        "primary_interval": struct.unpack_from("<i", b, 24)[0],
        "audio_codec": _rd_u32(b, 28),
        "audio_sample_rate": _rd_u32(b, 32), "audio_channels": _rd_u32(b, 36),
        "video_codec": _rd_u32(b, 40),
        "window_count": struct.unpack_from("<H", b, 44)[0],
        "video_bit_rate": struct.unpack_from("<H", b, 46)[0],
        "video_width": struct.unpack_from("<H", b, 48)[0],
        "video_height": struct.unpack_from("<H", b, 50)[0],
        "deleted_header_times": _rd_u32(b, 52), "deleted_tail_times": _rd_u32(b, 56),
        "bit64": bool(_rd_u32(b, 12) & REC_ATTRIB_64BIT_FILE),
    }


# ---------------- MediaPosInfo 构建（10 区段，32/64 位）----------------

_MPI_ORDER = ("msg", "docimg_index", "frame_index", "docimg", "chat",
              "describ", "img", "vmg", "docimg_index_mobile", "docimg_mobile")


def build_mpi(sections: Optional[dict] = None, bit64: bool = False) -> bytes:
    """构建 WrfRecordMediaPosInfo。sections: {区段名: (file_pos, data_len)}，
    未给出的区段自动置 0。区段名见 _MPI_ORDER。32 位 84B / 64 位 164B。"""
    sz = MPI_SIZE_64 if bit64 else MPI_SIZE_32
    value = (_p64 if bit64 else _p32)
    mpi = struct.pack("<I", sz)
    sec = sections or {}
    for name in _MPI_ORDER:
        pos, ln = sec.get(name, (0, 0))
        mpi += value(int(pos)) + value(int(ln))
    assert len(mpi) == sz, "mpi length %d != %d" % (len(mpi), sz)
    return mpi


def _frame_index(entries: list, bit64: bool = False) -> bytes:
    """FrameIndex：
    32位(44B)：timePos(4) + filePos(4) + desc[32] + chatFilePos(4)   ← 客户端实际布局
    64位(56B)：timePos(8) + filePos(8) + chatFilePos(8) + desc[32]
    entries 元素形态：
      (time,file_pos)                    chat=0 desc 全零
      (time,file_pos,chat_pos)
      (time,file_pos,chat_pos,desc)      desc 可为 str/bytes（自动填充/截断到 32B）
    """
    out = b""
    value = (_p64 if bit64 else _p32)
    for e in entries:
        t, fp = e[0], e[1]
        cp = e[2] if len(e) > 2 else 0
        desc = e[3] if len(e) > 3 else b""
        if isinstance(desc, str):
            desc = desc.encode("utf-8")
        desc = (desc + b"\x00" * 32)[:32]
        if bit64:
            # 64 位布局（56B）：timePos(8) + filePos(8) + chatFilePos(8) + desc[32]
            out += value(int(t)) + value(int(fp)) + value(int(cp)) + desc
        else:
            # 32 位布局（44B）：timePos(4) + filePos(4) + desc[32] + chatFilePos(4)
            # 与 WrfRecordReader.readFrameIndexInfo() 反编译逐字段对齐
            out += value(int(t)) + value(int(fp)) + desc + value(int(cp))
    return out


def _assemble(header: bytes, elements: list, frame_entries: list, path: str,
              sections: Optional[dict] = None, bit64: bool = False) -> dict:
    """单遍组装：header + mpi + 元素流 + FrameIndex + 可选附加区段。
    sections: {区段名: bytes}，区段名见 _MPI_ORDER（不含 msg/frame_index，自动计算）。
    所有 MediaPosInfo 偏移自动回填。"""
    mpi_size = MPI_SIZE_64 if bit64 else MPI_SIZE_32
    msg_start = len(header) + mpi_size
    msg_blob = b"".join(elements)
    msg_len = len(msg_blob)

    # 元素真实文件偏移（frame_entries 里放的是元素下标）
    offs = []
    cur = msg_start
    for el in elements:
        offs.append(cur)
        cur += len(el)
    if frame_entries:
        mapped_entries = [
            (e[0], offs[e[1]] if isinstance(e[1], int) and 0 <= e[1] < len(offs) else e[1])
            + tuple(e[2:])
            for e in frame_entries
        ]
        # 原版 32 位 FrameIndex 的 chatFilePos 指向 FrameIndex 末尾，即便不存在
        # 独立 Chat 区段。"frame_end" 是生成器内部哨兵，不影响既有调用的默认 0。
        frame_end = msg_start + msg_len + len(mapped_entries) * (
            FRAME_INDEX_ENTRY_64 if bit64 else FRAME_INDEX_ENTRY_32)
        frame_entries = []
        for e in mapped_entries:
            tail = list(e[2:])
            if tail and tail[0] == "frame_end":
                tail[0] = frame_end
            frame_entries.append((e[0], e[1], *tail))
    frame_blob = _frame_index(frame_entries, bit64)
    frame_len = len(frame_blob)

    # 附加区段按 MPI 字段序落盘（仅写非空、且非 msg/frame_index 的部分）
    extra_order = [n for n in _MPI_ORDER if n not in ("msg", "frame_index")
                   and sections and sections.get(n)]
    region = {"msg": (msg_start, msg_len),
              "frame_index": (msg_start + msg_len, frame_len)}
    blob = bytearray(header + build_mpi(region, bit64) + msg_blob + frame_blob)
    cur = msg_start + msg_len + frame_len
    for name in extra_order:
        data = sections[name]
        region[name] = (cur, len(data))
        blob += data
        cur += len(data)

    mpi = build_mpi(region, bit64)
    blob = header + mpi + msg_blob + frame_blob
    for name in extra_order:
        blob += sections[name]

    with open(path, "wb") as f:
        f.write(blob)
    return {"path": path, "size": len(blob), "msg_start": msg_start, "msg_len": msg_len,
            "frame_pos": region["frame_index"][0], "frame_len": frame_len,
            "frames": len(frame_entries), "elements": len(elements),
            "sections": {k: v[0] for k, v in region.items()}}


# ---------------- 模式1：演示 WRF ----------------

def build_wrf(path: str, title: str = "模拟回放", teacher: str = "模拟老师",
              duration_s: int = 120, start_time: Optional[int] = None,
              width: int = 640, height: int = 360,
              with_chat: bool = True, extra_chats: int = 2,
              version: int = 1600, primary_interval: int = 5,
              user_id: int = 0,
              header: Optional[Union[dict, WRFHeaderConfig]] = None,
              bit64: bool = False) -> dict:
    """演示 WRF：结构合法的 ZEROVIDEO 文件。header 可覆盖任意 60B 头字段；
    bit64=True 生成 64 位文件（MPI 164B / FrameIndex 56B / 元素时间 8B）。"""
    start_time = int(start_time if start_time else _time.time())
    end_time = start_time + int(duration_s)
    elements: list = []

    def add(t: int, ev: int, content: bytes = b"") -> int:
        elements.append(_element(t, ev, content, bit64=bit64))
        return len(elements) - 1

    add(start_time, REC_PRIMARY_KEY_TICK)
    if with_chat:
        add(start_time + 5, REC_CHAT, _chat_element(
            "【模拟回放】由模拟后端生成的 WRF 演示文件，本消息来自时间轴元素流。", teacher, chat_id=1000))
        for i in range(1, extra_chats + 1):
            t = start_time + 10 + i * 20
            if t >= end_time - 5:
                break
            add(t, REC_CHAT, _chat_element(
                "时间轴 %d 秒：%s 第 %d 条演示消息。" % (t - start_time, title, i), teacher, chat_id=1000 + i))
    add(start_time + min(60, max(5, duration_s // 2)), REC_KEYVALUE,
        _vp_string("demo") + _vp_string("wrf-generated-by-sim-vizpower-backend"))
    add(end_time, REC_FILE_END)

    # 帧索引锚点：偶数下标元素 + 末元素（FILE_END）
    elem_times = [struct.unpack_from("<Q" if bit64 else "<I", el, 0)[0] for el in elements]
    frame_entries = []
    for i, t in enumerate(elem_times):
        if i == len(elements) - 1 or i % 2 == 0:
            frame_entries.append((t, i))

    cfg = WRFHeaderConfig(
        version=version,
        start_time=start_time, end_time=end_time,
        primary_interval=primary_interval * 1000,  # 旧实现毫秒值，保持兼容
        video_width=width, video_height=height,
        window_count=1,
    )
    if bit64:
        cfg.attrib |= REC_ATTRIB_64BIT_FILE
    if header:
        cfg = cfg.with_overrides(header)
    header_bytes = build_header(cfg)
    info = _assemble(header_bytes, elements, frame_entries, path, bit64=cfg.bit64)

    log.info("wrf demo built path=%s size=%d dur=%ds elems=%d bit64=%s",
             path, info["size"], duration_s, len(elements), cfg.bit64)
    return {**info, "start_time": start_time, "end_time": end_time, "duration_s": duration_s,
            "width": cfg.video_width, "height": cfg.video_height, "video": False,
            "header": cfg.to_dict(), "bit64": cfg.bit64}


# ---------------- 模式2：真实视频 WRF ----------------

def _ffmpeg_probe(ffmpeg: str, mp4_path: str) -> dict:
    p = subprocess.run([ffmpeg, "-hide_banner", "-i", mp4_path],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    meta = p.stderr.decode(errors="ignore")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)", meta)
    if not m:
        raise RuntimeError("无法从 ffmpeg 输出解析时长: %s" % (meta[-400:]))
    hh, mm, ss = map(int, m.group(1, 2, 3))
    ms = int(m.group(4)[:3].ljust(3, "0"))
    dur_ms = ((hh * 3600 + mm * 60 + ss) * 1000) + ms
    m = re.search(r"Video:.*?,\s*(\d+)x(\d+)", meta)
    w = h = 0
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*fps", meta)
    fps = float(m.group(1)) if m else 25.0
    return {
        "width": w, "height": h, "fps": fps, "duration_ms": dur_ms,
        "has_audio": bool(re.search(r"\bAudio:\s", meta)),
    }


def _ffmpeg_annexb_with_aud(ffmpeg: str, mp4_path: str, *,
                            scale: bool = False, width: int = 0, height: int = 0,
                            fps: float = 0.0, crf: int = 23,
                            gop_frames: int = 0, duration_s: Optional[int] = None,
                            encoder: str = "cpu", threads: int = 0) -> bytes:
    """导出按 AUD 分隔的 H264 AnnexB。

    ``scale=False`` 保留 MP4 中已经存在的 H264 码流；``scale=True`` 则统一由
    libx264 重新编码。后者会规整为原版回放更接近的 baseline profile、像素格式、
    分辨率与关键帧间隔，避免把设备不支持的 H264 profile/level 原样塞进 WRF。
    """
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", mp4_path]
    if duration_s and duration_s > 0:
        cmd += ["-t", str(int(duration_s))]
    cmd += ["-an"]
    if scale:
        vf = []
        if width > 0 and height > 0:
            # 保留画面比例，左右/上下补黑到目标尺寸，保证帧头与码流分辨率严格一致。
            vf.append("scale=%d:%d:force_original_aspect_ratio=decrease" % (width, height))
            vf.append("pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black" % (width, height))
        if vf:
            cmd += ["-vf", ",".join(vf)]
        if fps and fps > 0:
            cmd += ["-r", "%.6g" % fps]
        gop = int(gop_frames or max(1, round((fps or 25.0) * 2)))
        encoder = str(encoder or "cpu").lower()
        if encoder not in ("cpu", "nvenc", "qsv", "amf"):
            log.warning("未知 video_encoder=%s，回退 CPU", encoder)
            encoder = "cpu"
        common = ["-pix_fmt", "yuv420p", "-g", str(gop),
                  "-keyint_min", str(gop), "-sc_threshold", "0"]
        if encoder == "cpu":
            cmd += ["-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.0", *common,
                    "-preset", "veryfast", "-crf", str(int(crf)),
                    # AUD 由后面的 h264_metadata 位流过滤器统一插入，避免生成双 AUD。
                    "-x264-params", "repeat-headers=1"]
            if int(threads) > 0:
                cmd += ["-threads", str(int(threads))]
        else:
            gpu_encoder = {"nvenc": "h264_nvenc", "qsv": "h264_qsv", "amf": "h264_amf"}[encoder]
            # AMF 只接受数字 profile/level；NVENC/QSV 接受 FFmpeg 的名称。
            profile = "66" if encoder == "amf" else "baseline"
            level = "30" if encoder == "amf" else "3.0"
            cmd += ["-c:v", gpu_encoder, "-profile:v", profile, "-level:v", level, *common]
            if encoder == "nvenc":
                cmd += ["-preset", "p4", "-rc:v", "vbr", "-cq:v", str(int(crf)), "-b:v", "0", "-forced-idr", "1"]
            elif encoder == "qsv":
                cmd += ["-global_quality:v", str(int(crf))]
            else:
                cmd += ["-quality:v", "speed", "-qp_i:v", str(int(crf)), "-qp_p:v", str(int(crf))]
    else:
        cmd += ["-c:v", "copy"]
    cmd += ["-bsf:v", "h264_mp4toannexb,h264_metadata=aud=insert", "-f", "h264", "pipe:1"]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0 and scale and encoder != "cpu":
        detail = p.stderr.decode(errors="ignore")[-400:]
        log.warning("GPU 编码器 %s 不可用或转码失败，回退 CPU: %s", encoder, detail)
        return _ffmpeg_annexb_with_aud(
            ffmpeg, mp4_path, scale=scale, width=width, height=height, fps=fps,
            crf=crf, gop_frames=gop_frames, duration_s=duration_s,
            encoder="cpu", threads=threads)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg H264 提取失败: %s" % p.stderr.decode(errors="ignore")[-400:])
    if len(p.stdout) < 1024:
        raise RuntimeError("ffmpeg 输出过小，未能正确提取 H264 ES")
    return p.stdout


def _ogg_opus_packets(data: bytes) -> list[bytes]:
    """从 ffmpeg 的 Ogg/Opus 输出中取出裸 Opus 音频包。"""
    packets: list[bytes] = []
    pending = bytearray()
    offset = 0
    while offset < len(data):
        if offset + 27 > len(data) or data[offset:offset + 4] != b"OggS":
            raise RuntimeError("ffmpeg 音频输出不是有效的 Ogg/Opus 数据")
        segment_count = data[offset + 26]
        lace_start = offset + 27
        body_start = lace_start + segment_count
        if body_start > len(data):
            raise RuntimeError("Ogg/Opus 页头截断")
        laces = data[lace_start:body_start]
        body_end = body_start + sum(laces)
        if body_end > len(data):
            raise RuntimeError("Ogg/Opus 页内容截断")
        cursor = body_start
        for lace in laces:
            pending.extend(data[cursor:cursor + lace])
            cursor += lace
            if lace < 255:
                packet = bytes(pending)
                pending.clear()
                if not packet.startswith((b"OpusHead", b"OpusTags")):
                    packets.append(packet)
        offset = body_end
    if pending:
        raise RuntimeError("Ogg/Opus 最后一包未完成")
    return packets


def _ffmpeg_opus_packets(ffmpeg: str, mp4_path: str, *, sample_rate: int,
                         bit_rate: int,
                         duration_s: Optional[int] = None) -> list[bytes]:
    """将 MP4 首条音轨编码为原版会议引擎使用的 20ms 单声道 Opus 包。"""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", mp4_path]
    if duration_s and duration_s > 0:
        cmd += ["-t", str(int(duration_s))]
    cmd += [
        "-vn", "-map", "0:a:0", "-c:a", "libopus", "-application", "voip",
        "-ar", str(int(sample_rate)), "-ac", "1",
        "-frame_duration", "20", "-vbr", "on", "-b:a", str(int(bit_rate)),
        "-f", "ogg", "pipe:1",
    ]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # GPU 驱动、FFmpeg 编译选项或特定源视频不兼容时，自动回退到已验证的
    # libx264 路径，避免因为性能选项让 WRF 生成直接失败。
    if p.returncode != 0 and scale and str(encoder or "cpu").lower() != "cpu":
        log.warning("GPU 编码 %s 失败，自动回退 CPU: %s", encoder,
                    p.stderr.decode(errors="ignore")[-240:])
        return _ffmpeg_annexb_with_aud(
            ffmpeg, mp4_path, scale=scale, width=width, height=height, fps=fps,
            crf=crf, gop_frames=gop_frames, duration_s=duration_s, encoder="cpu", threads=threads)
    if p.returncode != 0:
        detail = p.stderr.decode(errors="ignore")[-400:]
        raise RuntimeError("ffmpeg Opus 音频转码失败: %s" % detail)
    if not p.stdout:
        return []
    packets = _ogg_opus_packets(p.stdout)
    if not packets:
        raise RuntimeError("ffmpeg 未输出有效 Opus 音频包")
    return packets


def _wrf_audio_payload(packet: bytes, channels: int) -> bytes:
    """封装原版 WRF event 240/242 的声道分包格式。

    原版样品的每个声道都是独立的 ``u16 length + mono Opus``。双声道录制
    会把同一单声道语音包写两遍；Android native 音频入口在 ``FF FF`` 标志
    后按该长度逐声道取包。直接写裸 Opus 会被首两个 Opus 字节误当成长度。
    """
    if not packet or len(packet) > 0xFFFF:
        raise ValueError("无效的 WRF Opus 包长度: %d" % len(packet))
    framed = struct.pack("<H", len(packet)) + packet
    return framed * (1 if int(channels) == 1 else 2)


def _parse_annexb_nals(es: bytes):
    n = len(es)
    starts = []
    i = 0
    while i < n - 4:
        if es[i:i + 3] == b"\x00\x00\x01":
            starts.append(i); i += 3; continue
        if es[i:i + 4] == b"\x00\x00\x00\x01":
            starts.append(i); i += 4; continue
        i += 1
    out = []
    for idx, s in enumerate(starts):
        hdr = s + (4 if es[s:s + 4] == b"\x00\x00\x00\x01" else 3)
        if hdr >= n:
            continue
        e = starts[idx + 1] if idx + 1 < len(starts) else n
        out.append((s, e, es[hdr] & 0x1F))
    return out


def _split_aus_by_aud(es: bytes):
    nals = _parse_annexb_nals(es)
    if not nals:
        raise RuntimeError("未找到 AnnexB start code")
    aud = [s for (s, e, t) in nals if t == 9]
    if len(aud) < 2:
        # 没有 AUD 就用全部 NAL 边界切（每 NAL 一个 AU，保守可用）
        boundaries = [s for (s, e, t) in nals]
    else:
        boundaries = aud
    aus = []
    for i in range(len(boundaries)):
        s = boundaries[i]
        e = boundaries[i + 1] if i + 1 < len(boundaries) else len(es)
        if e - s > 0:
            aus.append(es[s:e])
    return aus


def _is_idr_au(au: bytes) -> bool:
    return any(t == 5 for (s, e, t) in _parse_annexb_nals(au))


def _strip_aud_nals(au: bytes) -> bytes:
    """去掉仅用于切分的 H.264 AUD NAL（type=9）。

    ffmpeg 导出阶段插入 AUD 是为了可靠地按 access unit 分帧；原版 WRF 的
    227/226 负载通常以 SPS/PPS/IDR 或 slice 开始。播放器的 AV 引擎并不需要
    AUD，移除后保持与原版帧负载一致，同时保留每个 AU 内的 SPS/PPS/SEI/VCL。
    """
    nals = _parse_annexb_nals(au)
    if not nals:
        return au
    stripped = b"".join(au[s:e] for s, e, kind in nals if kind != 9)
    return stripped or au


def _template_opening_blob(path: str) -> bytes:
    """读取前导模板。

    支持两种输入：
    * 原版/样品 ``.wrf``：抽取首个主键到对应的 ``REC_PRIMARY_KEY_STOP``；
    * 已抽出的原始元素流（例如 ``probe_opening.bin``）：直接返回。

    初始化段不携带绝对文件偏移，可安全重定位到新 WRF 的媒体时间轴。
    """
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:4] != b"FRW\x00":
        return raw
    if len(raw) < HEADER_SIZE + MPI_SIZE_32:
        raise ValueError("WRF 模板不足最小头长度")
    hdr = parse_wrf_header(raw[:HEADER_SIZE])
    bit64 = bool(hdr["bit64"])
    value_size = 8 if bit64 else 4
    mpi_size = MPI_SIZE_64 if bit64 else MPI_SIZE_32
    if _rd_u32(raw, HEADER_SIZE) != mpi_size:
        raise ValueError("WRF 模板 MediaPosInfo 长度不匹配")
    msg_pos_off = HEADER_SIZE + 4
    msg_pos = _rd_u64(raw, msg_pos_off) if bit64 else _rd_u32(raw, msg_pos_off)
    msg_len = (_rd_u64(raw, msg_pos_off + value_size) if bit64
               else _rd_u32(raw, msg_pos_off + value_size))
    msg_end = msg_pos + msg_len
    if msg_pos <= 0 or msg_end > len(raw):
        raise ValueError("WRF 模板消息区越界")

    elem_header_len = (8 if bit64 else 4) + 5
    out = bytearray()
    offset = int(msg_pos)
    saw_primary = False
    for _ in range(256):
        if offset + elem_header_len > msg_end:
            break
        if bit64:
            _time_pos, event, content_len = struct.unpack_from("<QBI", raw, offset)
        else:
            _time_pos, event, content_len = struct.unpack_from("<IBI", raw, offset)
        end = offset + elem_header_len + content_len
        if end > msg_end:
            raise ValueError("WRF 模板初始化元素被截断")
        if event in _VIDEO_EVENTS:
            break
        out += raw[offset:end]
        saw_primary = saw_primary or event == REC_PRIMARY_KEY_TICK
        if saw_primary and event == REC_PRIMARY_KEY_STOP:
            return bytes(out)
        offset = end
    if not out:
        raise ValueError("WRF 模板未包含可用初始化元素")
    return bytes(out)


def _template_header_overrides(path: str) -> dict:
    """提取适合继承的模板头字段，不继承时间、尺寸或 64 位布局。"""
    with open(path, "rb") as f:
        raw = f.read(HEADER_SIZE)
    parsed = parse_wrf_header(raw)
    return {
        "version": parsed["version"],
        "attrib": parsed["attrib"] & ~REC_ATTRIB_64BIT_FILE,
        "primary_interval": parsed["primary_interval"],
        "audio_codec": parsed["audio_codec"],
        "audio_sample_rate": parsed["audio_sample_rate"],
        "audio_channels": parsed["audio_channels"],
        "video_codec": parsed["video_codec"],
        "window_count": parsed["window_count"],
        "video_bit_rate": parsed["video_bit_rate"],
    }


def _video_open_close_payload(user_id: int, action: int, user_name: str,
                              role: int = 1, reserved: int = 0) -> bytes:
    """构建 event=14 的 VideoOpenClose 内容。

    原版读取顺序为 ``int userId, int action, VPString name, short role, long``。
    action=2 表示普通视频窗口打开；播放端随后可将 227/226 帧绑定到该用户。
    """
    return (struct.pack("<ii", int(user_id), int(action))
            + _vp_string(str(user_name or ""))
            + struct.pack("<hQ", int(role), int(reserved) & 0xFFFFFFFFFFFFFFFF))


def _native_opening_elements(start_time: int, user_id: int, user_name: str,
                             user_role: int, bit64: bool,
                             desktop_share: bool = False) -> list[bytes]:
    """完全由本模块构造的回放初始化段，不读取样品/模板文件。

    结构与播放器读取顺序相符：主键开始 -> 普通视频窗口打开 -> 主键结束。
    第一条 FrameIndex 指向这一主键，播放器从该位置启动后会先注册视频用户，
    再消费紧随其后的 227/226 H264 帧。
    """
    t = int(start_time) + 1
    return [
        _element(t, REC_PRIMARY_KEY_TICK, b"", bit64=bit64),
        _element(t, REC_VIDEO_OPENCLOSE,
                 _video_open_close_payload(user_id, 5 if desktop_share else 2,
                                           user_name, user_role),
                 bit64=bit64),
        _element(t, REC_PRIMARY_KEY_STOP, b"", bit64=bit64),
    ]


def _native_video_checkpoint(media_time: int, user_id: int, user_name: str,
                             user_role: int, bit64: bool,
                             desktop_share: bool = False) -> list[bytes]:
    """构建一个可独立恢复的视频定位检查点。

    ``FrameIndex.filePos`` 会指向本段的首个 ``REC_PRIMARY_KEY_TICK``。播放器
    从该位置开始读取时，先看到视频用户注册/打开事件，再消费紧随其后的 IDR，
    因此拖动进度条不会依赖文件开头已经执行过的状态。

    这不是从样品复制出来的记录块：三个元素都由公开读取顺序
    ``255 -> 14 -> 254`` 原生编码。
    """
    t = int(media_time)
    return [
        _element(t, REC_PRIMARY_KEY_TICK, b"", bit64=bit64),
        _element(t, REC_VIDEO_OPENCLOSE,
                 _video_open_close_payload(user_id, 5 if desktop_share else 2,
                                           user_name, user_role),
                 bit64=bit64),
        _element(t, REC_PRIMARY_KEY_STOP, b"", bit64=bit64),
    ]


def _relocate_elements(blob: bytes, source_start: int, target_start: int,
                       bit64: bool = False) -> list[bytes]:
    """把已知元素流的媒体时间整体平移到新的 WRF 时间轴。

    ``probe_opening.bin`` 来自原版可播放样品，包含播放器初始化所需的文档/窗口
    状态。它本身不含文件偏移，只有元素时间字段，因此可以安全重定位后插入新流。
    遇到不完整元素直接报错，避免把半截前导段写进输出。
    """
    out: list[bytes] = []
    off = 0
    tsize = 8 if bit64 else 4
    eh = tsize + 5
    while off + eh <= len(blob):
        if bit64:
            media_time, event, content_len = struct.unpack_from("<QBI", blob, off)
        else:
            media_time, event, content_len = struct.unpack_from("<IBI", blob, off)
        end = off + eh + content_len
        if end > len(blob):
            raise ValueError("原版前导段包含截断元素")
        shifted = target_start + (media_time - source_start)
        out.append(_element(shifted, event, blob[off + eh:end], bit64=bit64))
        off = end
    if off != len(blob):
        raise ValueError("原版前导段尾部格式不完整")
    return out


def _opening_elements(start_time: int, user_id: int, user_name: str, user_role: int,
                      enabled: bool, mode: str, template_path: Optional[str],
                      bit64: bool, desktop_share: bool = False) -> list[bytes]:
    """生成视频前导段。默认 native，不依赖外部模板。

    mode=template 是显式的历史兼容模式；模板缺失或无效时退回 native，绝不使
    MP4→WRF 生成依赖样品文件。mode=none 仅适合定位问题时的极简输出。
    """
    if not enabled:
        return [_element(int(start_time) + 1, REC_PRIMARY_KEY_TICK, b"", bit64=bit64)]
    normalized = str(mode or "native").strip().lower()
    if normalized == "template" and template_path and os.path.isfile(template_path) and not bit64:
        try:
            return _relocate_elements(_template_opening_blob(template_path), 100001, start_time + 1)
        except (OSError, ValueError) as exc:
            log.warning("模板初始化段不可用 (%s)，回退原生构建: %s", template_path, exc)
    if normalized == "none":
        return [_element(int(start_time) + 1, REC_PRIMARY_KEY_TICK, b"", bit64=bit64)]
    return _native_opening_elements(start_time, user_id, user_name, user_role, bit64,
                                    desktop_share)


def build_wrf_from_mp4(path: str, mp4_path: str, title: str = "视频回放",
                       teacher: str = "模拟老师", user_id: int = 8088,
                       start_time: Optional[int] = None,
                       ffmpeg: str = "ffmpeg", force_flip: bool = False,
                       with_chat: bool = False,
                       duration_cap_s: Optional[int] = None,
                       version: int = 1503, attrib: int = 0x4947,
                       width: int = 360, height: int = 480,
                       primary_interval_ms: int = 20,
                       primary_interval_s: Optional[int] = None,
                       audio_sample_rate: int = 48000, audio_channels: int = 2,
                       audio_bit_rate: int = 32000,
                       include_audio: bool = True,
                       video_codec: int = 4804688, window_count: int = 2,
                       video_bit_rate: int = 500,
                       scale: bool = True, target_fps: float = 25.0,
                       crf: int = 23, gop_frames: int = 0,
                       video_encoder: str = "cpu", video_threads: int = 0,
                       video_offset_ms: int = 1000,
                       keyframe_event: int = REC_VIDEO_IFRAME2,
                       include_opening: bool = True, opening_mode: str = "native",
                       opening_template_path: Optional[str] = None,
                       include_sample_opening: Optional[bool] = None,
                       sample_opening_path: Optional[str] = None,
                       video_user_role: int = 4,
                       desktop_share: bool = False,
                       header: Optional[Union[dict, WRFHeaderConfig]] = None,
                       bit64: bool = False,
                       progress_callback: Optional[Callable[[str, int], None]] = None) -> dict:
    """用 ffmpeg 把 MP4 转成带真实 H264 帧的 WRF。

    默认布局匹配已验证可播放的原版样品：1503 / 0x4947 / 20s 主键 / OSSP 48kHz
    双通道声道分包 / 360x480 / windowCount=2，事件为 227(IDR EX2) 与 226(EX2)。
    输入带音轨且 ``include_audio=True`` 时，同步写入 event 240 裸 Opus 包。
    默认 ``opening_mode=native`` 由本模块生成视频窗口初始化，不读取任何 WRF
    样品；只有显式 ``opening_mode=template`` 才会读取 opening_template_path。
    ``scale=True`` 时用 libx264 重新编码并固定目标尺寸；以此避免把原 MP4 的
    High profile、过高 level 或旋转元数据带进移动端回放。

    所有头字段都可通过具名参数或 ``header`` 覆盖。
    """
    def report(message: str, percent: int) -> None:
        if progress_callback is not None:
            progress_callback(message, max(0, min(100, int(percent))))

    if keyframe_event not in (REC_VIDEO_IFRAME2, REC_VIDEO_IFRAME3):
        raise ValueError("keyframe_event 仅支持 227(EX2) 或 229(EX3)")
    # Android 原版客户端对桌面共享走独立渲染通道：必须同时给 EX3 帧写入
    # FROMDS 与 FLIP，否则画面会垂直倒置。这里统一处理，CLI/API 调用方
    # 不需要再分别记住传入 force_flip。
    force_flip = bool(force_flip or desktop_share)
    report("分析输入视频", 3)
    probe = _ffmpeg_probe(ffmpeg, mp4_path)
    if probe["width"] <= 0 or probe["height"] <= 0:
        raise RuntimeError("无法解析视频分辨率")
    # WRF 元素时间使用"媒体毫秒时间轴"。原版样品从 100000ms 开始，不能填 Unix 秒；
    # 若旧调用者仍传入 Unix 时间，自动归一到样品基准，录制时钟仅保留在帧头 localTime。
    requested_start = int(start_time if start_time is not None else 100000)
    media_start = requested_start if 0 < requested_start < 10_000_000 else 100000
    recording_epoch_s = int(_time.time()) if requested_start < 10_000_000 else requested_start
    if duration_cap_s:
        probe["duration_ms"] = min(probe["duration_ms"], int(duration_cap_s) * 1000)
    # 原版 WRF 播放器只有 OSSP/Opus 48kHz 的明确分支；其他采样率会被按
    # 不兼容媒体类型处理。原版样品头为双声道，但每个 event 内是两份带 u16
    # 长度的单声道 Opus，而不是一个标准 stereo Opus packet。
    if include_audio:
        if int(audio_sample_rate) != 48000:
            log.warning("WRF Opus 音频固定使用 48000Hz；忽略 audio_sample_rate=%s", audio_sample_rate)
            audio_sample_rate = 48000
        audio_channels = 1 if int(audio_channels) == 1 else 2
        audio_bit_rate = max(6000, min(128000, int(audio_bit_rate)))
    fps = float(target_fps) if scale and target_fps else probe["fps"]
    if fps <= 0:
        fps = 25.0
    frame_w = int(width) if width > 0 else probe["width"]
    frame_h = int(height) if height > 0 else probe["height"]
    # 文件头的 primaryInterval 以秒计。primary_interval_ms 是早期脚本遗留的
    # 错名，仍保留兼容；新调用方应使用语义正确的 primary_interval_s。
    primary_key_interval_s = max(1, int(
        primary_interval_s if primary_interval_s is not None else primary_interval_ms))
    effective_gop = int(gop_frames or max(1, round(fps * primary_key_interval_s)))
    report("准备 FFmpeg 转码", 10)
    # 视频和音频转码互不依赖，先并行启动，充分利用多核；H264 的 AU 不做
    # 人为切段重组，以保持 GOP、IDR 与原版客户端 seek 兼容性。
    audio_future = None
    if include_audio and probe.get("has_audio"):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="wrf-audio") as audio_pool:
            audio_future = audio_pool.submit(
                _ffmpeg_opus_packets, ffmpeg, mp4_path,
                sample_rate=int(audio_sample_rate), bit_rate=int(audio_bit_rate),
                duration_s=duration_cap_s)
            es = _ffmpeg_annexb_with_aud(
                ffmpeg, mp4_path, scale=scale, width=frame_w, height=frame_h, fps=fps,
                crf=crf, gop_frames=effective_gop, duration_s=duration_cap_s,
                encoder=video_encoder, threads=video_threads)
    else:
        es = _ffmpeg_annexb_with_aud(
            ffmpeg, mp4_path, scale=scale, width=frame_w, height=frame_h, fps=fps,
            crf=crf, gop_frames=effective_gop, duration_s=duration_cap_s,
            encoder=video_encoder, threads=video_threads)
    report("FFmpeg 转码完成，拆分视频帧", 62)
    # 原版样品的每个视频访问单元均以 AUD (09 10) 开头。它既是可靠的
    # AU 边界，也是 Android AV 桥识别帧入口的重要兼容细节，必须原样写入。
    aus = _split_aus_by_aud(es)
    if not aus:
        raise RuntimeError("切分 AU 失败（无有效 NAL）")

    # EX3 的扩展标志由原版 WrfPlayerCtrlMgr 读取：FROMDS=1、FLIP=2。
    # 桌面共享帧不带 FLIP 会在 Android 的 DS 渲染通道中上下倒置。
    ext_flags = (1 if desktop_share else 0) | (2 if force_flip else 0)
    use_ex3 = bool(ext_flags) or keyframe_event == REC_VIDEO_IFRAME3
    output_keyframe_event = REC_VIDEO_IFRAME3 if use_ex3 else keyframe_event
    output_frame_event = REC_VIDEO3 if use_ex3 else REC_VIDEO2
    if int(window_count) != 2:
        log.warning("window_count=%s 会进入多视频布局；单路 MP4→WRF 推荐 2",
                    window_count)
    # include_sample_opening/sample_opening_path 是历史脚本兼容别名；默认路径
    # 保持 native，绝不会隐式读取 probe_opening.bin 或任何 .wrf。
    if include_sample_opening is not None:
        include_opening = bool(include_sample_opening)
    if opening_template_path is None:
        opening_template_path = sample_opening_path
    elements = _opening_elements(media_start, user_id, teacher, int(video_user_role),
                                 bool(include_opening), opening_mode,
                                 opening_template_path, bit64, bool(desktop_share))
    report("写入 WRF 初始化段", 70)
    # 首条 FrameIndex 锚定原生初始化段的主键；chatFilePos 指向 FrameIndex 末尾。
    # 后续索引仅在真正的 IDR 处创建，并指向一个完整检查点。
    frame_entries: list = [(media_start + 1, 0, "frame_end")]
    dur_ms = 0
    cap_ms = probe["duration_ms"]
    w, h = frame_w, frame_h
    video_offset_ms = max(1, int(video_offset_ms))
    next_index_at = media_start + primary_key_interval_s * 1000
    last_idr_idx: Optional[int] = None
    for i, au in enumerate(aus):
        t_rel = int(round(i * 1000.0 / fps))
        if cap_ms and t_rel > cap_ms:
            break
        t_abs = media_start + video_offset_ms + t_rel
        dur_ms = t_rel
        idr = _is_idr_au(au)
        # 只在实际 IDR 上建立新的可定位检查点。不能把 FrameIndex 挂在普通帧
        # 前的旧主键：该位置没有可独立解码的 H264 访问单元，拖动会黑屏/跳时。
        checkpoint_idx: Optional[int] = None
        if idr and t_abs >= next_index_at:
            checkpoint_idx = len(elements)
            elements.extend(_native_video_checkpoint(
                t_abs, user_id, teacher, int(video_user_role), bit64,
                bool(desktop_share)))
        # CRecordVideoFrameInfo 的 localTime 是录制墙钟秒，不是媒体毫秒。
        local_time = recording_epoch_s + (t_rel // 1000)
        if idr:
            payload = (_frame_header(w, h, user_id, local_time, ext_flags)
                       if use_ex3
                       else _frame_header(w, h, user_id, local_time)) + au
            elements.append(_element(t_abs, output_keyframe_event, payload, bit64=bit64))
            last_idr_idx = len(elements) - 1
        else:
            payload = (_frame_header(w, h, user_id, local_time, ext_flags)
                       if use_ex3 else _frame_header(w, h, user_id, local_time)) + au
            elements.append(_element(t_abs, output_frame_event, payload, bit64=bit64))
        # FrameIndex 的时间与 filePos 必须指向同一个 IDR 检查点。检查点按
        # GOP 实际落点（而非理想的整秒）写入，保证 seek 后可立即解码。
        if checkpoint_idx is not None:
            frame_entries.append((t_abs, checkpoint_idx, "frame_end"))
            interval = primary_key_interval_s * 1000
            while next_index_at <= t_abs:
                next_index_at += interval
        if i == len(aus) - 1 or i % max(1, len(aus) // 20) == 0:
            report("组装视频帧 %d/%d" % (i + 1, len(aus)), 70 + int((i + 1) * 20 / len(aus)))
    if last_idr_idx is None:
        raise RuntimeError("无视频帧可写入")

    # WRF 的 240/242 内容是“每声道 u16 长度 + 单声道 Opus”。Android 端
    # 再补 AV 包头与 FF FF 标志，随后 native 层按长度拆出各声道。
    audio_packets: list[bytes] = []
    if include_audio and probe.get("has_audio"):
        report("提取并封装 Opus 音频", 91)
        audio_packets = audio_future.result() if audio_future is not None else _ffmpeg_opus_packets(
            ffmpeg, mp4_path, sample_rate=int(audio_sample_rate),
            bit_rate=int(audio_bit_rate), duration_s=duration_cap_s)
        if cap_ms:
            audio_packets = audio_packets[:max(0, (cap_ms // 20) + 1)]
        audio_mute_packets = 0
        for index, packet in enumerate(audio_packets):
            # 原版用 242 承载 Opus 的标准 3 字节静音包，240 承载普通音频。
            event = REC_AUDIO_MUTE if packet == b"\xf8\xff\xfe" else REC_AUDIO
            if event == REC_AUDIO_MUTE:
                audio_mute_packets += 1
            elements.append(_element(media_start + video_offset_ms + index * 20,
                                     event, _wrf_audio_payload(packet, audio_channels),
                                     bit64=bit64))
    elif include_audio:
        audio_mute_packets = 0
        log.info("输入视频不含音轨，生成静音 WRF: %s", mp4_path)
    else:
        audio_mute_packets = 0

    # 演示聊天消息（时间轴中段）。写入前排序，确保元素流始终按媒体时间递增。
    if with_chat:
        t_chat = media_start + video_offset_ms + min(max(3, dur_ms // 2), max(3, dur_ms - 2))
        elements.append(_element(t_chat, REC_CHAT, _chat_element(
            "【模拟回放】%s —— 由模拟后端 ffmpeg 注入生成，共 %d 帧。" % (title, len(elements) // 2),
            teacher, chat_id=2000), bit64=bit64))
    audio_duration_ms = max(0, (len(audio_packets) - 1) * 20)
    end_time = media_start + video_offset_ms + max(dur_ms, audio_duration_ms, 1000)
    elements.append(_element(end_time, REC_FILE_END, b"", bit64=bit64))
    # 不添加一个"结束时间 -> 上一个主键"的伪索引。播放器会将索引时间当作
    # 实际 seek 结果；伪索引会令短视频在末尾出现瞬间播完或跳回的错觉。

    # 同一时间点按稳定顺序维持初始化/主键/视频/结束的语义；_assemble 会据当前
    # 元素顺序解析 FrameIndex 的元素下标，因此只对聊天元素的插入位置做排序。
    if with_chat or audio_packets:
        indexed = list(enumerate(elements))
        indexed.sort(key=lambda it: (struct.unpack_from("<Q" if bit64 else "<I", it[1], 0)[0], it[0]))
        old_to_new = {old: new for new, (old, _element_bytes) in enumerate(indexed)}
        elements = [element_bytes for _old, element_bytes in indexed]
        frame_entries = [(entry[0], old_to_new.get(entry[1], entry[1]), *entry[2:])
                         for entry in frame_entries]

    effective_attrib = int(attrib)
    effective_attrib = (effective_attrib | REC_ATTRIB_VIDEO_DS
                        if desktop_share else effective_attrib & ~REC_ATTRIB_VIDEO_DS)
    effective_attrib = (effective_attrib | REC_ATTRIB_AUDIO
                        if audio_packets else effective_attrib & ~REC_ATTRIB_AUDIO)
    cfg = WRFHeaderConfig(
        version=version, attrib=effective_attrib,
        start_time=media_start, end_time=end_time,
        primary_interval=primary_key_interval_s,
        audio_sample_rate=int(audio_sample_rate),
        audio_channels=int(audio_channels),
        video_codec=int(video_codec),
        video_width=w, video_height=h,
        window_count=int(window_count),
        video_bit_rate=int(video_bit_rate),
    )
    if bit64:
        cfg.attrib |= REC_ATTRIB_64BIT_FILE
    if header:
        cfg = cfg.with_overrides(header)
    header_bytes = build_header(cfg)
    report("写入文件索引", 94)
    info = _assemble(header_bytes, elements, frame_entries, path, bit64=cfg.bit64)

    log.info("wrf video built path=%s size=%d dur=%dms fps=%.2f aus=%d audio=%d w=%dx%d bit64=%s",
             path, info["size"], dur_ms, fps, len(aus), len(audio_packets), w, h, cfg.bit64)
    report("单文件生成完成", 100)
    return {**info, "start_time": media_start, "end_time": end_time,
            "duration_ms": dur_ms, "width": w, "height": h, "fps": fps,
            "video": True, "audio": bool(audio_packets),
            "audio_packets": len(audio_packets), "audio_bit_rate": int(audio_bit_rate),
            "audio_mute_packets": int(audio_mute_packets),
            "desktop_share": bool(desktop_share),
            "header": cfg.to_dict(), "bit64": cfg.bit64}


# ---------------- 自校验 / 元信息 ----------------
def _rd_u32(b, off):
    return struct.unpack_from("<I", b, off)[0]
def _rd_u64(b, off):
    return struct.unpack_from("<Q", b, off)[0]


def verify_wrf(path):
    """结构自检（对齐 WrfRecordReader 读取路径），支持 32/64 位。"""
    with open(path, "rb") as f:
        b = f.read()
    n = len(b)
    header = parse_wrf_header(b[:HEADER_SIZE]) if n >= HEADER_SIZE else {}
    ok, errs = True, []
    def chk(cond, name):
        nonlocal ok
        if not cond:
            ok = False
            errs.append(name)
    chk(n >= HEADER_SIZE + MPI_SIZE_32, "file < 144B")
    chk(_rd_u32(b, 0) == WRF_TAG, "tag != WRF")
    ver = _rd_u32(b, 8)
    chk(1100 <= ver <= 1600, "version out of range")
    attrib = _rd_u32(b, 12)
    chk((attrib & REC_ATTRIB_DOC_MOBILE_USE) != 0, "attrib lacks 2048")
    chk(_rd_u32(b, 28) == AUDIO_CODEC_OSSP, "audioCodec != OSSP")
    bit64 = bool(attrib & REC_ATTRIB_64BIT_FILE)
    mpi_size = MPI_SIZE_64 if bit64 else MPI_SIZE_32
    vsize = 8 if bit64 else 4
    chk(_rd_u32(b, HEADER_SIZE) == mpi_size, "mpi dwSize != %d" % mpi_size)
    sections = {}
    off = HEADER_SIZE + 4
    for name in _MPI_ORDER:
        pos = _rd_u64(b, off) if bit64 else _rd_u32(b, off)
        ln = _rd_u64(b, off + vsize) if bit64 else _rd_u32(b, off + vsize)
        sections[name] = (pos, ln)
        off += vsize * 2
    for name, (pos, ln) in sections.items():
        if ln and (pos + ln > n):
            chk(False, "section %s out of file" % name)
    msg_pos, msg_len = sections["msg"]
    fi_pos, fi_len = sections["frame_index"]
    chk(n >= msg_pos + msg_len, "file shorter than msg region")
    entry = FRAME_INDEX_ENTRY_64 if bit64 else FRAME_INDEX_ENTRY_32
    chk(fi_len % entry == 0, "frame index len not multiple of %d" % entry)
    elements = []
    off = msg_pos
    hdr_len = 13 if bit64 else 9
    audio_frame_errors = 0
    audio_channels = max(1, min(2, int(header.get("audio_channels", 1) or 1)))
    while off + hdr_len <= msg_pos + msg_len:
        t, ev, cl = (struct.unpack_from("<QBI", b, off) if bit64
                     else struct.unpack_from("<IBI", b, off))
        elements.append((t, ev, cl))
        if ev in (REC_AUDIO, REC_AUDIO_MUTE):
            content = b[off + hdr_len:off + hdr_len + cl]
            audio_off = 0
            audio_parts = 0
            while audio_off + 2 <= len(content):
                packet_len = struct.unpack_from("<H", content, audio_off)[0]
                audio_off += 2
                if packet_len <= 0 or audio_off + packet_len > len(content):
                    break
                audio_off += packet_len
                audio_parts += 1
            if audio_off != len(content) or audio_parts != audio_channels:
                audio_frame_errors += 1
        off += hdr_len + cl
    chk(off == msg_pos + msg_len, "stream length mismatch")
    chk(audio_frame_errors == 0,
        "%d audio elements do not use per-channel u16 framing" % audio_frame_errors)
    chk(elements and elements[-1][1] == REC_FILE_END, "stream must end with REC_FILE_END")
    bad_pos = 0
    if fi_len and n >= fi_pos + fi_len:
        for i in range(fi_len // entry):
            fp = (_rd_u64(b, fi_pos + i * entry + vsize) if bit64
                  else _rd_u32(b, fi_pos + i * entry + vsize))
            if not (msg_pos <= fp < msg_pos + msg_len):
                bad_pos += 1
    chk(bad_pos == 0, "%d frame index filePos out-of-range" % bad_pos)
    return {"ok": ok, "errors": errs, "size": n, "bit64": bit64,
            "elements": elements, "sections": sections,
            "msg_pos": msg_pos, "msg_len": msg_len,
            "frame_pos": fi_pos, "frame_len": fi_len}


def verify_native_video_checkpoints(path: str) -> dict:
    """校验本生成器输出的无模板视频检查点语义。

    ``verify_wrf`` 负责容器层（头、区段、长度、索引偏移）。本函数额外保证每
    一个 FrameIndex 都指向由生成器写入的
    ``255 -> 14(视频打开) -> 254 -> 227(IDR)`` 恢复路径。这样用户拖动进度条时，
    客户端不会从无法解码的普通 H264 帧或遗失视频用户状态的位置开始。

    该校验特意面向 *native* 生成模式；它不要求外部 WRF 模板，也不试图约束
    历史录制文件的更复杂状态块。
    """
    base = verify_wrf(path)
    errors = list(base["errors"])
    if not base["ok"]:
        return {"ok": False, "errors": errors, "checkpoints": []}

    with open(path, "rb") as f:
        raw = f.read()
    bit64 = bool(base["bit64"])
    time_fmt = "<QBI" if bit64 else "<IBI"
    element_header_len = 13 if bit64 else 9
    frame_entry_len = FRAME_INDEX_ENTRY_64 if bit64 else FRAME_INDEX_ENTRY_32
    value_len = 8 if bit64 else 4
    unpack_value = _rd_u64 if bit64 else _rd_u32

    msg_pos, msg_len = base["sections"]["msg"]
    msg_end = msg_pos + msg_len
    by_offset: dict[int, tuple[int, int, int, int]] = {}
    off = msg_pos
    while off < msg_end:
        t, ev, content_len = struct.unpack_from(time_fmt, raw, off)
        by_offset[off] = (int(t), int(ev), int(content_len), off + element_header_len)
        off += element_header_len + content_len

    fi_pos, fi_len = base["sections"]["frame_index"]
    checkpoints = []
    previous_time = -1
    for i in range(fi_len // frame_entry_len):
        entry_off = fi_pos + i * frame_entry_len
        index_time = unpack_value(raw, entry_off)
        file_pos = unpack_value(raw, entry_off + value_len)
        item = {"index": i, "time": int(index_time), "file_pos": int(file_pos)}
        if index_time < previous_time:
            errors.append("FrameIndex[%d] time is not monotonic" % i)
        previous_time = index_time
        current = by_offset.get(file_pos)
        if current is None:
            errors.append("FrameIndex[%d] does not point to an element" % i)
            checkpoints.append(item)
            continue
        t, event, _length, content_pos = current
        item["event"] = event
        if event != REC_PRIMARY_KEY_TICK:
            errors.append("FrameIndex[%d] does not point to REC_PRIMARY_KEY_TICK" % i)
            checkpoints.append(item)
            continue

        # 原生检查点具有确定的前三个元素；这三项全由本模块编码。
        next_off = content_pos
        open_event = by_offset.get(next_off)
        if open_event is None or open_event[1] != REC_VIDEO_OPENCLOSE:
            errors.append("FrameIndex[%d] lacks native video-open event" % i)
            checkpoints.append(item)
            continue
        stop_off = open_event[3] + open_event[2]
        stop_event = by_offset.get(stop_off)
        if stop_event is None or stop_event[1] != REC_PRIMARY_KEY_STOP:
            errors.append("FrameIndex[%d] lacks REC_PRIMARY_KEY_STOP" % i)
            checkpoints.append(item)
            continue

        # 初始检查点与第一帧之间容许时间差，但字节流中下一条视频帧必须是 IDR。
        scan = stop_event[3] + stop_event[2]
        first_video = None
        while scan < msg_end:
            probe = by_offset.get(scan)
            if probe is None:
                break
            if probe[1] in _VIDEO_EVENTS:
                first_video = probe
                break
            scan = probe[3] + probe[2]
        if first_video is None or first_video[1] not in (REC_VIDEO_IFRAME, REC_VIDEO_IFRAME2, REC_VIDEO_IFRAME3):
            errors.append("FrameIndex[%d] is not followed by an IDR video event" % i)
        else:
            item["idr_time"] = first_video[0]
            item["idr_event"] = first_video[1]
        checkpoints.append(item)

    return {"ok": not errors, "errors": errors, "checkpoints": checkpoints}


def wrf_meta(path):
    """读取头部字段（供 webui/日志展示；保留旧 key 兼容既有调用）。"""
    with open(path, "rb") as f:
        b = f.read(HEADER_SIZE)
    if len(b) < HEADER_SIZE or _rd_u32(b, 0) != WRF_TAG:
        return {}
    h = parse_wrf_header(b)
    return {"version": h["version"], "attrib": h["attrib"],
            "start_time": h["start_time"], "end_time": h["end_time"],
            "interval_ms": h["primary_interval"], "audio_codec": h["audio_codec"],
            "sample_rate": h["audio_sample_rate"], "channels": h["audio_channels"],
            "video_codec": h["video_codec"],
            "window_count": h["window_count"], "bitrate": h["video_bit_rate"],
            "width": h["video_width"], "height": h["video_height"],
            "deleted_header_times": h["deleted_header_times"],
            "deleted_tail_times": h["deleted_tail_times"], "bit64": h["bit64"]}

# ---------------- CLI ----------------
def _parse_set(pairs):
    out = {}
    for kv in pairs or []:
        if "=" not in kv:
            raise SystemExit("--set 需要 key=value 形式: %s" % kv)
        k, v = kv.split("=", 1)
        out[k.strip()] = int(v.strip())
    return out


def _cli():
    import argparse, tempfile, json
    ap = argparse.ArgumentParser(prog="wrf_gen", description="WRF 生成器（全字段可改文件头）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="生成演示 WRF（无视频帧）")
    d.add_argument("--out", default=os.path.join(tempfile.gettempdir(), "demo_0001.wrf"))
    d.add_argument("--title", default="模拟课堂 第1讲")
    d.add_argument("--teacher", default="赵老师")
    d.add_argument("--duration", type=int, default=120)
    d.add_argument("--width", type=int, default=640)
    d.add_argument("--height", type=int, default=360)
    d.add_argument("--primary-interval", type=int, default=5)
    d.add_argument("--chats", type=int, default=2)
    d.add_argument("--no-chat", action="store_true")
    d.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="覆盖任意头字段（如 version=1200 attrib=2052 window_count=2）")
    d.add_argument("--bit64", action="store_true", help="生成 64 位文件（attrib 加 131072）")

    v = sub.add_parser("video", help="把 MP4 原生构建成带真实 H264 帧的 WRF（默认不依赖模板）")
    v.add_argument("--input", required=True)
    v.add_argument("--out", default=None)
    v.add_argument("--ffmpeg", default="ffmpeg")
    v.add_argument("--title", default="视频回放")
    v.add_argument("--teacher", default="模拟老师")
    v.add_argument("--user-id", type=int, default=8088)
    v.add_argument("--user-role", type=int, default=1, help="回放视频用户角色（默认 1）")
    v.add_argument("--duration-cap", type=int, default=0)
    v.add_argument("--flip", action="store_true")
    v.add_argument("--desktop-share", action="store_true",
                   help="写入桌面共享标志与 action=5，使用客户端桌面共享渲染通道")
    v.add_argument("--no-chat", action="store_true")
    v.add_argument("--width", type=int, default=360, help="输出画布宽（默认 360）")
    v.add_argument("--height", type=int, default=480, help="输出画布高（默认 480）")
    v.add_argument("--fps", type=float, default=25.0, help="重编码帧率（默认 25）")
    v.add_argument("--crf", type=int, default=23, help="x264 CRF（默认 23）")
    v.add_argument("--primary-interval", type=int, default=20,
                   help="IDR/FrameIndex 间隔，秒（默认 20）")
    v.add_argument("--gop-frames", type=int, default=0,
                   help="GOP 帧数；0=帧率×主键间隔")
    v.add_argument("--no-scale", action="store_true",
                   help="直接拷贝输入 H264，不重新编码/缩放（输入须为兼容 H264）")
    v.add_argument("--opening-mode", choices=("native", "template", "none"),
                   default="native",
                   help="初始化段模式；native 默认且不读取任何样品")
    v.add_argument("--opening-template", default=None,
                   help="仅 opening-mode=template 时使用的兼容模板 WRF/元素流")
    v.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    v.add_argument("--bit64", action="store_true")

    i = sub.add_parser("info", help="解析并自检一个 WRF 文件")
    i.add_argument("file")

    args = ap.parse_args()
    if args.cmd == "demo":
        info = build_wrf(args.out, title=args.title, teacher=args.teacher,
                         duration_s=args.duration, width=args.width, height=args.height,
                         primary_interval=args.primary_interval, extra_chats=args.chats,
                         with_chat=not args.no_chat, header=_parse_set(args.set),
                         bit64=args.bit64)
    elif args.cmd == "video":
        out = args.out or os.path.join(os.path.dirname(args.input),
                                       os.path.splitext(os.path.basename(args.input))[0] + "_out.wrf")
        info = build_wrf_from_mp4(out, args.input, title=args.title, teacher=args.teacher,
                                  user_id=args.user_id, ffmpeg=args.ffmpeg,
                                  force_flip=args.flip, with_chat=not args.no_chat,
                                  duration_cap_s=args.duration_cap or None,
                                  width=args.width, height=args.height,
                                  scale=not args.no_scale, target_fps=args.fps,
                                  crf=args.crf, gop_frames=args.gop_frames,
                                  primary_interval_s=args.primary_interval,
                                  opening_mode=args.opening_mode,
                                  opening_template_path=args.opening_template,
                                  video_user_role=args.user_role,
                                  desktop_share=args.desktop_share,
                                  header=_parse_set(args.set), bit64=args.bit64)
    else:
        with open(args.file, "rb") as f:
            b = f.read(HEADER_SIZE)
        print(json.dumps(parse_wrf_header(b), ensure_ascii=False, indent=2))
        print(json.dumps(verify_wrf(args.file), ensure_ascii=False, indent=2)[:1200])
        return
    print("built:", info["path"])
    print("size:", info["size"], "| bit64:", info.get("bit64"), "| header:", json.dumps(info["header"], ensure_ascii=False))
    res = verify_wrf(info["path"])
    print("verify:", res["ok"], res["errors"], "| elems:", len(res["elements"]), "| last:", res["elements"][-1])
    if args.cmd == "video":
        checkpoints = verify_native_video_checkpoints(info["path"])
        print("native-checkpoints:", checkpoints["ok"], checkpoints["errors"],
              "| entries:", checkpoints["checkpoints"])


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    _cli()
