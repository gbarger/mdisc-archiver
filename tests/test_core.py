import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import burner  # noqa: E402
import planner  # noqa: E402
import restore  # noqa: E402
import scanner  # noqa: E402
from catalog import Catalog  # noqa: E402


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.lib = os.path.join(self.tmp, "Photos")
        write(os.path.join(self.lib, "2024", "a.jpg"), b"a" * 5000)
        write(os.path.join(self.lib, "2024", "b.jpg"), b"b" * 7000)
        write(os.path.join(self.lib, "2025", "c.mp4"), b"c" * 20000)
        write(os.path.join(self.lib, "2025", "Thumbs.db"), b"junk")
        self.cat = Catalog(os.path.join(self.tmp, "cat", "catalog.sqlite"))
        self.cat.add_source(self.lib)
        self.log = []

    def tearDown(self):
        self.cat.close()
        shutil.rmtree(self.tmp)

    def scan(self):
        return scanner.scan(self.cat, log=self.log.append)

    def plan(self, **kw):
        return planner.plan_disc(self.cat, log=self.log.append, **kw)[0]

    def plan_and_burn(self):
        d = self.plan()
        self.cat.set_status(d["id"], "burned")
        return d

    def disc_paths(self, d):
        return [r["disc_path"] for r in self.cat.disc_contents(d["id"])]

    def test_scan_finds_new_files_and_skips_excludes(self):
        new, errors = self.scan()
        self.assertEqual((new, errors), (3, 0))
        paths = [p["rel_path"] for p in self.cat.pending_files()]
        self.assertEqual(paths, ["2024/a.jpg", "2024/b.jpg", "2025/c.mp4"])
        self.assertEqual({p["sha256"] for p in self.cat.pending_files()}, {None})   # nothing read yet

    def test_plan_reports_progress_and_scan_skips_excluded_folders(self):
        write(os.path.join(self.lib, "skip.tmp", "x.jpg"), b"x")
        self.scan()
        calls = []
        d = self.plan(progress=lambda text, pct: calls.append((text, pct)))
        self.assertEqual(calls[-1][1], 100)
        self.assertEqual(self.disc_paths(d), ["Photos/2024/a.jpg", "Photos/2024/b.jpg", "Photos/2025/c.mp4"])

    def test_ignore_list_defaults_and_edits(self):
        write(os.path.join(self.lib, "2024", ".DS_Store"), b"x")
        write(os.path.join(self.lib, "2024", "._a.jpg"), b"x")
        write(os.path.join(self.lib, "2024", "THUMBS.DB"), b"x")
        write(os.path.join(self.lib, "@eaDir", "a.jpg", "SYNOPHOTO_THUMB_M.jpg"), b"x")
        write(os.path.join(self.lib, "#recycle", "old.jpg"), b"x")
        self.assertEqual(self.scan()[0], 3)
        self.assertTrue(os.path.isfile(self.cat.ignore_path()))
        self.cat.save_ignore_text(self.cat.ignore_text() + "\n*.MP4\n")
        self.scan()
        self.assertEqual([p["rel_path"] for p in self.cat.pending_files()], ["2024/a.jpg", "2024/b.jpg"])

    def test_ignore_list_keeps_old_custom_excludes(self):
        self.cat.set("excludes", "Thumbs.db,*.raw")
        self.assertFalse(os.path.exists(self.cat.ignore_path()))   # created on first use
        self.assertIn("*.raw", self.cat.excludes())
        self.assertEqual(self.cat.excludes().count("Thumbs.db"), 1)

    def test_cancelled_scan_keeps_known_files_present(self):
        self.scan()
        cancel = threading.Event()
        cancel.set()
        scanner.scan(self.cat, log=self.log.append, cancel=cancel)
        self.assertEqual(len(self.cat.pending_files()), 3)
        self.assertEqual(self.scan()[0], 0)

    def test_rescan_unchanged_finds_nothing_new(self):
        self.scan()
        self.assertEqual(self.scan()[0], 0)

    def test_burned_files_are_not_pending(self):
        self.scan()
        d = self.plan_and_burn()
        self.assertEqual(d["label"], "MD-0001")
        self.assertEqual(self.cat.pending_files(), [])
        write(os.path.join(self.lib, "2026", "d.jpg"), b"d" * 100)
        self.scan()
        self.assertEqual([p["rel_path"] for p in self.cat.pending_files()], ["2026/d.jpg"])
        self.assertEqual(self.plan_and_burn()["label"], "MD-0002")

    def test_moved_file_is_not_burned_again(self):
        self.scan()
        self.plan_and_burn()
        shutil.move(os.path.join(self.lib, "2024", "a.jpg"), os.path.join(self.lib, "a_moved.jpg"))
        self.scan()
        self.assertEqual([p["rel_path"] for p in self.cat.pending_files()], ["a_moved.jpg"])  # not read yet
        self.assertIsNone(self.plan())                     # fingerprinted: already on MD-0001
        self.assertEqual(self.cat.pending_files(), [])
        hits = self.cat.search("a_moved")
        self.assertEqual(hits[0]["disc_label"], "MD-0001")
        self.assertEqual(hits[0]["disc_path"], "Photos/2024/a.jpg")

    def test_changed_file_becomes_new_version(self):
        self.scan()
        self.plan_and_burn()
        p = os.path.join(self.lib, "2024", "a.jpg")
        write(p, b"edited" * 2000)
        os.utime(p, (2_000_000_000, 2_000_000_000))
        self.scan()
        pending = self.cat.pending_files()
        self.assertEqual([x["rel_path"] for x in pending], ["2024/a.jpg"])
        d = self.plan_and_burn()
        self.assertEqual((d["label"], self.disc_paths(d)), ("MD-0002", ["Photos/2024/a.jpg"]))
        hits = {(r["present"], r["disc_label"]) for r in self.cat.search("2024/a.jpg")}
        self.assertEqual(hits, {(0, "MD-0001"), (1, "MD-0002")})   # both versions kept, same path

    def test_file_changed_between_scan_and_plan_is_left_out(self):
        self.scan()
        p = os.path.join(self.lib, "2024", "b.jpg")
        write(p, b"edited")
        os.utime(p, (2_000_000_000, 2_000_000_000))
        d, _, changed = planner.plan_disc(self.cat, log=self.log.append)
        self.assertEqual(changed, 1)
        self.assertEqual(self.disc_paths(d), ["Photos/2024/a.jpg", "Photos/2025/c.mp4"])

    def test_cancelled_plan_creates_no_disc(self):
        self.scan()
        cancel = threading.Event()
        cancel.set()
        self.assertIsNone(self.plan(cancel=cancel))
        self.assertIsNone(self.cat.planned_disc())
        self.assertEqual(len(self.cat.pending_files()), 3)

    def test_duplicate_content_burned_once(self):
        write(os.path.join(self.lib, "copy", "a_copy.jpg"), b"a" * 5000)
        self.scan()
        self.assertEqual(len(self.cat.pending_files()), 4)   # not read yet, so the copy isn't known
        self.assertEqual(len(self.disc_paths(self.plan())), 3)
        self.assertIn("1 file(s) are already on a disc", "\n".join(self.log))

    def test_failed_disc_returns_files_to_pending(self):
        self.scan()
        d = self.plan_and_burn()
        self.cat.set_status(d["id"], "failed")
        self.assertEqual(len(self.cat.pending_files()), 3)

    def test_cancel_plan_frees_label(self):
        self.scan()
        d = self.plan()
        self.assertEqual(len(self.cat.pending_files()), 0)   # planned files are reserved
        self.cat.cancel_plan(d["id"])
        self.assertEqual(len(self.cat.pending_files()), 3)
        self.assertEqual(self.plan()["label"], "MD-0001")

    def test_planner_respects_capacity_and_flags_oversized(self):
        # a_dup.jpg is a copy of a.jpg: its reserved space is released once it's fingerprinted, so b.jpg fits.
        write(os.path.join(self.lib, "2024", "a_dup.jpg"), b"a" * 5000)
        usable = planner.space_on_disc(5000) + planner.space_on_disc(7000)
        self.cat.set("capacity_bytes", usable)
        self.cat.set("reserve_bytes", 0)
        self.scan()
        d, oversized, _ = planner.plan_disc(self.cat, log=self.log.append)
        self.assertEqual(self.disc_paths(d), ["Photos/2024/a.jpg", "Photos/2024/b.jpg"])
        self.assertLessEqual(d["bytes_used"], usable)
        self.assertEqual([f["rel_path"] for f in oversized], ["2025/c.mp4"])

    def test_old_catalog_is_migrated_and_keeps_fingerprints(self):
        path = os.path.join(self.tmp, "old", "catalog.sqlite")
        os.makedirs(os.path.dirname(path))
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE sources(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, label TEXT UNIQUE NOT NULL,
                                 active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE files(id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
                rel_path TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL, sha256 TEXT NOT NULL,
                first_seen TEXT NOT NULL, present INTEGER NOT NULL DEFAULT 1, last_scan INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source_id, rel_path, size, mtime));
            INSERT INTO sources VALUES(1, '/x', 'x', 1);
            INSERT INTO files VALUES(7, 1, 'a.jpg', 10, 20, 'abc', '2026-01-01', 1, 1);
        """)
        db.commit()
        db.close()
        cat = Catalog(path)
        try:
            self.assertEqual(cat.db.execute("SELECT id, sha256 FROM files").fetchall()[0][:], (7, "abc"))
            cat.add_file(1, "b.jpg", 1, 2, None, 2)
            cat.commit()
            self.assertEqual(cat.db.execute("SELECT COUNT(*) FROM files WHERE sha256 IS NULL").fetchone()[0], 1)
        finally:
            cat.close()

    def test_removed_source_files_not_pending(self):
        self.scan()
        self.cat.remove_source(self.cat.active_sources()[0]["id"])
        self.assertEqual(self.cat.pending_files(), [])

    def test_prepare_writes_manifest_and_index(self):
        self.scan()
        d = self.plan()
        manifest, index_dir = burner.prepare(self.cat, d, self.log.append)
        lines = open(manifest, encoding="utf-8").read().splitlines()
        self.assertEqual(lines[0].split("\t")[0], "Photos\\2024\\a.jpg")
        self.assertTrue(os.path.isfile(lines[0].split("\t")[1]))
        for name in ("catalog.sqlite", "catalog.csv", "DISC_LABEL.txt", "README.txt"):
            self.assertTrue(os.path.isfile(os.path.join(index_dir, name)), name)
        snap = sqlite3.connect(os.path.join(index_dir, "catalog.sqlite"))
        self.assertEqual(snap.execute("SELECT status FROM discs").fetchone()[0], "burned")
        snap.close()
        self.assertEqual(self.cat.disc(d["id"])["status"], "planned")   # working DB unchanged
        self.assertIn("MD-0001,Photos/2024/a.jpg", open(os.path.join(index_dir, "catalog.csv")).read())

    def test_prepare_rejects_changed_files(self):
        self.scan()
        d = self.plan()
        os.remove(os.path.join(self.lib, "2024", "b.jpg"))
        with self.assertRaises(RuntimeError):
            burner.prepare(self.cat, d, self.log.append)

    def test_blank_disc_sets_capacity(self):
        blank = {"writable": True, "blank": True, "media_type": 18, "free_bytes": 96882130944, "name": "BD-R"}
        self.assertTrue(burner.use_disc_capacity(self.cat, blank, self.log.append))
        self.assertEqual(self.cat.usable_bytes(), 96882130944 - int(self.cat.get("reserve_bytes")))
        self.assertIn("BD-R, blank, 96.9 GB free", burner.describe_media(blank))

    def test_used_or_missing_disc_keeps_capacity(self):
        before = self.cat.get("capacity_bytes")
        used = {"writable": True, "blank": False, "media_type": 18, "free_bytes": 1000, "name": "BD-R"}
        for info in (used, {"writable": False, "blank": False, "free_bytes": 0}, None):
            self.assertFalse(burner.use_disc_capacity(self.cat, info, self.log.append))
        self.assertEqual(self.cat.get("capacity_bytes"), before)
        self.assertEqual(burner.describe_media(None), "No writable disc in the drive")

    # ---- deleted files and restore ----
    def flags(self, rel):
        return [(r["present"], r["is_deleted"]) for r in self.cat.db.execute(
            "SELECT present, is_deleted FROM files WHERE rel_path=? ORDER BY id", (rel,))]

    def burn_to_folder(self):
        """Plan a disc and 'burn' it into tmp/discs/<label>, which then reads like the real disc."""
        d = self.plan()
        _, index_dir = burner.prepare(self.cat, d, self.log.append)
        burner.export_folder(self.cat, d, index_dir, os.path.join(self.tmp, "discs"), self.log.append)
        self.cat.set_status(d["id"], "burned")
        return d

    def restore(self, **kw):
        dest = os.path.join(self.tmp, "restored")
        s = restore.run(self.cat, dest, lambda label: os.path.join(self.tmp, "discs", label),
                        log=self.log.append, **kw)
        found = set()
        for top, _, names in os.walk(dest):
            found.update(os.path.relpath(os.path.join(top, n), dest).replace("\\", "/") for n in names)
        return s, found

    def test_old_catalog_gets_is_deleted_with_nothing_deleted(self):
        self.scan()
        self.cat.db.execute("ALTER TABLE files DROP COLUMN is_deleted")
        self.cat.commit()
        self.cat.close()
        self.cat = Catalog(self.cat.path)
        self.assertEqual({r[0] for r in self.cat.db.execute("SELECT is_deleted FROM files")}, {0})

    def test_deleted_edited_and_returning_files(self):
        self.scan()
        a, b = os.path.join(self.lib, "2024", "a.jpg"), os.path.join(self.lib, "2024", "b.jpg")
        os.remove(a)
        write(b, b"edited" * 2000)
        os.utime(b, (2_000_000_000, 2_000_000_000))
        self.scan()
        self.assertEqual(self.flags("2024/a.jpg"), [(0, 1)])               # gone: deleted
        self.assertEqual(self.flags("2024/b.jpg"), [(0, 0), (1, 0)])       # edited: old version isn't "deleted"
        write(a, b"a" * 5000)
        self.scan()
        self.assertEqual(self.flags("2024/a.jpg")[-1], (1, 0))             # came back
        self.assertNotIn(1, [d for _, d in self.flags("2024/a.jpg")])

    def test_empty_source_is_not_treated_as_deleted(self):
        self.scan()
        shutil.rmtree(self.lib)
        os.makedirs(self.lib)
        self.scan()
        self.assertEqual(self.cat.db.execute("SELECT COUNT(*) FROM files WHERE is_deleted=1").fetchone()[0], 0)
        self.assertTrue(any("looks empty" in m for m in self.log))

    def test_restore_rebuilds_current_library(self):
        self.scan()
        self.burn_to_folder()
        a = os.path.join(self.lib, "2024", "a.jpg")
        shutil.move(a, os.path.join(self.lib, "a_moved.jpg"))              # moved after burning
        os.remove(os.path.join(self.lib, "2025", "c.mp4"))                 # deleted after burning
        b = os.path.join(self.lib, "2024", "b.jpg")
        write(b, b"edited" * 2000)                                         # edited after burning
        os.utime(b, (2_000_000_000, 2_000_000_000))
        self.scan()
        self.burn_to_folder()                                              # MD-0002: new b.jpg; a_moved is a dupe
        s, found = self.restore()
        self.assertEqual(found, {"Photos/a_moved.jpg", "Photos/2024/b.jpg"})
        self.assertEqual((s["restored"], s["problems"], s["not_backed_up"]), (2, [], []))
        out = os.path.join(self.tmp, "restored", "Photos")
        self.assertEqual(open(os.path.join(out, "2024", "b.jpg"), "rb").read(), b"edited" * 2000)
        self.assertEqual(int(os.stat(os.path.join(out, "2024", "b.jpg")).st_mtime), 2_000_000_000)
        self.assertEqual(open(os.path.join(out, "a_moved.jpg"), "rb").read(), b"a" * 5000)
        self.assertEqual(restore.preview(self.cat)["discs"], ["MD-0001", "MD-0002"])

        s, found = self.restore(include_deleted=True)                      # second run: resume + deleted files
        self.assertEqual(found, {"Photos/a_moved.jpg", "Photos/2024/b.jpg", "Photos/2024/a.jpg",
                                 "Photos/2025/c.mp4"})
        self.assertEqual((s["restored"], s["already_there"]), (2, 2))

    def test_restore_from_the_catalog_on_a_disc(self):
        self.scan()
        self.burn_to_folder()
        os.remove(os.path.join(self.lib, "2024", "a.jpg"))                 # deleted after the last disc was burned
        self.scan()
        disc = os.path.join(self.tmp, "discs", "MD-0001")
        path, label = burner.copy_disc_catalog(disc, os.path.join(self.tmp, "newpc"))
        self.assertEqual(label, "MD-0001")
        disc_cat = Catalog(path)                                           # knows nothing about the deletion
        try:
            p = restore.preview(disc_cat)
            self.assertEqual((p["files"], p["discs"], p["not_backed_up"]), (3, ["MD-0001"], 0))
            s = restore.run(disc_cat, os.path.join(self.tmp, "restored"), lambda _: disc, log=self.log.append)
            self.assertEqual((s["restored"], s["problems"]), (3, []))
        finally:
            disc_cat.close()
        self.assertEqual(restore.preview(self.cat)["files"], 2)            # this computer's catalog does
        with self.assertRaises(RuntimeError):
            burner.copy_disc_catalog(self.lib, self.tmp)                   # not a disc

    def test_restore_reports_damage_and_keeps_existing_files(self):
        self.scan()
        self.burn_to_folder()
        write(os.path.join(self.tmp, "discs", "MD-0001", "Photos", "2024", "a.jpg"), b"x" * 5000)   # bit rot
        write(os.path.join(self.tmp, "restored", "Photos", "2024", "b.jpg"), b"mine")               # in the way
        write(os.path.join(self.lib, "new.jpg"), b"never burned")
        self.scan()
        s, found = self.restore()
        self.assertEqual(found, {"Photos/2025/c.mp4", "Photos/2024/b.jpg"})
        self.assertEqual(open(os.path.join(self.tmp, "restored", "Photos", "2024", "b.jpg"), "rb").read(), b"mine")
        self.assertEqual(len(s["problems"]), 2)
        self.assertEqual(s["not_backed_up"], ["Photos/new.jpg"])

    def test_verify_reports_progress_in_bytes(self):
        self.scan()
        d = self.burn_to_folder()
        seen = []
        out = os.path.join(self.tmp, "discs", d["label"])
        self.assertEqual(burner.verify(self.cat, self.cat.disc(d["id"]), out, self.log.append,
                                       progress=lambda text, pct: seen.append((text, pct))), [])
        self.assertEqual(seen[-1][1], 100)
        self.assertIn("Verifying MD-0001", seen[-1][0])

    def test_verify_against_exported_folder(self):
        self.scan()
        d = self.plan()
        _, index_dir = burner.prepare(self.cat, d, self.log.append)
        out = burner.export_folder(self.cat, d, index_dir, os.path.join(self.tmp, "export"), self.log.append)
        self.cat.set_status(d["id"], "burned")
        d = self.cat.disc(d["id"])
        self.assertEqual(burner.verify(self.cat, d, out, self.log.append), [])
        write(os.path.join(out, "Photos", "2024", "a.jpg"), b"corrupt")
        self.assertEqual(len(burner.verify(self.cat, d, out, self.log.append)), 1)


if __name__ == "__main__":
    unittest.main()
