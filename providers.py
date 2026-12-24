#!/usr/bin/env python3
"""Provider-neutral model boundary with stdlib HTTP adapters, Bedrock, and presets.

Every adapter normalizes response text, token usage (including the cached,
cache-write, and reasoning subsets), retryability, ``Retry-After``, secret
redaction, and response-size limits behind the :class:`Provider` protocol.
Provider payloads and headers are untrusted input. HTTP adapters never follow
redirects, so credentials only ever reach the configured endpoint.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, Union
from urllib.parse import quote, quote_plus, unquote, urlencode, urljoin, urlparse

from process_runner import run_bounded_process

MAX_RETRY_AFTER_SECONDS = 3600.0
_TRANSIENT_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
_MAX_MESSAGE_CHARS = 1000
_MAX_LABEL_CHARS = 100
_READ_CHUNK_BYTES = 65536


@dataclass(frozen=True)
class ModelResponse:
    text: str
    input_tokens: int = 0  # all prompt tokens, including cached and cache-write
    output_tokens: int = 0  # all completion tokens, including reasoning
    provider: str = "unknown"
    model: str = "unknown"
    cached_input_tokens: int = 0  # subset of input_tokens read from cache
    cache_write_input_tokens: int = 0  # subset of input_tokens written to cache
    reasoning_tokens: int = 0  # subset of output_tokens
    finish_reason: Optional[str] = None
    service_tier: Optional[str] = None
    latency_seconds: Optional[float] = None


class Provider(Protocol):
    model: str

    def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
    ) -> ModelResponse:
        ...


def _coerce_count(value: object) -> int:
    """Return a non-negative token count from an untrusted value, or 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else 0
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return 0
    return 0


def _bounded_delay(value: object) -> Optional[float]:
    """Return a retry delay in seconds, capped at one hour; None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        delay = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(delay) or delay < 0:
        return None
    return min(delay, MAX_RETRY_AFTER_SECONDS)


def _status_code(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        code = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return code if 100 <= code <= 999 else None


class ProviderError(RuntimeError):
    """A failed provider call.

    ``retryable`` tells the caller whether backing off and retrying can help.
    The token fields carry usage the provider reported for the failed call so
    it can still be charged. ``retry_after_seconds`` is capped at one hour.
    Read ``cached_input_tokens`` and ``cache_write_input_tokens`` with
    ``getattr(error, name, 0)`` so errors from older code keep working.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retryable: bool = False,
        retry_after_seconds: Optional[float] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
        cache_write_input_tokens: int = 0,
    ) -> None:
        super().__init__(message)
        self.status_code = _status_code(status_code) if status_code is not None else None
        self.retryable = bool(retryable)
        self.retry_after_seconds = _bounded_delay(retry_after_seconds)
        self.input_tokens = _coerce_count(input_tokens)
        self.output_tokens = _coerce_count(output_tokens)
        self.cached_input_tokens = _coerce_count(cached_input_tokens)
        self.cache_write_input_tokens = _coerce_count(cache_write_input_tokens)


@dataclass(frozen=True)
class _Usage:
    """Normalized usage: cache counts are subsets of input, reasoning of output."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    reasoning_tokens: int = 0

    @classmethod
    def of(
        cls,
        *,
        input_tokens: object = 0,
        output_tokens: object = 0,
        cached: object = 0,
        cache_write: object = 0,
        reasoning: object = 0,
    ) -> "_Usage":
        cached_count = _coerce_count(cached)
        write_count = _coerce_count(cache_write)
        reasoning_count = _coerce_count(reasoning)
        return cls(
            input_tokens=max(_coerce_count(input_tokens), cached_count + write_count),
            output_tokens=max(_coerce_count(output_tokens), reasoning_count),
            cached_input_tokens=cached_count,
            cache_write_input_tokens=write_count,
            reasoning_tokens=reasoning_count,
        )

    def error(
        self, message: str, *, retryable: bool, status_code: Optional[int] = None
    ) -> ProviderError:
        return ProviderError(
            message,
            status_code=status_code,
            retryable=retryable,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_input_tokens=self.cache_write_input_tokens,
        )

    def response(self, text: str, **fields: object) -> ModelResponse:
        return ModelResponse(
            text=text,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_input_tokens=self.cache_write_input_tokens,
            reasoning_tokens=self.reasoning_tokens,
            **fields,  # type: ignore[arg-type]
        )


def _redact(value: object, secrets: Union[str, Sequence[str], None]) -> str:
    """Return ``value`` as text with every secret (and its escaped forms) removed."""
    if isinstance(secrets, str):
        secrets = (secrets,)
    message = str(value) if value is not None else ""
    if not message:
        message = "provider request failed"
    variants = set()
    for secret in secrets or ():
        if isinstance(secret, str) and secret:
            variants.update(
                {secret, json.dumps(secret)[1:-1], quote(secret, safe=""), quote_plus(secret)}
            )
    for variant in sorted((item for item in variants if item), key=len, reverse=True):
        message = message.replace(variant, "<redacted>")
    return message[:_MAX_MESSAGE_CHARS]


def _short_text(value: object, limit: int = _MAX_LABEL_CHARS) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()[:limit]
    return None


def _is_loopback_host(host: Optional[str]) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_http_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("provider base_url is required")
    base_url = base_url.strip()
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in base_url):
        raise ValueError("provider base_url must not contain whitespace or control characters")
    parsed = urlparse(base_url)
    if parsed.username or parsed.password:
        raise ValueError("credentials are not allowed in base_url")
    if not parsed.hostname:
        raise ValueError("provider endpoint requires a hostname")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("provider base_url has an invalid port") from None
    if port == 0:
        raise ValueError("provider base_url has an invalid port")
    if parsed.query or parsed.fragment:
        raise ValueError("provider base_url must not contain a query or fragment")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and _is_loopback_host(parsed.hostname)
    ):
        raise ValueError("provider endpoint must use HTTPS unless it is localhost")
    return base_url.rstrip("/")


_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_OPTION_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


def _validate_headers(headers: Optional[Mapping[str, str]]) -> Dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise ValueError("extra_headers must be a mapping of header names to values")
    validated: Dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME.match(name):
            raise ValueError(f"invalid extra header name: {name!r}")
        if not isinstance(value, str) or any(character in value for character in "\r\n\x00"):
            raise ValueError(f"extra header {name} must have a single-line text value")
        validated[name] = value
    return validated


def _optional_token(name: str, value: Optional[str]) -> Optional[str]:
    """Validate a short option value such as a reasoning effort or service tier."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not _OPTION_TOKEN.match(value.strip()):
        raise ValueError(
            f"{name} must be a short token of letters, digits, '.', '_' or '-' (for example 'high')"
        )
    return value.strip()


def _validate_secret(name: str, value: Optional[str]) -> str:
    """Strip a credential and reject characters that would break or inject headers."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = value.strip()
    if any(ord(character) < 0x21 or ord(character) == 0x7F for character in value):
        raise ValueError(f"{name} must not contain whitespace or control characters")
    return value


def _positive_timeout(value: object) -> float:
    try:
        timeout = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        raise ValueError("timeout_seconds must be positive and finite") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout_seconds must be positive and finite")
    return timeout


def _positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _header(headers: object, name: str) -> Optional[str]:
    """Case-insensitive header lookup for HTTPMessage objects and plain mappings."""
    if headers is None:
        return None
    value = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
    if value is None and isinstance(headers, Mapping):
        wanted = name.lower()
        for key, candidate in headers.items():
            if isinstance(key, str) and key.lower() == wanted:
                value = candidate
                break
    return value if isinstance(value, str) else None


def _parse_retry_after(value: Optional[str], *, now: Optional[float] = None) -> Optional[float]:
    """Parse ``Retry-After`` as seconds or an HTTP date; reject negative or NaN, cap at 3600."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return _bounded_delay(float(text))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if retry_at is None:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
    current = time.time() if now is None else now
    try:
        return _bounded_delay(max(0.0, retry_at.timestamp() - current))
    except (OverflowError, OSError, ValueError):
        return None


