"""密码认证自测：SM4 实现 + pwd2/pwd3 算法 + authenticate 各模式 + HTTP 登录成败。

运行： PYTHONPATH=. python tests/test_auth.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import auth                                   # noqa: E402
from backend.scenario import Scenario, load_config         # noqa: E402
from backend.server import SimContext                      # noqa: E402
from backend.web import WebState, start_web_thread         # noqa: E402

PASS = 0


def check(cond: bool, name: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}")
        raise SystemExit(1)


# ---- SM4：官方标准向量 + gmssl 独立实现交叉值 ----
KEY = b"ZDSoft_Winupon01"


def test_sm4() -> None:
    vkey = bytes.fromhex("0123456789abcdeffedcba9876543210")
    vpt = bytes.fromhex("0123456789abcdeffedcba9876543210")
    ctx = auth.sm4_encrypt_cbc(vkey, vpt)
    # CBC 首块即 ECB 单块密文（标准向量）
    check(ctx[:16].hex() == "681edf34d206965e86b3e94f536e4246",
          "SM4 标准向量：0123..3210 -> 681edf34d206965e86b3e94f536e4246")
    check(auth.sm4_decrypt_cbc(vkey, ctx) == vpt, "SM4 解密往返一致")
    data = b"1786854065_123456"
    ct = auth.sm4_encrypt_cbc(KEY, data)
    check(ct.hex() == "ad0d704e76be81560c6d159d955147f81246d78935d14d084060c925d4747bf0",
          "SM4/CBC gmssl 交叉值：ZDSoft_Winupon01 | 1786854065_123456")
    check(auth.sm4_decrypt_cbc(KEY, ct) == data, "SM4/CBC 解密往返")
    cn = "中文密码_测试".encode("utf-8")
    check(auth.sm4_decrypt_cbc(KEY, auth.sm4_encrypt_cbc(KEY, cn)) == cn,
          "SM4 UTF-8 中文往返")


def test_pwd2() -> None:
    salt = "1786854065"
    got = auth.compute_pwd2("qq", "123456", salt, "Plain")
    check(got == "7b70558cb3ba6468b2d7e9169a7b1ae7",
          "pwd2 Plain 硬编码值对齐 Java 算法（uid=qq pwd=123456 salt=1786854065）")
    # 独立重算（与实现无关的 hashlib 直算）
    md5p = hashlib.md5(b"123456").hexdigest()
    expect = hashlib.md5(("qq" + md5p + salt + "WINUPON").encode("utf-8")).hexdigest()
    check(got == expect, "pwd2 Plain 与独立 hashlib 链一致")
    got_md5 = auth.compute_pwd2("qq", "123456", salt, "MD5")
    expect_md5 = hashlib.md5(("qq" + "123456" + salt + "WINUPON").encode("utf-8")).hexdigest()
    check(got_md5 == expect_md5 and got_md5 != got, "pwd2 MD5 模式（明文直接入链）")


def test_pwd3() -> None:
    salt = "1786854065"
    p3 = auth.encrypt_pwd3("123456", salt)
    check(p3 == "ad0d704e76be81560c6d159d955147f81246d78935d14d084060c925d4747bf0",
          "pwd3 构造与 gmssl 交叉值一致")
    check(auth.decrypt_pwd3(p3) == "1786854065_123456", "pwd3 解密回明文 salt_密码")
    check(auth.decrypt_pwd3("00" * 32) is None, "坏 pwd3 拒绝")
    check(auth.decrypt_pwd3("zz") is None, "非 hex pwd3 拒绝")


def make_cfg(tmp: str) -> dict:
    cfg = load_config(overrides_path=os.path.join(tmp, "settings_overrides.json"))
    cfg["rooms"] = {"count": 2, "meeting_ids": [55, 56], "base_meeting_id": 55,
                    "auto_create": True, "overflow": "reuse_first"}
    cfg["replay"] = {"enabled": False, "count": 0, "dir": os.path.join(tmp, "replays")}
    cfg["server"] = dict(cfg["server"]); cfg["server"]["public_server_ip"] = "192.168.3.3"
    cfg["weblogin"] = dict(cfg.get("weblogin", {}) or {})
    cfg["weblogin"].update({"user_name": "测试张三", "charset": "utf-8"})
    return cfg


def test_authenticate_modes() -> None:
    salt = "1786854065"
    p2 = auth.compute_pwd2("qq", "123456", salt, "Plain")
    p3 = auth.encrypt_pwd3("123456", salt)

    cfg_any = {"auth": {"enabled": True, "mode": "any"}}
    check(auth.authenticate(cfg_any, "nobody", "", "", "")["ok"], "any 模式全放行")

    cfg_p2 = {"auth": {"enabled": True, "mode": "pwd2", "users": {"qq": "123456"}}}
    check(auth.authenticate(cfg_p2, "qq", p2, "", salt)["ok"], "pwd2 正确密码放行")
    bad = auth.authenticate(cfg_p2, "qq", "a" * 32, "", salt)
    check(not bad["ok"] and bad["message"] == "用户名或密码错误", "pwd2 错误密码拒绝")
    noc = auth.authenticate(cfg_p2, "ghost", "", "", salt)
    check(not noc["ok"] and noc["message"] == "账号未配置",
          "pwd2 未知 uid 且无默认密码 -> 账号未配置")

    cfg_def = {"auth": {"enabled": True, "mode": "pwd2", "default_password": "123456"}}
    p2_any = auth.compute_pwd2("anyuser", "123456", salt, "Plain")
    check(auth.authenticate(cfg_def, "anyuser", p2_any, "", salt)["ok"],
          "pwd2 未配置 uid 使用默认密码放行")

    cfg_p3 = {"auth": {"enabled": True, "mode": "pwd3", "users": {"qq": "123456"}}}
    check(auth.authenticate(cfg_p3, "qq", "", p3, salt)["ok"], "pwd3 解密匹配放行")
    bad3 = auth.authenticate(cfg_p3, "qq", "", p3, "1999999999")
    check(not bad3["ok"], "pwd3 salt 不一致拒绝")

    cfg_wl = {"auth": {"enabled": True, "mode": "pwd2", "whitelist_only": True,
                        "users": {"qq": "123456"}, "default_password": "123456"}}
    check(auth.authenticate(cfg_wl, "qq", p2, "", salt)["ok"], "白名单内账号正常放行")
    wl_bad = auth.authenticate(cfg_wl, "ghost", p2, "", salt)
    check(not wl_bad["ok"] and wl_bad["message"] == "账号未注册，请先在设置页登记后重试",
          "白名单外账号拒绝（即使默认密码相同）")

    # 角色 / webuid 映射（服务端入会区分教师/学生的基础）
    rc_cfg = {"auth": {"users": {"qq": "123456", "teacher01": "123456"},
                       "roles": {"teacher01": "teacher"}}}
    check(auth.registered_webuids(rc_cfg) == {"qq": 8088, "teacher01": 8089},
          "注册用户 webuid 自动 8088+i（确定性）")
    check(auth.webuid_role_map(rc_cfg) == {8088: 2, 8089: 1},
          "webuid -> role：qq=学生(2) teacher01=老师(1)")
    check(auth.resolve_role_for_webuid(rc_cfg, 8089, 2) == 1, "教师 webuid 覆盖客户端 role=1")
    check(auth.resolve_role_for_webuid(rc_cfg, 8088, 2) == 2, "学生 webuid 保持 role=2")
    check(auth.resolve_role_for_webuid(rc_cfg, 7777, 2) == 2, "未注册 webuid 保留客户端 role")
    check(auth.resolve_role_for_webuid(rc_cfg, 8089, 1) == 1, "教师 webuid 覆盖为教师后仍为 1")
    check(auth.user_role(rc_cfg, "teacher01") == "teacher" and
          auth.user_role(rc_cfg, "qq") is None, "user_role 判教师")
    names_cfg = {"auth": {"display_names": {"qq": "王小明"}}}
    check(auth.display_name(names_cfg, "qq") == "王小明" and
          auth.display_name(names_cfg, "missing", "调试学生") == "missing" and
          auth.display_name(names_cfg, "", "调试学生") == "调试学生",
          "学生名单姓名优先，未登记账号与兼容默认值回退")

    cfg_p3reg = {"auth": {"enabled": True, "mode": "pwd3", "auto_register": True,
                          "users": {}}}
    r = auth.authenticate(cfg_p3reg, "newbie", "", p3, salt)
    check(r["ok"] and cfg_p3reg["auth"]["users"].get("newbie") == "123456",
          "pwd3 未知账号 auto_register 放行并记录")

    cfg_strict = {"auth": {"enabled": True, "mode": "strict", "users": {"qq": "123456"}}}
    check(auth.authenticate(cfg_strict, "qq", p2, p3, salt)["ok"], "strict 双验放行")
    check(not auth.authenticate(cfg_strict, "qq", "a" * 32, p3, salt)["ok"], "strict pwd2 错拒绝")
    check(not auth.authenticate(cfg_strict, "qq", p2, "", salt)["ok"], "strict 缺 pwd3 拒绝")


def test_http_e2e() -> None:
    tmp = tempfile.mkdtemp(prefix="simvz_auth_")
    cfg = make_cfg(tmp)
    salt = "1786854065"
    p2 = auth.compute_pwd2("qq", "123456", salt, "Plain")
    p3 = auth.encrypt_pwd3("123456", salt)
    cfg["auth"] = {"enabled": True, "mode": "pwd2", "encode_type": "Plain",
                   "users": {"qq": "123456", "teacher01": "123456"},
                   "roles": {"teacher01": "teacher"}, "default_password": "123456"}

    scenario = Scenario.from_config(cfg)
    ctx = SimContext(sessions={}, handlers={}, cfg=cfg, scenario=scenario)
    ov_file = os.path.join(tmp, "settings_overrides.json")
    state = WebState(cfg, ctx_getter=lambda: ctx, overrides_path=ov_file)
    web = start_web_thread(state, "127.0.0.1", 0)
    port = web.server_address[1]

    def http_get(path: str):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            # App-compatible courseList.action is intentionally served as GBK.
            charset = resp.headers.get_content_charset() or "gbk"
            return resp.status, resp.read().decode(charset, "replace")

    url = ("/courseList.action?uid=qq&pwd2=%s&pwd3=%s&salt=%s"
           "&needReplayInfo=LoginAndCourseList") % (p2, p3, salt)
    st, body = http_get(url)
    check(st == 200 and "[result]" in body and "resultend=1" in body and "MeetId=55" in body,
          "HTTP 正确凭据 -> 200 + 成功 INI（含课程列表）")
    check("[error]" not in body, "正确凭据无 [error] 段")

    bad_url = ("/courseList.action?uid=qq&pwd2=%s&salt=%s"
               "&needReplayInfo=LoginAndCourseList") % ("f" * 32, salt)
    st2, body2 = http_get(bad_url)
    check(st2 == 200 and "[error]" in body2 and "用户名或密码错误" in body2 and "MeetId" not in body2,
          "HTTP 错误密码 -> [error] 用户名或密码错误 且无课程列表")

    no_cred_url = "/courseList.action?uid=ghost&salt=%s&needReplayInfo=LoginAndCourseList" % salt
    st3, body3 = http_get(no_cred_url)
    check(st3 == 200 and "[error]" in body3 and "用户名或密码错误" in body3 and "MeetId" not in body3,
          "HTTP 未知账号无凭据 -> 按默认密码验签拒绝（[error] 无课程）")

    # 教师/学生 INI：教师 listenType=-2 且 userId=8089；学生 listenType=0/8088
    tea_url = ("/courseList.action?uid=teacher01&pwd2=%s&salt=%s"
               "&needReplayInfo=LoginAndCourseList") % (
        auth.compute_pwd2("teacher01", "123456", salt, "Plain"), salt)
    stu_url = ("/courseList.action?uid=qq&pwd2=%s&salt=%s"
               "&needReplayInfo=LoginAndCourseList") % (p2, salt)
    st_t, body_t = http_get(tea_url)
    st_s, body_s = http_get(stu_url)
    check(st_t == 200 and "[error]" not in body_t and "listenType=-2" in body_t
          and "userId=8089" in body_t, "教师登录 INI：listenType=-2 + userId=8089")
    check(st_s == 200 and "listenType=0" in body_s and "userId=8088" in body_s,
          "学生登录 INI：listenType=0 + userId=8088")

    # POST /api/settings 白名单含 auth 段
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/settings",
        data=json.dumps({"auth": {"mode": "any", "users": {"qq": "123456"}}}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        api = json.loads(resp.read().decode("utf-8"))
    check(api.get("ok") is True and api.get("cfg", {}).get("auth", {}).get("mode") == "any",
          "POST /api/settings 可保存 auth 段（白名单已含）")

    # 设置页可达：新 Vue SPA（webgui-dist，密码认证为独立页面）或旧内置单页兜底（含认证控件 id）
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/settings", timeout=5) as rs:
        html = rs.read().decode("utf-8", "replace")
    check(('<div id="app">' in html) or ("au_mode" in html and "au_users" in html and "au_auto" in html),
          "/settings 页面为图形管理台（认证配置独立成一页）")

    web.shutdown()


def main() -> None:
    print("[SM4 密码学实现]")
    test_sm4()
    print("[pwd2 链]")
    test_pwd2()
    print("[pwd3 链]")
    test_pwd3()
    print("[authenticate 模式]")
    test_authenticate_modes()
    print("[HTTP E2E]")
    test_http_e2e()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    main()
