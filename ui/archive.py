"""Private, opt-in SQLite history. All I/O is owned by dedicated workers."""

import json
import math
import os
import secrets
import shutil
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from hashlib import sha256
from pathlib import Path

from history import Consumer, Point

APPLICATION = 0x53494E53
VERSION = 3
V1_FIELDS = Point.__slots__.index("sources") + 1
V2_FIELDS = Point.__slots__.index("sensor_ms") + 1
RECORD_FIELDS = {1: V1_FIELDS, 2: V2_FIELDS, VERSION: len(Point.__slots__)}
MAX_RECORD = 256 * 1024
MAX_PAGE_BYTES = 6 * 1024 * 1024
RESERVE = 32 * 1024 * 1024
META = "CREATE TABLE identity (token TEXT NOT NULL)"
SAMPLES = (
    "CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "clock INTEGER NOT NULL, wall INTEGER NOT NULL, data BLOB NOT NULL, digest BLOB NOT NULL)"
)


class ArchiveError(Exception):
    """A safe, user-facing explanation for stopping the archive only."""


class Full(ArchiveError):
    pass


@dataclass(frozen=True, slots=True)
class Policy:
    period: int = 5
    span: int = 86400
    limit: int = 64 * 1024 * 1024
    circular: bool = False

    def __post_init__(self):
        if not (
            1 <= self.period <= 3600
            and self.period <= self.span <= 366 * 86400
            and 65536 <= self.limit <= 8 * 1024**3
        ):
            raise ValueError("invalid archive policy")


@dataclass(frozen=True, slots=True)
class Page:
    points: tuple
    first: int
    last: int
    proof: tuple
    earlier: bool
    later: bool
    source: tuple


def encode(point, *, version=VERSION):
    # Only Point and Consumer fields can reach disk. A live procfs frame,
    # process arguments, paths, descriptors and socket peers are never stored.
    values = astuple(point)
    return json.dumps(
        values[: RECORD_FIELDS[version]], ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def _string(value, size=128):
    return isinstance(value, str) and len(value) <= size and value.isprintable()


def _uint(value):
    return type(value) is int and 0 <= value < 2**63


def _metric(value):
    return value is None or (type(value) in (float, int) and 0 <= value < 1e30 and math.isfinite(value))


def _interval(previous, point):
    # Wall time can jump by days. Never infer a long outage from it.
    delta = point.elapsed_ms - previous.elapsed_ms
    if (
        point.boot != previous.boot
        or delta < 0
        or point.seq <= previous.seq
        or point.gap == "重新开始长期记录"
    ):
        return point.window_ms or 0
    return delta


def _checked_sample(row):
    key, clock, wall, payload, proof = row
    if (
        not _uint(key)
        or not key
        or not _uint(clock)
        or not _uint(wall)
        or not isinstance(payload, bytes)
        or sha256(payload).digest() != proof
    ):
        raise ArchiveError("记录或保留时间校验失败，未覆盖旧记录")
    point = decode(payload)
    if point.wall_ms != wall or (key == 1 and clock != 0):
        raise ArchiveError("记录时间与采样内容不一致，未覆盖旧记录")
    return clock, point


def decode(data):
    try:
        if not isinstance(data, bytes) or len(data) > MAX_RECORD:
            raise ValueError
        values = json.loads(data)
        if (
            not isinstance(values, list)
            or len(values) not in RECORD_FIELDS.values()
            or not isinstance(values[V1_FIELDS - 2], list)
            or len(values[V1_FIELDS - 2]) > 1024
            or not isinstance(values[V1_FIELDS - 1], list)
        ):
            raise ValueError
        base = values[:V1_FIELDS]
        tasks = tuple(Consumer(*t) for t in base[-2])
        for t in tasks:
            if (
                not _uint(t.pid)
                or not _uint(t.start)
                or not _string(t.name)
                or type(t.pinned) is not bool
                or not all(_metric(v) for v in (t.cpu, t.rss, t.read, t.write))
                or (t.application is not None and not _string(t.application))
                or (t.app_name is not None and not _string(t.app_name, 256))
            ):
                raise ValueError
        point = Point(*base[:-2], tasks, tuple(base[-1]), *values[V1_FIELDS:])
        if (
            not _uint(point.seq)
            or not _uint(point.wall_ms)
            or point.wall_ms > 253402300798000
            or not _uint(point.elapsed_ms)
            or not _string(point.boot)
            or (point.window_ms is not None and not _uint(point.window_ms))
            or (point.gap is not None and not _string(point.gap))
            or not all(_metric(v) for v in base[6:-2])
            or not _metric(point.swap_in)
            or not _metric(point.cpu_mhz)
            or (point.cpu_ticks is None) != (point.cpu_expected is None)
            or (
                point.cpu_ticks is not None
                and (
                    not _uint(point.cpu_ticks) or not _metric(point.cpu_expected) or point.cpu_expected <= 0
                )
            )
            or any(
                v is not None and (type(v) not in (int, float) or not -273.15 <= v <= 250)
                for v in (point.cpu_temp, point.gpu_temp)
            )
            or (
                point.sensor_ms is not None
                and (not _uint(point.sensor_ms) or point.sensor_ms > 253402300798000)
            )
            or len(point.sources) != 3
            or not all(_uint(v) for v in point.sources[:2])
            or (point.sources[2] is not None and not _string(point.sources[2], 256))
        ):
            raise ValueError
        return point
    except (TypeError, ValueError, IndexError, OverflowError, RecursionError) as exc:
        raise ArchiveError("记录内容损坏，已保留原文件") from exc


def _private_stat(path, directory=False):
    meta = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not kind(meta.st_mode)
        or meta.st_uid != os.geteuid()
        or meta.st_mode & 0o077
        or (not directory and meta.st_nlink != 1)
    ):
        raise ArchiveError("记录目录或文件不满足当前用户独占要求，请选择支持 Linux 权限的本地目录")
    return meta


