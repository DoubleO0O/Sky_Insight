"""Bounded, read-only configuration identity for one systemd service."""

import hashlib
import os
import re
import stat
from pathlib import Path


def unit_aliases(roots, name, names):
    """Find aliases even for collected units and links not yet reloaded."""
    if not roots or len(roots) > 256 or len(names) > 256:
        raise ValueError("unsupported unit search path or name count")
    if not all(os.path.isabs(root) for root in roots):
        raise ValueError("invalid unit search root")
    directories = {os.path.realpath(root) for root in roots}
    prefix, _, instance = name.partition("@")
    template = prefix + "@.service" if instance else None
    primary = None
    seen = set()
    links = {}
    inspected = 0
    for root in roots:
        try:
            entries = os.scandir(root)
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                inspected += 1
                if inspected > 16384:
                    raise ValueError("too many entries in unit search path")
                alias = entry.name
                if not alias.endswith(".service") or alias in seen:
                    continue
                # A higher-priority file or mask shadows lower-priority links.
                seen.add(alias)
                if alias == name or (primary is None and alias == template):
                    primary = Path(entry.path)
                if not entry.is_symlink():
                    continue
                target = os.readlink(entry.path)
                if not target.endswith(".service"):
                    continue
                directory, unit = os.path.split(os.path.join(root, target))
                # Resolve only the directory. The final component may itself
                # be an alias, or missing in a lower-priority directory.
                if alias != unit and os.path.realpath(directory) in directories:
                    links[alias] = unit

    reverse = {}
    for alias, unit in links.items():
        if instance and alias.endswith("@.service"):
            alias = alias.removesuffix(".service") + instance
            if alias in seen:
                continue
        if instance and unit.endswith("@.service"):
            if alias.partition("@")[2] != instance:
                continue
            unit = unit.removesuffix(".service") + instance
        if alias == name:
            raise ValueError("primary service has become an alias")
        reverse.setdefault(unit, []).append(alias)

    aliases = set()
    pending = list(names)
    while pending:
        for alias in reverse.pop(pending.pop(), ()):
            aliases.add(alias)
            if len(aliases) > 256:
                raise ValueError("too many unit aliases")
            pending.append(alias)
    # A prospective Alias= must not take another unit's name or complete
    # a dangling alias chain. Existing aliases of this unit are harmless.
    if instance:
        seen |= {
            unit.removesuffix(".service") + instance
            for unit in seen
            if unit.endswith("@.service")
        }
    return aliases, (seen | reverse.keys()) - aliases, primary


def install_files(roots, name, paths):
    """systemd install.c searches name.d, then template.d for an instance.

    Unlike runtime loading this does not use type-wide or dash-prefix dirs.
    For identical filenames the first directory wins, even for a /dev/null
    mask. The remaining drop-ins are read in filename order.
    """
    folders = [name + ".d"]
    if "@" in name:
        folders.append(name.partition("@")[0] + "@.service.d")
    order = [Path(root) / folder for folder in folders for root in roots]
    rank = {}
    for index, folder in enumerate(order):
        rank.setdefault(folder, index)
    selected = {}
    candidates = (p for p in paths if p.parent in rank and p.name.endswith(".conf"))
    for path in sorted(candidates, key=lambda p: rank[p.parent]):
        selected.setdefault(path.name, path)
    return [selected[key] for key in sorted(selected, key=os.fsencode)]


def logical_lines(data):
    """Join unescaped trailing backslashes, skipping whole comment lines."""
    line = bytearray()
    bom_seen = False
    # read_line_full() accepts both CR/LF orders as one separator. Iterate
    # instead of allocating a list for every short line in a large file.
    for match in re.finditer(rb"([^\r\n]*)(?:\r\n|\n\r|[\r\n]|$)", data):
        raw = match[1]
        if raw.lstrip(b" \t").startswith((b"#", b";")):
            continue
        if not bom_seen and raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
            bom_seen = True
        line.extend(raw)
        if (len(raw) - len(raw.rstrip(b"\\"))) % 2:
            line[-1] = 32
            continue
        yield line.decode("utf-8").strip(" \t")
        line.clear()
    if line:
        yield line.decode("utf-8").strip(" \t")


def install_aliases(files):
    """Return proposed aliases, or None if a single-unit change isn't safe."""
    aliases = set()
    for data in files:
        if b"\0" in data:
            return None
        inside = False
        for line in logical_lines(data):
            if line.startswith("["):
                inside = line == "[Install]"
                continue
            if not inside:
                continue
            key, equal, value = line.partition("=")
            key, value = key.rstrip(" \t"), value.lstrip(" \t")
            if not equal:
                continue
            # systemd v262.2 config_parse_also immediately queues each unit.
            # A later empty Also= cannot undo this, unlike Alias= (strv).
            if key == "Also" and value:
                return None
            if key == "Alias":
                if not value:
                    aliases.clear()
                if not value.isascii():
                    return None
                words = value.split(maxsplit=256)
                if len(words) > 256:
                    return None
                for word in words:
                    if len(word) >= 2 and word[0] in "\"'" and word[-1] == word[0]:
                        word = word[1:-1]
                    aliases.add(word)
                    if len(aliases) > 256:
                        return None
    return aliases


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


def revision(definition, roots, name, names, loaded, aliases):
    """Check install rules and hash the same bytes. Keep contents out of GTK."""
    effective = set(names).union(aliases)
    if len(effective) > 256 or len(loaded) > 256:
        raise ValueError("unsupported number of service names or files")
    paths = {Path(definition), *map(Path, loaded)} | drop_ins(roots, effective)
    if len(paths) > 256:
        raise ValueError("too many unit files")
    install = dict.fromkeys([Path(definition), *install_files(roots, name, paths)], b"")
    digest = hashlib.sha256()
    digest.update(repr((roots, sorted(names), sorted(aliases), loaded)).encode())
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
        if path in install:
            install[path] = data
    try:
        requested = install_aliases(install.values())
    except UnicodeDecodeError:
        requested = None
    return digest.hexdigest(), requested
