import subprocess
import sys
import time
import unittest
from unittest import mock

from tether import service


def spawn(args):
    """A short-lived child whose pid we can test against."""
    process = subprocess.Popen(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL
    )
    # Give the child a moment to appear in the process table.
    for _ in range(50):
        if service._pid_alive(process.pid):
            break
        time.sleep(0.02)
    return process


class StartDetachedTests(unittest.TestCase):
    def test_a_command_that_exits_at_once_is_reported_as_a_failure(self):
        started = service.start_detached(
            [sys.executable, "-c", "raise SystemExit(1)"], settle_seconds=0.5
        )
        self.assertFalse(started)

    def test_a_missing_program_is_reported_as_a_failure(self):
        self.assertFalse(service.start_detached(["/nonexistent/tether-binary"]))

    def test_a_running_program_is_reported_as_a_success(self):
        created = []
        real_popen = subprocess.Popen

        def capture(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            created.append(child)
            return child

        def clean_up():
            for child in created:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

        self.addCleanup(clean_up)
        with mock.patch.object(service.subprocess, "Popen", side_effect=capture):
            started = service.start_detached(
                [sys.executable, "-c", "import time; time.sleep(5)"], settle_seconds=0.3
            )
        self.assertTrue(started)
        self.assertEqual(len(created), 1)


class StopPidTests(unittest.TestCase):
    def setUp(self):
        self.processes = []
        self.addCleanup(self._clean_up)

    def _clean_up(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

    def test_a_reused_pid_is_not_stopped(self):
        # A process that has nothing to do with Tether, as an unrelated
        # program would look after the operating system reused the number.
        process = spawn([sys.executable, "-c", "import time; time.sleep(30)"])
        self.processes.append(process)

        stopped = service.stop_pid(process.pid, wait_seconds=0.5)

        self.assertFalse(stopped)
        self.assertIsNone(process.poll(), "an unrelated process was stopped")

    def test_a_tether_process_is_stopped(self):
        # The command line is what the check looks at, so the extra arguments
        # are enough to make this child look like the server.  A real server
        # always runs with "run"; a stray "tether" alone is not enough.
        process = spawn(
            [sys.executable, "-c", "import time; time.sleep(30)", "tether", "run"]
        )
        self.processes.append(process)

        stopped = service.stop_pid(process.pid, wait_seconds=2.0)

        self.assertTrue(stopped)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.fail("still running after stop_pid said it stopped")

    def test_a_stale_pid_file_is_cleared(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        process.wait(timeout=10)

        with mock.patch("tether.service.pid_file") as pid_file:
            pid_file.return_value = mock.Mock()
            self.assertFalse(service.stop_pid(process.pid))
            pid_file.return_value.unlink.assert_called()

    def test_no_pid_is_not_an_error(self):
        self.assertFalse(service.stop_pid(None))


class LooksLikeTetherTests(unittest.TestCase):
    def check(self, command, expected):
        with mock.patch.object(service, "_process_command", return_value=command):
            self.assertEqual(service.looks_like_tether(123), expected)

    def test_a_python_module_server_is_recognised(self):
        self.check("/usr/bin/python3 -m tether run", True)

    def test_a_standalone_program_is_recognised(self):
        self.check("/home/user/.local/bin/tether run", True)

    def test_a_path_that_merely_contains_tether_is_not_recognised(self):
        self.check("/usr/bin/python3 /home/user/tether/tool.py run", False)

    def test_the_name_alone_is_not_enough(self):
        self.check("/usr/bin/python3 -c import time; time.sleep(30) tether", False)


if __name__ == "__main__":
    unittest.main()
