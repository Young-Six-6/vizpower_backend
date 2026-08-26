"""全局配置：端口、绑定地址、下发给手机的会议服 IP、日志、控制端口、更新服务。"""
from __future__ import annotations

import ipaddress
import os
import socket

BIND_IP = "0.0.0.0"

# App 拨号登录服的端口无法从反编译代码直接确认，默认候选 4100 并可扩展。
PORT_ENV = os.environ.get("LOGIN_PORTS", "4100")
LOGIN_PORTS = [int(p) for p in PORT_ENV.split(",") if p.strip()]
if not LOGIN_PORTS:
    LOGIN_PORTS = [4100]

MEETING_PORT = int(os.environ.get("MEETING_PORT", "4101"))

# 管理控制台端口（TCP 行命令，用于查看/触发成员、禁言、举手、录制、服务端通知等）
CONTROL_PORT = int(os.environ.get("CONTROL_PORT", "4199"))

# App 更新模块 HTTP 服务端口（android.ini + APK 下载）
UPDATE_HTTP_PORT = int(os.environ.get("UPDATE_HTTP_PORT", "8080"))

# 日志
LOG_LEVEL = os.environ.get("SIM_LOG_LEVEL", "INFO").upper()
LOG_FILE = os.environ.get("SIM_LOG_FILE", "").strip() or None
HEX_DUMP = os.environ.get("SIM_HEX_DUMP", "0") in ("1", "true", "yes")

# 场景配置（JSON）
SIM_CONFIG = os.environ.get("SIM_CONFIG", "").strip() or None
# 配置文件默认路径：项目根目录 sim_config.json
DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sim_config.json")


def resolve_host(value: str) -> str:
    """IP/域名 → 可下发给客户端的 IP 字符串；空输入返回 ''，解析失败原样返回。"""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    try:
        return socket.gethostbyname(value)
    except Exception:
        return value

def _is_private_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_private and not a.is_loopback and not a.is_link_local


def _skip_vpn_ip(ip: str) -> bool:
    """跳过 VPN/代理常用保留段与虚拟网卡网段，避免把手机指向不可达地址。"""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return (
        a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved
        or a.is_unspecified
        or a in ipaddress.ip_network("198.18.0.0/15")     # RFC2544 基准段（Meta/Clash 等虚拟网卡）
        or a in ipaddress.ip_network("100.64.0.0/10")     # CGNAT（Tailscale 等）
        or a in ipaddress.ip_network("169.254.0.0/16")
    )


_PROBE_TARGETS = ("8.8.8.8", "223.5.5.5", "114.114.114.114")


def guess_lan_ip() -> str:
    """探测本机对外的局域网 IP：多目标 UDP 探测 + 主机名枚举兜底。

    优先返回可路由的私网地址；若探测结果落到 VPN/保留段（如 198.18.0.1），
    继续尝试其它目标与主机名枚举，最后才回退 127.0.0.1。
    """
    for host in _PROBE_TARGETS:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((host, 80))
                ip = s.getsockname()[0]
            finally:
                s.close()
        except Exception:
            continue
        if ip and not _skip_vpn_ip(ip):
            return ip
    # 兜底：主机名枚举，优先私网地址
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_private_ip(ip) and not _skip_vpn_ip(ip):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


PUBLIC_SERVER_IP = os.environ.get("PUBLIC_SERVER_IP", "").strip() or guess_lan_ip()

PROXY_ID = 1
PDU_VERSION = 825569331  # IPDU.SERVER_VERSION
SERVER_TYPE = "SIM"

