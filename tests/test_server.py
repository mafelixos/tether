import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tether.server import (
    MAX_CONTENT_BYTES,
    InvalidPath,
    NameClash,
    SyncFolder,
    TetherApp,
    TetherHTTPServer,
    TooManyFiles,
    safe_path,
)


def edit_on_disk(path: Path, text: str) -> None:
    """Edit a file like an outside editor would, with a clearly newer timestamp.

    Some file systems only record whole seconds, so without this a quick
    edit could look unchanged and make a test flaky.
    """
    before = path.stat().st_mtime_ns if path.exists() else time.time_ns()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    newer = before + 5_000_000_000
    os.utime(path, ns=(newer, newer))


class PathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_accepts_a_normal_path(self):
        normalised, resolved = safe_path(self.root, "ServerScriptService/Main.lua")
        self.assertEqual(normalised, "ServerScriptService/Main.lua")
        self.assertTrue(str(resolved).startswith(str(self.root.resolve())))

    def test_accepts_gui_folder_names(self):
        path = "StarterGui/MainMenu (ScreenGui)/Frame (Frame)/PlayButton.lua"
        normalised, _ = safe_path(self.root, path)
        self.assertEqual(normalised, path)

    def test_rejects_bad_paths(self):
        bad_paths = [
            "",
            "../x.lua",
            "a/../b.lua",
            "/etc/x.lua",
            "\\x.lua",
            "C:/x.lua",
            "a//b.lua",
            "./a.lua",
            "notes.txt",
            "a\\b.lua",
            "a:b.lua",
            "a?.lua",
            "trailing.lua.",
            "a\x00.lua",
            "a" * 1025 + ".lua",
            "a\ud800.lua",  # a lone surrogate cannot be written as UTF-8
            None,
        ]
        for bad in bad_paths:
            with self.subTest(path=bad):
                with self.assertRaises(InvalidPath):
                    safe_path(self.root, bad)

    def test_rejects_symlink_that_leaves_the_folder(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        link = self.root / "link"
        try:
            os.symlink(outside.name, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("This system doesn't allow symlinks.")
        with self.assertRaises(InvalidPath):
            safe_path(self.root, "link/x.lua")


class SyncFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = SyncFolder(self.root)

    def test_write_then_list(self):
        self.folder.write("ServerScriptService/Main.lua", "print('hi')")
        self.assertEqual(
            self.folder.list_files(),
            [{"path": "ServerScriptService/Main.lua", "content": "print('hi')"}],
        )

    def test_unicode_round_trip(self):
        text = "print('héllo ✓')"
        self.folder.write("a.lua", text)
        self.assertEqual(self.folder.read("a.lua"), text)

    def test_write_leaves_no_temp_files(self):
        self.folder.write("a/b.lua", "x")
        leftovers = [
            name
            for _, _, names in os.walk(self.root)
            for name in names
            if name.startswith(".tether-")
        ]
        self.assertEqual(leftovers, [])

    def test_only_lua_files_are_listed(self):
        (self.root / "notes.txt").write_text("hello", encoding="utf-8")
        self.folder.write("a.lua", "x")
        self.assertEqual([item["path"] for item in self.folder.list_files()], ["a.lua"])

    def test_refuses_non_lua_write(self):
        with self.assertRaises(InvalidPath):
            self.folder.write("notes.txt", "x")

    def test_refuses_oversized_script(self):
        with self.assertRaises(TooManyFiles):
            self.folder.write("big.lua", "x" * (MAX_CONTENT_BYTES + 1))

    def test_case_clash_sees_a_file_added_after_startup(self):
        (self.root / "main.lua").write_text("one\n", encoding="utf-8")
        with self.assertRaises(NameClash):
            self.folder.write("Main.lua", "two\n")

    def test_refuses_content_that_is_not_utf8(self):
        with self.assertRaises(InvalidPath):
            self.folder.write("a.lua", "\ud800")

    def test_skips_a_file_name_that_is_not_utf8(self):
        try:
            name = os.fsdecode(b"caf\xe9.lua")
            (self.root / name).write_text("x", encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            self.skipTest("This system doesn't allow a non-UTF-8 file name.")
        self.assertEqual(self.folder.list_files(), [])

    def test_a_case_clash_created_outside_is_seen_by_the_next_listing(self):
        (self.root / "main.lua").write_text("one\n", encoding="utf-8")
        self.folder.list_files()  # remember the folder as it is now
        (self.root / "Main.lua").write_text("two\n", encoding="utf-8")
        # On a case-insensitive file system the second write replaced the
        # first, so there is no clash to see.  Ask the directory itself:
        # exists() would still find "main.lua" there.
        names = {entry.name for entry in self.root.iterdir()}
        if names != {"main.lua", "Main.lua"}:
            self.skipTest("This file system ignores case.")
        with self.assertRaises(NameClash):
            self.folder.list_files()

    def test_a_case_only_rename_does_not_replace_another_file(self):
        self.folder.write("foo.lua", "one")
        if (self.root / "Foo.lua").exists():
            self.skipTest("This file system ignores case.")
        # Created outside Tether, after the case index was built.
        (self.root / "Foo.lua").write_text("two", encoding="utf-8")

        result = self.folder.rename("foo.lua", "Foo.lua")

        self.assertIsNone(result)
        self.assertEqual((self.root / "foo.lua").read_text(encoding="utf-8"), "one")
        self.assertEqual((self.root / "Foo.lua").read_text(encoding="utf-8"), "two")


class ChangeTrackingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = TetherApp(SyncFolder(self.root), "token")

    def test_studio_write_is_not_reported_back(self):
        self.app.write_file("a.lua", "one")
        self.app.scan_once()
        self.assertEqual(self.app.take_changes(), [])

    def test_outside_edit_is_reported_once(self):
        edit_on_disk(self.root / "a.lua", "one")
        self.app.scan_once()
        self.assertEqual(self.app.take_changes(), [{"path": "a.lua", "content": "one"}])
        self.assertEqual(self.app.take_changes(), [])

    def test_edit_after_a_studio_write_is_reported(self):
        self.app.write_file("a.lua", "one")
        edit_on_disk(self.root / "a.lua", "two")
        self.app.scan_once()
        self.assertEqual(self.app.take_changes(), [{"path": "a.lua", "content": "two"}])

    def test_studio_write_replaces_a_queued_change(self):
        edit_on_disk(self.root / "a.lua", "disk")
        self.app.scan_once()
        self.app.write_file("a.lua", "studio")
        self.assertEqual(self.app.take_changes(), [])
        self.app.scan_once()
        self.assertEqual(self.app.take_changes(), [])

    def test_a_recreated_file_is_sent_again_after_a_delete_is_acknowledged(self):
        self.app.reconcile([("a.lua", "one")], start=True)
        (self.root / "a.lua").unlink()
        self.app.scan_once()
        page = self.app.changes_since(0)
        deletes = [item for item in page["changes"] if item.get("kind") == "delete"]
        self.assertEqual(len(deletes), 1)
        self.app.acknowledge(page["revision"])

        edit_on_disk(self.root / "a.lua", "one")
        plan = self.app.reconcile([], start=True)

        # Studio had no copy when the delete was acknowledged, so the file
        # must be sent again instead of being deleted as an old leftover.
        self.assertEqual(plan["toStudio"], [{"path": "a.lua", "content": "one"}])
        self.assertTrue((self.root / "a.lua").exists())


class ApiTests(unittest.TestCase):
    TOKEN = "test-token-123"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = TetherApp(SyncFolder(self.root), self.TOKEN)
        self.server = TetherHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.app.port = self.port
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_server)
        # Ignore system proxy settings so local requests stay local.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()

    def call(self, method, path, body=None, headers=None, token=TOKEN):
        request_headers = {}
        if token is not None:
            request_headers["X-Tether-Token"] = token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=data,
            method=method,
            headers=request_headers,
        )
        try:
            with self.opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            payload = json.loads(error.read().decode("utf-8"))
            error.close()
            return error.code, payload

    def test_health_with_token(self):
        status, payload = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["port"], self.port)

    def test_health_is_open_but_says_the_key_is_wrong(self):
        status, payload = self.call("GET", "/health", token=None)
        self.assertEqual(status, 200)
        self.assertFalse(payload["authorized"])
        self.assertNotIn("folder", payload)

    def test_files_need_the_token(self):
        status, _ = self.call("GET", "/files", token=None)
        self.assertEqual(status, 401)

    def test_wrong_token_is_rejected(self):
        status, _ = self.call("GET", "/files", token="not-the-token")
        self.assertEqual(status, 401)

    def test_browser_requests_are_rejected(self):
        status, _ = self.call("GET", "/files", headers={"Origin": "http://example.com"})
        self.assertEqual(status, 403)

    def test_other_host_names_are_rejected(self):
        status, _ = self.call("GET", "/files", headers={"Host": "example.com"})
        self.assertEqual(status, 403)

    def test_unknown_route(self):
        status, _ = self.call("GET", "/nothing-here")
        self.assertEqual(status, 404)

    def test_backup_needs_the_token(self):
        status, _ = self.call("POST", "/backup", {}, token=None)
        self.assertEqual(status, 401)

    def test_backup_zips_the_project_scripts(self):
        (self.root / "Main.lua").write_text("print('hi')\n", encoding="utf-8")
        data = self.root / "data"
        with mock.patch.dict(os.environ, {"TETHER_DATA_DIR": str(data)}):
            status, payload = self.call("POST", "/backup", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["files"], 1)
        self.assertTrue(payload["file"].endswith(".zip"))
        zips = list(data.rglob("*.zip"))
        self.assertEqual(len(zips), 1)
        self.assertEqual(zips[0].name, payload["file"])

    def reconcile(self, **extra):
        body = {"files": [], "complete": True, "start": True}
        body.update(extra)
        return self.call("POST", "/reconcile", body)

    def test_reconcile_asks_about_a_different_place(self):
        status, payload = self.reconcile(place={"id": "111", "name": "Obby"})
        self.assertEqual(status, 200)
        self.assertNotIn("placeChanged", payload)
        status, payload = self.reconcile(place={"id": 222, "name": "TestPlace"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["placeChanged"]["stored"], {"id": 111, "name": "Obby"})
        self.assertEqual(payload["placeChanged"]["current"], {"id": 222, "name": "TestPlace"})
        self.assertEqual(payload["place"], {"id": 111, "name": "Obby"})

    def test_no_place_named_means_no_guard(self):
        status, _ = self.reconcile(place={"id": 111, "name": "Obby"})
        self.assertEqual(status, 200)
        status, _ = self.reconcile()
        self.assertEqual(status, 200)

    def test_health_names_the_stored_place_only_when_authorized(self):
        self.reconcile(place={"id": 4242, "name": "Obby"})
        _, payload = self.call("GET", "/health")
        self.assertEqual(payload["place"], "Obby")
        _, payload = self.call("GET", "/health", token=None)
        self.assertNotIn("place", payload)

    def test_a_stale_epoch_is_refused(self):
        status, payload = self.reconcile(epoch="not-this-run")
        self.assertEqual(status, 409)
        status, payload = self.reconcile()
        self.assertEqual(status, 200)
        status, _ = self.reconcile(epoch=payload["epoch"])
        self.assertEqual(status, 200)

    def session_call(self, session, path="/files", extra=None):
        headers = {"X-Tether-Session": session}
        headers.update(extra or {})
        return self.call("GET", path, headers=headers)

    def test_the_first_session_wins_and_the_second_is_busy(self):
        status, _ = self.session_call("window-a")
        self.assertEqual(status, 200)
        status, payload = self.session_call("window-b")
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "busy")
        status, _ = self.session_call("window-a")
        self.assertEqual(status, 200)

    def test_requests_without_a_session_still_work(self):
        status, _ = self.session_call("window-a")
        self.assertEqual(status, 200)
        status, _ = self.call("GET", "/files")
        self.assertEqual(status, 200)
        status, _ = self.session_call("window-a")
        self.assertEqual(status, 200)

    def test_a_quiet_session_is_replaced(self):
        self.session_call("window-a")
        self.app.client_seen -= 1000
        status, _ = self.session_call("window-b")
        self.assertEqual(status, 200)
        status, payload = self.session_call("window-a")
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "busy")

    def test_takeover_replaces_the_active_session(self):
        self.session_call("window-a")
        status, _ = self.session_call(
            "window-b", extra={"X-Tether-Takeover": "1"}
        )
        self.assertEqual(status, 200)
        status, _ = self.session_call("window-a")
        self.assertEqual(status, 409)

    def test_health_stays_open_to_both_windows(self):
        self.session_call("window-a")
        status, _ = self.session_call("window-b", path="/health")
        self.assertEqual(status, 200)

    def test_backup_of_an_empty_project_says_so(self):
        data = self.root / "data"
        with mock.patch.dict(os.environ, {"TETHER_DATA_DIR": str(data)}):
            status, payload = self.call("POST", "/backup", {})
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["files"], 0)
        self.assertEqual(payload["file"], "")

    def test_studio_change_then_files(self):
        status, payload = self.call(
            "POST",
            "/studio-change",
            {"path": "Test/Hello.lua", "content": "print('hi')"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(
            (self.root / "Test" / "Hello.lua").read_text(encoding="utf-8"),
            "print('hi')",
        )

        status, files = self.call("GET", "/files")
        self.assertEqual(status, 200)
        self.assertEqual(files, [{"path": "Test/Hello.lua", "content": "print('hi')"}])

    def test_path_traversal_is_rejected(self):
        status, _ = self.call(
            "POST", "/studio-change", {"path": "../evil.lua", "content": "x"}
        )
        self.assertEqual(status, 400)
        self.assertFalse((self.root.parent / "evil.lua").exists())

    def test_incomplete_request_is_rejected(self):
        status, _ = self.call("POST", "/studio-change", {"path": "a.lua"})
        self.assertEqual(status, 400)

    def test_content_that_is_not_utf8_is_a_bad_request(self):
        status, _ = self.call(
            "POST", "/studio-change", {"path": "a.lua", "content": "\ud800"}
        )
        self.assertEqual(status, 400)
        self.assertFalse((self.root / "a.lua").exists())

    def test_a_path_that_is_not_utf8_is_a_bad_request(self):
        status, _ = self.call(
            "POST", "/studio-change", {"path": "a\ud800.lua", "content": "x"}
        )
        self.assertEqual(status, 400)

    def test_one_bad_script_does_not_fail_a_whole_batch(self):
        status, payload = self.call(
            "POST",
            "/studio-changes",
            {
                "files": [
                    {"path": "a.lua", "content": "\ud800"},
                    {"path": "b.lua", "content": "ok"},
                ]
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            (self.root / "b.lua").read_text(encoding="utf-8"), "ok"
        )

    def test_resolving_with_bad_content_is_refused(self):
        status, payload = self.call(
            "POST",
            "/resolve",
            {"path": "a.lua", "choice": "studio", "content": "\ud800"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])

    def test_more_than_twenty_deletes_at_once_needs_review(self):
        paths = ["script%02d.lua" % number for number in range(21)]
        status, _ = self.call("POST", "/studio-deletes", {"paths": paths})
        self.assertEqual(status, 409)

    def test_changes_starts_empty_and_reports_outside_edits(self):
        status, changes = self.call("GET", "/changes")
        self.assertEqual((status, changes), (200, []))

        edit_on_disk(self.root / "a.lua", "from disk")
        self.app.scan_once()
        status, changes = self.call("GET", "/changes")
        self.assertEqual(status, 200)
        self.assertEqual(changes, [{"path": "a.lua", "content": "from disk"}])

        status, changes = self.call("GET", "/changes")
        self.assertEqual(changes, [])

    def test_reconcile_answers_with_a_plan(self):
        (self.root / "ServerScriptService").mkdir()
        (self.root / "ServerScriptService" / "Main.server.lua").write_text(
            "print(1)", encoding="utf-8"
        )
        status, plan = self.call("POST", "/reconcile", {"files": [], "start": True})
        self.assertEqual(status, 200)
        self.assertTrue(plan["ok"])
        self.assertEqual(
            plan["toStudio"],
            [{"path": "ServerScriptService/Main.server.lua", "content": "print(1)"}],
        )

        # Studio says it has that script with other content.
        status, plan = self.call(
            "POST",
            "/reconcile",
            {"files": [{"path": "ServerScriptService/Main.server.lua", "content": "print(2)"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(plan["toDisk"], 1)
        self.assertEqual(
            (self.root / "ServerScriptService" / "Main.server.lua").read_text(encoding="utf-8"),
            "print(2)",
        )

    def test_a_rename_in_studio_moves_the_file_over_http(self):
        (self.root / "old.server.lua").write_text("same", encoding="utf-8")
        self.call(
            "POST",
            "/reconcile",
            {"files": [{"path": "old.server.lua", "content": "same"}], "start": True},
        )

        status, plan = self.call(
            "POST",
            "/reconcile",
            {"files": [{"path": "new.server.lua", "content": "same"}], "start": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(plan["deleteDisk"], 0)
        self.assertIsNone(plan["bulkDelete"])
        self.assertFalse((self.root / "old.server.lua").exists())
        self.assertTrue((self.root / "new.server.lua").exists())

    def test_a_rename_on_disk_tells_the_plugin_to_move_the_script(self):
        (self.root / "old.server.lua").write_text("same", encoding="utf-8")
        self.call(
            "POST",
            "/reconcile",
            {"files": [{"path": "old.server.lua", "content": "same"}], "start": True},
        )
        (self.root / "old.server.lua").rename(self.root / "new.server.lua")

        status, plan = self.call(
            "POST",
            "/reconcile",
            {"files": [{"path": "old.server.lua", "content": "same"}], "start": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            plan["renames"],
            [{"from": "old.server.lua", "to": "new.server.lua", "content": "same"}],
        )
        self.assertEqual(plan["deleteStudio"], [])
        self.assertEqual(plan["toDisk"], 0)

    def test_changes_can_be_read_without_losing_them(self):
        (self.root / "a.lua").write_text("one", encoding="utf-8")
        self.app.scan_once()

        status, page = self.call("GET", "/changes?since=0")
        self.assertEqual(status, 200)
        self.assertEqual(len(page["changes"]), 1)
        revision = page["revision"]

        # Reading again does not consume the change; only an ack does.
        status, again = self.call("GET", "/changes?since=0")
        self.assertEqual(len(again["changes"]), 1)

        status, acked = self.call("POST", "/changes/ack", {"revision": revision})
        self.assertEqual(status, 200)
        self.assertTrue(acked["ok"])
        status, empty = self.call("GET", "/changes?since=%d" % revision)
        self.assertEqual(empty["changes"], [])

    def test_a_conflict_can_be_settled_over_http(self):
        (self.root / "a.server.lua").write_text("one", encoding="utf-8")
        self.call("POST", "/reconcile", {"files": [{"path": "a.server.lua", "content": "one"}]})

        (self.root / "a.server.lua").write_text("disk", encoding="utf-8")
        status, plan = self.call(
            "POST", "/reconcile", {"files": [{"path": "a.server.lua", "content": "studio"}]}
        )
        self.assertEqual(len(plan["review"]), 1)

        status, result = self.call("POST", "/resolve", {"path": "a.server.lua", "choice": "studio"})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(
            (self.root / "a.server.lua").read_text(encoding="utf-8"), "studio"
        )


if __name__ == "__main__":
    unittest.main()