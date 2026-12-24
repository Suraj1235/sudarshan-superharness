#!/usr/bin/env python3
"""Run notifications: JSON webhook, Slack, Discord, ntfy, and SMTP email.

Webhook URLs and credentials come only from environment variables: either
variables named in the configuration (``slack_webhook_env``, ...) or the
``SUDARSHAN_NOTIFY_*`` shortcuts. Remote URLs must use HTTPS (plain HTTP is
accepted only for loopback hosts) and remote SMTP servers must offer
STARTTLS. Redirects are never followed, so payloads cannot be forwarded.

``Notifier.handle_event`` accepts engine events (``kind``, ``status``, and
``{"kind": "status", "from": ..., "to": ...}`` transitions) and factory events
(``kind: "signal"`` with ``detail.signal``, ``human_request``, ``completed``,
``halted``). It never raises and never lets one failing sink affect another.
Messages carry the workspace, status, the pending question, cost, and budget;
configured secret values are redacted from every message and error.

Configuration keys::

    {
      "webhook_url_env": "MY_WEBHOOK_URL",
      "slack_webhook_env": "MY_SLACK_URL",
      "discord_webhook_env": "MY_DISCORD_URL",
      "ntfy_url_env": "MY_NTFY_TOPIC_URL",
      "email": {"smtp_host": "smtp.example.com", "smtp_port": 587,
                "username_env": "SMTP_USER", "password_env": "SMTP_PASSWORD",
                "from": "builds@example.com", "to": ["me@example.com"],
                "starttls": true},
      "events": ["WAITING_HUMAN", "FAILED", "COMPLETED"],
      "summary_interval_seconds": 3600,
      "workspace": "/path/to/workspace"
    }
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import smtplib
import ssl
import threading
import time
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import Header
from email.message import EmailMessage
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit


LOGGER = logging.getLogger("sudarshan.notifier")

STATUS_TRIGGERS = ("WAITING_HUMAN", "FAILED", "BUDGET_EXCEEDED", "MAX_STEPS", "COMPLETED", "HALTED")
SIGNAL_TRIGGERS = ("HAAS_REQUEST", "L1_ESCALATION", "TASK_COMPLETE")
DEFAULT_EVENTS = STATUS_TRIGGERS + ("budget_warning",) + SIGNAL_TRIGGERS
ENV_SHORTCUTS = {
    "webhook": "SUDARSHAN_NOTIFY_WEBHOOK_URL",
    "slack": "SUDARSHAN_NOTIFY_SLACK_WEBHOOK",
    "discord": "SUDARSHAN_NOTIFY_DISCORD_WEBHOOK",
    "ntfy": "SUDARSHAN_NOTIFY_NTFY_URL",
}
URL_CONFIG_KEYS = {
    "webhook": "webhook_url_env",
    "slack": "slack_webhook_env",
    "discord": "discord_webhook_env",
    "ntfy": "ntfy_url_env",
}
CONFIG_KEYS = frozenset(set(URL_CONFIG_KEYS.values()) | {"email", "events", "summary_interval_seconds", "workspace"})
EMAIL_KEYS = frozenset({"smtp_host", "smtp_port", "username_env", "password_env", "from", "to", "starttls"})
LEVELS = ("info", "warning", "error")
DEFAULT_TIMEOUT_SECONDS = 10.0

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_EVENT_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
_SIGNAL = re.compile(r"\[?\s*SYSTEM:\s*([A-Za-z0-9_]+)\s*\]?")
_ADDRESS = re.compile(r"[^@\s<>\",;]+@[^@\s<>\",;]+")
_LEVEL_FOR = {
    "FAILED": "error",
    "BUDGET_EXCEEDED": "error",
    "HALTED": "error",
    "COMPLETED": "info",
    "TASK_COMPLETE": "info",
    "summary": "info",
}
_TITLE_FOR = {
    "WAITING_HUMAN": "needs input",
    "FAILED": "failed",
    "BUDGET_EXCEEDED": "budget exceeded",
    "MAX_STEPS": "reached max steps",
    "COMPLETED": "completed",
    "HALTED": "halted",
    "budget_warning": "budget warning",
    "summary": "summary",
}
_DEDUPE_LIMIT = 4096


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _one_line(value: object, limit: int) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text if len(text) <= limit else text[: max(0, limit - 3)] + "..."


def _describe(exc: BaseException) -> str:
    status = getattr(exc, "code", None)
    if isinstance(status, int):
        return f"HTTP {status}"
    reason = getattr(exc, "reason", None)
    text = str(reason if reason is not None else exc) or type(exc).__name__
    return _one_line(f"{type(exc).__name__}: {text}", 300)


def _number(value: object) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def validate_webhook_url(url: str, label: str, source: str) -> str:
    """Return the URL when it is HTTPS (or HTTP to a loopback host).

    Errors name ``source`` (the environment variable), never the URL itself.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"{label} URL from {source} is empty")
    cleaned = url.strip()
    if re.search(r"[\x00-\x20\x7f]", cleaned):
        raise ValueError(f"{label} URL from {source} contains whitespace or control characters")
    try:
        parts = urlsplit(cleaned)
        host = parts.hostname
        parts.port
    except ValueError:
        raise ValueError(f"{label} URL from {source} is not a valid URL") from None
    if not host:
        raise ValueError(f"{label} URL from {source} must be an absolute https URL")
    if "@" in parts.netloc:
        raise ValueError(f"{label} URL from {source} must not embed credentials")
    scheme = parts.scheme.lower()
    if scheme == "https" or (scheme == "http" and _is_loopback_host(host)):
        return cleaned
    if scheme == "http":
        raise ValueError(f"{label} URL from {source} must use https; http is allowed only for loopback hosts")
    raise ValueError(f"{label} URL from {source} must use https")


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    level: str = "info"
    event: Optional[str] = None
    workspace: Optional[str] = None
    status: Optional[str] = None
    timestamp: str = ""


