#!/usr/bin/env python3
"""Deterministic file editor with cross-process ownership locks.

Library use::

    from safe_edit import file_lease, greenlight
    with file_lease("src/app.py", "grunt_N3"):
        ...                                   # exclusive, auto-refreshed lease
    greenlight(["src/app.py"], message="Red Team green light: N3", cwd=workspace)

Command line (one operation per call)::

    safe_edit.py --file F --worker_id W --start S --end E --text T   # replace lines S..E
    safe_edit.py --file F --worker_id W --insert --at LINE --text T  # insert before LINE
    safe_edit.py --file F --worker_id W --append --text T            # append at the end
    safe_edit.py --file F --worker_id W --create --text T            # create a new file
    safe_edit.py --file F --worker_id W --restore                    # restore the .bak copy
    safe_edit.py --file F --greenlight [--message M]                 # commit only F

Files are read as bytes and must be valid UTF-8; untouched lines keep their
exact bytes and line endings, and new lines use the file's dominant newline.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Dict, Iterator, List, Optional, Sequence


LOCK_TTL_SECONDS = 180
LOCK_REFRESH_INTERVAL = LOCK_TTL_SECONDS // 3
ACQUIRE_TIMEOUT_SECONDS = 30
METADATA_GUARD_TIMEOUT_SECONDS = 5
METADATA_GUARD_STALE_SECONDS = 30


@contextmanager
def _metadata_guard(lock_file, timeout_sec=METADATA_GUARD_TIMEOUT_SECONDS):
    """Serialize lock metadata transitions across threads and processes."""
    guard_dir = f"{lock_file}.guard"
    deadline = time.monotonic() + timeout_sec

    while True:
        try:
            os.mkdir(guard_dir)
            break
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(guard_dir)
            except FileNotFoundError:
                continue

            if age > METADATA_GUARD_STALE_SECONDS:
                stale_dir = f"{guard_dir}.stale-{uuid.uuid4().hex}"
                try:
                    os.replace(guard_dir, stale_dir)
                    os.rmdir(stale_dir)
                    continue
                except (FileNotFoundError, OSError):
                    pass

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for lock metadata guard: {lock_file}"
                )
            time.sleep(0.01)
        except PermissionError:
            # NTFS can briefly report access denied while another thread removes
            # the guard directory. Treat it as contention within the same bound.
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for lock metadata guard: {lock_file}"
                )
            time.sleep(0.01)

    try:
        yield
    finally:
        for attempt in range(10):
            try:
                os.rmdir(guard_dir)
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.01)


def _write_lock(lock_file, lock_data):
    """Atomically replace lock metadata while the caller holds its guard."""
    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=os.path.dirname(lock_file) or ".",
        suffix=".lock.tmp",
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            json.dump(lock_data, handle)
        os.replace(tmp_path, lock_file)
    finally:
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass


class LockRefresher(threading.Thread):
    """Refresh a lock only while this exact acquisition still owns it."""

    def __init__(self, lock_file, worker_id, lock_id, ttl):
        super().__init__(daemon=True)
        self.lock_file = lock_file
        self.worker_id = worker_id
        self.lock_id = lock_id
        self.ttl = ttl
        self._stop_event = threading.Event()

    def run(self):
        refresh_interval = max(0.1, min(LOCK_REFRESH_INTERVAL, self.ttl / 3))
        while not self._stop_event.is_set():
            self._stop_event.wait(refresh_interval)
            if self._stop_event.is_set():
                break
            try:
                with _metadata_guard(self.lock_file):
                    with open(self.lock_file, "r", encoding="utf-8") as handle:
                        lock_data = json.load(handle)
                    owns_lock = (
                        lock_data.get("worker_id") == self.worker_id
                        and lock_data.get("lock_id") == self.lock_id
                    )
                    if not owns_lock:
                        self._stop_event.set()
                        break
                    now = int(time.time())
                    lock_data["expires_at"] = now + self.ttl
                    lock_data["last_refreshed_at"] = now
                    _write_lock(self.lock_file, lock_data)
            except (FileNotFoundError, json.JSONDecodeError, TimeoutError, OSError):
                self._stop_event.set()

    def stop(self):
        self._stop_event.set()


def acquire_lock(
    file_path,
    worker_id,
    timeout_sec=LOCK_TTL_SECONDS,
    acquire_timeout_sec=ACQUIRE_TIMEOUT_SECONDS,
):
    """Acquire a lock and return its unique ownership token.

    A directory guard serializes expiry takeovers. The per-acquisition token
    prevents an older process with the same worker name from refreshing or
    releasing a newer owner's lock.
    """
    parent = os.path.dirname(os.path.abspath(file_path))
    os.makedirs(parent, exist_ok=True)
    lock_file = f"{file_path}.lock"
    deadline = time.monotonic() + acquire_timeout_sec

    while True:
        remaining = None
        current_owner = None
        try:
            guard_timeout = max(
                0.01,
                min(METADATA_GUARD_TIMEOUT_SECONDS, deadline - time.monotonic()),
            )
            with _metadata_guard(lock_file, timeout_sec=guard_timeout):
                lock_data = None
                corrupt = False
                try:
                    with open(lock_file, "r", encoding="utf-8") as handle:
                        lock_data = json.load(handle)
                except FileNotFoundError:
                    pass
                except (json.JSONDecodeError, ValueError):
                    corrupt = True

                now = int(time.time())
                expired = (
                    lock_data is not None
                    and now >= lock_data.get("expires_at", 0)
                )

                if lock_data is None or corrupt or expired:
                    lock_id = uuid.uuid4().hex
                    replacement = {
                        "worker_id": worker_id,
                        "lock_id": lock_id,
                        "acquired_at": now,
                        "expires_at": now + timeout_sec,
                        "last_refreshed_at": now,
                    }
                    if corrupt:
                        replacement["stolen_from"] = "corrupt_lock"
                    elif lock_data is not None:
                        replacement["stolen_from"] = lock_data.get(
                            "worker_id", "unknown"
                        )
                    _write_lock(lock_file, replacement)
                    return lock_id

                current_owner = lock_data.get("worker_id", "unknown")
                remaining = lock_data.get("expires_at", now) - now
        except TimeoutError:
            pass

        if time.monotonic() >= deadline:
            expiry = "" if remaining is None else f" (expires in {remaining}s)"
            owner = "" if current_owner is None else f" '{current_owner}'"
            raise TimeoutError(
                f"File {file_path} is locked by another worker{owner}{expiry}; "
                f"timed out after {acquire_timeout_sec}s"
            )
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


def release_lock(file_path, worker_id, lock_id):
    """Release only when both worker name and acquisition token match."""
    lock_file = f"{file_path}.lock"
    try:
        with _metadata_guard(lock_file):
            with open(lock_file, "r", encoding="utf-8") as handle:
                lock_data = json.load(handle)
            owns_lock = (
                lock_data.get("worker_id") == worker_id
                and lock_data.get("lock_id") == lock_id
            )
            if owns_lock:
                os.remove(lock_file)
    except (FileNotFoundError, json.JSONDecodeError, PermissionError, TimeoutError):
        pass


@contextmanager
def file_lease(
    path: str,
    worker_id: str,
    *,
    ttl_seconds: int = LOCK_TTL_SECONDS,
    acquire_timeout_seconds: float = ACQUIRE_TIMEOUT_SECONDS,
) -> Iterator[str]:
    """Hold the ``<path>.lock`` lease for the duration of the block.

    The lease is refreshed in a background thread and released on exit, even
    when the block raises.  Yields the lock token.  Raises ``TimeoutError``
    when another worker keeps the lease longer than ``acquire_timeout_seconds``.
    """
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id must be a non-empty string")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    lock_id = acquire_lock(
        path,
        worker_id,
        timeout_sec=ttl_seconds,
        acquire_timeout_sec=acquire_timeout_seconds,
    )
    refresher = LockRefresher(f"{path}.lock", worker_id, lock_id, ttl_seconds)
    refresher.start()
    try:
        yield lock_id
    finally:
        refresher.stop()
        refresher.join(timeout=2)
        release_lock(path, worker_id, lock_id)


# ---------------------------------------------------------------------------
# Git snapshots
# ---------------------------------------------------------------------------
class GreenlightError(RuntimeError):
    """A git command failed while committing a green-lit file."""


GIT_TIMEOUT_SECONDS = 60


def _git(args: Sequence[str], cwd: str) -> subprocess.CompletedProcess:
    git = shutil.which("git")
    if not git:
        raise GreenlightError("git is not installed or not on PATH")
    try:
        return subprocess.run(
            [git, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise GreenlightError(f"git {args[0]} timed out after {GIT_TIMEOUT_SECONDS}s") from error
    except OSError as error:
        raise GreenlightError(f"git could not start: {error}") from error


def _git_failure(step: str, result: subprocess.CompletedProcess) -> GreenlightError:
    detail = (result.stderr or result.stdout or "").strip().splitlines()
    message = detail[-1] if detail else f"exit code {result.returncode}"
    return GreenlightError(f"git {step} failed: {message}")


def greenlight(paths: Sequence[str], *, message: str, cwd: str) -> Dict[str, object]:
    """Stage and commit exactly ``paths`` (``git add -- P`` then ``git commit -m M -- P``).

    Other staged changes are neither committed nor unstaged.  Returns
    ``{"committed": bool, "commit": sha or None, "paths": [...]}``;
    ``committed`` is False when the paths have no changes.  Raises
    :class:`GreenlightError` when git is missing or any git command fails.
    """
    if isinstance(paths, (str, bytes, os.PathLike)):
        paths = [paths]  # type: ignore[list-item]
    path_list = [os.fspath(path) for path in paths]
    if not path_list or any(not isinstance(p, str) or not p.strip() for p in path_list):
        raise ValueError("greenlight needs at least one non-empty path")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("greenlight needs a non-empty commit message")
    if not os.path.isdir(cwd):
        raise GreenlightError(f"working directory does not exist: {cwd}")

    added = _git(["add", "--", *path_list], cwd)
    if added.returncode != 0:
        raise _git_failure("add", added)
    staged = _git(["diff", "--cached", "--quiet", "--", *path_list], cwd)
    if staged.returncode not in (0, 1):
        raise _git_failure("diff", staged)
    if staged.returncode == 0:
        head = _git(["rev-parse", "--verify", "-q", "HEAD"], cwd)
        commit = head.stdout.strip() if head.returncode == 0 else None
        return {"committed": False, "commit": commit or None, "paths": path_list}
    committed = _git(["commit", "-m", message, "--", *path_list], cwd)
    if committed.returncode != 0:
        raise _git_failure("commit", committed)
    head = _git(["rev-parse", "HEAD"], cwd)
    if head.returncode != 0:
        raise _git_failure("rev-parse", head)
    return {"committed": True, "commit": head.stdout.strip(), "paths": path_list}


def shallow_git_commit(file_path: str) -> bool:
    """Legacy helper: commit one file and print the outcome; returns success."""
    absolute = os.path.abspath(file_path)
    try:
        result = greenlight(
            [absolute],
            message=f"Autosave: Red Team Green Light for {os.path.basename(file_path)}",
            cwd=os.path.dirname(absolute),
        )
    except (GreenlightError, ValueError) as error:
        print(f"ERROR: Git snapshot failed: {error}")
        return False
    if result["committed"]:
        print(f"SUCCESS: Git snapshot saved for {file_path} (commit {str(result['commit'])[:12]}).")
    else:
        print(f"INFO: No changes to commit for {file_path}.")
    return True


# ---------------------------------------------------------------------------
# Byte-preserving line edits
# ---------------------------------------------------------------------------
class EditError(ValueError):
    """An edit was refused (bad range, missing file, non-UTF-8 content, ...)."""


UTF8_BOM = b"\xef\xbb\xbf"
_SAFE_WORKER = re.compile(r"^[A-Za-z0-9_.@:+-]{1,128}$")


def valid_worker_id(worker_id: str) -> bool:
    """Worker ids name backup files, so they may not contain path syntax."""
    return bool(
        isinstance(worker_id, str)
        and _SAFE_WORKER.match(worker_id)
        and ".." not in worker_id
        and not worker_id.startswith(".")
    )


def backup_path_for(path: str, worker_id: str) -> str:
    return f"{path}.{worker_id}.bak"


def _split_lines(text: str) -> List[str]:
    """Split on LF only, keeping each line's ending (CRLF stays intact)."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _dominant_newline(lines: Sequence[str]) -> str:
    crlf = sum(1 for line in lines if line.endswith("\r\n"))
    lf = sum(1 for line in lines if line.endswith("\n") and not line.endswith("\r\n"))
    return "\r\n" if crlf > lf else "\n"


