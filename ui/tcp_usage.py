"""One exact Linux SOCK_DIAG lookup for an already verified local TCP socket."""

import ipaddress
import os
import socket
import struct
import time

NETLINK_SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
INET_DIAG_INFO = 2
TCP_ESTABLISHED = 1
NL_HEADER = struct.Struct("=IHHII")
DIAG_SIZE = 72
NO_COOKIE = b"\xff" * 8


class Unavailable(Exception):
    """The kernel could not confirm this connection or the two samples differ."""


def endpoint(value):
    address, port = value.rsplit(":", 1)
    ip = ipaddress.ip_address(address.strip("[]"))
    if not 0 < int(port) <= 65535:
        raise Unavailable("连接地址发生变化，请重新读取")
    return ip, int(port)


def identifier(row):
    local, sport = endpoint(row["local"])
    remote, dport = endpoint(row["peer"])
    version = {"TCP": 4, "TCP6": 6}.get(row["protocol"])
    if not version or local.version != version or remote.version != version:
        raise Unavailable("连接协议与地址不一致")
    family = socket.AF_INET if version == 4 else socket.AF_INET6
    return family, struct.pack("!HH16s16s", sport, dport, local.packed, remote.packed)


def counters(info):
    # Linux uapi/linux/tcp.h: these offsets are part of the append-only ABI.
    # A short reply from an older kernel does not imply zero traffic.
    if len(info) < 216:
        raise Unavailable("内核没有提供完整的 TCP 字节计数")
    received = struct.unpack_from("=Q", info, 128)[0]
    sent, retransmitted = struct.unpack_from("=QQ", info, 200)
    return received, sent, retransmitted


def parse_reply(data, family, pair, inode, sequence, cookie):
    if len(data) < NL_HEADER.size:
        raise Unavailable("内核连接统计不完整")
    length, kind, _, seq, _ = NL_HEADER.unpack_from(data)
    if seq != sequence or length != len(data) or kind != SOCK_DIAG_BY_FAMILY:
        raise Unavailable("连接已变化或内核未提供该项统计")
    payload = data[NL_HEADER.size :]
    if len(payload) < DIAG_SIZE or payload[:2] != bytes((family, TCP_ESTABLISHED)):
        raise Unavailable("连接已关闭或状态发生变化")
    uid, actual = struct.unpack_from("=II", payload, 64)
    observed = payload[44:52]
    if (
        payload[4:40] != pair
        or actual != inode
        or uid != os.geteuid()
        or observed == NO_COOKIE
        or (cookie != NO_COOKIE and observed != cookie)
    ):
        raise Unavailable("套接字、用户或连接身份已变化，已放弃本次计量")
    offset = DIAG_SIZE
    while offset + 4 <= len(payload):
        size, attr = struct.unpack_from("=HH", payload, offset)
        if size < 4 or offset + size > len(payload):
            break
        if attr == INET_DIAG_INFO:
            return observed, counters(payload[offset + 4 : offset + size])
        offset += (size + 3) & ~3
    raise Unavailable("内核未返回 TCP 字节计数")


def sample(channel, row, sequence, cookie=NO_COOKIE):
    family, pair = identifier(row)
    # Request only the selected endpoint pair. No dump and no packet capture.
    request = struct.pack("=BBBBI", family, socket.IPPROTO_TCP, 1 << (INET_DIAG_INFO - 1), 0, 2)
    request += pair + bytes(4) + cookie
    header = NL_HEADER.pack(NL_HEADER.size + len(request), SOCK_DIAG_BY_FAMILY, 1, sequence, 0)
    channel.sendto(header + request, (0, 0))
    data, _, flags, origin = channel.recvmsg(16384)
    at = time.monotonic_ns()
    if origin != (0, 0) or flags & socket.MSG_TRUNC:
        raise Unavailable("无法验证内核统计的来源或完整性")
    token, readings = parse_reply(data, family, pair, row["inode"], sequence, cookie)
    return token, at, readings


def difference(first, last):
    start, before = first
    end, after = last
    elapsed = (end - start) / 1e9
    if elapsed <= 0 or any(b < a for a, b in zip(before, after, strict=True)):
        raise Unavailable("连接计数回退或时间窗无效，未计算速率")
    result = {"duration_s": elapsed, "time": time.time_ns() // 1_000_000}
    for name, a, b in zip(("rx", "tx", "retransmit"), before, after, strict=True):
        result[name + "_bytes"] = b - a
        result[name + "_bps"] = (b - a) / elapsed
    return result


def measure(row, verify):
    verify()
    try:
        with socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_SOCK_DIAG) as channel:
            channel.settimeout(0.35)
            awake = time.clock_gettime(time.CLOCK_BOOTTIME)
            token, start, before = sample(channel, row, 1)
            time.sleep(1)
            verify()
            _, end, after = sample(channel, row, 2, token)
            wall = time.clock_gettime(time.CLOCK_BOOTTIME) - awake
    except PermissionError as exc:
        raise Unavailable("系统拒绝读取 TCP 计数，未提升权限") from exc
    except OSError as exc:
        raise Unavailable("本机连接统计不可用或读取超时") from exc
    verify()
    if wall - (end - start) / 1e9 > 0.5:
        raise Unavailable("测量期间发生休眠或读取延迟，请重试")
    return difference((start, before), (end, after))
