"""Bounded, read-only configuration identity for one systemd service."""

import hashlib
import os
import stat
from pathlib import Path


def drop_in_names(names):
    result = {"service.d"}
    for name in names:
        if not name.endswith(".service") or "/" in name or len(name) > 255:
            raise ValueError("invalid service name")
        result.add(name + ".d")
        prefix, marker, _ = name.removesuffix(".service").partition("@")
        if marker:
            result.add(prefix + "@.service.d")
        # A drop-in for e.g. foo-.service also applies to foo-bar.service.
        while "-" in prefix:
            prefix = prefix.rsplit("-", 1)[0]
            result.add(prefix + "-.service.d")
    return result


def drop_ins(roots, names):
    # DropInPaths only covers the manager's last load. A stopped unit may
    # already have been collected and a new file may not yet be loaded.
    folders = drop_in_names(names)
    if not roots or len(roots) * len(folders) > 4096:
        raise ValueError("unsupported unit search path")
    files = set()
    inspected = 0
    for root in roots:
        base = Path(root)
        if not base.is_absolute():
            raise ValueError("invalid unit search root")
        for folder in folders:
            try:
                entries = os.scandir(base / folder)
            except FileNotFoundError:
                continue
            with entries:
                for entry in entries:
                    inspected += 1
                    if inspected > 4096:
                        raise ValueError("too many drop-in entries")
                    if entry.name.endswith(".conf") and not entry.name.startswith("."):
                        files.add(Path(entry.path))
    return files


def identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def revision(definition, roots, names, loaded):
    """Keep only a digest. Never send unit contents through the GUI helpers."""
    if len(names) > 256 or len(loaded) > 256:
        raise ValueError("unsupported number of service names or files")
    paths = {Path(definition), *map(Path, loaded)} | drop_ins(roots, names)
    if len(paths) > 256:
        raise ValueError("too many unit files")
    digest = hashlib.sha256()
    digest.update(repr((roots, sorted(names), loaded)).encode())
    remaining = 4 * 1024 * 1024
    for path in sorted(paths):
        if not path.is_absolute():
            raise ValueError("missing unit definition")
        link = identity(path.lstat())
        info = path.stat()
        stamp = identity(info)
        digest.update(repr((os.fsencode(path), link, stamp)).encode())
        if (
            stat.S_ISCHR(info.st_mode)
            and path != Path(definition)
            and path.resolve() == Path("/dev/null")
        ):
            # A distribution drop-in may be explicitly masked by the user.
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > remaining:
            raise ValueError("cannot verify unit file")
        resolved = path.resolve(strict=True)
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if identity(os.fstat(fd)) != stamp:
                raise ValueError("unit changed before reading")
            data = stream.read(info.st_size + 1)
            if (
                len(data) != info.st_size
                or identity(os.fstat(fd)) != stamp
                or identity(path.stat()) != stamp
                or identity(path.lstat()) != link
            ):
                raise ValueError("unit changed while reading")
        remaining -= len(data)
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()
