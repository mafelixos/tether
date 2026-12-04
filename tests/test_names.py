"""The file-name rules must be identical in Python and in the plugin.

``tether/names.py`` and the "Name encoding" block of ``plugin/Tether.server.lua``
are two copies of the same algorithm.  This test runs the Lua block with a real
Lua interpreter and compares it with the Python copy, so a change to one side
cannot silently drift away from the other.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tether.names import MAX_SEGMENT_BYTES, decode_name, encode_name, is_reserved

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN = REPO_ROOT / "plugin" / "Tether.server.lua"
BEGIN = "-- @names:begin"
END = "-- @names:end"

CASES = [
    "Main",
    "Main Menu",
    "Café",
    "日本語",
    "A (Frame)",
    "What?",
    "a/b\\c:d*e",
    'quote"angle<>pipe|',
    "trailing.",
    "trailing ",
    "two dots..",
    "~tilde",
    "CON",
    "con",
    "NUL.txt",
    "COM1",
    "LPT9",
    "CLOCK$",
    "CONIN$",
    "CONOUT$",
    "Foo.server",
    "Foo.client",
    "Foo.server.lua",
    "a" * 300,
    "é" * 150,
    "dot.space ",
]


def lua_binary():
    for name in ("lua5.1", "luajit", "lua"):
        found = shutil.which(name)
        if found:
            return found
    return None


def plugin_block():
    text = PLUGIN.read_text(encoding="utf-8")
    start = text.index(BEGIN)
    end = text.index(END, start)
    return text[start:end]


def hex_of(text):
    return text.encode("utf-8").hex()


class PythonNameTests(unittest.TestCase):
    def test_names_round_trip(self):
        for name in CASES:
            with self.subTest(name=name):
                encoded = encode_name(name)
                if len(name.encode("utf-8")) > MAX_SEGMENT_BYTES:
                    self.assertIsNone(encoded)
                    continue
                self.assertIsNotNone(encoded)
                self.assertEqual(decode_name(encoded), name)

    def test_reserved_names_are_marked(self):
        self.assertEqual(encode_name("CON"), "~RCON")
        self.assertEqual(encode_name("nul.txt"), "~Rnul.txt")
        self.assertTrue(is_reserved("COM1"))
        self.assertFalse(is_reserved("COM10"))

    def test_script_suffixes_are_escaped(self):
        self.assertEqual(encode_name("Foo.server"), "Foo~2Eserver")
        self.assertEqual(encode_name("Foo.client"), "Foo~2Eclient")
        self.assertEqual(decode_name("Foo~2Eserver"), "Foo.server")

    def test_unsafe_characters_are_escaped(self):
        self.assertEqual(encode_name("A (Frame)"), "A ~28Frame~29")
        self.assertEqual(encode_name("a/b"), "a~2Fb")
        self.assertEqual(encode_name("What?"), "What~3F")

    def test_empty_name_is_refused(self):
        self.assertIsNone(encode_name(""))


IN_CI = os.environ.get("CI", "").lower() == "true"


@unittest.skipIf(
    lua_binary() is None and not IN_CI,
    "no Lua interpreter is installed",
)
class LuaNameTests(unittest.TestCase):
    def setUp(self):
        self.lua = lua_binary()
        if self.lua is None:
            # CI installs Lua on every runner.  If that ever stops working,
            # fail instead of silently skipping the Python/plugin comparison.
            self.fail("Lua is required in CI to check the plugin's name rules")

    def run_lua(self, names):
        payload = "\n".join(hex_of(name) for name in names) + "\n"
        program = plugin_block() + r"""
local function fromHex(text)
	local out = {}
	for index = 1, #text, 2 do
		out[#out + 1] = string.char(tonumber(string.sub(text, index, index + 1), 16))
	end
	return table.concat(out)
end

local function toHex(text)
	local out = {}
	for index = 1, #text do
		out[#out + 1] = string.format("%02X", string.byte(text, index))
	end
	return table.concat(out)
end

for line in io.lines() do
	local name = fromHex(line)
	local encoded = encodeName(name)
	if encoded == nil then
		print("-")
	else
		local decoded = decodeName(encoded)
		print(toHex(encoded) .. " " .. (decoded and toHex(decoded) or "-"))
	end
end
"""
        with tempfile.NamedTemporaryFile(
            "w", suffix=".lua", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(program)
            script = handle.name
        try:
            result = subprocess.run(
                [self.lua, script],
                input=payload,
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            Path(script).unlink(missing_ok=True)
        if result.returncode != 0:
            self.fail("Lua failed: " + result.stderr)
        return result.stdout.splitlines()

    def test_lua_matches_python(self):
        lines = self.run_lua(CASES)
        self.assertEqual(len(lines), len(CASES))
        for name, line in zip(CASES, lines):
            with self.subTest(name=name):
                encoded = encode_name(name)
                if encoded is None:
                    self.assertEqual(line, "-")
                    continue
                encoded_hex, decoded_hex = line.split(" ", 1)
                self.assertEqual(
                    encoded_hex.lower(),
                    hex_of(encoded),
                    "the plugin encodes %r differently" % name,
                )
                self.assertEqual(decoded_hex.lower(), hex_of(name))


if __name__ == "__main__":
    unittest.main()
