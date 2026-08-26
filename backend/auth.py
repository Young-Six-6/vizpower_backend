"""密码认证模块：按原版 App VPWebLoginMgr.createURL() 的算法做服务端校验。

原版算法（Java 源码 vizpower/weblogin/VPWebLoginMgr.java 2049-2070 行）：
    salt   = Unix 秒时间戳字符串（客户端生成，随请求明文发送）
    Plain 模式（App 默认，passwordEncodeType 为空或 Plain）：
        pwd_md5 = md5(明文密码) 小写
        pwd2    = md5(uid + pwd_md5 + salt + "WINUPON") 小写
        pwd3    = hex(SM4/CBC/PKCS5Padding(
                      key = "ZDSoft_Winupon01", iv = 0x00*16,
                      data = salt + "_" + 明文密码)) 小写
    MD5 模式（passwordEncodeType=MD5）：
        pwd2    = md5(uid + 明文密码 + salt + "WINUPON") 小写

字符串字节编码：Java String.getBytes()（Android 平台默认 UTF-8）。

服务器怎么确认密码（原版同理）：
    1) 按 uid 查已存密码，用同一公式重算 pwd2 比对 → 主校验；
    2) pwd3 用内嵌在 App 里的静态密钥 SM4_KEY_VP 可解出明文
       （salt + "_" + 明文密码），交叉校验 salt 一致性并复核密码；
    3) 校验失败返回 [result] result=1 resultend=1 + [error] message=…，
       原版 App checkINIData()（2203-2224 行）据此显示“用户名或密码错误”。

配置段（sim_config.json 的 "auth"）：
    enabled          总开关（false=不校验）
    mode             any | pwd2 | pwd3 | strict   （代码默认 any，配置里显式开）
    encode_type      Plain | MD5（客户端哈希方式，Plain 是原版默认）
    default_password 未在 users 表中命中时使用的密码；空串=未命中直接拒绝
    users            {uid: 明文密码} 表（支持 "md5:<hex>" 存预哈希）
    auto_register    pwd3/strict 模式下，未知 uid 但 pwd3 可解且 salt 一致时
                     接受并自动记录明文密码（模拟原版按 pwd3 认人）
"""
from __future__ import annotations

import hashlib
import logging

log = logging.getLogger("vizpower.auth")

SM4_KEY_VP = "ZDSoft_Winupon01"          # 原版 App SM4Utils.SM4_KEY_VP（内嵌静态密钥）
SM4_IV = bytes(16)                        # SM4/CBC 零 IV（原版 generateCBCCipher）
WINUPON_TAG = "WINUPON"                   # pwd2 链尾巴

AUTH_DEFAULTS: dict = {
    "enabled": True,
    "mode": "any",                         # 代码默认不校验；sim_config.json 显式配 pwd2
    "encode_type": "Plain",
    "default_password": "",
    "users": {},                           # {uid: 明文密码}（或 "md5:<hex>"）
    "display_names": {},                   # {uid: 姓名}；Web 登录/成员展示统一从账号名单读取
    "whitelist_only": False,               # True=只允许 users 表内账号登录
    "roles": {},                           # {uid: "teacher"}；其余注册用户视为学生
    "webuids": {},                         # {uid: 入会ullWebUserID}，缺省 8088+i
    "auto_register": False,                # pwd3/strict 下未知账号自动注册（会绕过白名单）
}

# ---------------------------------------------------------------------------
# 纯 Python SM4（国密分组密码，128 位分组/密钥；标准向量可验证）
# ---------------------------------------------------------------------------

