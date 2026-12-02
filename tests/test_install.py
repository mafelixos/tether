import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tether import appcopy, shim
from tether.paths import app_dir
from tether.server import SyncFolder, TetherApp, TetherHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent


class AppCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(
            os.environ, {"TETHER_DATA_DIR": str(Path(self.tmp.name) / "data")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plugin = Path(self.tmp.name) / "plugin-template.lua"
        self.plugin.write_text("-- plugin", encoding="utf-8")

    def test_copy_has_the_package_and_the_plugin(self):
        target = appcopy.install_app_files(self.plugin)
        self.assertEqual(target, app_dir())
        self.assertTrue((target / "tether" / "__init__.py").is_file())
        self.assertTrue((target / "plugin" / "Tether.server.lua").is_file())
        self.assertEqual(list((target / "tether").rglob("__pycache__")), [])
        self.assertTrue(appcopy.app_files_present())

    def test_installing_twice_works(self):
        appcopy.install_app_files(self.plugin)
        appcopy.install_app_files(self.plugin)
        self.assertTrue((app_dir() / "tether" / "cli.py").is_file())

    def test_remove_deletes_the_copy(self):
        appcopy.install_app_files(self.plugin)
        appcopy.remove_app_files()
        self.assertFalse(app_dir().exists())


class ShimTests(unittest.TestCase):
    def test_command_runs_the_app_copy_not_the_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            with mock.patch.dict(os.environ, {"TETHER_DATA_DIR": str(data)}):
                with mock.patch.object(shim, "bin_dir", return_value=Path(tmp) / "bin"):
                    config = {}
                    target = shim.install_command(config)
                    text = target.read_text(encoding="utf-8")
                    self.assertIn(str(data / "app"), text)
                    self.assertIn("-m tether", text)
                    self.assertNotIn(str(REPO_ROOT), text)
                    self.assertEqual(config["command_path"], str(target))

    @unittest.skipIf(os.name == "nt", "Windows has no shell rc file")
    def test_the_path_line_points_at_the_command_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = Path(tmp) / ".zshrc"
            rc.write_text("# my settings\n", encoding="utf-8")
            with mock.patch.object(shim, "_rc_file", return_value=rc):
                with mock.patch.object(shim, "bin_dir", return_value=Path(tmp) / "my bin"):
                    self.assertEqual(shim.add_to_path(), rc)
                    # A second install must not add the line twice.
                    self.assertEqual(shim.add_to_path(), rc)
            text = rc.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# my settings\n"))
            self.assertEqual(text.count(shim.BLOCK_START), 1)
            self.assertIn(str(Path(tmp) / "my bin"), text)

    def test_a_path_entry_with_a_trailing_slash_still_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "bin"
            other = Path(tmp) / "other"
            # Use the platform's separator: ":" on POSIX, ";" on Windows.
            with mock.patch.object(shim, "bin_dir", return_value=folder):
                entries = os.pathsep.join([str(other), str(folder) + os.sep])
                with mock.patch.dict(os.environ, {"PATH": entries}):
                    self.assertTrue(shim.on_path())
                entries = os.pathsep.join([str(other), str(Path(tmp) / "opt")])
                with mock.patch.dict(os.environ, {"PATH": entries}):
                    self.assertFalse(shim.on_path())


class LanModeTests(unittest.TestCase):
    TOKEN = "lan-token"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = TetherApp(SyncFolder(Path(self.tmp.name)), self.TOKEN)
        self.server = TetherHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.app.port = self.port
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self.addCleanup(self.stop, thread)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def stop(self, thread):
        self.server.shutdown()
        thread.join(5)
        self.server.server_close()

    def status(self, host, token, path="/health"):
        headers = {"Host": host}
        if token is not None:
            headers["X-Tether-Token"] = token
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), headers=headers
        )
        try:
            with self.opener.open(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    def test_local_only_mode_rejects_other_host_names(self):
        self.assertEqual(self.status("192.168.1.23:34872", self.TOKEN), 403)

    def test_network_mode_accepts_other_host_names_with_the_key(self):
        self.app.allow_any_host = True
        self.assertEqual(self.status("192.168.1.23:34872", self.TOKEN), 200)

    def test_network_mode_still_needs_the_key(self):
        self.app.allow_any_host = True
        self.assertEqual(self.status("192.168.1.23:34872", None, "/files"), 401)
        self.assertEqual(self.status("192.168.1.23:34872", "wrong", "/files"), 401)

    def test_health_says_when_the_key_is_wrong(self):
        self.app.allow_any_host = True
        for token, expected in ((None, False), ("wrong", False), (self.TOKEN, True)):
            with self.subTest(token=token):
                headers = {"Host": "192.168.1.23:34872"}
                if token is not None:
                    headers["X-Tether-Token"] = token
                request = urllib.request.Request(
                    "http://127.0.0.1:%d/health" % self.port, headers=headers
                )
                with self.opener.open(request, timeout=5) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual(payload["authorized"], expected)


if __name__ == "__main__":
    unittest.main()