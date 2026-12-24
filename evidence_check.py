#!/usr/bin/env python3
"""Evidence gate: research records must cite URLs that were actually fetched.

Usage::

    python -m evidence_check --data research.json --fetch-log .sudarshan \\
        [--data more.jsonl] [--sources-field sources] [--url-field url] \\
        [--name-field name] [--min-sources 1] [--require-name-match] [--json]

Every record in the data files must cite at least ``--min-sources`` URLs that
appear in a ``fetch_log.jsonl`` entry with ``"ok": true`` (as ``url`` or as
``final_url``). With ``--require-name-match`` the record's name must also
appear, case-insensitively and whitespace-normalized, in the cached text or
title of at least one of the record's verified sources. Cached texts live in
``fetch_cache/<sha256>.txt`` next to each log and are checked against their
hash before use.

Data files may be JSON arrays, JSON objects (an object that has the sources
field is one record; otherwise its lists of objects are the records), or JSONL.
A ``--fetch-log`` directory is searched recursively for ``fetch_log.jsonl``.
Point it at engine state directories, never at paths the model can write.

Exit codes: 0 when every record passes, 1 when any record fails or no records
were found, 2 for usage or input errors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urlsplit, urlunsplit


FETCH_LOG_NAME = "fetch_log.jsonl"
CACHE_DIR_NAME = "fetch_cache"
MAX_CACHE_BYTES = 20_000_000
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__"})

PathLike = Union[str, "os.PathLike[str]"]


def normalize_url(url: str) -> str:
    """Return the form used to match citations with fetch-log URLs.

    Scheme and host are lowercased, default ports, the fragment, and trailing
    slashes are dropped. The query string is kept as written.
    """
    text = str(url).strip()
    fallback = text.split("#", 1)[0].rstrip("/")
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return fallback
    scheme = parts.scheme.lower()
    if not scheme or not host:
        return fallback
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and (scheme, port) not in (("http", 80), ("https", 443)):
        netloc = f"{netloc}:{port}"
    userinfo = parts.netloc.rpartition("@")[0]
    if userinfo:
        netloc = f"{userinfo}@{netloc}"
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), parts.query, ""))


def _normalize_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


# --------------------------------------------------------------------------
# Data files
# --------------------------------------------------------------------------


def _parse_jsonl(text: str, path: str) -> List[object]:
    records: List[object] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number}: invalid JSON ({exc.msg})") from None
    return records


def _records_from_value(value: object, path: str, sources_field: str, name_field: str) -> List[object]:
    if isinstance(value, list):
        return list(value)
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON array, a JSON object, or JSONL records")
    if sources_field in value:
        return [value]
    candidates = [
        items
        for items in value.values()
        if isinstance(items, list) and items and all(isinstance(item, dict) for item in items)
    ]
    preferred = [
        items
        for items in candidates
        if any(sources_field in item or name_field in item for item in items)
    ]
    chosen = preferred or candidates
    if chosen:
        return [record for items in chosen for record in items]
    if any(isinstance(items, list) for items in value.values()):
        return []
    raise ValueError(f"{path}: JSON object has neither a {sources_field!r} field nor a list of records")


def load_records(path: PathLike, *, sources_field: str = "sources", name_field: str = "name") -> List[object]:
    """Load the records of one JSON, JSON-with-list-field, or JSONL file."""
    filename = os.fspath(path)
    with open(filename, encoding="utf-8-sig") as handle:
        text = handle.read()
    if filename.lower().endswith((".jsonl", ".ndjson")):
        return _parse_jsonl(text, filename)
    try:
        value = json.loads(text)
    except json.JSONDecodeError as json_error:
        try:
            return _parse_jsonl(text, filename)
        except ValueError:
            raise ValueError(f"{filename}: not valid JSON or JSONL ({json_error.msg})") from None
    return _records_from_value(value, filename, sources_field, name_field)


def _source_urls(value: object, url_field: str) -> Tuple[List[str], int]:
    if value is None:
        return [], 0
    items = value if isinstance(value, list) else [value]
    urls: List[str] = []
    invalid = 0
    for item in items:
        candidate = item.get(url_field) if isinstance(item, dict) else item
        if isinstance(candidate, str) and candidate.strip():
            urls.append(candidate.strip())
        else:
            invalid += 1
    return urls, invalid


# --------------------------------------------------------------------------
# Fetch logs
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _FetchedSource:
    sha256: Optional[str]
    state_dir: str
    title: Optional[str]


class FetchIndex:
    """Successful and failed fetches from one or more ``fetch_log.jsonl`` files."""

    def __init__(self) -> None:
        self.successes: Dict[str, List[_FetchedSource]] = {}
        self.failures: Set[str] = set()
        self.files: List[str] = []
        self.invalid_lines = 0
        self._texts: Dict[Tuple[str, Optional[str]], str] = {}

    @classmethod
    def from_paths(cls, paths: Iterable[PathLike]) -> "FetchIndex":
        index = cls()
        for path in find_fetch_logs(paths):
            index.add_log(path)
        return index

    def add_log(self, path: str) -> None:
        state_dir = os.path.dirname(os.path.abspath(path))
        self.files.append(path)
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    self.invalid_lines += 1
                    continue
                if not isinstance(entry, dict):
                    self.invalid_lines += 1
                    continue
                urls = {
                    normalize_url(value)
                    for value in (entry.get("url"), entry.get("final_url"))
                    if isinstance(value, str) and value.strip()
                }
                if entry.get("ok") is True:
                    sha256 = entry.get("sha256")
                    source = _FetchedSource(
                        sha256 if isinstance(sha256, str) and _SHA256.fullmatch(sha256) else None,
                        state_dir,
                        entry.get("title") if isinstance(entry.get("title"), str) else None,
                    )
                    for url in urls:
                        self.successes.setdefault(url, []).append(source)
                else:
                    self.failures.update(urls)

    def verified(self, url: str) -> List[_FetchedSource]:
        return self.successes.get(normalize_url(url), [])

    def failed(self, url: str) -> bool:
        return normalize_url(url) in self.failures

    def cached_text(self, source: _FetchedSource) -> str:
        """Normalized cached text for a fetch; empty when missing or tampered."""
        key = (source.state_dir, source.sha256)
        if key not in self._texts:
            text = ""
            if source.sha256:
                path = os.path.join(source.state_dir, CACHE_DIR_NAME, f"{source.sha256}.txt")
                try:
                    with open(path, "rb") as handle:
                        data = handle.read(MAX_CACHE_BYTES + 1)
                except OSError:
                    data = b""
                if data and hashlib.sha256(data).hexdigest() == source.sha256:
                    text = data.decode("utf-8", errors="replace")
            self._texts[key] = _normalize_text(text)
        return self._texts[key]


def find_fetch_logs(paths: Iterable[PathLike]) -> List[str]:
    """Expand files and directories (searched recursively) into log paths."""
    found: List[str] = []
    for raw in paths:
        path = os.path.abspath(os.fspath(raw))
        if os.path.isdir(path):
            hits = []
            for directory, subdirectories, filenames in os.walk(path):
                subdirectories[:] = sorted(name for name in subdirectories if name not in _SKIP_DIRS)
                if FETCH_LOG_NAME in filenames:
                    hits.append(os.path.join(directory, FETCH_LOG_NAME))
            if not hits:
                raise ValueError(f"no {FETCH_LOG_NAME} found under {path}")
            found.extend(hits)
        elif os.path.isfile(path):
            found.append(path)
        else:
            raise FileNotFoundError(f"fetch log not found: {path}")
    unique: List[str] = []
    for path in found:
        if path not in unique:
            unique.append(path)
    return unique


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------


def _name_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _check_record(
    record: object,
    *,
    file: str,
    position: int,
    index: FetchIndex,
    sources_field: str,
    url_field: str,
    name_field: str,
    min_sources: int,
    require_name_match: bool,
) -> Dict[str, object]:
    result: Dict[str, object] = {
        "file": file,
        "index": position,
        "name": None,
        "ok": False,
        "sources": [],
        "verified_sources": [],
        "unfetched_sources": [],
        "missing_sources": min_sources,
        "name_matched": None,
        "reasons": [],
    }
    reasons: List[str] = []
    if not isinstance(record, dict):
        reasons.append("record is not a JSON object")
        result["reasons"] = reasons
        return result
    name = _name_text(record.get(name_field))
    result["name"] = name or None
    cited, invalid = _source_urls(record.get(sources_field), url_field)
    sources: List[str] = []
    seen: Set[str] = set()
    for url in cited:
        key = normalize_url(url)
        if key not in seen:
            seen.add(key)
            sources.append(url)
    verified = [url for url in sources if index.verified(url)]
    unfetched = [url for url in sources if not index.verified(url)]
    missing = max(0, min_sources - len(verified))
    result.update(sources=sources, verified_sources=verified, unfetched_sources=unfetched, missing_sources=missing)
    if invalid:
        reasons.append(f"ignored {invalid} source entr{'y' if invalid == 1 else 'ies'} without a URL")
    if missing:
        reasons.append(f"{len(verified)} verified source(s); at least {min_sources} required")
    for url in unfetched:
        state = "fetch failed" if index.failed(url) else "never fetched"
        reasons.append(f"{state}: {url}")
    name_matched: Optional[bool] = None
    if require_name_match:
        if not name:
            name_matched = False
            reasons.append(f"record has no {name_field!r} to match")
        else:
            needle = _normalize_text(name)
            name_matched = any(
                needle in index.cached_text(source) or needle in _normalize_text(source.title or "")
                for url in verified
                for source in index.verified(url)
            )
            if not name_matched:
                reasons.append(f"name {name!r} not found in the fetched text of its verified sources")
    result["name_matched"] = name_matched
    result["ok"] = missing == 0 and (not require_name_match or bool(name_matched))
    result["reasons"] = reasons
    return result


def _as_list(value: Union[PathLike, Sequence[PathLike], None]) -> List[PathLike]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or hasattr(value, "__fspath__"):
        return [value]  # type: ignore[list-item]
    return list(value)  # type: ignore[arg-type]


def check_evidence(
    data_paths: Union[PathLike, Sequence[PathLike]],
    fetch_logs: Union[PathLike, Sequence[PathLike]],
    *,
    sources_field: str = "sources",
    url_field: str = "url",
    name_field: str = "name",
    min_sources: int = 1,
    require_name_match: bool = False,
) -> Dict[str, object]:
    """Check every record and return a report with per-record results.

    Raises ``ValueError`` or ``OSError`` for unreadable or invalid inputs.
    """
    if isinstance(min_sources, bool) or not isinstance(min_sources, int) or min_sources < 0:
        raise ValueError("min_sources must be a non-negative integer")
    for label, value in (("sources_field", sources_field), ("url_field", url_field), ("name_field", name_field)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} must be a non-empty string")
    data_list = [os.fspath(path) for path in _as_list(data_paths)]
    log_list = _as_list(fetch_logs)
    if not data_list:
        raise ValueError("at least one data file is required")
    if not log_list:
        raise ValueError("at least one fetch log is required")
    index = FetchIndex.from_paths(log_list)
    results: List[Dict[str, object]] = []
    for path in data_list:
        records = load_records(path, sources_field=sources_field, name_field=name_field)
        for position, record in enumerate(records):
            results.append(
                _check_record(
                    record,
                    file=path,
                    position=position,
                    index=index,
                    sources_field=sources_field,
                    url_field=url_field,
                    name_field=name_field,
                    min_sources=min_sources,
                    require_name_match=require_name_match,
                )
            )
    passed = sum(1 for item in results if item["ok"])
    report: Dict[str, object] = {
        "ok": bool(results) and passed == len(results),
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "min_sources": min_sources,
        "require_name_match": bool(require_name_match),
        "data_files": data_list,
        "fetch_logs": list(index.files),
        "fetched_urls": len(index.successes),
        "invalid_log_lines": index.invalid_lines,
        "records": results,
    }
    if not results:
        report["error"] = "no records found in the data files"
    return report


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _format_report(report: Dict[str, object]) -> str:
    lines = []
    for item in report["records"]:  # type: ignore[union-attr]
        label = item.get("name") or "(unnamed)"
        where = f"{os.path.basename(str(item['file']))}#{item['index']}"
        verified = len(item["verified_sources"])
        if item["ok"]:
            lines.append(f"PASS  [{where}] {label}: {verified} verified source(s)")
        else:
            lines.append(f"FAIL  [{where}] {label}: " + "; ".join(item["reasons"]))
    if report.get("error"):
        lines.append(f"FAIL  {report['error']}")
    verdict = "PASSED" if report["ok"] else "FAILED"
    lines.append(
        f"Evidence check {verdict}: {report['passed']} of {report['total']} record(s) passed "
        f"(min sources {report['min_sources']}, {report['fetched_urls']} fetched URL(s) "
        f"in {len(report['fetch_logs'])} log(s))"  # type: ignore[arg-type]
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evidence_check",
        description="Verify that research records cite URLs fetched successfully by fetch_url.",
    )
    parser.add_argument("--data", action="append", required=True, metavar="PATH", help="JSON, JSONL, or JSON object with a record list; repeatable")
    parser.add_argument(
        "--fetch-log",
        action="append",
        required=True,
        metavar="PATH_OR_DIR",
        help="fetch_log.jsonl file or a directory searched recursively; repeatable",
    )
    parser.add_argument("--sources-field", default="sources")
    parser.add_argument("--url-field", default="url", help="URL key inside source objects")
    parser.add_argument("--name-field", default="name")
    parser.add_argument("--min-sources", type=int, default=1)
    parser.add_argument("--require-name-match", action="store_true")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = check_evidence(
            args.data,
            args.fetch_log,
            sources_field=args.sources_field,
            url_field=args.url_field,
            name_field=args.name_field,
            min_sources=args.min_sources,
            require_name_match=args.require_name_match,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
    else:
        print(_format_report(report))
    return 0 if report["ok"] else 1


__all__ = ["FetchIndex", "check_evidence", "find_fetch_logs", "load_records", "main", "normalize_url"]


if __name__ == "__main__":
    raise SystemExit(main())
