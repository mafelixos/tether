import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tether.server import NameClash, SyncFolder, TetherApp, content_hash


def edit_on_disk(path: Path, text: str) -> None:
    """Edit a file like an outside editor would, with a newer timestamp."""
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    newer = before + 5_000_000_000
    os.utime(path, ns=(newer, newer))


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = SyncFolder(self.root)
        self.app = TetherApp(self.folder, "token")

    def reconcile(self, files, **kwargs):
        items = list(files.items()) if isinstance(files, dict) else list(files)
        kwargs.setdefault("start", True)
        return self.app.reconcile(items, **kwargs)

    def sync(self, files):
        """Make both sides agree on ``files`` and return the plan."""
        plan = self.reconcile(files)
        self.assertEqual(plan["review"], [])
        return plan

    def test_first_connect_sends_disk_scripts_to_studio(self):
        self.folder.write("ServerScriptService/Main.server.lua", "print(1)")
        plan = self.reconcile({})
        self.assertEqual(
            plan["toStudio"],
            [{"path": "ServerScriptService/Main.server.lua", "content": "print(1)"}],
        )
        self.assertEqual(plan["review"], [])

    def test_first_connect_writes_studio_scripts_to_disk(self):
        plan = self.reconcile({"ServerScriptService/Main.server.lua": "print(1)"})
        self.assertEqual(plan["toDisk"], 1)
        self.assertEqual(
            self.folder.read("ServerScriptService/Main.server.lua"), "print(1)"
        )

    def test_extension_difference_is_the_same_script(self):
        self.folder.write("ServerScriptService/Main.server.luau", "print(1)")
        plan = self.reconcile({"ServerScriptService/Main.server.lua": "print(1)"})
        self.assertEqual(plan["toDisk"], 0)
        self.assertEqual(plan["toStudio"], [])
        self.assertEqual(
            plan["paths"],
            {"ServerScriptService/Main.server.lua": "ServerScriptService/Main.server.luau"},
        )
        self.assertFalse((self.root / "ServerScriptService/Main.server.lua").exists())

    def test_studio_edit_is_written_to_disk(self):
        self.sync({"a.server.lua": "one"})
        plan = self.reconcile({"a.server.lua": "two"})
        self.assertEqual(plan["toDisk"], 1)
        self.assertEqual(self.folder.read("a.server.lua"), "two")
        self.assertEqual(plan["review"], [])

    def test_disk_edit_is_sent_to_studio(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "two")
        plan = self.reconcile({"a.server.lua": "one"})
        self.assertEqual(plan["toStudio"], [{"path": "a.server.lua", "content": "two"}])

    def test_both_sides_changed_waits_for_a_choice(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        plan = self.reconcile({"a.server.lua": "studio"})
        self.assertEqual(plan["toDisk"], 0)
        self.assertEqual(plan["toStudio"], [])
        self.assertEqual(len(plan["review"]), 1)
        self.assertEqual(plan["review"][0]["kind"], "conflict")
        self.assertEqual(plan["review"][0]["diskContent"], "disk")
        self.assertEqual(plan["review"][0]["studioContent"], "studio")
        self.assertEqual(self.folder.read("a.server.lua"), "disk")

    def test_keeping_studio_overwrites_the_disk_file(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        self.reconcile({"a.server.lua": "studio"})
        result = self.app.resolve("a.server.lua", "studio")
        self.assertTrue(result["ok"])
        self.assertEqual(self.folder.read("a.server.lua"), "studio")

    def test_keeping_disk_asks_studio_to_change(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        self.reconcile({"a.server.lua": "studio"})
        result = self.app.resolve("a.server.lua", "disk")
        self.assertTrue(result["ok"])
        self.assertEqual(
            result["applyStudio"], {"path": "a.server.lua", "content": "disk"}
        )
        self.assertEqual(self.folder.read("a.server.lua"), "disk")

    def test_deleting_in_studio_removes_the_file(self):
        self.sync({"a.server.lua": "one", "b.server.lua": "two"})
        plan = self.reconcile({"b.server.lua": "two"})
        self.assertEqual(plan["deleteDisk"], 1)
        self.assertFalse((self.root / "a.server.lua").exists())
        self.assertTrue((self.root / "b.server.lua").exists())

    def test_deleting_on_disk_removes_the_studio_script(self):
        self.sync({"a.server.lua": "one", "b.server.lua": "two"})
        self.folder.delete("a.server.lua")
        plan = self.reconcile({"a.server.lua": "one", "b.server.lua": "two"})
        self.assertEqual(plan["deleteStudio"], ["a.server.lua"])

    def test_a_rename_made_in_studio_moves_the_file(self):
        self.sync({"old.server.lua": "same"})
        plan = self.reconcile({"new.server.lua": "same"})
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertIsNone(plan["bulkDelete"])
        self.assertFalse((self.root / "old.server.lua").exists())
        self.assertTrue((self.root / "new.server.lua").exists())

    def test_a_rename_made_on_disk_moves_the_studio_script(self):
        self.sync({"old.server.lua": "same"})
        self.folder.rename("old.server.lua", "new.server.lua")
        plan = self.reconcile({"old.server.lua": "same"})
        self.assertEqual(plan["deleteStudio"], [])
        self.assertEqual(plan["toDisk"], 0)
        self.assertEqual(
            plan["renames"],
            [{"from": "old.server.lua", "to": "new.server.lua", "content": "same"}],
        )

    def test_a_rename_keeps_the_luau_extension(self):
        self.folder.write("old.server.luau", "same")
        self.sync({"old.server.lua": "same"})
        plan = self.reconcile({"new.server.lua": "same"})
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "new.server.luau").exists())
        self.assertFalse((self.root / "old.server.luau").exists())

    def test_renaming_a_whole_folder_is_not_a_large_delete(self):
        files = {"Old/script%02d.server.lua" % number: "code %d" % number for number in range(30)}
        self.sync(files)
        moved = {
            "New/script%02d.server.lua" % number: "code %d" % number for number in range(30)
        }
        plan = self.reconcile(moved)
        self.assertIsNone(plan["bulkDelete"])
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "New" / "script07.server.lua").exists())
        self.assertFalse((self.root / "Old").exists())

    def test_two_identical_scripts_are_not_guessed_at(self):
        self.sync({"a.server.lua": "same", "b.server.lua": "same"})
        plan = self.reconcile({"c.server.lua": "same"})
        # Two scripts have the same code and both vanished: there is no way to
        # tell which one moved, so Tether falls back to a delete and a create.
        self.assertEqual(plan["renames"], [])
        self.assertEqual(plan["deleteDisk"], 2)

    def test_a_rename_is_not_guessed_from_a_partial_upload(self):
        self.sync({"old.server.lua": "same", "other.server.lua": "x"})
        # First page of a two-page upload: "other" hasn't arrived yet, so it
        # looks missing.  Nothing may be moved or written until the whole
        # project is in.
        plan = self.reconcile({"new.server.lua": "same"}, complete=False)
        self.assertEqual(plan["renames"], [])
        self.assertEqual(plan["toDisk"], 0)
        self.assertEqual(plan["toStudio"], [])
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "old.server.lua").exists())
        self.assertFalse((self.root / "new.server.lua").exists())

    def test_a_rename_is_found_once_the_upload_is_complete(self):
        self.sync({"old.server.lua": "same", "other.server.lua": "x"})
        self.reconcile({"new.server.lua": "same"}, start=True, complete=False)
        plan = self.reconcile({"other.server.lua": "x"}, start=False, complete=True)
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertIsNone(plan["bulkDelete"])
        self.assertTrue((self.root / "new.server.lua").exists())
        self.assertFalse((self.root / "old.server.lua").exists())

    def test_an_incomplete_page_never_deletes(self):
        self.sync({"a.server.lua": "one"})
        plan = self.reconcile({}, complete=False)
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "a.server.lua").exists())

    def test_pages_are_remembered_until_the_last_one(self):
        self.sync(
            {
                "a.server.lua": "a",
                "b.server.lua": "b",
                "c.server.lua": "c",
            }
        )
        # Studio deleted b.  It arrives in the second page in an earlier
        # protocol; here the first page must not delete anything.
        first = self.app.reconcile(
            [("a.server.lua", "a")], complete=False, start=True
        )
        self.assertEqual(first["deleteDisk"], 0)
        self.assertTrue((self.root / "b.server.lua").exists())

        last = self.app.reconcile([("c.server.lua", "c")], complete=True, start=False)
        self.assertEqual(last["deleteDisk"], 1)
        self.assertFalse((self.root / "b.server.lua").exists())

    def test_a_script_deleted_on_both_sides_is_forgotten(self):
        self.sync({"a.server.lua": "one"})
        self.folder.delete("a.server.lua")
        self.reconcile({})  # gone from disk and Studio while Tether was off
        self.assertEqual(self.app.base, {})
        # A new script with the same name starts clean, not as a conflict.
        plan = self.reconcile({"a.server.lua": "two"})
        self.assertEqual(plan["review"], [])
        self.assertEqual(plan["toDisk"], 1)

    def test_a_large_delete_waits_for_confirmation(self):
        files = {"f%02d.server.lua" % number: "x" for number in range(30)}
        self.sync(files)
        plan = self.reconcile({})
        self.assertIsNotNone(plan["bulkDelete"])
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "f00.server.lua").exists())

        done = self.reconcile({}, confirm_deletes=True)
        self.assertEqual(done["deleteDisk"], 30)
        self.assertFalse((self.root / "f00.server.lua").exists())

    def test_a_large_delete_asks_even_in_a_large_project(self):
        files = {"f%03d.server.lua" % number: "x" for number in range(200)}
        self.sync(files)
        # 26 of 200 scripts disappear: still worth a question.
        remaining = {path: text for path, text in files.items() if path >= "f026.server.lua"}
        plan = self.reconcile(remaining)
        self.assertIsNotNone(plan["bulkDelete"])
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "f000.server.lua").exists())

    def test_keeping_a_large_delete_restores_both_sides(self):
        files = {"f%02d.server.lua" % number: "x" for number in range(30)}
        self.sync(files)
        self.folder.delete("f00.server.lua")
        plan = self.reconcile(files, keep_deletes=True)
        self.assertEqual(plan["deleteStudio"], [])
        self.assertTrue((self.root / "f00.server.lua").exists())

    def test_studio_write_goes_to_the_luau_file(self):
        self.folder.write("a.server.luau", "one")
        self.sync({"a.server.lua": "one"})
        changed, failures, routes = self.app.write_files([("a.server.lua", "two")])
        self.assertEqual((changed, failures), (1, []))
        self.assertEqual(routes, [{"from": "a.server.lua", "to": "a.server.luau"}])
        self.assertEqual(self.folder.read("a.server.luau"), "two")
        self.assertFalse((self.root / "a.server.lua").exists())

    def test_studio_delete_removes_the_luau_file(self):
        self.folder.write("a.server.luau", "one")
        self.sync({"a.server.lua": "one"})
        deleted, failures = self.app.delete_files(["a.server.lua"])
        self.assertEqual((deleted, failures), (1, []))
        self.assertFalse((self.root / "a.server.luau").exists())

    def test_two_files_for_one_script_are_reported_not_deleted(self):
        self.folder.write("a.server.lua", "one")
        self.folder.write("a.server.luau", "one")
        plan = self.reconcile({})
        self.assertFalse(plan["ok"])
        self.assertTrue(any("same script" in item["error"] for item in plan["errors"]))
        self.assertTrue((self.root / "a.server.lua").exists())
        self.assertTrue((self.root / "a.server.luau").exists())

    def test_a_lost_to_studio_response_does_not_delete_the_file(self):
        self.folder.write("precious.server.lua", "precious")
        first = self.reconcile({})
        self.assertEqual([item["path"] for item in first["toStudio"]], ["precious.server.lua"])
        # Studio never applied the plan (the response was lost), so the next
        # comparison must send it again instead of deleting the disk file.
        second = self.reconcile({})
        self.assertEqual(second["deleteDisk"], 0)
        self.assertEqual([item["path"] for item in second["toStudio"]], ["precious.server.lua"])
        self.assertTrue((self.root / "precious.server.lua").exists())

    def test_a_conflict_freezes_both_sides(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        self.reconcile({"a.server.lua": "studio"})

        edit_on_disk(self.root / "a.server.lua", "disk2")
        self.app.scan_once()
        self.assertEqual(self.app.events, [])
        self.assertEqual(self.app.conflicts["a|server"]["disk"]["content"], "disk2")

        self.app.write_file("a.server.lua", "studio2")
        self.assertEqual(self.folder.read("a.server.lua"), "disk2")
        self.assertEqual(self.app.conflicts["a|server"]["studio"]["content"], "studio2")

    def test_resolving_with_disk_uses_the_latest_disk_content(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        self.reconcile({"a.server.lua": "studio"})
        edit_on_disk(self.root / "a.server.lua", "disk-newest")

        result = self.app.resolve("a.server.lua", "disk")
        self.assertTrue(result["ok"])
        self.assertEqual(result["applyStudio"]["content"], "disk-newest")
        # Studio has not confirmed yet, so a retry sends it again.
        plan = self.reconcile({"a.server.lua": "studio"})
        self.assertEqual([item["content"] for item in plan["toStudio"]], ["disk-newest"])

    def test_resolving_with_studio_uses_the_content_the_plugin_sent(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        self.reconcile({"a.server.lua": "studio"})

        result = self.app.resolve("a.server.lua", "studio", "studio-newest")
        self.assertTrue(result["ok"])
        self.assertEqual(self.folder.read("a.server.lua"), "studio-newest")

    def test_a_skipped_name_blocks_deletes_but_not_new_files(self):
        self.sync({"old.server.lua": "one"})
        self.folder.write("new.server.lua", "new")
        plan = self.reconcile({}, skipped=1)
        self.assertEqual([item["path"] for item in plan["toStudio"]], ["new.server.lua"])
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "old.server.lua").exists())

        plan = self.reconcile({}, skipped=0)
        self.assertEqual(plan["deleteDisk"], 1)
        self.assertFalse((self.root / "old.server.lua").exists())

    def test_a_script_moved_out_of_the_synced_services_keeps_its_file(self):
        self.sync({"ServerScriptService/Moved.server.lua": "keep me"})
        plan = self.reconcile({}, excluded=["ServerScriptService/Moved.server.lua"])
        self.assertEqual(plan["toStudio"], [])
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "ServerScriptService" / "Moved.server.lua").exists())

        # The exclusion is remembered until the script comes back.
        plan = self.reconcile({})
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertTrue((self.root / "ServerScriptService" / "Moved.server.lua").exists())

        # Coming back in Studio removes the exclusion.
        plan = self.reconcile(
            {"ServerScriptService/Moved.server.lua": "keep me"},
        )
        self.assertNotIn("ServerScriptService/Moved.server.lua|server", self.app.excluded)

    def test_a_new_server_asks_for_a_reset_instead_of_replaying_old_numbers(self):
        other = TetherApp(SyncFolder(self.root / "other"), "token")
        page = other.changes_since(50)
        self.assertTrue(page["reset"])
        self.assertEqual(page["revision"], 0)
        other.acknowledge(50)
        self.assertEqual(other.floor, 0)

    def test_acknowledging_a_rename_drops_the_old_base_key(self):
        self.app.base["old|server"] = content_hash("same")
        self.app._emit({
            "kind": "rename",
            "from": "old.server.lua",
            "to": "new.server.lua",
            "key": "new|server",
            "fromKey": "old|server",
            "content": "same",
        })
        self.app.acknowledge(1)
        self.assertNotIn("old|server", self.app.base)
        self.assertEqual(self.app.base["new|server"], content_hash("same"))

    def test_a_failed_base_save_keeps_the_state_dirty(self):
        state = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(state, ignore_errors=True))
        app = TetherApp(self.folder, "token", state_dir=state)
        app._set_base("a|server", "one")
        with mock.patch("tether.server.os.replace", side_effect=OSError):
            app.save_base(force=True)
        self.assertTrue(app._base_dirty)
        self.assertEqual(list(state.glob("*.tmp")), [])

    def test_the_event_queue_is_bounded_by_bytes(self):
        with mock.patch("tether.server.MAX_EVENT_BYTES", 10):
            self.app._emit({"kind": "write", "key": "a", "content": "12345678"})
            self.app._emit({"kind": "write", "key": "b", "content": "12345678"})
        self.assertEqual(len(self.app.events), 1)
        self.assertEqual(self.app.event_bytes, 8)
        self.assertEqual(self.app.floor, 1)

    def test_a_studio_write_does_not_replace_an_unscanned_disk_edit(self):
        self.sync({"a.server.lua": "one"})
        edit_on_disk(self.root / "a.server.lua", "disk")
        # The watcher has not seen this edit yet when Studio writes.
        self.app.write_file("a.server.lua", "studio")

        self.assertEqual(self.folder.read("a.server.lua"), "disk")
        plan = self.reconcile({"a.server.lua": "studio"})
        self.assertEqual(len(plan["review"]), 1)
        self.assertEqual(plan["review"][0]["diskContent"], "disk")
        self.assertEqual(plan["review"][0]["studioContent"], "studio")

    def test_a_disk_edit_during_the_compare_is_not_overwritten(self):
        self.sync({"a.server.lua": "one"})
        real_list = self.folder.list_files

        def list_then_edit():
            files = real_list()
            edit_on_disk(self.root / "a.server.lua", "newer")
            return files

        with mock.patch.object(self.folder, "list_files", side_effect=list_then_edit):
            plan = self.reconcile({"a.server.lua": "studio"})

        self.assertEqual(self.folder.read("a.server.lua"), "newer")
        self.assertEqual(len(plan["review"]), 1)
        self.assertEqual(plan["review"][0]["diskContent"], "newer")
        self.assertEqual(plan["review"][0]["studioContent"], "studio")

    def test_a_disk_edit_during_the_compare_is_not_deleted(self):
        self.sync({"a.server.lua": "one"})
        real_list = self.folder.list_files

        def list_then_edit():
            files = real_list()
            edit_on_disk(self.root / "a.server.lua", "newer")
            return files

        with mock.patch.object(self.folder, "list_files", side_effect=list_then_edit):
            plan = self.reconcile({})

        self.assertEqual(self.folder.read("a.server.lua"), "newer")
        self.assertEqual(len(plan["review"]), 1)
        self.assertEqual(plan["review"][0]["diskContent"], "newer")
        self.assertIsNone(plan["review"][0]["studioContent"])

    def test_a_failed_compare_keeps_the_existing_review_items(self):
        self.sync({"a.server.lua": "one"})
        self.folder.write("a.server.lua", "disk")
        self.reconcile({"a.server.lua": "studio"})
        self.assertEqual(len(self.app.conflicts), 1)

        # A new connection starts with a page, but the folder cannot be
        # listed.  The old Review item must survive so neither side is freed.
        with mock.patch.object(
            self.folder, "list_files", side_effect=NameClash("two names differ only in case")
        ):
            plan = self.reconcile({"b.server.lua": "x"})

        self.assertFalse(plan["ok"])
        self.assertTrue(self.app.conflicts)
        self.assertTrue(self.app.studio_paths)


class ChangeStreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = SyncFolder(Path(self.tmp.name))
        self.app = TetherApp(self.folder, "token")

    def test_changes_stay_until_they_are_acknowledged(self):
        self.app._emit({"kind": "write", "path": "a.lua", "key": "a|module", "content": "x"})
        first = self.app.changes_since(0)
        second = self.app.changes_since(0)
        self.assertEqual(first["changes"], second["changes"])
        self.assertEqual(first["revision"], 1)
        self.app.acknowledge(1)
        self.assertEqual(self.app.changes_since(1)["changes"], [])

    def test_acknowledging_uses_the_event_content_not_the_latest_file(self):
        path = Path(self.tmp.name) / "a.server.lua"
        path.write_text("applied", encoding="utf-8")
        self.app._emit({
            "kind": "write",
            "path": "a.server.lua",
            "key": "a|server",
            "content": "applied",
        })
        page = self.app.changes_since(0)
        # The file changes again before the plugin has a chance to acknowledge.
        path.write_text("newer", encoding="utf-8")
        self.app.acknowledge(page["revision"])
        self.assertEqual(self.app.base["a|server"], content_hash("applied"))

    def test_a_page_reports_the_last_revision_it_contains(self):
        for number in range(3):
            self.app._emit({
                "kind": "write",
                "path": "f%d.lua" % number,
                "key": "f%d|module" % number,
                "content": "x",
            })
        page = self.app.changes_since(0)
        self.assertEqual(page["revision"], 3)
        self.assertEqual([item["revision"] for item in page["changes"]], [1, 2, 3])

    def test_a_far_away_plugin_is_asked_to_compare_again(self):
        self.app._emit({"kind": "write", "path": "a.lua", "key": "a|module", "content": "x"})
        self.app.acknowledge(1)
        page = self.app.changes_since(0)
        self.assertTrue(page["reset"])


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = SyncFolder(self.root)
        self.app = TetherApp(self.folder, "token")
        self.app.sync = self.app.reconcile

    def test_a_rename_is_one_move_not_a_delete_and_a_create(self):
        self.folder.write("old.server.lua", "same")
        self.app.reconcile([("old.server.lua", "same")], start=True)
        self.app.acknowledge(self.app.revision)
        os.rename(self.root / "old.server.lua", self.root / "new.server.lua")
        self.app.scan_once()
        changes = self.app.changes_since(0)["changes"]
        kinds = [item["kind"] for item in changes]
        self.assertIn("rename", kinds)
        self.assertNotIn("delete", kinds)
        rename = [item for item in changes if item["kind"] == "rename"][0]
        self.assertEqual(rename["from"], "old.server.lua")
        self.assertEqual(rename["to"], "new.server.lua")

    def test_a_studio_write_during_a_scan_is_not_undone(self):
        self.folder.write("a.server.lua", "old")
        self.folder.write("a.server.lua", "disk")
        original = self.folder.read

        def slow_read(relative):
            if relative == "a.server.lua" and not done:
                done.append(True)
                # Studio saves while the watcher is reading the old bytes.
                self.app.write_file("a.server.lua", "studio")
                return "disk"
            return original(relative)

        done = []
        with mock.patch.object(self.folder, "read", side_effect=slow_read):
            self.app.scan_once()
        self.assertEqual(self.folder.read("a.server.lua"), "studio")
        writes = [
            item
            for item in self.app.changes_since(0)["changes"]
            if item["kind"] == "write" and item["content"] == "disk"
        ]
        self.assertEqual(writes, [])