def _retry_after_from_headers(headers: object) -> Optional[float]:
    """Honor ``retry-after-ms`` first, then ``Retry-After``."""
    milliseconds = _header(headers, "retry-after-ms")
    if milliseconds is not None:
        try:
            delay = _bounded_delay(float(milliseconds.strip()) / 1000.0)
        except ValueError:
            delay = None
        if delay is not None:
            return delay
    return _parse_retry_after(_header(headers, "Retry-After"))


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Raise a permanent error instead of following a redirect.

    urllib would resend the request, including credential headers, to the
    redirect target. Raising here means nothing is sent anywhere else.
    """

    def __init__(self, label: str, secrets: Sequence[str]) -> None:
        super().__init__()
        self._label = label
        self._secrets = tuple(secrets)

    def _refuse(self, req, fp, code, msg, headers):  # urllib handler signature
        target = ""
        location = _header(headers, "Location") or _header(headers, "URI") or ""
        try:
            parsed = urlparse(urljoin(req.full_url, location))
            if parsed.scheme and parsed.hostname:
                target = f" to {parsed.scheme}://{parsed.netloc.rpartition('@')[2]}"
        except ValueError:
            target = ""
        try:
            fp.close()
        except (OSError, http.client.HTTPException):
            pass
        message = (
            f"{self._label} endpoint answered HTTP {code} with a redirect{target}; "
            "redirects are refused so credentials are never forwarded (check the base URL)"
        )
        raise ProviderError(
            _redact(message, self._secrets), status_code=int(code), retryable=False
        )

    http_error_301 = http_error_302 = http_error_303 = _refuse
    http_error_307 = http_error_308 = _refuse


def _read_capped(stream: object, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes so callers can detect oversized bodies."""
    chunks: List[bytes] = []
    total = 0
    while total <= limit:
        chunk = stream.read(min(_READ_CHUNK_BYTES, limit + 1 - total))  # type: ignore[attr-defined]
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _error_details(raw: bytes) -> Tuple[str, Tuple[str, ...]]:
    """Return (message, error kinds) from an untrusted error body.

    Kinds are the string ``type``/``code``/``status``/``__type`` values found
    in the body, used to classify vendor errors such as ``overloaded_error``.
    """
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        text = raw.decode("utf-8", errors="replace").strip()
        return (text or "no error details"), ()
    kinds: List[str] = []
    sources = [payload] if isinstance(payload, dict) else []
    error = payload.get("error", payload) if isinstance(payload, dict) else payload
    if isinstance(error, dict) and error is not payload:
        sources.insert(0, error)
    for source in sources:
        for key in ("type", "code", "status", "__type"):
            kind = _short_text(source.get(key))
            if kind and kind not in kinds:
                kinds.append(kind)
    if isinstance(error, dict):
        message = (
            error.get("message")
            or error.get("Message")
            or error.get("detail")
            or (payload.get("message") if isinstance(payload, dict) else None)
            or error
        )
    else:
        message = error
    if not isinstance(message, str):
        message = json.dumps(message, ensure_ascii=False, default=str)
    return (message.strip() or "no error details"), tuple(kinds)


def _describe_network_error(exc: BaseException) -> str:
    reason: object = exc
    if isinstance(exc, urllib.error.URLError) and getattr(exc, "reason", None) is not None:
        reason = exc.reason
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "timed out"
    text = str(reason).strip()
    name = type(reason).__name__ if isinstance(reason, BaseException) else "error"
    return f"{name}: {text}" if text else name


_NETWORK_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    ssl.SSLError,
    ConnectionError,
    socket.timeout,
    TimeoutError,
    OSError,
)

_ErrorClassifier = Callable[[int, bytes, object], ProviderError]


def _send_json(
    *,
    label: str,
    endpoint: str,
    body: bytes,
    headers: Mapping[str, str],
    timeout_seconds: float,
    max_response_bytes: int,
    secrets: Sequence[str],
    classify: _ErrorClassifier,
) -> Tuple[Dict[str, object], float]:
    """POST ``body`` and return (decoded JSON object, latency in seconds).

    HTTP errors go through ``classify``. Network failures, timeouts, TLS
    errors, and truncated bodies are retryable. Redirects are refused.
    """
    request = urllib.request.Request(endpoint, data=body, headers=dict(headers), method="POST")
    opener = urllib.request.build_opener(_RefuseRedirects(label, secrets))
    started = time.monotonic()
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            raw = _read_capped(response, max_response_bytes)
            declared_length = _header(response.headers, "Content-Length")
            if "chunked" in (_header(response.headers, "Transfer-Encoding") or "").lower():
                declared_length = None  # chunked bodies raise IncompleteRead when cut short
    except ProviderError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            error_body = _read_capped(exc, max_response_bytes)
        except _NETWORK_ERRORS:
            error_body = b""
        finally:
            exc.close()
        if 300 <= status < 400:
            raise ProviderError(
                f"{label} endpoint answered HTTP {status}; redirects are refused",
                status_code=status,
                retryable=False,
            ) from None
        if len(error_body) > max_response_bytes:
            error_body = b"provider error response exceeded the size limit"
        raise classify(status, error_body, exc.headers) from None
    except _NETWORK_ERRORS as exc:
        detail = _redact(_describe_network_error(exc), secrets)
        raise ProviderError(f"{label} network error: {detail}", retryable=True) from None
    latency = time.monotonic() - started
    if len(raw) > max_response_bytes:
        raise ProviderError(f"{label} response exceeded the size limit", retryable=False)
    expected = _coerce_count(declared_length) if declared_length is not None else None
    if expected is not None and len(raw) < expected:
        raise ProviderError(
            f"{label} response was truncated ({len(raw)} of {expected} bytes)", retryable=True
        )
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ProviderError(f"malformed {label} JSON response", retryable=False) from None
    if not isinstance(data, dict):
        raise ProviderError(f"malformed {label} JSON response", retryable=False)
    return data, latency


def _classify_http_error(
    *,
    label: str,
    status: int,
    raw: bytes,
    headers: object,
    secrets: Sequence[str],
    retryable_kinds: frozenset = frozenset(),
    permanent_kinds: frozenset = frozenset(),
) -> ProviderError:
    """Build the ProviderError for an HTTP error status.

    Transient statuses (408, 409, 425, 429, 5xx gateway codes, 529) are
    retryable unless the body names a permanent kind; a retryable kind such
    as ``overloaded_error`` is retryable whatever the status.
    """
    message, kinds = _error_details(raw)
    retryable = status in _TRANSIENT_STATUS_CODES
    if any(kind in permanent_kinds for kind in kinds):
        retryable = False
    if any(kind in retryable_kinds for kind in kinds):
        retryable = True
    return ProviderError(
        _redact(f"{label} HTTP {status}: {message}", secrets),
        status_code=status,
        retryable=retryable,
        retry_after_seconds=_retry_after_from_headers(headers),
    )


def _text_from_parts(parts: object, *, text_types: Sequence[str] = ("text", "output_text")) -> str:
    """Join visible text from a list of content parts, skipping reasoning parts."""
    if not isinstance(parts, list):
        return ""
    texts = []
    for part in parts:
        if not isinstance(part, dict) or part.get("thought") is True:
            continue
        kind = part.get("type")
        if kind is not None and kind not in text_types:
            continue
        text = part.get("text")
        if isinstance(text, str):
            texts.append(text)
    return "".join(texts)


def _openai_usage(raw: object) -> _Usage:
    if not isinstance(raw, dict):
        return _Usage()
    prompt_details = raw.get("prompt_tokens_details") or raw.get("input_tokens_details")
    completion_details = raw.get("completion_tokens_details") or raw.get("output_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    completion_details = completion_details if isinstance(completion_details, dict) else {}
    cached = prompt_details.get("cached_tokens")
    if cached is None:  # DeepSeek and Moonshot report cache hits at the top level
        cached = raw.get("prompt_cache_hit_tokens", raw.get("cached_tokens"))
    return _Usage.of(
        input_tokens=raw.get("prompt_tokens", raw.get("input_tokens")),
        output_tokens=raw.get("completion_tokens", raw.get("output_tokens")),
        cached=cached,
        cache_write=prompt_details.get("cache_write_tokens"),
        reasoning=completion_details.get("reasoning_tokens"),
    )


def _validate_extra_body(extra_body: Optional[Mapping[str, object]]) -> Dict[str, object]:
    if extra_body is None:
        return {}
    if not isinstance(extra_body, Mapping):
        raise ValueError("extra_body must be a JSON object")
    if any(not isinstance(key, str) for key in extra_body):
        raise ValueError("extra_body keys must be strings")
    protected = sorted(set(extra_body) & {"model", "messages"})
    if protected:
        raise ValueError(f"extra_body must not override {', '.join(protected)}")
    if extra_body.get("stream"):
        raise ValueError("extra_body must not enable streaming; one JSON response is expected")
    try:
        return json.loads(json.dumps(dict(extra_body), allow_nan=False))
    except (TypeError, ValueError):
        raise ValueError("extra_body must be JSON-serializable") from None


_API_VERSION_CHARACTERS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)


