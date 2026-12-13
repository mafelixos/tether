"""The Review diff preview must match what the plugin promises.

``diff.build`` in ``plugin/Tether.server.lua`` turns the disk copy and the
Studio copy of a conflicting script into the rows the Review tab draws.  The
block sits between ``-- @diff:begin`` and ``-- @diff:end`` and has no Roblox
dependencies, so this test runs it with a plain Lua interpreter.

Codepaths under test: line splitting, common prefix/suffix trimming, context
lines, folding a very long change into one "skip" row, RichText escaping, and
clipping one very long line.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN = REPO_ROOT / "plugin" / "Tether.server.lua"
BEGIN = "-- @diff:begin"
END = "-- @diff:end"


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


def text_of(value):
    return bytes.fromhex(value).decode("utf-8")


IN_CI = os.environ.get("CI", "").lower() == "true"


@unittest.skipIf(
    lua_binary() is None and not IN_CI,
    "no Lua interpreter is installed",
)
class DiffPreviewTests(unittest.TestCase):
    def setUp(self):
        self.lua = lua_binary()
        if self.lua is None:
            # CI installs Lua on every runner; if that ever stops working,
            # fail instead of silently skipping the plugin comparison.
            self.fail("Lua is required in CI to check the plugin's diff")

    def run_lua(self, program, payload=""):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".lua", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(plugin_block() + program)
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
        return result.stdout

    def build(self, disk, studio):
        """Runs diff.build and returns (added, removed, hidden, rows)."""
        program = r"""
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
	local first, second = string.match(line, "^(%x*) (%x*)$")
	local result = diff.build(fromHex(first), fromHex(second))
	local parts = {}
	for _, row in ipairs(result.rows) do
		if row.kind == "skip" then
			parts[#parts + 1] = "skip:" .. row.count
		else
			parts[#parts + 1] = row.kind .. ":" .. toHex(row.text)
		end
	end
	print(string.format(
		"%d|%d|%d|%s",
		result.added,
		result.removed,
		result.hidden,
		table.concat(parts, ",")
	))
end
"""
        out = self.run_lua(program, hex_of(disk) + " " + hex_of(studio) + "\n")
        added, removed, hidden, rows = out.strip().split("|")
        decoded = []
        if rows:
            for item in rows.split(","):
                kind, value = item.split(":", 1)
                decoded.append((kind, int(value)) if kind == "skip" else (kind, text_of(value)))
        return int(added), int(removed), int(hidden), decoded

    def test_a_changed_line_shows_both_sides(self):
        added, removed, hidden, rows = self.build("a\nb\nc", "a\nx\nc")
        self.assertEqual((added, removed, hidden), (1, 1, 0))
        self.assertEqual(
            rows,
            [("same", "a"), ("disk", "b"), ("studio", "x"), ("same", "c")],
        )

    def test_unchanged_text_has_no_rows(self):
        added, removed, hidden, rows = self.build("a\nb\n", "a\nb\n")
        self.assertEqual((added, removed, hidden, rows), (0, 0, 0, []))

    def test_only_the_changed_area_keeps_context(self):
        disk = "\n".join(str(number) for number in range(1, 11))
        studio = disk.replace("\n5\n", "\nfive\n")
        added, removed, hidden, rows = self.build(disk, studio)
        self.assertEqual((added, removed, hidden), (1, 1, 0))
        self.assertEqual(
            [kind for kind, _ in rows],
            ["same", "same", "disk", "studio", "same", "same"],
        )
        self.assertEqual([text for _, text in rows], ["3", "4", "5", "five", "6", "7"])

    def test_a_long_change_is_folded(self):
        disk = "start\n" + "\n".join("old %d" % n for n in range(100)) + "\nend"
        studio = "start\n" + "\n".join("new %d" % n for n in range(100)) + "\nend"
        added, removed, hidden, rows = self.build(disk, studio)
        self.assertEqual((added, removed), (100, 100))
        # One context row at each end, 38 middle rows, and one "skip" marker.
        self.assertEqual(len(rows), 41)
        self.assertEqual(hidden, 162)
        self.assertEqual([kind for kind, _ in rows].count("skip"), 1)

    def test_crlf_and_lf_are_the_same_text(self):
        added, removed, hidden, rows = self.build("a\r\nb", "a\nb")
        self.assertEqual((added, removed, hidden, rows), (0, 0, 0, []))

    def test_a_trailing_newline_is_not_a_line(self):
        added, removed, hidden, rows = self.build("a\n", "a")
        self.assertEqual((added, removed, hidden, rows), (0, 0, 0, []))

    def test_an_empty_file_becomes_additions(self):
        added, removed, hidden, rows = self.build("", "line")
        self.assertEqual((added, removed), (1, 0))
        self.assertEqual(rows, [("studio", "line")])

    def test_code_is_escaped_for_richtext(self):
        program = 'print(diff.escape("<b> & </b>"))\n'
        self.assertEqual(self.run_lua(program).strip(), "&lt;b&gt; &amp; &lt;/b&gt;")

    def test_a_long_line_is_clipped(self):
        program = 'local text = string.rep("x", 12)\nprint(diff.clip(text, 4))\n'
        self.assertEqual(self.run_lua(program).strip(), "xxxx ...")

    def test_a_short_line_is_not_clipped(self):
        program = 'print(diff.clip("short", 10))\n'
        self.assertEqual(self.run_lua(program).strip(), "short")


if __name__ == "__main__":
    unittest.main()
