#!/usr/bin/env python3
"""Tests for the evidence gate (python -m evidence_check)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

from engine_plugins import ToolContext  # noqa: E402
from evidence_check import check_evidence, load_records, main, normalize_url  # noqa: E402
from web_tools import FetchUrlTool  # noqa: E402


class EvidenceTestCase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = self._temp.name
        self.state_dir = os.path.join(self.root, "ws", ".sudarshan")
        os.makedirs(self.state_dir)
        self.log_path = os.path.join(self.state_dir, "fetch_log.jsonl")

    def tearDown(self):
        self._temp.cleanup()

    def add_fetch(self, url, *, final_url=None, ok=True, text=None, title=None, state_dir=None):
        state_dir = state_dir or self.state_dir
        sha256 = None
        if text is not None:
            sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
            cache = os.path.join(state_dir, "fetch_cache")
            os.makedirs(cache, exist_ok=True)
            with open(os.path.join(cache, f"{sha256}.txt"), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        entry = {
            "url": url,
            "final_url": final_url or url,
            "status": 200 if ok else 404,
            "ok": ok,
            "content_type": "text/html",
            "sha256": sha256,
            "chars": len(text or ""),
            "title": title,
            "fetched_at": "2026-12-24T00:00:00+00:00",
            "step": 1,
        }
        if not ok:
            entry["error"] = "HTTP 404"
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, "fetch_log.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def write_data(self, name, value):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(value, str):
                handle.write(value)
            else:
                json.dump(value, handle)
        return path

    def by_name(self, report):
        return {item["name"]: item for item in report["records"]}


class TestCheckEvidence(EvidenceTestCase):
    def test_records_with_fetched_sources_pass(self):
        self.add_fetch("https://acme.example/about", text="Acme Corp builds rockets")
        self.add_fetch("https://beta.example/", text="Beta")
        data = self.write_data(
            "data.json",
            [
                {"name": "Acme Corp", "sources": ["https://acme.example/about"]},
                {"name": "Beta", "sources": [{"url": "https://beta.example/", "title": "home"}]},
            ],
        )
        report = check_evidence([data], [self.log_path])
        self.assertTrue(report["ok"])
        self.assertEqual((report["total"], report["passed"], report["failed"]), (2, 2, 0))
        acme = self.by_name(report)["Acme Corp"]
        self.assertEqual(acme["verified_sources"], ["https://acme.example/about"])
        self.assertEqual(acme["unfetched_sources"], [])
        self.assertEqual(acme["missing_sources"], 0)
        self.assertIsNone(acme["name_matched"])
        self.assertEqual(report["fetched_urls"], 2)

    def test_missing_sources_fail(self):
        self.add_fetch("https://acme.example/", text="x")
        data = self.write_data(
            "data.json",
            [
                {"name": "No sources"},
                {"name": "Empty", "sources": []},
                {"name": "Two needed", "sources": ["https://acme.example/"]},
            ],
        )
        report = check_evidence(data, self.log_path, min_sources=2)
        self.assertFalse(report["ok"])
        results = self.by_name(report)
        self.assertEqual(results["No sources"]["missing_sources"], 2)
        self.assertEqual(results["Empty"]["missing_sources"], 2)
        self.assertEqual(results["Two needed"]["missing_sources"], 1)
        self.assertIn("at least 2 required", results["Two needed"]["reasons"][0])

    def test_unfetched_and_failed_sources_fail(self):
        self.add_fetch("https://down.example/", ok=False)
        self.add_fetch("https://ok.example/", text="ok")
        data = self.write_data(
            "data.json",
            [
                {"name": "Never", "sources": ["https://never.example/page"]},
                {"name": "Failed", "sources": ["https://down.example/"]},
                {"name": "Mixed", "sources": ["https://ok.example/", "https://never.example/x"]},
            ],
        )
        report = check_evidence(data, self.log_path)
        results = self.by_name(report)
        self.assertFalse(results["Never"]["ok"])
        self.assertEqual(results["Never"]["unfetched_sources"], ["https://never.example/page"])
        self.assertIn("never fetched: https://never.example/page", results["Never"]["reasons"])
        self.assertFalse(results["Failed"]["ok"])
        self.assertIn("fetch failed: https://down.example/", results["Failed"]["reasons"])
        self.assertTrue(results["Mixed"]["ok"])
        self.assertEqual(results["Mixed"]["unfetched_sources"], ["https://never.example/x"])
        self.assertEqual((report["passed"], report["failed"]), (1, 2))

    def test_name_match_uses_cached_text_of_verified_sources(self):
        self.add_fetch("https://acme.example/", text="Welcome to\n  ACME   corp,  the rocket company")
        self.add_fetch("https://other.example/", text="Nothing relevant here", title="Zeta Labs home")
        self.add_fetch("https://unrelated.example/", text="Gamma Industries is mentioned only here")
        data = self.write_data(
            "data.json",
            [
                {"name": "Acme Corp", "sources": ["https://acme.example/"]},
                {"name": "Zeta Labs", "sources": ["https://other.example/"]},
                {"name": "Gamma Industries", "sources": ["https://acme.example/"]},
                {"sources": ["https://acme.example/"]},
            ],
        )
        report = check_evidence(data, self.log_path, require_name_match=True)
        results = report["records"]
        self.assertEqual([item["name_matched"] for item in results], [True, True, False, False])
        self.assertEqual([item["ok"] for item in results], [True, True, False, False])
        self.assertIn("not found", results[2]["reasons"][0])
        self.assertIn("no 'name'", results[3]["reasons"][0])

    def test_tampered_cache_text_is_not_trusted(self):
        self.add_fetch("https://acme.example/", text="unrelated words")
        cache_dir = os.path.join(self.state_dir, "fetch_cache")
        (cache_file,) = os.listdir(cache_dir)
        with open(os.path.join(cache_dir, cache_file), "w", encoding="utf-8") as handle:
            handle.write("Acme Corp")
        data = self.write_data("data.json", [{"name": "Acme Corp", "sources": ["https://acme.example/"]}])
        report = check_evidence(data, self.log_path, require_name_match=True)
        self.assertFalse(report["records"][0]["name_matched"])

    def test_final_url_and_normalized_urls_match(self):
        self.add_fetch("http://short.example/go", final_url="https://Docs.Example.com:443/guide/#intro", text="t")
        data = self.write_data(
            "data.json",
            [
                {"name": "final", "sources": ["https://docs.example.com/guide"]},
                {"name": "original", "sources": ["http://short.example/go/"]},
                {"name": "case and fragment", "sources": ["HTTPS://DOCS.EXAMPLE.COM/guide#other"]},
                {"name": "path case differs", "sources": ["https://docs.example.com/GUIDE"]},
            ],
        )
        report = check_evidence(data, self.log_path)
        self.assertEqual([item["ok"] for item in report["records"]], [True, True, True, False])

    def test_normalize_url(self):
        cases = {
            "HTTPS://Example.COM:443/a/b/#frag": "https://example.com/a/b",
            "http://example.com:80": "http://example.com",
            "http://example.com:8080/": "http://example.com:8080",
            "https://example.com/?q=1#x": "https://example.com?q=1",
            "https://[2001:DB8::1]:443/x": "https://[2001:db8::1]/x",
            "  https://example.com/a  ": "https://example.com/a",
            "not a url/": "not a url",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_url(raw), expected)

    def test_jsonl_and_object_inputs_and_custom_fields(self):
        self.add_fetch("https://a.example/", text="Alpha Co")
        jsonl = self.write_data(
            "data.jsonl",
            '{"title": "Alpha Co", "refs": [{"link": "https://a.example"}]}\n\n'
            '{"title": "Missing", "refs": [{"no_link": 1}]}\n',
        )
        report = check_evidence(
            [jsonl],
            [self.log_path],
            sources_field="refs",
            url_field="link",
            name_field="title",
            require_name_match=True,
        )
        self.assertEqual([item["ok"] for item in report["records"]], [True, False])
        self.assertIn("without a URL", report["records"][1]["reasons"][0])

        container = self.write_data(
            "container.json",
            {"title": "Competitor scan", "generated": "today", "companies": [{"name": "A", "sources": ["https://a.example/"]}]},
        )
        self.assertEqual(len(load_records(container)), 1)
        single = self.write_data("single.json", {"name": "Solo", "sources": ["https://a.example/"]})
        self.assertTrue(check_evidence(single, self.log_path)["ok"])
        undeclared_jsonl = self.write_data(
            "records.txt", '{"name": "A", "sources": ["https://a.example/"]}\n{"name": "B", "sources": []}\n'
        )
        self.assertEqual(len(load_records(undeclared_jsonl)), 2)

    def test_no_records_and_non_object_records_fail(self):
        self.add_fetch("https://a.example/", text="x")
        empty = self.write_data("empty.json", [])
        report = check_evidence(empty, self.log_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["total"], 0)
        self.assertIn("no records", report["error"])
        mixed = self.write_data("mixed.json", [{"name": "ok", "sources": ["https://a.example/"]}, "stray string"])
        report = check_evidence(mixed, self.log_path)
        self.assertFalse(report["records"][1]["ok"])
        self.assertIn("not a JSON object", report["records"][1]["reasons"][0])

    def test_fetch_log_directory_is_searched_recursively(self):
        agent_dir = os.path.join(self.root, "ws", ".sudarshan", "agents", "a7")
        self.add_fetch("https://agent.example/", text="from agent", state_dir=agent_dir)
        self.add_fetch("https://main.example/", text="from main")
        data = self.write_data(
            "data.json",
            [
                {"name": "agent", "sources": ["https://agent.example/"]},
                {"name": "main", "sources": ["https://main.example/"]},
            ],
        )
        report = check_evidence(data, os.path.join(self.root, "ws"), require_name_match=False)
        self.assertTrue(report["ok"])
        self.assertEqual(len(report["fetch_logs"]), 2)

    def test_invalid_inputs_raise(self):
        data = self.write_data("data.json", [])
        with self.assertRaises(FileNotFoundError):
            check_evidence(data, os.path.join(self.root, "missing.jsonl"))
        empty_dir = os.path.join(self.root, "empty_dir")
        os.makedirs(empty_dir)
        with self.assertRaisesRegex(ValueError, "no fetch_log.jsonl"):
            check_evidence(data, empty_dir)
        self.add_fetch("https://a.example/", text="x")
        broken = self.write_data("broken.json", '{"name": ')
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            check_evidence(broken, self.log_path)
        with self.assertRaises(ValueError):
            check_evidence(data, self.log_path, min_sources=-1)
        with self.assertRaises(ValueError):
            check_evidence([], self.log_path)

    def test_malformed_log_lines_are_counted_not_fatal(self):
        self.add_fetch("https://a.example/", text="x")
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write("not json\n[1, 2]\n")
        data = self.write_data("data.json", [{"name": "a", "sources": ["https://a.example/"]}])
        report = check_evidence(data, self.log_path)
        self.assertTrue(report["ok"])
        self.assertEqual(report["invalid_log_lines"], 2)


class TestFetchToolCompatibility(EvidenceTestCase):
    def test_logs_written_by_fetch_url_satisfy_the_gate(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                if self.path == "/old":
                    self.send_response(301)
                    self.send_header("Location", "/company")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"<html><head><title>Initech</title></head><body><p>Initech makes TPS reports.</p></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def record(name, payload):
            with open(os.path.join(self.state_dir, f"{name}.jsonl"), "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload) + "\n")

        ctx = ToolContext(workspace_root=os.path.dirname(self.state_dir), state_dir=self.state_dir, step=4, record=record)
        FetchUrlTool(allow_private_networks=True, respect_robots=False).run({"action": "fetch_url", "url": base + "/old"}, ctx)
        data = self.write_data(
            "data.json",
            [
                {"name": "Initech", "sources": [base + "/company"]},
                {"name": "Initrode", "sources": [base + "/old"]},
            ],
        )
        report = check_evidence(data, self.state_dir, require_name_match=True)
        self.assertEqual([item["ok"] for item in report["records"]], [True, False])
        self.assertTrue(report["records"][0]["name_matched"])
        self.assertFalse(report["records"][1]["name_matched"])


class TestEvidenceCli(EvidenceTestCase):
    def run_cli(self, *args):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, "-m", "evidence_check", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def test_cli_exit_codes_and_reports(self):
        self.add_fetch("https://a.example/", text="Alpha")
        good = self.write_data("good.json", [{"name": "Alpha", "sources": ["https://a.example/"]}])
        bad = self.write_data("bad.json", [{"name": "Beta", "sources": ["https://b.example/"]}])

        passed = self.run_cli("--data", good, "--fetch-log", self.state_dir, "--require-name-match")
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertIn("PASS", passed.stdout)
        self.assertIn("Evidence check PASSED: 1 of 1", passed.stdout)

        failed = self.run_cli("--data", good, "--data", bad, "--fetch-log", self.log_path, "--json")
        self.assertEqual(failed.returncode, 1)
        report = json.loads(failed.stdout)
        self.assertEqual((report["total"], report["passed"]), (2, 1))
        self.assertEqual(report["records"][1]["unfetched_sources"], ["https://b.example/"])

        text = self.run_cli("--data", bad, "--fetch-log", self.log_path)
        self.assertEqual(text.returncode, 1)
        self.assertIn("FAIL", text.stdout)
        self.assertIn("never fetched: https://b.example/", text.stdout)

        missing = self.run_cli("--data", good, "--fetch-log", os.path.join(self.root, "nope"))
        self.assertEqual(missing.returncode, 2)
        self.assertIn("ERROR", missing.stderr)

        usage = self.run_cli("--data", good)
        self.assertEqual(usage.returncode, 2)

    def test_main_function_returns_exit_code(self):
        self.add_fetch("https://a.example/", text="Alpha")
        good = self.write_data("good.json", [{"name": "Alpha", "sources": ["https://a.example/"]}])
        with open(os.devnull, "w") as sink:
            stdout = sys.stdout
            sys.stdout = sink
            try:
                self.assertEqual(main(["--data", good, "--fetch-log", self.log_path, "--min-sources", "2"]), 1)
                self.assertEqual(main(["--data", good, "--fetch-log", self.log_path]), 0)
            finally:
                sys.stdout = stdout


if __name__ == "__main__":
    unittest.main()
