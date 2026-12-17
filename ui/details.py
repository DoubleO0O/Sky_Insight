"""Bounded, on-demand process inspection. Invoked in a separate unprivileged process."""

import ipaddress
import json
import os
import pwd
import re
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

MAX_FDS = 4096
MAX_CONNECTIONS = 512
MAX_NET_ROWS = 65536
MAX_OWNERS = 512
MAX_SEARCH_FDS = 65536
MEMORY_KEYS = frozenset(
    (
        "Rss",
        "Pss",
        "Private_Clean",
        "Private_Dirty",
        "Shared_Clean",
        "Shared_Dirty",
        "Private_Hugetlb",
        "Shared_Hugetlb",
        "Swap",
        "SwapPss",
    )
)
STATES = {
    "01": "已连接",
    "02": "连接中",
    "03": "收到连接请求",
    "04": "待关闭",
    "05": "等待结束",
    "06": "等待超时",
    "07": "关闭",
    "08": "对端已关闭",
    "09": "等待确认",
    "0A": "监听",
    "0B": "关闭中",
}


class Changed(Exception):
    """Identity mismatch, no action or result should be taken from this lookup."""


def proc_identity(path, pid):
    name, rest = (path / "stat").read_bytes().rsplit(b") ", 1)
    fields = rest.split()
    if not name.startswith(f"{pid} (".encode()) or len(fields) < 20 or fields[0] in (b"X", b"x", b"Z"):
        raise Changed("进程已退出，无法读取详情")
    return int(fields[19]), display(name.split(b" (", 1)[1].decode("utf8", "replace"))


def display(value):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]", "�", value)


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def observed_identity(pid):
    return boot_id(), pid, proc_identity(Path("/proc") / str(pid), pid)[0]


@contextmanager
def open_task(key):
    boot, pid, start = key
    if type(pid) is not int or pid < 1 or boot_id() != boot:
        raise Changed("启动会话不匹配")
    # A proc directory fd continues to identify this task or becomes invalid
    # on exit, even if the numeric PID is later reused.
    handle = os.open(f"/proc/{pid}", os.O_DIRECTORY | os.O_CLOEXEC | os.O_RDONLY)
    try:
        base = Path("/proc/self/fd") / str(handle)
        observed, name = proc_identity(base, pid)
        if observed != start:
            raise Changed("原进程已退出或 PID 已复用")
        yield base, name
        if proc_identity(base, pid)[0] != start:
            raise Changed("读取期间目标已发生变化")
    finally:
        os.close(handle)


def parse_memory(text):
    result = {}
    for line in text.splitlines():
        key, _, data = line.partition(":")
        if key in MEMORY_KEYS:
            fields = data.split()
            if len(fields) == 2 and fields[1] == "kB" and fields[0].isdecimal():
                result[key] = int(fields[0]) * 1024
    for key, category in (("uss", "Private"), ("shared", "Shared")):
        fields = (category + "_Clean", category + "_Dirty")
        result[key] = sum(result[k] for k in fields) if all(k in result for k in fields) else None
    return result


def endpoint(value):
    address, raw_port = value.split(":")
    if len(address) not in (8, 32) or len(raw_port) != 4:
        raise ValueError("invalid address")
    data = b"".join(
        int(address[n : n + 8], 16).to_bytes(4, sys.byteorder) for n in range(0, len(address), 8)
    )
    ip = ipaddress.ip_address(data)
    return f"[{ip}]:{int(raw_port, 16)}" if ip.version == 6 else f"{ip}:{int(raw_port, 16)}"


def read_connections(base, sockets):
    rows, warnings = [], []
    if not sockets:
        return rows, warnings
    for proto in ("tcp", "tcp6", "udp", "udp6"):
        try:
            with (base / "net" / proto).open(encoding="ascii", errors="replace") as table:
                next(table, None)
                for i, line in enumerate(table):
                    if i >= MAX_NET_ROWS or len(rows) >= MAX_CONNECTIONS:
                        warnings.append("连接列表已达查看上限，结果不完整")
                        return rows, warnings
                    fields = line.split()
                    if len(fields) < 10 or not fields[9].isdecimal():
                        continue
                    inode = int(fields[9])
                    if not inode or inode not in sockets:
                        continue
                    try:
                        local, remote = endpoint(fields[1]), endpoint(fields[2])
                    except (ValueError, OverflowError):
                        continue
                    status = STATES.get(fields[3], "未知")
                    if proto.startswith("udp") and fields[3] == "07":
                        status = "未连接"
                    rows.append(
                        {
                            "protocol": proto.upper(),
                            "local": local,
                            "peer": remote,
                            "state": status,
                            "fds": sockets[inode],
                            "inode": inode,
                        }
                    )
        except PermissionError:
            warnings.append(proto.upper() + " 权限不足")
        except OSError:
            warnings.append(proto.upper() + " 统计不可读")
    return rows, warnings