class OpenAICompatibleProvider:
    """Call any OpenAI-compatible ``/chat/completions`` endpoint.

    ``reasoning_effort`` and ``service_tier`` are sent as top-level fields when
    set. ``extra_body`` is merged into the request last but may not set
    ``model`` or ``messages`` or enable streaming. ``omit_temperature`` leaves
    ``temperature`` out for models that only accept the default.
    ``max_tokens_field`` is ``max_tokens`` or ``max_completion_tokens``.
    """

    _TRANSIENT_STATUS_CODES = _TRANSIENT_STATUS_CODES
    _PROVIDER_LABEL = "openai-compatible"
    _PERMANENT_ERROR_KINDS = frozenset({"insufficient_quota"})
    MAX_TOKENS_FIELDS = ("max_tokens", "max_completion_tokens")

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        api_version: Optional[str] = None,
        json_response: bool = False,
        timeout_seconds: float = 120.0,
        extra_headers: Optional[Dict[str, str]] = None,
        max_response_bytes: int = 4_000_000,
        reasoning_effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        extra_body: Optional[Dict[str, object]] = None,
        omit_temperature: bool = False,
        max_tokens_field: str = "max_tokens",
    ) -> None:
        if not base_url or not model or not isinstance(model, str):
            raise ValueError("base_url and model are required")
        timeout = _positive_timeout(timeout_seconds)
        _positive_int("max_response_bytes", max_response_bytes)
        if api_version is not None and (
            not isinstance(api_version, str)
            or not api_version
            or any(character not in _API_VERSION_CHARACTERS for character in api_version)
        ):
            raise ValueError(
                "api_version must contain only letters, digits, dots, underscores, and hyphens"
            )
        if max_tokens_field not in self.MAX_TOKENS_FIELDS:
            raise ValueError("max_tokens_field must be 'max_tokens' or 'max_completion_tokens'")
        self.api_key = _validate_secret("api_key", api_key)
        self.base_url = _validate_http_base_url(base_url)
        self.model = model
        self.api_version = api_version
        self.json_response = bool(json_response)
        self.timeout_seconds = timeout
        self.extra_headers = _validate_headers(extra_headers)
        self.max_response_bytes = int(max_response_bytes)
        self.reasoning_effort = _optional_token("reasoning_effort", reasoning_effort)
        self.service_tier = _optional_token("service_tier", service_tier)
        self.extra_body = _validate_extra_body(extra_body)
        self.omit_temperature = bool(omit_temperature)
        self.max_tokens_field = max_tokens_field

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(base_url={self.base_url!r}, "
            f"model={self.model!r}, api_key='<redacted>')"
        )

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            endpoint = self.base_url
        else:
            endpoint = f"{self.base_url}/chat/completions"
        if self.api_version:
            return f"{endpoint}?{urlencode({'api-version': self.api_version})}"
        return endpoint

    def _secrets(self) -> Tuple[str, ...]:
        header_values = tuple(value for value in self.extra_headers.values() if len(value) >= 4)
        return tuple(item for item in (self.api_key, *header_values) if item)

    def _request_headers(self, body: bytes) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        return headers

    def _classify(self, status: int, raw: bytes, headers: object) -> ProviderError:
        return _classify_http_error(
            label=self._PROVIDER_LABEL,
            status=status,
            raw=raw,
            headers=headers,
            secrets=self._secrets(),
            permanent_kinds=self._PERMANENT_ERROR_KINDS,
        )

    def _payload(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_output_tokens: Optional[int],
    ) -> Dict[str, object]:
        payload: Dict[str, object] = {"model": self.model, "messages": messages}
        if not self.omit_temperature:
            payload["temperature"] = temperature
        if max_output_tokens is not None:
            limit = int(max_output_tokens)
            if limit < 1:
                raise ValueError("max_output_tokens must be positive")
            payload[self.max_tokens_field] = limit
        if self.json_response:
            payload["response_format"] = {"type": "json_object"}
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if self.service_tier:
            payload["service_tier"] = self.service_tier
        payload.update(
            {key: value for key, value in self.extra_body.items() if key not in {"model", "messages"}}
        )
        return payload

    def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
    ) -> ModelResponse:
        if not messages:
            raise ValueError("messages must not be empty")
        body = json.dumps(self._payload(messages, temperature, max_output_tokens)).encode("utf-8")
        data, latency = _send_json(
            label=self._PROVIDER_LABEL,
            endpoint=self.endpoint,
            body=body,
            headers=self._request_headers(body),
            timeout_seconds=self.timeout_seconds,
            max_response_bytes=self.max_response_bytes,
            secrets=self._secrets(),
            classify=self._classify,
        )
        return self._parse(data, latency)

    def _parse(self, data: Dict[str, object], latency: float) -> ModelResponse:
        label = self._PROVIDER_LABEL
        usage = _openai_usage(data.get("usage"))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise usage.error(f"malformed {label} response: no choices", retryable=False)
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise usage.error(f"malformed {label} response: no message", retryable=False)
        finish_reason = _short_text(choice.get("finish_reason"))
        content = message.get("content")  # reasoning_content is never used as text
        if isinstance(content, list):
            content = _text_from_parts(content)
        if content is not None and not isinstance(content, str):
            raise usage.error(f"malformed {label} response: content is not text", retryable=False)
        if not content or not content.strip():
            raise self._empty_content_error(usage, message, finish_reason)
        return usage.response(
            content,
            provider=label,
            model=self.model,
            finish_reason=finish_reason,
            service_tier=_short_text(data.get("service_tier")) or self.service_tier,
            latency_seconds=latency,
        )

    def _empty_content_error(
        self, usage: _Usage, message: Dict[str, object], finish_reason: Optional[str]
    ) -> ProviderError:
        label = self._PROVIDER_LABEL
        if (
            message.get("tool_calls")
            or message.get("function_call")
            or finish_reason in {"tool_calls", "function_call"}
        ):
            return usage.error(
                f"{label} returned tool calls instead of text content; Sudarshan needs the "
                "JSON action in the message content, so disable tool calling for this model",
                retryable=False,
            )
        if finish_reason == "length":
            return usage.error(
                f"{label} exhausted the output limit before returning visible content "
                f"(finish_reason=length, {usage.reasoning_tokens} reasoning tokens)",
                retryable=True,
            )
        if finish_reason == "content_filter":
            return usage.error(
                f"{label} withheld the response (finish_reason=content_filter)", retryable=False
            )
        return usage.error(
            f"malformed {label} response: empty content (finish_reason={finish_reason or 'none'})",
            retryable=False,
        )


