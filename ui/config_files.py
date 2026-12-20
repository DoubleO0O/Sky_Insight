"""Conditional replacement and removal of a small, already inspected Linux file."""

import ctypes
import errno
import os
import secrets
import stat
from contextlib import contextmanager

from publication import check_directory, parent_handle, publish_new, same, staging

NOREPLACE = 1
EXCHANGE = 2


class Conflict(Exception):
    """The approved revision is no longer current, or recovery needs attention."""


def identity(meta):
    # rename changes ctime even when the file's data and permissions are intact.
    return (
        meta.st_dev,
        meta.st_ino,
        meta.st_mode,
        meta.st_uid,
        meta.st_gid,
        meta.st_nlink,
        meta.st_size,
        meta.st_mtime_ns,
        meta.st_ctime_ns,
    )


def rename(source, name, destination, target, flags):
    """Never fall back to a clobbering rename on unsupported filesystems."""
    try:
        call = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "系统不支持安全替换") from exc
    call.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    call.restype = ctypes.c_int
    if call(source, os.fsencode(name), destination, os.fsencode(target), flags):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


@contextmanager
def workspace(directory):
    folder = ".sky-insight-recovery-" + secrets.token_hex(12)
    os.mkdir(folder, 0o700, dir_fd=directory)
    child = os.open(
        folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=directory
    )
    try:
        info = os.fstat(child)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Conflict("不能建立私有恢复目录，原文件已保留")
        yield child, folder
    finally:
        try:
            if same(directory, folder, child):
                try:
                    os.rmdir(folder, dir_fd=directory)
                except OSError as exc:
                    if exc.errno != errno.ENOTEMPTY:
                        raise
        finally:
            os.close(child)


def matches(fd, expected, *, moved=False):
    stamp, data = expected
    before = identity(os.fstat(fd))
    if before[:-1] != stamp[:-1] or (not moved and before != stamp):
        return False
    return os.pread(fd, len(data) + 1, 0) == data and identity(os.fstat(fd)) == before


def write(stream, data, mode):
    stream.write(data)
    stream.flush()
    os.fchmod(stream.fileno(), mode)
    os.fsync(stream.fileno())
    info = os.fstat(stream.fileno())
    stamp = identity(info)
    expected = stamp, data
    if (
        not matches(stream.fileno(), expected)
        or stat.S_IMODE(info.st_mode) != mode
        or info.st_uid != os.geteuid()
        or info.st_nlink > 1
    ):
        raise Conflict("写入内容或权限不一致，未提交更改")
    return expected


def change(path, previous, data, *, mode=0o600, before=None, after=None):
    """Check the file we actually displaced, not just the last path lookup.

    An exchange keeps the original available for rollback. A removal moves it
    to the private directory first. Never unlink the public name directly.
    """
    with parent_handle(path) as directory:
        parent = os.fstat(directory)
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
            raise Conflict("当前配置目录不属于本用户或允许其他用户写入")
        if previous is None:
            if data is None:
                raise ValueError("missing new file")
            with staging(directory) as (stream, name):
                staged = write(stream, data, mode)
                if before:
                    before()
                if not matches(stream.fileno(), staged):
                    raise Conflict("待保存的内容已变化")
                publish_new(path, directory, stream, name)
            return staged[0][:2]
        if (
            identity(os.stat(path.name, dir_fd=directory, follow_symlinks=False))
            != previous[0]
        ):
            raise Conflict("原文件已变化，请重新载入")
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb"), workspace(directory) as (work, folder):
            if not matches(fd, previous):
                raise Conflict("原文件已变化，请重新载入")
            return commit(
                path, directory, work, folder, fd, previous, data, mode, before, after
            )


def commit(path, directory, work, folder, fd, previous, data, mode, before, after):
    name = "original"
    new = None
    try:
        if data is not None:
            raw = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=work)
            new = os.fdopen(raw, "w+b")
            staged = write(new, data, mode)
        if before:
            before()
        check_directory(path, directory)
        if not same(directory, path.name, fd) or not matches(fd, previous):
            raise Conflict("原文件在保存前已变化，请重新载入")
        if new and (not same(work, name, raw) or not matches(raw, staged)):
            raise Conflict("待保存的文件已变化，未修改原件")
        rename(directory, path.name, work, name, EXCHANGE if new else NOREPLACE)
        try:
            check_directory(path, directory)
            if not same(work, name, fd) or not matches(fd, previous, moved=True):
                raise Conflict("保存期间原文件被替换或修改，请重新载入")
            if new and (
                not same(directory, path.name, raw)
                or not matches(raw, staged, moved=True)
            ):
                raise Conflict("保存期间目标已变化，请重新核对")
            if after:
                after()
            if not same(work, name, fd) or not matches(fd, previous, moved=True):
                raise Conflict("原文件仍在被修改，请重新载入")
            if new and (
                not same(directory, path.name, raw)
                or not matches(raw, staged, moved=True)
            ):
                raise Conflict("保存期间目标已变化，请重新核对")
            os.unlink(name, dir_fd=work)
            return staged[0][:2] if new else None
        except BaseException:
            try:
                if new and (
                    not same(directory, path.name, raw)
                    or not matches(raw, staged, moved=True)
                ):
                    raise Conflict("目标已被再次修改")
                rename(work, name, directory, path.name, EXCHANGE if new else NOREPLACE)
            except (OSError, Conflict) as exc:
                raise Conflict(
                    f"并发修改，未能自动还原。请核对原目录下的 {folder}/original"
                ) from exc
            raise
    finally:
        if new:
            try:
                if same(work, name, raw):
                    os.unlink(name, dir_fd=work)
            finally:
                new.close()
