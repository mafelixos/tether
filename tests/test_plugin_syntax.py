"""The whole Studio plugin must parse as Lua.

``tests/test_names.py`` only runs the name-encoding block, and the plugin
itself uses Luau's ``x += 1`` shorthand, so a syntax error anywhere else in
``plugin/Tether.server.lua`` would not be noticed until Studio tried to load
it.  This test expands that shorthand into ordinary assignments and parses the
whole file with Lua 5.1.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN = REPO_ROOT / "plugin" / "Tether.server.lua"

# Luau's "x += 1" means "x = x + 1".  Only plain variables use it here.
INCREMENT = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)\s*\+=\s*(.+)$", re.MULTILINE)


def lua_binary():
    for name in ("lua5.1", "luajit", "lua"):
        found = shutil.which(name)
        if found:
            return found
    return None


IN_CI = os.environ.get("CI", "").lower() == "true"


@unittest.skipIf(
    lua_binary() is None and not IN_CI,
    "no Lua interpreter is installed",
)
class PluginSyntaxTests(unittest.TestCase):
    def setUp(self):
        self.lua = lua_binary()
        if self.lua is None:
            self.fail("Lua is required in CI to check the plugin's syntax")

    def test_the_plugin_parses(self):
        text = PLUGIN.read_text(encoding="utf-8")
        expanded = INCREMENT.sub(r"\1\2 = \2 + \3", text)
        self.assertNotEqual(expanded, text, "the plugin no longer uses +=; check the pattern")

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plugin.lua"
            path.write_text(expanded, encoding="utf-8")
            program = (
                "local chunk, err = loadfile(arg[1])\n"
                "if not chunk then\n"
                "\tio.stderr:write(tostring(err))\n"
                "\tos.exit(1)\n"
                "end\n"
            )
            script = Path(folder) / "parse.lua"
            script.write_text(program, encoding="utf-8")
            result = subprocess.run(
                [self.lua, str(script), str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
        if result.returncode != 0:
            self.fail("Lua could not parse the plugin: " + result.stderr.strip())
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