def location(link, name=None):
    name = os.readlink(link) if name is None else name
    info = os.stat(link)
    return {"path": name, "device": info.st_dev, "inode": info.st_ino, "kind": stat.S_IFMT(info.st_mode)}


def verify_path(record):
    path = record["path"]
    if not os.path.isabs(path) or path != display(path) or "\0" in path:
        raise Changed("该路径无法安全传递")
    try:
        info = os.stat(path)
    except FileNotFoundError as exc:
        raise Changed("原文件已消失或改名，请刷新详情") from exc
    if (info.st_dev, info.st_ino) != (record["device"], record["inode"]):
        raise Changed("相同路径已指向另一文件，请刷新详情")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise Changed("仅支持定位普通文件和目录")
    return path


def reveal_arguments(record):
    return ["/usr/bin/sky-harbor", "--select", "--", verify_path(record)]


def scan_descriptors(base, kind):
    files, warnings, sockets = [], [], {}
    missed = 0
    with os.scandir(base / "fd") as descriptors:
        for i, entry in enumerate(descriptors):
            if i >= MAX_FDS:
                warnings.append(f"仅检查了前 {MAX_FDS} 个描述符")
                break
            if not entry.name.isdecimal():
                continue
            try:
                fd = int(entry.name)
                name = os.readlink(entry.path)
                if kind == "files" and name.startswith("/"):
                    file = location(entry.path, name)
                    if os.readlink(entry.path) != name:
                        missed += 1
                    elif stat.S_ISREG(file["kind"]) or stat.S_ISDIR(file["kind"]):
                        files.append({"fd": fd, **file})
                elif kind == "connections" and (m := re.fullmatch(r"socket:\[(\d+)\]", name)):
                    sockets.setdefault(int(m[1]), []).append(fd)
            except OSError:
                missed += 1
    if missed:
        warnings.append(f"{missed} 个描述符已关闭或无权查看")
    if kind == "files":
        return sorted(files, key=lambda f: f["fd"]), warnings
    rows, net_warnings = read_connections(base, sockets)
    verified = []
    for row in rows:
        fds = []
        for fd in row["fds"]:
            try:
                if os.readlink(base / "fd" / str(fd)) == f"socket:[{row['inode']}]":
                    fds.append(fd)
            except OSError:
                continue
        if fds:
            verified.append({**row, "fds": fds})
        else:
            warnings.append("部分连接在读取期间已关闭")
    return verified, warnings + net_warnings


def inspect_task(key, kind):
    if kind not in ("basic", "memory", "files", "connections"):
        raise ValueError("unknown detail")
    with open_task(key) as (base, name):
        result = {"name": name, "warnings": [], "time": int(time.time() * 1000)}
        if kind == "basic":
            try:
                result["executable"] = location(base / "exe")
            except PermissionError:
                result["warnings"].append("无权读取可执行文件")
            except OSError:
                result["warnings"].append("没有可读的可执行文件路径")
            content = (base / "status").read_text(errors="replace")
            for line in content.splitlines():
                if line.startswith("Uid:"):
                    uid = int(line.split()[2])
                    result["uid"] = uid
                    try:
                        result["user"] = display(pwd.getpwuid(uid).pw_name)
                    except KeyError:
                        result["user"] = str(uid)
                if line.startswith(("VmRSS:", "VmSwap:", "RssShmem:", "RssFile:", "RssAnon:")):
                    tag, value, unit = line.split()
                    if unit == "kB":
                        result[tag[:-1]] = int(value) * 1024
        elif kind == "memory":
            result["memory"] = parse_memory((base / "smaps_rollup").read_text(errors="replace"))
        else:
            result[kind], result["warnings"] = scan_descriptors(base, kind)
    return result


