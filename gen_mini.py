import sys, os, struct
sys.path.insert(0, r"C:\Users\wang\Documents\Codex\2026-08-15\h-wxbvscode\outputs\sim_vizpower_backend")
from backend.wrf_gen import build_header, _p32

SRC = r"C:\Users\wang\Documents\Codex\2026-08-15\h-wxbvscode\outputs\sim_vizpower_backend\replay_files\原版样品replay_0000.wrf"
RDIR = r"C:\Users\wang\Documents\Codex\2026-08-15\h-wxbvscode\outputs\sim_vizpower_backend\replay_files"
b = open(SRC, "rb").read()
def u32(o): return struct.unpack_from("<I", b, o)[0]

mpi_names = ["MsgFilePos","MsgDataLen","DocImgIndexFilePos","DocImgIndexDataLen","FrameIndexFilePos","FrameIndexDataLen",
             "DocImgFilePos","DocImgDataLen","ChatFilePos","ChatDataLen","DescribFilePos","DescribDataLen",
             "ImgFilePos","ImgDataLen","VmgFilePos","VmgDataLen","DocImgIndexFilePosMobile","DocImgIndexDataLenMobile",
             "DocImgFilePosMobile","DocImgDataLenMobile"]
mpi = {}
off = 60 + 4
for name in mpi_names:
    mpi[name] = u32(off); off += 4

msg_pos, msg_len = mpi["MsgFilePos"], mpi["MsgDataLen"]

def make_mini(cap_bytes, out):
    stream_raw = b[msg_pos:msg_pos+cap_bytes]
    elems = []
    p = 0
    while True:
        if p + 9 > len(stream_raw):
            break
        t, ev, ln = struct.unpack_from("<IBI", stream_raw, p)
        if p + 9 + ln > len(stream_raw):
            break  # 最后一个元素被 cap 截断，丢弃
        elems.append((t, ev, ln, msg_pos + p))
        p += 9 + ln
    stream = stream_raw[:p]
    last_time = elems[-1][0]
    anchors = [e for e in elems if e[1] in (255, 244)]
    step = max(1, len(anchors)//8)
    anchors = anchors[::step][:8] if anchors else [elems[0]]
    entries = [(t, offmsg) for (t, ev, ln, offmsg) in anchors]
    header_bytes = build_header({
        "version": 1503, "attrib": 0x4947,
        "start_time": u32(16), "end_time": last_time,
        "primary_interval": 20,
        "audio_sample_rate": 48000, "audio_channels": 2,
        "video_codec": 4804688, "window_count": 3,
        "video_width": 360, "video_height": 480,
        "deleted_header_times": 0, "deleted_tail_times": 1217000,
    })
    dfs = msg_pos + len(stream)
    frame_len = len(entries) * 44
    chat_pos = dfs + frame_len
    frame_blob = b"".join(_p32(t) + _p32(fp) + (b"\x00"*32) + _p32(chat_pos) for (t, fp) in entries)
    pairs = [(msg_pos, len(stream)), (0, 0), (dfs, frame_len)] + [(0, 0)] * 7
    mpi_new = _p32(84) + b"".join(_p32(a) + _p32(b2) for (a, b2) in pairs)
    assert len(mpi_new) == 84 and pairs[2][0] == dfs
    body = header_bytes + mpi_new + stream + frame_blob
    open(os.path.join(RDIR, out), "wb").write(body)
    print(f"{out}: {len(body)}B elems={len(elems)} anchors={len(entries)} end={last_time}")

make_mini(65536, "replay_0001.wrf")
make_mini(8192,  "replay_0002.wrf")
make_mini(1024,  "replay_0003.wrf")
