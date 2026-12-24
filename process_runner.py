#!/usr/bin/env python3
"""Cross-platform subprocess execution with bounded in-memory output.

* Both pipes are drained continuously. Each stream keeps its first and last
  bytes; when output exceeds the cap the result holds the head, a marker line
  naming the omitted amount, and the tail, and ``*_truncated`` is set.
* Every child starts in its own session (POSIX) or process group (Windows).
  On timeout the group gets SIGTERM, a short grace period, then SIGKILL,
  whether or not the leader is still alive (``taskkill /T /F`` on Windows).
* Any exception while the child runs, including ``KeyboardInterrupt``, kills
  the group in a ``finally`` block before it propagates.
* Reader threads are joined against a deadline, so a descendant that left the
  group while holding the pipes cannot hang the caller; such output is marked
  truncated.
* ``env`` and ``user`` (POSIX only; a user name or uid) pass through to
  ``subprocess.Popen``. With ``user`` the child also takes that user's primary
  group and drops supplementary groups; on hosts where root lacks CAP_SETGID
  (some containers) only the uid changes, and ``groups_dropped`` is False.
"""

from __future__ import annotations

import errno
import math
import os
import signal
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple, Union


TERMINATE_GRACE_SECONDS = 1.0
READER_JOIN_SECONDS = 2.0
LATE_READER_JOIN_SECONDS = 0.5


@dataclass(frozen=True)
class BoundedProcessResult:
    returncode: Optional[int]
    timed_out: bool
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    stdout_omitted_bytes: int = 0
    stderr_omitted_bytes: int = 0
    groups_dropped: Optional[bool] = None  # None: no user switch; False: uid only (no CAP_SETGID)


def _resolve_argv(argv: Sequence[str], env: Optional[Dict[str, str]]) -> List[str]:
    command = list(argv)
    if os.name != "nt" or not command:
        return command
    environment = os.environ if env is None else env
    resolved = shutil.which(command[0], path=environment.get("PATH"))
    if resolved:
        command[0] = resolved
    return command


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def bound_text(text: str, max_chars: int) -> Tuple[str, bool]:
    """Keep the head and tail of ``text`` within ``max_chars`` characters."""
    if len(text) <= max_chars:
        return text, False
    omitted = len(text) - max_chars
    marker = f"\n[... {omitted} characters omitted ...]\n"
    if max_chars > len(marker) + 16:
        budget = max_chars - len(marker)
        while True:
            head = budget * 2 // 5
            tail = budget - head
            omitted = len(text) - head - tail
            marker = f"\n[... {omitted} characters omitted ...]\n"
            if head + tail + len(marker) <= max_chars:
                break
            budget -= 1
        return text[:head] + marker + text[len(text) - tail :], True
    head = max_chars // 2
    tail = max_chars - head
    return text[:head] + (text[len(text) - tail :] if tail else ""), True


class _Collector:
    """Keep the first and last bytes of a stream within a fixed budget."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        self.capacity = max(64, max_chars * 4)
        self.head = bytearray()
        self.tail = bytearray()
        self.total_bytes = 0
        self.dropped_bytes = 0
        self.forced_closed = False
        self._lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            self.total_bytes += len(chunk)
            room = self.capacity - len(self.head)
            if room > 0:
                self.head.extend(chunk[:room])
                chunk = chunk[room:]
            if chunk:
                self.tail.extend(chunk)
                excess = len(self.tail) - self.capacity
                if excess > 0:
                    del self.tail[:excess]
                    self.dropped_bytes += excess

    def drain(self, stream) -> None:
        # read1 returns whatever is available, so output written before a
        # detached descendant kept the pipe open is still collected.
        reader = getattr(stream, "read1", stream.read)
        try:
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                self.feed(chunk)
        except (OSError, ValueError):
            self.forced_closed = True
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def result(self) -> Tuple[str, bool, int]:
        with self._lock:
            head = bytes(self.head)
            tail = bytes(self.tail)
            dropped = self.dropped_bytes
        if not dropped:
            text = _normalize_newlines((head + tail).decode("utf-8", errors="replace"))
            bounded, truncated = bound_text(text, self.max_chars)
            return bounded, truncated or self.forced_closed, max(0, len(text) - len(bounded))
        head_text = _normalize_newlines(head.decode("utf-8", errors="replace"))
        tail_text = _normalize_newlines(tail.decode("utf-8", errors="replace")).lstrip("\ufffd")
        marker = f"\n[... {dropped}+ bytes omitted ...]\n"
        budget = max(0, self.max_chars - len(marker))
        if budget >= 32:
            head_chars = budget * 2 // 5
            tail_chars = budget - head_chars
            text = head_text[:head_chars] + marker + tail_text[len(tail_text) - tail_chars :]
        else:
            head_chars = self.max_chars // 2
            tail_chars = self.max_chars - head_chars
            text = head_text[:head_chars] + (tail_text[len(tail_text) - tail_chars :] if tail_chars else "")
        return text, True, dropped


def _signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _terminate_process_tree(process: subprocess.Popen, *, grace_seconds: float = TERMINATE_GRACE_SECONDS) -> None:
    """Stop the child's whole group: SIGTERM, grace period, then SIGKILL."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            process.kill()
        except OSError:
            pass
    else:
        _signal_group(process.pid, signal.SIGTERM)
        if grace_seconds > 0:
            try:
                process.wait(timeout=grace_seconds)
            except subprocess.TimeoutExpired:
                pass
            # Descendants may ignore SIGTERM even after the leader exits.
            time.sleep(0.05)
        _signal_group(process.pid, signal.SIGKILL)
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _user_options(user: Union[str, int, None]) -> Dict[str, object]:
    if user is None:
        return {}
    if os.name != "posix":
        raise ValueError("running commands as another user requires POSIX")
    import pwd

    try:
        record = pwd.getpwuid(user) if isinstance(user, int) else pwd.getpwnam(str(user))
    except (KeyError, TypeError):
        raise ValueError(f"unknown user: {user}") from None
    return {"user": record.pw_uid, "group": record.pw_gid, "extra_groups": []}


