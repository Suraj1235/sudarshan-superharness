import contextlib
import http.client
import importlib.util
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import dashboard


ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
FAKE_BEARER = "Zx9" * 8
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

PLAN = [
    {"id": "T1", "description": "Implement calculator", "status": "done", "depends_on": []},
    {"id": "T2", "description": "Test calculator", "status": "in_progress", "depends_on": ["T1"]},
]


def engine_state(status="RUNNING", **extra):
    state = {
        "schema_version": 1, "engine_id": "engine_b4d1070fe6734f21",
        "created_at": "2026-12-24T16:33:23+00:00", "updated_at": "2026-12-24T16:40:00+00:00",
        "status": status, "directive": "# Demo Build Specification\n\nBuild a calculator.", "model": "demo",
        "step": 4, "event_count": 0, "plan": PLAN, "verification_commands": [],
        "required_verification_commands": [], "usage": {"input_tokens": 40, "output_tokens": 20, "cost_usd": 0.5},
        "retry": {"consecutive_retries": 0, "total_retries": 0, "next_retry_at": None, "last_error": None},
        "human_request": None, "completion": None, "last_error": None,
        "recent_events": [{"event_id": 1, "kind": "model_action"}],
        "limits": {"max_steps": 200, "max_cost_usd": 60.0, "max_input_tokens": None, "max_output_tokens": None},
    }
    state.update(extra)
    return state


def factory_state(status="RUNNING", **extra):
    state = {
        "schema_version": 1, "run_id": "factory_ab12cd34", "status": status, "phase": "phase_2_execution",
        "phase_history": [{"phase": "phase_0_research", "started_at": "2026-12-24T14:00:00+00:00", "ended_at": None}],
        "gates": {"0": {"passed": True, "exit_code": 0, "checked_at": "2026-12-24T14:21:00+00:00", "checks": []}},
        "agents": [{"agent_id": "a7", "role": "grunt", "task": "N3 build search page", "status": "running",
                    "started_at": "2026-12-24T15:06:00+00:00", "ended_at": None, "cost_usd": 0.12, "steps": 9,
                    "state_dir": ".sudarshan/agents/a7"}],
        "signals": [{"at": "2026-12-24T15:31:00+00:00", "signal": "HAAS_REQUEST", "source": "taskmanager",
                     "handler": "spawn_observer", "detail": "..."}],
        "strikes": {"by_worker": {"N3": 1}, "staff_interventions": 0, "pm_rejections": 0},
        "human_request": None,
        "budget": {"cap_usd": 60.0, "spent_usd": 3.2, "by_phase": {"phase_0_research": 1.1}},
        "updated_at": "2026-12-24T15:31:00+00:00",
    }
    state.update(extra)
    return state


def event(event_id, **extra):
    data = {"event_id": event_id, "timestamp": "2026-12-24T16:00:00+00:00", "step": event_id,
            "kind": "model_action", "action": {"action": "list_files", "path": "."},
            "observation": {"ok": True, "result": {"files": []}}}
    data.update(extra)
    return data


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    # Windows refuses to replace a file while the server is reading it; retry like the engine does.
    for attempt in range(100):
        try:
            os.replace(str(tmp), str(path))
            return
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.01)


class DashboardTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = self.tmp.name
        self.state_dir = Path(self.workspace, ".sudarshan")
        self.factory_dir = self.state_dir / "factory"

    def start(self, **kwargs):
        server = dashboard.serve(self.workspace, **kwargs)
        self.addCleanup(server.shutdown)
        server.stream_poll_seconds = 0.05
        return server

    def write_state(self, state):
        write_json(self.state_dir / "engine_state.json", state)

    def write_events(self, events, path=None):
        path = Path(path or self.state_dir / "events.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            for item in events:
                handle.write(json.dumps(item, separators=(",", ":")) + "\n")

    def request(self, server, method, path, *, token=True, headers=None, body=None, host=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", host or f"127.0.0.1:{server.port}")
            all_headers = dict(headers or {})
            if token is True:
                all_headers.setdefault("X-Sudarshan-Token", server.token)
            elif isinstance(token, str):
                all_headers["X-Sudarshan-Token"] = token
            payload = None
            if body is not None:
                payload = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
                all_headers.setdefault("Content-Length", str(len(payload)))
            for name, value in all_headers.items():
                connection.putheader(name, value)
            connection.endheaders(payload)
            response = connection.getresponse()
            data = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, data
        finally:
            connection.close()

    def get_json(self, server, path, **kwargs):
        status, headers, data = self.request(server, "GET", path, **kwargs)
        return status, json.loads(data.decode("utf-8"))

    def post(self, server, path, body, *, content_type="application/json", **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        if content_type is not None:
            headers["Content-Type"] = content_type
        status, response_headers, data = self.request(server, "POST", path, headers=headers, body=body, **kwargs)
        return status, (json.loads(data.decode("utf-8")) if data else {})


class AuthAndHeaderTests(DashboardTestCase):
    def test_requests_without_a_valid_token_or_host_are_refused(self):
        self.write_state(engine_state())
        server = self.start()
        self.assertEqual(self.request(server, "GET", "/api/state", token=None)[0], 403)
        self.assertEqual(self.request(server, "GET", "/api/state?token=wrong", token=None)[0], 403)
        self.assertEqual(self.request(server, "GET", "/api/state", token="wrong")[0], 403)
        self.assertEqual(self.request(server, "GET", "/", token=None)[0], 403)
        self.assertEqual(self.request(server, "GET", "/nope", token=None)[0], 403)
        for host in ("evil.example", f"evil.example:{server.port}", "127.0.0.1:1", f"127.0.0.1.nip.io:{server.port}"):
            self.assertEqual(self.request(server, "GET", "/api/state", host=host)[0], 403, host)
        self.assertEqual(self.request(server, "GET", f"/api/state?token={server.token}", token=None)[0], 200)
        for host in (f"localhost:{server.port}", f"[::1]:{server.port}", f"LOCALHOST:{server.port}"):
            self.assertEqual(self.request(server, "GET", "/api/state", host=host)[0], 200, host)
        self.assertEqual(self.request(server, "GET", "/nope")[0], 404)
        self.assertEqual(self.request(server, "PUT", "/api/state")[0], 405)
        self.assertEqual(self.request(server, "OPTIONS", "/api/input", token=None)[0], 403)
        self.assertTrue(server.url.startswith(f"http://127.0.0.1:{server.port}/?token="))
        self.assertIn(server.token, server.url)
        self.assertGreaterEqual(len(server.token), 32)

    def test_security_headers_on_every_response(self):
        server = self.start()
        responses = [
            self.request(server, "GET", "/api/state"),
            self.request(server, "GET", "/api/state", token=None),
            self.request(server, "GET", "/missing"),
            self.request(server, "GET", "/api/state", host="evil.example"),
            self.request(server, "GET", f"/?token={server.token}", token=None),
        ]
        for status, headers, _body in responses:
            for name, value in SECURITY_HEADERS.items():
                self.assertEqual(headers.get(name.lower()), value, (status, name))
            csp = headers.get("content-security-policy", "")
            self.assertIn("default-src 'none'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertNotIn("http", csp)

    def test_page_uses_a_fresh_nonce_matching_its_csp(self):
        server = self.start()
        status, headers, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/html"))
        page = body.decode("utf-8")
        nonce = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", headers["content-security-policy"]).group(1)
        self.assertIn(f"style-src 'nonce-{nonce}'", headers["content-security-policy"])
        self.assertIn("connect-src 'self'", headers["content-security-policy"])
        self.assertIn(f'<script nonce="{nonce}">', page)
        self.assertIn(f'<style nonce="{nonce}">', page)
        self.assertNotIn(dashboard.NONCE_PLACEHOLDER, page)
        _status, second, _body = self.request(server, "GET", "/")
        self.assertNotIn(nonce, second["content-security-policy"])

    def test_serve_validates_arguments(self):
        with self.assertRaises(ValueError):
            dashboard.serve(self.workspace, host="0.0.0.0")
        with self.assertRaises(ValueError):
            dashboard.serve(self.workspace, token="has space")
        with self.assertRaises(ValueError):
            dashboard.serve(self.workspace, port=70000)
        not_a_dir = Path(self.workspace, "file.txt")
        not_a_dir.write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            dashboard.serve(str(not_a_dir))
        server = self.start(token="fixed-token-value")
        self.assertEqual(server.token, "fixed-token-value")
        self.assertEqual(self.request(server, "GET", "/api/state")[0], 200)


class GetEndpointTests(DashboardTestCase):
    def test_state_endpoint_shape(self):
        server = self.start()
        status, payload = self.get_json(server, "/api/state")
        self.assertEqual(status, 200)
        self.assertFalse(payload["present"])
        self.assertEqual(payload["workspace"], os.path.abspath(self.workspace))
        long_directive = "x" * 3000
        self.write_state(engine_state(directive=long_directive, last_error=f"Authorization: Bearer {FAKE_BEARER}",
                                      completion={"summary": "done", "verification": [
                                          {"argv": ["python"], "returncode": 0, "stdout": "y" * 20000}]}))
        status, payload = self.get_json(server, "/api/state")
        self.assertTrue(payload["present"])
        for key in ("status", "step", "plan", "usage", "limits", "model", "created_at", "updated_at",
                    "server_time", "workspace", "state_dir", "stop_requested"):
            self.assertIn(key, payload)
        self.assertNotIn("recent_events", payload)
        self.assertEqual(len(payload["directive"]), 2000)
        self.assertTrue(payload["directive_truncated"])
        self.assertNotIn(FAKE_BEARER, json.dumps(payload))
        self.assertLess(len(payload["completion"]["verification"][0]["stdout"]), 4200)
        self.assertFalse(payload["stop_requested"])

    def test_events_endpoint_shape_paging_and_slimming(self):
        self.write_state(engine_state())
        events = [event(i) for i in range(1, 601)]
        events[0] = event(1, action={"action": "write_file", "path": "a.py", "content": "FILE BODY"},
                          observation={"ok": True, "result": {"path": "a.py"}})
        events[1] = event(2, action={"action": "read_file", "path": "a.py"},
                          observation={"ok": True, "result": {"path": "a.py", "content": "FILE BODY"}})
        self.write_events(events)
        server = self.start()
        status, payload = self.get_json(server, "/api/events")
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"source", "events", "after", "limit", "next_after", "has_more"})
        self.assertEqual(len(payload["events"]), 500)
        self.assertTrue(payload["has_more"])
        self.assertEqual(payload["next_after"], 500)
        self.assertNotIn("FILE BODY", json.dumps(payload["events"][:2]))
        self.assertEqual(payload["events"][0]["action"]["content_chars"], 9)
        self.assertEqual(payload["events"][1]["observation"]["result"]["content_chars"], 9)
        status, payload = self.get_json(server, "/api/events?after=500&limit=9999")
        self.assertEqual([item["event_id"] for item in payload["events"]], list(range(501, 601)))
        self.assertFalse(payload["has_more"])
        self.assertEqual(payload["limit"], 500)
        status, payload = self.get_json(server, "/api/events?after=10&limit=3")
        self.assertEqual([item["event_id"] for item in payload["events"]], [11, 12, 13])
        self.assertEqual(self.get_json(server, "/api/events?after=abc")[0], 400)
        self.assertEqual(self.get_json(server, "/api/events?source=other")[0], 400)
        self.write_events([{"event_id": 1, "kind": "phase_started", "phase": "phase_0_research", "detail": {}}],
                          self.factory_dir / "events.jsonl")
        status, payload = self.get_json(server, "/api/events?source=factory")
        self.assertEqual(payload["source"], "factory")
        self.assertEqual(payload["events"][0]["kind"], "phase_started")

    def test_factory_and_ledger_endpoints(self):
        server = self.start()
        self.assertEqual(self.get_json(server, "/api/factory"), (200, {"present": False}))
        self.assertEqual(self.get_json(server, "/api/ledger"), (200, {"present": False}))
        write_json(self.factory_dir / "controller_state.json", factory_state())
        status, payload = self.get_json(server, "/api/factory")
        self.assertTrue(payload["present"])
        for key in ("run_id", "status", "phase", "phase_history", "gates", "agents", "signals", "strikes", "budget"):
            self.assertIn(key, payload)
        ledger = Path(self.workspace, "ledger.json")
        write_json(ledger, {"cap_usd": 100.0, "spent_usd": 12.5, "reserved_usd": 0.5})
        with mock.patch.dict(sys.modules, {"spend_ledger": None}):
            explicit = self.start(ledger_path=str(ledger))
            status, payload = self.get_json(explicit, "/api/ledger")
            self.assertTrue(payload["present"])
            self.assertEqual(payload["spent_usd"], 12.5)
            self.assertEqual(payload["remaining_usd"], 87.0)
            self.assertEqual(payload["path"], str(ledger))
            write_json(self.state_dir / "run_config.json", {"engine": {"ledger": str(ledger)}})
            status, payload = self.get_json(server, "/api/ledger")
            self.assertTrue(payload["present"])
            self.assertEqual(payload["cap_usd"], 100.0)


class StreamTests(DashboardTestCase):
    def open_stream(self, server, path):
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        self.addCleanup(sock.close)
        request = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
                   f"X-Sudarshan-Token: {server.token}\r\nAccept: text/event-stream\r\n\r\n")
        sock.sendall(request.encode("ascii"))
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buffer += chunk
        head, _, rest = buffer.partition(b"\r\n\r\n")
        return sock, head.decode("latin-1"), [rest]

    def read_message(self, sock, pending, *, contains=None, deadline=5.0):
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            data = pending[0]
            while b"\n\n" in data:
                message, _, data = data.partition(b"\n\n")
                pending[0] = data
                text = message.decode("utf-8")
                if contains is None or contains in text:
                    return text
            chunk = sock.recv(65536)
            if not chunk:
                return None
            pending[0] += chunk
        self.fail(f"no SSE message containing {contains!r}")

    def test_stream_first_chunk_live_events_and_clean_shutdown(self):
        self.write_state(engine_state())
        self.write_events([event(1), event(2)])
        server = self.start()
        sock, head, pending = self.open_stream(server, "/api/stream")
        self.assertIn(" 200 ", head.splitlines()[0])
        self.assertIn("text/event-stream", head)
        self.assertIn("Cache-Control: no-store", head)
        self.assertEqual(self.read_message(sock, pending), "retry: 3000")
        first_state = self.read_message(sock, pending)
        self.assertTrue(first_state.startswith("event: state\ndata: "), first_state)
        payload = json.loads(first_state.split("data: ", 1)[1])
        self.assertEqual(payload["status"], "RUNNING")
        self.assertNotIn("recent_events", payload)

        self.write_events([event(3, kind="provider_retry", observation={"status_code": 429, "wait_seconds": 1})])
        message = self.read_message(sock, pending, contains="event: event")
        self.assertTrue(message.startswith("id: 3\nevent: event\ndata: "), message)
        self.assertEqual(json.loads(message.split("data: ", 1)[1])["kind"], "provider_retry")

        self.write_state(engine_state(status="COMPLETED", updated_at="2026-12-24T17:00:00+00:00"))
        message = self.read_message(sock, pending, contains="event: state")
        self.assertIn('"status":"COMPLETED"', message)

        (self.state_dir / "STOP").write_text("{}", encoding="utf-8")
        message = self.read_message(sock, pending, contains="event: state")
        self.assertIn('"stop_requested":true', message)

        write_json(self.factory_dir / "controller_state.json", factory_state())
        message = self.read_message(sock, pending, contains="event: factory")
        self.assertIn('"run_id":"factory_ab12cd34"', message)
        self.write_events([{"event_id": 1, "kind": "gate_checked", "detail": {"gate": "0", "passed": True}}],
                          self.factory_dir / "events.jsonl")
        message = self.read_message(sock, pending, contains="event: factory_event")
        self.assertIn('"gate_checked"', message)
        self.assertEqual(server.active_streams, 1)

        started = time.monotonic()
        server.shutdown()
        sock.settimeout(5)
        remainder = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            remainder += chunk
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(server.active_streams, 0)

    def test_stream_resumes_after_last_event_id(self):
        self.write_state(engine_state())
        self.write_events([event(1), event(2), event(3)])
        server = self.start()
        sock, _head, pending = self.open_stream(server, "/api/stream?after=1")
        first = self.read_message(sock, pending, contains="event: event")
        self.assertTrue(first.startswith("id: 2\n"), first)
        second = self.read_message(sock, pending, contains="event: event")
        self.assertTrue(second.startswith("id: 3\n"), second)
        self.assertEqual(self.request(server, "GET", "/api/stream?after=x")[0], 400)

    def test_heartbeat_comment_is_sent_when_idle(self):
        self.write_state(engine_state())
        server = self.start()
        with mock.patch.object(dashboard, "HEARTBEAT_SECONDS", 0.1):
            sock, _head, pending = self.open_stream(server, "/api/stream")
            self.assertEqual(self.read_message(sock, pending, contains=": heartbeat"), ": heartbeat")


class PostEndpointTests(DashboardTestCase):
    def test_input_routes_to_factory_inbox_when_the_controller_waits(self):
        self.write_state(engine_state(status="WAITING_HUMAN", human_request={"question": "engine?"}))
        write_json(self.factory_dir / "controller_state.json",
                   factory_state(status="WAITING_HUMAN", human_request={"question": "DB?", "asked_by": "pm"}))
        server = self.start()
        with mock.patch.object(dashboard, "_run_subprocess", side_effect=AssertionError("CLI must not run")):
            status, payload = self.post(server, "/api/input", {"text": "  Use Postgres  "})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["route"], "factory")
        files = sorted(os.listdir(self.factory_dir / "inbox"))
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], r"^\d{13}-[0-9a-f]{8}\.json$")
        message = json.loads((self.factory_dir / "inbox" / files[0]).read_text(encoding="utf-8"))
        self.assertEqual(message, {"type": "answer", "text": "Use Postgres"})

    def test_input_runs_the_cli_for_a_waiting_engine(self):
        self.write_state(engine_state(status="WAITING_HUMAN", human_request={"question": "DB?"}))
        server = self.start()
        calls = []

        def runner(argv, *, cwd, timeout):
            calls.append((list(argv), cwd, timeout))
            return 0, "Human input recorded. Run `sudarshan resume` to continue.\n"

        with mock.patch.object(dashboard, "_run_subprocess", runner):
            status, payload = self.post(server, "/api/input", {"text": "Use SQLite"})
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "route": "engine",
                                   "output": "Human input recorded. Run `sudarshan resume` to continue."})
        argv, cwd, timeout = calls[0]
        self.assertEqual(argv, [sys.executable, "-m", "sudarshan_cli", "input", "--workspace",
                                os.path.abspath(self.workspace), "--value", "Use SQLite"])
        expected_cwd = os.path.dirname(os.path.abspath(importlib.util.find_spec("sudarshan_cli").origin))
        self.assertEqual(cwd, expected_cwd)
        self.assertEqual(timeout, 60.0)

        def failing(argv, *, cwd, timeout):
            return 2, f"ERROR: engine is not waiting (Authorization: Bearer {FAKE_BEARER})\n" + "z" * 9000

        with mock.patch.object(dashboard, "_run_subprocess", failing):
            status, payload = self.post(server, "/api/input", {"text": "again"})
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["route"], "engine")
        self.assertNotIn(FAKE_BEARER, payload["output"])
        self.assertLess(len(payload["output"]), 4200)

        def slow(argv, *, cwd, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        with mock.patch.object(dashboard, "_run_subprocess", slow):
            status, payload = self.post(server, "/api/input", {"text": "again"})
        self.assertEqual(status, 504)
        self.assertFalse(payload["ok"])

    def test_input_with_custom_state_dir_passes_it_to_the_cli(self):
        custom = Path(self.workspace, "runs", "one")
        write_json(custom / "engine_state.json", engine_state(status="WAITING_HUMAN"))
        server = self.start(state_dir=str(custom))
        calls = []
        with mock.patch.object(dashboard, "_run_subprocess",
                               lambda argv, *, cwd, timeout: (calls.append(argv), (0, "ok"))[1]):
            status, _payload = self.post(server, "/api/input", {"text": "yes"})
        self.assertEqual(status, 200)
        self.assertEqual(calls[0][-2:], ["--state-dir", str(custom)])

    def test_input_refused_when_nothing_is_waiting(self):
        server = self.start()
        with mock.patch.object(dashboard, "_run_subprocess", side_effect=AssertionError("CLI must not run")):
            self.assertEqual(self.post(server, "/api/input", {"text": "hi"})[0], 409)
            self.write_state(engine_state(status="RUNNING"))
            status, payload = self.post(server, "/api/input", {"text": "hi"})
        self.assertEqual(status, 409)
        self.assertIn("not waiting", payload["output"])

    def test_input_validation(self):
        write_json(self.factory_dir / "controller_state.json", factory_state(status="WAITING_HUMAN"))
        server = self.start()
        for body in ({"text": ""}, {"text": "   "}, {"text": "x" * 8001}, {}, {"text": 5}, [1, 2],
                     {"text": "a\x00b"}, "not json", '"just a string"'):
            status, payload = self.post(server, "/api/input", body)
            self.assertEqual(status, 400, body if not isinstance(body, dict) or len(str(body)) < 80 else "long")
            self.assertFalse(payload["ok"])
        self.assertEqual(self.post(server, "/api/input", b"x" * (70 * 1024))[0], 413)
        self.assertFalse((self.factory_dir / "inbox").exists())
        status, payload = self.post(server, "/api/input", {"text": "y" * 8000})
        self.assertEqual(status, 200)

    def test_post_requires_json_content_type_header_token_and_same_origin(self):
        self.write_state(engine_state(status="RUNNING"))
        server = self.start()
        origin = f"http://127.0.0.1:{server.port}"
        refused = [
            dict(content_type="text/plain"),
            dict(content_type=None),
            dict(content_type="application/x-www-form-urlencoded"),
            dict(headers={"Origin": "http://evil.example"}),
            dict(headers={"Origin": "null"}),
            dict(headers={"Origin": f"http://localhost:{server.port}"}),
            dict(token=None),
            dict(token="wrong"),
        ]
        for options in refused:
            status, payload = self.post(server, "/api/stop", {}, **options)
            self.assertEqual(status, 403, options)
        query_only = self.request(server, "POST", f"/api/stop?token={server.token}", token=None,
                                  headers={"Content-Type": "application/json"}, body={})
        self.assertEqual(query_only[0], 403)
        self.assertFalse((self.state_dir / "STOP").exists())
        status, payload = self.post(server, "/api/stop", {}, headers={"Origin": origin},
                                    content_type="application/json; charset=utf-8")
        self.assertEqual(status, 200, payload)

    def test_stop_writes_engine_stop_file_or_factory_inbox(self):
        server = self.start()
        self.assertEqual(self.post(server, "/api/stop", {})[0], 409)
        self.write_state(engine_state(status="COMPLETED"))
        self.assertEqual(self.post(server, "/api/stop", {})[0], 409)
        self.assertFalse((self.state_dir / "STOP").exists())
        self.write_state(engine_state(status="RUNNING"))
        status, payload = self.post(server, "/api/stop", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["route"], "engine")
        stop = json.loads((self.state_dir / "STOP").read_text(encoding="utf-8"))
        self.assertEqual(stop["source"], "dashboard")
        self.assertIn("requested_at", stop)
        self.assertTrue(self.get_json(server, "/api/state")[1]["stop_requested"])

        write_json(self.factory_dir / "controller_state.json", factory_state(status="RUNNING"))
        status, payload = self.post(server, "/api/stop", {})
        self.assertEqual((status, payload["route"]), (200, "factory"))
        files = os.listdir(self.factory_dir / "inbox")
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads((self.factory_dir / "inbox" / files[0]).read_text(encoding="utf-8")),
                         {"type": "stop"})