def _split_system_messages(
    messages: List[Dict[str, str]],
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Return (system texts, [(role, text)]) after validating roles and content."""
    if not messages:
        raise ValueError("messages must not be empty")
    system_parts: List[str] = []
    turns: List[Tuple[str, str]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("message content must be text")
        if role == "system":
            system_parts.append(content)
        elif role in {"user", "assistant"}:
            turns.append((str(role), content))
        else:
            raise ValueError(f"unsupported message role: {role!r}")
    if not turns:
        raise ValueError("at least one user or assistant message is required")
    return system_parts, turns


class AnthropicProvider:
    """Native adapter for Anthropic's Messages API."""

    _PROVIDER_LABEL = "anthropic"
    _RETRYABLE_ERROR_KINDS = frozenset({"overloaded_error"})

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.anthropic.com",
        timeout_seconds: float = 120.0,
        default_max_output_tokens: int = 8192,
        anthropic_version: str = "2023-06-01",
        max_response_bytes: int = 4_000_000,
    ) -> None:
        if not api_key or not model or not isinstance(model, str):
            raise ValueError("api_key and model are required")
        self.timeout_seconds = _positive_timeout(timeout_seconds)
        self.default_max_output_tokens = _positive_int(
            "default_max_output_tokens", default_max_output_tokens
        )
        self.max_response_bytes = _positive_int("max_response_bytes", max_response_bytes)
        if _optional_token("anthropic_version", anthropic_version) is None:
            raise ValueError("anthropic_version is required")
        self.api_key = _validate_secret("api_key", api_key)
        self.model = model
        self.base_url = _validate_http_base_url(base_url)
        self.anthropic_version = anthropic_version.strip()

    def __repr__(self) -> str:
        return (
            f"AnthropicProvider(base_url={self.base_url!r}, "
            f"model={self.model!r}, api_key='<redacted>')"
        )

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/v1/messages"):
            return self.base_url
        return f"{self.base_url}/v1/messages"

    def _classify(self, status: int, raw: bytes, headers: object) -> ProviderError:
        return _classify_http_error(
            label=self._PROVIDER_LABEL,
            status=status,
            raw=raw,
            headers=headers,
            secrets=(self.api_key,),
            retryable_kinds=self._RETRYABLE_ERROR_KINDS,
        )

    def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
    ) -> ModelResponse:
        system_parts, turns = _split_system_messages(messages)
        output_limit = max_output_tokens or self.default_max_output_tokens
        if output_limit < 1:
            raise ValueError("max_output_tokens must be positive")
        payload: Dict[str, object] = {
            "model": self.model,
            "max_tokens": int(output_limit),
            "messages": [{"role": role, "content": text} for role, text in turns],
            "temperature": temperature,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        data, latency = _send_json(
            label=self._PROVIDER_LABEL,
            endpoint=self.endpoint,
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": self.anthropic_version,
            },
            timeout_seconds=self.timeout_seconds,
            max_response_bytes=self.max_response_bytes,
            secrets=(self.api_key,),
            classify=self._classify,
        )
        return self._parse(data, latency)

    def _parse(self, data: Dict[str, object], latency: float) -> ModelResponse:
        raw_usage = data.get("usage")
        raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
        cache_write = _coerce_count(raw_usage.get("cache_creation_input_tokens"))
        cache_read = _coerce_count(raw_usage.get("cache_read_input_tokens"))
        usage = _Usage.of(
            input_tokens=_coerce_count(raw_usage.get("input_tokens")) + cache_write + cache_read,
            output_tokens=raw_usage.get("output_tokens"),
            cached=cache_read,
            cache_write=cache_write,
        )
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise usage.error("malformed Anthropic response: no content blocks", retryable=False)
        text = _text_from_parts(blocks, text_types=("text",))  # thinking blocks are skipped
        stop_reason = _short_text(data.get("stop_reason"))
        if not text.strip():
            if stop_reason == "max_tokens":
                raise usage.error(
                    "Anthropic exhausted the output limit before returning visible text "
                    "(stop_reason=max_tokens)",
                    retryable=True,
                )
            if stop_reason == "tool_use":
                raise usage.error(
                    "Anthropic returned a tool call instead of text; Sudarshan needs the "
                    "JSON action as text",
                    retryable=False,
                )
            raise usage.error(
                f"malformed Anthropic response: empty text (stop_reason={stop_reason or 'none'})",
                retryable=False,
            )
        return usage.response(
            text,
            provider="anthropic",
            model=self.model,
            finish_reason=stop_reason,
            service_tier=_short_text(raw_usage.get("service_tier")),
            latency_seconds=latency,
        )


_GEMINI_BLOCKED_REASONS = frozenset({"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"})


class GeminiProvider:
    """Native adapter for Google's Gemini generateContent API."""

    _PROVIDER_LABEL = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        timeout_seconds: float = 120.0,
        default_max_output_tokens: int = 8192,
        max_response_bytes: int = 4_000_000,
    ) -> None:
        if not api_key or not model or not isinstance(model, str):
            raise ValueError("api_key and model are required")
        self.timeout_seconds = _positive_timeout(timeout_seconds)
        self.default_max_output_tokens = _positive_int(
            "default_max_output_tokens", default_max_output_tokens
        )
        self.max_response_bytes = _positive_int("max_response_bytes", max_response_bytes)
        self.api_key = _validate_secret("api_key", api_key)
        self.model = model.removeprefix("models/")
        self.base_url = _validate_http_base_url(base_url)

    def __repr__(self) -> str:
        return (
            f"GeminiProvider(base_url={self.base_url!r}, "
            f"model={self.model!r}, api_key='<redacted>')"
        )

    @property
    def endpoint(self) -> str:
        model = quote(self.model, safe="-_.")
        return f"{self.base_url}/models/{model}:generateContent"

    def _classify(self, status: int, raw: bytes, headers: object) -> ProviderError:
        return _classify_http_error(
            label=self._PROVIDER_LABEL,
            status=status,
            raw=raw,
            headers=headers,
            secrets=(self.api_key,),
        )

    def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
    ) -> ModelResponse:
        system_parts, turns = _split_system_messages(messages)
        output_limit = max_output_tokens or self.default_max_output_tokens
        if output_limit < 1:
            raise ValueError("max_output_tokens must be positive")
        payload: Dict[str, object] = {
            "contents": [
                {"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]}
                for role, text in turns
            ],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": int(output_limit),
                "responseMimeType": "application/json",
            },
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        data, latency = _send_json(
            label=self._PROVIDER_LABEL,
            endpoint=self.endpoint,
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-goog-api-key": self.api_key,
            },
            timeout_seconds=self.timeout_seconds,
            max_response_bytes=self.max_response_bytes,
            secrets=(self.api_key,),
            classify=self._classify,
        )
        return self._parse(data, latency)

    def _parse(self, data: Dict[str, object], latency: float) -> ModelResponse:
        raw_usage = data.get("usageMetadata")
        raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
        thoughts = _coerce_count(raw_usage.get("thoughtsTokenCount"))
        usage = _Usage.of(
            input_tokens=raw_usage.get("promptTokenCount"),  # includes cached content
            output_tokens=_coerce_count(raw_usage.get("candidatesTokenCount")) + thoughts,
            cached=raw_usage.get("cachedContentTokenCount"),
            reasoning=thoughts,
        )
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            feedback = data.get("promptFeedback")
            block_reason = _short_text(feedback.get("blockReason")) if isinstance(feedback, dict) else None
            if block_reason:
                raise usage.error(
                    f"Gemini blocked the prompt (blockReason={block_reason})", retryable=False
                )
            raise usage.error("malformed Gemini response: no candidates", retryable=False)
        candidate = candidates[0]
        finish_reason = _short_text(candidate.get("finishReason"))
        if finish_reason in _GEMINI_BLOCKED_REASONS:
            raise usage.error(
                f"Gemini stopped the response (finishReason={finish_reason})", retryable=False
            )
        content = candidate.get("content")
        text = _text_from_parts(content.get("parts") if isinstance(content, dict) else None)
        if not text.strip():
            if finish_reason == "MAX_TOKENS":
                raise usage.error(
                    "Gemini exhausted the output limit before returning visible text "
                    f"(finishReason=MAX_TOKENS, {usage.reasoning_tokens} thinking tokens)",
                    retryable=True,
                )
            raise usage.error(
                f"malformed Gemini response: empty text (finishReason={finish_reason or 'none'})",
                retryable=False,
            )
        return usage.response(
            text,
            provider="gemini",
            model=self.model,
            finish_reason=finish_reason,
            latency_seconds=latency,
        )


_AMZ_DATE = re.compile(r"\d{8}T\d{6}Z\Z")
_SIGV4_UNSIGNED_HEADERS = frozenset(
    {"authorization", "connection", "content-length", "expect", "user-agent", "x-amzn-trace-id"}
)
_SIGV4_MANAGED_HEADERS = frozenset(
    {"authorization", "host", "x-amz-content-sha256", "x-amz-date", "x-amz-security-token"}
)


