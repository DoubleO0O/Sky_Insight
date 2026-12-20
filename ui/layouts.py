"""Data-only monitor layouts, private settings files, and responsive grid positions."""

import json
import os
import re
import stat
from pathlib import Path

from config_files import Conflict, change, identity
from history import METRICS

COLOURS = ("#2764dc", "#11846b", "#d06b19", "#7555c7", "#c44163", "#0890ac")
RATES = (1, 2, 5, 10, 30)
MAX_PROFILES = 12
MAX_WINDOWS = 8
MAX_SIZE = 128 * 1024


class LayoutError(Exception):
    pass


def config_path(filename):
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not base.is_absolute():
        base = Path.home() / ".config"
    return base / "sky-insight" / filename


def card(metric, index):
    return {"metric": metric, "colour": COLOURS[index % len(COLOURS)], "w": 1, "h": 1, "view": "graph"}


def profile(name, metrics):
    return {"name": name, "opacity": 100, "refresh": 1, "monitor": "",
            "cards": [card(metric, i) for i, metric in enumerate(metrics)]}


def defaults():
    return {"version": 1, "restore": False, "windows": [], "selected": 0, "profiles": [
        profile("日常总览", ("cpu", "memory", "gpu", "disk_write", "net_down", "net_up")),
        profile("存储与网络", ("disk_read", "disk_write", "net_down", "net_up", "io_psi")),
        profile("压力分析", ("cpu", "cpu_psi", "memory", "mem_psi", "io_psi", "swap_out")),
    ]}


def validate(data):
    try:
        profiles = data["profiles"]
        if (set(data) != set(defaults()) or type(data["version"]) is not int or data["version"] != 1
                or not isinstance(profiles, list)
                or not 1 <= len(profiles) <= MAX_PROFILES or type(data["selected"]) is not int
                or not 0 <= data["selected"] < len(profiles) or type(data["restore"]) is not bool):
            raise ValueError
        names = set()
        for p in profiles:
            if set(p) != {"name", "opacity", "refresh", "monitor", "cards"}:
                raise ValueError
            name = p["name"].strip()
            if (not name or len(name) > 32 or not name.isprintable() or name.casefold() in names
                    or type(p["opacity"]) is not int or not 35 <= p["opacity"] <= 100
                    or type(p["refresh"]) is not int or p["refresh"] not in RATES
                    or not p["monitor"].isprintable() or len(p["monitor"]) > 120
                    or not isinstance(p["cards"], list) or not 1 <= len(p["cards"]) <= len(METRICS)):
                raise ValueError
            names.add(name.casefold())
            seen = set()
            for c in p["cards"]:
                if (set(c) != {"metric", "colour", "w", "h", "view"} or c["metric"] not in METRICS
                        or c["metric"] in seen or c["view"] not in ("number", "graph")
                        or not re.fullmatch(r"#[0-9A-Fa-f]{6}", c["colour"])
                        or any(type(c[k]) is not int or c[k] not in (1, 2) for k in ("w", "h"))):
                    raise ValueError
                seen.add(c["metric"])
        if not isinstance(data["windows"], list) or len(data["windows"]) > MAX_WINDOWS:
            raise ValueError
        for window in data["windows"]:
            if not isinstance(window, list) or len(window) != 2:
                raise ValueError
            index, mode = window
            if (type(index) is not int or not 0 <= index < len(profiles)
                    or mode not in ("window", "fullscreen", "mini")):
                raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise LayoutError("布局名称重复、参数无效或版本不兼容。原文件已保留。") from exc
    return data


def move(profile, source, target):
    cards = profile["cards"]
    if not 0 <= source < len(cards) or not 0 <= target < len(cards):
        raise LayoutError("卡片已变化，无法移动")
    cards.insert(target, cards.pop(source))


def places(cards, columns):
    """Pack left to right without changing the reading order on narrow displays."""
    if not 1 <= columns <= 8:
        raise LayoutError("无效的列数")
    result, occupied = [], set()
    pos = 0
    for item in cards:
        w, h = min(columns, item["w"]), item["h"]
        while True:
            y, x = divmod(pos, columns)
            pos += 1
            cells = {(i, j) for i in range(x, x+w) for j in range(y, y+h)}
            if x + w <= columns and not occupied.intersection(cells):
                result.append((x, y, w, h))
                occupied.update(cells)
                break
    return result


class LayoutFile:
    """Reject unfamiliar, replaced, or externally changed configuration files."""

    def __init__(self, path=None, *, initial=defaults, check=validate):
        self.path = path or config_path("screens.json")
        self.initial, self.check = initial, check
        self.loaded = False
        self.previous = None

    def _read(self):
        if self.path.parent.is_symlink():
            raise LayoutError("配置目录为符号链接，未读写")
        try:
            meta = self.path.lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or meta.st_nlink != 1 or meta.st_size > MAX_SIZE):
            raise LayoutError("配置文件不安全或过大，未读写")
        with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            opened = os.fstat(f.fileno())
            stamp = identity(meta)
            if stamp != identity(opened):
                raise LayoutError("配置文件已变化，请重新载入")
            raw = f.read(MAX_SIZE + 1)
            if (len(raw) != meta.st_size or identity(os.fstat(f.fileno())) != stamp
                    or identity(self.path.lstat()) != stamp):
                raise LayoutError("读取时配置文件已变化，请重新载入")
            return stamp, raw

    def load(self):
        self.loaded = False
        previous = self._read()
        try:
            result = self.initial() if previous is None else self.check(json.loads(previous[1]))
        except (ValueError, RecursionError) as exc:
            raise LayoutError("配置文件无法读取，已保留原件") from exc
        self.previous = previous
        self.loaded = True
        return result

    def save(self, data):
        if not self.loaded:
            raise LayoutError("尚未安全读取配置，未覆盖原文件")
        self.check(data)
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2).encode()
        if len(raw) > MAX_SIZE:
            raise LayoutError("配置过大，未保存")
        folder = self.path.parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or folder.stat().st_uid != os.geteuid():
            raise LayoutError("不能安全写入此配置目录")
        if self._read() != self.previous:
            raise LayoutError("配置已被其他程序修改，未覆盖原件。请重新载入。")
        try:
            published = change(self.path, self.previous, raw)
        except Conflict as exc:
            raise LayoutError(str(exc)) from exc
        saved = self._read()
        if not saved or saved[0][:2] != published or saved[1] != raw:
            raise LayoutError("配置在保存后已变化，请重新载入")
        self.previous = saved
