#!/usr/bin/env python3
"""Single-writer workspace lease and short-held lock files.

``RunLease`` gives one engine process ownership of a state directory.

* The lease file is JSON: ``pid``, ``hostname``, ``token``, ``acquired_at``
  and ``expires_at`` (epoch seconds), plus ``owner`` and ``refreshed_at``.
* ``acquire`` takes a free lease, an expired lease, a corrupt lease, or a
  lease whose owner PID is dead on the same host, at once. A live lease raises
  ``LeaseBusyError`` after ``acquire_timeout_seconds``.
* Used as a context manager, a daemon thread refreshes ``expires_at`` every
  ``refresh_interval_seconds`` (default ``min(30, ttl / 3)``). Transient
  refresh errors are retried; finding another token in the file marks the
  lease lost and stops the thread.
* ``verify`` re-reads the file and raises ``LeaseLostError`` unless it still
  holds this lease's token. Callers verify before every state write so a
  process that lost its lease never overwrites newer state.
* ``release`` deletes the file only while it still holds this token.

Every read-modify-write of the lease file happens under ``ExclusiveLockFile``,
a short-held ``O_CREAT | O_EXCL`` guard with stale-lock recovery, and every
write is an atomic replace. Liveness checks use ``os.kill(pid, 0)`` on POSIX
and ``OpenProcess`` through ``ctypes`` on Windows; when liveness cannot be
determined the lease falls back to expiry. PIDs from another host are never
checked, so leases shared over a network file system rely on expiry.
"""

from __future__ import annotations

import json
import os
import random
import socket
import tempfile
import threading
import time
import uuid
from typing import Callable, Dict, Optional


REPLACE_ATTEMPTS = 50
REPLACE_DELAY_SECONDS = 0.02


class LeaseError(RuntimeError):
    """Base class for lease failures."""


class LeaseBusyError(LeaseError):
    """Another live process holds the lease."""


class LeaseLostError(LeaseError):
    """This process no longer holds the lease it acquired."""


def _hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return "unknown-host"


def _linux_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as handle:
            stat = handle.read()
    except OSError:
        return False
    closing = stat.rfind(")")
    if closing < 0:
        return False
    fields = stat[closing + 1 :].split()
    return bool(fields) and fields[0] in {"Z", "X"}


def _windows_process_alive(pid: int) -> Optional[bool]:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        process_query_limited_information = 0x1000
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            error = ctypes.get_last_error()  # type: ignore[attr-defined]
            if error == 87:  # ERROR_INVALID_PARAMETER: no such process
                return False
            if error == 5:  # ERROR_ACCESS_DENIED: exists, owned by someone else
                return True
            return None
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, ImportError, OSError, ValueError):
        return None


def process_alive(pid: object) -> Optional[bool]:
    """Return True/False for a local PID, or None when it cannot be determined."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return not _linux_zombie(pid)


def _read_json_file(path: str) -> Optional[Dict[str, object]]:
    """Return the JSON object at ``path``, ``None`` if missing, ``{}`` if corrupt."""
    for attempt in range(5):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read()
            break
        except FileNotFoundError:
            return None
        except PermissionError:
            # Windows reports sharing violations while a writer replaces the file.
            if attempt == 4:
                raise
            time.sleep(REPLACE_DELAY_SECONDS)
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json_atomic(path: str, data: Dict[str, object], *, mode: int = 0o600) -> None:
    """Write JSON through a temp file in the same directory, then replace."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temp_name, mode)
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(temp_name, path)
                break
            except PermissionError:
                if attempt + 1 >= REPLACE_ATTEMPTS:
                    raise
                time.sleep(REPLACE_DELAY_SECONDS)
    finally:
        if os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


