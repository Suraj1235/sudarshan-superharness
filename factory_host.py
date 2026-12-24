#!/usr/bin/env python3
"""Local host for the Sudarshan factory: the eight host capabilities.

``LocalHost`` runs factory workers on this machine and implements every
capability listed in ``SUDARSHAN_HOST_CONTRACT.json``:

==========================  ===================================================
capability                  how ``LocalHost`` provides it
==========================  ===================================================
spawn_subagent              ``spawn_subagent(role, task_id, spec)``: a
                            ``python -m factory_worker --spec FILE`` process in
                            its own session / process group (``subprocess``
                            mode) or an in-process thread (``thread`` mode)
list_subagents              ``list_subagents()``: the registry plus the running
                            controller, listed as the active ``orchestrator``
kill_subagent               ``kill_subagent(id)``: process-group SIGTERM, then
                            SIGKILL after a grace period (``taskkill /T /F`` on
                            Windows); threads get a cooperative STOP file
kill_all_subagents          ``kill_all_subagents()``
stream_output               ``stream_output(id, after_offset)``: complete log
                            lines from ``.sudarshan/factory/logs/<id>.log``
intercept_system_signals    ``intercept_system_signals(router)``: feeds new log
                            lines to ``factory_signals.SignalRouter``
workspace_filesystem_rw     inside workers, through the engine file tools
                            (read_file, write_file, edit_file, delete_file,
                            list_files), confined to each role's writable paths
shell_exec                  inside workers, through the engine ``run_command``
                            tool (argv only, allowlisted executables and
                            environment, git guard, optional ``command_user``)
==========================  ===================================================

It also implements the legacy ``heartbeat_daemon.HostHooks`` protocol
(``list_subagents``, ``kill_subagent``, ``kill_all_subagents``,
``respawn_orchestrator``) so ``HeartbeatDaemon`` and ``ObserverNode`` work with
it.

The registry ``.sudarshan/factory/agents.json`` is written atomically. After a
controller restart, ``recover()`` checks every agent recorded as running: a
live worker (same PID, unexpired worker lease) is adopted, a worker that
finished while the controller was down is finalized from its
``worker_result.json``, and anything else is marked ``interrupted`` so the
controller can relaunch it (the engine resumes from its ``state_dir``).

Secrets: the API key is passed to a subprocess worker only through the
environment variable named by ``spec["api_key_env_var"]`` in that child's
environment. It is never written to the spec, the registry or a log.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

import protocol_assets
from factory_worker import EXIT_CODES, RESULT_FILE, STATUS_FOR_EXIT, find_secret_keys, read_result, run_spec
from platform_harness import required_host_capabilities
from run_lease import ExclusiveLockFile, process_alive, read_lease, write_json_atomic


REGISTRY_VERSION = 1
FACTORY_DIR = os.path.join(".sudarshan", "factory")
AGENTS_DIR = os.path.join(".sudarshan", "agents")
API_KEY_ENV_VAR = "SUDARSHAN_FACTORY_API_KEY"
MODES = ("subprocess", "thread")
RESULT_STATUS = {
    "COMPLETED": "done",
    "FAILED": "failed",
    "WAITING_HUMAN": "waiting",
    "PAUSED": "paused",
    "BUDGET_EXCEEDED": "stopped",
    "MAX_STEPS": "stopped",
}
CAPABILITIES: Dict[str, str] = {
    "spawn_subagent": "LocalHost.spawn_subagent: factory_worker subprocess (own process group) or thread",
    "list_subagents": "LocalHost.list_subagents: agents.json registry plus the running controller",
    "kill_subagent": "LocalHost.kill_subagent: process-group SIGTERM then SIGKILL; cooperative STOP for threads",
    "kill_all_subagents": "LocalHost.kill_all_subagents",
    "stream_output": "LocalHost.stream_output: complete lines of .sudarshan/factory/logs/<agent_id>.log",
    "intercept_system_signals": "LocalHost.intercept_system_signals: worker log lines to factory_signals.SignalRouter",
    "workspace_filesystem_rw": "engine file tools inside each worker, confined to the role's writable paths",
    "shell_exec": "engine run_command inside each worker: argv only, allowlisted executables and environment",
}


def _utc_now(clock: Callable[[], float]) -> str:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat()


def _hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return "unknown-host"


class HostError(RuntimeError):
    pass


class LocalHost:
    """Run and supervise factory workers on this machine."""

    def __init__(
        self,
        workspace: str,
        *,
        mode: str = "subprocess",
        clock: Callable[[], float] = time.time,
        python: Optional[str] = None,
        kill_grace_seconds: float = 3.0,
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        self.workspace = os.path.abspath(workspace)
        self.mode = mode
        self.clock = clock
        self.python = python or sys.executable
        self.kill_grace_seconds = max(0.0, float(kill_grace_seconds))
        self.factory_dir = os.path.join(self.workspace, FACTORY_DIR)
        self.registry_path = os.path.join(self.factory_dir, "agents.json")
        self.logs_dir = os.path.join(self.factory_dir, "logs")
        self.specs_dir = os.path.join(self.factory_dir, "specs")
        for directory in (self.factory_dir, self.logs_dir, self.specs_dir):
            os.makedirs(directory, exist_ok=True)
        self._lock = threading.RLock()
        self._procs: Dict[str, subprocess.Popen] = {}
        self._threads: Dict[str, Tuple[threading.Thread, Dict[str, object]]] = {}
        self._kill_requested: set = set()
        self._controller: Optional[Dict[str, object]] = None
        self.relay_requests: List[str] = []
        self._agents: Dict[str, Dict[str, object]] = self._load_registry()

    # -- capabilities ---------------------------------------------------------
    @staticmethod
    def capabilities() -> Dict[str, str]:
        required = required_host_capabilities()
        missing = [name for name in required if name not in CAPABILITIES]
        if missing:
            raise HostError("LocalHost is missing host capabilities: " + ", ".join(missing))
        return {name: CAPABILITIES[name] for name in required}

    # -- registry ---------------------------------------------------------------
    def _load_registry(self) -> Dict[str, Dict[str, object]]:
        try:
            with open(self.registry_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise HostError(f"agent registry is corrupt: {self.registry_path}") from None
        agents = data.get("agents") if isinstance(data, dict) else None
        if not isinstance(agents, dict):
            return {}
        return {str(key): dict(value) for key, value in agents.items() if isinstance(value, dict)}

    def _save_registry(self) -> None:
        with ExclusiveLockFile(self.registry_path + ".lock", timeout_seconds=10.0, stale_seconds=30.0):
            write_json_atomic(
                self.registry_path,
                {"schema_version": REGISTRY_VERSION, "updated_at": _utc_now(self.clock), "agents": self._agents},
            )

    def agent(self, agent_id: str) -> Optional[Dict[str, object]]:
        with self._lock:
            entry = self._agents.get(agent_id)
            return dict(entry) if entry else None

    def agents(self) -> List[Dict[str, object]]:
        with self._lock:
            return [dict(entry) for entry in self._agents.values()]

    def running(self) -> List[str]:
        with self._lock:
            return [agent_id for agent_id, entry in self._agents.items() if entry.get("status") == "running"]

    def state_dir(self, agent_id: str) -> str:
        return os.path.join(self.workspace, AGENTS_DIR, agent_id)

    def log_path(self, agent_id: str) -> str:
        return os.path.join(self.logs_dir, f"{agent_id}.log")

    # -- controller presence ----------------------------------------------------
    def attach_controller(self, run_id: str) -> None:
        """List the running controller as the active orchestrator (keeps zombie prune away)."""
        with self._lock:
            self._controller = {
                "agent_id": "controller",
                "role": "orchestrator",
                "kind": "controller",
                "name": f"factory controller {run_id}",
                "status": "running",
                "pid": os.getpid(),
                "started_at": _utc_now(self.clock),
            }

    def detach_controller(self) -> None:
        with self._lock:
            self._controller = None

    # -- spawn ------------------------------------------------------------------
    def spawn_subagent(
        self,
        role: str,
        task_id: str,
        spec: Dict[str, object],
        *,
        agent_id: Optional[str] = None,
        api_key: Optional[str] = None,
        provider_factory: Optional[Callable[[Dict[str, object]], object]] = None,
    ) -> str:
        """Start one worker for ``spec`` and return its agent id.

        Relaunching an existing agent id reuses its state directory, so the
        engine resumes. The spec must be secret-free; ``api_key`` is passed out
        of band.
        """
        with self._lock:
            agent_id = agent_id or str(spec.get("agent_id") or f"a{len(self._agents) + 1}")
            current = self._agents.get(agent_id)
            if current is not None and current.get("status") == "running":
                raise HostError(f"agent {agent_id} is already running")
            spec = dict(spec)
            spec["agent_id"] = agent_id
            spec["role"] = role
            spec["task_id"] = task_id
            secrets = find_secret_keys(spec)
            if secrets:
                raise HostError("refusing to write a spec that carries secrets: " + ", ".join(secrets[:5]))
            if api_key and api_key in json.dumps(spec):
                raise HostError("refusing to write a spec that contains the API key value")
            state_dir = self.state_dir(agent_id)
            os.makedirs(state_dir, exist_ok=True)
            for stale in ("STOP", RESULT_FILE):
                try:
                    os.remove(os.path.join(state_dir, stale))
                except FileNotFoundError:
                    pass
            spec_path = os.path.join(self.specs_dir, f"{agent_id}.json")
            if self.mode == "subprocess":
                spec["api_key_env_var"] = API_KEY_ENV_VAR if api_key else None
            else:
                spec["api_key_env_var"] = None
            write_json_atomic(spec_path, spec)
            log_path = self.log_path(agent_id)
            entry: Dict[str, object] = dict(current or {})
            entry.update(
                {
                    "agent_id": agent_id,
                    "role": role,
                    "task_id": task_id,
                    "mode": self.mode,
                    "status": "running",
                    "result_status": None,
                    "exit_code": None,
                    "pid": None,
                    "hostname": _hostname(),
                    "started_at": _utc_now(self.clock),
                    "ended_at": None,
                    "state_dir": os.path.relpath(state_dir, self.workspace).replace(os.sep, "/"),
                    "log_path": os.path.relpath(log_path, self.workspace).replace(os.sep, "/"),
                    "spec_path": os.path.relpath(spec_path, self.workspace).replace(os.sep, "/"),
                    "launches": int(entry.get("launches") or 0) + 1,
                }
            )
            self._kill_requested.discard(agent_id)
            if self.mode == "subprocess":
                entry["pid"] = self._start_process(agent_id, spec_path, log_path, api_key)
            else:
                self._start_thread(agent_id, spec, log_path, api_key, provider_factory)
            self._agents[agent_id] = entry
            self._save_registry()
            return agent_id

    def _start_process(self, agent_id: str, spec_path: str, log_path: str, api_key: Optional[str]) -> int:
        env = dict(os.environ)
        env.pop(API_KEY_ENV_VAR, None)
        if api_key:
            env[API_KEY_ENV_VAR] = api_key
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        kwargs: Dict[str, object] = {
            "cwd": protocol_assets.code_root(),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        with open(log_path, "ab") as log:
            kwargs["stdout"] = log
            kwargs["stderr"] = subprocess.STDOUT
            process = subprocess.Popen(  # noqa: S603 - argv list, no shell
                [self.python, "-m", "factory_worker", "--spec", spec_path], **kwargs  # type: ignore[arg-type]
            )
        self._procs[agent_id] = process
        return process.pid

    def _start_thread(
        self,
        agent_id: str,
        spec: Dict[str, object],
        log_path: str,
        api_key: Optional[str],
        provider_factory: Optional[Callable[[Dict[str, object]], object]],
    ) -> None:
        holder: Dict[str, object] = {"result": None, "error": None}
        lock = threading.Lock()

        def target() -> None:
            with open(log_path, "a", encoding="utf-8") as handle:
                def log(line: str) -> None:
                    with lock:
                        handle.write(line + "\n")
                        handle.flush()

                try:
                    holder["result"] = run_spec(spec, api_key=api_key, provider_factory=provider_factory, log=log)
                except Exception as exc:  # run_spec reports failures itself; this is a last resort
                    holder["error"] = f"{type(exc).__name__}: {exc}"[:1000]
                    log(f"[agent {agent_id}] worker crashed: {holder['error']}")

        thread = threading.Thread(target=target, name=f"factory-{agent_id}", daemon=True)
        self._threads[agent_id] = (thread, holder)
        thread.start()

    # -- lifecycle ----------------------------------------------------------------
    def _finalize(self, agent_id: str, exit_code: Optional[int]) -> Dict[str, object]:
        entry = self._agents[agent_id]
        result = read_result(self.state_dir(agent_id))
        result_status = None
        if result is not None and isinstance(result.get("status"), str):
            result_status = str(result["status"])
        elif exit_code is not None and exit_code in STATUS_FOR_EXIT:
            result_status = STATUS_FOR_EXIT[exit_code]
        if agent_id in self._kill_requested:
            status = "killed"
        elif result_status is None:
            status = "interrupted"
        else:
            status = RESULT_STATUS.get(result_status, "failed")
        entry.update(
            {
                "status": status,
                "result_status": result_status,
                "exit_code": exit_code if exit_code is not None else (EXIT_CODES.get(result_status) if result_status else None),
                "ended_at": _utc_now(self.clock),
            }
        )
        self._kill_requested.discard(agent_id)
        self._procs.pop(agent_id, None)
        self._threads.pop(agent_id, None)
        return dict(entry)

    def _worker_alive(self, entry: Dict[str, object]) -> bool:
        pid = entry.get("pid")
        if entry.get("hostname") != _hostname() or not isinstance(pid, int):
            return False
        alive = process_alive(pid)
        if alive is False:
            return False
        lease = read_lease(os.path.join(self.state_dir(str(entry["agent_id"])), "worker.lock"))
        if not lease:
            return False
        expires = lease.get("expires_at")
        fresh = isinstance(expires, (int, float)) and float(expires) > time.time()
        return lease.get("pid") == pid and lease.get("hostname") == _hostname() and fresh

    def poll(self) -> List[Dict[str, object]]:
        """Reap workers that finished; returns their registry entries."""
        finished: List[Dict[str, object]] = []
        with self._lock:
            for agent_id, entry in list(self._agents.items()):
                if entry.get("status") != "running":
                    continue
                process = self._procs.get(agent_id)
                if process is not None:
                    code = process.poll()
                    if code is None:
                        continue
                    finished.append(self._finalize(agent_id, code))
                    continue
                thread_info = self._threads.get(agent_id)
                if thread_info is not None:
                    thread, holder = thread_info
                    if thread.is_alive():
                        continue
                    result = holder.get("result") if isinstance(holder.get("result"), dict) else None
                    code = int(result.get("exit_code", 6)) if result else None  # type: ignore[union-attr]
                    finished.append(self._finalize(agent_id, code))
                    continue
                if entry.get("mode") == "subprocess" and self._worker_alive(entry):
                    continue  # adopted worker from an earlier controller process
                finished.append(self._finalize(agent_id, None))
            if finished:
                self._save_registry()
        return finished

    def recover(self) -> List[str]:
        """After a restart: adopt live workers, finalize finished ones, mark the rest interrupted."""
        changed: List[str] = []
        with self._lock:
            for agent_id, entry in self._agents.items():
                if entry.get("status") != "running":
                    continue
                if agent_id in self._procs or agent_id in self._threads:
                    continue
                if entry.get("mode") == "subprocess" and self._worker_alive(entry):
                    entry["adopted"] = True
                    continue
                result = read_result(self.state_dir(agent_id))
                if result is not None and self._result_is_current(entry, result):
                    self._finalize(agent_id, None)
                else:
                    entry.update({"status": "interrupted", "ended_at": _utc_now(self.clock), "exit_code": None,
                                  "result_status": None})
                changed.append(agent_id)
            if changed:
                self._save_registry()
        return changed

    @staticmethod
    def _result_is_current(entry: Dict[str, object], result: Dict[str, object]) -> bool:
        finished = str(result.get("finished_at") or "")
        started = str(entry.get("started_at") or "")
        return bool(finished) and finished >= started

    def wait(self, agent_id: str, timeout: float, *, poll_interval: float = 0.02) -> Optional[Dict[str, object]]:
        """Poll until ``agent_id`` stops running or ``timeout`` passes; returns the entry."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            self.poll()
            entry = self.agent(agent_id)
            if entry is None or entry.get("status") != "running":
                return entry
            if time.monotonic() >= deadline:
                return entry
            time.sleep(poll_interval)

    def request_stop(self, agent_id: str) -> bool:
        """Graceful stop: the engine pauses before its next provider call."""
        with self._lock:
            entry = self._agents.get(agent_id)
            if entry is None or entry.get("status") != "running":
                return False
        path = os.path.join(self.state_dir(agent_id), "STOP")
        write_json_atomic(path, {"requested_at": _utc_now(self.clock), "requested_by": "factory_host"})
        return True

    def _signal_group(self, pid: int, signum: int) -> None:
        if os.name == "nt":
            return
        try:
            os.killpg(pid, signum)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, signum)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    def _kill_tree(self, entry: Dict[str, object]) -> None:
        pid = entry.get("pid")
        if not isinstance(pid, int):
            return
        agent_id = str(entry["agent_id"])
        process = self._procs.get(agent_id)
        if process is None and not self._worker_alive(entry):
            return
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=15, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            return
        self._signal_group(pid, signal.SIGTERM)
        deadline = time.monotonic() + self.kill_grace_seconds
        while time.monotonic() < deadline:
            if process is not None:
                if process.poll() is not None:
                    break
            elif process_alive(pid) is False:
                break
            time.sleep(0.02)
        self._signal_group(pid, signal.SIGKILL)
        if process is not None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def kill_subagent(self, agent_id: str) -> bool:
        """Stop one agent now. Returns True when it was running."""
        with self._lock:
            entry = self._agents.get(agent_id)
            if entry is None or entry.get("status") != "running":
                return False
            self._kill_requested.add(agent_id)
        self.request_stop(agent_id)
        if entry.get("mode") == "subprocess":
            self._kill_tree(entry)
            with self._lock:
                if self._agents[agent_id].get("status") == "running":
                    process = self._procs.get(agent_id)
                    self._finalize(agent_id, process.poll() if process is not None else None)
                    self._save_registry()
        return True

    def kill_all_subagents(self) -> int:
        count = 0
        for agent_id in self.running():
            if self.kill_subagent(agent_id):
                count += 1
        return count

    def respawn_orchestrator(self, payload: str) -> bool:
        """HostHooks: the controller is the orchestrator; queue the relay payload for it."""
        with self._lock:
            if self._controller is None:
                return False
            self.relay_requests.append(str(payload)[:4000])
            return True

    def list_subagents(self) -> List[Dict[str, object]]:
        with self._lock:
            listed = [
                {
                    key: entry.get(key)
                    for key in ("agent_id", "role", "task_id", "status", "pid", "mode", "started_at", "ended_at")
                }
                for entry in self._agents.values()
            ]
            if self._controller is not None:
                listed.append(dict(self._controller))
            return listed

    # -- output -------------------------------------------------------------------
    def stream_output(self, agent_id: str, after_offset: int = 0, *, max_bytes: int = 2_000_000) -> Tuple[str, int]:
        """Complete log lines after ``after_offset`` and the offset just past them."""
        path = self.log_path(agent_id)
        try:
            size = os.path.getsize(path)
        except OSError:
            return "", after_offset
        start = max(0, int(after_offset))
        if size <= start:
            return "", start
        with open(path, "rb") as handle:
            handle.seek(start)
            data = handle.read(min(size - start, max_bytes))
        cut = data.rfind(b"\n")
        if cut < 0:
            return "", start
        chunk = data[: cut + 1]
        return chunk.decode("utf-8", errors="replace"), start + len(chunk)

    def intercept_system_signals(self, router: object) -> List[object]:
        """Feed every agent's new complete log lines to ``router.scan_worker_log``."""
        records: List[object] = []
        for entry in self.agents():
            agent_id = str(entry["agent_id"])
            source = f"worker:{agent_id}"
            offset = router.offset(source)  # type: ignore[attr-defined]
            text, new_offset = self.stream_output(agent_id, offset)
            if not text:
                continue
            records.extend(router.scan_worker_log(agent_id, text, offset))  # type: ignore[attr-defined]
        return records


__all__ = ["API_KEY_ENV_VAR", "CAPABILITIES", "HostError", "LocalHost", "MODES"]
