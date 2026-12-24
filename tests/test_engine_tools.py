import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from engine_tools import LISTING_IGNORED_DIRECTORIES, ToolPolicyError, WorkspaceTools


GIT = shutil.which("git")


class TestWorkspaceTools(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.temp_dir.name, "ws")
        os.makedirs(self.workspace)
        self.tools = WorkspaceTools(self.workspace)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_read_and_write_are_confined_to_workspace(self):
        written = self.tools.write_file("src/app.py", "print('hello')\n")
        self.assertEqual(written["path"], "src/app.py")
        self.assertEqual(self.tools.read_file("src/app.py")["content"], "print('hello')\n")

        with self.assertRaises(ToolPolicyError):
            self.tools.write_file("../escape.txt", "no")
        with self.assertRaises(ToolPolicyError):
            self.tools.read_file(os.path.abspath(os.path.join(self.workspace, "..", "escape.txt")))

    def test_engine_state_directory_is_reserved(self):
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.write_file(".sudarshan/engine_state.json", "{}")

    def test_read_is_bounded_and_reports_truncation(self):
        self.tools.write_file("large.txt", "abcdefghij")
        result = self.tools.read_file("large.txt", max_chars=4)
        self.assertEqual(result["content"], "abcd")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["total_chars"], 10)

    def test_read_rejects_non_integer_limits(self):
        self.tools.write_file("a.txt", "x")
        for value in (None, "5", 0, True):
            with self.subTest(value=value):
                with self.assertRaises(ToolPolicyError):
                    self.tools.read_file("a.txt", max_chars=value)

    def test_exact_text_edit_is_atomic_and_rejects_ambiguous_matches(self):
        self.tools.write_file("app.py", "VALUE = 1\nOTHER = 1\n")

        result = self.tools.edit_file(
            "app.py",
            old_text="VALUE = 1",
            new_text="VALUE = 2",
        )

        self.assertEqual(result["replacements"], 1)
        self.assertEqual(
            self.tools.read_file("app.py")["content"],
            "VALUE = 2\nOTHER = 1\n",
        )
        with self.assertRaisesRegex(ToolPolicyError, "expected 1 exact match"):
            self.tools.edit_file("app.py", old_text=" = ", new_text=" == ")

    def test_list_files_is_stable_and_hides_engine_state(self):
        self.tools.write_file("z.txt", "z")
        self.tools.write_file("a/a.txt", "a")
        os.makedirs(os.path.join(self.workspace, ".sudarshan"), exist_ok=True)
        with open(os.path.join(self.workspace, ".sudarshan", "secret.json"), "w") as handle:
            handle.write("{}")

        result = self.tools.list_files()

        self.assertEqual(result["files"], ["a/a.txt", "z.txt"])

    def test_list_files_prunes_ignored_directories_without_walking_them(self):
        self.tools.write_file("src/main.rs", "fn main() {}\n")
        for name in ("target", "dist", "build", ".mypy_cache", ".pytest_cache", ".tox", ".next", "coverage"):
            self.assertIn(name, LISTING_IGNORED_DIRECTORIES)
            os.makedirs(os.path.join(self.workspace, name, "deep"), exist_ok=True)
            with open(os.path.join(self.workspace, name, "deep", "x.txt"), "w") as handle:
                handle.write("x")
        walked = []
        real_walk = os.walk

        def recording_walk(top, *args, **kwargs):
            for entry in real_walk(top, *args, **kwargs):
                walked.append(os.path.relpath(entry[0], self.workspace))
                yield entry

        with mock.patch("engine_tools.os.walk", recording_walk):
            result = self.tools.list_files()

        self.assertEqual(result["files"], ["src/main.rs"])
        self.assertEqual(sorted(walked), [".", "src"])

    def test_command_requires_argument_array_and_allowlisted_executable(self):
        with self.assertRaisesRegex(ToolPolicyError, "argument array"):
            self.tools.run_command("python -V")
        with self.assertRaisesRegex(ToolPolicyError, "not allowed"):
            self.tools.run_command(["powershell", "-Command", "Write-Host no"])
        with self.assertRaisesRegex(ToolPolicyError, "destructive"):
            self.tools.run_command(["git", "reset", "--hard"])

    def test_versioned_python_interpreters_are_allowed(self):
        for name in ("python3.11", "/usr/bin/python3.9", "python3", "py", "PYTHON.EXE"):
            with self.subTest(name=name):
                self.assertEqual(self.tools._validate_command([name, "-V"])[0], name)

    def test_operator_policy_skips_the_model_allowlist(self):
        self.assertEqual(self.tools._validate_command(["bash", "ci.sh"], policy="operator"), ["bash", "ci.sh"])
        with self.assertRaises(ToolPolicyError):
            self.tools._validate_command(["bash", "ci.sh"])

    def test_command_captures_and_caps_output_keeping_head_and_tail(self):
        # Changed in 17.0: output keeps head and tail (was head only, "1234").
        result = self.tools.run_command(
            [sys.executable, "-c", "import sys; print('123456'); print('err', file=sys.stderr)"],
            max_output_chars=4,
        )
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stdout"], "126\n")
        self.assertTrue(result["stdout_truncated"])
        self.assertEqual(result["stderr"], "err\n")

    def test_command_drains_high_volume_output_without_exceeding_the_cap(self):
        result = self.tools.run_command(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('x' * 1000000); "
                "sys.stderr.write('y' * 1000000)",
            ],
            max_output_chars=128,
        )
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(len(result["stdout"]), 128)
        self.assertEqual(len(result["stderr"]), 128)
        self.assertTrue(result["stdout_truncated"])
        self.assertTrue(result["stderr_truncated"])

    def test_command_timeout_returns_observation(self):
        result = self.tools.run_command(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            timeout_seconds=0.1,
        )
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["returncode"])

    def test_sensitive_environment_values_are_not_forwarded(self):
        old = os.environ.get("SUDARSHAN_TEST_API_KEY")
        os.environ["SUDARSHAN_TEST_API_KEY"] = "never-forward-this"
        try:
            result = self.tools.run_command(
                [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ.get('SUDARSHAN_TEST_API_KEY', 'missing'))",
                ]
            )
        finally:
            if old is None:
                os.environ.pop("SUDARSHAN_TEST_API_KEY", None)
            else:
                os.environ["SUDARSHAN_TEST_API_KEY"] = old
        self.assertEqual(result["stdout"].strip(), "missing")