class ExclusiveLockFile:
    """Short-held cross-process lock: an ``O_EXCL`` file with stale recovery.

    The file holds ``pid``, ``hostname``, ``token`` and ``acquired_at``. A
    lock whose same-host PID is dead, or that is older than
    ``stale_seconds``, is removed and retried. Removal re-checks the file's
    identity first so a fresh lock created in between is left alone; two
    processes breaking the same stale lock within microseconds can still both
    proceed, which is why long-lived owners also use token fencing.
    """

    def __init__(
        self,
        path: str,
        *,
        timeout_seconds: float = 10.0,
        stale_seconds: float = 30.0,
    ) -> None:
        self.path = os.path.abspath(path)
        self.timeout_seconds = float(timeout_seconds)
        self.stale_seconds = float(stale_seconds)
        self._token: Optional[str] = None

    def _identity(self):
        stat = os.stat(self.path)
        return (stat.st_ino, stat.st_dev, stat.st_mtime_ns, stat.st_size)

    def _break_if_stale(self) -> None:
        try:
            before = self._identity()
            with open(self.path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            return
        except OSError:
            return
        try:
            info = json.loads(raw) if raw.strip() else {}
        except (json.JSONDecodeError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
        stale = False
        if info.get("hostname") == _hostname() and process_alive(info.get("pid")) is False:
            stale = True
        acquired_at = info.get("acquired_at")
        started = (
            float(acquired_at)
            if isinstance(acquired_at, (int, float)) and not isinstance(acquired_at, bool)
            else before[2] / 1e9
        )
        if time.time() - started > self.stale_seconds:
            stale = True
        if not stale:
            return
        try:
            if self._identity() != before:
                return
            os.remove(self.path)
        except OSError:
            return

    def acquire(self) -> "ExclusiveLockFile":
        directory = os.path.dirname(self.path)
        os.makedirs(directory, exist_ok=True)
        token = uuid.uuid4().hex
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "hostname": _hostname(),
                "token": token,
                "acquired_at": time.time(),
            }
        ).encode("utf-8")
        deadline = time.monotonic() + max(0.0, self.timeout_seconds)
        delay = 0.002
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                self._break_if_stale()
            except PermissionError:
                # Windows: the previous lock file is still being deleted.
                pass
            else:
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                self._token = token
                return self
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for lock file {self.path}")
            time.sleep(delay * (1 + random.random()))
            delay = min(0.05, delay * 2)

    def release(self) -> None:
        if self._token is None:
            return
        token, self._token = self._token, None
        info = _read_json_file(self.path)
        if info is not None and info.get("token") == token:
            for attempt in range(10):
                try:
                    os.remove(self.path)
                    return
                except FileNotFoundError:
                    return
                except PermissionError:
                    time.sleep(REPLACE_DELAY_SECONDS)
                except OSError:
                    return

    def __enter__(self) -> "ExclusiveLockFile":
        return self.acquire()

    def __exit__(self, *_exc) -> None:
        self.release()


def read_lease(path: str) -> Optional[Dict[str, object]]:
    """Return the lease file contents, ``None`` when free, ``{}`` when corrupt."""
    return _read_json_file(path)


