"""Project structured Codex search returns and verify them against a task's attempt logs."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, BinaryIO, Iterator
from urllib.parse import urlsplit, urlunsplit


MAX_NATIVE_RECORD_BYTES = 67108864
MAX_NATIVE_ITEMS = 65536
ATTEMPT_LOG_NAME = re.compile(r"session\.attempt-[1-9][0-9]*\.log")


def normalize_native_url(value: str) -> str:
    candidate = value.strip().rstrip(".,;:!?)]}")
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    host = parsed.netloc.lower()
    if scheme not in {"http", "https"} or not host:
        return ""
    return urlunsplit((scheme, host, parsed.path or "/", parsed.query, ""))


def bounded_event_records(stream: BinaryIO, max_bytes: int) -> Iterator[bytes]:
    while raw := stream.readline(max_bytes + 2):
        record = raw.removesuffix(b"\n")
        if len(record) > max_bytes:
            raise ValueError("Native output event exceeds the event record byte limit")
        yield record


def completed_item(raw: bytes) -> dict[str, Any] | None:
    try:
        event = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except json.JSONDecodeError:
        return None
    if isinstance(event, dict) and event.get("type") == "item.completed":
        item = event.get("item")
        if isinstance(item, dict):
            return item
    return None


def native_event_action_and_query(item: dict[str, Any]) -> tuple[str, str]:
    action = item.get("action") if isinstance(item.get("action"), dict) else {}
    name = str(action.get("type") or item.get("action_type") or "other")
    value = action.get("queries") or item.get("queries") or action.get("query") or item.get("query") or ""
    query = " | ".join(str(part) for part in value) if isinstance(value, list) else str(value)
    if name == "other" and normalize_native_url(str(item.get("query", ""))):
        name = "open_page"
    elif name not in {"search", "open_page", "find_in_page", "other"}:
        name = "other"
    return name, query


def native_action_evidence(item: dict[str, Any], action_name: str) -> tuple[bool, str]:
    """Identify an explicit empty result list or the URL targeted by a completed open."""
    action = item.get("action")
    if not isinstance(action, dict):
        action = {}
    for entry in (item, action):
        if entry.get("error") or entry.get("status") not in (None, "completed", "success", "succeeded"):
            return False, ""
    if action_name == "search":
        results = [entry["results"] for entry in (item, action) if "results" in entry]
        return bool(results) and all(value == [] for value in results), ""
    if action_name == "open_page":
        target = action.get("url") or item.get("url") or action.get("query") or item.get("query")
        if isinstance(target, str) and not any(char.isspace() for char in target.strip()):
            return False, normalize_native_url(target)
    return False, ""


def delivered_search_results(item: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    """Retain actual result fields verbatim, along with their position in the event."""
    returned = []
    action = item.get("action")
    for container, location in ((item, "item.results"), (action, "item.action.results")):
        results = container.get("results") if isinstance(container, dict) else None
        if not isinstance(results, list):
            continue
        for index, result in enumerate(results):
            if not isinstance(result, dict):
                continue
            metadata = {
                field: result[field] for field in ("id", "ref_id", "type", "url", "title", "domain")
                if isinstance(result.get(field), str) and result[field].strip()
            }
            returned_text = {
                field: result[field] for field in ("snippet", "excerpt", "text", "description")
                if isinstance(result.get(field), str) and result[field].strip()
            }
            if not metadata and not returned_text:
                continue
            if len(returned) >= limit:
                raise ValueError("Native capture metadata item limit exceeded")
            returned.append({
                **metadata,
                "source_url": normalize_native_url(metadata.get("url", "")) or None,
                "result_location": f"{location}[{index}]",
                "representation": "search_result_excerpt" if returned_text else "search_result_metadata",
                "returned_text": returned_text,
            })
    return returned


def returned_event_id(item: dict[str, Any], log_name: str, line: int) -> str:
    return str(item.get("id") or f"{log_name or 'stream'}:{line}")


def bounded_native_receipt(task_root: Path, name: str) -> str:
    path = task_root / "cache" / name
    if not path.resolve().is_relative_to(task_root.resolve()) or not path.is_file():
        raise ValueError(f"Native receipt is missing or escapes the task workspace: {name}")
    with path.open("rb") as handle:
        raw = handle.read(MAX_NATIVE_RECORD_BYTES + 1)
    if len(raw) > MAX_NATIVE_RECORD_BYTES:
        raise ValueError(f"Native receipt exceeds the metadata byte limit: {name}")
    return raw.decode("utf-8-sig")


def verify_returned_search_results(task_root: Path, searches: list[dict[str, Any]]) -> tuple[int, set[str]]:
    """Verify located events and return the explicit empty search count and opened URLs."""
    empty_searches = 0
    opened_urls: set[str] = set()
    by_log: dict[str, dict[int, dict[str, Any]]] = {}
    result_count = 0
    for row in searches:
        if not {"returned_results", "event_log", "event_line", "event_sha256"}.intersection(row):
            continue  # Legacy metadata-only receipt.
        name = row.get("event_log")
        line = row.get("event_line")
        results = row.get("returned_results", [])
        if not isinstance(name, str) or not ATTEMPT_LOG_NAME.fullmatch(name) or type(line) is not int or line < 1:
            raise ValueError("Invalid native returned-result event locator")
        if not isinstance(results, list):
            raise ValueError("Native returned results must be a list")
        result_count += len(results)
        if result_count + len(searches) > MAX_NATIVE_ITEMS:
            raise ValueError("Native returned results exceed the metadata item limit")
        pending = by_log.setdefault(name, {})
        if line in pending:
            raise ValueError(f"Duplicate native returned-result event locator: {name}:{line}")
        pending[line] = row

    for name, pending in by_log.items():
        path = task_root / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Native returned-result attempt log is missing or is a symbolic link: {name}")
        with path.open("rb") as handle:
            for line, raw in enumerate(bounded_event_records(handle, MAX_NATIVE_RECORD_BYTES), 1):
                expected = pending.pop(line, None)
                if expected is None:
                    continue
                item = completed_item(raw)
                if (item is None or item.get("type") != "web_search"
                    or expected.get("event_sha256") != hashlib.sha256(raw).hexdigest()
                    or expected.get("event_id") != returned_event_id(item, name, line)
                    or (expected.get("action"), expected.get("query")) != native_event_action_and_query(item)
                    or expected.get("returned_results", []) != delivered_search_results(item, MAX_NATIVE_ITEMS)):
                    raise ValueError(f"Native returned results differ from the captured event: {name}:{line}")
                empty_search, target = native_action_evidence(item, expected["action"])
                if not expected.get("returned_results"):
                    if not (empty_search or target) or ("returned_results" in expected) != empty_search:
                        raise ValueError(f"Native action receipt differs from the captured event: {name}:{line}")
                if empty_search:
                    empty_searches += 1
                if target:
                    opened_urls.add(target)
                if not pending:
                    break
        if pending:
            raise ValueError(f"Native returned-result event line is missing: {name}:{min(pending)}")
    return empty_searches, opened_urls