# --------------------------------------------------------------------------
# Sinks
# --------------------------------------------------------------------------


class NotificationSink:
    """One delivery channel. ``deliver`` raises on failure."""

    name = "sink"

    def secrets(self) -> Tuple[str, ...]:
        return ()

    def deliver(self, message: Notification) -> Dict[str, object]:
        raise NotImplementedError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib API
        return None  # urllib then raises HTTPError for the 3xx response


class _HttpSink(NotificationSink):
    content_type = "application/json"

    def __init__(self, url: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS, source: str = "configuration") -> None:
        self.url = validate_webhook_url(url, self.name, source)
        self.timeout = timeout

    def secrets(self) -> Tuple[str, ...]:
        parts = urlsplit(self.url)
        values = [self.url]
        if len(parts.path) >= 8:
            values.append(parts.path)
        if len(parts.query) >= 8:
            values.append(parts.query)
        return tuple(values)

    def payload(self, message: Notification) -> Tuple[bytes, Dict[str, str]]:
        raise NotImplementedError

    def deliver(self, message: Notification) -> Dict[str, object]:
        data, headers = self.payload(message)
        headers = {"User-Agent": "Sudarshan-Notifier/17", **headers}
        request = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
        handlers: List[urllib.request.BaseHandler] = [_NoRedirect()]
        if _is_loopback_host(urlsplit(self.url).hostname or ""):
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=self.timeout) as response:
            status = int(response.status)
            response.read(65_536)
        return {"sink": self.name, "ok": 200 <= status < 300, "status": status}


class WebhookSink(_HttpSink):
    """Generic JSON webhook."""

    name = "webhook"

    def payload(self, message: Notification) -> Tuple[bytes, Dict[str, str]]:
        body = {
            "source": "sudarshan",
            "title": message.title,
            "body": message.body,
            "level": message.level,
            "event": message.event,
            "workspace": message.workspace,
            "status": message.status,
            "timestamp": message.timestamp,
        }
        return json.dumps(body, ensure_ascii=True).encode("utf-8"), {"Content-Type": "application/json"}


def _slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackSink(_HttpSink):
    """Slack incoming webhook (untrusted text cannot create links or mentions)."""

    name = "slack"

    def payload(self, message: Notification) -> Tuple[bytes, Dict[str, str]]:
        text = f"*{_slack_escape(message.title)}*\n{_slack_escape(message.body)}"
        return json.dumps({"text": text}, ensure_ascii=True).encode("utf-8"), {"Content-Type": "application/json"}