_SM4_SBOX = [
    0xd6,0x90,0xe9,0xfe,0xcc,0xe1,0x3d,0xb7,0x16,0xb6,0x14,0xc2,0x28,0xfb,0x2c,0x05,
    0x2b,0x67,0x9a,0x76,0x2a,0xbe,0x04,0xc3,0xaa,0x44,0x13,0x26,0x49,0x86,0x06,0x99,
    0x9c,0x42,0x50,0xf4,0x91,0xef,0x98,0x7a,0x33,0x54,0x0b,0x43,0xed,0xcf,0xac,0x62,
    0xe4,0xb3,0x1c,0xa9,0xc9,0x08,0xe8,0x95,0x80,0xdf,0x94,0xfa,0x75,0x8f,0x3f,0xa6,
    0x47,0x07,0xa7,0xfc,0xf3,0x73,0x17,0xba,0x83,0x59,0x3c,0x19,0xe6,0x85,0x4f,0xa8,
    0x68,0x6b,0x81,0xb2,0x71,0x64,0xda,0x8b,0xf8,0xeb,0x0f,0x4b,0x70,0x56,0x9d,0x35,
    0x1e,0x24,0x0e,0x5e,0x63,0x58,0xd1,0xa2,0x25,0x22,0x7c,0x3b,0x01,0x21,0x78,0x87,
    0xd4,0x00,0x46,0x57,0x9f,0xd3,0x27,0x52,0x4c,0x36,0x02,0xe7,0xa0,0xc4,0xc8,0x9e,
    0xea,0xbf,0x8a,0xd2,0x40,0xc7,0x38,0xb5,0xa3,0xf7,0xf2,0xce,0xf9,0x61,0x15,0xa1,
    0xe0,0xae,0x5d,0xa4,0x9b,0x34,0x1a,0x55,0xad,0x93,0x32,0x30,0xf5,0x8c,0xb1,0xe3,
    0x1d,0xf6,0xe2,0x2e,0x82,0x66,0xca,0x60,0xc0,0x29,0x23,0xab,0x0d,0x53,0x4e,0x6f,
    0xd5,0xdb,0x37,0x45,0xde,0xfd,0x8e,0x2f,0x03,0xff,0x6a,0x72,0x6d,0x6c,0x5b,0x51,
    0x8d,0x1b,0xaf,0x92,0xbb,0xdd,0xbc,0x7f,0x11,0xd9,0x5c,0x41,0x1f,0x10,0x5a,0xd8,
    0x0a,0xc1,0x31,0x88,0xa5,0xcd,0x7b,0xbd,0x2d,0x74,0xd0,0x12,0xb8,0xe5,0xb4,0xb0,
    0x89,0x69,0x97,0x4a,0x0c,0x96,0x77,0x7e,0x65,0xb9,0xf1,0x09,0xc5,0x6e,0xc6,0x84,
    0x18,0xf0,0x7d,0xec,0x3a,0xdc,0x4d,0x20,0x79,0xee,0x5f,0x3e,0xd7,0xcb,0x39,0x48,
]

_SM4_FK = (0xa3b1bac6, 0x56aa3350, 0x677d9197, 0xb27022dc)

_SM4_CK = (
    0x00070e15,0x1c232a31,0x383f464d,0x545b6269,0x70777e85,0x8c939aa1,0xa8afb6bd,0xc4cbd2d9,
    0xe0e7eef5,0xfc030a11,0x181f262d,0x343b4249,0x50575e65,0x6c737a81,0x888f969d,0xa4abb2b9,
    0xc0c7ced5,0xdce3eaf1,0xf8ff060d,0x141b2229,0x30373e45,0x4c535a61,0x686f767d,0x848b9299,
    0xa0a7aeb5,0xbcc3cad1,0xd8dfe6ed,0xf4fb0209,0x10171e25,0x2c333a41,0x484f565d,0x646b7279,
)


def _rotl(x: int, n: int) -> int:
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _tau(x: int) -> int:
    """非线性变换 τ：4 字节查 S 盒。"""
    return (_SM4_SBOX[(x >> 24) & 0xFF] << 24) | (_SM4_SBOX[(x >> 16) & 0xFF] << 16) \
        | (_SM4_SBOX[(x >> 8) & 0xFF] << 8) | _SM4_SBOX[x & 0xFF]


def _lin(x: int) -> int:
    """加密轮线性变换 L：左旋 2/10/18/24。"""
    return x ^ _rotl(x, 2) ^ _rotl(x, 10) ^ _rotl(x, 18) ^ _rotl(x, 24)


def _lin_key(x: int) -> int:
    """密钥调度线性变换 L'：左旋 13/23（SM4 规格与加密轮不同）。"""
    return x ^ _rotl(x, 13) ^ _rotl(x, 23)


def _tau_lin(x: int) -> int:
    return _lin(_tau(x))


def _tau_lin_key(x: int) -> int:
    return _lin_key(_tau(x))


def _sm4_key_expand(key: bytes) -> list[int]:
    k = [int.from_bytes(key[i * 4:(i + 1) * 4], "big") ^ _SM4_FK[i] for i in range(4)]
    rk: list[int] = []
    for i in range(32):
        t = k[1] ^ k[2] ^ k[3] ^ _SM4_CK[i]
        rk.append(k[0] ^ _tau_lin_key(t))
        k = [k[1], k[2], k[3], rk[-1]]
    return rk


def _sm4_block(block: bytes, rk: list[int]) -> bytes:
    x = [int.from_bytes(block[i * 4:(i + 1) * 4], "big") for i in range(4)]
    for i in range(32):
        t = x[1] ^ x[2] ^ x[3] ^ rk[i]
        x.append(x[0] ^ _tau_lin(t))
        x.pop(0)
    return b"".join(v.to_bytes(4, "big") for v in reversed(x))


def _pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise ValueError("bad SM4 block length")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("bad PKCS7 padding")
    return data[:-pad]


