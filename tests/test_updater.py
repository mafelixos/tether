import io
import json
import os
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tether import updater


class FakeResponse:
    """Just enough of the object ``urlopen`` returns for the download code."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.offset = 0

    def read(self, size: int = -1) -> bytes:
        if self.offset >= len(self.payload):
            return b""
        if size is None or size < 0:
            size = len(self.payload) - self.offset
        chunk = self.payload[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_tar(path: Path, members) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


class VersionTests(unittest.TestCase):
    def test_a_tag_may_start_with_a_dot(self):
        self.assertEqual(updater.clean_version("v.1.2.0"), "1.2.0")
        self.assertEqual(updater.clean_version("v1.3.0"), "1.3.0")
        self.assertEqual(updater.parse_version("v.1.2.0"), (1, 2, 0))

    def test_newer_compares_each_number(self):
        self.assertTrue(updater.is_newer("v1.3.0", "1.2.0"))
        self.assertTrue(updater.is_newer("1.10.0", "1.9.9"))
        self.assertFalse(updater.is_newer("v1.2.0", "1.2.0"))
        self.assertFalse(updater.is_newer("v1.1.9", "1.2.0"))


class AssetTests(unittest.TestCase):
    def test_the_asset_name_includes_the_platform_and_cpu(self):
        self.assertEqual(
            updater.platform_asset("linux", "x86_64"), "tether-linux-x64"
        )
        self.assertEqual(
            updater.platform_asset("linux", "aarch64"), "tether-linux-arm64"
        )
        self.assertEqual(
            updater.platform_asset("darwin", "arm64"), "tether-macos-arm64"
        )
        self.assertEqual(
            updater.platform_asset("win32", "AMD64"), "tether-windows-x64.exe"
        )

    def test_picking_an_asset_prefers_the_right_architecture(self):
        assets = [
            {"name": "tether-linux-x64"},
            {"name": "tether-linux-arm64"},
        ]
        picked = updater.pick_asset(assets, "linux", "arm64")
        self.assertEqual(picked["name"], "tether-linux-arm64")

    def test_picking_an_asset_falls_back_to_an_older_name(self):
        assets = [{"name": "tether-linux"}]
        picked = updater.pick_asset(assets, "linux", "x86_64")
        self.assertEqual(picked["name"], "tether-linux")

    def test_no_asset_means_no_guess(self):
        self.assertIsNone(updater.pick_asset([], "linux", "arm64"))

    def test_an_unknown_cpu_gets_no_build(self):
        self.assertEqual(updater.platform_asset("linux", "riscv64"), "")
        self.assertIsNone(
            updater.pick_asset([{"name": "tether-linux-x64"}], "linux", "riscv64")
        )


class ReleaseTests(unittest.TestCase):
    def test_the_release_reads_assets_and_checksums(self):
        payload = json.dumps(
            {
                "tag_name": "v1.3.0",
                "html_url": "https://example.invalid/release",
                "assets": [
                    {
                        "name": "tether-linux-x64",
                        "browser_download_url": "https://example.invalid/tether",
                        "size": 12,
                        "digest": "sha256:ABCDEF",
                    },
                    {"name": "no-url"},
                ],
            }
        ).encode("utf-8")
        with mock.patch(
            "tether.updater.urllib.request.urlopen", return_value=FakeResponse(payload)
        ):
            release = updater.latest_release()
        self.assertEqual(release["tag"], "v1.3.0")
        self.assertEqual(len(release["assets"]), 1)
        self.assertEqual(release["assets"][0]["sha256"], "abcdef")
        self.assertEqual(release["assets"][0]["size"], 12)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def download(self, payload, **kwargs):
        with mock.patch(
            "tether.updater.urllib.request.urlopen", return_value=FakeResponse(payload)
        ):
            return updater.download(
                "https://example.invalid/file", self.folder / "file", **kwargs
            )

    def test_a_download_is_checked_and_made_executable(self):
        payload = b"#!/bin/sh\necho hi\n"
        import hashlib

        digest = hashlib.sha256(payload).hexdigest()
        temp = self.download(payload, sha256=digest, size=len(payload))
        self.assertEqual(temp.read_bytes(), payload)
        if os.name != "nt":
            self.assertTrue(os.access(temp, os.X_OK))
        temp.unlink()

    def test_a_bad_checksum_is_refused(self):
        with self.assertRaises(updater.UpdateError):
            self.download(b"payload", sha256="0" * 64, size=7)
        self.assertEqual(list(self.folder.glob(".tether-download-*")), [])

    def test_a_short_download_is_refused(self):
        with self.assertRaises(updater.UpdateError):
            self.download(b"short", size=100)
        self.assertEqual(list(self.folder.glob(".tether-download-*")), [])

    def test_an_oversized_download_is_refused(self):
        with self.assertRaises(updater.UpdateError):
            self.download(b"0123456789", max_bytes=5)
        self.assertEqual(list(self.folder.glob(".tether-download-*")), [])


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def test_a_github_archive_with_one_top_folder(self):
        archive = self.folder / "source.tar.gz"
        make_tar(
            archive,
            {
                "tether-abc123/tether/__init__.py": b'VERSION = "1.3.0"\n',
                "tether-abc123/plugin/Tether.server.lua": b"-- plugin\n",
                "tether-abc123/README.md": b"ignored\n",
            },
        )
        updater.extract_source(archive, self.folder / "out")
        self.assertTrue((self.folder / "out" / "tether" / "__init__.py").is_file())
        self.assertTrue(
            (self.folder / "out" / "plugin" / "Tether.server.lua").is_file()
        )
        self.assertFalse((self.folder / "out" / "README.md").exists())

    def test_an_archive_without_a_top_folder(self):
        archive = self.folder / "source.tar.gz"
        make_tar(
            archive,
            {
                "tether/__init__.py": b'VERSION = "1.3.0"\n',
                "plugin/Tether.server.lua": b"-- plugin\n",
            },
        )
        updater.extract_source(archive, self.folder / "out")
        self.assertTrue((self.folder / "out" / "tether" / "__init__.py").is_file())

    def test_a_leading_metadata_entry_does_not_hide_the_source(self):
        archive = self.folder / "source.tar.gz"
        make_tar(
            archive,
            {
                "pax_global_header": b"metadata",
                "tether-1.3.0/tether/__init__.py": b'VERSION = "1.3.0"\n',
                "tether-1.3.0/plugin/Tether.server.lua": b"-- plugin\n",
            },
        )
        updater.extract_source(archive, self.folder / "out")
        self.assertTrue((self.folder / "out" / "tether" / "__init__.py").is_file())
        self.assertTrue(
            (self.folder / "out" / "plugin" / "Tether.server.lua").is_file()
        )

    def test_other_top_folders_are_ignored(self):
        archive = self.folder / "source.tar.gz"
        make_tar(
            archive,
            {
                "tether/__init__.py": b'VERSION = "1.3.0"\n',
                "docs/index.md": b"ignored\n",
            },
        )
        updater.extract_source(archive, self.folder / "out")
        self.assertTrue((self.folder / "out" / "tether" / "__init__.py").is_file())
        self.assertFalse((self.folder / "out" / "docs").exists())

    def test_a_path_outside_the_archive_is_refused(self):
        archive = self.folder / "source.tar.gz"
        make_tar(
            archive,
            {
                "repo/tether/__init__.py": b"",
                "repo/../../evil.txt": b"no",
            },
        )
        with self.assertRaises(updater.UpdateError):
            updater.extract_source(archive, self.folder / "out")
        self.assertFalse((self.folder / "evil.txt").exists())


class SwapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name)

    def test_the_previous_copy_is_kept(self):
        old = self.app / "tether"
        old.mkdir()
        (old / "__init__.py").write_text("old", encoding="utf-8")
        staging = self.app / "staging"
        (staging / "tether").mkdir(parents=True)
        (staging / "tether" / "__init__.py").write_text("new", encoding="utf-8")
        (staging / "plugin").mkdir()
        (staging / "plugin" / "Tether.server.lua").write_text(
            "-- plugin", encoding="utf-8"
        )

        updater.swap_source(staging, self.app)

        self.assertEqual(
            (self.app / "tether" / "__init__.py").read_text(encoding="utf-8"), "new"
        )
        self.assertEqual(
            (self.app / "tether.old" / "__init__.py").read_text(encoding="utf-8"),
            "old",
        )
        self.assertTrue((self.app / "plugin" / "Tether.server.lua").is_file())

    def test_source_version_is_read_from_the_copy(self):
        (self.app / "tether").mkdir()
        (self.app / "tether" / "__init__.py").write_text(
            'VERSION = "1.3.0"\n', encoding="utf-8"
        )
        self.assertEqual(updater.source_version(self.app), "1.3.0")
        self.assertEqual(updater.source_version(self.app / "missing"), "")


class BinarySwapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def test_the_new_build_replaces_the_old_one(self):
        target = self.folder / "tether"
        target.write_bytes(b"old")
        new = self.folder / "download"
        new.write_bytes(b"new")
        updater.swap_binary(new, target)
        self.assertEqual(target.read_bytes(), b"new")
        self.assertFalse(new.exists())
        if os.name != "nt":
            self.assertTrue(os.access(target, os.X_OK))


class CheckCachedTests(unittest.TestCase):
    def test_a_recent_answer_is_used_without_a_network_call(self):
        config = {
            "update_checked": int(time.time()),
            "update_available": "1.3.1",
        }
        with mock.patch(
            "tether.updater.latest_release", side_effect=AssertionError("network")
        ):
            self.assertEqual(updater.check_cached(config), "1.3.1")

    def test_an_old_answer_is_checked_again(self):
        parts = [int(piece) for piece in updater.VERSION.split(".")]
        newer = "%d.%d.%d" % (parts[0], parts[1], parts[2] + 1)
        config = {"update_checked": 0, "update_available": ""}
        with mock.patch(
            "tether.updater.latest_release", return_value={"tag": "v" + newer}
        ):
            self.assertEqual(updater.check_cached(config, max_age=100), newer)
        self.assertGreater(config["update_checked"], 0)

    def test_a_failed_check_keeps_the_previous_answer(self):
        config = {"update_checked": 0, "update_available": "1.2.9"}
        with mock.patch("tether.updater.latest_release", return_value=None):
            self.assertEqual(updater.check_cached(config, max_age=100), "1.2.9")


if __name__ == "__main__":
    unittest.main()
