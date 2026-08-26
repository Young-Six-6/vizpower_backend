"""详细日志：命令名表、方向标记、hex 转储、结构化字段打印。
所有收发帧都会经过这里，方便排查 App 交互细节。
"""
from __future__ import annotations

import logging
import sys

from . import commands as CMD

# ---------- 命令号 -> 可读名 ----------
_CMD_NAMES = {v: k for k, v in vars(CMD).items() if k.startswith("CMD_")}


def cmd_name(cmd: int) -> str:
    return _CMD_NAMES.get(cmd, f"UNKNOWN({cmd})")


_LEVEL = logging.INFO
_HEX_ON = False


def setup(level: str = "INFO", log_file: str | None = None, hex_dump: bool = False,
          capture: bool = False) -> CapturingHandler | None:
    """配置全局日志。capture=True 时额外挂一个内存 handler 并返回之（供测试断言日志内容）。"""
    global _LEVEL, _HEX_ON
    _LEVEL = getattr(logging, level.upper(), logging.INFO)
    _HEX_ON = bool(hex_dump)
    root = logging.getLogger("vizpower")
    root.setLevel(_LEVEL)
    root.handlers.clear()
    fmt = logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if log_file:
        try:
            fh = logging.FileHandler(log_file, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError as e:
            root.warning("cannot open log file %s: %s", log_file, e)
    cap: CapturingHandler | None = None
    if capture:
        cap = CapturingHandler()
        cap.setFormatter(fmt)
        root.addHandler(cap)
    return cap


class CapturingHandler(logging.Handler):
    """把日志文本收集到内存，供自测断言。"""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"vizpower.{name}")


def hex_bytes(data: bytes, limit: int = 96) -> str:
    if not data:
        return ""
    s = data.hex()
    if len(s) > limit * 2:
        s = s[: limit * 2] + f"...(+{len(data) - limit}B)"
    return s


class PduLog:
    """每个 PDU 的收发日志工具。"""

    @staticmethod
    def send(log: logging.Logger, cmd: int, payload: bytes, extra: str = "") -> None:
        line = f"[S→C] {cmd_name(cmd)} ({cmd}) len={len(payload)} {extra}"
        if _HEX_ON:
            line += f" hex={hex_bytes(payload)}"
        log.info(line)

    @staticmethod
    def recv(log: logging.Logger, cmd: int, payload: bytes, extra: str = "") -> None:
        line = f"[C→S] {cmd_name(cmd)} ({cmd}) len={len(payload)} {extra}"
        if _HEX_ON:
            line += f" hex={hex_bytes(payload)}"
        log.info(line)

    @staticmethod
    def fields(log: logging.Logger, **kw) -> None:
        parts = [f"{k}={v}" for k, v in kw.items()]
        log.info("    fields: %s", ", ".join(parts))

    @staticmethod
    def hex_only(payload: bytes, limit: int = 96) -> str:
        return hex_bytes(payload, limit)
