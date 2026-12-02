#!/usr/bin/env python3
"""Run the Tether tests and print something a person can read.

    python3 tests/run.py

Standard library only, like the rest of the project.  The plain
``python -m unittest discover -s tests -v`` command still works; this file only
changes how the result is shown.
"""
from __future__ import annotations

import os
import sys
import time
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent

# Tests import ``tether`` from the checkout, not from an installed copy.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _can_print(text: str) -> bool:
    """True when the terminal can show ``text``, so old consoles get ASCII."""
    encoding = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        text.encode(encoding)
    except (LookupError, UnicodeError):
        return False
    return True


class Style:
    """Colours and marks, switched off when they would only add noise."""

    def __init__(self) -> None:
        self.colour = self._wanted()
        if _can_print("\u2713"):
            self.pass_mark, self.fail_mark, self.skip_mark = "\u2713", "\u2717", "-"
        else:
            self.pass_mark, self.fail_mark, self.skip_mark = "ok", "FAIL", "skip"

    @staticmethod
    def _wanted() -> bool:
        if os.environ.get("NO_COLOR") is not None:
            return False
        if os.environ.get("TERM") == "dumb":
            return False
        if not sys.stdout.isatty():
            return False
        if os.name == "nt":
            os.system("")  # ask the Windows console to understand colour codes
        return True

    def _paint(self, text: str, code: str) -> str:
        if not self.colour:
            return text
        return "\033[%sm%s\033[0m" % (code, text)

    def green(self, text: str) -> str:
        return self._paint(text, "32")

    def red(self, text: str) -> str:
        return self._paint(text, "31")

    def yellow(self, text: str) -> str:
        return self._paint(text, "33")

    def bold(self, text: str) -> str:
        return self._paint(text, "1")

    def dim(self, text: str) -> str:
        return self._paint(text, "2")


def _short(filename: str) -> str:
    """A traceback file name relative to the checkout, when possible."""
    try:
        return str(Path(filename).resolve().relative_to(ROOT))
    except (OSError, ValueError):
        return filename


def _human_name(test) -> str:
    """``test_a_rename_is_found`` -> ``A rename is found``."""
    name = getattr(test, "_testMethodName", "") or test.id().rsplit(".", 1)[-1]
    if name.startswith("test_"):
        name = name[5:]
    name = name.replace("_", " ").strip()
    return name[:1].upper() + name[1:] if name else name


def _module_label(module: str) -> str:
    if module.startswith("test_"):
        return "tests/%s.py" % module
    return module or "(unknown module)"


