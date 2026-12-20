"""The packaged user unit can run only with an explicit, private consent file."""

import os
import stat

from config_files import Conflict, change, identity
from layouts import config_path

CONSENT = b"Sky Insight login memory recording v1\n"
SERVICE = "sky-insight-login.service"


class LoginError(Exception):
    pass


def safe(meta, *, directory=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(meta.st_mode) or meta.st_uid != os.geteuid()
            or meta.st_mode & (0o022 if directory else 0o077)
            or not directory and meta.st_nlink != 1):
        raise LoginError("登录设置权限不安全，未启用后台记录或改写文件。")


class Login:
    def __init__(self):
        self.path = config_path("login-enabled")
        self.loaded = False
        self.expected = None

    def _identity(self):
        try:
            safe(self.path.parent.lstat(), directory=True)
            meta = self.path.lstat()
        except FileNotFoundError:
            return None
        safe(meta)
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            current = os.fstat(stream.fileno())
            safe(current)
            stamp = identity(meta)
            if (identity(current) != stamp or stream.read(len(CONSENT) + 1) != CONSENT
                    or identity(os.fstat(fd)) != stamp or identity(self.path.lstat()) != stamp):
                raise LoginError("登录设置无法识别，已保留原件。")
            return stamp, CONSENT

    def active(self):
        self.expected = self._identity()
        self.loaded = True
        return self.expected is not None

    def change(self, enabled):
        if not self.loaded:
            self.active()
        if self._identity() != self.expected:
            raise LoginError("登录设置已被其他程序修改，请重新核对。")
        if enabled == (self.expected is not None):
            return
        if enabled:
            folder = self.path.parent
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            safe(folder.lstat(), directory=True)
        try:
            change(self.path, self.expected, CONSENT if enabled else None)
        except Conflict as exc:
            raise LoginError(str(exc)) from exc
        if self.active() != enabled:
            raise LoginError("登录设置未生效，请检查配置目录。")
