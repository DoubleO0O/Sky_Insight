import dataclasses
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from archive import Archive, ArchiveError, Full, Policy, decode, encode, open_file
from history import digest
from test_history import sample


def point(seq):
    return digest(sample(seq), set())


class ArchiveTests(unittest.TestCase):
    def test_paging_identity_survives_append_but_not_clear(self):
        store = self.storage(span=3, circular=True)
        for seq in range(3):
            store.append(point(seq))
        original, info = store.page_with_stats(count=2)
        self.assertEqual(info["count"], 3)
        self.assertTrue(original.earlier)
        store.append(point(3))
        empty, info = store.page_with_stats(before=original.first)
        self.assertFalse(empty.points)
        self.assertEqual(info["count"], 3)
        self.assertEqual(empty.source, original.source)
        self.assertNotEqual(empty.proof, original.proof)
        store.clear(empty.proof)
        store.append(point(4))
        fresh, info = store.page_with_stats(after=original.last)
        self.assertEqual(info["count"], 1)
        self.assertGreater(fresh.first, info["count"])
        self.assertNotEqual(fresh.source, original.source)

    def test_v2_keeps_its_payload_and_new_archives_retain_clock_evidence(self):
        frame = sample(3)
        frame["cpu"] = {"busy": None, "elapsed_ticks": 274, "expected_ticks": 400}
        original = digest(frame, set())
        self.assertEqual(decode(encode(original)), original)
        self.assertIn("计时异常", decode(encode(original)).cpu_warning)
        old = self.storage()
        old.db.execute("PRAGMA user_version=2")
        v2 = Archive(old.db, old.policy)
        v2.append(original)
        stored = v2.page().points[0]
        self.assertIsNone(stored.cpu)
        self.assertFalse(stored.cpu_warning)
        self.assertEqual(encode(stored, version=2), v2.scalar("SELECT data FROM samples"))
        self.assertEqual(v2.scalar("PRAGMA user_version"), 2)

    def test_invalid_or_partial_tick_pairs_are_not_accepted(self):
        for ticks, expected in ((-1, 400), (1, 0), (None, 50), (1, None), (True, 7), (1, "40")):
            with self.subTest(ticks=ticks, expected=expected), self.assertRaises(ArchiveError):
                decode(encode(dataclasses.replace(point(1), cpu_ticks=ticks, cpu_expected=expected)))

    def storage(self, **changes):
        policy = Policy(**{"span": 90, "period": 1, "limit": 1024 * 1024, **changes})
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        return Archive(db, policy, create=True)

    def test_round_trip_preserves_identity_peak_missing_values_and_time(self):
        value = point(17)
        self.assertEqual(decode(encode(value)), value)
        a = self.storage()
        for n in range(6):
            a.append(point(n))
        self.assertEqual(a.page().points, tuple(point(i) for i in range(6)))

    def test_default_limit_refuses_the_next_write_without_overwriting(self):
        a = self.storage(span=3)
        for n in range(3):
            a.append(point(n))
        with self.assertRaises(Full):
            a.append(point(3))
        self.assertEqual([p.seq for p in a.page().points], [0, 1, 2])

    def test_existing_v1_database_keeps_its_original_schema_and_payload_on_append(self):
        a = self.storage()
        a.db.execute("PRAGMA user_version=1")
        v1 = Archive(a.db, a.policy)
        enriched = dataclasses.replace(point(1), sensor_ms=123456, swap_in=4096, cpu_mhz=2000)
        v1.append(enriched)
        self.assertEqual(v1.scalar("PRAGMA user_version"), 1)
        self.assertEqual(v1.scalar("SELECT data FROM samples"), encode(enriched, version=1))
        self.assertEqual(v1.page().points, (point(1),))
        other = self.storage()
        other.append(enriched)
        self.assertEqual(other.page().points, (enriched,))

    def test_wall_clock_jump_cannot_evict_a_whole_ring_or_extend_its_budget(self):
        a = self.storage(span=3, circular=True)
        a.append(point(0))
        for seq, offset in ((1, 86400000), (2, -86400000)):
            a.append(digest(sample(seq, offset=offset), set()))
        self.assertEqual([p.seq for p in a.page().points], [0, 1, 2])
        a.append(digest(sample(3, offset=-86400000), set()))
        self.assertEqual([p.seq for p in a.page().points], [1, 2, 3])

    def test_opt_in_wrap_discards_only_the_expired_part(self):
        a = self.storage(span=3, circular=True)
        for n in range(5):
            a.append(point(n))
        self.assertEqual([p.seq for p in a.page().points], [2, 3, 4])

    def test_reopening_an_old_relative_clock_does_not_purge_previous_records(self):
        a = self.storage(span=3, circular=True)
        a.append(point(1))
        resumed = dataclasses.replace(point(18), elapsed_ms=123456789, gap="重新开始长期记录")
        a.append(resumed)
        self.assertEqual(a.page().points, (point(1), resumed))

    def test_corrupt_latest_timestamp_stops_expiration(self):
        a = self.storage(span=1, circular=True)
        a.append(point(1))
        a.db.execute("UPDATE samples SET data=x'00'")
        with self.assertRaises(ArchiveError):
            a.append(point(2))
        self.assertEqual(a.db.execute("SELECT data FROM samples").fetchall(), [(b"\0",)])

    def test_damaged_retention_clock_cannot_expire_unrelated_samples(self):
        for target, value in ((5, 1000000), (5, 2**63 - 1), (4, -1), (1, -1000000), (2, "bad")):
            with self.subTest(target=target, value=value):
                a = self.storage(span=5, circular=True)
                for seq in range(5):
                    a.append(point(seq))
                a.db.execute("UPDATE samples SET clock=? WHERE id=?", (value, target))
                before = a.db.execute("SELECT * FROM samples ORDER BY id").fetchall()
                with self.assertRaises(ArchiveError):
                    a.append(point(5))
                self.assertEqual(a.db.execute("SELECT * FROM samples ORDER BY id").fetchall(), before)

    def test_damage_in_expiring_prefix_stops_both_time_and_space_reclamation(self):
        for change in ("data=x'00'", "wall=wall+1", "digest=x'00'"):
            for reclaim in (False, True):
                with self.subTest(change=change, reclaim=reclaim):
                    a = self.storage(span=60 if reclaim else 4, circular=True)
                    for seq in range(4):
                        a.append(point(seq))
                    a.db.execute(f"UPDATE samples SET {change} WHERE id=1")
                    before = a.db.execute("SELECT * FROM samples ORDER BY id").fetchall()
                    with self.assertRaises(ArchiveError):
                        a._insert(point(4), encode(point(4)), reclaim=reclaim)
                    self.assertEqual(a.db.execute("SELECT * FROM samples ORDER BY id").fetchall(), before)

    def test_change_in_middle_of_retention_order_never_deletes_a_non_prefix(self):
        a = self.storage(span=6, circular=True)
        for seq in range(6):
            a.append(point(seq))
        a.db.execute("UPDATE samples SET clock=0 WHERE id=4")
        a.append(point(6))
        self.assertEqual(
            [r[0] for r in a.db.execute("SELECT id FROM samples ORDER BY id")], [2, 3, 4, 5, 6, 7]
        )
        a.append(point(7))
        with self.assertRaises(ArchiveError):
            a.append(point(8))

    def test_invalid_metadata_never_turns_into_an_unhandled_recorder_error(self):
        for value in (2**63 - 1, "not-a-time", -1, 0.5):
            with self.subTest(value=value):
                a = self.storage()
                a.append(point(1))
                a.db.execute("UPDATE samples SET clock=?", (value,))
                with self.assertRaises(ArchiveError):
                    a.append(point(2))

    def test_early_v1_wall_clock_records_can_be_reopened_and_expired_in_order(self):
        source = self.storage(span=3, circular=True)
        source.db.execute("PRAGMA user_version=1")
        old = Archive(source.db, source.policy)
        old.append(point(1))
        old.append(dataclasses.replace(point(2), wall_ms=point(1).wall_ms + 1100))
        old.db.execute("UPDATE samples SET clock=1100 WHERE id=2")
        reopened = Archive(source.db, source.policy)
        for seq in (3, 4, 5):
            reopened.append(point(seq))
        self.assertEqual([p.seq for p in reopened.page().points], [3, 4, 5])
        self.assertEqual(reopened.scalar("PRAGMA user_version"), 1)

    def test_failed_expiration_in_file_leaves_all_original_bytes_and_readable_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "record.sqlite3"
            policy = Policy(period=1, span=4, circular=True)
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                a = Archive(db, policy, create=True)
                for seq in range(4):
                    a.append(point(seq))
                db.execute("UPDATE samples SET clock=50000000 WHERE id=4")
            before = path.read_bytes()
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                a = Archive(db, policy)
                with self.assertRaises(ArchiveError):
                    a.append(point(4))
                self.assertEqual(a.page().points, tuple(point(i) for i in range(4)))
            self.assertEqual(path.read_bytes(), before)

    def test_failed_write_rolls_back_expiration(self):
        a = self.storage(span=1, circular=True)
        a.append(point(1))
        a.db.execute("CREATE TRIGGER fail BEFORE INSERT ON samples BEGIN SELECT RAISE(ABORT, 'no'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            a.append(point(2))
        self.assertEqual(a.page().points, (point(1),))

    def test_clear_requires_unchanged_database_identity_and_latest_id(self):
        a = self.storage()
        a.append(point(1))
        stamp = a.page().proof
        a.append(point(2))
        with self.assertRaises(ArchiveError):
            a.clear(stamp)
        a.clear(a.page().proof)
        self.assertFalse(a.page().points)
        a.append(point(5))
        with self.assertRaises(ArchiveError):
            a.clear(stamp)

    def test_clear_cannot_cross_a_backup_with_the_same_token_and_last_id(self):
        original = self.storage()
        original.append(point(1))
        proof = original.page().proof
        copy = self.storage()
        original.db.backup(copy.db)
        restored = Archive(copy.db, copy.policy)
        self.assertEqual(restored.token, original.token)
        self.assertEqual(restored.page().last, original.page().last)
        with self.assertRaises(ArchiveError):
            restored.clear(proof)
        self.assertEqual(restored.page().points, (point(1),))
        self.assertEqual(original.page().points, (point(1),))

    def test_clear_rejects_a_changed_sample_even_if_last_id_stays_the_same(self):
        a = self.storage()
        for n in range(3):
            a.append(point(n))
        proof = a.page().proof
        a.db.execute("UPDATE samples SET clock=clock+1 WHERE id=2")
        with self.assertRaises(ArchiveError):
            a.clear(proof)
        self.assertEqual(a.stats()["count"], 3)

    def test_clear_is_bound_to_the_previewed_file_and_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            if root.stat().st_mode & 0o077:
                with self.assertRaises(ArchiveError):
                    open_file(root, Policy(), create=True)
                return
            with closing(open_file(root, Policy(), create=True)) as store:
                store.append(point(1))
                store.append(point(2))
                path = store.path
            with closing(open_file(root, Policy())) as reader:
                preview = reader.page()
                proof = preview.proof
            backup = path.with_suffix(".backup")
            backup.touch(mode=0o600, exist_ok=False)
            backup.write_bytes(path.read_bytes())
            self.assertNotEqual(path.stat().st_ino, backup.stat().st_ino)
            os.replace(backup, path)
            original = path.read_bytes()
            with closing(open_file(root, Policy(), write=True)) as writer:
                self.assertNotEqual(writer.page().source, preview.source)
                with self.assertRaises(ArchiveError):
                    writer.clear(proof)
                proof = writer.page().proof
            self.assertEqual(path.read_bytes(), original)
            stamp = path.stat()
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
            with closing(open_file(root, Policy(), write=True)) as writer, self.assertRaises(ArchiveError):
                writer.clear(proof)
            self.assertEqual(path.read_bytes(), original)
            with closing(open_file(root, Policy())) as reader:
                proof = reader.page().proof
            with closing(open_file(root, Policy(), write=True)) as writer:
                writer.clear(proof)
                self.assertFalse(writer.page().points)

    def test_paged_read_is_bounded_and_has_no_gaps_or_duplicates(self):
        a = self.storage()
        for n in range(13):
            a.append(point(n))
        last = a.page(count=5)
        mid = a.page(before=last.first, count=5)
        first = a.page(before=mid.first, count=5)
        self.assertEqual([p.seq for p in first.points + mid.points + last.points], list(range(13)))
        self.assertEqual(a.page(after=first.last, count=5).points, mid.points)

    def test_unknown_version_unrelated_database_and_corruption_are_preserved(self):
        a = self.storage()
        a.append(point(1))
        a.db.execute("PRAGMA user_version=65535")
        with self.assertRaises(ArchiveError):
            Archive(a.db, a.policy)
        self.assertEqual(a.db.execute("PRAGMA user_version").fetchone()[0], 65535)
        a.db.execute("UPDATE samples SET data=x'00'")
        with self.assertRaises(ArchiveError):
            a.page()
        self.assertEqual(a.db.execute("SELECT data FROM samples").fetchone(), (b"\0",))
        with closing(sqlite3.connect(":memory:")) as other:
            other.execute("CREATE TABLE notes(title)")
            with self.assertRaises(ArchiveError):
                Archive(other, a.policy)
            self.assertEqual(other.execute("SELECT * FROM notes").fetchall(), [])

    def test_loaded_data_cannot_introduce_markup_control_characters_or_nonfinite_numbers(
        self,
    ):
        value = point(4)
        for attr, invalid in (
            ("cpu", float("inf")),
            ("wall_ms", -1),
            ("boot", "bad\nname"),
            ("tasks", ("bad",)),
            ("sources", ("bad",)),
        ):
            with self.subTest(attr=attr), self.assertRaises((ValueError, ArchiveError)):
                decode(encode(dataclasses.replace(value, **{attr: invalid})))

    def test_budget_bounds_file_size_and_handles_an_oversized_point(self):
        a = self.storage(span=3600, limit=65536)
        with self.assertRaises(Full):
            for n in range(1000):
                a.append(point(n))
        self.assertLessEqual(a.stats()["bytes"], 65536)
        self.assertGreater(len(a.page().points), 0)
        a = self.storage(span=3600, limit=65536, circular=True)
        for n in range(500):
            a.append(point(n))
        self.assertEqual(a.page().points[-1].seq, 499)
        self.assertLessEqual(a.stats()["bytes"], 65536)

    def test_open_does_not_create_anything_for_a_read_or_follow_a_link(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(ArchiveError):
                open_file(root, Policy(), create=False)
            self.assertEqual(list(root.iterdir()), [])
            elsewhere = root / "elsewhere"
            elsewhere.mkdir()
            (root / "sky-insight-history").symlink_to(elsewhere, target_is_directory=True)
            with self.assertRaises(ArchiveError):
                open_file(root, Policy(), create=True)
            self.assertEqual(list(elsewhere.iterdir()), [])

    @unittest.skipUnless(sys.platform == "linux", "private Linux filesystem")
    def test_permissions_low_space_and_reopen_on_posix_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            if root.stat().st_mode & 0o077:
                with self.assertRaises(ArchiveError):
                    open_file(root, Policy(), create=True)
                return
            archive = open_file(root, Policy(), create=True)
            archive.append(point(5))
            self.assertEqual(archive.path.stat().st_mode & 0o777, 0o600)
            with patch("archive.shutil.disk_usage") as space:
                space.return_value.free = 0
                with self.assertRaises(Full):
                    archive.append(point(6))
            archive.close()
            reopened = open_file(root, Policy(), create=False)
            self.assertEqual(reopened.page().points, (point(5),))
            reopened.close()
            os.chmod(archive.path, 0o644)
            with self.assertRaises(ArchiveError):
                open_file(root, Policy(), create=False)
