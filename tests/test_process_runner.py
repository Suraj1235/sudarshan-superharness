import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from process_runner import _resolve_argv, bound_text, run_bounded_process
from run_lease import process_alive


def _wait_until_dead(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process_alive(pid) is False:
            return True
        time.sleep(0.05)
    return process_alive(pid) is False


class TestProcessRunner(unittest.TestCase):
    def test_windows_resolves_path_commands_to_their_real_launcher(self):
        with mock.patch("process_runner.os.name", "nt"), mock.patch(
            "process_runner.shutil.which", return_value=r"C:\Program Files\nodejs\npm.CMD"
        ) as which:
            resolved = _resolve_argv(["npm", "test"], {"PATH": r"C:\Program Files\nodejs"})

        self.assertEqual(resolved, [r"C:\Program Files\nodejs\npm.CMD", "test"])
        which.assert_called_once_with("npm", path=r"C:\Program Files\nodejs")

    def test_non_windows_keeps_the_original_argument_vector(self):
        with mock.patch("process_runner.os.name", "posix"), mock.patch(
            "process_runner.shutil.which"
        ) as which:
            resolved = _resolve_argv(["npm", "test"], {"PATH": "/usr/bin"})

        self.assertEqual(resolved, ["npm", "test"])
        which.assert_not_called()

    def test_truncation_keeps_head_and_tail_and_marks_it(self):
        result = run_bounded_process(
            [
                sys.executable,
                "-c",
                "print('FIRST LINE'); print('x' * 200000); print('FAILED: 3 tests')",
            ],
            timeout_seconds=30,
            max_stdout_chars=300,
            max_stderr_chars=300,
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith("FIRST LINE\n"))
        self.assertTrue(result.stdout.endswith("FAILED: 3 tests\n"))
        self.assertIn("omitted", result.stdout)
        self.assertLessEqual(len(result.stdout), 300)
        self.assertTrue(result.stdout_truncated)
        self.assertGreater(result.stdout_omitted_bytes, 190000)
        self.assertFalse(result.stderr_truncated)

    def test_bound_text_is_exact_and_idempotent_for_short_text(self):
        self.assertEqual(bound_text("short", 10), ("short", False))
        bounded, truncated = bound_text("a" * 50 + "TAIL", 40)
        self.assertTrue(truncated)
        self.assertLessEqual(len(bounded), 40)
        self.assertTrue(bounded.endswith("TAIL"))

    def test_env_passes_through_unchanged(self):
        env = {"PATH": os.environ.get("PATH", ""), "ONLY_THIS": "visible"}
        if os.name == "nt":
            env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
        result = run_bounded_process(
            [sys.executable, "-c", "import os; print(sorted(k for k in os.environ if k == 'ONLY_THIS' or k == 'HOME'))"],
            env=env,
            timeout_seconds=30,
            max_stdout_chars=1000,
            max_stderr_chars=1000,
        )
        self.assertEqual(result.stdout.strip(), "['ONLY_THIS']")

    def test_unknown_user_is_rejected_before_spawning(self):
        if os.name != "posix":
            with self.assertRaisesRegex(ValueError, "POSIX"):
                run_bounded_process(
                    [sys.executable, "-c", "pass"],
                    timeout_seconds=5,
                    max_stdout_chars=10,
                    max_stderr_chars=10,
                    user="nobody",
                )
            return
        with self.assertRaisesRegex(ValueError, "unknown user"):
            run_bounded_process(
                [sys.executable, "-c", "pass"],
                timeout_seconds=5,
                max_stdout_chars=10,
                max_stderr_chars=10,
                user="no-such-user-sudarshan",
            )

    @unittest.skipIf(os.name == "nt", "POSIX signal semantics")
    def test_timeout_kills_a_sigterm_ignoring_descendant(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            pid_file = os.path.join(temp_dir, "child.pid")
            script = textwrap.dedent(
                f"""
                import subprocess, sys, time
                child = subprocess.Popen([sys.executable, "-c",
                    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "open({pid_file!r}, 'w').write(str(os.getpid())); time.sleep(60)"])
                time.sleep(60)
                """
            )
            started = time.monotonic()
            result = run_bounded_process(
                [sys.executable, "-c", script],
                timeout_seconds=1.5,
                max_stdout_chars=100,
                max_stderr_chars=100,
            )
            elapsed = time.monotonic() - started
            self.assertTrue(result.timed_out)
            self.assertIsNone(result.returncode)
            self.assertLess(elapsed, 8)
            with open(pid_file, "r", encoding="utf-8") as handle:
                child_pid = int(handle.read())
            self.assertTrue(_wait_until_dead(child_pid))

    @unittest.skipIf(os.name == "nt", "POSIX session semantics")
    def test_detached_pipe_holder_cannot_hang_the_runner(self):
        script = textwrap.dedent(
            """
            import subprocess, sys
            subprocess.Popen([sys.executable, "-c", "import os, time; os.setsid(); time.sleep(20)"])
            print("leader done", flush=True)
            """
        )
        started = time.monotonic()
        result = run_bounded_process(
            [sys.executable, "-c", script],
            timeout_seconds=10,
            max_stdout_chars=100,
            max_stderr_chars=100,
        )
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "leader done\n")
        self.assertTrue(result.stdout_truncated)

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_keyboard_interrupt_kills_the_process_group(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            pid_file = os.path.join(temp_dir, "child.pid")
            script = textwrap.dedent(
                f"""
                import subprocess, sys, time
                subprocess.Popen([sys.executable, "-c",
                    "import os, time; open({pid_file!r}, 'w').write(str(os.getpid())); time.sleep(60)"])
                time.sleep(60)
                """
            )
            real_wait = subprocess.Popen.wait
            calls = []

            def interrupting_wait(process, timeout=None):
                calls.append(timeout)
                if len(calls) == 1:
                    deadline = time.monotonic() + 10
                    while not os.path.exists(pid_file) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    raise KeyboardInterrupt
                return real_wait(process, timeout=timeout)

            with mock.patch.object(subprocess.Popen, "wait", interrupting_wait):
                with self.assertRaises(KeyboardInterrupt):
                    run_bounded_process(
                        [sys.executable, "-c", script],
                        timeout_seconds=30,
                        max_stdout_chars=100,
                        max_stderr_chars=100,
                    )
            with open(pid_file, "r", encoding="utf-8") as handle:
                child_pid = int(handle.read())
            self.assertTrue(_wait_until_dead(child_pid))


if __name__ == "__main__":
    unittest.main()
