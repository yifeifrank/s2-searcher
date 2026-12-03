#!/usr/bin/env python3
"""Recover observable native web returns from explicitly supplied historical transcripts."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

try:
    from .native_search_capture import delivered_search_results, native_event_action_and_query, normalize_native_url
except ImportError:  # Direct execution from the generated workspace.
    from native_search_capture import delivered_search_results, native_event_action_and_query, normalize_native_url


VERSION = "historical-native-replay-v1"
MAX_INPUT_BYTES = 268_435_456
MAX_RECORD_BYTES = 16_777_216
MAX_RECEIPT_BYTES = 67_108_864
MAX_ITEMS = 16_384
MAX_TRANSCRIPTS = 32
HASH = re.compile(r"[0-9a-f]{64}")
CELL = re.compile(r"^Script running with cell ID ([0-9]+)\b")
OUTPUT_MARKER = re.compile(r"^Output:[ \t]*(?:\r?\n)?", re.MULTILINE)
TOOL_CALL = re.compile(r"\btools\.([A-Za-z_][A-Za-z_0-9]*)\s*\(")
ACTIONS = re.compile(r"""(?<!\w)(search_query|open|click|find|screenshot|image_query|finance|weather|sports|time|literature_search_query)["']?\s*:""")
DIRECT_WEB_NAMES = {"web.run", "web__run"}
CALL_TYPES = {"function_call", "custom_tool_call"}
OUTPUT_TYPES = {"function_call_output", "custom_tool_call_output"}
REPRESENTATIONS = {"search_result_excerpt", "search_result_metadata", "historical_tool_return"}
PRIOR_STATES = {"new", "present", "unknown"}


@dataclass(frozen=True)
class Call:
    call_id: str
    line: int
    root_call_id: str
    root_line: int
    actions: tuple[str, ...]
    other_tools: tuple[str, ...]
    mixed: bool
    direct: bool


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def _read_small(path: Path, maximum: int) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError(f"Input exceeds the byte limit: {path.name}")
    return data


def _task_binding(task_root: Path) -> dict[str, Any]:
    contract = _read_small(task_root / "task_contract.json", MAX_RECORD_BYTES)
    route = _read_small(task_root / "route_decision.json", MAX_RECORD_BYTES)
    metadata = json.loads(contract)
    task_id = metadata.get("task_id") if isinstance(metadata, dict) else None
    if not isinstance(task_id, str) or not task_id.strip() or not isinstance(json.loads(route), dict):
        raise ValueError("The historical task needs a valid task contract and route decision")
    report = task_root / "research_report.md"
    return {"task_id": task_id, "contract_sha256": _sha(contract), "route_sha256": _sha(route),
            "research_report_sha256": _sha(_read_small(report, MAX_RECORD_BYTES)) if report.is_file() else None}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)


def _prior_request(path: Path | None) -> tuple[dict[str, Any] | None, tuple[str, ...] | None]:
    if path is None:
        return None, None
    raw = _read_small(path, MAX_RECORD_BYTES)
    request = json.loads(raw)
    if not isinstance(request, dict) or not isinstance(request.get("input"), (str, list, dict)):
        raise ValueError("Prior coder request must contain the actual input string, array, or object")
    content = request["input"]
    if isinstance(content, str):
        try:
            serialized = json.loads(content)
        except ValueError:
            serialized = None
        if isinstance(serialized, (list, dict)):
            content = serialized
    return {"name": path.name, "sha256": _sha(raw)}, tuple(_strings(content))


def _origin_call(payload: dict[str, Any], call_id: str, line: int) -> Call | None:
    name = payload.get("name")
    code = payload.get("arguments") or payload.get("input")
    if not isinstance(name, str) or not isinstance(code, str):
        return None
    direct = name in DIRECT_WEB_NAMES
    methods = TOOL_CALL.findall(code)
    if not direct and (name not in {"exec", "functions.exec"} or "web__run" not in methods):
        return None
    actions = tuple(sorted(set(ACTIONS.findall(code))))
    if "search_query" not in actions:
        return None
    other_tools = tuple(sorted(set(methods) - {"web__run"}))
    mixed = len(actions) > 1 or len(methods) > 1
    return Call(call_id, line, call_id, line, actions, other_tools, mixed, direct)


