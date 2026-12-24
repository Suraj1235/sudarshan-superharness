#!/usr/bin/env python3
"""Workspace-confined tools for the standalone Sudarshan engine.

Policy summary:

* Paths are relative to the workspace and are checked after resolution
  (``..`` and symlinks included). Engine state (``.sudarshan`` and a custom
  ``state_dir`` inside the workspace) can't be read, written or deleted;
  ``.git`` is readable but not writable or deletable by file tools.
* ``writable_globs`` (fnmatch on POSIX relative paths, ``*`` also matches
  ``/``) restricts write, edit and delete. Reads are unrestricted inside the
  workspace.
* Model commands are argv arrays checked against an executable allowlist and a
  git guard that parses global options before the subcommand. Operator
  commands skip both checks because the operator trusts them.
* Commands get an allowlisted environment plus ``pass_env``; names in
  ``hidden_env`` are never passed. ``PYTHONDONTWRITEBYTECODE=1`` is always set.
* With ``command_user`` (POSIX, root only) commands run as that user, with
  ``HOME`` set to ``home_dir``, and files written by the tools are chowned to
  that user. Commands can still read anything that user can read.
* Writes are atomic and keep the existing file mode and CRLF newline style.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import stat
import tempfile
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from process_runner import run_bounded_process


class ToolPolicyError(ValueError):
    pass


DEFAULT_ALLOWED_COMMANDS = {
    "bun",
    "cargo",
    "cmake",
    "deno",
    "docker",
    "docker-compose",
    "dotnet",
    "git",
    "go",
    "gradle",
    "gradlew",
    "java",
    "javac",
    "make",
    "mvn",
    "node",
    "npm",
    "npx",
    "pip",
    "pip3",
    "pnpm",
    "py",
    "pytest",
    "python",
    "python3",
    "rustc",
    "uv",
    "yarn",
}

# Directories never walked by list_files (pruned by name at any depth).
LISTING_IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".sudarshan",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "target",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".tox",
        ".next",
        "coverage",
    }
)
_HIDDEN_DIRECTORIES = LISTING_IGNORED_DIRECTORIES  # backwards-compatible name
MAX_LISTING_WALK = 50_000

ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "TERM",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "USER",
        "USERNAME",
        "LOGNAME",
        "SHELL",
    }
)
WINDOWS_ENV_ALLOWLIST = frozenset(
    {
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "WINDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "PROGRAMDATA",
    }
)

_VERSIONED_PYTHON = re.compile(r"^python\d+(?:\.\d+)*$")


def _normalized_executable(value: str) -> str:
    name = os.path.basename(value.replace("\\", "/")).lower()
    for suffix in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    if _VERSIONED_PYTHON.match(name) and name != "python3":
        return "python"
    return name


# ---------------------------------------------------------------------------
# git guard

_GIT_SUBCOMMANDS = frozenset(
    {
        "add", "am", "annotate", "apply", "archive", "bisect", "blame", "branch",
        "bundle", "cat-file", "check-attr", "check-ignore", "check-mailmap",
        "check-ref-format", "checkout", "cherry", "cherry-pick", "clean", "clone",
        "column", "commit", "commit-graph", "commit-tree", "config", "count-objects",
        "describe", "diff", "diff-files", "diff-index", "diff-tree", "difftool",
        "fetch", "filter-branch", "filter-repo", "for-each-ref", "format-patch",
        "fsck", "gc", "grep", "hash-object", "help", "init", "interpret-trailers",
        "lfs", "log", "ls-files", "ls-remote", "ls-tree", "maintenance", "merge",
        "merge-base", "merge-file", "mktag", "mktree", "mv", "name-rev", "notes",
        "prune", "pull", "push", "range-diff", "read-tree", "rebase", "reflog",
        "remote", "repack", "replace", "rerere", "reset", "restore", "rev-list",
        "rev-parse", "revert", "rm", "shortlog", "show", "show-branch", "show-ref",
        "sparse-checkout", "stash", "status", "submodule", "switch", "symbolic-ref",
        "tag", "update-index", "update-ref", "var", "verify-commit", "verify-tag",
        "version", "whatchanged", "worktree", "write-tree",
    }
)
_GIT_BLOCKED_SUBCOMMANDS = frozenset(
    {"clean", "reset", "restore", "filter-branch", "filter-repo", "prune"}
)
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--attr-source", "--list-cmds"}
_GIT_FLAG_OPTIONS = {
    "--no-pager", "-P", "-p", "--paginate", "--bare", "--literal-pathspecs",
    "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
    "--no-optional-locks", "--no-replace-objects", "--no-lazy-fetch", "--no-advice",
    "--html-path", "--man-path", "--info-path", "--version", "-v", "--help", "-h",
    "--exec-path",
}
_WHOLE_TREE_PATHSPECS = {".", "./", ":/", ":/.", "*", ":(top)", ":(top)."}


def _long_option_matches(arg: str, names: Iterable[str]) -> bool:
    """True when ``--arg`` equals or abbreviates one of ``names`` (git accepts unique prefixes)."""
    if not arg.startswith("--") or arg == "--":
        return False
    name = arg[2:].split("=", 1)[0]
    if not name:
        return False
    return any(candidate.startswith(name) for candidate in names)


def _short_cluster_has(arg: str, letters: str) -> bool:
    if not arg.startswith("-") or arg.startswith("--") or len(arg) < 2:
        return False
    return any(letter in arg[1:] for letter in letters)


def _destructive_git_reason(subcommand: str, args: List[str]) -> Optional[str]:
    if subcommand in _GIT_BLOCKED_SUBCOMMANDS:
        return f"git {subcommand} is blocked by policy"
    options = [arg for arg in args if arg.startswith("-")]
    if subcommand == "checkout":
        if "--" in args or any(arg in _WHOLE_TREE_PATHSPECS for arg in args):
            return "git checkout of paths discards work and is blocked by policy"
        if any(arg == "-f" or _short_cluster_has(arg, "f") for arg in options) or any(
            _long_option_matches(arg, ("force",)) for arg in options
        ):
            return "git checkout --force is blocked by policy"
    if subcommand == "switch":
        if any(arg == "-f" or _short_cluster_has(arg, "f") for arg in options) or any(
            _long_option_matches(arg, ("force", "discard-changes")) for arg in options
        ):
            return "git switch --discard-changes/--force is blocked by policy"
    if subcommand == "push":
        if any(_short_cluster_has(arg, "fd") for arg in options) or any(
            _long_option_matches(
                arg, ("force", "force-with-lease", "force-if-includes", "delete", "mirror", "prune")
            )
            for arg in options
        ):
            return "git push with force, delete, mirror or prune is blocked by policy"
        if any(not arg.startswith("-") and (arg.startswith("+") or arg.startswith(":")) for arg in args):
            return "git push with forced or deleting refspecs is blocked by policy"
    if subcommand == "branch":
        if any(_short_cluster_has(arg, "dDfMC") for arg in options) or any(
            _long_option_matches(arg, ("delete", "force")) for arg in options
        ):
            return "git branch delete/force is blocked by policy"
    if subcommand == "stash":
        positional = [arg for arg in args if not arg.startswith("-")]
        if positional and positional[0] in {"drop", "clear"}:
            return f"git stash {positional[0]} is blocked by policy"
    if subcommand == "update-ref":
        if any(arg == "-d" or _short_cluster_has(arg, "d") for arg in options) or any(
            _long_option_matches(arg, ("stdin",)) for arg in options
        ):
            return "git update-ref -d/--stdin is blocked by policy"
    if subcommand == "reflog":
        positional = [arg for arg in args if not arg.startswith("-")]
        if positional and positional[0] in {"expire", "delete"}:
            return f"git reflog {positional[0]} is blocked by policy"
    if subcommand == "gc":
        if any(_long_option_matches(arg, ("prune",)) for arg in options):
            return "git gc --prune is blocked by policy"
    if subcommand == "rm":
        if any(_short_cluster_has(arg, "rR") for arg in options):
            return "recursive git rm is blocked by policy"
    if subcommand == "worktree":
        positional = [arg for arg in args if not arg.startswith("-")]
        if positional and positional[0] == "remove":
            return "git worktree remove is blocked by policy"
    return None


# ---------------------------------------------------------------------------


def _current_umask() -> int:
    if os.name != "posix":
        return 0o022
    try:
        with open("/proc/self/status", "r", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    value = os.umask(0o022)
    os.umask(value)
    return value


def _is_within(path: str, base: str) -> bool:
    path_key = os.path.normcase(path).lower()
    base_key = os.path.normcase(base).lower().rstrip("\\/")
    return path_key == base_key or path_key.startswith(base_key + os.sep.lower()) or (
        os.altsep is not None and path_key.startswith(base_key + os.altsep)
    )


def _newline_style(raw: bytes) -> str:
    """Return ``crlf`` when every line ending is CRLF, ``lf`` otherwise."""
    crlf = raw.count(b"\r\n")
    if crlf and crlf == raw.count(b"\n"):
        return "crlf"
    return "lf"


class WorkspaceTools:
    def __init__(
        self,
        workspace_root: str,
        *,
        allowed_commands: Optional[Iterable[str]] = None,
        state_dir: Optional[str] = None,
        writable_globs: Optional[Sequence[str]] = None,
        pass_env: Sequence[str] = (),
        hidden_env: Sequence[str] = (),
        command_user: Optional[str] = None,
        home_dir: Optional[str] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        configured = allowed_commands if allowed_commands is not None else DEFAULT_ALLOWED_COMMANDS
        self.allowed_commands = {_normalized_executable(item) for item in configured}
        root = str(self.workspace_root)
        engine_dirs = [str((self.workspace_root / ".sudarshan").resolve())]
        if state_dir:
            resolved_state = str(Path(state_dir).resolve())
            if _is_within(resolved_state, root) and resolved_state not in engine_dirs:
                engine_dirs.append(resolved_state)
        self.engine_dirs: Tuple[str, ...] = tuple(engine_dirs)
        self.write_reserved: Tuple[str, ...] = self.engine_dirs + (
            str((self.workspace_root / ".git").resolve()),
        )
        if writable_globs is not None:
            globs = tuple(str(item).replace("\\", "/") for item in writable_globs)
            if not globs or any(not item for item in globs):
                raise ValueError("writable_globs must contain non-empty patterns")
            self.writable_globs: Optional[Tuple[str, ...]] = globs
        else:
            self.writable_globs = None
        self.pass_env = tuple(str(name) for name in pass_env if str(name))
        self.hidden_env = frozenset(str(name).upper() for name in hidden_env if str(name))
        self.home_dir = home_dir
        self.command_user = command_user
        self._uid: Optional[int] = None
        self._gid: Optional[int] = None
        if command_user is not None:
            if os.name != "posix":
                raise ValueError("command_user requires a POSIX host")
            if os.geteuid() != 0:
                raise ValueError("command_user requires running Sudarshan as root")
            import pwd

            try:
                record = pwd.getpwnam(command_user)
            except KeyError:
                raise ValueError(f"command_user does not exist: {command_user}") from None
            self._uid, self._gid = record.pw_uid, record.pw_gid
        self._umask = _current_umask()

    # -- paths ---------------------------------------------------------------
    def _check_relative(self, relative_path: object) -> str:
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise ToolPolicyError("path must be a non-empty string")
        if "\x00" in relative_path:
            raise ToolPolicyError("path must not contain NUL characters")
        if Path(relative_path).is_absolute() or PureWindowsPath(relative_path).drive or PureWindowsPath(
            relative_path
        ).root or PurePosixPath(relative_path).is_absolute():
            raise ToolPolicyError("absolute paths are outside the workspace policy")
        return relative_path

    def _confine(self, candidate: Path, *, purpose: str) -> Path:
        candidate_text = str(candidate)
        if not _is_within(candidate_text, str(self.workspace_root)):
            raise ToolPolicyError("path is outside the workspace")
        reserved = self.engine_dirs if purpose == "read" else self.write_reserved
        for base in reserved:
            if _is_within(candidate_text, base):
                name = os.path.basename(base)
                if base in self.engine_dirs:
                    raise ToolPolicyError(f"{name} is reserved for engine state")
                raise ToolPolicyError(f"{name} is reserved and not writable by file tools")
        if purpose == "write" and self.writable_globs is not None:
            relative = self._relative(candidate)
            if not any(fnmatch.fnmatchcase(relative, pattern) for pattern in self.writable_globs):
                raise ToolPolicyError(
                    f"path is not writable in this session: {relative}; writable paths match "
                    + ", ".join(self.writable_globs)
                )
        return candidate

    def _resolve(self, relative_path: str, *, purpose: str = "read") -> Path:
        text = self._check_relative(relative_path)
        candidate = (self.workspace_root / text).resolve()
        return self._confine(candidate, purpose=purpose)

    def _relative(self, path: Path) -> str:
        if path == self.workspace_root:
            return "."
        return path.relative_to(self.workspace_root).as_posix()

    # -- ownership -------------------------------------------------------------
    def _chown(self, path: Path) -> None:
        if self._uid is None:
            return
        try:
            os.lchown(str(path), self._uid, self._gid)  # type: ignore[attr-defined]
        except OSError:
            pass

    def chown_workspace(self) -> int:
        """Give the workspace tree to ``command_user``, skipping engine state."""
        if self._uid is None:
            return 0
        changed = 0
        root = str(self.workspace_root)
        self._chown(self.workspace_root)
        for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            dirnames[:] = [
                name
                for name in dirnames
                if not any(_is_within(os.path.join(current, name), base) for base in self.engine_dirs)
            ]
            for name in dirnames + filenames:
                self._chown(Path(current) / name)
                changed += 1
        return changed

    # -- file tools ------------------------------------------------------------
    def read_file(self, path: str, *, max_chars: int = 100_000) -> Dict[str, object]:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ToolPolicyError("max_chars must be a positive integer")
        target = self._resolve(path, purpose="read")
        if not target.is_file():
            raise ToolPolicyError(f"file does not exist: {path}")
        size = target.stat().st_size
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            content = handle.read(max_chars + 1)
            complete = len(content) <= max_chars
            if complete:
                total_chars = len(content)
            elif size <= 4_000_000:
                total_chars = len(content) + len(handle.read())
            else:
                total_chars = None
        result: Dict[str, object] = {
            "path": self._relative(target),
            "content": content[:max_chars],
            "truncated": not complete,
            "total_chars": total_chars,
        }
        if total_chars is None:
            result["total_bytes"] = size
        return result

    def _make_parents(self, directory: Path) -> List[Path]:
        missing: List[Path] = []
        probe = directory
        while not probe.exists() and probe != probe.parent:
            missing.append(probe)
            probe = probe.parent
        directory.mkdir(parents=True, exist_ok=True)
        created = list(reversed(missing))
        for item in created:
            self._chown(item)
        return created

    def _atomic_write(self, target: Path, raw: bytes) -> None:
        existing_mode: Optional[int] = None
        try:
            info = target.stat()
            if stat.S_ISREG(info.st_mode):
                existing_mode = stat.S_IMODE(info.st_mode)
        except FileNotFoundError:
            pass
        mode = existing_mode if existing_mode is not None else (0o666 & ~self._umask)
        temp_name = None
        try:
            fd, temp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            if self._uid is not None:
                os.chown(temp_name, self._uid, self._gid)  # type: ignore[attr-defined]
            os.chmod(temp_name, mode)
            for attempt in range(50):
                try:
                    os.replace(temp_name, str(target))
                    break
                except PermissionError:
                    if attempt == 49:
                        raise
                    time.sleep(0.02)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)

    def write_file(self, path: str, content: str, *, enforce_policy: bool = True) -> Dict[str, object]:
        """Atomically write UTF-8 text, keeping the mode and CRLF style of an existing file.

        ``enforce_policy=False`` is for the engine's own files (the completion
        report): it skips ``writable_globs`` but keeps confinement and the
        reserved-path rules.
        """
        if not isinstance(content, str):
            raise ToolPolicyError("content must be text")
        if enforce_policy:
            target = self._resolve(path, purpose="write")
        else:
            target = self._confine(
                (self.workspace_root / self._check_relative(path)).resolve(), purpose="write-internal"
            )
        if target.is_dir():
            raise ToolPolicyError(f"path is a directory: {path}")
        text = content
        if target.is_file() and "\r" not in text:
            try:
                with target.open("rb") as handle:
                    if _newline_style(handle.read(1_000_000)) == "crlf":
                        text = text.replace("\n", "\r\n")
            except OSError:
                pass
        raw = text.encode("utf-8", errors="surrogatepass")
        self._make_parents(target.parent)
        self._atomic_write(target, raw)
        return {
            "path": self._relative(target),
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    def edit_file(
        self,
        path: str,
        *,
        old_text: str,
        new_text: str,
        expected_replacements: int = 1,
    ) -> Dict[str, object]:
        """Atomically apply an exact, cardinality-checked text replacement.

        A file whose line endings are all CRLF is matched with LF text and
        written back with CRLF; other files are matched byte-for-byte.
        """
        if not isinstance(old_text, str) or not old_text:
            raise ToolPolicyError("old_text must be non-empty text")
        if not isinstance(new_text, str):
            raise ToolPolicyError("new_text must be text")
        if (
            isinstance(expected_replacements, bool)
            or not isinstance(expected_replacements, int)
            or expected_replacements < 1
        ):
            raise ToolPolicyError("expected_replacements must be a positive integer")
        target = self._resolve(path, purpose="write")
        if not target.is_file():
            raise ToolPolicyError(f"file does not exist: {path}")
        raw = target.read_bytes()
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolPolicyError(f"file is not UTF-8 text: {path}") from None
        crlf = _newline_style(raw) == "crlf"
        if crlf:
            content = content.replace("\r\n", "\n")
            old_text = old_text.replace("\r\n", "\n")
            new_text = new_text.replace("\r\n", "\n")
        matches = content.count(old_text)
        if matches != expected_replacements:
            raise ToolPolicyError(
                f"expected {expected_replacements} exact match(es), found {matches}: {path}"
            )
        updated = content.replace(old_text, new_text, expected_replacements)
        if crlf:
            updated = updated.replace("\n", "\r\n")
        encoded = updated.encode("utf-8", errors="surrogatepass")
        self._atomic_write(target, encoded)
        return {
            "path": self._relative(target),
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "replacements": matches,
        }

    def delete_file(self, path: str) -> Dict[str, object]:
        """Delete one file, or the symlink itself when the path is a symlink."""
        text = self._check_relative(path)
        lexical = PurePosixPath(text.replace("\\", "/") if os.name == "nt" else text)
        if lexical.name in {"", ".", ".."}:
            raise ToolPolicyError(f"not a file: {path}")
        parent = (self.workspace_root / str(lexical.parent)).resolve()
        entry = parent / lexical.name
        self._confine(entry, purpose="write")
        if entry.is_symlink():
            entry.unlink()
        elif entry.is_file():
            entry.unlink()
        else:
            raise ToolPolicyError(f"file does not exist: {path}")
        return {"path": self._relative(entry), "deleted": True}

    def list_files(self, path: str = ".", *, max_entries: int = 1000) -> Dict[str, object]:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ToolPolicyError("max_entries must be positive")
        target = self._resolve(path, purpose="read")
        if not target.is_dir():
            raise ToolPolicyError(f"directory does not exist: {path}")
        files: List[str] = []
        walked = 0
        walk_truncated = False
        for current, dirnames, filenames in os.walk(str(target), topdown=True, followlinks=False):
            dirnames[:] = sorted(
                name
                for name in dirnames
                if name not in LISTING_IGNORED_DIRECTORIES
                and not any(_is_within(os.path.join(current, name), base) for base in self.engine_dirs)
            )
            for name in filenames:
                walked += 1
                files.append(self._relative(Path(current) / name))
            if walked >= MAX_LISTING_WALK:
                walk_truncated = True
                break
        files.sort()
        result: Dict[str, object] = {
            "path": self._relative(target),
            "files": files[:max_entries],
            "truncated": len(files) > max_entries or walk_truncated,
            "total_files": len(files),
        }
        if walk_truncated:
            result["walk_truncated"] = True
        return result

    # -- commands ----------------------------------------------------------------
    def _check_git(self, args: List[str], cwd: Path) -> None:
        index = 0
        effective = cwd
        git_dirs: List[str] = []
        while index < len(args):
            arg = args[index]
            if arg == "--" or not arg.startswith("-"):
                break
            name, has_value, value = arg.partition("=")
            if arg in _GIT_FLAG_OPTIONS:
                index += 1
                continue
            if name == "--exec-path" and has_value:
                raise ToolPolicyError("git --exec-path=<path> is blocked by policy")
            if name in _GIT_VALUE_OPTIONS and name.startswith("--") and has_value:
                option, option_value = name, value
                index += 1
            elif arg in _GIT_VALUE_OPTIONS:
                if index + 1 >= len(args):
                    raise ToolPolicyError(f"git option {arg} requires a value")
                option, option_value = arg, args[index + 1]
                index += 2
            else:
                raise ToolPolicyError(f"unsupported git global option: {arg}")
            if option == "-C":
                if option_value:
                    effective = Path(os.path.join(str(effective), option_value)).resolve()
                    if not _is_within(str(effective), str(self.workspace_root)):
                        raise ToolPolicyError("git -C must stay inside the workspace")
            elif option in {"--git-dir", "--work-tree"}:
                git_dirs.append(option_value)
        for value in git_dirs:
            resolved = Path(os.path.join(str(effective), value)).resolve()
            if not _is_within(str(resolved), str(self.workspace_root)):
                raise ToolPolicyError("git --git-dir and --work-tree must stay inside the workspace")
        if index >= len(args):
            return
        subcommand = args[index]
        if subcommand not in _GIT_SUBCOMMANDS:
            raise ToolPolicyError(
                f"git subcommand is not allowed: {subcommand} (aliases and external commands are blocked)"
            )
        reason = _destructive_git_reason(subcommand, args[index + 1 :])
        if reason:
            raise ToolPolicyError(f"destructive git command is blocked by policy: {reason}")

    def _validate_command(
        self,
        argv: Sequence[str],
        *,
        policy: str = "model",
        cwd: Optional[Path] = None,
    ) -> List[str]:
        if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
            raise ToolPolicyError("command must be an argument array, not a shell string")
        if not argv or any(not isinstance(item, str) or "\x00" in item for item in argv):
            raise ToolPolicyError("command argument array is invalid")
        if not argv[0]:
            raise ToolPolicyError("command executable must not be empty")
        if policy == "operator":
            return list(argv)
        command = _normalized_executable(argv[0])
        if command not in self.allowed_commands:
            raise ToolPolicyError(f"command is not allowed: {command}")
        if command == "git":
            self._check_git(list(argv[1:]), cwd if cwd is not None else self.workspace_root)
        return list(argv)

    def command_environment(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Return the allowlisted environment for a command (never ``hidden_env`` names)."""
        windows = os.name == "nt"
        allowed = set(ENV_ALLOWLIST) | (set(WINDOWS_ENV_ALLOWLIST) if windows else set())
        passed = {name.upper() if windows else name for name in self.pass_env}
        env: Dict[str, str] = {}
        for key, value in os.environ.items():
            upper = key.upper()
            if upper in self.hidden_env:
                continue
            lookup = upper if windows else key
            if lookup in allowed or lookup in passed or lookup.startswith("LC_"):
                env[key] = value
        if self.home_dir:
            env["HOME"] = self.home_dir
        if self.command_user:
            env["USER"] = self.command_user
            env["LOGNAME"] = self.command_user
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key, value in (extra or {}).items():
            if key.upper() not in self.hidden_env:
                env[key] = value
        return env

    def run_command(
        self,
        argv: Sequence[str],
        *,
        timeout_seconds: float = 120.0,
        max_output_chars: int = 20_000,
        cwd: str = ".",
        policy: str = "model",
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, object]:
        if timeout_seconds <= 0 or max_output_chars < 1:
            raise ToolPolicyError("timeout and output cap must be positive")
        working_directory = self._resolve(cwd, purpose="cwd")
        if not working_directory.is_dir():
            raise ToolPolicyError(f"working directory does not exist: {cwd}")
        command = self._validate_command(argv, policy=policy, cwd=working_directory)

        started = time.monotonic()
        result = run_bounded_process(
            command,
            cwd=str(working_directory),
            env=self.command_environment(extra_env),
            timeout_seconds=float(timeout_seconds),
            max_stdout_chars=max_output_chars,
            max_stderr_chars=max_output_chars,
            user=self.command_user,
        )

        duration = round(time.monotonic() - started, 3)
        return {
            "argv": command,
            "cwd": self._relative(working_directory),
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "duration_seconds": duration,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "stdout_truncated": result.stdout_truncated,
            "stderr_truncated": result.stderr_truncated,
        }


__all__ = [
    "DEFAULT_ALLOWED_COMMANDS",
    "ENV_ALLOWLIST",
    "LISTING_IGNORED_DIRECTORIES",
    "ToolPolicyError",
    "WINDOWS_ENV_ALLOWLIST",
    "WorkspaceTools",
]