class MainTests(unittest.TestCase):
    def test_main_refuses_non_loopback_hosts(self):
        with tempfile.TemporaryDirectory() as workspace:
            for host in ("0.0.0.0", "192.168.1.10", "example.com", "::"):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), mock.patch.object(dashboard, "serve") as serve:
                    code = dashboard.main(["--workspace", workspace, "--host", host])
                self.assertEqual(code, 2, host)
                self.assertIn("--allow-remote", stderr.getvalue())
                serve.assert_not_called()

    def test_main_prints_the_url_and_serves_until_interrupted(self):
        with tempfile.TemporaryDirectory() as workspace:
            stdout, stderr = io.StringIO(), io.StringIO()
            started = []

            def interrupt():
                started.append(True)
                raise KeyboardInterrupt

            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                    mock.patch.object(dashboard, "_wait_forever", interrupt):
                code = dashboard.main(["--workspace", workspace, "--port", "0"])
            self.assertEqual(code, 0)
            self.assertEqual(started, [True])
            self.assertRegex(stdout.getvalue(), r"http://127\.0\.0\.1:\d+/\?token=[A-Za-z0-9_-]{32}")

    def test_module_runs_as_a_script(self):
        result = subprocess.run([sys.executable, "-m", "dashboard", "--workspace", ".", "--host", "0.0.0.0"],
                                cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)
        self.assertIn("non-loopback", result.stderr)


