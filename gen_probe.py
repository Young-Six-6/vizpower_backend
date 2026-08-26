"""gen_probe.py — 混合真原版结构 vs 我们生成结构的二分探针。"""
import sys, os, struct
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from backend import wrf_gen
from backend.wrf_gen import (_element, _assemble, build_header, WRFHeaderConfig,
                             REC_PRIMARY_KEY_TICK, REC_PRIMARY_KEY_STOP,
                             REC_VIDEO_OPENCLOSE, REC_FILE_END, REC_ATTRIB_64BIT_FILE)

BASE = os.path.dirname(os.path.abspath(__file__))
RDIR = os.path.join(BASE, "replay_files")
OPENING = open(os.path.join(BASE, "probe_opening.bin"), "rb").read()

# 原版头部参数
def orig_header(end_time=100030):
    cfg = WRFHeaderConfig(
        file_tag=5722694, dw_size=60,
        version=1503,
        attrib=0x4947,                 # AUDIO|DOC|VIDEO_NORMAL|CHAT|IFRAME|NEWDS|SECTION|FASTTEST|MOBILE
        start_time=100000, end_time=end_time,
        primary_interval=20,
        audio_codec=1330664787,
        audio_sample_rate=48000, audio_channels=2,
        video_codec=4804688,           # 原版 "PPI"
        window_count=3, video_bit_rate=500, video_width=360, video_height=480,
        deleted_header_times=0, deleted_tail_times=0,
    )
    return build_header(cfg)

VIDEO14_PAYLOAD = (b"\x00\x00\x00\x00\x04\x00\x00\x00" + b"\x00" * 14)  # 仿原版 ev=14 len=22

def build(tag, elements, frame_times, end_time, out):
    header = orig_header(end_time)
    msg_start = len(header) + wrf_gen.MPI_SIZE_32
    msg_blob = b"".join(elements)
    msg_len = len(msg_blob)
    frame_len = len(frame_times) * wrf_gen.FRAME_INDEX_ENTRY_32
    chat_pos = msg_start + msg_len + frame_len   # = FrameIndex 结束偏移（原版同语义）
    # 元素 offs
    offs, cur = [], msg_start
    for el in elements:
        offs.append(cur); cur += len(el)
    frame_entries = [(t, offs[i], chat_pos) for t, i in frame_times]
    info = _assemble(header, elements, frame_entries, out, bit64=False)
    return info

# ---- probe A: 原版头 + 最小元素流 ----
elemsA = [
    _element(100001, REC_PRIMARY_KEY_TICK),
    _element(100001, REC_VIDEO_OPENCLOSE, VIDEO14_PAYLOAD),
    _element(100001, REC_PRIMARY_KEY_STOP),
    _element(100030, REC_FILE_END),
]
infoA = build("A", elemsA, [(100001, 0)], 100030, os.path.join(RDIR, "replay_0001.wrf"))
print("probe A ->", os.path.join(RDIR, "replay_0001.wrf"), infoA["size"], "elems:", len(elemsA))

# ---- probe B: 原版头 + 原版开场10元素 + FILE_END ----
elemsB = [OPENING, _element(100030, REC_FILE_END)]
infoB = build("B", elemsB, [(100001, 0)], 100030, os.path.join(RDIR, "replay_0002.wrf"))
print("probe B ->", os.path.join(RDIR, "replay_0002.wrf"), infoB["size"], "opening bytes:", len(OPENING))
