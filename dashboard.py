#!/usr/bin/env python3
"""Local web dashboard for Sudarshan builds (design section 7.2).

``python -m dashboard --workspace W`` serves one self-contained page plus a
small JSON API on loopback. Every request needs the random access token
(``?token=`` on GET, the ``X-Sudarshan-Token`` header everywhere); POST
requests also need ``Content-Type: application/json`` and a same-origin
``Origin`` when one is sent. Host headers other than loopback names are
refused to block DNS rebinding.
"""

from __future__ import annotations

import argparse
import hmac
import importlib.util
import ipaddress
import json
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, quote, urlsplit

import console_ui
from console_ui import (
    EVENTS_FILE,
    EventTailer,
    factory_dir,
    load_factory_state,
    load_ledger_summary,
    load_state,
    read_events_file,
    redact,
    redact_obj,
    resolve_state_dir,
)


MAX_EVENTS_PER_REQUEST = 500
MAX_INPUT_CHARS = 8000
MAX_BODY_BYTES = 64 * 1024
CLI_TIMEOUT_SECONDS = 60.0
STREAM_POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
MAX_STREAMS = 32
MAX_STRING_CHARS = 4000
DIRECTIVE_CHARS = 2000
OUTPUT_CHARS = 4000
TOKEN_HEADER = "X-Sudarshan-Token"
NONCE_PLACEHOLDER = "__CSP_NONCE__"
STOP_FILE = "STOP"
ENGINE_STOPPABLE = frozenset({"READY", "RUNNING", "WAITING_RETRY", "WAITING_HUMAN"})
FACTORY_STOPPABLE = frozenset({"RUNNING", "WAITING_HUMAN"})

