#!/usr/bin/env python3
"""Tests for run notifications (local HTTP and SMTP servers only)."""

from __future__ import annotations

import json
import os
import socket
import socketserver
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import notifier  # noqa: E402
from notifier import Notifier, NotificationSink  # noqa: E402


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class RecordingServer:
    """Records POST requests; per-path status codes are configurable."""

    def __init__(self, statuses=None):
        self.statuses = dict(statuses or {})
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": body,
                    }
                )
                status = outer.statuses.get(self.path, 200)
                self.send_response(status)
                if status in (301, 302, 307, 308):
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args):
                pass

        self.httpd = _QuietServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def by_path(self, path):
        return [request for request in self.requests if request["path"] == path]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.calls = []
        self.messages = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        self.calls.append(("starttls", context is not None))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message):
        self.messages.append(message)
        return {}


class _SMTPHandler(socketserver.StreamRequestHandler):
    """Just enough SMTP for smtplib without STARTTLS support."""

    def handle(self):
        self.wfile.write(b"220 localhost ESMTP test\r\n")
        in_data, lines = False, []
        while True:
            line = self.rfile.readline()
            if not line:
                return
            if in_data:
                if line in (b".\r\n", b".\n"):
                    in_data = False
                    self.server.messages.append(b"".join(lines).decode("utf-8", "replace"))
                    lines = []
                    self.wfile.write(b"250 OK\r\n")
                else:
                    lines.append(line)
                continue
            command = line.strip().upper()
            if command.startswith(b"EHLO") or command.startswith(b"HELO"):
                self.wfile.write(b"250-localhost\r\n250 8BITMIME\r\n")
            elif command.startswith(b"MAIL FROM") or command.startswith(b"RCPT TO") or command == b"RSET":
                self.wfile.write(b"250 OK\r\n")
            elif command == b"DATA":
                in_data = True
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
            elif command == b"QUIT":
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"502 Command not implemented\r\n")


class SMTPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _SMTPHandler)
        self.messages = []
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.shutdown()
        self.server_close()


class RaisingSink(NotificationSink):
    name = "broken"

    def deliver(self, message):
        raise RuntimeError("sink exploded")


class CollectingSink(NotificationSink):
    name = "collector"

    def __init__(self):
        self.messages = []

    def deliver(self, message):
        self.messages.append(message)
        return {"sink": self.name, "ok": True}


def closed_port():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


ENGINE_STATE = {
    "status": "WAITING_HUMAN",
    "step": 12,
    "engine_id": "engine_abc",
    "usage": {"input_tokens": 12000, "output_tokens": 3400, "cost_usd": 1.25},
    "limits": {"max_cost_usd": 5.0, "max_steps": 200},
    "human_request": {"question": "Which database should I use?", "requested_at": "2026-12-24T00:00:00+00:00"},
    "last_error": None,
}


class NotifierTestCase(unittest.TestCase):
    def setUp(self):
        self.server = RecordingServer()
        self.addCleanup(self.server.close)

    def env(self, **paths):
        return {name: self.server.base + path for name, path in paths.items()}


