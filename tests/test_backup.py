import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tether import backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.data = Path(self.temp.name) / "data"
        patcher = mock.patch.dict(
            os.environ,
            {"TETHER_DATA_DIR": str(self.data)},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_luau_files_are_backed_up(self):
        script = self.root / "ServerScriptService" / "Main.server.luau"
        script.parent.mkdir()
        script.write_text("print('hi')\n", encoding="utf-8")

        target, count = backup.create_backup("Demo", self.root)

        self.assertEqual(count, 1)
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(
                archive.namelist(),
                ["ServerScriptService/Main.server.luau"],
            )

    def test_lua_and_luau_files_are_both_backed_up(self):
        first = self.root / "A.lua"
        second = self.root / "B.luau"
        first.write_text("a\n", encoding="utf-8")
        second.write_text("b\n", encoding="utf-8")

        _, count = backup.create_backup("Demo", self.root)

        self.assertEqual(count, 2)

    def test_other_files_are_ignored(self):
        (self.root / "notes.txt").write_text("keep me\n", encoding="utf-8")

        _, count = backup.create_backup("Demo", self.root)

        self.assertEqual(count, 0)

    def test_a_hidden_folder_still_gets_backed_up(self):
        script = self.root / ".config" / "Main.lua"
        script.parent.mkdir()
        script.write_text("print('hi')\n", encoding="utf-8")

        target, count = backup.create_backup("Demo", self.root)

        self.assertEqual(count, 1)
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(), [".config/Main.lua"])

    def test_git_and_tether_temp_folders_are_skipped(self):
        for folder in (".git", ".tether-tmp"):
            script = self.root / folder / "Old.lua"
            script.parent.mkdir()
            script.write_text("old\n", encoding="utf-8")

        _, count = backup.create_backup("Demo", self.root)

        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
