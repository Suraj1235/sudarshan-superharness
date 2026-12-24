"""Local HTTP servers for provider tests. Nothing here contacts the internet."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional


class Reply:
    """One scripted HTTP response."""

    def __init__(
        self,
        status: int = 200,
        body: object = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        raw: Optional[bytes] = None,
        delay: float = 0.0,
        content_length: Optional[int] = None,
        status_line: Optional[bytes] = None,
    ) -> None:
        self.status = status
        self.body = body
        self.headers = dict(headers or {})
        self.raw = raw
        self.delay = delay
        self.content_length = content_length  # declare more bytes than sent to simulate a cut body
        self.status_line = status_line  # send this instead of a valid HTTP response

    def payload(self) -> bytes:
        if self.raw is not None:
            return self.raw
        return json.dumps(self.body if self.body is not None else {}).encode("utf-8")


class LocalServer:
    """Replay scripted replies on 127.0.0.1 and record every request received."""

    def __init__(self) -> None:
        self.replies: List[Reply] = []
        self.requests: List[Dict[str, object]] = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:
                owner._handle(self)

            do_GET = do_POST

            def log_message(self, *_args: object) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def reply(self, status: int = 200, body: object = None, headers=None, **options) -> "LocalServer":
        self.replies.append(Reply(status, body, headers, **options))
        return self

    def reset(self) -> None:
        with self._lock:
            self.replies = []
            self.requests = []

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        record = {
            "method": handler.command,
            "path": handler.path,
            "headers": {key.lower(): value for key, value in handler.headers.items()},
            "raw_body": raw,
            "body": parsed,
        }
        with self._lock:
            self.requests.append(record)
            reply = self.replies.pop(0) if self.replies else Reply(500, {"error": {"message": "no reply"}})
        if reply.delay:
            time.sleep(reply.delay)
        try:
            if reply.status_line is not None:
                handler.wfile.write(reply.status_line)
                handler.wfile.flush()
                return
            payload = reply.payload()
            handler.send_response(reply.status)
            names = {key.lower() for key in reply.headers}
            for key, value in reply.headers.items():
                handler.send_header(key, value)
            if "content-type" not in names:
                handler.send_header("Content-Type", "application/json")
            declared = reply.content_length if reply.content_length is not None else len(payload)
            handler.send_header("Content-Length", str(declared))
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