class TestPathSafety(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.temp_dir.name, "ws")
        self.outside = os.path.join(self.temp_dir.name, "outside")
        os.makedirs(os.path.join(self.workspace, ".sudarshan"))
        os.makedirs(os.path.join(self.workspace, ".git"))
        os.makedirs(self.outside)
        with open(os.path.join(self.workspace, ".sudarshan", "events.jsonl"), "w") as handle:
            handle.write("{}\n")
        self.tools = WorkspaceTools(self.workspace)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_traversal_into_engine_state_is_blocked_for_write_delete_read_and_cwd(self):
        for path in ("a/../.sudarshan/events.jsonl", "./.sudarshan/x", ".SUDARSHAN/x"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ToolPolicyError, "reserved"):
                    self.tools.write_file(path, "forged")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.delete_file("a/../.sudarshan/events.jsonl")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.edit_file("a/../.sudarshan/events.jsonl", old_text="{}", new_text="[]")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.read_file("a/../.sudarshan/events.jsonl")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.run_command([sys.executable, "-c", "pass"], cwd="a/../.sudarshan")
        with open(os.path.join(self.workspace, ".sudarshan", "events.jsonl")) as handle:
            self.assertEqual(handle.read(), "{}\n")

    def test_git_directory_is_not_writable_or_deletable_but_is_readable(self):
        with open(os.path.join(self.workspace, ".git", "config"), "w") as handle:
            handle.write("[core]\n")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.write_file(".git/hooks/pre-commit", "#!/bin/sh\n")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.write_file("src/../.git/config", "[x]\n")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.delete_file(".git/config")
        self.assertEqual(self.tools.read_file(".git/config")["content"], "[core]\n")

    def test_git_file_of_a_worktree_is_reserved(self):
        shutil.rmtree(os.path.join(self.workspace, ".git"))
        with open(os.path.join(self.workspace, ".git"), "w") as handle:
            handle.write("gitdir: /elsewhere\n")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.write_file(".git", "gitdir: /attacker\n")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.delete_file(".git")

    @unittest.skipIf(os.name == "nt", "symlink creation needs privileges on Windows")
    def test_symlinks_to_outside_or_into_engine_state_are_blocked(self):
        os.symlink(self.outside, os.path.join(self.workspace, "out"))
        os.symlink(os.path.join(self.workspace, ".sudarshan"), os.path.join(self.workspace, "state"))
        with self.assertRaisesRegex(ToolPolicyError, "outside"):
            self.tools.write_file("out/x.txt", "escape")
        with self.assertRaisesRegex(ToolPolicyError, "outside"):
            self.tools.read_file("out/x.txt")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            self.tools.write_file("state/engine_state.json", "{}")
        self.assertEqual(os.listdir(self.outside), [])

    @unittest.skipIf(os.name == "nt", "symlink creation needs privileges on Windows")
    def test_deleting_a_symlink_removes_the_link_not_its_target(self):
        self.tools.write_file("real.txt", "keep")
        os.symlink("real.txt", os.path.join(self.workspace, "alias.txt"))
        self.tools.delete_file("alias.txt")
        self.assertFalse(os.path.lexists(os.path.join(self.workspace, "alias.txt")))
        self.assertEqual(self.tools.read_file("real.txt")["content"], "keep")

    def test_custom_state_dir_inside_workspace_is_reserved(self):
        tools = WorkspaceTools(self.workspace, state_dir=os.path.join(self.workspace, "agents", "a7"))
        tools.write_file("agents/notes.md", "fine")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            tools.write_file("agents/a7/engine_state.json", "{}")
        with self.assertRaisesRegex(ToolPolicyError, "reserved"):
            tools.write_file("agents/x/../a7/events.jsonl", "{}")
        self.assertNotIn("agents/a7", " ".join(tools.list_files()["files"]))

    def test_absolute_and_drive_paths_are_rejected(self):
        for path in (os.path.abspath(self.outside), "/etc/passwd", "C:\\Windows\\x", "C:x", "\\\\server\\share"):
            with self.subTest(path=path):
                with self.assertRaises(ToolPolicyError):
                    self.tools.write_file(path, "x")


