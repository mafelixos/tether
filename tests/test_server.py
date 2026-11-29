import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tether.server import (
    MAX_CONTENT_BYTES,
    InvalidPath,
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

    def test_missing_token_is_rejected(self):
        status, _ = self.call("GET", "/health", token=None)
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


if __name__ == "__main__":
    unittest.main()