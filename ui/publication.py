"""Stage private files and publish from an open Linux file descriptor."""

import errno
import os
import secrets
import stat
from contextlib import contextmanager


def same(directory, name, fd):
    try:
        entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return os.path.samestat(entry, os.fstat(fd))


@contextmanager
def parent_handle(path):
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
    try:
        yield directory
    finally:
        os.close(directory)


def check_directory(path, directory):
    if not os.path.samestat(path.parent.lstat(), os.fstat(directory)):
        raise OSError(errno.ESTALE, "保存目录已变化")


def open_staging(directory):
    flags = getattr(os, "O_TMPFILE", 0)
    if flags:
        try:
            return os.open(".", os.O_RDWR | flags, 0o600, dir_fd=directory), None
        except OSError as exc:
            if exc.errno not in (errno.EOPNOTSUPP, errno.EINVAL, errno.EISDIR):
                raise
    name = ".sky-insight-" + secrets.token_hex(16)
    return os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory), name


def check_private(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("此位置不支持私有文件，请选择个人目录")


@contextmanager
def staging(directory):
    """Prefer an unnamed inode. Never unlink a replacement at a fallback name."""
    fd, name = open_staging(directory)
    with os.fdopen(fd, "w+b") as stream:
        try:
            check_private(fd)
            yield stream, name
        finally:
            if name and same(directory, name, fd):
                os.unlink(name, dir_fd=directory)


def publish_new(path, directory, stream, name):
    """An existing destination, including a symlink, is always a conflict."""
    fd = stream.fileno()
    check_private(fd)
    if name and not same(directory, name, fd):
        raise OSError(errno.ESTALE, "临时文件已变化")
    if os.fstat(fd).st_nlink != int(name is not None):
        raise OSError(errno.ESTALE, "临时文件链接已变化")
    check_directory(path, directory)
    # A destination dir_fd makes Python use linkat(AT_SYMLINK_FOLLOW). Never
    # resolve the staging filename a second time as the source of the link.
    os.link(f"/proc/self/fd/{fd}", path.name, dst_dir_fd=directory, follow_symlinks=True)
    if not same(directory, path.name, fd):
        raise OSError(errno.ESTALE, "目标文件已变化，请核对")
    check_directory(path, directory)
