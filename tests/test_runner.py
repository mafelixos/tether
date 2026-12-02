import io
import unittest

import run


class FakeTest:
    """Just enough of a TestCase for the name helpers."""

    def __init__(self, name):
        self._testMethodName = name

    def id(self):
        return "some.module.SomeClass." + self._testMethodName


class RunnerOutputTests(unittest.TestCase):
    def _run(self, suite):
        stream = io.StringIO()
        result = run.HumanResult(
            stream, descriptions=True, verbosity=0, style=run.Style()
        )
        suite.run(result)
        result.print_errors()
        result.print_summary(0.0)
        return stream.getvalue(), result

    def test_names_read_like_sentences(self):
        self.assertEqual(
            run._human_name(FakeTest("test_a_rename_keeps_the_luau_extension")),
            "A rename keeps the luau extension",
        )

    def test_a_test_file_is_named_like_a_file(self):
        self.assertEqual(run._module_label("test_server"), "tests/test_server.py")
        self.assertEqual(run._module_label("other"), "other")

    def test_a_pass_is_reported_by_its_name(self):
        class Sample(unittest.TestCase):
            def test_it_works(self):
                pass

        text, result = self._run(unittest.TestSuite([Sample("test_it_works")]))
        self.assertIn("It works", text)
        self.assertIn("1 passed", text)
        self.assertTrue(result.wasSuccessful())

    def test_a_failure_shows_where_it_happened(self):
        class Sample(unittest.TestCase):
            def test_it_breaks(self):
                self.assertEqual(1, 2)

        text, result = self._run(unittest.TestSuite([Sample("test_it_breaks")]))
        self.assertIn("It breaks", text)
        self.assertIn("1 failed", text)
        self.assertIn("test_runner.py", text)
        self.assertFalse(result.wasSuccessful())


if __name__ == "__main__":
    unittest.main()
