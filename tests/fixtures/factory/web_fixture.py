"""Local HTTP server for the factory tests: a fake SearXNG JSON API and source pages.

``/search?format=json`` returns ten results pointing at ``/doc/<n>``,
``/doc/<n>`` and ``/cities.html`` serve small HTML pages, and ``/robots.txt``
allows everything. Nothing here touches the internet.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import List
from urllib.parse import urlsplit

from scripted_roles import cities_page


class WebFixture:
    def __init__(self) -> None:
        self.requests: List[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                owner.requests.append(self.path)
                path = urlsplit(self.path).path
                if path == "/search":
                    body = json.dumps({"results": [
                        {"title": f"Reference {i}", "url": f"{owner.origin}/doc/{i}",
                         "content": f"haversine reference {i}", "engine": "fixture"} for i in range(1, 11)],
                        "unresponsive_engines": []}).encode()
                    self._send(200, "application/json", body)
                elif path == "/robots.txt":
                    self._send(200, "text/plain", b"User-agent: *\nAllow: /\n")
                elif path.startswith("/doc/"):
                    number = path.rsplit("/", 1)[-1]
                    self._send(200, "text/html", f"<html><head><title>Reference {number}</title></head><body>"
                               f"<p>Haversine reference {number}: mean Earth radius 6371.0088 km.</p></body></html>".encode())
                elif path == "/cities.html":
                    self._send(200, "text/html", cities_page().encode())
                else:
                    self._send(404, "text/plain", b"not found")

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