class TestSinks(NotifierTestCase):
    def test_every_http_sink_posts_its_payload_format(self):
        env = self.env(HOOK="/hook", SLACK="/services/T000/B000/slacktoken", DISCORD="/api/webhooks/1/discordtoken", NTFY="/sudarshan-topic")
        notifier_ = Notifier.from_config(
            {
                "webhook_url_env": "HOOK",
                "slack_webhook_env": "SLACK",
                "discord_webhook_env": "DISCORD",
                "ntfy_url_env": "NTFY",
                "workspace": "/work/app",
            },
            env=env,
        )
        self.assertEqual(notifier_.sink_names, ["webhook", "slack", "discord", "ntfy"])
        results = notifier_.send("Build <done> & d\u00e9j\u00e0", "Ping <!channel> @everyone & more", level="warning")
        self.assertEqual([result["ok"] for result in results], [True, True, True, True])
        self.assertEqual([result["status"] for result in results], [200, 200, 200, 200])

        hook = json.loads(self.server.by_path("/hook")[0]["body"])
        self.assertEqual(hook["source"], "sudarshan")
        self.assertEqual(hook["title"], "Build <done> & d\u00e9j\u00e0")
        self.assertEqual(hook["level"], "warning")
        self.assertEqual(hook["workspace"], "/work/app")
        self.assertIn("timestamp", hook)

        slack = json.loads(self.server.by_path("/services/T000/B000/slacktoken")[0]["body"])
        self.assertEqual(slack["text"], "*Build &lt;done&gt; &amp; d\u00e9j\u00e0*\nPing &lt;!channel&gt; @everyone &amp; more")

        discord = json.loads(self.server.by_path("/api/webhooks/1/discordtoken")[0]["body"])
        self.assertTrue(discord["content"].startswith("**Build <done>"))
        self.assertEqual(discord["allowed_mentions"], {"parse": []})

        ntfy = self.server.by_path("/sudarshan-topic")[0]
        self.assertEqual(ntfy["body"].decode("utf-8"), "Ping <!channel> @everyone & more")
        self.assertEqual(ntfy["headers"]["priority"], "high")
        self.assertEqual(ntfy["headers"]["tags"], "warning")
        self.assertTrue(ntfy["headers"]["title"].startswith("=?utf-8?"))
        for request in self.server.requests:
            self.assertNotIn("authorization", request["headers"])

    def test_ntfy_accepts_long_non_ascii_titles(self):
        notifier_ = Notifier.from_config({"ntfy_url_env": "NTFY"}, env=self.env(NTFY="/topic"))
        title = "\u0938\u0941\u0926\u0930\u094d\u0936\u0928 build finished " * 6
        (result,) = notifier_.send(title, "body")
        self.assertTrue(result["ok"], result)
        header = self.server.by_path("/topic")[0]["headers"]["title"]
        self.assertNotIn("\n", header)
        self.assertTrue(header.startswith("=?utf-8?"))

    def test_environment_shortcuts_create_sinks(self):
        env = {
            "SUDARSHAN_NOTIFY_WEBHOOK_URL": self.server.base + "/hook",
            "SUDARSHAN_NOTIFY_SLACK_WEBHOOK": self.server.base + "/slack",
            "SUDARSHAN_NOTIFY_DISCORD_WEBHOOK": self.server.base + "/discord",
            "SUDARSHAN_NOTIFY_NTFY_URL": self.server.base + "/ntfy",
        }
        notifier_ = Notifier.from_config({}, env=env)
        self.assertEqual(notifier_.sink_names, ["webhook", "slack", "discord", "ntfy"])
        notifier_.send("t", "b")
        self.assertEqual(sorted(request["path"] for request in self.server.requests), ["/discord", "/hook", "/ntfy", "/slack"])
        self.assertEqual(Notifier.from_config({}, env={}).sink_names, [])
        named = Notifier.from_config({"slack_webhook_env": "OTHER"}, env={**env, "OTHER": self.server.base + "/other"})
        self.assertEqual(named.sink_names, ["webhook", "slack", "discord", "ntfy"])
        named.send("t", "b")
        self.assertEqual(len(self.server.by_path("/other")), 1)

    def test_remote_urls_must_use_https(self):
        for url in ("http://hooks.example.com/services/secret-token", "ftp://hooks.example.com/x", "hooks.example.com/x"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError) as caught:
                    Notifier.from_config({"slack_webhook_env": "SLACK"}, env={"SLACK": url})
                self.assertIn("SLACK", str(caught.exception))
                self.assertNotIn("secret-token", str(caught.exception))
        with self.assertRaisesRegex(ValueError, "https"):
            Notifier.from_config({}, env={"SUDARSHAN_NOTIFY_NTFY_URL": "http://ntfy.example.com/topic"})
        for url in ("https://hooks.example.com/x", "http://127.0.0.1:9/x", "http://localhost/x", "http://[::1]:8/x"):
            with self.subTest(url=url):
                self.assertEqual(Notifier.from_config({"webhook_url_env": "HOOK"}, env={"HOOK": url}).sink_names, ["webhook"])
        with self.assertRaisesRegex(ValueError, "credentials"):
            Notifier.from_config({"webhook_url_env": "HOOK"}, env={"HOOK": "https://user:pw@hooks.example.com/x"})

    def test_configuration_never_holds_urls_or_secrets(self):
        with self.assertRaisesRegex(ValueError, "unknown notification config key"):
            Notifier.from_config({"slack_webhook": "https://hooks.slack.com/services/x"}, env={})
        with self.assertRaisesRegex(ValueError, "environment variable"):
            Notifier.from_config({"slack_webhook_env": "https://hooks.slack.com/services/x"}, env={})
        with self.assertRaisesRegex(ValueError, "MISSING_VAR.*not set"):
            Notifier.from_config({"discord_webhook_env": "MISSING_VAR"}, env={})
        with self.assertRaisesRegex(ValueError, "events"):
            Notifier.from_config({"events": "FAILED"}, env={})
        with self.assertRaisesRegex(ValueError, "invalid event name"):
            Notifier.from_config({"events": ["FAILED", "bad name"]}, env={})
        with self.assertRaisesRegex(ValueError, "summary_interval_seconds"):
            Notifier.from_config({"summary_interval_seconds": -5}, env={})
        with self.assertRaises(ValueError):
            Notifier.from_config(["not", "a", "dict"], env={})

    def test_redirects_are_not_followed(self):
        self.server.statuses["/moved"] = 302
        notifier_ = Notifier.from_config({"webhook_url_env": "HOOK"}, env=self.env(HOOK="/moved"))
        (result,) = notifier_.send("t", "b")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "HTTP 302")
        self.assertEqual(self.server.by_path("/redirected"), [])

    def test_email_uses_starttls_and_credentials_from_environment(self):
        FakeSMTP.instances = []
        env = {"SMTP_USER": "builder", "SMTP_PASSWORD": "pw-not-for-logs"}
        config = {
            "email": {
                "smtp_host": "smtp.example.com",
                "smtp_port": 2525,
                "username_env": "SMTP_USER",
                "password_env": "SMTP_PASSWORD",
                "from": "builds@example.com",
                "to": ["me@example.com", "you@example.com"],
            }
        }
        with mock.patch.object(notifier.smtplib, "SMTP", FakeSMTP):
            notifier_ = Notifier.from_config(config, env=env)
            (result,) = notifier_.send("Done", "Body mentions pw-not-for-logs by accident", level="info")
        self.assertEqual(result, {"sink": "email", "ok": True})
        (client,) = FakeSMTP.instances
        self.assertEqual((client.host, client.port, client.timeout), ("smtp.example.com", 2525, 10.0))
        self.assertEqual(client.calls, ["ehlo", ("starttls", True), "ehlo", ("login", "builder", "pw-not-for-logs"), "quit"])
        message = client.messages[0]
        self.assertEqual(message["Subject"], "Done")
        self.assertEqual(message["From"], "builds@example.com")
        self.assertEqual(message["To"], "me@example.com, you@example.com")
        self.assertIn("[redacted]", message.get_content())
        self.assertNotIn("pw-not-for-logs", message.get_content())

    def test_email_to_loopback_server_without_starttls(self):
        smtp = SMTPServer()
        self.addCleanup(smtp.close)
        config = {
            "email": {
                "smtp_host": "127.0.0.1",
                "smtp_port": smtp.server_address[1],
                "from": "builds@example.com",
                "to": "me@example.com",
                "starttls": False,
            }
        }
        (result,) = Notifier.from_config(config, env={}).send("Plain subject", "plain body", level="error")
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.messages), 1)
        self.assertIn("Subject: Plain subject", smtp.messages[0])
        self.assertIn("plain body", smtp.messages[0])

        config["email"]["starttls"] = True
        (refused,) = Notifier.from_config(config, env={}).send("t", "b")
        self.assertFalse(refused["ok"])
        self.assertIn("STARTTLS", refused["error"])
        self.assertEqual(len(smtp.messages), 1)

    def test_email_configuration_is_validated(self):
        base = {"smtp_host": "smtp.example.com", "from": "a@example.com", "to": ["b@example.com"]}
        invalid = [
            ({**base, "starttls": False}, {}, "loopback"),
            ({**base, "username_env": "U"}, {"U": "x"}, "together"),
            ({**base, "username_env": "U", "password_env": "P"}, {"U": "x"}, "P"),
            ({**base, "password": "inline"}, {}, "unknown email key"),
            ({**base, "to": []}, {}, "email.to"),
            ({**base, "to": ["b@example.com\r\nBcc: evil@example.com"]}, {}, "email.to"),
            ({**base, "from": "not-an-address"}, {}, "email.from"),
            ({**base, "smtp_port": 0}, {}, "smtp_port"),
            ({**base, "smtp_host": "smtp example"}, {}, "smtp_host"),
            ({**base, "starttls": "yes"}, {}, "starttls"),
        ]
        for email, env, message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                Notifier.from_config({"email": email}, env=env)


