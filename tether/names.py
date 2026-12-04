"""Reversible file names for Studio instances.

Studio accepts names that disks do not (``Foo?``, a trailing dot, ``CON``) and
that two operating systems treat differently (``Main`` and ``main``).  Tether
turns a name into a safe token that can be turned back into the same name, so
a folder copied between machines never renames or loses a script.

These rules are mirrored, function for function, in the "Name encoding" block
of ``plugin/Tether.server.lua``.  ``tests/test_names.py`` runs that Lua block
against the same cases, so the two copies cannot drift apart silently.
"""

from __future__ import annotations

import re
from typing import Optional

# Encoded names the plugin writes are at most this many bytes.  A hand-made
# file may be a little longer; the server accepts up to MAX_PATH_LENGTH for
# the whole path.  200 leaves room for the class suffix and the extension
# inside the 255-byte limit used by Windows and most other file systems.
MAX_SEGMENT_BYTES = 200

# Characters no file system accepts, plus "~" (the escape marker) and the
# parentheses used for GUI folder names.
_UNSAFE = frozenset('/\\:*?"<>|()~')

# Windows device names cannot be used as file names, with or without an
# extension ("NUL.txt" is still the NUL device).
_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$"]
    + ["COM%d" % number for number in range(1, 10)]
    + ["LPT%d" % number for number in range(1, 10)]
)

_ESCAPE = re.compile(r"~([0-9A-Fa-f]{2})")
_RESERVED_MARKER = "~R"

# A name that ends in these could otherwise be mistaken for the Rojo suffix
# that says which kind of script a file holds.
_SCRIPT_SUFFIXES = (".server", ".client")


def is_reserved(name: str) -> bool:
    """True for names Windows keeps for devices, whatever the extension is."""
    return name.split(".", 1)[0].upper() in _RESERVED


def _escape_byte(byte: int) -> str:
    return "~%02X" % byte


def encode_name(name: str) -> Optional[str]:
    """A safe, reversible file name (without extension), or None if too long."""
    if not isinstance(name, str) or not name:
        return None

    # Checked on the original name: "CON.server" is still the CON device.
    reserved = is_reserved(name)

    # A trailing dot or space is dropped by Windows, so escape those bytes.
    body = name.rstrip(" .")
    tail = name[len(body):]

    out = bytearray()
    for byte in body.encode("utf-8"):
        if byte < 0x20 or byte == 0x7F or chr(byte) in _UNSAFE:
            out += _escape_byte(byte).encode("ascii")
        else:
            out.append(byte)
    for byte in tail.encode("utf-8"):
        out += _escape_byte(byte).encode("ascii")

    encoded = out.decode("utf-8")
    # ".server"/".client" at the end of a *name* would read as a file suffix.
    # This runs after escaping so the marker itself is not escaped again.
    if encoded.endswith(_SCRIPT_SUFFIXES):
        encoded = encoded[:-7] + "~2E" + encoded[-6:]
    if reserved:
        encoded = _RESERVED_MARKER + encoded
    if len(encoded.encode("utf-8")) > MAX_SEGMENT_BYTES:
        return None
    return encoded


def decode_name(encoded: str) -> Optional[str]:
    """The Studio name a file name came from, or None if it isn't valid UTF-8."""
    if not isinstance(encoded, str) or not encoded:
        return None
    text = encoded[len(_RESERVED_MARKER):] if encoded.startswith(_RESERVED_MARKER) else encoded

    raw = bytearray()
    position = 0
    try:
        for match in _ESCAPE.finditer(text):
            raw += text[position:match.start()].encode("utf-8")
            raw.append(int(match.group(1), 16))
            position = match.end()
        raw += text[position:].encode("utf-8")
        return raw.decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        # A surrogate escape (from a file name that isn't valid UTF-8) cannot
        # be encoded, and an escape may decode to bytes that aren't UTF-8.
        return None


def case_key(path: str) -> str:
    """A key that is equal for paths a case-insensitive disk would merge."""
    return path.casefold()


__all__ = [
    "MAX_SEGMENT_BYTES",
    "case_key",
    "decode_name",
    "encode_name",
    "is_reserved",
]
