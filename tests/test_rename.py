import tempfile
import unittest
from pathlib import Path

from tether.server import InvalidPath, SyncFolder, TetherApp


class RenameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = SyncFolder(self.root)

    def test_rename_moves_the_file(self):
        self.folder.write("ServerScriptService/Main.lua", "x")
        result = self.folder.rename(
            "ServerScriptService/Main.lua", "ServerScriptService/Main.server.lua"
        )
        self.assertEqual(
            result[:2],
            ("ServerScriptService/Main.lua", "ServerScriptService/Main.server.lua"),
        )
        self.assertFalse((self.root / "ServerScriptService" / "Main.lua").exists())
        self.assertEqual(self.folder.read("ServerScriptService/Main.server.lua"), "x")

    def test_rename_never_overwrites(self):
        self.folder.write("a.lua", "old")
        self.folder.write("a.server.lua", "new")
        self.assertIsNone(self.folder.rename("a.lua", "a.server.lua"))
        self.assertEqual(self.folder.read("a.lua"), "old")
        self.assertEqual(self.folder.read("a.server.lua"), "new")

    def test_rename_refuses_paths_outside_the_folder(self):
        self.folder.write("a.lua", "1")
        with self.assertRaises(InvalidPath):
            self.folder.rename("a.lua", "../a.server.lua")
        with self.assertRaises(InvalidPath):
            self.folder.rename("../a.lua", "a.server.lua")

    def test_renaming_a_missing_file_does_nothing(self):
        self.assertIsNone(self.folder.rename("nope.lua", "nope.server.lua"))

    def test_the_watcher_does_not_report_a_rename_as_a_change(self):
        self.folder.write("a.lua", "1")
        app = TetherApp(self.folder, "token")
        self.assertEqual(app.rename_files([("a.lua", "a.server.lua")])[0], 1)
        app.scan_once()
        self.assertEqual(app.take_changes(), [])


if __name__ == "__main__":
    unittest.main()