def _sigv4_canonical_query(query: str) -> str:
    pairs = []
    for item in query.split("&"):
        if not item:
            continue
        key, _, value = item.partition("=")
        pairs.append(
            (quote(unquote(key), safe="-_.~"), quote(unquote(value), safe="-_.~"))
        )
    return "&".join(f"{key}={value}" for key, value in sorted(pairs))


def _hmac_sha256(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def sigv4_sign(
    method: str,
    url: str,
    *,
    region: str,
    service: str,
    access_key_id: str,
    secret_access_key: str,
    headers: Optional[Mapping[str, str]] = None,
    body: bytes = b"",
    session_token: Optional[str] = None,
    amz_date: Optional[str] = None,
    content_sha256_header: bool = True,
) -> Dict[str, str]:
    """Sign one request with AWS Signature Version 4 and return the headers to send.

    The result is ``headers`` plus ``Host``, ``X-Amz-Date``,
    ``X-Amz-Content-Sha256`` (unless ``content_sha256_header`` is False),
    ``X-Amz-Security-Token`` when ``session_token`` is set, and
    ``Authorization``. Every header in the result except transport headers
    such as ``User-Agent`` is signed. Path segments are encoded a second time,
    as SigV4 requires for every service except S3. ``amz_date`` defaults to now.
    """
    if not access_key_id or not secret_access_key:
        raise ValueError("SigV4 signing requires an access key id and a secret access key")
    for name, value in (("region", region), ("service", service)):
        if not isinstance(value, str) or not _OPTION_TOKEN.match(value):
            raise ValueError(f"SigV4 {name} must be a short token such as us-east-1")
    if amz_date is None:
        amz_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    elif not isinstance(amz_date, str) or not _AMZ_DATE.match(amz_date):
        raise ValueError("amz_date must use the form 20150830T123600Z")
    parsed = urlparse(url)
    host = parsed.netloc.rpartition("@")[2]
    if not parsed.scheme or not host:
        raise ValueError("SigV4 signing requires an absolute URL")
    payload_hash = hashlib.sha256(body).hexdigest()
    result = {
        name: value
        for name, value in (headers or {}).items()
        if name.lower() not in _SIGV4_MANAGED_HEADERS
    }
    result["Host"] = host
    result["X-Amz-Date"] = amz_date
    if content_sha256_header:
        result["X-Amz-Content-Sha256"] = payload_hash
    if session_token:
        result["X-Amz-Security-Token"] = session_token
    canonical = {
        name.lower(): " ".join(str(value).split())
        for name, value in result.items()
        if name.lower() not in _SIGV4_UNSIGNED_HEADERS
    }
    signed_headers = ";".join(sorted(canonical))
    canonical_request = "\n".join(
        [
            method.upper(),
            quote(parsed.path or "/", safe="/~"),
            _sigv4_canonical_query(parsed.query),
            "".join(f"{name}:{canonical[name]}\n" for name in sorted(canonical)),
            signed_headers,
            payload_hash,
        ]
    )
    date_stamp = amz_date[:8]
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    key = ("AWS4" + secret_access_key).encode("utf-8")
    for part in (date_stamp, region, service, "aws4_request"):
        key = _hmac_sha256(key, part)
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    result["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return result


class _SigV4Credentials:
    """AWS credentials kept out of ``repr``, ``vars``, and error messages."""

    __slots__ = ("_access_key_id", "_secret_access_key", "_session_token")

    def __init__(self, access_key_id: str, secret_access_key: str, session_token: Optional[str]) -> None:
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._session_token = session_token

    def __repr__(self) -> str:
        return "_SigV4Credentials(<redacted>)"

    def secrets(self) -> Tuple[str, ...]:
        values = (self._secret_access_key, self._session_token, self._access_key_id)
        return tuple(value for value in values if value)

    def sign(self, url: str, headers: Mapping[str, str], body: bytes, region: str) -> Dict[str, str]:
        return sigv4_sign(
            "POST",
            url,
            region=region,
            service="bedrock",
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            headers=headers,
            body=body,
            session_token=self._session_token,
        )


_BEDROCK_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-\d\Z")
_BEDROCK_RETRYABLE_ERRORS = frozenset(
    {
        "ThrottlingException",
        "ServiceUnavailableException",
        "InternalServerException",
        "ModelNotReadyException",
        "ModelErrorException",
        "ModelTimeoutException",
    }
)
_BEDROCK_PERMANENT_ERRORS = frozenset(
    {"ValidationException", "AccessDeniedException", "ResourceNotFoundException"}
)
_BEDROCK_RETRYABLE_STATUS_CODES = _TRANSIENT_STATUS_CODES | {424}
_AWS_ERROR_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}\Z")
_AWS_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,128}\Z")


def _aws_error_type(value: Optional[str]) -> Optional[str]:
    """Return ``ThrottlingException`` from ``ThrottlingException:http://...`` or ``ns#Name``."""
    if not value:
        return None
    candidate = value.strip().split(":", 1)[0].rsplit("#", 1)[-1]
    return candidate if _AWS_ERROR_TYPE.match(candidate) else None


def _classify_bedrock_error(
    status: int, raw: bytes, headers: object, secrets: Sequence[str]
) -> ProviderError:
    message, kinds = _error_details(raw)
    error_type = _aws_error_type(_header(headers, "x-amzn-ErrorType"))
    if error_type is None:
        for kind in kinds:
            candidate = _aws_error_type(kind)
            if candidate and candidate.endswith("Exception"):
                error_type = candidate
                break
    if error_type in _BEDROCK_RETRYABLE_ERRORS:
        retryable = True
    elif error_type in _BEDROCK_PERMANENT_ERRORS:
        retryable = False
    else:
        retryable = status in _BEDROCK_RETRYABLE_STATUS_CODES
    request_id = (_header(headers, "x-amzn-RequestId") or "").strip()
    prefix = f"Bedrock HTTP {status}"
    if error_type:
        prefix += f" {error_type}"
    if _AWS_REQUEST_ID.match(request_id):
        prefix += f" (request id {request_id})"
    return ProviderError(
        _redact(f"{prefix}: {message}", secrets),
        status_code=status,
        retryable=retryable,
        retry_after_seconds=_retry_after_from_headers(headers),
    )


class _BedrockChatAdapter(OpenAICompatibleProvider):
    """The OpenAI-compatible adapter with Bedrock labels, errors, and optional SigV4."""

    _PROVIDER_LABEL = "bedrock"
    _PERMANENT_ERROR_KINDS = frozenset()

    def __init__(
        self,
        *,
        signer: Optional[_SigV4Credentials],
        region: str,
        redacted: Tuple[str, ...] = (),
        **options: object,
    ) -> None:
        super().__init__(**options)  # type: ignore[arg-type]
        self._signer = signer
        self._region = region
        self._redacted = tuple(redacted)

    def _secrets(self) -> Tuple[str, ...]:
        extra = self._signer.secrets() if self._signer is not None else ()
        return super()._secrets() + extra + self._redacted

    def _request_headers(self, body: bytes) -> Dict[str, str]:
        headers = super()._request_headers(body)
        if self._signer is None:
            return headers
        return self._signer.sign(self.endpoint, headers, body, self._region)

    def _classify(self, status: int, raw: bytes, headers: object) -> ProviderError:
        return _classify_bedrock_error(status, raw, headers, self._secrets())


