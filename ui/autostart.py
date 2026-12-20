"""Reversible XDG autostart overrides. Never launch an entry or edit system files."""

import base64
import os
import re
import shutil
import stat
import tempfile
from configparser import ConfigParser
from configparser import Error as ParseError
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from services import Refused

LIMIT = 256 * 1024
MARKER = b"# Sky Insight autostart v1 "
OVERRIDE = (
    b"[Desktop Entry]\nType=Application\nName=Sky Insight override\nHidden=true\n"
)
GROUP = "Desktop Entry"
# Byte surrogates, control characters, line breaks and explicit direction
# overrides cannot be displayed as filenames. Keep legitimate Unicode spaces.
UNSAFE_TEXT = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]"
)


def digest(raw):
    return sha256(raw).hexdigest()


def check_basename(name):
    if not isinstance(name, str) or "/" in name or not name.endswith(".desktop"):
        raise Refused("无效的启动项名称")


@dataclass(frozen=True)
class Entry:
    path: Path
    data: bytes
    mode: int
    revision: str


def identity(meta):
    return (
        meta.st_dev,
        meta.st_ino,
        meta.st_mode,
        meta.st_uid,
        meta.st_nlink,
        meta.st_size,
        meta.st_mtime_ns,
        meta.st_ctime_ns,
    )


def read_entry(path, local):
    if path.parent.is_symlink() or path.is_symlink():
        raise Refused("符号链接只读")
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > LIMIT:
            raise Refused("不是可编辑的常规启动文件")
        if local and (meta.st_uid != os.geteuid() or meta.st_nlink != 1):
            raise Refused("所有者不符或文件有多个链接")
        data = stream.read(LIMIT + 1)
        if len(data) > LIMIT or b"\x00" in data:
            raise Refused("启动文件过大或含无效内容")
        stamp = identity(meta)
        if (
            len(data) != meta.st_size
            or identity(os.fstat(stream.fileno())) != stamp
            or identity(path.lstat()) != stamp
        ):
            raise Refused("读取时启动文件发生变化，请重新载入")
        revision = digest(
            os.fsencode(path) + b"\0" + repr(stamp).encode() + b"\0" + data
        )
        return Entry(path, data, stat.S_IMODE(meta.st_mode), revision)


def properties(data):
    parser = ConfigParser(
        interpolation=None, delimiters=("=",), comment_prefixes=("#",)
    )
    parser.optionxform = str
    parser.read_string(data.decode("utf-8"))
    if (
        GROUP not in parser
        or parser.defaults()
        or parser[GROUP].get("Type") != "Application"
    ):
        raise Refused("无效的桌面应用条目")
    fields = parser[GROUP]
    if fields.get("Hidden", "false") not in ("true", "false"):
        raise Refused("无法确认 Hidden 设置")
    return fields


def rewrite(data, enabled):
    """Retain original line endings and keys, including desktop actions."""
    lines = data.splitlines(keepends=True)
    inside = False
    index = None
    old = b""
    for i, line in enumerate(lines):
        if line.strip().startswith(b"["):
            inside = line.strip() == b"[Desktop Entry]"
            if inside:
                index = i + 1
        elif inside and re.match(rb"^\s*Hidden\s*=", line):
            old, index = line, i
            break
    if index is None or index > len(lines) or not lines[index - 1].endswith(b"\n"):
        raise Refused("无法安全修改此启动项")
    eol = b"\r\n" if b"\r\n" in data else b"\n"
    value = b"Hidden=false" if enabled else b"Hidden=true"
    lines[index : index + bool(old)] = [value + eol]
    body = b"".join(lines)
    payload = base64.b64encode(old).decode("ascii") or "-"
    output = (
        MARKER + f"{digest(data)} {digest(body)} {index} {payload}\n".encode() + body
    )
    # ConfigParser accepts a wider range of whitespace than the reversible
    # marker format. Reject ambiguous rewrites before offering the action.
    if len(output) > LIMIT:
        raise Refused("修改后的文件过大，原文件已保留")
    try:
        if original(output) == data and properties(output).get("Hidden") == (
            "false" if enabled else "true"
        ):
            return output
    except (ValueError, UnicodeError, ParseError, Refused):
        pass
    raise Refused("无法保证逐字节还原启动文件，此项只读")


def original(data):
    """Reconstruct the exact pre-edit bytes only if no outside change occurred."""
    if not data.startswith(MARKER):
        raise Refused("没有可恢复的修改")
    header, _, body = data[len(MARKER) :].partition(b"\n")
    try:
        before, after, offset, old = header.decode("ascii").split()
        if after != digest(body):
            raise ValueError
        if before == "-" and body == OVERRIDE and offset == old == "-":
            return None
        index = int(offset)
        lines = body.splitlines(keepends=True)
        if not 0 < index < len(lines) or not lines[index].startswith(b"Hidden="):
            raise ValueError
        saved = b"" if old == "-" else base64.b64decode(old, validate=True)
        if saved and not re.fullmatch(
            rb"[ \t]*Hidden[ \t]*=[ \t]*(true|false)[ \t]*(?:\r?\n)?", saved
        ):
            raise ValueError
        lines[index : index + 1] = [saved] if saved else []
        value = b"".join(lines)
        if digest(value) != before:
            raise ValueError
        return value
    except (UnicodeError, ValueError) as exc:
        raise Refused("修改后的文件已发生变化，无法自动还原") from exc


