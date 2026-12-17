"""Read the installed Gallery's versioned catalogue on explicit request only."""

import json
import os
import re
import selectors
import stat
import subprocess
import time
from pathlib import Path

from partners import INVALID, MAX_ROWS, Refused, clock_ms

PROGRAM = "/usr/bin/sky-gallery"
MAX_BYTES = 256 * 1024
UNAVAILABLE = "无法读取 Gallery 组件，请检查安装和接口版本。"
CHANGED = "软件包或设置发生变化，请稍后重新读取。"
ERRORS = {
    "M-CHANGED": CHANGED,
    "M-LOCK": "软件包管理器正在工作，请完成后重新读取。",
    "M-DEPEND": "未找到完整的 Gallery 系统安装。",
}


def installation():
    """Older launchers may interpret an unrecognised option as a file."""
    stamps = []
    for name in (
        PROGRAM,
        "/usr/lib/sky-gallery/launcher.py",
        "/usr/lib/sky-gallery/gallery/desktop_catalogue.py",
    ):
        info = Path(name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise Refused(UNAVAILABLE)
        stamps.append((info.st_dev, info.st_ino, info.st_ctime_ns))
    return tuple(stamps)


def run(args, env, token, timeout=2.5):
    """Drain at most one bounded response. Never send stdin or inherit a display."""
    if token.is_set():
        raise TimeoutError
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        args,
        env=env,
        cwd="/",
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    ) as child:
        try:
            output = bytearray()
            with selectors.DefaultSelector() as poll:
                poll.register(child.stdout, selectors.EVENT_READ)
                while not token.is_set() and time.monotonic() < deadline:
                    if not poll.select(0.05):
                        continue
                    chunk = os.read(child.stdout.fileno(), 8192)
                    if not chunk:
                        return bytes(output), child.wait(
                            timeout=max(0, deadline - time.monotonic())
                        )
                    if len(output) + len(chunk) > MAX_BYTES:
                        raise Refused(INVALID)
                    output.extend(chunk)
                raise TimeoutError
        finally:
            if child.poll() is None:
                child.kill()


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Refused(INVALID)
    return obj


def version(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+:-]{0,99}", value)


def component(key, value, core):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", key) or not isinstance(value, dict):
        raise Refused(INVALID)
    package = "sky-gallery-" + key
    title = value.get("title")
    selected = value.get("selected")
    installed = value.get("version")
    status = value.get("state")
    if (
        value.get("package") != package
        or not isinstance(title, str)
        or not 1 <= len(title) <= 48
        or not all(c.isalnum() or c in " ·+-（）()" for c in title)
        or not title.strip()
        or type(selected) is not bool
        or value.get("verified") is not False
        or "version" not in value
        or (installed is not None and not version(installed))
    ):
        raise Refused(INVALID)
    # Selection survives uninstalling a package. A broken entry can even have
    # a version different from the core. Neither implies a working decoder.
    expected = "未安装" if installed is None else ("待验证" if selected else "已安装停用")
    if status != "故障" and (status != expected or installed not in (None, core)):
        raise Refused(INVALID)
    return {
        "package": package,
        "title": title,
        "version": installed,
        "selected": selected,
        "status": status,
    }


def parse(raw, code):
    if len(raw) > MAX_BYTES:
        raise Refused(INVALID)
    try:
        reply = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise Refused(INVALID) from exc
    if not isinstance(reply, dict) or type(reply.get("schema")) is not int or reply["schema"] != 1:
        raise Refused("Gallery 组件接口不兼容，当前仅支持第 1 版。")
    if code or "error" in reply:
        error = reply.get("error")
        raise Refused(ERRORS.get(error, UNAVAILABLE) if isinstance(error, str) else UNAVAILABLE)
    core = reply.get("core")
    rows = reply.get("modules")
    if (
        reply.get("read_only") is not True
        or reply.get("owns_first_login") is not False
        or not isinstance(core, dict)
        or core.get("package") != "sky-gallery"
        or not version(core.get("version"))
        or not isinstance(rows, dict)
        or not 1 <= len(rows) <= MAX_ROWS
    ):
        raise Refused(INVALID)
    items = [component(key, value, core["version"]) for key, value in rows.items()]
    items.sort(key=lambda row: (row["version"] is None, not row["selected"]))
    return {"core": core["version"], "items": items, "navigate": False}


def snapshot(token):
    try:
        before = installation()
        env = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "HOME": str(Path.home())}
        config = os.environ.get("XDG_CONFIG_HOME")
        if config and os.path.isabs(config):
            env["XDG_CONFIG_HOME"] = config
        started = clock_ms()
        raw, code = run([PROGRAM, "--catalogue-v1"], env, token)
        if installation() != before:
            raise Refused(CHANGED)
        return {**parse(raw, code), "at_ms": started}
    except FileNotFoundError:
        return {"error": "未安装 Gallery 或此版本尚无只读组件接口。"}
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"error": "读取 Gallery 组件超时，实时监控仍在运行。"}
    except Refused as exc:
        return {"error": str(exc)}
    except (OSError, RuntimeError, ValueError):
        return {"error": UNAVAILABLE}