class BedrockProvider:
    """Amazon Bedrock Runtime adapter (provider kind ``bedrock``).

    Transports: ``chat`` (default) calls the OpenAI-compatible Chat
    Completions endpoint ``/openai/v1/chat/completions``; ``converse`` calls
    ``/model/{modelId}/converse``. Both use
    ``https://bedrock-runtime.{region}.amazonaws.com`` unless ``endpoint_url``
    is set (HTTPS, or HTTP on loopback for tests). A Bedrock API key is sent
    as ``Authorization: Bearer``; without one, requests are signed with SigV4
    (service ``bedrock``) from the AWS credentials. ``reasoning_effort`` and
    ``service_tier`` are passed through when set. Reasoning text is never
    used as the action text.
    """

    TRANSPORTS = ("chat", "converse")

    def __init__(
        self,
        *,
        model: str,
        region: str,
        api_key: Optional[str] = None,
        transport: str = "chat",
        reasoning_effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        timeout_seconds: float = 300.0,
        endpoint_url: Optional[str] = None,  # tests point this at a local server
        aws_access_key_id: Optional[str] = None,
        aws_secret_access_key: Optional[str] = None,
        aws_session_token: Optional[str] = None,
        max_response_bytes: int = 4_000_000,
    ) -> None:
        if not isinstance(model, str) or not model:
            raise ValueError("model is required")
        if any(ord(character) < 0x21 or ord(character) == 0x7F for character in model):
            raise ValueError("model must not contain whitespace or control characters")
        if not isinstance(region, str) or not _BEDROCK_REGION.match(region):
            raise ValueError(f"region must look like us-east-1, got {str(region)[:40]!r}")
        if transport not in self.TRANSPORTS:
            raise ValueError("transport must be 'chat' or 'converse'")
        self.model = model
        self.region = region
        self.transport = transport
        self.reasoning_effort = _optional_token("reasoning_effort", reasoning_effort)
        self.service_tier = _optional_token("service_tier", service_tier)
        self.timeout_seconds = _positive_timeout(timeout_seconds)
        self.max_response_bytes = _positive_int("max_response_bytes", max_response_bytes)
        if endpoint_url is None:
            self.endpoint_url: Optional[str] = None
        else:
            try:
                self.endpoint_url = _validate_http_base_url(endpoint_url)
            except ValueError as exc:
                raise ValueError(f"endpoint_url: {exc}") from None
        self.base_url = self.endpoint_url or f"https://bedrock-runtime.{region}.amazonaws.com"
        api_key = _validate_secret("api_key", api_key)
        access_key_id = _validate_secret("aws_access_key_id", aws_access_key_id)
        secret_access_key = _validate_secret("aws_secret_access_key", aws_secret_access_key)
        session_token = _validate_secret("aws_session_token", aws_session_token)
        signer: Optional[_SigV4Credentials] = None
        if api_key:
            self.auth = "bearer"
        elif access_key_id and secret_access_key:
            self.auth = "sigv4"
            signer = _SigV4Credentials(access_key_id, secret_access_key, session_token or None)
        elif access_key_id or secret_access_key:
            raise ValueError("SigV4 needs both aws_access_key_id and aws_secret_access_key")
        else:
            raise ValueError(
                "Bedrock needs an API key (AWS_BEARER_TOKEN_BEDROCK) or AWS credentials "
                "(AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY)"
            )
        self._api_key = api_key
        self._signer = signer
        # Redact every credential given, including ones the chosen auth mode does not use.
        self._redacted = tuple(
            value for value in (api_key, secret_access_key, session_token, access_key_id) if value
        )
        self._chat: Optional[_BedrockChatAdapter] = None
        if transport == "chat":
            self._chat = _BedrockChatAdapter(
                signer=signer,
                region=region,
                redacted=self._redacted,
                api_key=api_key,
                base_url=f"{self.base_url}/openai/v1",
                model=model,
                timeout_seconds=self.timeout_seconds,
                max_response_bytes=self.max_response_bytes,
                reasoning_effort=self.reasoning_effort,
                service_tier=self.service_tier,
            )

    def __repr__(self) -> str:
        return (
            f"BedrockProvider(model={self.model!r}, region={self.region!r}, "
            f"transport={self.transport!r}, base_url={self.base_url!r}, auth={self.auth!r})"
        )

    @property
    def endpoint(self) -> str:
        if self.transport == "chat":
            return f"{self.base_url}/openai/v1/chat/completions"
        return f"{self.base_url}/model/{quote(self.model, safe='')}/converse"

    def _secrets(self) -> Tuple[str, ...]:
        return self._redacted

    def _classify(self, status: int, raw: bytes, headers: object) -> ProviderError:
        return _classify_bedrock_error(status, raw, headers, self._secrets())

    @classmethod
    def from_environment(
        cls,
        model: str,
        region: Optional[str] = None,
        transport: str = "chat",
        **options: object,
    ) -> "BedrockProvider":
        """Build a provider from ``AWS_BEARER_TOKEN_BEDROCK`` or the AWS access-key variables.

        The region comes from ``region``, then ``AWS_REGION``, then
        ``AWS_DEFAULT_REGION``. Explicit ``options`` override the environment;
        options set to None are ignored.
        """
        environ = os.environ
        resolved_region = (
            region or environ.get("AWS_REGION", "").strip() or environ.get("AWS_DEFAULT_REGION", "").strip()
        )
        if not resolved_region:
            raise ValueError(
                "Bedrock region is required; pass region or set AWS_REGION or AWS_DEFAULT_REGION"
            )
        credentials: Dict[str, object] = {}
        bearer = environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip()
        if bearer:
            credentials["api_key"] = bearer
        else:
            for option, variable in (
                ("aws_access_key_id", "AWS_ACCESS_KEY_ID"),
                ("aws_secret_access_key", "AWS_SECRET_ACCESS_KEY"),
                ("aws_session_token", "AWS_SESSION_TOKEN"),
            ):
                value = environ.get(variable, "").strip()
                if value:
                    credentials[option] = value
        credentials.update({name: value for name, value in options.items() if value is not None})
        return cls(model=model, region=resolved_region, transport=transport, **credentials)  # type: ignore[arg-type]

    def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
    ) -> ModelResponse:
        if self._chat is not None:
            return self._chat.complete(
                messages, temperature=temperature, max_output_tokens=max_output_tokens
            )
        body = json.dumps(self._converse_payload(messages, temperature, max_output_tokens))
        return self._converse(body.encode("utf-8"))

    def _converse_payload(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_output_tokens: Optional[int],
    ) -> Dict[str, object]:
        system_parts, turns = _split_system_messages(messages)
        conversation: List[Dict[str, object]] = []
        for role, text in turns:
            if conversation and conversation[-1]["role"] == role:
                conversation[-1]["content"].append({"text": text})  # type: ignore[attr-defined]
            else:
                conversation.append({"role": role, "content": [{"text": text}]})
        inference: Dict[str, object] = {"temperature": temperature}
        if max_output_tokens is not None:
            limit = int(max_output_tokens)
            if limit < 1:
                raise ValueError("max_output_tokens must be positive")
            inference["maxTokens"] = limit
        payload: Dict[str, object] = {"messages": conversation}
        if system_parts:
            payload["system"] = [{"text": text} for text in system_parts]
        payload["inferenceConfig"] = inference
        if self.reasoning_effort:
            payload["additionalModelRequestFields"] = {"reasoning_effort": self.reasoning_effort}
        if self.service_tier:
            payload["serviceTier"] = {"type": self.service_tier}
        return payload

    def _converse(self, body: bytes) -> ModelResponse:
        endpoint = self.endpoint
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._signer is not None:
            headers = self._signer.sign(endpoint, headers, body, self.region)
        else:
            headers["Authorization"] = f"Bearer {self._api_key}"
        data, latency = _send_json(
            label="bedrock",
            endpoint=endpoint,
            body=body,
            headers=headers,
            timeout_seconds=self.timeout_seconds,
            max_response_bytes=self.max_response_bytes,
            secrets=self._secrets(),
            classify=self._classify,
        )
        return self._parse_converse(data, latency)

    def _parse_converse(self, data: Dict[str, object], latency: float) -> ModelResponse:
        raw_usage = data.get("usage")
        raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
        cache_read = _coerce_count(raw_usage.get("cacheReadInputTokens"))
        cache_write = _coerce_count(raw_usage.get("cacheWriteInputTokens"))
        usage = _Usage.of(
            input_tokens=_coerce_count(raw_usage.get("inputTokens")) + cache_read + cache_write,
            output_tokens=raw_usage.get("outputTokens"),
            cached=cache_read,
            cache_write=cache_write,
        )
        output = data.get("output")
        message = output.get("message") if isinstance(output, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            raise usage.error("malformed Bedrock Converse response: no output message", retryable=False)
        text = _text_from_parts(content)  # reasoningContent blocks carry no top-level text
        stop_reason = _short_text(data.get("stopReason"))
        if stop_reason in {"guardrail_intervened", "content_filtered"}:
            raise usage.error(
                f"Bedrock blocked the response (stopReason={stop_reason})", retryable=False
            )
        if not text.strip():
            if stop_reason == "max_tokens":
                raise usage.error(
                    "Bedrock exhausted the output limit before returning visible text "
                    "(stopReason=max_tokens)",
                    retryable=True,
                )
            if stop_reason == "tool_use":
                raise usage.error(
                    "Bedrock returned a tool call instead of text; Sudarshan needs the JSON action as text",
                    retryable=False,
                )
            raise usage.error(
                f"malformed Bedrock Converse response: empty text (stopReason={stop_reason or 'none'})",
                retryable=False,
            )
        tier = data.get("serviceTier")
        tier = tier.get("type") if isinstance(tier, dict) else tier
        return usage.response(
            text,
            provider="bedrock",
            model=self.model,
            finish_reason=stop_reason,
            service_tier=_short_text(tier) or self.service_tier,
            latency_seconds=latency,
        )


_BRIDGE_COUNT_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "reasoning_tokens",
)