def _private(path, directory=False):
    meta = _private_stat(path, directory)
    return meta.st_dev, meta.st_ino


def open_file(root, policy, *, create=False, write=False):
    root = Path(root)
    folder = root / "sky-insight-history"
    path = folder / "samples.sqlite3"
    if not root.is_absolute():
        raise ArchiveError("请选择绝对路径")
    if create:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not folder.is_dir():
        raise ArchiveError("所选位置还没有长期记录")
    _private(folder, directory=True)
    new = False
    if create:
        if shutil.disk_usage(folder).free < RESERVE + 65536:
            raise Full("可用空间不足，未开始写入")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            new = True
    elif not path.is_file():
        raise ArchiveError("所选位置没有可读取的记录文件")
    identity = _private(path)
    for suffix in ("-journal", "-wal", "-shm"):
        side = folder / (path.name + suffix)
        if os.path.lexists(side):
            _private(side)
    mode = "rw" if create or write else "ro"
    db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, isolation_level=None, timeout=0.5)
    try:
        if identity != _private(path):
            raise ArchiveError("记录文件在打开时发生变化")
        return Archive(db, policy, create=new, path=path, identity=identity, readonly=mode == "ro")
    except BaseException:
        db.close()
        raise


class Archive:
    def __init__(self, db, policy, *, create=False, path=None, identity=None, readonly=False):
        self.db, self.policy, self.path, self.identity = db, policy, path, identity
        self._session = object()
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("PRAGMA cache_size=-1024")
        self.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_RECORD + 1024)
        if create:
            with self.transaction():
                self.db.execute(f"PRAGMA application_id={APPLICATION}")
                self.db.execute(f"PRAGMA user_version={VERSION}")
                self.db.execute(META)
                self.db.execute(SAMPLES)
                self.db.execute("INSERT INTO identity VALUES (?)", (secrets.token_hex(16),))
        self.version = self.scalar("PRAGMA user_version")
        if self.scalar("PRAGMA application_id") != APPLICATION or self.version not in RECORD_FIELDS:
            raise ArchiveError("不是兼容的记录文件。未尝试升级或覆盖，请保留原件。")
        schema = dict(db.execute("SELECT name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
        if schema != {"identity": META, "samples": SAMPLES} or self.scalar("PRAGMA quick_check(1)") != "ok":
            raise ArchiveError("记录文件检查失败，未覆盖原记录")
        self.token = self.scalar("SELECT token FROM identity")
        if not _string(self.token) or len(self.token) != 32:
            raise ArchiveError("记录文件标识无效")
        self.page_size = self.scalar("PRAGMA page_size")
        if not readonly:
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            pages = policy.limit // self.page_size
            if not self.scalar("PRAGMA journal_mode") in ("memory", "delete"):
                raise ArchiveError("文件日志格式不兼容，请先备份现有记录")
            if self.scalar(f"PRAGMA max_page_count={pages}") > pages:
                raise Full("已有记录超过所选空间上限，请调大上限或另选目录")

    def scalar(self, sql):
        row = self.db.execute(sql).fetchone()
        if not row:
            raise ArchiveError("记录文件结构不完整")
        return row[0]

    @contextmanager
    def transaction(self, *, write=True):
        if self.path is not None:
            _private(self.path.parent, directory=True)
            if _private(self.path) != self.identity:
                raise ArchiveError("文件已被替换，停止使用原位置")
        self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        finally:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")

    def append(self, point):
        # Keep an existing v1 archive readable by the previous package.
        # Only new databases use the extended readings.
        data = encode(point, version=self.version)
        if len(data) > MAX_RECORD or len(point.tasks) > 1024:
            raise Full("单个采样点过大，请减少固定关注的进程")
        decode(data)
        if self.path and shutil.disk_usage(self.path.parent).free < RESERVE + len(data) * 2:
            raise Full("可用磁盘空间不足。已停止长期记录，保留现有数据。")
        try:
            self._insert(point, data)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                raise
            if not self.policy.circular:
                raise Full("已达到空间上限，未覆盖旧记录") from exc
            # A FULL error rolls back the transaction. Expire old rows and
            # insert atomically so any second failure keeps the original set.
            try:
                self._insert(point, data, reclaim=True)
            except sqlite3.OperationalError as retry:
                raise Full("空间不足，无法安全替换，已保留原记录") from retry

    def _insert(self, point, data, reclaim=False):
        with self.transaction():
            if self.token != self.scalar("SELECT token FROM identity"):
                raise ArchiveError("记录已由其他会话清除，停止写入")
            tail = self.db.execute(
                "SELECT id,clock,wall,data,digest FROM samples ORDER BY id DESC LIMIT 2"
            ).fetchall()
            clock = 0
            if tail:
                latest = _checked_sample(tail[0])
                if len(tail) > 1:
                    self._check_interval(_checked_sample(tail[1]), latest)
                last_clock, last = latest
                clock = last_clock + _interval(last, point)
                first = self.scalar("SELECT clock FROM samples ORDER BY id LIMIT 1")
                if not _uint(clock) or not _uint(first) or first > last_clock:
                    raise ArchiveError("记录保留时间无效，未覆盖旧记录")
                cutoff = clock - self.policy.span * 1000
                if cutoff >= first and not self.policy.circular:
                    raise Full("已达到记录时长，未覆盖旧记录")
                if cutoff >= first or reclaim:
                    self._expire(cutoff, len(data) + 3 * self.page_size if reclaim else 0)
            self.db.execute(
                "INSERT INTO samples(clock,wall,data,digest) VALUES (?,?,?,?)",
                (clock, point.wall_ms, data, sha256(data).digest()),
            )

    def _check_interval(self, previous, current):
        before, last = previous
        clock, point = current
        if clock - before == _interval(last, point):
            return
        # The original v1 recorder used positive wall deltas. Existing
        # archives can contain both conventions without a schema upgrade.
        if self.version == 1 and clock - before == max(0, point.wall_ms - last.wall_ms):
            return
        raise ArchiveError("记录间隔与采样内容不一致，未覆盖旧记录")

    def _expire(self, cutoff, required):
        # Never delete an arbitrary set of rows by an unchecked clock column.
        # Validate the oldest consecutive prefix and the first retained sample
        # inside the same write transaction. Leave all rows on any failure.
        if not self.policy.circular:
            raise Full("未允许覆盖旧记录")
        previous = through = None
        for row in self.db.execute("SELECT id,clock,wall,data,digest FROM samples ORDER BY id"):
            current = _checked_sample(row)
            if previous is not None:
                self._check_interval(previous, current)
            if current[0] > cutoff and required <= 0:
                break
            through = row[0]
            required -= len(row[3])
            previous = current
        if through is not None:
            self.db.execute("DELETE FROM samples WHERE id<=?", (through,))

    def stats(self):
        return {
            "count": self.scalar("SELECT count(*) FROM samples"),
            "bytes": self.scalar("PRAGMA page_count") * self.page_size,
        }

    def _clear_proof(self, maximum):
        # A backup can have the same token and highest row id as its source.
        # Capture the file revision while holding the SQLite transaction.
        # Do not open and close a second descriptor here: that can release
        # process-wide POSIX locks held by SQLite.
        if self.path is None:
            revision = self._session, self.db.total_changes, self.scalar("PRAGMA data_version")
        else:
            meta = _private_stat(self.path)
            if (meta.st_dev, meta.st_ino) != self.identity:
                raise ArchiveError("记录文件已被替换，请重新打开")
            revision = self.path, self.identity, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns
        return self.scalar("SELECT token FROM identity"), maximum, revision

    def page(self, *, before=None, after=None, count=900):
        return self.page_with_stats(before=before, after=after, count=count)[0]

    def page_with_stats(self, *, before=None, after=None, count=900):
        """Keep the count and the selected rows in the same SQLite snapshot."""
        if (before is not None and after is not None) or not 1 <= count <= 1800:
            raise ValueError("invalid archive page")
        ascending = after is not None
        sql = (
            "SELECT id,data,digest FROM samples WHERE id>? ORDER BY id LIMIT ?"
            if ascending
            else "SELECT id,data,digest FROM samples WHERE id<? ORDER BY id DESC LIMIT ?"
        )
        marker = after if ascending else before if before is not None else 2**63 - 1
        result, used = [], 0
        with self.transaction(write=False):
            minimum = self.scalar("SELECT min(id) FROM samples") or 0
            maximum = self.scalar("SELECT max(id) FROM samples") or 0
            clear_proof = self._clear_proof(maximum)
            stats = self.stats()
            for key, data, proof in self.db.execute(sql, (marker, count)):
                if not isinstance(data, bytes) or sha256(data).digest() != proof:
                    raise ArchiveError("记录校验失败，原文件已保留")
                used += len(data)
                if used > MAX_PAGE_BYTES:
                    break
                result.append((key, decode(data)))
        if not ascending:
            result.reverse()
        first = result[0][0] if result else 0
        last = result[-1][0] if result else 0
        # Writes may advance the tail between pages. Clearing the library or
        # replacing its file must invalidate even a numerically valid cursor.
        source = (clear_proof[0], self.identity if self.path is not None else self._session)
        page = Page(
            tuple(p for _, p in result),
            first,
            last,
            clear_proof,
            first > minimum,
            last < maximum,
            source,
        )
        return page, stats

    def clear(self, proof):
        with self.transaction():
            maximum = self.scalar("SELECT max(id) FROM samples") or 0
            if proof != self._clear_proof(maximum):
                raise ArchiveError("记录已改变，请重新打开并确认清除")
            self.db.execute("DELETE FROM samples")
            self.db.execute("UPDATE identity SET token=?", (secrets.token_hex(16),))
        self.token = self.scalar("SELECT token FROM identity")

    def close(self):
        self.db.close()