class DiscordSink(_HttpSink):
    """Discord webhook with mentions disabled."""

    name = "discord"

    def payload(self, message: Notification) -> Tuple[bytes, Dict[str, str]]:
        content = f"**{message.title}**\n{message.body}"
        if len(content) > 2000:
            content = content[:1997] + "..."
        body = {"content": content, "allowed_mentions": {"parse": []}}
        return json.dumps(body, ensure_ascii=True).encode("utf-8"), {"Content-Type": "application/json"}


class NtfySink(_HttpSink):
    """ntfy topic URL (message body plus Title, Priority, and Tags headers)."""

    name = "ntfy"
    _PRIORITY = {"error": "high", "warning": "high", "info": "default"}
    _TAGS = {"error": "rotating_light", "warning": "warning", "info": "white_check_mark"}

    def payload(self, message: Notification) -> Tuple[bytes, Dict[str, str]]:
        title = _one_line(message.title, 200)
        if not title.isascii():
            # RFC 2047 words; Header folds long values with newlines, which are
            # invalid inside one HTTP header, so rejoin the words with spaces.
            title = " ".join(Header(title, "utf-8").encode().split())
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": title,
            "Priority": self._PRIORITY.get(message.level, "default"),
            "Tags": self._TAGS.get(message.level, "information_source"),
        }
        return message.body.encode("utf-8"), headers