class TestWritableGlobs(unittest.TestCase):
    def test_only_matching_paths_can_be_written_edited_or_deleted(self):
        with tempfile.TemporaryDirectory() as workspace:
            open(os.path.join(workspace, "README.md"), "w").close()
            tools = WorkspaceTools(workspace, writable_globs=("src/*", "docs/*.md"))
            tools.write_file("src/pkg/app.py", "x = 1\n")
            tools.write_file("docs/guide.md", "guide\n")
            tools.edit_file("src/pkg/app.py", old_text="1", new_text="2")
            tools.delete_file("docs/guide.md")
            for operation in (
                lambda: tools.write_file("README.md", "rewritten"),
                lambda: tools.write_file("docs/guide.txt", "x"),
                lambda: tools.edit_file("README.md", old_text="a", new_text="b"),
                lambda: tools.delete_file("README.md"),
            ):
                with self.assertRaisesRegex(ToolPolicyError, "not writable in this session"):
                    operation()
            self.assertEqual(tools.read_file("README.md")["content"], "")
            tools.write_file("REPORT.md", "engine file", enforce_policy=False)

    def test_empty_glob_list_is_invalid(self):
        with tempfile.TemporaryDirectory() as workspace:
            with self.assertRaises(ValueError):
                WorkspaceTools(workspace, writable_globs=())


