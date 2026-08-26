"""KeyGen VIZPOWER — DES 加密/解密，与原版 App KeyGen("VIZPOWER") 完全兼容。

关键结论（已在本地用 Java/JDK 交叉验证）：
  * Cipher.getInstance("DES") 的 JVM 默认 = DES/ECB/PKCS5Padding；
    encrypt() 先 getByte() 手动 zero-pad 到 8 字节倍数，因此 PKCS5 必然再追加整块 0x08，
    使密文末块恒为 E(0x08*8)。
  * suffixHexStr = encrypt("test") 的末 16 hex 位 == E(0x08*8) 的 hex，是常数。
    实测 KeyGen("zdsft.nt").suffixHexStr == d79d5d92151d0537，与反编译源码硬编码常量完全一致。
  * encodeStr 丢弃密文末块 hex，decodeStr 用该常数重建末块 → 可无损还原。

DES 底层用 vendored pyDes（纯 Python、公域算法、无第三方 C 依赖）。
"""
from __future__ import annotations
import hashlib
import logging
import os
import sys

log = logging.getLogger("vizpower.keygen")

# ---- vendored pyDes（backend/_vendor/pyDes.py）----
_vendor = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vendor")
if _vendor not in sys.path:
    sys.path.insert(0, _vendor)
import pyDes  # noqa: E402


def _get_byte(bts: bytes) -> bytes:
    """与 Java getByte() 一致：对齐到 8 字节倍数，用 0x00 填充。"""
    if len(bts) % 8 == 0:
        return bts
    return bts + b"\x00" * (8 - (len(bts) % 8))


class KeyGen:
    """原版 KeyGen.java 兼容实现（encodeStr / decodeStr 互插逻辑照搬 Java）。"""

    def __init__(self, key: str = "zdsft.nt") -> None:
        self._key = key.encode("utf-8")
        # DES/ECB/PKCS5Padding；IV 无意义（ECB 忽略），传 0 对齐 Java 参数形态
        self._enc = pyDes.des(self._key, pyDes.ECB, b"\x00" * 8, pad=None, padmode=pyDes.PAD_PKCS5)
        self._dec = pyDes.des(self._key, pyDes.ECB, b"\x00" * 8, pad=None, padmode=pyDes.PAD_PKCS5)
        # suffixHexStr = encrypt("test") 末 16 hex 位 == E(0x08*8)
        self._suffix_hex = self.encrypt("test")[-16:]

    # ---- 公共接口（对齐 Java 方法名） ----
    def encrypt(self, plaintext: str) -> str:
        # getByte 手动 zero-pad + PKCS5 → 密文 hex（小写）
        return self._enc.encrypt(_get_byte(plaintext.encode("utf-8"))).hex()

    def decrypt(self, cipherhex: str) -> str:
        data = bytes.fromhex(cipherhex)
        try:
            out = self._dec.decrypt(data)
        except ValueError:
            # 密文长度非 8 的倍数：按块解密后手动去 PKCS5
            out = b""
            block = pyDes.des(self._key, pyDes.ECB, b"\x00" * 8, pad=None, padmode=pyDes.PAD_NORMAL)
            out = b"".join(block.decrypt(data[i:i + 8])
                           for i in range(0, len(data) - len(data) % 8, 8))
            n = out[-1] if out else 0
            if 1 <= n <= 8 and out[-n:] == bytes([n] * n):
                out = out[:-n]
        return bytes(b for b in out if b != 0).decode("utf-8", errors="ignore")

    def encode_str(self, plaintext: str) -> str:
        """Java encodeStr：md5str(UPPER) 与 desstr(去掉末16 hex) 字符直接交错后大写。"""
        desstr = self.encrypt(plaintext)
        md5str = hashlib.md5(_get_byte(plaintext.encode("utf-8"))).hexdigest().upper()
        desbody = desstr[:-16] if len(desstr) >= 16 else ""
        chars = []
        i = 0
        while i < 16 or i * 2 < len(desbody):
            if i < 16:
                chars.append(md5str[2 * i])
                chars.append(md5str[2 * i + 1])
            if i * 2 < len(desbody):
                chars.append(desbody[2 * i])
                chars.append(desbody[2 * i + 1])
            i += 1
        return "".join(chars).upper()

    def decode_str(self, encoded: str) -> str:
        """Java decodeStr：token 解交错 + 固定后缀重建末块后解密。"""
        encoded = encoded.upper()
        n = len(encoded) // 2
        des_tokens = []
        k = 0
        tail_start = (n - 16) * 2  # 对应 Java j >= (strs.length-16)*2
        for j in range(n):
            is_md5 = ((j % 2 == 0) or (j >= tail_start)) and k < 16
            if is_md5:
                k += 1
            else:
                des_tokens.append(encoded[j * 2:j * 2 + 2])
        des_hex = "".join(des_tokens)              # desstr 去掉末 16 hex 位
        full_hex = des_hex + self._suffix_hex
        return self.decrypt(full_hex)


_CACHE: dict = {}


def get_keygen(key: str = "VIZPOWER") -> KeyGen:
    if key not in _CACHE:
        _CACHE[key] = KeyGen(key)
    return _CACHE[key]


def encode_url(url: str, key: str = "VIZPOWER") -> str:
    """对回放 URL 编码，生成 INI 的 URL= 字段值（App 端 decodeStr 还原）。"""
    return get_keygen(key).encode_str(url)


def decode_url(encoded: str, key: str = "VIZPOWER") -> str:
    return get_keygen(key).decode_str(encoded)


if __name__ == "__main__":
    import sys as _sys
    key = _sys.argv[1] if len(_sys.argv) > 1 else "VIZPOWER"
    kg = KeyGen(key)
    print("suffix[%s] = %s" % (key, kg._suffix_hex))
    ok_all = True
    for u in ["http://192.168.3.3:8080/replays/replay_0001.wrf",
              "http://192.168.3.3:8080/replays/replay_0002.wrf",
              "test", "https://a.bc/d.e", ""]:
        enc = kg.encode_str(u)
        dec = kg.decode_str(enc)
        ok = dec == u
        ok_all = ok_all and ok
        print("  %-52r -> %r %s" % (u, dec, "OK" if ok else "FAIL"))
    kz = KeyGen("zdsft.nt")
    print("suffix[zdsft.nt] = %s (must be d79d5d92151d0537)" % kz._suffix_hex)
    sys.exit(0 if ok_all else 1)