class CommandProvider:
    """Bridge any local agent framework through JSON stdin/stdout.

    The bridge reads ``{schema_version, model, messages, temperature,
    max_output_tokens}`` on stdin and prints ``{"text", "input_tokens",
    "output_tokens"}``, optionally with ``cached_input_tokens``,
    ``cache_write_input_tokens``, ``reasoning_tokens``, ``finish_reason``, and
    ``service_tier``. On failure it exits non-zero and prints a JSON object on
    stderr with ``error``, ``retryable``, ``status_code``,
    ``retry_after_seconds``, and optional token counts.
    """

    def __init__(
        self,
        *,
        command: Sequence[str],
        model: str,
        timeout_seconds: float = 120.0,
        cwd: Optional[str] = None,
        max_response_chars: int = 1_000_000,
    ) -> None:
        if isinstance(command, (str, bytes)) or not command or any(
            not isinstance(value, str) or not value for value in command
        ):
            raise ValueError("command provider requires a non-empty argument array")
        if not model:
            raise ValueError("model is required")
        if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
            raise ValueError("timeout must be positive and finite")
        if max_response_chars < 1:
            raise ValueError("timeout and response cap must be positive")
        self.command = list(command)
        self.model = model
        self.timeout_seconds = float(timeout_seconds)
        self.cwd = os.path.abspath(cwd) if cwd else None
        self.max_response_chars = int(max_response_chars)

    def __repr__(self) -> str:
        return (
            f"CommandProvider(executable={os.path.basename(self.command[0])!r}, "
            f"model={self.model!r})"
        )

    @staticmethod
    def _bridge_error(stderr: str, returncode: int) -> ProviderError:
        try:
            payload = json.loads(stderr)
            if not isinstance(payload, dict):
                raise ValueError
            return ProviderError(
                str(payload.get("error") or f"provider bridge exited {returncode}")[:1000],
                status_code=payload.get("status_code"),
                retryable=bool(payload.get("retryable", False)),
                retry_after_seconds=payload.get("retry_after_seconds"),
                input_tokens=payload.get("input_tokens", 0),
                output_tokens=payload.get("output_tokens", 0),
                cached_input_tokens=payload.get("cached_input_tokens", 0),
                cache_write_input_tokens=payload.get("cache_write_input_tokens", 0),
            )
        except (json.JSONDecodeError, TypeError, ValueError):
            detail = (stderr or f"provider bridge exited {returncode}").strip()
            return ProviderError(detail[:1000], retryable=False)

    def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
    ) -> ModelResponse:
        if not messages:
            raise ValueError("messages must not be empty")
        request_payload = {
            "schema_version": 1,
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_output_tokens": max_output_tokens,
        }
        started = time.monotonic()
        try:
            result = run_bounded_process(
                self.command,
                input_text=json.dumps(request_payload),
                cwd=self.cwd,
                timeout_seconds=self.timeout_seconds,
                max_stdout_chars=self.max_response_chars,
                max_stderr_chars=min(self.max_response_chars, 100_000),
            )
        except OSError as exc:
            raise ProviderError(f"provider bridge could not start: {exc}", retryable=False) from None
        latency = time.monotonic() - started

        if result.timed_out:
            raise ProviderError("provider bridge timed out", retryable=True)
        if result.returncode != 0:
            raise self._bridge_error(result.stderr, result.returncode)
        if result.stdout_truncated:
            raise ProviderError("provider bridge response exceeded the size limit", retryable=False)
        try:
            payload = json.loads(result.stdout)
            text = payload["text"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError("empty text")
            counts = {key: max(0, int(payload.get(key, 0) or 0)) for key in _BRIDGE_COUNT_FIELDS}
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError):
            raise ProviderError("malformed provider bridge response", retryable=False) from None
        usage = _Usage.of(
            input_tokens=counts["input_tokens"],
            output_tokens=counts["output_tokens"],
            cached=counts["cached_input_tokens"],
            cache_write=counts["cache_write_input_tokens"],
            reasoning=counts["reasoning_tokens"],
        )
        return usage.response(
            text,
            provider="command-bridge",
            model=self.model,
            finish_reason=_short_text(payload.get("finish_reason")),
            service_tier=_short_text(payload.get("service_tier")),
            latency_seconds=latency,
        )


PROVIDER_KINDS = ("openai-compatible", "anthropic", "gemini", "bedrock", "command")


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    kind: str  # openai-compatible | anthropic | gemini | bedrock | command
    base_url: Optional[str]  # may contain {region}
    api_key_env: Optional[str]
    description: str
    defaults: Dict[str, object]  # e.g. {"transport": "chat"} or {"json_response": True}


def _preset(
    name: str,
    kind: str,
    base_url: Optional[str],
    api_key_env: Optional[str],
    description: str,
    **defaults: object,
) -> ProviderPreset:
    return ProviderPreset(name, kind, base_url, api_key_env, description, dict(defaults))


_BEDROCK_RUNTIME_URL = "https://bedrock-runtime.{region}.amazonaws.com"

PROVIDER_PRESETS: Dict[str, ProviderPreset] = {
    preset.name: preset
    for preset in (
        _preset(
            "openai-compatible",
            "openai-compatible",
            "https://api.openai.com/v1",
            "SUDARSHAN_API_KEY",
            "Any OpenAI-compatible Chat Completions endpoint; pass base_url for other gateways",
        ),
        _preset(
            "openai",
            "openai-compatible",
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            "OpenAI Chat Completions; set omit_temperature for models that only accept the "
            "default temperature",
            max_tokens_field="max_completion_tokens",
        ),
        _preset(
            "azure-foundry",
            "openai-compatible",
            None,
            "AZURE_FOUNDRY_KEY",
            "Azure AI Foundry model inference; base_url is required "
            "(https://YOUR_RESOURCE.services.ai.azure.com/models) and usually api_version",
            json_response=True,
        ),
        _preset(
            "openrouter", "openai-compatible", "https://openrouter.ai/api/v1",
            "OPENROUTER_API_KEY", "OpenRouter gateway",
        ),
        _preset(
            "groq", "openai-compatible", "https://api.groq.com/openai/v1",
            "GROQ_API_KEY", "Groq Cloud",
        ),
        _preset(
            "together", "openai-compatible", "https://api.together.xyz/v1",
            "TOGETHER_API_KEY", "Together AI",
        ),
        _preset(
            "deepseek", "openai-compatible", "https://api.deepseek.com/v1",
            "DEEPSEEK_API_KEY", "DeepSeek API",
        ),
        _preset(
            "moonshot", "openai-compatible", "https://api.moonshot.ai/v1",
            "MOONSHOT_API_KEY", "Moonshot AI (Kimi) API",
        ),
        _preset(
            "ollama", "openai-compatible", "http://127.0.0.1:11434/v1",
            None, "Local Ollama server; no API key",
        ),
        _preset(
            "lmstudio", "openai-compatible", "http://127.0.0.1:1234/v1",
            None, "Local LM Studio server; no API key",
        ),
        _preset(
            "vllm", "openai-compatible", "http://127.0.0.1:8000/v1",
            None, "Local vLLM server; no API key",
        ),
        _preset(
            "bedrock", "bedrock", _BEDROCK_RUNTIME_URL, "AWS_BEARER_TOKEN_BEDROCK",
            "Amazon Bedrock OpenAI-compatible Chat Completions (/openai/v1/chat/completions); "
            "Bedrock API key, or SigV4 with AWS credentials; region required",
            transport="chat",
        ),
        _preset(
            "bedrock-converse", "bedrock", _BEDROCK_RUNTIME_URL, "AWS_BEARER_TOKEN_BEDROCK",
            "Amazon Bedrock Converse API (/model/{modelId}/converse); Bedrock API key, or "
            "SigV4 with AWS credentials; region required",
            transport="converse",
        ),
        _preset(
            "anthropic", "anthropic", "https://api.anthropic.com",
            "ANTHROPIC_API_KEY", "Anthropic Messages API",
        ),
        _preset(
            "gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta",
            "GEMINI_API_KEY", "Google Gemini generateContent API",
        ),
        _preset(
            "command", "command", None, None,
            "Local bridge process speaking JSON on stdin/stdout; pass command and optionally cwd",
        ),
    )
}