class EmailSink(NotificationSink):
    """SMTP email; STARTTLS is required unless the server is on loopback."""

    name = "email"

    def __init__(
        self,
        *,
        host: str,
        sender: str,
        recipients: Sequence[str],
        port: int = 587,
        username: Optional[str] = None,
        password: Optional[str] = None,
        starttls: bool = True,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.host = host
        self.port = port
        self.sender = sender
        self.recipients = list(recipients)
        self.username = username
        self.password = password
        self.starttls = starttls
        self.timeout = timeout

    def secrets(self) -> Tuple[str, ...]:
        return tuple(value for value in (self.password,) if value)

    def deliver(self, message: Notification) -> Dict[str, object]:
        email = EmailMessage()
        email["Subject"] = _one_line(message.title, 200)
        email["From"] = self.sender
        email["To"] = ", ".join(self.recipients)
        email.set_content(message.body)
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as client:
            client.ehlo()
            if self.starttls:
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
            if self.username is not None:
                client.login(self.username, self.password or "")
            refused = client.send_message(email)
        result: Dict[str, object] = {"sink": self.name, "ok": not refused}
        if refused:
            result["refused"] = sorted(refused)
        return result


_URL_SINKS = {"webhook": WebhookSink, "slack": SlackSink, "discord": DiscordSink, "ntfy": NtfySink}


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _env_name(value: object, key: str) -> str:
    if not isinstance(value, str) or not _ENV_NAME.fullmatch(value):
        hint = " (put the URL or secret in an environment variable and name it here)" if isinstance(value, str) and (
            "://" in value or "@" in value
        ) else ""
        raise ValueError(f"{key} must name an environment variable{hint}")
    return value


def _env_value(env: Mapping[str, str], name: str, key: str) -> str:
    value = env.get(name)
    if value is None or not str(value).strip():
        raise ValueError(f"environment variable {name} (named by {key}) is not set")
    return str(value).strip()


def _address(value: object, key: str) -> str:
    if not isinstance(value, str) or len(value) > 254 or not _ADDRESS.fullmatch(value.strip()):
        raise ValueError(f"{key} must be one email address")
    return value.strip()


def _email_sink(config: object, env: Mapping[str, str]) -> EmailSink:
    if not isinstance(config, Mapping):
        raise ValueError("email must be an object")
    unknown = sorted(set(config) - EMAIL_KEYS)
    if unknown:
        raise ValueError(
            f"unknown email key(s): {', '.join(unknown)}; credentials must come from username_env and password_env"
        )
    host = config.get("smtp_host")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", host.strip()):
        raise ValueError("email.smtp_host must be a host name")
    host = host.strip().strip("[]")
    port = config.get("smtp_port", 587)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError("email.smtp_port must be an integer from 1 to 65535")
    sender = _address(config.get("from"), "email.from")
    raw_to = config.get("to")
    if isinstance(raw_to, str):
        raw_to = [raw_to]
    if not isinstance(raw_to, list) or not raw_to:
        raise ValueError("email.to must be a non-empty list of addresses")
    recipients = [_address(item, "email.to") for item in raw_to]
    starttls = config.get("starttls", True)
    if not isinstance(starttls, bool):
        raise ValueError("email.starttls must be true or false")
    if not starttls and not _is_loopback_host(host):
        raise ValueError("email.starttls may be false only for a loopback SMTP server")
    username_env = config.get("username_env")
    password_env = config.get("password_env")
    if (username_env is None) != (password_env is None):
        raise ValueError("email.username_env and email.password_env must be set together")
    username = password = None
    if username_env is not None:
        username = _env_value(env, _env_name(username_env, "email.username_env"), "email.username_env")
        password = _env_value(env, _env_name(password_env, "email.password_env"), "email.password_env")
    return EmailSink(
        host=host,
        port=port,
        sender=sender,
        recipients=recipients,
        username=username,
        password=password,
        starttls=starttls,
    )


def _event_names(values: Optional[Iterable[object]]) -> Tuple[str, ...]:
    if values is None:
        return DEFAULT_EVENTS
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError("events must be a list of event names")
    names = []
    for value in values:
        if not isinstance(value, str) or not _EVENT_NAME.fullmatch(value):
            raise ValueError(f"invalid event name: {value!r}")
        names.append(value)
    return tuple(names)


# --------------------------------------------------------------------------
# Event interpretation
# --------------------------------------------------------------------------


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _signal_name(event: Mapping[str, object]) -> Optional[str]:
    raw = _mapping(event.get("detail")).get("signal", event.get("signal"))
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    match = _SIGNAL.fullmatch(name)
    if match:
        name = match.group(1)
    return name.upper() if _EVENT_NAME.fullmatch(name) else None


def _question(event: Mapping[str, object], state: Mapping[str, object]) -> Optional[str]:
    action = _mapping(event.get("action"))
    candidates = [
        _mapping(event.get("detail")).get("question"),
        action.get("question") if action.get("action") == "request_human" else None,
        _mapping(_mapping(event.get("observation")).get("result")).get("question"),
        _mapping(state.get("human_request")).get("question"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return _one_line(candidate, 1000)
    return None


def _reason(trigger: str, event: Mapping[str, object], state: Mapping[str, object]) -> Optional[Tuple[str, str]]:
    if trigger in ("COMPLETED", "TASK_COMPLETE"):
        summary = _mapping(state.get("completion")).get("summary")
        detail = _mapping(event.get("detail"))
        for candidate in (detail.get("summary"), summary):
            if isinstance(candidate, str) and candidate.strip():
                return "Summary", _one_line(candidate, 500)
        return None
    observation = _mapping(event.get("observation"))
    detail = _mapping(event.get("detail"))
    candidates = [
        observation.get("error"),
        observation.get("reason"),
        observation.get("message"),
        detail.get("reason"),
        detail.get("message"),
        detail.get("detail"),
    ]
    if trigger in ("FAILED", "BUDGET_EXCEEDED", "MAX_STEPS", "HALTED"):
        candidates.append(state.get("last_error"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return "Reason", _one_line(candidate, 500)
    return None


def _cost_lines(event: Mapping[str, object], state: Mapping[str, object]) -> List[str]:
    lines: List[str] = []
    budget = state.get("budget")
    usage = _mapping(event.get("usage_total")) or _mapping(state.get("usage"))
    if isinstance(budget, Mapping):  # factory controller state
        spent = _number(budget.get("spent_usd"))
        cap = _number(budget.get("cap_usd"))
    else:
        spent = _number(usage.get("cost_usd"))
        cap = _number(_mapping(state.get("limits")).get("max_cost_usd"))
    if spent is not None and cap:
        lines.append(f"Cost: ${spent:.4f} of ${cap:.2f} budget ({spent / cap * 100:.1f}% used)")
    elif spent is not None:
        lines.append(f"Cost: ${spent:.4f} (no cost cap)")
    elif cap:
        lines.append(f"Budget: ${cap:.2f}")
    input_tokens = _number(usage.get("input_tokens"))
    output_tokens = _number(usage.get("output_tokens"))
    if input_tokens is not None or output_tokens is not None:
        lines.append(f"Tokens: {int(input_tokens or 0):,} in / {int(output_tokens or 0):,} out")
    return lines


class Notifier:
    """Fan notifications out to sinks; delivery failures are isolated."""

    def __init__(
        self,
        sinks: Sequence[NotificationSink] = (),
        *,
        events: Optional[Iterable[str]] = None,
        summary_interval_seconds: Optional[float] = None,
        workspace: Optional[str] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._sinks = list(sinks)
        self.events = frozenset(_event_names(events))
        if summary_interval_seconds in (None, 0):
            self.summary_interval_seconds: Optional[float] = None
        else:
            interval = _number(summary_interval_seconds)
            if interval is None or interval < 1:
                raise ValueError("summary_interval_seconds must be at least 1 second")
            self.summary_interval_seconds = interval
        if workspace is not None and not isinstance(workspace, str):
            raise ValueError("workspace must be a string")
        self.workspace = workspace
        self._clock = clock
        self._lock = threading.RLock()
        self._seen: "OrderedDict[Tuple[str, str, str], None]" = OrderedDict()
        self._last_status: Dict[str, str] = {}
        self._last_summary_at: Optional[float] = None
        secrets = {value for sink in self._sinks for value in sink.secrets() if isinstance(value, str) and len(value) >= 4}
        self._secrets = sorted(secrets, key=len, reverse=True)

    @property
    def sink_names(self) -> List[str]:
        return [sink.name for sink in self._sinks]

    @classmethod
    def from_config(cls, config: Dict[str, object], env: Mapping[str, str] = os.environ) -> "Notifier":
        """Build a notifier; raises ``ValueError`` for invalid or incomplete settings."""
        config = {} if config is None else config
        if not isinstance(config, Mapping):
            raise ValueError("notification config must be an object")
        unknown = sorted(set(config) - CONFIG_KEYS)
        if unknown:
            raise ValueError(
                f"unknown notification config key(s): {', '.join(unknown)}; "
                "URLs and credentials must come from environment variables"
            )
        sinks: List[NotificationSink] = []
        for kind, key in URL_CONFIG_KEYS.items():
            if config.get(key) is not None:
                source = _env_name(config[key], key)
                url = _env_value(env, source, key)
            else:
                source = ENV_SHORTCUTS[kind]
                url = str(env.get(source) or "").strip()
                if not url:
                    continue
            sinks.append(_URL_SINKS[kind](url, source=source))
        if config.get("email") is not None:
            sinks.append(_email_sink(config["email"], env))
        return cls(
            sinks,
            events=config.get("events"),  # type: ignore[arg-type]
            summary_interval_seconds=config.get("summary_interval_seconds"),  # type: ignore[arg-type]
            workspace=config.get("workspace"),  # type: ignore[arg-type]
        )

    # Public API ------------------------------------------------------------
    def send(self, title: str, body: str, *, level: str = "info") -> List[Dict[str, object]]:
        """Deliver one message to every sink and return one result per sink."""
        if level not in LEVELS:
            raise ValueError(f"level must be one of {', '.join(LEVELS)}")
        message = Notification(
            title=self._redact(_one_line(title, 200)),
            body=self._redact(str(body)[:3500]),
            level=level,
            workspace=self.workspace,
            timestamp=_utc_now(),
        )
        return self._deliver(message)

    def handle_event(self, event: Dict[str, object], state: Optional[Dict[str, object]] = None) -> None:
        """Notify for interesting events; never raises."""
        try:
            self._handle_event(event, state)
        except Exception as exc:  # a notification problem must never stop a run
            LOGGER.warning("notification handling failed: %s", self._redact(_describe(exc)))

    # Internals -------------------------------------------------------------
    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def _deliver(self, message: Notification) -> List[Dict[str, object]]:
        results: List[Dict[str, object]] = []
        for sink in self._sinks:
            try:
                result = dict(sink.deliver(message))
            except Exception as exc:
                result = {"sink": sink.name, "ok": False, "error": self._redact(_describe(exc))}
            if not result.get("ok"):
                LOGGER.warning("notification sink %s failed: %s", sink.name, result.get("error", result))
            results.append(result)
        return results

    def _handle_event(self, event: object, state: object) -> None:
        if not isinstance(event, Mapping):
            return
        state_map = _mapping(state)
        with self._lock:
            scope = str(event.get("agent_id") or "")
            event_id = event.get("event_id")
            if event_id is not None:
                key = (scope, str(event_id), str(event.get("kind")))
                if key in self._seen:
                    return
                self._seen[key] = None
                while len(self._seen) > _DEDUPE_LIMIT:
                    self._seen.popitem(last=False)
            triggers = self._triggers(event, scope)
            now = self._clock()
            if self._last_summary_at is None:
                self._last_summary_at = now
            for trigger in triggers:
                self._deliver(self._compose(trigger, event, state_map))
            interval = self.summary_interval_seconds
            if interval and now - self._last_summary_at >= interval:
                if not triggers:
                    self._deliver(self._compose("summary", event, state_map))
                self._last_summary_at = now

    def _triggers(self, event: Mapping[str, object], scope: str) -> List[str]:
        kind = event.get("kind")
        found: List[str] = []
        status = event.get("to") if kind == "status" else event.get("status")
        if isinstance(status, str) and status:
            previous = self._last_status.get(scope)
            self._last_status[scope] = status
            if status != previous and status in STATUS_TRIGGERS:
                found.append(status)
        if kind == "budget_warning":
            found.append("budget_warning")
        elif kind == "signal":
            signal = _signal_name(event)
            if signal:
                found.append(signal)
        elif kind == "human_request":
            found.append("WAITING_HUMAN")
        elif kind == "completed":
            found.append("COMPLETED")
        elif kind == "halted":
            found.append("HALTED")
        unique: List[str] = []
        for trigger in found:
            if trigger in self.events and trigger not in unique:
                unique.append(trigger)
        return unique

    def _compose(self, trigger: str, event: Mapping[str, object], state: Mapping[str, object]) -> Notification:
        workspace = self.workspace
        for candidate in (event.get("workspace"), state.get("workspace"), state.get("workspace_root")):
            if workspace is None and isinstance(candidate, str) and candidate.strip():
                workspace = candidate.strip()
        status = None
        for candidate in (event.get("to") if event.get("kind") == "status" else None, event.get("status"), state.get("status")):
            if isinstance(candidate, str) and candidate:
                status = candidate
                break
        if trigger in STATUS_TRIGGERS and event.get("kind") in ("human_request", "completed", "halted"):
            status = status or trigger
        label = os.path.basename(workspace.rstrip("/\\")) if workspace else "run"
        title = f"Sudarshan {_TITLE_FOR.get(trigger, trigger)}: {label}"
        lines: List[str] = []
        if workspace:
            lines.append(f"Workspace: {workspace}")
        status_line = f"Status: {status or 'unknown'}"
        phase = event.get("phase") or state.get("phase")
        if isinstance(phase, str) and phase:
            status_line += f" | phase {phase}"
        step = event.get("step", state.get("step"))
        if isinstance(step, int) and not isinstance(step, bool):
            status_line += f" | step {step}"
        lines.append(status_line)
        if event.get("kind") == "signal":
            source = _mapping(event.get("detail")).get("source")
            signal_line = f"Signal: {_signal_name(event)}"
            if isinstance(source, str) and source:
                signal_line += f" from {_one_line(source, 80)}"
            lines.append(signal_line)
        question = _question(event, state)
        if question and (trigger in ("WAITING_HUMAN", "HAAS_REQUEST") or status == "WAITING_HUMAN"):
            lines.append(f"Question: {question}")
        reason = _reason(trigger, event, state)
        if reason:
            lines.append(f"{reason[0]}: {reason[1]}")
        lines.extend(_cost_lines(event, state))
        if trigger == "summary" and isinstance(event.get("kind"), str):
            lines.append(f"Last event: {_one_line(event['kind'], 60)}")
        if trigger == "WAITING_HUMAN" and workspace and not phase:
            lines.append(f'Answer with: sudarshan input --workspace "{workspace}" --value "<answer>"')
        return Notification(
            title=self._redact(_one_line(title, 200)),
            body=self._redact("\n".join(lines)[:3500]),
            level=_LEVEL_FOR.get(trigger, "warning"),
            event=trigger,
            workspace=workspace,
            status=status,
            timestamp=_utc_now(),
        )


__all__ = [
    "DEFAULT_EVENTS",
    "DiscordSink",
    "EmailSink",
    "ENV_SHORTCUTS",
    "Notification",
    "NotificationSink",
    "Notifier",
    "NtfySink",
    "SlackSink",
    "WebhookSink",
    "validate_webhook_url",
]