_BASE_CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
_FALLBACK_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Sudarshan dashboard</title>
<link rel="icon" href="data:,"></head>
<body><main><h1>Sudarshan dashboard</h1>
<p>The page file <code>web/dashboard.html</code> is missing from this installation.
The JSON API is still available at <code>/api/state</code>, <code>/api/events</code>,
<code>/api/factory</code>, and <code>/api/ledger</code>.</p></main></body></html>
"""


# ---------------------------------------------------------------------------
# Data shaping
# ---------------------------------------------------------------------------


def _bound_text(text: str, limit: int = MAX_STRING_CHARS) -> str:
    """Keep the head and tail of long text so errors at either end stay visible."""
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n[... {omitted} characters omitted ...]\n{text[-tail:]}"


def _bounded(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 64:
        return None
    if isinstance(value, str):
        return _bound_text(value)
    if isinstance(value, Mapping):
        return {key: _bounded(item, _depth=_depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bounded(item, _depth=_depth + 1) for item in value]
    return value


def slim_event(event: Mapping[str, Any]) -> Dict[str, Any]:
    """Event without file contents, with bounded output and secrets masked."""
    result: Dict[str, Any] = dict(event)
    action = result.get("action")
    if isinstance(action, Mapping):
        action = dict(action)
        for key in ("content", "old_text", "new_text"):
            if isinstance(action.get(key), str):
                action[f"{key}_chars"] = len(action.pop(key))
        result["action"] = action
    observation = result.get("observation")
    if isinstance(observation, Mapping):
        observation = dict(observation)
        inner = observation.get("result")
        if isinstance(inner, Mapping) and isinstance(inner.get("content"), str):
            inner = dict(inner)
            inner["content_chars"] = len(inner.pop("content"))
            observation["result"] = inner
        result["observation"] = observation
    return console_ui._jsonable(_bounded(redact_obj(result)))


def state_summary(state: Mapping[str, Any]) -> Dict[str, Any]:
    """Engine state for the page: no ``recent_events``, directive capped at 2000 chars."""
    summary = {key: value for key, value in state.items() if key != "recent_events"}
    directive = summary.get("directive")
    if isinstance(directive, str) and len(directive) > DIRECTIVE_CHARS:
        summary["directive"] = directive[:DIRECTIVE_CHARS]
        summary["directive_truncated"] = True
    return console_ui._jsonable(_bounded(redact_obj(summary)))


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", delete=False, dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with handle:
            json.dump(dict(data), handle, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, str(path))
    finally:
        if os.path.exists(handle.name):
            os.unlink(handle.name)


def write_inbox_message(workspace: str, message: Mapping[str, Any]) -> Path:
    """Write a factory inbox file (design section 9.1) atomically; returns its path."""
    inbox = factory_dir(workspace) / "inbox"
    name = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}.json"
    path = inbox / name
    _write_json_atomic(path, message)
    return path


def _cli_directory() -> Optional[str]:
    try:
        spec = importlib.util.find_spec("sudarshan_cli")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.origin:
        return None
    return os.path.dirname(os.path.abspath(spec.origin))


def _run_subprocess(argv: Sequence[str], *, cwd: str, timeout: float) -> Tuple[int, str]:
    """Run the CLI and return (exit code, combined output). Tests replace this."""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    completed = subprocess.run(
        list(argv),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    return completed.returncode, completed.stdout.decode("utf-8", errors="replace")


def _find_html() -> Optional[Path]:
    candidates = [Path(__file__).resolve().parent / "web" / "dashboard.html"]
    try:
        spec = importlib.util.find_spec("sudarshan_assets")
    except (ImportError, ValueError):
        spec = None
    for location in (spec.submodule_search_locations or []) if spec else []:
        candidates.append(Path(location) / "web" / "dashboard.html")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_loopback(host: str) -> bool:
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _url_host(host: str) -> str:
    name = host.strip().strip("[]")
    if name in ("0.0.0.0", ""):
        return "127.0.0.1"
    if name == "::":
        return "[::1]"
    return f"[{name}]" if ":" in name else name


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


class _DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # SO_REUSEADDR allows port hijacking on Windows
    request_queue_size = 32

    def __init__(self, address: Tuple[str, int], handler: type, *, app: "DashboardServer") -> None:
        self.app = app
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse DNS lookup; skip it.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        return  # handlers report their own errors; never print request data


class _Handler(BaseHTTPRequestHandler):
    server_version = "SudarshanDashboard/17"
    sys_version = ""
    timeout = 30

    # -- plumbing ---------------------------------------------------------

    @property
    def app(self) -> "DashboardServer":
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return  # request lines carry the token; never log them

    def end_headers(self) -> None:
        nonce = getattr(self, "_nonce", None)
        if nonce:
            csp = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'"
            )
        else:
            csp = _BASE_CSP
        for name, value in (
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Frame-Options", "DENY"),
            ("Content-Security-Policy", csp),
            ("Cross-Origin-Opener-Policy", "same-origin"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
        ):
            self.send_header(name, value)
        super().end_headers()

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._responded = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(console_ui._jsonable(payload), ensure_ascii=True, separators=(",", ":"))
        self._send_bytes(status, body.encode("ascii"), "application/json; charset=utf-8")

    def _deny(self, reason: str = "forbidden") -> None:
        self._send_json(403, {"ok": False, "error": reason})

    # -- request checks ---------------------------------------------------

    def _host_allowed(self) -> bool:
        if self.app.allow_remote:
            return True
        hosts = self.headers.get_all("Host") or []
        return len(hosts) == 1 and hosts[0].strip().lower() in self.app.allowed_hosts

    def _token_ok(self, method: str, query: Mapping[str, List[str]]) -> bool:
        given = self.headers.get(TOKEN_HEADER)
        if given is None and method == "GET":
            values = query.get("token") or []
            given = values[0] if len(values) == 1 else None
        if not given:
            return False
        return hmac.compare_digest(given.encode("utf-8", "replace"), self.app.token.encode("utf-8"))

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        return bool(host) and origin.strip().lower() == f"http://{host}"

    # -- dispatch ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str) -> None:
        self._nonce = None
        self._responded = False
        try:
            if not self._host_allowed():
                return self._deny("forbidden host")
            url = urlsplit(self.path)
            query = parse_qs(url.query, keep_blank_values=True)
            if not self._token_ok(method, query):
                return self._deny("missing or invalid token")
            if method == "POST":
                content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    return self._deny("POST requires Content-Type: application/json")
                if not self._origin_ok():
                    return self._deny("cross-origin request refused")
            path = url.path
            if method == "GET":
                routes = {
                    "/": self._get_index,
                    "/api/state": self._get_state,
                    "/api/events": self._get_events,
                    "/api/stream": self._get_stream,
                    "/api/factory": self._get_factory,
                    "/api/ledger": self._get_ledger,
                }
                handler = routes.get(path)
                if handler is None:
                    return self._send_json(404, {"ok": False, "error": "not found"})
                return handler(query)
            if method == "POST":
                if path not in ("/api/input", "/api/stop"):
                    return self._send_json(404, {"ok": False, "error": "not found"})
                body, error = self._read_json_body()
                if error is not None:
                    return self._send_json(error[0], {"ok": False, "error": error[1]})
                if path == "/api/input":
                    return self._post_input(body)
                return self._post_stop(body)
            self.close_connection = True
            self.send_response(405)
            self.send_header("Allow", "GET, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self._responded = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            self.close_connection = True
        except Exception:
            self.close_connection = True
            if not self._responded:
                try:
                    self._send_json(500, {"ok": False, "error": "internal dashboard error"})
                except OSError:
                    pass

    def _read_json_body(self) -> Tuple[Dict[str, Any], Optional[Tuple[int, str]]]:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return {}, (411, "Content-Length is required")
        try:
            length = int(length_header)
        except ValueError:
            return {}, (400, "invalid Content-Length")
        if length < 0 or length > MAX_BODY_BYTES:
            return {}, (413, f"request body must be at most {MAX_BODY_BYTES} bytes")
        raw = self.rfile.read(length) if length else b""
        if not raw.strip():
            return {}, None
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}, (400, "request body must be valid JSON")
        if not isinstance(body, dict):
            return {}, (400, "request body must be a JSON object")
        return body, None

    # -- GET endpoints ----------------------------------------------------

    def _get_index(self, _query: Mapping[str, List[str]]) -> None:
        self._nonce = secrets.token_urlsafe(18)
        page = self.app.html.replace(NONCE_PLACEHOLDER, self._nonce)
        self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def _get_state(self, _query: Mapping[str, List[str]]) -> None:
        self._send_json(200, self.app.state_payload())

    def _get_events(self, query: Mapping[str, List[str]]) -> None:
        try:
            after = _int_param(query, "after", 0, minimum=0)
            limit = _int_param(query, "limit", MAX_EVENTS_PER_REQUEST, minimum=1, maximum=MAX_EVENTS_PER_REQUEST)
        except ValueError as exc:
            return self._send_json(400, {"ok": False, "error": str(exc)})
        source = (query.get("source") or ["engine"])[0]
        if source not in ("engine", "factory"):
            return self._send_json(400, {"ok": False, "error": "source must be engine or factory"})
        events = read_events_file(self.app.events_path(source), after=after, limit=limit + 1)
        has_more = len(events) > limit
        events = events[:limit]
        ids = [event.get("event_id") for event in events if isinstance(event.get("event_id"), int)]
        self._send_json(
            200,
            {
                "source": source,
                "events": [slim_event(event) for event in events],
                "after": after,
                "limit": limit,
                "next_after": max(ids) if ids else after,
                "has_more": has_more,
            },
        )

    def _get_factory(self, _query: Mapping[str, List[str]]) -> None:
        self._send_json(200, self.app.factory_payload())

    def _get_ledger(self, _query: Mapping[str, List[str]]) -> None:
        self._send_json(200, self.app.ledger_payload())

    def _get_stream(self, query: Mapping[str, List[str]]) -> None:
        app = self.app
        after: Optional[int] = None
        for candidate in (self.headers.get("Last-Event-ID"), (query.get("after") or [None])[0]):
            if candidate is None or not str(candidate).strip():
                continue
            try:
                after = max(0, int(str(candidate).strip()))
            except ValueError:
                return self._send_json(400, {"ok": False, "error": "after must be an integer"})
            break
        factory_after: Optional[int] = None
        raw_factory_after = (query.get("factory_after") or [None])[0]
        if raw_factory_after is not None and raw_factory_after.strip():
            try:
                factory_after = max(0, int(raw_factory_after.strip()))
            except ValueError:
                return self._send_json(400, {"ok": False, "error": "factory_after must be an integer"})
        if not app._enter_stream():
            return self._send_json(503, {"ok": False, "error": "too many open streams"})
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self._responded = True
            tailer = EventTailer(app.events_path("engine"), after=after or 0, from_end=after is None)
            factory_tailer = EventTailer(
                app.events_path("factory"), after=factory_after or 0, from_end=factory_after is None
            )
            state_key: Any = object()
            factory_key: Any = object()
            factory_seen = False
            chunk = "retry: 3000\n\n"
            last_beat = time.monotonic()
            first = True
            while True:
                if not first:
                    chunk += _drain(tailer, factory_tailer)
                state = load_state(app.workspace, app.state_dir)
                key = (state.get("updated_at", ""), (app.state_dir / STOP_FILE).exists()) if state else None
                if key != state_key:
                    chunk += _sse("state", app.state_payload(state))
                    state_key = key
                factory = load_factory_state(app.workspace)
                fkey = factory.get("updated_at", "") if factory else None
                if fkey != factory_key and (factory is not None or factory_seen):
                    chunk += _sse("factory", app.factory_payload(factory))
                    factory_seen = factory is not None
                factory_key = fkey
                if first:
                    chunk += _drain(tailer, factory_tailer)
                    first = False
                now = time.monotonic()
                if not chunk and now - last_beat >= HEARTBEAT_SECONDS:
                    chunk = ": heartbeat\n\n"
                if chunk:
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                    last_beat = now
                    chunk = ""
                if app.stop_event.wait(app.stream_poll_seconds):
                    break
        except (OSError, ValueError):
            pass  # client went away
        finally:
            app._leave_stream()

    # -- POST endpoints ---------------------------------------------------

    def _post_input(self, body: Mapping[str, Any]) -> None:
        text = body.get("text")
        if not isinstance(text, str):
            return self._send_json(400, {"ok": False, "error": "text must be a string"})
        if len(text) > MAX_INPUT_CHARS:
            return self._send_json(400, {"ok": False, "error": f"text must be at most {MAX_INPUT_CHARS} characters"})
        answer = text.strip()
        if not answer:
            return self._send_json(400, {"ok": False, "error": "text must not be empty"})
        if "\x00" in answer:
            return self._send_json(400, {"ok": False, "error": "text must not contain NUL characters"})
        app = self.app
        if not app.input_lock.acquire(blocking=False):
            return self._send_json(409, {"ok": False, "error": "another answer is being submitted"})
        try:
            status, payload = app.submit_input(answer)
        finally:
            app.input_lock.release()
        self._send_json(status, payload)

    def _post_stop(self, _body: Mapping[str, Any]) -> None:
        status, payload = self.app.request_stop()
        self._send_json(status, payload)


def _drain(tailer: EventTailer, factory_tailer: EventTailer) -> str:
    """SSE frames for new engine events (with ids) and factory events."""
    chunk = ""
    for event in tailer.poll(limit=MAX_EVENTS_PER_REQUEST):
        chunk += _sse("event", slim_event(event), event.get("event_id"))
    for event in factory_tailer.poll(limit=MAX_EVENTS_PER_REQUEST):
        chunk += _sse("factory_event", slim_event(event))
    return chunk


def _sse(name: str, data: Any, event_id: Any = None) -> str:
    payload = json.dumps(console_ui._jsonable(data), ensure_ascii=True, separators=(",", ":"))
    head = f"id: {event_id}\n" if isinstance(event_id, int) and not isinstance(event_id, bool) else ""
    return f"{head}event: {name}\ndata: {payload}\n\n"


def _int_param(
    query: Mapping[str, List[str]], name: str, default: int, *, minimum: int, maximum: Optional[int] = None
) -> int:
    values = query.get(name)
    if not values or not values[0].strip():
        return default
    try:
        value = int(values[0].strip())
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    value = max(minimum, value)
    return min(maximum, value) if maximum is not None else value


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class DashboardServer:
    """A running dashboard. ``url`` includes the token; call ``shutdown()`` when done."""

    def __init__(
        self,
        *,
        workspace: str,
        state_dir: Optional[str],
        host: str,
        token: str,
        allow_remote: bool,
        ledger_path: Optional[str],
    ) -> None:
        self.workspace = os.path.abspath(workspace)
        self.custom_state_dir = state_dir is not None
        self.state_dir = resolve_state_dir(self.workspace, state_dir)
        self.host = host
        self.token = token
        self.allow_remote = allow_remote
        self.ledger_path = ledger_path
        self.port = 0
        self.allowed_hosts: frozenset = frozenset()
        self.stop_event = threading.Event()
        self.input_lock = threading.Lock()
        self.stream_poll_seconds = STREAM_POLL_SECONDS
        self._streams = 0
        self._streams_lock = threading.Lock()
        html_path = _find_html()
        self.html = html_path.read_text(encoding="utf-8") if html_path else _FALLBACK_HTML
        self._httpd: Optional[_DashboardHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False

    # lifecycle

    def _start(self, port: int) -> None:
        self._httpd = _DashboardHTTPServer((self.host, port), _Handler, app=self)
        self.port = int(self._httpd.server_address[1])
        self.allowed_hosts = frozenset(
            {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}"}
        )
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.25}, name="sudarshan-dashboard", daemon=True
        )
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://{_url_host(self.host)}:{self.port}/?token={quote(self.token, safe='')}"

    def shutdown(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        self.stop_event.set()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout)
        deadline = time.monotonic() + timeout
        while self.active_streams and time.monotonic() < deadline:
            time.sleep(0.02)

    def __enter__(self) -> "DashboardServer":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.shutdown()

    @property
    def active_streams(self) -> int:
        with self._streams_lock:
            return self._streams

    def _enter_stream(self) -> bool:
        with self._streams_lock:
            if self._streams >= MAX_STREAMS:
                return False
            self._streams += 1
            return True

    def _leave_stream(self) -> None:
        with self._streams_lock:
            self._streams = max(0, self._streams - 1)

    # payloads

    def events_path(self, source: str = "engine") -> Path:
        if source == "factory":
            return factory_dir(self.workspace) / EVENTS_FILE
        return self.state_dir / EVENTS_FILE

    def state_payload(self, state: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        if state is None:
            state = load_state(self.workspace, self.state_dir)
        base = {"workspace": self.workspace, "state_dir": str(self.state_dir), "server_time": time.time()}
        if state is None:
            return dict(base, present=False)
        summary = state_summary(state)
        summary.update(base)
        summary["present"] = True
        summary["stop_requested"] = (self.state_dir / STOP_FILE).exists()
        return summary

    def factory_payload(self, factory: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        if factory is None:
            factory = load_factory_state(self.workspace)
        if factory is None:
            return {"present": False}
        payload = console_ui._jsonable(_bounded(redact_obj(factory)))
        payload["present"] = True
        return payload

    def resolved_ledger_path(self) -> Optional[str]:
        if self.ledger_path:
            return self.ledger_path
        config = console_ui._read_json_file(self.state_dir / "run_config.json") or {}
        engine = config.get("engine") if isinstance(config.get("engine"), dict) else {}
        for value in (engine.get("ledger"), engine.get("ledger_path"), config.get("ledger_path")):
            if isinstance(value, str) and value.strip():
                return value
        return None

    def ledger_payload(self) -> Dict[str, Any]:
        path = self.resolved_ledger_path()
        summary = load_ledger_summary(path) if path else None
        if summary is None:
            return {"present": False}
        payload = console_ui._jsonable(redact_obj(summary))
        payload["present"] = True
        payload["path"] = str(path)
        return payload

    # actions

    def submit_input(self, answer: str) -> Tuple[int, Dict[str, Any]]:
        factory = load_factory_state(self.workspace)
        if factory is not None and factory.get("status") == "WAITING_HUMAN":
            path = write_inbox_message(self.workspace, {"type": "answer", "text": answer})
            return 200, {"ok": True, "route": "factory", "output": f"Answer queued for the factory controller ({path.name})."}
        state = load_state(self.workspace, self.state_dir)
        if state is None:
            return 409, {"ok": False, "route": "engine", "output": "No build state found in this workspace."}
        if state.get("status") != "WAITING_HUMAN":
            status = redact(str(state.get("status")))
            return 409, {"ok": False, "route": "engine", "output": f"The build is not waiting for input (status {status})."}
        cwd = _cli_directory()
        if cwd is None:
            return 500, {"ok": False, "route": "engine", "output": "The sudarshan_cli module was not found."}
        argv = [sys.executable, "-m", "sudarshan_cli", "input", "--workspace", self.workspace, "--value", answer]
        if self.custom_state_dir:
            argv += ["--state-dir", str(self.state_dir)]
        try:
            code, output = _run_subprocess(argv, cwd=cwd, timeout=CLI_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return 504, {"ok": False, "route": "engine", "output": f"sudarshan input timed out after {CLI_TIMEOUT_SECONDS:.0f}s."}
        except OSError as exc:
            return 500, {"ok": False, "route": "engine", "output": f"Could not run sudarshan input: {exc}"}
        output = _bound_text(redact(output.strip()), OUTPUT_CHARS)
        return (200 if code == 0 else 409), {"ok": code == 0, "route": "engine", "output": output}

    def request_stop(self) -> Tuple[int, Dict[str, Any]]:
        factory = load_factory_state(self.workspace)
        if factory is not None and factory.get("status") in FACTORY_STOPPABLE:
            path = write_inbox_message(self.workspace, {"type": "stop"})
            return 200, {"ok": True, "route": "factory", "output": f"Stop queued for the factory controller ({path.name})."}
        state = load_state(self.workspace, self.state_dir)
        if state is None:
            return 409, {"ok": False, "route": "engine", "output": "No build state found in this workspace."}
        status = state.get("status")
        if status not in ENGINE_STOPPABLE:
            return 409, {"ok": False, "route": "engine", "output": f"The build is not running (status {redact(str(status))})."}
        stop_path = self.state_dir / STOP_FILE
        _write_json_atomic(stop_path, {"requested_at": _iso_now(), "source": "dashboard"})
        return 200, {
            "ok": True,
            "route": "engine",
            "output": "Stop requested. The engine pauses before its next model call.",
        }


def serve(
    workspace: str,
    *,
    state_dir: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 0,
    token: Optional[str] = None,
    open_browser: bool = False,
    ledger_path: Optional[str] = None,
    allow_remote: bool = False,
) -> DashboardServer:
    """Start the dashboard in a background thread and return the running server."""
    host = (host or "127.0.0.1").strip()
    bind_host = host.strip("[]")
    if not allow_remote and not _is_loopback(bind_host):
        raise ValueError(f"refusing non-loopback host {host!r} without allow_remote")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port must be an integer between 0 and 65535")
    root = os.path.abspath(os.fspath(workspace))
    if os.path.exists(root) and not os.path.isdir(root):
        raise ValueError(f"workspace is not a directory: {root}")
    if token is None:
        token = secrets.token_urlsafe(24)
    if not isinstance(token, str) or not token or any(ch.isspace() or not ch.isprintable() or ord(ch) > 126 for ch in token):
        raise ValueError("token must be a non-empty printable ASCII string without spaces")
    server = DashboardServer(
        workspace=root,
        state_dir=os.fspath(state_dir) if state_dir is not None else None,
        host=bind_host,
        token=token,
        allow_remote=allow_remote,
        ledger_path=os.fspath(ledger_path) if ledger_path is not None else None,
    )
    server._start(port)
    if open_browser:
        try:
            import webbrowser

            webbrowser.open(server.url)
        except Exception:
            pass
    return server


def _wait_forever() -> None:
    while True:
        time.sleep(1.0)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m dashboard", description="Serve the local Sudarshan build dashboard"
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--state-dir")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow a non-loopback host. Traffic is plain HTTP; anyone with the URL can control the build.",
    )
    parser.add_argument("--open", action="store_true", dest="open_browser", help="Open the page in a browser")
    parser.add_argument("--ledger", help="Spend ledger file to show in the budget panel")
    args = parser.parse_args(argv)
    if not args.allow_remote and not _is_loopback(args.host):
        print(
            f"ERROR: refusing to listen on non-loopback host {args.host!r}; "
            "pass --allow-remote to expose the dashboard beyond this machine",
            file=sys.stderr,
        )
        return 2
    try:
        server = serve(
            args.workspace,
            state_dir=args.state_dir,
            host=args.host,
            port=args.port,
            open_browser=args.open_browser,
            ledger_path=args.ledger,
            allow_remote=args.allow_remote,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"Sudarshan dashboard: {server.url}", flush=True)
    if args.allow_remote and not _is_loopback(args.host):
        print("WARNING: the dashboard is reachable from the network over plain HTTP.", file=sys.stderr)
    print("Press Ctrl-C to stop.", file=sys.stderr, flush=True)
    try:
        _wait_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


__all__ = ["DashboardServer", "main", "serve", "slim_event", "state_summary", "write_inbox_message"]


if __name__ == "__main__":
    raise SystemExit(main())
