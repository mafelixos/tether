import argparse
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tether import cli, service, updater
from tether.paths import config_file, load_config


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(
            os.environ,
            {
                "TETHER_CONFIG_DIR": str(Path(self.tmp.name) / "config"),
                "TETHER_DATA_DIR": str(Path(self.tmp.name) / "data"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_status_leaves_a_damaged_config_alone(self):
        path = config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")

        args = argparse.Namespace(config_ok=False)
        config = load_config()
        with mock.patch.object(updater, "configured", return_value=True), mock.patch.object(
            updater, "check_cached", return_value=""
        ):
            with redirect_stdout(io.StringIO()):
                code = cli.command_status(config, args)

        self.assertEqual(code, 0)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")


class StartAndStopTests(unittest.TestCase):
    def test_stop_without_a_key_still_stops_the_server_by_pid(self):
        config = {"token": "", "port": 34872}
        with mock.patch.object(cli, "load_config", return_value=config), mock.patch.object(
            cli, "read_pid", return_value=4321
        ), mock.patch.object(service, "stop_pid") as stop_pid, mock.patch.object(
            cli, "check_health"
        ) as check_health:
            self.assertTrue(cli._stop_running())

        stop_pid.assert_called_once_with(4321)
        check_health.assert_not_called()

    def test_another_server_with_a_different_key_is_not_treated_as_ours(self):
        config = {"token": "key", "port": 34872}
        with mock.patch.object(
            cli, "check_health", return_value={"authorized": False}
        ), mock.patch.object(service, "start_detached") as start_detached:
            with redirect_stdout(io.StringIO()) as output:
                code = cli._start_background(config)

        self.assertEqual(code, 1)
        start_detached.assert_not_called()
        self.assertIn("different key", output.getvalue())


class OptionTests(unittest.TestCase):
    def test_a_relative_plugins_folder_is_stored_as_an_absolute_path(self):
        args = argparse.Namespace(path=None, port=None, plugins_dir="my-plugins")
        config = {}

        result = cli._apply_options(args, config)

        stored = Path(result["plugins_dir"])
        self.assertTrue(stored.is_absolute())
        self.assertEqual(stored, (Path.cwd() / "my-plugins").resolve())


class UpdateTests(unittest.TestCase):
    def test_the_binary_is_not_replaced_when_the_plugin_download_fails(self):
        config = {"token": "", "port": 34872}
        args = argparse.Namespace(check=False)
        with mock.patch.object(updater, "configured", return_value=True), mock.patch.object(
            updater, "latest_release", return_value={"tag": "v9.9.9"}
        ), mock.patch.object(updater, "is_newer", return_value=True), mock.patch.object(
            updater,
            "download_plugin",
            side_effect=updater.UpdateError("bad download"),
        ), mock.patch.object(updater, "install_binary") as install_binary, mock.patch.object(
            cli, "check_health", return_value=None
        ), mock.patch.object(
            sys, "frozen", True, create=True
        ), mock.patch.object(
            sys, "executable", "/tmp/tether"
        ):
            with redirect_stdout(io.StringIO()):
                code = cli.command_update(config, args)

        self.assertEqual(code, 1)
        install_binary.assert_not_called()


if __name__ == "__main__":
    unittest.main()
