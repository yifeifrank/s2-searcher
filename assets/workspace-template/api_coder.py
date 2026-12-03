#!/usr/bin/env python3
"""Optionally code frozen research with one Responses-compatible API call."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from direct_api import load_env, load_object, parse_json_output, resolve_input
from tools.instruction_contract import extract_codebook
from tools.native_search_capture import bounded_native_receipt, normalize_native_url


SEARCH_CODER_CONTEXT_CHARACTERS = 40000


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def archived_evidence(task_root: Path) -> list[dict[str, Any]]:
    index = {
        str(row.get("cache_key", "")): row
        for row in load_ndjson(task_root / "cache" / "cache_index.jsonl")
    }
    materialized: list[dict[str, Any]] = []
    exact_passages: dict[tuple[str, str, str], dict[str, Any]] = {}
    for position, record in enumerate(load_ndjson(task_root / "evidence.ndjson"), 1):
        cache_key = str(record.get("cache_key", ""))
        start = int(record.get("start_line", 0))
        end = int(record.get("end_line", 0))
        indexed = index.get(cache_key, {})
        relative = str(indexed.get("markdown_path") or record.get("markdown_path") or f"cache/pages/{cache_key}.md")
        page = (task_root / relative).resolve()
        try:
            page.relative_to(task_root.resolve())
        except ValueError as exc:
            raise RuntimeError(f"Evidence row {position} escapes task workspace: {relative}") from exc
        lines = page.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        if start < 1 or end < start or end > len(lines):
            raise RuntimeError(f"Evidence row {position} has invalid range {start}-{end} for {relative}")
        # The ledger stays untouched. Its verified text is sent once as archived_text.
        derived_fields = {"source_excerpt", "citation_text_preview", "archived_text",
                          "search_provenance", "additional_archive_locators"}
        metadata = {key: value for key, value in record.items() if key not in derived_fields}
        pdf = indexed.get("pdf")
        pdf_origin = pdf.get("source_url") if isinstance(pdf, dict) else None
        metadata["source_url"] = str(pdf_origin or indexed.get("canonical_url") or record.get("url") or "")
        metadata["markdown_path"] = relative.replace("\\", "/")
        text = "\n".join(lines[start - 1:end])
        if not text.strip():
            continue
        source = normalize_native_url(metadata["source_url"]) or metadata["source_url"] or cache_key
        key = (source, str(record.get("content_kind", "")), text)
        previous = exact_passages.get(key)
        if previous is None:
            row = {**metadata, "archived_text": text}
            exact_passages[key] = row
            materialized.append(row)
        else:
            previous.setdefault("additional_archive_locators", []).append(metadata)
    return materialized


def native_search_excerpts(task_root: Path) -> list[tuple[bool, dict[str, Any]]]:
    """Prepare attributable text from the replay-verified native receipt."""
    cache = task_root / "cache"
    searches = load_ndjson(cache / "native_searches.ndjson", native_task_root=task_root)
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


def historical_search_excerpts(replay: dict[str, Any]) -> list[tuple[bool, dict[str, Any]]]:
    return [
        (False, {
            "source_url": returned["source_url"],
            "content_kind": returned["representation"],
            "archived_text": text,
            "search_provenance": [{
                **returned["provenance"],
                "kind": "historical_replay",
                "receipt_id": replay["receipt_id"],
                "prior_presence": returned["prior_fields"][field],
                "result_location": returned["result_location"],
                "text_field": field,
            }],
        })
        for returned in replay["results"]
        for field, text in returned["returned_text"].items()
        if returned["representation"] == "search_result_excerpt" and returned["source_url"] and text.strip()
    ]


def add_search_evidence(
    evidence: list[dict[str, Any]], excerpts: list[tuple[bool, dict[str, Any]]], max_characters: int,
) -> int:
    """Add bounded search evidence with exact same-source coverage and provenance."""
    by_source: dict[str, list[dict[str, Any]]] = {}
    for row in evidence:
        url = normalize_native_url(str(row.get("source_url") or ""))
        if url and row.get("content_kind") in {"source_text", "excerpt"}:
            by_source.setdefault(url, []).append(row)
    cited_sources = {row["source_url"] for cited, row in excerpts if cited and row.get("source_url")}
    excerpts.sort(key=lambda candidate: (
        not (candidate[0] or candidate[1]["source_url"] in cited_sources),
        -len(candidate[1]["archived_text"]),
    ))
    omitted = 0
    for _, candidate in excerpts:
        text = candidate["archived_text"]
        source = normalize_native_url(str(candidate.get("source_url") or ""))
        provenance = candidate["search_provenance"][0]
        covering = next((row for row in by_source.get(source, ()) if text in row["archived_text"]), None)
        if covering is not None:
            start = covering["archived_text"].index(text)
            provenance = {**provenance, "archived_text_span": [start, start + len(text)]}
            existing = covering.get("search_provenance", [])
            if provenance in existing:
                continue
            prefix = 2 if existing else len(', "search_provenance": []')
            size = len(json.dumps(provenance, ensure_ascii=False)) + prefix
            if size <= max_characters:
                covering.setdefault("search_provenance", []).append(provenance)
        else:
            size = len(json.dumps(candidate, ensure_ascii=False)) + (2 if evidence else 0)
            if size <= max_characters:
                evidence.append(candidate)
                by_source.setdefault(source, []).append(candidate)
        if size <= max_characters:
            max_characters -= size
        else:
            omitted += 1
    return omitted


def execute(
    task_root: Path,
    framework_root: Path,
    *,
    historical_replay: Path | None = None,
    historical_transcripts: list[Path] | None = None,
    historical_prior_coder_request: Path | None = None,
    replay_output: Path | None = None,
) -> dict[str, Any]:
    if historical_replay is None:
        if replay_output is not None or historical_transcripts or historical_prior_coder_request is not None:
            raise ValueError("Historical replay options require --historical-replay")
    elif replay_output is None or not historical_transcripts or historical_prior_coder_request is None:
        raise ValueError("Historical coding requires --historical-transcript, --historical-prior-coder-request, and --replay-output")
    replay = None
    output_root = task_root
    if historical_replay is not None and replay_output is not None:
        from tools.historical_replay import load_replay

        output_root = replay_output.resolve()
        if replay_output.is_symlink() or output_root.is_relative_to(task_root.resolve()) or output_root.exists():
            raise ValueError("Replay output must be a new directory outside the original task")
        replay = load_replay(
            historical_replay, task_root, transcripts=historical_transcripts,
            prior_coder_request=historical_prior_coder_request,
        )
    load_env(framework_root / ".env")
    contract = load_object(task_root / "task_contract.json", "task contract")
    decision = load_object(task_root / "route_decision.json", "route decision")
    if decision.get("selected_route") == "direct_api":
        raise RuntimeError("api_coder.py is only for a frozen local_agent or online_agent research package")
    if decision.get("coder_mode") != "api":
        raise RuntimeError("route_decision.json does not enable coder_mode=api")
    from validate import CODEX_NATIVE_WORKFLOW, Validation, evidence_check, research_check, strict_policy
    native_capture = decision.get("workflow_prompt") == CODEX_NATIVE_WORKFLOW
    diagnostics = io.StringIO()
    try:
        with contextlib.redirect_stdout(diagnostics):
            if replay is None:
                research_check(task_root)
            else:
                research_check(task_root, historical_replay=True)
    except SystemExit as exc:
        raise RuntimeError(diagnostics.getvalue().strip()) from exc
    if replay is None and not native_capture and not strict_policy(contract):
        evidence_validation = Validation()
        evidence_check(task_root, evidence_validation)
        if evidence_validation.errors:
            raise RuntimeError("Cannot materialize archived evidence:\n" + "\n".join(evidence_validation.errors))

    instruction_path = resolve_input(str(contract["instructions_path"]), framework_root, task_root)
    codebook_path = resolve_input(str(contract["codebook_path"]), framework_root, task_root)
    schema_path = resolve_input(str(contract["output_schema_path"]), framework_root, task_root)
    instruction = instruction_path.read_text(encoding="utf-8-sig")
    codebook = load_object(codebook_path, "extracted codebook mirror")
    if extract_codebook(instruction) != codebook:
        raise RuntimeError("Extracted codebook mirror differs from the combined instruction")

    research_report = task_root / "research_report.md"
    if not research_report.is_file():
        raise RuntimeError("research_report.md is missing; validate the research freeze before coding")
    evidence = archived_evidence(task_root)
    research_context: dict[str, Any] = {
        "objective": contract.get("objective", ""),
        "metadata": contract.get("metadata", {}),
        "instruction_contract": instruction,
        "extracted_codebook_mirror": codebook,
        "output_schema_guidance": load_object(schema_path, "output schema"),
        "research_report": research_report.read_text(encoding="utf-8-sig"),
        "archived_evidence": evidence,
    }
    worklog = task_root / "searcher_worklog.json"
    if worklog.is_file():
        research_context["searcher_worklog"] = load_object(worklog, "searcher worklog")

    max_characters = int(os.environ.get("EVIDENCE_CODER_MAX_INPUT_CHARACTERS", "500000"))
    serialized = json.dumps(research_context, ensure_ascii=False)
    if len(serialized) > max_characters:
        raise RuntimeError(
            f"Frozen coding input is {len(serialized)} characters, exceeding {max_characters}; "
            "refine the archive or configure a larger limit"
        )
    excerpts = native_search_excerpts(task_root) if native_capture else []
    if replay is not None:
        excerpts.extend(historical_search_excerpts(replay))
    omitted = len(excerpts)
    if excerpts:
        omission_field = "archived_search_passages_omitted"
        reserve = len(f', "{omission_field}": {omitted}')
        search_budget = min(SEARCH_CODER_CONTEXT_CHARACTERS, max_characters - len(serialized) - reserve)
        if search_budget >= 0:
            omitted = add_search_evidence(evidence, excerpts, search_budget)
            if omitted:
                research_context[omission_field] = omitted
            serialized = json.dumps(research_context, ensure_ascii=False)

    model = os.environ.get("EVIDENCE_CODER_MODEL", "").strip()
    api_key = os.environ.get("EVIDENCE_CODER_API_KEY", "").strip()
    base_url = os.environ.get("EVIDENCE_CODER_BASE_URL", "https://api.openai.com/v1").strip()
    timeout = float(os.environ.get("EVIDENCE_CODER_TIMEOUT_SECONDS", "300"))
    effort = os.environ.get("EVIDENCE_CODER_REASONING_EFFORT", "").strip()
    if not model or not api_key:
        raise RuntimeError("EVIDENCE_CODER_MODEL and EVIDENCE_CODER_API_KEY are required for coder_mode=api")

    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Install requirements.txt before using the optional API coder") from exc

    system = (framework_root / "prompts" / "coder" / "api_coder.md").read_text(encoding="utf-8")
    if replay is not None:
        output_root.mkdir(mode=0o700, parents=True, exist_ok=False)
    directory_mode = 0o700 if replay is not None else 0o777
    api_dir = output_root / "api"
    api_dir.mkdir(mode=directory_mode, parents=True, exist_ok=True)
    request_record = {
        "request_version": "frozen-evidence-coder-v2",
        "created_at": now(),
        "model": model,
        "base_url": base_url,
        "input_character_count": len(serialized),
        "system": system,
        "input": research_context,
    }
    if excerpts:
        request_record["archived_search_passages_omitted"] = omitted
    if replay is not None:
        request_record["historical_replay"] = {key: replay[key] for key in ("receipt_id", "task_binding")}
    (api_dir / "coder_request.json").write_text(
        json.dumps(request_record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0)
    arguments: dict[str, Any] = {
        "model": model,
        "instructions": system,
        "input": serialized,
        "text": {"format": {"type": "json_object"}},
    }
    if effort:
        arguments["reasoning"] = {"effort": effort}
    response = client.responses.create(**arguments)
    raw = response.model_dump() if hasattr(response, "model_dump") else {"output_text": str(response)}
    (api_dir / "coder_response.json").write_text(
        json.dumps(raw, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )

    parsed = parse_json_output(str(response.output_text))
    if not {"final_output", "summary", "open_gaps"} <= parsed.keys():
        raise RuntimeError("API coder response must contain final_output, summary, and open_gaps")
    final_output = parsed["final_output"]
    open_gaps = parsed["open_gaps"]
    if not isinstance(final_output, dict) or not isinstance(open_gaps, list):
        raise RuntimeError("API coder final_output must be an object and open_gaps must be an array")
    if set(final_output) != set(codebook):
        raise RuntimeError("API coder final_output top-level keys do not exactly match the codebook")

    report = {
        "task_id": str(contract.get("task_id", "")),
        "status": "complete" if not open_gaps else "needs_more_research",
        "summary": str(parsed["summary"]),
        "execution_route": str(decision.get("selected_route")),
        "final_output": final_output,
        "open_gaps": [str(item) for item in open_gaps],
        "evidence_file": "evidence.ndjson" if replay is None else "api/coder_request.json",
    }
    if replay is not None:
        from jsonschema import validate

        validate(report, load_object(framework_root / "schemas/final_report.schema.json", "final report schema"))
        if schema_path.name != "final_report.schema.json":
            validate(final_output, research_context["output_schema_guidance"])
    output_dir = output_root / "output"
    output_dir.mkdir(mode=directory_mode, parents=True, exist_ok=True)
    (output_dir / "final_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (api_dir / "coder_execution.json").write_text(
        json.dumps(
            {
                "execution_version": "single-call-api-coder-v1",
                "completed_at": now(),
                "model": model,
                "base_url": base_url,
                "response_id": raw.get("id") if isinstance(raw, dict) else None,
                "model_call_count": 1,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", required=True)
    parser.add_argument("--framework-root", default=str(Path(__file__).resolve().parent))
    parser.add_argument("--historical-replay", type=Path, help="Validated replay receipt for the original sealed task")
    parser.add_argument("--historical-transcript", type=Path, action="append", help="Original transcript used to build the receipt, in receipt order")
    parser.add_argument("--historical-prior-coder-request", type=Path, help="Original prior request used to build the replay receipt")
    parser.add_argument("--replay-output", type=Path, help="New directory outside the original task for replay outputs")
    args = parser.parse_args()
    report = execute(
        Path(args.task_root).expanduser().resolve(),
        Path(args.framework_root).expanduser().resolve(),
        historical_replay=args.historical_replay.expanduser() if args.historical_replay is not None else None,
        historical_transcripts=[path.expanduser() for path in args.historical_transcript or ()],
        historical_prior_coder_request=(args.historical_prior_coder_request.expanduser()
                                        if args.historical_prior_coder_request is not None else None),
        replay_output=args.replay_output.expanduser() if args.replay_output is not None else None,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