# None until a spawn shows whether this host lets us change groups (CAP_SETGID).
_GROUP_DROP_SUPPORTED: Optional[bool] = None


def _spawn(command: List[str], popen_kwargs: Dict[str, object], user_options: Dict[str, object]):
    """Start the child; with a user, drop groups too unless the host forbids it (EPERM)."""
    global _GROUP_DROP_SUPPORTED
    if not user_options:
        return subprocess.Popen(command, **popen_kwargs), None  # type: ignore[call-overload]
    if _GROUP_DROP_SUPPORTED is not False:
        try:
            process = subprocess.Popen(command, **popen_kwargs, **user_options)  # type: ignore[call-overload]
            _GROUP_DROP_SUPPORTED = True
            return process, True
        except PermissionError as exc:
            if exc.errno != errno.EPERM:
                raise
            _GROUP_DROP_SUPPORTED = False
    process = subprocess.Popen(command, **popen_kwargs, user=user_options["user"])  # type: ignore[call-overload]
    return process, False


def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    input_text: Optional[str] = None,
    timeout_seconds: float,
    max_stdout_chars: int,
    max_stderr_chars: int,
    user: Union[str, int, None] = None,
) -> BoundedProcessResult:
    """Run an argv command while continuously draining and capping both pipes."""
    if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
        raise ValueError("timeout must be positive and finite")
    if any(
        isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
        for limit in (max_stdout_chars, max_stderr_chars)
    ):
        raise ValueError("timeout and output caps must be positive")

    popen_kwargs: Dict[str, object] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
    }
    user_options = _user_options(user)
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        popen_kwargs["start_new_session"] = True

    process, groups_dropped = _spawn(_resolve_argv(argv, env), popen_kwargs, user_options)
    stdout_collector = _Collector(max_stdout_chars)
    stderr_collector = _Collector(max_stderr_chars)
    finished = False
    timed_out = False
    try:
        readers = [
            threading.Thread(target=stdout_collector.drain, args=(process.stdout,), daemon=True),
            threading.Thread(target=stderr_collector.drain, args=(process.stderr,), daemon=True),
        ]
        for reader in readers:
            reader.start()

        writer = None
        if input_text is not None:
            payload = input_text.encode("utf-8")
            stdin = process.stdin

            def write_input() -> None:
                try:
                    stdin.write(payload)
                    stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    pass
                finally:
                    try:
                        stdin.close()
                    except (OSError, ValueError):
                        pass

            writer = threading.Thread(target=write_input, daemon=True)
            writer.start()

        try:
            process.wait(timeout=float(timeout_seconds))
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(process)

        deadline = time.monotonic() + READER_JOIN_SECONDS
        if writer is not None:
            writer.join(timeout=max(0.0, deadline - time.monotonic()))
        for reader in readers:
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
        if any(reader.is_alive() for reader in readers):
            # A descendant still holds the pipes: kill the group and stop waiting.
            _terminate_process_tree(process, grace_seconds=0)
            late = time.monotonic() + LATE_READER_JOIN_SECONDS
            for reader in readers:
                reader.join(timeout=max(0.0, late - time.monotonic()))
            for reader, collector in zip(readers, (stdout_collector, stderr_collector)):
                if reader.is_alive():
                    collector.forced_closed = True
        finished = True
    finally:
        if not finished:
            _terminate_process_tree(process, grace_seconds=0)

    stdout, stdout_truncated, stdout_omitted = stdout_collector.result()
    stderr, stderr_truncated, stderr_omitted = stderr_collector.result()
    return BoundedProcessResult(
        returncode=None if timed_out else process.returncode,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        stdout_omitted_bytes=stdout_omitted,
        stderr_omitted_bytes=stderr_omitted,
        groups_dropped=groups_dropped,
    )


__all__ = ["BoundedProcessResult", "bound_text", "run_bounded_process"]