class PlaceGuardTests(unittest.TestCase):
    """The folder remembers the place it was last synced with."""

    OBBU = {"id": 111, "name": "Obby"}
    OTHER = {"id": 222, "name": "TestPlace"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = SyncFolder(self.root)
        self.app = TetherApp(self.folder, "token")

    def test_first_sync_adopts_the_place_without_asking(self):
        plan = self.app.reconcile(
            [("a.server.lua", "one")], start=True, place=dict(self.OBBU)
        )
        self.assertNotIn("placeChanged", plan)
        self.assertEqual(plan["place"], self.OBBU)
        self.assertEqual(self.folder.read("a.server.lua"), "one")

    def test_the_same_place_continues_silently(self):
        self.app.reconcile([("a.server.lua", "one")], start=True, place=dict(self.OBBU))
        plan = self.app.reconcile(
            [("a.server.lua", "two")], start=True, place=dict(self.OBBU)
        )
        self.assertNotIn("placeChanged", plan)
        self.assertEqual(self.folder.read("a.server.lua"), "two")

    def test_a_different_place_changes_nothing(self):
        self.app.reconcile([("a.server.lua", "one")], start=True, place=dict(self.OBBU))
        # Make both sides move, so a mistaken sync would have plenty to do.
        self.folder.write("a.server.lua", "disk edit")
        plan = self.app.reconcile(
            [("a.server.lua", "studio edit"), ("b.server.lua", "new")],
            start=True,
            place=dict(self.OTHER),
        )
        self.assertEqual(plan["placeChanged"]["stored"], self.OBBU)
        self.assertEqual(plan["placeChanged"]["current"], self.OTHER)
        self.assertEqual(plan["toStudio"], [])
        self.assertEqual(plan["toDisk"], 0)
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertEqual(plan["deleteStudio"], [])
        self.assertEqual(self.app.place, self.OBBU)
        self.assertEqual(self.folder.read("a.server.lua"), "disk edit")
        self.assertFalse((self.root / "b.server.lua").exists())

    def test_confirming_adopts_the_new_place_and_proceeds(self):
        self.app.reconcile([("a.server.lua", "one")], start=True, place=dict(self.OBBU))
        plan = self.app.reconcile(
            [("a.server.lua", "two")],
            start=True,
            place=dict(self.OTHER),
            confirm_place=True,
        )
        self.assertNotIn("placeChanged", plan)
        self.assertEqual(self.app.place, self.OTHER)
        self.assertEqual(self.folder.read("a.server.lua"), "two")

    def test_ids_win_over_names(self):
        self.app.reconcile([], start=True, place=dict(self.OBBU))
        renamed = {"id": 111, "name": "Obby Renamed"}
        plan = self.app.reconcile([], start=True, place=renamed)
        self.assertNotIn("placeChanged", plan)
        same_name = {"id": 222, "name": "Obby"}
        plan = self.app.reconcile([], start=True, place=same_name)
        self.assertIn("placeChanged", plan)

    def test_unsaved_places_fall_back_to_names(self):
        self.app.reconcile([], start=True, place={"id": 0, "name": "Obby"})
        plan = self.app.reconcile([], start=True, place={"id": 0, "name": "Obby"})
        self.assertNotIn("placeChanged", plan)
        plan = self.app.reconcile([], start=True, place={"id": 0, "name": "Other"})
        self.assertIn("placeChanged", plan)

    def test_old_clients_that_omit_the_place_never_prompt(self):
        self.app.reconcile([("a.server.lua", "one")], start=True, place=dict(self.OBBU))
        plan = self.app.reconcile([("a.server.lua", "two")], start=True)
        self.assertNotIn("placeChanged", plan)
        self.assertEqual(self.folder.read("a.server.lua"), "two")
        self.assertEqual(self.app.place, self.OBBU)

    def test_the_place_round_trips_through_the_saved_state(self):
        state = Path(self.tmp.name) / "state"
        app = TetherApp(SyncFolder(self.root), "token", state_dir=state)
        app.reconcile([], start=True, place=dict(self.OBBU))
        app.save_base(force=True)

        again = TetherApp(SyncFolder(self.root), "token", state_dir=state)
        self.assertEqual(again.place, self.OBBU)


if __name__ == "__main__":
    unittest.main()
