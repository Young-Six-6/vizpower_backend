import sys, os
sys.path.insert(0, r"C:\Users\wang\Documents\Codex\2026-08-15\h-wxbvscode\outputs\sim_vizpower_backend")
from backend import wrf_gen
ffmpeg = r"C:\Users\wang\AppData\Local\meetily\ffmpeg.exe"
mp4 = r"C:\Users\wang\Desktop\图吧工具箱202406\新手指引\查看内存品牌.mp4"
out = os.path.join("replay_files", "_test_conv.wrf")
info = wrf_gen.build_wrf_from_mp4(out, mp4, title="转换测试", teacher="测试", user_id=8088, start_time=100000, ffmpeg=ffmpeg, force_flip=False)
print("built:", info["path"], "size=", info["size"], "elems=", info["elements"], "frames=", info.get("frames"))
res = wrf_gen.verify_wrf(out)
print("verify ok=", res["ok"], "errors=", (res.get("errors") or [])[:5])
print("msg_len=", info.get("msg_len"), "frame_pos=", info.get("frame_pos"))
print("header:", {k: info["header"].get(k) for k in ("version","attrib","start_time","end_time","primary_interval","video_width","video_height","window_count")})