class DesktopEntries:
    def __init__(self, folders=None, desktops=None):
        if folders is None:
            home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
            if not home.is_absolute():
                home = Path.home() / ".config"
            system = (os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(":")
            folders = [
                home / "autostart",
                *(Path(d) / "autostart" for d in system if d.startswith("/")),
            ]
        self.folders = list(dict.fromkeys(folders))
        self.user = self.folders[0]
        self.desktops = (
            set(os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"))
            if desktops is None
            else desktops
        )

    def list(self):
        names = set()
        for folder in self.folders:
            try:
                names.update(
                    p.name for p in folder.iterdir() if p.name.endswith(".desktop")
                )
            except FileNotFoundError:
                continue
        return [self.detail(name) for name in sorted(names, key=str.casefold)]

    def locate(self, name, *, system_only=False):
        check_basename(name)
        if UNSAFE_TEXT.search(name):
            raise Refused("文件名含无效编码或不可显示字符，此项只读")
        for folder in self.folders[1:] if system_only else self.folders:
            path = folder / name
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            return read_entry(path, folder == self.user)
        if system_only:
            return None
        raise Refused("启动项已移除")

    def detail(self, name):
        check_basename(name)
        # Linux readdir can return surrogate-escaped bytes. Keep these out of
        # GTK and reserve '/' so a read-only label can never match a basename.
        printable = not UNSAFE_TEXT.search(name)
        item = {
            "name": name if printable else f"只读 / {name!r}",
            "title": name if printable else "文件名异常",
            "scope": "desktop",
            "protected": True,
            "enabled": None,
            "restore": False,
            "reason": "",
            "source": "",
            "revision": "",
            "restore_revision": "",
            "restore_note": "",
        }
        try:
            entry = self.locate(name)
            data = entry.data
            fields = properties(data)
            user = entry.path.parent == self.user
            item.update(
                source="用户" if user else "系统",
                revision=entry.revision,
            )
            stored = user and data.startswith(MARKER)
            previous = original(data) if stored else data
            title_fields = fields
            reasons = []
            if stored and previous is None:
                # Removing a personal Hidden=true entry exposes the first
                # matching system entry, whose command can change independently.
                fallback = self.locate(name, system_only=True)
                if fallback is None:
                    item["restore_revision"] = "absent"
                    note = "系统条目已不存在，还原只会移除个人禁用设置"
                else:
                    title_fields = properties(fallback.data)
                    item["restore_revision"] = fallback.revision
                    hidden = title_fields.get("Hidden", "false") == "true"
                    setting = "禁用" if hidden else "启用"
                    note = f"还原后将使用系统条目，自启动设置为{setting}"
                item["restore_note"] = note
                reasons.append(note)
            title = title_fields.get("Name[zh_CN]") or title_fields.get("Name") or name
            enabled = fields.get("Hidden", "false") == "false"
            only = set(fields.get("OnlyShowIn", "").split(";")) - {""}
            exclude = set(fields.get("NotShowIn", "").split(";")) - {""}
            if (only and not only & self.desktops) or exclude & self.desktops:
                reasons.append("不适用于当前桌面")
            if (program := fields.get("TryExec")) and not shutil.which(program):
                reasons.append("所需程序不可用")
            if fields.get("X-GNOME-Autostart-enabled") == "false":
                reasons.append("GNOME 单独禁用了此项")
            protected = (
                not stored and not enabled and (not user or not fields.get("Exec"))
            )
            if protected:
                reasons.append("原始条目不可直接启用")
            elif user and not stored:
                try:
                    rewrite(data, not enabled)
                except Refused as exc:
                    protected = True
                    reasons.append(str(exc))
            item.update(
                title=repr(title) if UNSAFE_TEXT.search(title) else title,
                enabled=enabled,
                protected=protected,
                restore=stored,
                reason=" · ".join(reasons),
            )
        except (OSError, ValueError, UnicodeError, ParseError, Refused) as exc:
            item["reason"] = (
                str(exc) if isinstance(exc, Refused) else "不可读或格式不兼容"
            )
        return item

    def perform(self, expected, action):
        name = expected["name"]
        before = self.detail(name)
        if before != expected or before["protected"]:
            raise Refused("条目已变化或受保护，未进行修改")
        entry = self.locate(name)
        if entry.revision != before["revision"]:
            raise Refused("文件已变化，未进行修改")
        data, mode = entry.data, entry.mode
        local = entry.path.parent == self.user
        if before["restore"] and action == "restore":
            output = original(data)
        elif not before["restore"] and action == (
            "disable" if before["enabled"] else "enable"
        ):
            if local:
                output = rewrite(data, action == "enable")
            else:
                output = MARKER + f"- {digest(OVERRIDE)} - -\n".encode() + OVERRIDE
        else:
            raise Refused("操作不适用于当前启动项")
        self.user.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.user.is_symlink() or self.user.stat().st_uid != os.geteuid():
            raise Refused("当前配置目录不属于本用户或是符号链接")
        dest = self.user / name
        if output is None:
            if not local or self.detail(name) != before:
                raise Refused("覆盖文件或原系统条目已改变，未还原")
            dest.unlink()  # Only the exact, program-created Hidden=true override.
        else:
            if len(output) > LIMIT:
                raise Refused("修改后的文件过大，原文件已保留")
            fd, filename = tempfile.mkstemp(prefix=".sky-insight-", dir=self.user)
            temporary = Path(filename)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(output)
                    stream.flush()
                    os.fchmod(stream.fileno(), mode & 0o777 if local else 0o600)
                    os.fsync(stream.fileno())
                if self.detail(name) != before:
                    raise Refused("条目在保存前已改变")
                if local:
                    os.replace(temporary, dest)
                else:
                    os.link(temporary, dest)
            finally:
                temporary.unlink(missing_ok=True)
        return self.detail(name)