class TestWritesPreserveFileShape(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.tools = WorkspaceTools(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_edit_keeps_executable_mode_and_new_files_follow_umask(self):
        script = os.path.join(self.temp_dir.name, "gradlew")
        with open(script, "w") as handle:
            handle.write("#!/bin/sh\necho one\n")
        os.chmod(script, 0o755)
        self.tools.edit_file("gradlew", old_text="one", new_text="two")
        self.assertEqual(stat.S_IMODE(os.stat(script).st_mode), 0o755)
        self.tools.write_file("gradlew", "#!/bin/sh\necho three\n")
        self.assertEqual(stat.S_IMODE(os.stat(script).st_mode), 0o755)
        self.tools.write_file("new.txt", "x")
        umask = os.umask(0)
        os.umask(umask)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.temp_dir.name, "new.txt")).st_mode), 0o666 & ~umask)

    def test_crlf_files_stay_crlf_after_edit_and_write(self):
        path = os.path.join(self.temp_dir.name, "win.txt")
        with open(path, "wb") as handle:
            handle.write(b"one\r\ntwo\r\nthree\r\n")
        result = self.tools.edit_file("win.txt", old_text="two\nthree", new_text="2\n3")
        self.assertEqual(result["replacements"], 1)
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"one\r\n2\r\n3\r\n")
        self.tools.write_file("win.txt", "a\nb\n")
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"a\r\nb\r\n")

    def test_lf_and_mixed_files_are_edited_byte_for_byte(self):
        path = os.path.join(self.temp_dir.name, "mixed.txt")
        with open(path, "wb") as handle:
            handle.write(b"a\r\nb\nc\n")
        self.tools.edit_file("mixed.txt", old_text="b\n", new_text="B\n")
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"a\r\nB\nc\n")