def _wait_cell(payload: dict[str, Any]) -> str | None:
    if payload.get("name") not in {"wait", "functions.wait"}:
        return None
    try:
        arguments = json.loads(payload.get("arguments") or payload.get("input") or "")
    except (ValueError, TypeError):
        return None
    cell = arguments.get("cell_id") if isinstance(arguments, dict) else None
    if type(cell) is int or isinstance(cell, str):
        value = str(cell)
        if value.isascii() and value.isdecimal():
            return value
    return None


def _output_blocks(output: Any) -> Iterator[tuple[str, str]]:
    if isinstance(output, str):
        yield "output", output
    elif isinstance(output, list):
        for index, block in enumerate(output):
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                yield f"output[{index}].text", block["text"]


def _raw_payload(text: str) -> str:
    # functions.exec reports transport diagnostics separately from the actual output.
    first, _, rest = text.partition("\n")
    first = first.removesuffix("\r")
    if CELL.match(first) or first == "Script completed":
        marker = OUTPUT_MARKER.search(rest)
        return rest[marker.end():] if marker else ""
    if first.lower().startswith(("tool error:", "script error:", "fatal error:", "output exceeded available model context")):
        return ""
    return text


def _raw_return(location: str, text: str) -> dict[str, Any]:
    return {"source_url": None, "result_location": location, "representation": "historical_tool_return",
            "returned_text": {"native_return": text}}


def _append(rows: list[dict[str, Any]], returned: list[dict[str, Any]], provenance: dict[str, Any]) -> None:
    if len(rows) + len(returned) > MAX_ITEMS:
        raise ValueError("Historical replay exceeds the returned-item limit")
    rows.extend({**record, "provenance": provenance.copy()} for record in returned)


def _structured_output(payload: Any, location: str, limit: int) -> list[dict[str, Any]]:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if isinstance(payload, dict):
        returned = delivered_search_results(payload, limit)
        for row in returned:
            row["result_location"] = row["result_location"].replace("item.", f"{location}.", 1)
        return returned
    return []


