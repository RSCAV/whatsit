"""Logging a new file and rebuilding must never shrink the catalog behind your back.

Run with `python -m unittest discover -s tests`. OCR and Apple's scene labels are
stubbed so the tests need neither the compiled helper nor Full Disk Access.
"""
import contextlib, io, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from whatsit import cli, index, store


def fake_ocr(paths, langs="", workers=8, progress=None):
    return {p: {"t": f"words in {Path(p).stem}", "w": 10, "h": 10} for p in paths}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = self.root / "home"
        patches = [
            mock.patch.object(store, "DB_DIR", home),
            mock.patch.object(store, "DB_PATH", home / "catalog.db"),
            mock.patch.object(index.ocr, "available", return_value=True),
            mock.patch.object(index.ocr, "run", side_effect=fake_ocr),
            mock.patch.object(index.scenes, "vocabulary", return_value={}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.a = self.make("archivo/a1.png", b"first")
        self.make("archivo/a2.pdf", b"second")
        self.make("summit/s1.png", b"third")

    def make(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def db(self):
        return store.connect()

    def snapshot(self):
        db = self.db()
        return (sorted(db.execute("SELECT * FROM things").fetchall()),
                sorted(db.execute("SELECT * FROM paths").fetchall()),
                sorted(db.execute("SELECT hash, words, scenes, pathwords FROM fts").fetchall()))

    def count(self, table):
        return self.db().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def full_index(self):
        quiet = lambda *_: None
        return index.build([str(self.root / "archivo"), str(self.root / "summit")], say=quiet)


class UsedCataloguesNewFiles(CatalogTest):
    def test_new_file_is_added_alone_and_noted(self):
        self.full_index()
        before = self.snapshot()
        new = self.make("elsewhere/mi-web.zip", b"brand new")

        code, out = self.run_cli("used", new, "the", "site", "we", "delivered")

        self.assertEqual(code, 0)
        self.assertIn("catalogued and recorded: the site we delivered", out)
        things, paths, fts = self.snapshot()
        self.assertEqual(len(things), len(before[0]) + 1)
        for old in before[0]:
            self.assertIn(old, things)
        for old in before[1]:
            self.assertIn(old, paths)
        for old in before[2]:
            self.assertIn(old, fts)
        digest = self.db().execute("SELECT hash FROM paths WHERE path=?", (new,)).fetchone()[0]
        note = self.db().execute("SELECT note FROM used WHERE hash=?", (digest,)).fetchone()[0]
        self.assertEqual(note, "the site we delivered")

    def test_new_image_is_read_and_findable(self):
        self.full_index()
        new = self.make("elsewhere/poster.png", b"poster bytes")
        self.run_cli("used", new, "printed for the stand")

        row = self.db().execute(
            "SELECT t.words FROM things t JOIN paths p ON p.hash = t.hash WHERE p.path=?",
            (new,)).fetchone()
        self.assertEqual(row[0], "words in poster")
        from whatsit.search import search
        self.assertIn(new, [r["path"] for r in search("printed stand")])

    def test_works_on_an_empty_catalog(self):
        code, _ = self.run_cli("used", self.a, "first note")
        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), 1)
        self.assertEqual(self.count("used"), 1)

    def test_identical_copy_joins_its_thing(self):
        self.full_index()
        before = self.count("things")
        copy = self.make("elsewhere/a1-copy.png", b"first")

        code, out = self.run_cli("used", copy, "same bytes")

        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), before)
        digest, copies = self.db().execute(
            "SELECT t.hash, t.copies FROM things t JOIN paths p ON p.hash = t.hash "
            "WHERE p.path=?", (copy,)).fetchone()
        self.assertEqual(copies, 2)
        self.assertEqual(self.db().execute(
            "SELECT note FROM used WHERE hash=?", (digest,)).fetchone()[0], "same bytes")

    def test_known_file_only_gets_a_note(self):
        self.full_index()
        before = self.snapshot()
        code, out = self.run_cli("used", self.a, "again")
        self.assertEqual(code, 0)
        self.assertIn("recorded: again", out)
        self.assertNotIn("catalogued", out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.count("used"), 1)

    def test_missing_file_is_refused_and_nothing_changes(self):
        self.full_index()
        before = self.snapshot()
        code, out = self.run_cli("used", str(self.root / "nope.png"), "ghost")
        self.assertEqual(code, 1)
        self.assertIn("no such file", out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.count("used"), 0)

    def test_catalogued_file_gone_from_disk_still_takes_a_note(self):
        self.full_index()
        os.remove(self.a)
        code, _ = self.run_cli("used", self.a, "it was printed")
        self.assertEqual(code, 0)
        self.assertEqual(self.count("used"), 1)


class IndexRefusesToShrink(CatalogTest):
    def test_fewer_roots_are_refused_and_the_catalog_is_kept(self):
        self.full_index()
        before = self.snapshot()

        code, out = self.run_cli("index", str(self.root / "summit"))

        self.assertEqual(code, 4)
        self.assertIn("would drop 2 of the 3 things", out)
        self.assertIn("a1.png", out)
        self.assertIn("--replace", out)
        self.assertEqual(self.snapshot(), before)

    def test_replace_flag_rebuilds_from_fewer_roots(self):
        self.full_index()
        self.run_cli("used", self.a, "kept note")
        code, out = self.run_cli("index", str(self.root / "summit"), "--replace")
        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), 1)
        self.assertEqual(self.count("used"), 1)

    def test_same_roots_rebuild_freely(self):
        self.full_index()
        code, _ = self.run_cli("index", str(self.root / "archivo"), str(self.root / "summit"))
        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), 3)

    def test_more_roots_rebuild_freely(self):
        self.full_index()
        self.make("new/n1.png", b"fourth")
        code, _ = self.run_cli("index", str(self.root / "archivo"), str(self.root / "summit"),
                               str(self.root / "new"))
        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), 4)

    def test_files_deleted_from_disk_do_not_block_a_rebuild(self):
        self.full_index()
        os.remove(self.a)
        code, _ = self.run_cli("index", str(self.root / "archivo"), str(self.root / "summit"))
        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), 2)

    def test_changed_bytes_at_the_same_path_do_not_block_a_rebuild(self):
        self.full_index()
        Path(self.a).write_bytes(b"edited")
        code, _ = self.run_cli("index", str(self.root / "archivo"), str(self.root / "summit"))
        self.assertEqual(code, 0)
        self.assertEqual(self.count("things"), 3)

    def test_a_file_logged_outside_the_roots_is_named_in_the_refusal(self):
        self.full_index()
        stray = self.make("elsewhere/mi-web.zip", b"zip")
        self.run_cli("used", stray, "delivered")
        code, out = self.run_cli("index", str(self.root / "archivo"), str(self.root / "summit"))
        self.assertEqual(code, 4)
        self.assertIn("would drop 1 of the 4 things", out)
        self.assertIn("mi-web.zip", out)

    def test_mcp_index_refuses_without_offering_replace(self):
        from whatsit import server
        self.full_index()
        before = self.snapshot()
        text = server._call("index_folders", {"folders": [str(self.root / "summit")]})
        self.assertIn("would drop 2 of the 3 things", text)
        self.assertIn("record_use", text)
        self.assertEqual(self.snapshot(), before)

    def test_mcp_record_use_catalogues_a_new_file(self):
        from whatsit import server
        self.full_index()
        new = self.make("elsewhere/kit.pdf", b"kit")
        self.assertEqual(server._call("record_use", {"path": new, "note": "the kit"}),
                         "Catalogued and recorded.")
        self.assertEqual(self.count("things"), 4)


if __name__ == "__main__":
    unittest.main()