class HtmlTests(unittest.TestCase):
    def setUp(self):
        self.page = HTML_PATH.read_text(encoding="utf-8")

    def test_page_has_no_external_urls_or_requests(self):
        self.assertIsNone(re.search(r"(?:src|href|action)\s*=\s*[\"']?\s*(?:https?:)?//", self.page, re.I))
        self.assertNotIn("http://", self.page)
        self.assertNotIn("https://", self.page)
        self.assertIsNone(re.search(r"\b(?:fetch|EventSource)\(\s*['\"](?!/)", self.page))
        self.assertIsNone(re.search(r"@import|url\(", self.page))
        self.assertIsNone(re.search(r"<(?:link|script|img|iframe)[^>]+(?:src|href)=\"(?!data:)", self.page))

    def test_page_builds_dom_without_html_injection(self):
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            self.assertNotIn(forbidden, self.page)
        self.assertGreaterEqual(self.page.count("textContent"), 10)
        self.assertEqual(self.page.count(dashboard.NONCE_PLACEHOLDER), 2)
        self.assertNotIn("style=", self.page)
        self.assertIsNone(re.search(r"\son[a-z]+=", self.page))

    def test_page_is_accessible_and_responsive(self):
        self.assertIn('<html lang="en">', self.page)
        self.assertIn('name="viewport"', self.page)
        self.assertIn("prefers-color-scheme: dark", self.page)
        self.assertIn("max-width: 560px", self.page)
        self.assertIn(":focus-visible", self.page)
        self.assertRegex(self.page, r'<ol id="feed"[^>]*aria-live="polite"')
        for control in ("human-answer", "feed-filter", "feed-autoscroll", "feed-errors"):
            self.assertRegex(self.page, rf'(<label for="{control}"|<label[^>]*>\s*<input[^>]*id="{control}")')
        self.assertIn('maxlength="8000"', self.page)
        self.assertIn("X-Sudarshan-Token", self.page)
        self.assertIn("new EventSource", self.page)
        self.assertIn("startPolling", self.page)
        for section in ("human-section", "budget-title", "plan-title", "verify-title", "feed-title",
                        "factory-section", "gates-body", "agents-body", "factory-signals", "factory-strikes",
                        "stop-confirm"):
            self.assertIn(section, self.page)


if __name__ == "__main__":
    unittest.main()