def measure_tcp(key, row):
    """Bind each reading to the selected task, namespace and open descriptor."""
    import tcp_usage

    if (
        row.get("protocol") not in ("TCP", "TCP6")
        or row.get("state") != "已连接"
        or not row.get("fds")
        or type(row.get("inode")) is not int
        or not 0 < row["inode"] <= 0xFFFFFFFF
    ):
        raise Changed("只能测量已建立的 TCP 连接")
    with open_task(key) as (base, _):

        def verify():
            if base.stat().st_uid != os.geteuid():
                raise Changed("只能测量当前用户的连接")
            if not os.path.samefile(base / "ns/net", "/proc/self/ns/net"):
                raise Changed("连接位于其他网络命名空间，无法安全计量")
            for fd in row["fds"]:
                if type(fd) is not int or fd < 0:
                    continue
                try:
                    if os.readlink(base / "fd" / str(fd)) == f"socket:[{row['inode']}]":
                        return
                except FileNotFoundError:
                    continue
            raise Changed("连接已关闭或描述符发生变化，请重新读取")

        verify()
        visible, _ = read_connections(base, {row["inode"]: row["fds"]})
        if row not in visible:
            raise Changed("原连接已变化，请重新读取")
        try:
            return tcp_usage.measure(row, verify)
        except tcp_usage.Unavailable as exc:
            raise Changed(str(exc)) from exc


def file_users(path, candidates=None):
    """One-time reverse lookup by device and inode. No claims about file locks."""
    path = os.fspath(path)
    if not os.path.isabs(path):
        raise Changed("请选择本地文件")
    target = os.open(path, os.O_PATH | os.O_CLOEXEC)
    try:
        info = os.fstat(target)
        if not stat.S_ISREG(info.st_mode):
            raise Changed("仅检查普通文件")
        return lookup_owners(info, path, candidates, target)
    finally:
        os.close(target)


def lookup_owners(info, path, candidates, inspection_fd):
    result = {"owners": [], "denied": 0, "changed": 0, "scanned": 0, "fds": 0, "truncated": False}
    if candidates is None:
        candidates = (int(p.name) for p in Path("/proc").iterdir() if p.name.isdecimal())
    boot = boot_id()
    for pid in candidates:
        if result["fds"] >= MAX_SEARCH_FDS or len(result["owners"]) >= MAX_OWNERS:
            result["truncated"] = True
            break
        matches = 0
        try:
            start, _ = proc_identity(Path("/proc") / str(pid), pid)
            with open_task((boot, pid, start)) as (base, name), os.scandir(base / "fd") as entries:
                for entry in entries:
                    if pid == os.getpid() and entry.name == str(inspection_fd):
                        continue
                    if result["fds"] >= MAX_SEARCH_FDS:
                        result["truncated"] = True
                        break
                    result["fds"] += 1
                    try:
                        st = entry.stat()
                    except FileNotFoundError:
                        continue
                    if (st.st_dev, st.st_ino) == (info.st_dev, info.st_ino):
                        matches += 1
            result["scanned"] += 1
            if matches:
                result["owners"].append(
                    {"name": name, "pid": pid, "start": start, "boot": boot, "count": matches}
                )
        except PermissionError:
            result["denied"] += 1
        except (OSError, Changed, ValueError, IndexError):
            result["changed"] += 1
    verify_path({"path": path, "device": info.st_dev, "inode": info.st_ino})
    return result


def process_request(request):
    if request["kind"] == "tcp_usage":
        if request.get("consent") is not True:
            raise Changed("尚未允许本次连接计量")
        return measure_tcp(request["key"], request["connection"])
    if request["kind"] == "owners":
        return file_users(request["path"])
    if request["kind"] == "reveal":
        args = reveal_arguments(request["record"])
        if not os.access(args[0], os.X_OK):
            raise Changed("尚未安装 Sky Harbor，可在详情中复制文件路径")
        return {"argv": args}
    return inspect_task(request["key"], request["kind"])


if __name__ == "__main__":
    try:
        output = process_request(json.load(sys.stdin))
    except PermissionError:
        output = {"error": "权限不足，无法读取这项数据"}
    except FileNotFoundError:
        output = {"error": "进程已退出或内核未提供此项数据"}
    except Changed as exc:
        output = {"error": str(exc)}
    except (OSError, ValueError, IndexError, KeyError):
        output = {"error": "读取失败，请核对目标后重试"}
    print(json.dumps(output, allow_nan=False))