def _text_lines(text: str, newline: str) -> List[str]:
    if text == "":
        return []
    normalized = text.replace("\r\n", "\n")
    parts = normalized.split("\n")
    if normalized.endswith("\n"):
        parts = parts[:-1]
    return [part + newline for part in parts]


def _strip_newline(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith("\n"):
        return line[:-1]
    return line


def read_utf8(path: str):
    """Return ``(text, has_bom)``; raise :class:`EditError` for non-UTF-8 bytes."""
    with open(path, "rb") as handle:
        raw = handle.read()
    has_bom = raw.startswith(UTF8_BOM)
    if has_bom:
        raw = raw[len(UTF8_BOM):]
    try:
        return raw.decode("utf-8"), has_bom
    except UnicodeDecodeError as error:
        raise EditError(
            f"{path} is not valid UTF-8 (invalid byte at offset {error.start}); "
            "refusing to edit it so no bytes are replaced"
        ) from error


def _atomic_write(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, temp_path = tempfile.mkstemp(
        dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.exists(path):
            shutil.copymode(path, temp_path)
        os.replace(temp_path, path)
    finally:
        try:
            os.remove(temp_path)
        except FileNotFoundError:
            pass


def _encode(text: str, has_bom: bool) -> bytes:
    data = text.encode("utf-8")
    return UTF8_BOM + data if has_bom else data


def create_file(path: str, text: str) -> Dict[str, object]:
    """Create ``path`` with ``text`` (LF newlines, trailing newline). Fails if it exists."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    lines = _text_lines(text, "\n")
    data = "".join(lines).encode("utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
    except FileExistsError as error:
        raise EditError(f"{path} already exists; edit it with --start/--end, --insert or --append") from error
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return {"operation": "create", "path": path, "lines": len(lines), "backup": None}


def edit_lines(
    path: str,
    operation: str,
    text: str,
    *,
    start: Optional[int] = None,
    end: Optional[int] = None,
    at: Optional[int] = None,
    backup_path: Optional[str] = None,
) -> Dict[str, object]:
    """Apply ``replace`` (lines start..end), ``insert`` (before line ``at``) or ``append``.

    Untouched lines keep their exact bytes; new lines use the file's dominant
    newline; a missing final newline stays missing.  When ``backup_path`` is
    given, the original file is copied there before writing.
    """
    if operation not in {"replace", "insert", "append"}:
        raise EditError(f"unknown edit operation: {operation}")
    if not os.path.isfile(path):
        raise EditError(f"{path} not found; create it with --create --text ...")
    original, has_bom = read_utf8(path)
    lines = _split_lines(original)
    newline = _dominant_newline(lines)
    eof_newline = not lines or lines[-1].endswith("\n")
    new_lines = _text_lines(text, newline)

    if operation == "replace":
        if start is None or end is None:
            raise EditError("replace needs --start and --end")
        if start < 1 or start > len(lines):
            raise EditError("Start line out of bounds.")
        if end < start or end > len(lines):
            raise EditError("End line out of bounds.")
        result = lines[: start - 1] + new_lines + lines[end:]
        summary = {"start": start, "end": end}
    else:
        position = len(lines) + 1 if operation == "append" else at
        if position is None:
            raise EditError("--insert requires --at LINE")
        if position < 1 or position > len(lines) + 1:
            raise EditError("Insert line out of bounds.")
        head = lines[: position - 1]
        if head and position == len(lines) + 1 and not head[-1].endswith("\n"):
            head[-1] = head[-1] + newline
        result = head + new_lines + lines[position - 1:]
        summary = {"at": position}

    if result:
        if eof_newline and not result[-1].endswith("\n"):
            result[-1] = result[-1] + newline
        elif not eof_newline:
            result[-1] = _strip_newline(result[-1])

    if backup_path:
        shutil.copy2(path, backup_path)
    _atomic_write(path, _encode("".join(result), has_bom))
    payload: Dict[str, object] = {
        "operation": operation,
        "path": path,
        "lines": len(new_lines),
        "newline": "CRLF" if newline == "\r\n" else "LF",
        "backup": backup_path,
    }
    payload.update(summary)
    return payload


def restore_backup(path: str, backup_path: str) -> None:
    if not os.path.exists(backup_path):
        raise EditError(f"Backup file {backup_path} not found.")
    shutil.copy2(backup_path, path)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic file editor for LLM workers with ownership locks"
    )
    parser.add_argument("--file", required=True, help="File path to edit")
    parser.add_argument("--worker_id", help="Unique worker ID (required for edits and --restore)")
    parser.add_argument("--restore", action="store_true", help="Restore scoped backup")
    parser.add_argument("--greenlight", action="store_true", help="Commit only --file to git")
    parser.add_argument("--message", help="Commit message for --greenlight")
    parser.add_argument("--create", action="store_true", help="Create a new file containing --text")
    parser.add_argument("--append", action="store_true", help="Append --text at the end of the file")
    parser.add_argument("--insert", action="store_true", help="Insert --text before line --at")
    parser.add_argument("--at", type=int, help="Line number for --insert (1-indexed; last+1 appends)")
    parser.add_argument("--start", type=int, help="Start line number (1-indexed)")
    parser.add_argument("--end", type=int, help="End line number (inclusive)")
    parser.add_argument("--text", help="Replacement or inserted text")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    operations = [
        name
        for name, selected in (
            ("restore", args.restore),
            ("greenlight", args.greenlight),
            ("create", args.create),
            ("append", args.append),
            ("insert", args.insert),
        )
        if selected
    ]
    if len(operations) > 1:
        print(f"ERROR: Choose one operation, got: {', '.join('--' + op for op in operations)}.")
        return 1
    operation = operations[0] if operations else "replace"

    if operation == "replace" and (not args.start or not args.end or args.text is None):
        print("ERROR: Must provide --start, --end, and --text to edit.")
        return 1
    if operation in {"create", "append", "insert"} and args.text is None:
        print(f"ERROR: --{operation} requires --text.")
        return 1
    if operation == "insert" and args.at is None:
        print("ERROR: --insert requires --at LINE.")
        return 1

    worker_id = args.worker_id
    if operation == "greenlight" and not worker_id:
        worker_id = f"greenlight-{os.getpid()}"
    if not worker_id:
        print("ERROR: --worker_id is required for this operation.")
        return 1
    if not valid_worker_id(worker_id):
        print("ERROR: --worker_id may only contain letters, digits, and _ . @ : + - (no path syntax).")
        return 1

    bak_path = backup_path_for(args.file, worker_id)
    try:
        with file_lease(args.file, worker_id):
            if operation == "greenlight":
                absolute = os.path.abspath(args.file)
                message = args.message or f"Autosave: Red Team Green Light for {os.path.basename(args.file)}"
                try:
                    result = greenlight([absolute], message=message, cwd=os.path.dirname(absolute))
                except (GreenlightError, ValueError) as error:
                    print(f"ERROR: Git snapshot failed: {error}")
                    return 1
                if result["committed"]:
                    print(
                        f"SUCCESS: Git snapshot saved for {args.file} "
                        f"(commit {str(result['commit'])[:12]})."
                    )
                else:
                    print(f"INFO: No changes to commit for {args.file}.")
                return 0

            if operation == "restore":
                restore_backup(args.file, bak_path)
                print(f"SUCCESS: Restored {args.file} from {bak_path}")
                return 0

            if operation == "create":
                result = create_file(args.file, args.text)
                print(f"SUCCESS: Created {args.file} ({result['lines']} line(s)).")
                return 0

            result = edit_lines(
                args.file,
                operation,
                args.text,
                start=args.start,
                end=args.end,
                at=args.at,
                backup_path=bak_path,
            )
            if operation == "replace":
                print(
                    f"SUCCESS: Edited {args.file} (Lines {args.start}-{args.end} replaced). "
                    f"Backup created at {bak_path}"
                )
            elif operation == "insert":
                print(
                    f"SUCCESS: Inserted {result['lines']} line(s) at line {result['at']} in "
                    f"{args.file}. Backup created at {bak_path}"
                )
            else:
                print(
                    f"SUCCESS: Appended {result['lines']} line(s) to {args.file}. "
                    f"Backup created at {bak_path}"
                )
            return 0
    except TimeoutError as error:
        print(f"ERROR: {error}")
        return 1
    except EditError as error:
        message = str(error)
        print(f"ERROR: {message}" if message.endswith(".") else f"ERROR: {message}.")
        return 1
    except OSError as error:
        print(f"ERROR: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