def sm4_encrypt_cbc(key: bytes, data: bytes, iv: bytes = SM4_IV) -> bytes:
    """SM4/CBC/PKCS5Padding（零 IV，对齐原版 SM4Utils.encryptCBC）。"""
    rk = _sm4_key_expand(key)
    padded = _pkcs7_pad(data)
    prev = iv
    out = bytearray()
    for i in range(0, len(padded), 16):
        prev = _sm4_block(bytes(a ^ b for a, b in zip(padded[i:i + 16], prev)), rk)
        out += prev
    return bytes(out)


def sm4_decrypt_cbc(key: bytes, ct: bytes, iv: bytes = SM4_IV) -> bytes:
    """SM4/CBC/PKCS5Padding 解密 + 去填充。"""
    if len(ct) % 16 or not ct:
        raise ValueError("bad SM4 ciphertext length")
    rk = list(reversed(_sm4_key_expand(key)))
    prev = iv
    out = bytearray()
    for i in range(0, len(ct), 16):
        blk = ct[i:i + 16]
        out += _sm4_block(blk, rk)
        for j in range(16):
            out[-16 + j] ^= prev[j]
        prev = blk
    return _pkcs7_unpad(bytes(out))


# ---------------------------------------------------------------------------
# 密码算法（对齐 VPWebLoginMgr.createURL）
# ---------------------------------------------------------------------------

