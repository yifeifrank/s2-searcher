"""Resolve researcher-selected snippets against the original attributed search results."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .immutable_storage import contained
from .native_search_capture import bounded_native_receipt, normalize_native_url, verify_returned_search_results

SELECTION_FILE = "archived_search_snippets.json"
Candidate = tuple[bool, dict[str, Any]]


def load_ndjson(path: Path, *, native_task_root: Path | None = None) -> list[dict[str, Any]]:
    text = (path.read_text(encoding="utf-8-sig", errors="replace") if native_task_root is None
            else bounded_native_receipt(native_task_root, path.name))
    rows: list[dict[str, Any]] = []
    for raw in text.split("\n"):
        if not raw.strip():
            continue
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise RuntimeError(f"NDJSON row is not an object: {path}")
        rows.append(value)
    return rows


def native_search_excerpts(task_root: Path) -> list[tuple[bool, dict[str, Any]]]:
    """Prepare attributable text from the replay-verified native receipt."""
    cache = task_root / "cache"
    searches = load_ndjson(cache / "native_searches.ndjson", native_task_root=task_root)
    verify_returned_search_results(task_root, searches)
    sources = {
        row["url"]: row
        for row in load_ndjson(cache / "native_sources.ndjson", native_task_root=task_root)
    }
    candidates = []
    for search in searches:
        for returned in search.get("returned_results", []):
            if not returned.get("source_url"):
                continue
            source = sources.get(returned.get("source_url"), {})
            provenance = {
                "kind": "codex_native_event",
                **{key: value for key, value in returned.items() if key != "returned_text"},
                "event_id": search["event_id"],
                "event_log": search["event_log"],
                "event_line": search["event_line"],
                "event_sha256": search["event_sha256"],
                "event_action": search["action"],
                "snapshot_status": source.get("snapshot", {}).get("status", "unknown"),
            }
            for field, text in returned["returned_text"].items():
                candidates.append((bool(source.get("used_in_report")), {
                    "source_url": returned.get("source_url"),
                    "content_kind": "search_result_excerpt",
                    "archived_text": text,
                    "search_provenance": [{**provenance, "text_field": field}],
                }))
    return candidates


def provider_search_excerpts(root: Path) -> Iterator[Candidate]:
    for search in load_ndjson(root / "cache/research_log.ndjson"):
        if search.get("action") != "search" or search.get("status") != "success" or not search.get("capture_path"):
            continue
        raw = contained(root, root / search["capture_path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != search.get("capture_sha256"):
            raise ValueError("Saved provider search result differs from its recorded hash")
        payload = json.loads(raw)
        results = payload["results"] if isinstance(payload, dict) else payload
        if not isinstance(results, list) or not all(isinstance(result, dict) for result in results):
            raise ValueError("Invalid provider search results array")
        for index, result in enumerate(results):
            url = result.get("url")
            if not isinstance(url, str) or not normalize_native_url(url):
                continue
            for field in ("snippet", "excerpt", "description", "text"):
                text = result.get(field)
                if isinstance(text, str) and text.strip():
                    yield False, {
                        "source_url": normalize_native_url(url), "content_kind": "search_result_excerpt",
                        "archived_text": text, "search_provenance": [{
                            "kind": "provider_search_result", "backend": search.get("backend"),
                            "capture_path": search["capture_path"], "capture_sha256": search["capture_sha256"],
                            "result_index": index, "text_field": field,
                        }],
                    }


def select_search_excerpts(path: Path, candidates: Iterable[Candidate]) -> list[Candidate]:
    selections = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(selections, list):
        raise ValueError("Search snippet selections must be a list of source_url and text objects")
    by_source: dict[str, set[str]] = {}
    for row in selections:
        if not isinstance(row, dict) or not isinstance(row.get("source_url"), str) or not isinstance(row.get("text"), str):
            raise ValueError("Each selected search snippet needs a source_url and verbatim text")
        url = normalize_native_url(row["source_url"])
        if not url or not row["text"].strip():
            raise ValueError("Each selected search snippet needs a valid source URL and nonblank text")
        by_source.setdefault(url, set()).add(row["text"])
    if not by_source:
        return []
    missing = {(url, text) for url, texts in by_source.items() for text in texts}
    selected = []
    for cited, candidate in candidates:
        url = candidate["source_url"]
        for text in sorted(by_source.get(url, ())):
            start = candidate["archived_text"].find(text)
            if start >= 0:
                origin, = candidate["search_provenance"]
                selected.append((cited, {**candidate, "archived_text": text, "search_provenance": [
                    {**origin, "returned_text_span": [start, start + len(text)]},
                ]}))
                missing.discard((url, text))
    if missing:
        raise ValueError(f"No matching saved search text for selected snippet from {min(missing)[0]}")
    return selected


def archived_search_excerpts(task_root: Path, native: bool) -> list[Candidate]:
    path = contained(task_root, task_root / SELECTION_FILE)
    if not path.exists():
        return []
    candidates = native_search_excerpts(task_root) if native else provider_search_excerpts(task_root)
    return select_search_excerpts(path, candidates)