class TestHandleEvent(NotifierTestCase):
    def make(self, **config):
        env = self.env(HOOK="/hook")
        options = {"webhook_url_env": "HOOK", "workspace": "/work/shop"}
        options.update(config)
        return Notifier.from_config(options, env=env)

    def hooks(self):
        return [json.loads(request["body"]) for request in self.server.by_path("/hook")]

    def test_waiting_human_message_has_workspace_status_question_cost_budget(self):
        notifier_ = self.make()
        event = {
            "event_id": 7,
            "kind": "model_action",
            "step": 12,
            "status": "WAITING_HUMAN",
            "action": {"action": "request_human", "question": "Which database should I use?"},
            "observation": {"ok": True, "result": {"paused": True}},
            "usage_total": {"input_tokens": 12000, "output_tokens": 3400, "cost_usd": 1.25},
        }
        notifier_.handle_event(event, ENGINE_STATE)
        (payload,) = self.hooks()
        self.assertEqual(payload["event"], "WAITING_HUMAN")
        self.assertEqual(payload["status"], "WAITING_HUMAN")
        self.assertEqual(payload["level"], "warning")
        self.assertEqual(payload["title"], "Sudarshan needs input: shop")
        body = payload["body"]
        self.assertIn("Workspace: /work/shop", body)
        self.assertIn("Status: WAITING_HUMAN | step 12", body)
        self.assertIn("Question: Which database should I use?", body)
        self.assertIn("Cost: $1.2500 of $5.00 budget (25.0% used)", body)
        self.assertIn("Tokens: 12,000 in / 3,400 out", body)
        self.assertIn('sudarshan input --workspace "/work/shop"', body)

    def test_secret_values_are_redacted_from_messages(self):
        notifier_ = self.make()
        hook_url = self.server.base + "/hook"
        notifier_.handle_event(
            {"event_id": 1, "kind": "provider_failure", "status": "FAILED", "observation": {"ok": False, "error": f"leaked {hook_url} here"}},
            {"usage": {"cost_usd": 0.5}},
        )
        (payload,) = self.hooks()
        self.assertIn("Reason: leaked [redacted] here", payload["body"])
        self.assertNotIn(hook_url, json.dumps(payload))
        self.assertEqual(payload["level"], "error")

    def test_terminal_statuses_and_budget_warning_trigger(self):
        notifier_ = self.make()
        state = {"usage": {"cost_usd": 4.1}, "limits": {"max_cost_usd": 5.0}, "last_error": "maximum step count reached: 200"}
        notifier_.handle_event({"event_id": 1, "kind": "model_action", "status": "RUNNING"}, state)
        notifier_.handle_event({"event_id": 2, "kind": "budget_warning", "status": "RUNNING"}, state)
        notifier_.handle_event({"event_id": 3, "kind": "max_steps", "status": "MAX_STEPS", "observation": {"ok": False}}, state)
        notifier_.handle_event({"kind": "status", "from": "MAX_STEPS", "to": "READY"}, state)
        notifier_.handle_event({"kind": "status", "from": "RUNNING", "to": "BUDGET_EXCEEDED"}, state)
        notifier_.handle_event({"kind": "status", "from": "RUNNING", "to": "COMPLETED"}, {"completion": {"summary": "Shipped v1"}})
        events = [payload["event"] for payload in self.hooks()]
        self.assertEqual(events, ["budget_warning", "MAX_STEPS", "BUDGET_EXCEEDED", "COMPLETED"])
        payloads = self.hooks()
        self.assertIn("Reason: maximum step count reached: 200", payloads[1]["body"])
        self.assertIn("Summary: Shipped v1", payloads[3]["body"])
        self.assertEqual(payloads[3]["level"], "info")

    def test_duplicates_are_suppressed_by_event_id_kind_and_status(self):
        notifier_ = self.make()
        event = {"event_id": 5, "kind": "model_action", "status": "WAITING_HUMAN"}
        notifier_.handle_event(event, ENGINE_STATE)
        notifier_.handle_event(dict(event), ENGINE_STATE)
        notifier_.handle_event({"kind": "status", "from": "RUNNING", "to": "WAITING_HUMAN"}, ENGINE_STATE)
        self.assertEqual(len(self.hooks()), 1)
        notifier_.handle_event({"event_id": 6, "kind": "human_input", "status": "RUNNING"}, ENGINE_STATE)
        notifier_.handle_event({"event_id": 9, "kind": "model_action", "status": "WAITING_HUMAN"}, ENGINE_STATE)
        self.assertEqual(len(self.hooks()), 2)
        notifier_.handle_event({"event_id": 9, "kind": "status", "from": "RUNNING", "to": "WAITING_HUMAN"}, ENGINE_STATE)
        self.assertEqual(len(self.hooks()), 2)
        notifier_.handle_event({"event_id": 1, "agent_id": "a7", "kind": "model_action", "status": "FAILED"}, {})
        notifier_.handle_event({"event_id": 1, "agent_id": "a8", "kind": "model_action", "status": "FAILED"}, {})
        self.assertEqual(len(self.hooks()), 4)

    def test_factory_events(self):
        notifier_ = self.make()
        factory_state = {
            "run_id": "factory_ab12",
            "status": "RUNNING",
            "phase": "phase_3_cicd",
            "budget": {"cap_usd": 60.0, "spent_usd": 3.2},
            "human_request": None,
        }
        events = [
            {"event_id": "e1", "kind": "signal", "phase": "phase_3_cicd", "detail": {"signal": "[SYSTEM: HAAS_REQUEST]", "source": "taskmanager"}},
            {"event_id": "e2", "kind": "signal", "phase": "phase_3_cicd", "detail": {"signal": "RELAY_BATON"}},
            {"event_id": "e3", "kind": "signal", "phase": "phase_3_cicd", "detail": {"signal": "L1_ESCALATION", "detail": "N3 failed review 3 times"}},
            {"event_id": "e4", "kind": "human_request", "phase": "phase_3_cicd", "detail": {"question": "Approve the schema change?"}},
            {"event_id": "e5", "kind": "budget_warning", "phase": "phase_3_cicd", "detail": {"message": "80% of budget used"}},
            {"event_id": "e6", "kind": "signal", "phase": "phase_5_delivery", "detail": {"signal": "TASK_COMPLETE"}},
            {"event_id": "e7", "kind": "completed", "phase": "completed", "detail": {}},
            {"event_id": "e8", "kind": "halted", "phase": "halted", "detail": {"reason": "12-strike ceiling"}},
            {"event_id": "e8", "kind": "halted", "phase": "halted", "detail": {"reason": "12-strike ceiling"}},
        ]
        for event in events:
            notifier_.handle_event(event, factory_state)
        payloads = self.hooks()
        self.assertEqual(
            [payload["event"] for payload in payloads],
            ["HAAS_REQUEST", "L1_ESCALATION", "WAITING_HUMAN", "budget_warning", "TASK_COMPLETE", "COMPLETED", "HALTED"],
        )
        self.assertIn("Signal: HAAS_REQUEST from taskmanager", payloads[0]["body"])
        self.assertIn("phase phase_3_cicd", payloads[0]["body"])
        self.assertIn("Cost: $3.2000 of $60.00 budget (5.3% used)", payloads[0]["body"])
        self.assertIn("Reason: N3 failed review 3 times", payloads[1]["body"])
        self.assertIn("Question: Approve the schema change?", payloads[2]["body"])
        self.assertNotIn("sudarshan input", payloads[2]["body"])
        self.assertIn("Reason: 12-strike ceiling", payloads[6]["body"])
        self.assertEqual(payloads[6]["level"], "error")

    def test_event_filter_limits_triggers(self):
        notifier_ = self.make(events=["FAILED", "RELAY_BATON"])
        notifier_.handle_event({"event_id": 1, "kind": "model_action", "status": "WAITING_HUMAN"}, ENGINE_STATE)
        notifier_.handle_event({"event_id": "s", "kind": "signal", "detail": {"signal": "RELAY_BATON"}}, {})
        notifier_.handle_event({"event_id": 2, "kind": "provider_failure", "status": "FAILED"}, {})
        self.assertEqual([payload["event"] for payload in self.hooks()], ["RELAY_BATON", "FAILED"])

    def test_periodic_summary(self):
        now = [1000.0]
        notifier_ = Notifier(
            [notifier.WebhookSink(self.server.base + "/hook")],
            summary_interval_seconds=60,
            workspace="/work/shop",
            clock=lambda: now[0],
        )
        state = {"status": "RUNNING", "step": 3, "usage": {"cost_usd": 0.1, "input_tokens": 10, "output_tokens": 5}}
        notifier_.handle_event({"event_id": 1, "kind": "model_action", "status": "RUNNING"}, state)
        now[0] += 30
        notifier_.handle_event({"event_id": 2, "kind": "model_action", "status": "RUNNING"}, state)
        self.assertEqual(self.hooks(), [])
        now[0] += 31
        notifier_.handle_event({"event_id": 3, "kind": "model_action", "status": "RUNNING"}, state)
        (summary,) = self.hooks()
        self.assertEqual(summary["event"], "summary")
        self.assertEqual(summary["title"], "Sudarshan summary: shop")
        self.assertIn("Status: RUNNING", summary["body"])
        self.assertIn("Last event: model_action", summary["body"])
        now[0] += 10
        notifier_.handle_event({"event_id": 4, "kind": "model_action", "status": "RUNNING"}, state)
        self.assertEqual(len(self.hooks()), 1)

    def test_failing_sinks_never_stop_others_or_raise(self):
        self.server.statuses["/error"] = 500
        collector = CollectingSink()
        notifier_ = Notifier(
            [
                notifier.WebhookSink(self.server.base + "/error"),
                notifier.SlackSink(f"http://127.0.0.1:{closed_port()}/hook-secret-path"),
                RaisingSink(),
                collector,
            ]
        )
        results = notifier_.send("t", "b", level="error")
        self.assertEqual([result["ok"] for result in results], [False, False, False, True])
        self.assertEqual(results[0]["error"], "HTTP 500")
        self.assertNotIn("hook-secret-path", results[1]["error"])
        self.assertIn("sink exploded", results[2]["error"])
        with self.assertLogs("sudarshan.notifier", level="WARNING"):
            notifier_.handle_event({"event_id": 1, "kind": "model_action", "status": "FAILED"}, {})
        self.assertEqual(len(collector.messages), 2)

    def test_handle_event_never_raises_on_bad_input(self):
        collector = CollectingSink()
        notifier_ = Notifier([collector])
        for event, state in [
            (None, None),
            ([], {}),
            ("text", {}),
            ({"kind": None, "status": 5}, "not a state"),
            ({"event_id": object(), "kind": "status", "to": "FAILED"}, {"usage": "nope", "limits": 3, "budget": "x"}),
            ({"kind": "signal", "detail": "not a dict"}, {}),
            ({"kind": "signal", "detail": {"signal": 42}}, {}),
        ]:
            notifier_.handle_event(event, state)
        self.assertEqual([message.event for message in collector.messages], ["FAILED"])

        class BrokenClock:
            def __call__(self):
                raise RuntimeError("clock broke")

        broken = Notifier([collector], clock=BrokenClock())
        with self.assertLogs("sudarshan.notifier", level="WARNING"):
            broken.handle_event({"event_id": 1, "kind": "model_action", "status": "COMPLETED"}, {})

    def test_send_rejects_unknown_level(self):
        with self.assertRaises(ValueError):
            Notifier([]).send("t", "b", level="loud")


if __name__ == "__main__":
    unittest.main()