def md5_hex(text: str) -> str:
    """md5(UTF-8 bytes) 小写十六进制，对齐 MD5.stringMD5(...).toLowerCase()。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def compute_pwd2(uid: str, password: str, salt: str, encode_type: str = "Plain") -> str:
    """重算 pwd2：Plain → md5(uid + md5(pwd) + salt + WINUPON)；MD5 → md5(uid + pwd + salt + WINUPON)。"""
    if str(encode_type or "").lower() == "md5":
        src = uid + password + salt + WINUPON_TAG
    else:
        src = uid + md5_hex(password) + salt + WINUPON_TAG
    return md5_hex(src)


def encrypt_pwd3(password: str, salt: str) -> str:
    """构造 pwd3：hex(SM4-CBC(key, salt + "_" + password)) 小写。"""
    data = (salt + "_" + password).encode("utf-8")
    return sm4_encrypt_cbc(SM4_KEY_VP.encode("utf-8"), data).hex().lower()


def decrypt_pwd3(pwd3: str):
    """解 pwd3 → "salt_明文密码"；格式/解密失败返回 None。"""
    try:
        ct = bytes.fromhex((pwd3 or "").strip().lower())
        if not ct:
            return None
        return sm4_decrypt_cbc(SM4_KEY_VP.encode("utf-8"), ct).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# 认证主入口
# ---------------------------------------------------------------------------

def _lookup_password(uid: str, users: dict, default_password: str) -> str:
    """取 uid 对应密码：users[uid] 优先；支持 "md5:<hex>" 存预哈希；再回落 default_password。"""
    if users:
        raw = users.get(uid)
        if raw is not None:
            raw = str(raw)
            if raw.lower().startswith("md5:"):
                return raw[4:]
            return raw
    return str(default_password or "")


def user_role(cfg: dict, uid: str) -> str | None:
    """注册角色：roles[uid]=="teacher" -> teacher；其它返回 None（未注册/默认学生）。"""
    auth = cfg.get("auth") or {}
    roles = auth.get("roles") or {}
    if str(uid or "").strip() not in roles:
        return None
    return "teacher"


def display_name(cfg: dict, uid: str, fallback: str = "") -> str:
    """账号名单中的显示姓名；未登记时回退账号，最后才使用兼容默认值。"""
    account = str(uid or "").strip()
    names = (cfg.get("auth") or {}).get("display_names") or {}
    configured = str(names.get(account) or "").strip() if isinstance(names, dict) else ""
    return configured or account or str(fallback or "").strip()


def registered_webuids(cfg: dict, base: int = 8088) -> dict[str, int]:
    """注册用户 -> 入会 ullWebUserID（JoinMeetingPDU.ullWebUserID，服务器凭它认人）。

    webuids 表显式指定优先；否则按注册用户排序 base+i（首用户 base=8088）。
    """
    auth = cfg.get("auth") or {}
    users = auth.get("users") or {}
    webuids = auth.get("webuids") or {}
    out: dict[str, int] = {}
    for i, uid in enumerate(sorted(str(u) for u in users.keys())):
        override = webuids.get(uid)
        out[uid] = int(override) if (isinstance(override, int) or str(override).isdigit()) else base + i
    return out


def webuid_role_map(cfg: dict, base: int = 8088) -> dict[int, int]:
    """webuid -> 会议角色：1=老师, 2=学生（roles 表标记 teacher，其余注册用户 student）。"""
    roles = {str(k): str(v) for k, v in ((cfg.get("auth") or {}).get("roles") or {}).items()}
    out: dict[int, int] = {}
    for uid, w in registered_webuids(cfg, base).items():
        out[w] = 1 if roles.get(str(uid)) == "teacher" else 2
    return out


def resolve_role_for_webuid(cfg: dict, web_uid, client_role: int = 2) -> int:
    """会议入会角色覆盖：注册 webuid 命中 teacher→1 / student→2；未命中保留客户端值。"""
    if web_uid is None:
        return int(client_role or 2)
    try:
        w = int(web_uid)
    except (TypeError, ValueError):
        return int(client_role or 2)
    return webuid_role_map(cfg).get(w, int(client_role or 2))


def _safe_eq(a: str, b: str) -> bool:
    if not a or not b or len(a) != len(b):
        return False
    diff = 0
    for x, y in zip(a, b):
        diff |= ord(x) ^ ord(y)
    return diff == 0


def authenticate(cfg: dict, uid: str, pwd2: str = "", pwd3: str = "",
                 salt: str = "") -> dict:
    """校验一次 courseList.action 登录。

    返回 {ok, reason, message, plain, mode}：
        ok      是否放行
        reason  简短原因（日志用）
        message 失败时给 App 的 [error] message
        plain   pwd3 解出的明文密码（可为 None）
    """
    auth = dict(AUTH_DEFAULTS)
    auth.update(cfg.get("auth", {}) or {})
    if not auth.get("enabled", True):
        return {"ok": True, "reason": "auth-disabled", "message": "", "plain": None,
                "mode": "any"}
    mode = str(auth.get("mode") or "any").lower()
    if mode == "any":
        return {"ok": True, "reason": "any", "message": "", "plain": None, "mode": mode}
    if mode not in ("pwd2", "pwd3", "strict"):
        log.warning("unknown auth mode %r, treat as any", mode)
        return {"ok": True, "reason": "any", "message": "", "plain": None, "mode": "any"}

    uid = str(uid or "").strip()
    users = auth.get("users")
    if users is None:
        users = {}
        auth["users"] = users  # 保留原 dict 引用，auto_register 直接落回调用方 cfg
    if bool(auth.get("whitelist_only")) and uid not in users:
        log.warning("auth DENY uid=%s mode=%s reasons=not-registered", uid, mode)
        return {"ok": False, "reason": "not-registered",
                "message": "账号未注册，请先在设置页登记后重试", "plain": None, "mode": mode}
    stored = _lookup_password(uid, users, auth.get("default_password") or "")
    enc = str(auth.get("encode_type") or "Plain")
    reasons: list[str] = []

    # pwd3 先行：能解出明文并核对 salt（静态密钥公开，可作交叉证据/自助注册）
    plain = None
    if pwd3:
        dec = decrypt_pwd3(pwd3)
        if dec is not None and "_" in dec:
            d_salt, _, d_pwd = dec.partition("_")
            if d_salt == salt and d_pwd:
                plain = d_pwd

    # 主校验 pwd2
    ok2 = True
    if mode in ("pwd2", "strict"):
        expect = compute_pwd2(uid, stored, salt, enc)
        ok2 = _safe_eq(expect, str(pwd2 or "").lower())
        if not ok2:
            reasons.append("pwd2-mismatch")

    # pwd3 模式下的密码比对/自助注册
    ok3 = True
    if mode in ("pwd3", "strict"):
        if plain is None:
            ok3 = False
            reasons.append("pwd3-invalid")
        elif stored:
            ok3 = _safe_eq(plain, stored)
            if not ok3:
                reasons.append("pwd3-pwd-mismatch")
        elif auth.get("auto_register"):
            users[uid] = plain
            log.info("auth: auto-register uid=%s pwd3-verified", uid)
        # 无存储密码且不自动注册：解密+salt 一致即放行（服务器无可比对基准）

    if mode == "strict" and stored and not pwd3:
        reasons.append("pwd3-missing")

    ok = (mode == "pwd2" and ok2) or \
         (mode == "pwd3" and ok3 and plain is not None) or \
         (mode == "strict" and ok2 and ok3 and plain is not None)
    if not ok:
        if plain is not None and stored and _safe_eq(plain, stored) and not ok2:
            reasons.append("hint: pwd2-mismatch-but-pwd3-matches(check encode_type)")
        message = "用户名或密码错误"
        if not stored and mode == "pwd2" and not pwd2:
            message = "账号未配置"
        log.warning("auth DENY uid=%s mode=%s reasons=%s", uid, mode, ",".join(reasons))
        return {"ok": False, "reason": ",".join(reasons) or "denied", "message": message,
                "plain": plain, "mode": mode}
    log.info("auth OK uid=%s mode=%s%s", uid, mode,
             " (plain recovered)" if plain is not None else "")
    return {"ok": True, "reason": ",".join(reasons) or "ok", "message": "",
            "plain": plain, "mode": mode}