class TestGitGuard(unittest.TestCase):
    BLOCKED = [
        ["git", "reset", "--hard"],
        ["git", "-C", ".", "reset", "--hard"],
        ["git", "-c", "x=y", "clean", "-fdx"],
        ["git", "--no-pager", "clean", "-fd"],
        ["git", "--git-dir=.git", "reset", "--hard"],
        ["git", "-p", "restore", "."],
        ["git", "checkout", "."],
        ["git", "checkout", "-f", "main"],
        ["git", "checkout", "--force", "main"],
        ["git", "checkout", "-qf", "main"],
        ["git", "checkout", "main", "--", "file.txt"],
        ["git", "switch", "--discard-changes", "main"],
        ["git", "switch", "-f", "main"],
        ["git", "switch", "--force", "main"],
        ["git", "push", "--force"],
        ["git", "push", "-f", "origin", "main"],
        ["git", "push", "--force-with-lease", "origin", "main"],
        ["git", "push", "--forc", "origin", "main"],
        ["git", "push", "origin", ":main"],
        ["git", "push", "origin", "+main"],
        ["git", "push", "origin", "--delete", "main"],
        ["git", "push", "--mirror"],
        ["git", "branch", "-D", "feature"],
        ["git", "branch", "-d", "feature"],
        ["git", "branch", "--delete", "feature"],
        ["git", "branch", "-f", "main", "HEAD~1"],
        ["git", "branch", "--force", "main", "HEAD~1"],
        ["git", "stash", "drop"],
        ["git", "stash", "clear"],
        ["git", "update-ref", "-d", "HEAD"],
        ["git", "reflog", "expire", "--expire=now", "--all"],
        ["git", "reflog", "delete", "HEAD@{0}"],
        ["git", "gc", "--prune=now"],
        ["git", "gc", "--prune"],
        ["git", "filter-branch", "--force"],
        ["git", "filter-repo", "--path", "x"],
        ["git", "rm", "-r", "src"],
        ["git", "rm", "-rf", "src"],
        ["git", "worktree", "remove", "../other"],
        ["git", "-c", "alias.nuke=!rm -rf .", "nuke"],
        ["git", "--exec-path=.", "status"],
        ["git", "--unknown-global", "status"],
    ]
    ALLOWED = [
        ["git", "status"],
        ["git", "--no-pager", "diff"],
        ["git", "log", "--oneline", "-5"],
        ["git", "add", "-A"],
        ["git", "commit", "-m", "work"],
        ["git", "init"],
        ["git", "rm", "--dry-run", "x.txt"],
        ["git", "-C", "sub", "status"],
        ["git", "-c", "user.name=Sudarshan", "commit", "-m", "x"],
        ["git", "checkout", "-b", "feature-f"],
        ["git", "switch", "-c", "feature"],
        ["git", "push", "--dry-run", "origin", "main"],
        ["git", "push", "-u", "origin", "main:main"],
        ["git", "branch", "-vv"],
        ["git", "stash"],
        ["git", "gc", "--no-prune"],
        ["git", "--version"],
    ]

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.temp_dir.name, "ws")
        os.makedirs(os.path.join(self.workspace, "sub"))
        self.tools = WorkspaceTools(self.workspace)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_destructive_forms_are_blocked_including_behind_global_options(self):
        for argv in self.BLOCKED:
            with self.subTest(argv=argv):
                with self.assertRaises(ToolPolicyError):
                    self.tools._validate_command(argv)

    def test_safe_forms_are_allowed(self):
        for argv in self.ALLOWED:
            with self.subTest(argv=argv):
                self.assertEqual(self.tools._validate_command(argv), argv)

    def test_repository_options_must_resolve_inside_the_workspace(self):
        outside = os.path.join(self.temp_dir.name, "victim")
        for argv in (
            ["git", "-C", outside, "status"],
            ["git", "-C", "..", "status"],
            ["git", "-C", "sub", "-C", "../..", "log"],
            ["git", f"--git-dir={outside}/.git", "log"],
            ["git", "--work-tree", outside, "status"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaisesRegex(ToolPolicyError, "inside the workspace"):
                    self.tools._validate_command(argv)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_allowed_git_workflow_runs_for_real(self):
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid"}
        for argv in (
            ["git", "init", "-q"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "status", "--short"],
        ):
            result = self.tools.run_command(argv)
            self.assertEqual(result["returncode"], 0, result["stderr"])
        self.tools.write_file("x.txt", "x\n")
        for argv in (
            ["git", "add", "x.txt"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "first"],
            ["git", "diff", "HEAD"],
            ["git", "log", "--oneline"],
            ["git", "rm", "--dry-run", "x.txt"],
        ):
            with self.subTest(argv=argv):
                result = self.tools.run_command(argv, extra_env=env)
                self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertTrue(os.path.isfile(os.path.join(self.workspace, "x.txt")))
        log = subprocess.run(["git", "-C", self.workspace, "log", "--oneline"], capture_output=True, text=True)
        self.assertIn("first", log.stdout)


class TestCommandEnvironment(unittest.TestCase):
    SECRETS = {
        "AZURE_FOUNDRY_KEY": "foundry-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "AWS_BEARER_TOKEN_BEDROCK": "bedrock-secret",
        "DATABASE_URL": "postgres://user:pw@db/x",
        "GITHUB_PAT": "pat-secret",
    }

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        patched = dict(self.SECRETS)
        patched["SUDARSHAN_PASS_ME"] = "passed"
        self.env_patch = mock.patch.dict(os.environ, patched)
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def child_env(self, tools):
        result = tools.run_command(
            [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"]
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        import json

        return json.loads(result["stdout"])

    def test_only_allowlisted_variables_reach_commands(self):
        env = self.child_env(WorkspaceTools(self.temp_dir.name))
        for name in self.SECRETS:
            self.assertNotIn(name, env)
        self.assertNotIn("SUDARSHAN_PASS_ME", env)
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))
        self.assertEqual(env.get("PYTHONDONTWRITEBYTECODE"), "1")

    def test_pass_env_adds_names_but_never_hidden_secrets(self):
        tools = WorkspaceTools(
            self.temp_dir.name,
            pass_env=("SUDARSHAN_PASS_ME", "AWS_BEARER_TOKEN_BEDROCK", "GITHUB_PAT"),
            hidden_env=("AWS_BEARER_TOKEN_BEDROCK", "SUDARSHAN_API_KEY"),
        )
        env = self.child_env(tools)
        self.assertEqual(env.get("SUDARSHAN_PASS_ME"), "passed")
        self.assertEqual(env.get("GITHUB_PAT"), "pat-secret")
        self.assertNotIn("AWS_BEARER_TOKEN_BEDROCK", env)
        self.assertNotIn("AZURE_FOUNDRY_KEY", env)
        extra = tools.command_environment({"AWS_BEARER_TOKEN_BEDROCK": "x", "OK": "1"})
        self.assertNotIn("AWS_BEARER_TOKEN_BEDROCK", extra)
        self.assertEqual(extra["OK"], "1")


if __name__ == "__main__":
    unittest.main()