class HumanResult(unittest.TextTestResult):
    """Collects the result and prints one readable line per test."""

    def __init__(self, stream, descriptions, verbosity, style):
        super().__init__(stream, descriptions, verbosity)
        self.style = style
        self.counts = {"pass": 0, "fail": 0, "error": 0, "skip": 0, "xfail": 0}
        self._started = 0.0
        self._outcome = ("pass", [])
        self._module = None
        self._class = None

    # -- printing helpers ------------------------------------------------
    def _write(self, text: str = "") -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def _group(self, test) -> None:
        module = type(test).__module__ or ""
        name = type(test).__name__ or ""
        if module != self._module:
            self._module, self._class = module, None
            self._write()
            self._write(self.style.bold(_module_label(module)))
        if name != self._class:
            self._class = name
            self._write("  " + self.style.bold(name))

    def _reason(self, err) -> list:
        """The first line of the exception, with the place it happened.

        The full traceback is printed once, at the end, so the list of tests
        stays easy to scan.
        """
        exc_type, exc, tb = err
        lines = "".join(traceback.format_exception_only(exc_type, exc)).strip().splitlines()
        text = lines[0] if lines else exc_type.__name__
        frames = traceback.extract_tb(tb)
        if frames:
            frame = frames[-1]
            text = "%s:%d: %s" % (_short(frame.filename), frame.lineno, text)
        return [text]

    def _mark(self, status: str) -> str:
        marks = {
            "pass": (self.style.pass_mark, self.style.green),
            "fail": (self.style.fail_mark, self.style.red),
            "error": (self.style.fail_mark, self.style.red),
            "skip": (self.style.skip_mark, self.style.yellow),
            "xfail": (self.style.skip_mark, self.style.yellow),
        }
        symbol, paint = marks[status]
        return paint(symbol)

    # -- unittest callbacks ----------------------------------------------
    def startTest(self, test) -> None:
        super().startTest(test)
        self._started = time.perf_counter()
        self._outcome = ("pass", [])
        self._group(test)

    def stopTest(self, test) -> None:
        elapsed = time.perf_counter() - self._started
        status, detail = self._outcome or ("pass", [])
        self.counts[status] += 1
        self._write(
            "    %s %s  %s"
            % (self._mark(status), _human_name(test), self.style.dim("%.2fs" % elapsed))
        )
        for line in detail:
            self._write("        " + line)
        super().stopTest(test)

    def addSuccess(self, test) -> None:
        super().addSuccess(test)
        self._outcome = ("pass", [])

    def addFailure(self, test, err) -> None:
        super().addFailure(test, err)
        self._outcome = ("fail", self._reason(err))

    def addError(self, test, err) -> None:
        super().addError(test, err)
        self._outcome = ("error", self._reason(err))

    def addSkip(self, test, reason) -> None:
        super().addSkip(test, reason)
        self._outcome = ("skip", [reason])

    def addExpectedFailure(self, test, err) -> None:
        super().addExpectedFailure(test, err)
        self._outcome = ("xfail", [])

    def addUnexpectedSuccess(self, test) -> None:
        super().addUnexpectedSuccess(test)
        self._outcome = ("fail", ["this test was expected to fail, but passed"])

    # -- end of the run --------------------------------------------------
    def print_errors(self) -> None:
        """Full tracebacks for anything that went wrong, kept at the end."""
        if not self.failures and not self.errors:
            return
        self._write()
        self._write(self.style.bold("Problems"))
        for label, entries in (("Failure", self.failures), ("Error", self.errors)):
            for test, trace in entries:
                self._write()
                self._write(self.style.red("%s: %s" % (label, test.id())))
                for line in trace.rstrip().splitlines():
                    self._write("  " + line)

    def print_summary(self, elapsed: float) -> None:
        counts = self.counts
        parts = []
        if counts["pass"]:
            parts.append("%d passed" % counts["pass"])
        if counts["fail"]:
            parts.append("%d failed" % counts["fail"])
        if counts["error"]:
            parts.append("%d errored" % counts["error"])
        if counts["skip"]:
            parts.append("%d skipped" % counts["skip"])
        if counts["xfail"]:
            parts.append(
                "%d expected failure%s"
                % (counts["xfail"], "" if counts["xfail"] == 1 else "s")
            )
        if not parts:
            parts.append("no tests ran")
        text = "Result: %s in %.2fs" % (", ".join(parts), elapsed)
        problems = counts["fail"] + counts["error"]
        self._write()
        self._write(self.style.red(text) if problems else self.style.green(text))


def main() -> int:
    style = Style()
    stream = sys.stdout
    suite = unittest.TestLoader().discover(
        str(TESTS), pattern="test_*.py", top_level_dir=str(TESTS)
    )
    if suite.countTestCases() == 0:
        stream.write("No tests found in %s\n" % TESTS)
        return 1

    result = HumanResult(stream, descriptions=True, verbosity=0, style=style)
    stream.write(style.bold("Tether tests") + "\n")
    started = time.perf_counter()
    try:
        suite.run(result)
    except KeyboardInterrupt:
        stream.write("\nInterrupted\n")
        return 130
    elapsed = time.perf_counter() - started

    result.print_errors()
    result.print_summary(elapsed)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
