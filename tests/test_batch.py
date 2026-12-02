import os
import tempfile
import unittest
from pathlib import Path

from tether.server import SyncFolder, TetherApp


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = SyncFolder(self.root)
        self.app = TetherApp(self.folder, "token")

    def test_batch_counts_only_files_that_changed(self):
        self.assertEqual(self.app.write_files([("a.lua", "1"), ("b.lua", "2")])[0], 2)
        self.assertEqual(self.app.write_files([("a.lua", "1"), ("b.lua", "3")])[0], 1)

    def test_batch_skips_bad_paths_but_keeps_the_rest(self):
        written, failures, routes = self.app.write_files([("../x.lua", "1"), ("ok.lua", "2")])
        self.assertEqual(written, 1)
        self.assertEqual(failures[0]["path"], "../x.lua")
        self.assertEqual(routes, [])
        self.assertEqual(self.folder.read("ok.lua"), "2")

    def test_identical_write_leaves_the_file_alone(self):
        self.folder.write("a.lua", "one")
        path = self.root / "a.lua"
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        self.folder.write("a.lua", "one")
        self.assertEqual(path.stat().st_mtime_ns, 1_000_000_000)

    def test_listing_in_pages_covers_every_file_once(self):
        for number in range(25):
            self.folder.write("f%02d.lua" % number, "x")
        seen, offset, total = [], 0, 0
        while offset is not None:
            files, offset, total = self.folder.list_page(offset, 10, 1_000_000)
            seen.extend(item["path"] for item in files)
        self.assertEqual(total, 25)
        self.assertEqual(len(seen), 25)
        self.assertEqual(len(set(seen)), 25)

    def test_changes_come_out_a_page_at_a_time(self):
        for name in ("a", "b", "c", "d", "e"):
            self.app._emit({
                "kind": "write",
                "path": name + ".lua",
                "key": name + ".lua|module",
                "content": "x",
            })
        self.assertEqual(len(self.app.take_changes(limit=2)), 2)
        self.assertEqual(len(self.app.take_changes(limit=2)), 2)
        self.assertEqual(len(self.app.take_changes(limit=2)), 1)
        self.assertEqual(self.app.take_changes(limit=2), [])

    def test_a_page_stops_at_the_size_limit(self):
        self.app._emit({"kind": "write", "path": "a.lua", "key": "a|x", "content": "xx"})
        self.app._emit({"kind": "write", "path": "b.lua", "key": "b|x", "content": "xx"})
        self.assertEqual(len(self.app.take_changes(limit=10, max_bytes=3)), 1)


if __name__ == "__main__":
    unittest.main()