_KIND_OPTIONS: Dict[str, frozenset] = {
    "openai-compatible": frozenset(
        {
            "api_version",
            "json_response",
            "timeout_seconds",
            "extra_headers",
            "reasoning_effort",
            "service_tier",
            "extra_body",
            "omit_temperature",
            "max_tokens_field",
            "max_response_bytes",
        }
    ),
    "anthropic": frozenset(
        {"timeout_seconds", "max_response_bytes", "default_max_output_tokens", "anthropic_version"}
    ),
    "gemini": frozenset({"timeout_seconds", "max_response_bytes", "default_max_output_tokens"}),
    "bedrock": frozenset(
        {
            "transport",
            "reasoning_effort",
            "service_tier",
            "timeout_seconds",
            "max_response_bytes",
            "aws_access_key_id",
            "aws_secret_access_key",
            "aws_session_token",
        }
    ),
    "command": frozenset({"command", "cwd", "timeout_seconds", "max_response_chars"}),
}
_ALL_OPTIONS = frozenset().union(*_KIND_OPTIONS.values())


def list_presets() -> List[ProviderPreset]:
    """Return every provider preset in display order."""
    return list(PROVIDER_PRESETS.values())


def resolve_preset(name: str) -> ProviderPreset:
    """Return the preset called ``name`` (case-insensitive) or raise ValueError listing valid names."""
    key = name.strip().lower() if isinstance(name, str) else ""
    preset = PROVIDER_PRESETS.get(key)
    if preset is None:
        raise ValueError(
            f"unknown provider preset {str(name)[:60]!r}; valid presets: "
            f"{', '.join(sorted(PROVIDER_PRESETS))}"
        )
    return preset


def build_provider(
    kind_or_preset: str,
    *,
    model: str,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    region: Optional[str] = None,
    **options: object,
) -> Provider:
    """Build a provider from a preset name or provider kind.

    ``kind_or_preset`` is any name in ``PROVIDER_PRESETS``; every kind
    (openai-compatible, anthropic, gemini, bedrock, command) is also a preset.
    Preset ``defaults`` apply first, then ``options``. Options whose value is
    None are ignored, so callers can pass unset CLI flags straight through.
    This function never reads environment variables: the caller resolves
    ``api_key`` (``preset.api_key_env`` names the default variable) or uses
    ``BedrockProvider.from_environment``.

    ``base_url`` overrides the preset URL. For bedrock it is the runtime
    endpoint root (``endpoint_url``); ``{region}`` is filled in. ``region``
    is required for bedrock and rejected elsewhere. Presets with an
    ``api_key_env`` need ``api_key`` unless the URL is loopback.

    Options (each kind rejects the ones it does not support):

    - ``timeout_seconds`` (all kinds): per-request socket timeout.
    - ``max_response_bytes`` (HTTP kinds): response size cap, default 4,000,000.
    - ``api_version`` (openai-compatible): appended as ``?api-version=``.
    - ``json_response`` (openai-compatible): request ``response_format: json_object``.
    - ``extra_headers`` (openai-compatible): dict of extra request headers.
    - ``reasoning_effort``, ``service_tier`` (openai-compatible, bedrock).
    - ``extra_body`` (openai-compatible): dict merged into the request last;
      it may not set ``model`` or ``messages``.
    - ``omit_temperature`` (openai-compatible): leave ``temperature`` out.
    - ``max_tokens_field`` (openai-compatible): ``max_tokens`` or ``max_completion_tokens``.
    - ``transport`` (bedrock): ``chat`` or ``converse``.
    - ``aws_access_key_id``, ``aws_secret_access_key``, ``aws_session_token``
      (bedrock): SigV4 credentials, used when ``api_key`` is not set.
    - ``default_max_output_tokens`` (anthropic, gemini), ``anthropic_version`` (anthropic).
    - ``command``, ``cwd``, ``max_response_chars`` (command).

    Raises ValueError for unknown names, unknown or unsupported options, and
    missing required values.
    """
    preset = resolve_preset(kind_or_preset)
    kind = preset.kind
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required")
    unknown = sorted(name for name in options if name not in _ALL_OPTIONS)
    if unknown:
        raise ValueError(
            f"unknown provider option(s): {', '.join(unknown)}; "
            f"accepted options: {', '.join(sorted(_ALL_OPTIONS))}"
        )
    settings: Dict[str, object] = dict(preset.defaults)
    settings.update({name: value for name, value in options.items() if value is not None})
    allowed = _KIND_OPTIONS[kind]
    unsupported = sorted(name for name in settings if name not in allowed)
    if unsupported:
        raise ValueError(
            f"provider {preset.name!r} ({kind}) does not support option(s): "
            f"{', '.join(unsupported)}; it accepts: {', '.join(sorted(allowed))}"
        )
    if region is not None and kind != "bedrock":
        raise ValueError("region applies only to bedrock providers")
    if kind == "command":
        if api_key or base_url:
            raise ValueError("the command provider takes no api_key or base_url")
        if settings.get("command") is None:
            raise ValueError("the command provider requires command, a non-empty argument list")
        return CommandProvider(model=model, **settings)  # type: ignore[arg-type]
    if kind == "bedrock":
        if not region:
            raise ValueError("bedrock providers require region (for example us-east-1)")
        endpoint_url = base_url.replace("{region}", region) if base_url else None
        return BedrockProvider(
            model=model, region=region, api_key=api_key, endpoint_url=endpoint_url, **settings  # type: ignore[arg-type]
        )
    resolved_url = base_url or preset.base_url
    if not resolved_url:
        raise ValueError(f"provider {preset.name!r} requires base_url")
    if preset.api_key_env and not api_key and not _is_loopback_host(urlparse(resolved_url).hostname):
        raise ValueError(
            f"provider {preset.name!r} requires an API key; "
            f"its default key variable is {preset.api_key_env}"
        )
    if kind == "anthropic":
        return AnthropicProvider(api_key=api_key or "", model=model, base_url=resolved_url, **settings)  # type: ignore[arg-type]
    if kind == "gemini":
        return GeminiProvider(api_key=api_key or "", model=model, base_url=resolved_url, **settings)  # type: ignore[arg-type]
    return OpenAICompatibleProvider(
        api_key=api_key or "", base_url=resolved_url, model=model, **settings  # type: ignore[arg-type]
    )


__all__ = [
    "AnthropicProvider",
    "BedrockProvider",
    "CommandProvider",
    "GeminiProvider",
    "MAX_RETRY_AFTER_SECONDS",
    "ModelResponse",
    "OpenAICompatibleProvider",
    "PROVIDER_KINDS",
    "PROVIDER_PRESETS",
    "Provider",
    "ProviderError",
    "ProviderPreset",
    "build_provider",
    "list_presets",
    "resolve_preset",
    "sigv4_sign",
]