def _replay_transcript(path: Path, transcript_id: str, remaining_bytes: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    calls: dict[str, Call] = {}
    pending_cells: dict[str, Call] = {}
    ambiguous_calls: set[str] = set()
    ambiguous_cells: set[str] = set()
    used_call_ids: set[str] = set()
    ignored_bad_json = 0
    size = 0
    digest = hashlib.sha256()

    with path.open("rb") as stream:
        line = 0
        while raw := stream.readline(MAX_RECORD_BYTES + 2):
            line += 1
            size += len(raw)
            if len(raw.removesuffix(b"\n")) > MAX_RECORD_BYTES or size > remaining_bytes:
                raise ValueError(f"Historical transcript exceeds an input byte limit: {path.name}")
            digest.update(raw)
            try:
                event = json.loads(raw.decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError):
                ignored_bad_json += 1
                continue
            if not isinstance(event, dict):
                continue
            provenance = {"transcript_id": transcript_id, "reply_line": line, "reply_sha256": _sha(raw)}
            item = event.get("item")
            if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "web_search":
                action, _ = native_event_action_and_query(item)
                provenance.update(format="completed_web_search", event_action=action)
                if isinstance(item.get("id"), str):
                    provenance["event_id"] = item["id"]
                _append(rows, delivered_search_results(item, MAX_ITEMS - len(rows)), provenance)
                continue
            payload = event.get("payload")
            if event.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            kind, call_id = payload.get("type"), payload.get("call_id")
            if not isinstance(call_id, str) or not call_id or len(call_id) > 512:
                continue
            if kind in CALL_TYPES:
                origin = _origin_call(payload, call_id, line)
                cell = _wait_cell(payload)
                pending = pending_cells.pop(cell, None) if cell is not None else None
                if pending is not None:
                    origin = Call(call_id, line, pending.root_call_id, pending.root_line,
                                  pending.actions, pending.other_tools, pending.mixed, pending.direct)
                if origin is None:
                    if call_id in calls:
                        calls.pop(call_id)
                        ambiguous_calls.add(call_id)
                    continue
                if call_id in used_call_ids:
                    calls.pop(call_id, None)
                    ambiguous_calls.add(call_id)
                else:
                    used_call_ids.add(call_id)
                    calls[call_id] = origin
                if len(used_call_ids) + len(pending_cells) + len(ambiguous_calls) > MAX_ITEMS:
                    raise ValueError("Historical replay exceeds the call-tracking limit")
                continue
            if kind not in OUTPUT_TYPES:
                continue
            call = calls.pop(call_id, None)
            if call is None or call_id in ambiguous_calls:
                continue
            provenance.update(format="response_item", reply_call_id=call.call_id, reply_call_line=call.line,
                              search_call_id=call.root_call_id, search_call_line=call.root_line,
                              web_actions=list(call.actions), other_tools=list(call.other_tools),
                              mixed_tool_call=call.mixed)
            output = payload.get("output")
            structured = not call.mixed
            returned = _structured_output(output, "output", MAX_ITEMS - len(rows)) if structured else []
            if returned:
                _append(rows, returned, provenance)
                continue
            for location, block in _output_blocks(output):
                wait = CELL.match(block)
                if wait:
                    cell = wait[1]
                    previous = pending_cells.get(cell)
                    if previous is not None and previous.root_line != call.root_line:
                        ambiguous_cells.add(cell)
                        pending_cells.pop(cell)
                    elif cell not in ambiguous_cells:
                        pending_cells[cell] = call
                body = block if call.direct and not wait else _raw_payload(block)
                if body.strip():
                    returned = _structured_output(body, location, MAX_ITEMS - len(rows)) if structured else []
                    _append(rows, returned or [_raw_return(location, body)], provenance)

    transcript_sha = digest.hexdigest()
    for row in rows:
        row["provenance"]["transcript_sha256"] = transcript_sha
    return rows, {"id": transcript_id, "name": path.name, "sha256": transcript_sha, "byte_count": size,
                  "non_json_lines": ignored_bad_json, "unresolved_replies": len(calls) + len(pending_cells),
                  "ambiguous_call_ids": len(ambiguous_calls), "ambiguous_cell_ids": len(ambiguous_cells)}


def make_replay(task_root: Path, transcripts: list[Path], prior_coder_request: Path | None = None) -> dict[str, Any]:
    if not 1 <= len(transcripts) <= MAX_TRANSCRIPTS or len(set(path.resolve() for path in transcripts)) != len(transcripts):
        raise ValueError("Supply distinct transcript files within the transcript-count limit")
    binding = _task_binding(task_root)
    prior, prior_text = _prior_request(prior_coder_request)
    results: list[dict[str, Any]] = []
    captures: list[dict[str, Any]] = []
    remaining_bytes = MAX_INPUT_BYTES
    total_size = 0
    compared: dict[str, str] = {}
    for index, path in enumerate(transcripts, 1):
        rows, capture = _replay_transcript(path, f"transcript-{index}", remaining_bytes)
        remaining_bytes -= capture["byte_count"]
        if len(results) + len(rows) > MAX_ITEMS:
            raise ValueError("Historical replay exceeds the returned-item limit")
        for row in rows:
            states = {}
            for field, text in row["returned_text"].items():
                state = compared.get(text)
                if state is None:
                    state = ("unknown" if prior_text is None else
                             "present" if any(text in earlier for earlier in prior_text) else "new")
                    compared[text] = state
                states[field] = state
            row["prior_fields"] = states
            row["prior_presence"] = ("new" if "new" in states.values() else
                                     "present" if states and all(value == "present" for value in states.values()) else "unknown")
            total_size += len(_json_bytes(row)) + 1
            if total_size > MAX_RECEIPT_BYTES:
                raise ValueError("Historical replay exceeds the receipt byte limit")
        captures.append(capture)
        results.extend(rows)
    receipt = {"receipt_version": VERSION, "task_binding": binding, "transcripts": captures,
               "prior_coder_request": prior, "results": results}
    receipt["receipt_id"] = _sha(_json_bytes(receipt))
    return receipt


def _valid_hash(value: Any) -> bool:
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def load_replay(
    path: Path, task_root: Path, *, transcripts: list[Path] | None = None,
    prior_coder_request: Path | None = None,
) -> dict[str, Any]:
    """Check the task binding, and replay the raw inputs when explicitly supplied."""
    receipt = json.loads(_read_small(path, MAX_RECEIPT_BYTES))
    if not isinstance(receipt, dict) or receipt.get("receipt_version") != VERSION:
        raise ValueError("Unsupported historical replay receipt")
    receipt_id = receipt.pop("receipt_id", None)
    if receipt_id != _sha(_json_bytes(receipt)) or receipt.get("task_binding") != _task_binding(task_root):
        raise ValueError("Historical replay digest or selected task binding differs")
    captures, results = receipt.get("transcripts"), receipt.get("results")
    if not isinstance(captures, list) or not 1 <= len(captures) <= MAX_TRANSCRIPTS or not isinstance(results, list) or len(results) > MAX_ITEMS:
        raise ValueError("Invalid historical replay transcript or result inventory")
    hashes = {}
    for capture in captures:
        if not isinstance(capture, dict) or not isinstance(capture.get("id"), str) or not _valid_hash(capture.get("sha256")):
            raise ValueError("Invalid historical replay transcript identity")
        if capture["id"] in hashes:
            raise ValueError("Duplicate historical replay transcript identity")
        hashes[capture["id"]] = capture["sha256"]
    for row in results:
        if not isinstance(row, dict):
            raise ValueError("Invalid historical replay result")
        provenance, fields, states = row.get("provenance"), row.get("returned_text"), row.get("prior_fields")
        source_url = row.get("source_url")
        if (not isinstance(provenance, dict) or not isinstance(provenance.get("transcript_id"), str)
            or hashes.get(provenance["transcript_id"]) != provenance.get("transcript_sha256")
            or not _valid_hash(provenance.get("reply_sha256"))
            or type(provenance.get("reply_line")) is not int or provenance["reply_line"] < 1
            or not isinstance(fields, dict) or any(not isinstance(text, str) for text in fields.values())
            or not isinstance(states, dict) or states.keys() != fields.keys()
            or any(not isinstance(state, str) or state not in PRIOR_STATES for state in states.values())
            or not isinstance(row.get("prior_presence"), str) or row["prior_presence"] not in PRIOR_STATES
            or not isinstance(row.get("representation"), str) or row["representation"] not in REPRESENTATIONS
            or not isinstance(row.get("result_location"), str)
            or (source_url is not None and (not isinstance(source_url, str) or normalize_native_url(source_url) != source_url))
            or (row.get("representation") == "historical_tool_return" and source_url is not None)):
            raise ValueError("Invalid historical replay result or provenance")
    receipt["receipt_id"] = receipt_id
    if transcripts is not None:
        if make_replay(task_root, transcripts, prior_coder_request) != receipt:
            raise ValueError("Historical replay differs from the supplied transcripts or prior coder request")
    elif prior_coder_request is not None:
        raise ValueError("Prior coder request verification requires original transcripts")
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", type=Path, required=True)
    parser.add_argument("--transcript", type=Path, action="append", required=True)
    parser.add_argument("--prior-coder-request", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.output.is_symlink():
            raise ValueError("The replay output must be a new file, not a symbolic link")
        output = args.output.resolve()
        if output.is_relative_to(args.task_root.resolve()):
            raise ValueError("Write the replay receipt outside the original task workspace")
        if output.exists():
            raise FileExistsError(f"Replay receipt already exists: {output.name}")
        receipt = make_replay(args.task_root, args.transcript, args.prior_coder_request)
        payload = _json_bytes(receipt) + b"\n"
        if len(payload) > MAX_RECEIPT_BYTES:
            raise ValueError("Historical replay exceeds the receipt byte limit")
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
    except (OSError, ValueError, RecursionError) as exc:
        parser.exit(2, f"Historical replay failed: {exc}\n")
    rows = receipt["results"]
    print(json.dumps({"receipt_id": receipt["receipt_id"], "returned_items": len(rows),
                      "prior_input_coverage": {state: sum(row["prior_presence"] == state for row in rows)
                                               for state in sorted(PRIOR_STATES)}}))


if __name__ == "__main__":
    main()