class RunLease:
    """Exclusive, refreshed, token-fenced lease on one engine state directory."""

    def __init__(
        self,
        path: str,
        *,
        owner: str = "",
        ttl_seconds: float = 300.0,
        acquire_timeout_seconds: float = 0.25,
        refresh_interval_seconds: Optional[float] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not (ttl_seconds > 0):
            raise ValueError("ttl_seconds must be positive")
        self.path = os.path.abspath(path)
        self.owner = str(owner)[:200]
        self.ttl_seconds = float(ttl_seconds)
        self.acquire_timeout_seconds = max(0.0, float(acquire_timeout_seconds))
        self.refresh_interval_seconds = (
            float(refresh_interval_seconds)
            if refresh_interval_seconds is not None
            else max(0.05, min(30.0, self.ttl_seconds / 3))
        )
        self.clock = clock
        self.token: Optional[str] = None
        self.lost_reason: Optional[str] = None
        self._lost = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._guard_path = self.path + ".guard"

    # -- helpers -----------------------------------------------------------
    def _guard(self, timeout: float) -> ExclusiveLockFile:
        return ExclusiveLockFile(self._guard_path, timeout_seconds=timeout, stale_seconds=10.0)

    def _is_free(self, current: Optional[Dict[str, object]]) -> bool:
        if current is None or not current:
            return True
        expires_at = current.get("expires_at")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            return True
        if self.clock() >= float(expires_at):
            return True
        if current.get("hostname") == _hostname() and process_alive(current.get("pid")) is False:
            return True
        return False

    def _record(self, acquired_at: float) -> Dict[str, object]:
        now = self.clock()
        return {
            "pid": os.getpid(),
            "hostname": _hostname(),
            "token": self.token,
            "owner": self.owner,
            "acquired_at": acquired_at,
            "refreshed_at": now,
            "expires_at": now + self.ttl_seconds,
        }

    def _mark_lost(self, reason: str) -> None:
        if not self._lost.is_set():
            self.lost_reason = reason
            self._lost.set()

    @property
    def held(self) -> bool:
        return self.token is not None and not self._lost.is_set()

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    # -- public API --------------------------------------------------------
    def acquire(self) -> "RunLease":
        """Take the lease or raise ``LeaseBusyError``."""
        deadline = time.monotonic() + self.acquire_timeout_seconds
        holder: Optional[Dict[str, object]] = None
        while True:
            remaining = deadline - time.monotonic()
            try:
                with self._guard(max(0.05, remaining)):
                    current = _read_json_file(self.path)
                    if self._is_free(current):
                        self.token = uuid.uuid4().hex
                        self.lost_reason = None
                        self._lost.clear()
                        write_json_atomic(self.path, self._record(self.clock()))
                        return self
                    holder = current
            except TimeoutError:
                pass
            if time.monotonic() >= deadline:
                detail = ""
                if holder:
                    detail = (
                        f" (pid {holder.get('pid')} on {holder.get('hostname')}, "
                        f"expires at {holder.get('expires_at')})"
                    )
                raise LeaseBusyError(f"lease is held by another process{detail}")
            time.sleep(min(0.05, max(0.005, deadline - time.monotonic())))

    def refresh(self) -> None:
        """Extend ``expires_at`` or raise ``LeaseLostError``."""
        if self.token is None:
            raise LeaseLostError("lease was never acquired")
        if self._lost.is_set():
            raise LeaseLostError(self.lost_reason or "lease lost")
        with self._guard(5.0):
            current = _read_json_file(self.path)
            if not current or current.get("token") != self.token:
                self._mark_lost("lease file was removed or taken over by another process")
                raise LeaseLostError(self.lost_reason or "lease lost")
            acquired_at = current.get("acquired_at")
            write_json_atomic(
                self.path,
                self._record(
                    float(acquired_at)
                    if isinstance(acquired_at, (int, float)) and not isinstance(acquired_at, bool)
                    else self.clock()
                ),
            )

    def verify(self) -> None:
        """Raise ``LeaseLostError`` unless the lease file still holds this token.

        A lease that is still ours but already past ``expires_at`` (for
        example after the host slept) is refreshed under the guard first.
        """
        if self.token is None:
            raise LeaseLostError("lease was never acquired")
        if self._lost.is_set():
            raise LeaseLostError(self.lost_reason or "lease lost")
        try:
            current = _read_json_file(self.path)
        except OSError as exc:
            raise LeaseLostError(f"lease file is unreadable: {exc}") from None
        if not current or current.get("token") != self.token:
            self._mark_lost("lease file was removed or taken over by another process")
            raise LeaseLostError(self.lost_reason or "lease lost")
        expires_at = current.get("expires_at")
        if isinstance(expires_at, (int, float)) and self.clock() >= float(expires_at):
            try:
                self.refresh()
            except TimeoutError as exc:
                raise LeaseLostError(f"expired lease could not be refreshed: {exc}") from None

    def release(self) -> None:
        """Stop refreshing and delete the lease file if it is still ours."""
        self._stop_refresher()
        token, self.token = self.token, None
        if token is None:
            return
        try:
            guard = self._guard(2.0)
            guard.acquire()
        except (OSError, TimeoutError):
            guard = None
        try:
            current = _read_json_file(self.path)
            if current and current.get("token") == token:
                for attempt in range(10):
                    try:
                        os.remove(self.path)
                        break
                    except FileNotFoundError:
                        break
                    except PermissionError:
                        time.sleep(REPLACE_DELAY_SECONDS)
        except OSError:
            pass
        finally:
            if guard is not None:
                guard.release()

    # -- refresher -----------------------------------------------------------
    def _refresh_loop(self) -> None:
        interval = self.refresh_interval_seconds
        wait = interval
        while not self._stop.wait(wait):
            try:
                self.refresh()
                wait = interval
            except LeaseLostError:
                return
            except (OSError, TimeoutError):
                wait = min(interval, 1.0)

    def start_refresher(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._refresh_loop, name="sudarshan-lease-refresher", daemon=True
        )
        self._thread.start()

    def _stop_refresher(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def __enter__(self) -> "RunLease":
        self.acquire()
        self.start_refresher()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


__all__ = [
    "ExclusiveLockFile",
    "LeaseBusyError",
    "LeaseError",
    "LeaseLostError",
    "RunLease",
    "process_alive",
    "read_lease",
    "write_json_atomic",
]
