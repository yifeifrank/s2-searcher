#!/usr/bin/env python3
"""Validate a generated project, research freeze, or completed task."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from tools.immutable_storage import contained, readonly
from tools.instruction_contract import extract_codebook
from tools.native_search_capture import bounded_native_receipt, normalize_native_url, verify_returned_search_results
from tools.search_selection import SELECTION_FILE, archived_search_excerpts
from tools.pdf_ingest import PDF_BACKEND, TEXT_START_LINE, verify_original
from tools.research_tools import validate_quotation, verify_capture_metadata
from tools.task_integrity import INPUT_VERSION, LEGACY_INPUT_VERSION, prepare_identity, sha256, stable_contract, verify_completion
from router import route_contract


ONLINE_WORKLOG_VERSION = "online-research-v1-20260812"
CODEX_NATIVE_WORKFLOW = "prompts/workflows/online_agent_codex_native.md"


class Validation:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.schemas: dict[Path, Any] = {}

    def require(self, condition: bool, message: str) -> None:
        if not condition:
            self.errors.append(message)

    def finish(self, label: str) -> None:
        if self.errors:
            print(f"FAIL: {label}")
            for item in self.errors:
                print(f"- {item}")
            raise SystemExit(1)
        print(f"OK: {label}")


def load_json(path: Path, check: Validation, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        check.errors.append(f"Invalid {label} at {path}: {exc}")
        return None


def load_ndjson(path: Path, check: Validation, label: str, *, native_task_root: Path | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        check.errors.append(f"Missing {label}: {path}")
        return rows
    try:
        text = (path.read_text(encoding="utf-8-sig", errors="replace") if native_task_root is None
                else bounded_native_receipt(native_task_root, path.name))
    except (OSError, ValueError) as exc:
        check.errors.append(f"Cannot read {label}: {exc}")
        return rows
    for number, raw in enumerate(text.split("\n"), 1):
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except (json.JSONDecodeError, RecursionError) as exc:
            check.errors.append(f"Invalid {label} JSON on line {number}: {exc}")
            continue
        if not isinstance(item, dict):
            check.errors.append(f"{label} line {number} is not an object")
            continue
        rows.append(item)
    return rows


def validate_schema(instance: Any, schema_path: Path, check: Validation, label: str) -> None:
    try:
        import jsonschema
    except ImportError:
        check.errors.append(f"jsonschema is required to validate {label}; install requirements.txt")
        return
    try:
        if schema_path not in check.schemas:
            schema = load_json(schema_path, check, label + " schema")
            if not isinstance(schema, dict):
                check.errors.append(f"{label} schema must contain an object")
                return
            validator_type = jsonschema.validators.validator_for(schema)
            validator_type.check_schema(schema)
            check.schemas[schema_path] = validator_type(schema)
        check.schemas[schema_path].validate(instance)
    except jsonschema.ValidationError as exc:
        check.errors.append(f"{label} schema validation failed: {exc.message}")
    except jsonschema.SchemaError as exc:
        check.errors.append(f"{label} has an invalid JSON Schema: {exc.message}")


def strict_policy(contract: Any) -> bool:
    return not isinstance(contract, dict) or contract.get("validation_policy") != "format"


def resolve_contract_path(value: Any, framework_root: Path, task_root: Path) -> Path:
    raw = Path(str(value or "")).expanduser()
    if raw.is_absolute():
        return raw.resolve()
    framework_candidate = (framework_root / raw).resolve()
    if framework_candidate.exists():
        return framework_candidate
    return (task_root / raw).resolve()


def project_check(root: Path) -> None:
    check = Validation()
    required = [
        "README.md",
        "AGENTS.md",
        "CLAUDE.md",
        "framework.json",
        "router.py",
        "validate.py",
        "tools/immutable_storage.py",
        "batch.py",
        "inquiry.py",
        "direct_api.py",
        "api_coder.py",
        "task_instruction.md",
        ".env.example",
        "inputs/instruction.md",
        "inputs/codebook.json",
        "inputs/inquiry_instruction.md",
        "inputs/inquiry_codebook.json",
        "schemas/task_contract.schema.json",
        "schemas/route_decision.schema.json",
        "schemas/final_report.schema.json",
        "schemas/evidence_record.schema.json",
        "schemas/searcher_worklog.schema.json",
        "tools/task_integrity.py",
        "tools/native_search_capture.py",
        "tools/research_tools.py",
        "tools/local_ingest.py",
        "tools/instruction_contract.py",
        "prompts/coder/api_coder.md",
        "prompts/workflows/local_agent.md",
        "prompts/workflows/online_agent.md",
        "prompts/workflows/online_agent_codex_native.md",
    ]
    for relative in required:
        check.require((root / relative).is_file(), f"Missing required file: {relative}")
    for relative in (".codex/agents", ".claude/agents", "prompts/roles"):
        check.require(not (root / relative).exists(), f"Standalone package must not include an agent-role directory: {relative}")

    schema_files = [
        "schemas/task_contract.schema.json",
        "schemas/route_decision.schema.json",
        "schemas/final_report.schema.json",
        "schemas/evidence_record.schema.json",
        "schemas/searcher_worklog.schema.json",
    ]
    for relative in schema_files:
        schema = load_json(root / relative, check, relative)
        check.require(isinstance(schema, dict), f"{relative} must contain a JSON object")

    config = load_json(root / "framework.json", check, "framework configuration")
    codebook = load_json(root / "inputs/codebook.json", check, "codebook")
    inquiry_codebook = load_json(
        root / "inputs/inquiry_codebook.json", check, "inquiry codebook"
    )
    check.require(isinstance(config, dict), "framework.json must contain an object")
    check.require(isinstance(codebook, dict), "inputs/codebook.json must contain an object")
    check.require(
        isinstance(inquiry_codebook, dict),
        "inputs/inquiry_codebook.json must contain an object",
    )
    inquiry_instruction = root / "inputs/inquiry_instruction.md"
    if inquiry_instruction.is_file() and isinstance(inquiry_codebook, dict):
        try:
            embedded_inquiry_codebook = extract_codebook(
                inquiry_instruction.read_text(encoding="utf-8-sig")
            )
        except ValueError as exc:
            check.errors.append(f"Invalid inquiry instruction contract: {exc}")
        else:
            check.require(
                embedded_inquiry_codebook == inquiry_codebook,
                "inquiry_codebook.json differs from the codebook embedded in inquiry_instruction.md",
            )
    if isinstance(config, dict):
        check.require(config.get("validation_policy", "format") in ("format", "strict"),
                      "framework validation_policy must be format or strict")
        instructions_path = root / str(config.get("instructions_path", ""))
        codebook_path = root / str(config.get("codebook_path", ""))
        check.require(instructions_path.is_file(), "framework instructions_path does not name a file")
        check.require(codebook_path.is_file(), "framework codebook_path does not name a file")
        if instructions_path.is_file() and isinstance(codebook, dict):
            try:
                embedded_codebook = extract_codebook(
                    instructions_path.read_text(encoding="utf-8-sig")
                )
            except ValueError as exc:
                check.errors.append(f"Invalid combined instruction contract: {exc}")
            else:
                check.require(
                    embedded_codebook == codebook,
                    "inputs/codebook.json differs from the codebook embedded in instruction.md",
                )
        runtime = config.get("runtime_support")
        check.require(runtime in {"codex", "claude", "both"}, "runtime_support must be codex, claude, or both")
        check.require(config.get("coder_mode_default") == "none", "coder_mode_default must remain none")
        if runtime in {"codex", "both"}:
            codex_files = [
                ".codex/config.toml",
                ".agents/skills/research-tools/SKILL.md",
            ]
            for relative in codex_files:
                check.require((root / relative).is_file(), f"Missing Codex file: {relative}")
            config_path = root / ".codex/config.toml"
            codex_config = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
            check.require("[agents" not in codex_config, "Standalone framework must not register child agents")
            check.require("multi_agent" not in codex_config, "Standalone framework must not enable multi-agent support")
            check.require('sandbox_mode = "workspace-write"' in codex_config, "Codex must default to workspace-write")
            check.require('approval_policy = "never"' in codex_config, "Codex batch mode must deny escalation without prompting")
            check.require("[sandbox_workspace_write]" in codex_config and "network_access = true" in codex_config, "Codex workspace-write must permit online research network access")
            check.require("[agents.coder]" not in codex_config, "Coder must not be registered as a Codex agent")
            check.require(not (root / ".codex/agents/coder.toml").exists(), "Codex coder agent file must be absent")
        if runtime in {"claude", "both"}:
            claude_files = [
                ".claude/settings.json",
                ".claude/skills/research-tools/SKILL.md",
            ]
            for relative in claude_files:
                check.require((root / relative).is_file(), f"Missing Claude file: {relative}")
            claude_settings = load_json(root / ".claude/settings.json", check, "Claude settings")
            if isinstance(claude_settings, dict):
                permissions = claude_settings.get("permissions", {})
                sandbox = claude_settings.get("sandbox", {})
                check.require(permissions.get("defaultMode") == "dontAsk", "Claude must default to non-escalating dontAsk mode")
                check.require("Agent" in permissions.get("deny", []), "Claude must deny child-agent launches")
                check.require(sandbox.get("enabled") is True, "Claude Bash sandbox must be enabled")
                check.require(sandbox.get("failIfUnavailable") is True, "Claude sandbox must fail closed when unavailable")
            check.require(not (root / ".claude/agents/coder.md").exists(), "Claude coder agent file must be absent")

    marker_checks = [
        ("task_instruction.md", "Do not launch child agents"),
        ("prompts/workflows/online_agent.md", ONLINE_WORKLOG_VERSION),
        ("prompts/workflows/online_agent.md", "must_include"),
        ("prompts/workflows/online_agent.md", "--force-refresh"),
        ("prompts/workflows/online_agent.md", "--payload-json"),
        ("prompts/workflows/online_agent.md", "research_report.md"),
        ("prompts/workflows/online_agent.md", "library-search"),
        ("prompts/workflows/online_agent_codex_native.md", "Codex native web search"),
        ("prompts/workflows/online_agent_codex_native.md", "source traceable"),
        ("prompts/workflows/online_agent_codex_native.md", "Do not run `validate.py research`"),
        ("prompts/workflows/local_agent.md", "library-search"),
        ("prompts/coder/api_coder.md", "one independent API request"),
        ("api_coder.py", "max_retries=0"),
        ("api_coder.py", '"model_call_count": 1'),
        ("batch.py", "For `local_agent` and `online_agent`"),
        ("batch.py", "--unsafe-unattended"),
        ("batch.py", "api-failure-mode"),
        ("batch.py", "kill_process_tree"),
        ("batch.py", "progress_reporter"),
        ("batch.py", "session_state.json"),
        ("batch.py", "native_searches.ndjson"),
        ("batch.py", "--codex-search-mode"),
        ("batch.py", "NativeSnapshotCoordinator"),
        ("inquiry.py", '"work_mode": "inquiry"'),
        ("inquiry.py", "--unsafe-unattended"),
        ("tools/research_tools.py", "library-search"),
        ("tools/local_ingest.py", "--share-with-library"),
    ]
    for relative, marker in marker_checks:
        path = root / relative
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        check.require(marker in text, f"Preserved workflow marker missing from {relative}: {marker}")
    check.finish("project structure, prompts, and JSON inputs are valid")


def evidence_check(task_root: Path, check: Validation) -> tuple[list[dict[str, Any]], list[str]]:
    evidence = load_ndjson(task_root / "evidence.ndjson", check, "evidence archive")
    index_rows = load_ndjson(task_root / "cache" / "cache_index.jsonl", check, "cache index")
    indexed: dict[str, dict[str, Any]] = {}
    indexed_pages: set[str] = set()
    page_lines: dict[Path, list[str]] = {}
    verified_pdfs: set[tuple[str, str]] = set()
    for position, row in enumerate(index_rows, 1):
        key = str(row.get("cache_key", "")).strip()
        relative = str(row.get("markdown_path", "")).replace("\\", "/")
        if row.get("backend") == PDF_BACKEND:
            pdf = row.get("pdf")
            if not isinstance(pdf, dict):
                check.errors.append(f"PDF cache row {position} lacks original and page provenance")
            else:
                original = (str(pdf.get("original_path", "")), str(pdf.get("sha256", "")))
                physical_page, page_count = pdf.get("physical_page"), pdf.get("page_count")
                check.require(type(physical_page) is int and type(page_count) is int
                              and 1 <= physical_page <= page_count,
                              f"PDF cache row {position} has an invalid physical page locator")
                check.require(pdf.get("text_method") in {"text", "ocr"}
                              and pdf.get("text_start_line") == TEXT_START_LINE,
                              f"PDF cache row {position} has invalid extraction provenance")
                if original not in verified_pdfs:
                    try:
                        verify_original(task_root, pdf)
                        verified_pdfs.add(original)
                    except (OSError, ValueError) as exc:
                        check.errors.append(f"PDF cache row {position}: {exc}")
        check.require(bool(key), f"Cache index row {position} has no cache_key")
        check.require(bool(relative), f"Cache index row {position} has no markdown_path")
        if key:
            if key in indexed:
                previous = indexed[key]
                for field in ("page_sha256", "markdown_path", "canonical_url", "backend", "content_kind", "storage_version", "capture_id"):
                    check.require(previous.get(field) == row.get(field), f"Conflicting cache identity for {key}: {field}")
            indexed[key] = row
        if relative:
            page = task_root / relative
            try:
                contained(task_root, page)
            except ValueError:
                check.errors.append(f"Cache index row {position} escapes the task workspace: {relative}")
            else:
                check.require(page.is_file(), f"Cache index row {position} refers to missing page: {relative}")
                if page.is_file():
                    try:
                        expected = verify_capture_metadata(row)
                        if row.get("storage_version") == 2:
                            check.require(not page.is_symlink() and readonly(page),
                                          f"Immutable capture {key} must be a read-only file")
                        check.require(sha256(page) == expected,
                                      f"Cache index row {position} has mismatched page_sha256")
                    except (OSError, ValueError) as exc:
                        check.errors.append(f"Cache index row {position}: {exc}")
                indexed_pages.add(relative)

    actual_pages = sorted(
        path.relative_to(task_root).as_posix()
        for path in (task_root / "cache" / "pages").glob("*.md")
    ) if (task_root / "cache" / "pages").exists() else []
    check.require(indexed_pages == set(actual_pages), "cache_index.jsonl does not exactly inventory cache/pages/*.md")

    for position, row in enumerate(evidence, 1):
        validate_schema(row, Path(__file__).resolve().parent / "schemas/evidence_record.schema.json", check, f"Evidence row {position}")
        key = str(row.get("cache_key", "")).strip()
        start = row.get("start_line")
        end = row.get("end_line")
        check.require(bool(key), f"Evidence row {position} has no cache_key")
        check.require(key in indexed, f"Evidence row {position} uses an unindexed cache_key: {key}")
        check.require(isinstance(start, int) and not isinstance(start, bool) and start >= 1, f"Evidence row {position} has invalid start_line")
        check.require(
            isinstance(end, int) and not isinstance(end, bool) and isinstance(start, int) and end >= start,
            f"Evidence row {position} has invalid end_line",
        )
        entry = indexed.get(key, {})
        if entry.get("backend") == PDF_BACKEND:
            pdf = entry.get("pdf")
            check.require(isinstance(pdf, dict) and row.get("pdf") == pdf,
                          f"Evidence row {position} PDF provenance differs from cache index")
            check.require(type(start) is int and start >= TEXT_START_LINE,
                          f"Evidence row {position} must cite extracted PDF text below the header")
        relative = str(entry.get("markdown_path", f"cache/pages/{key}.md"))
        page = task_root / relative
        try:
            contained(task_root, page)
        except ValueError:
            continue
        if page.is_file() and isinstance(end, int) and isinstance(start, int):
            try:
                if page not in page_lines:
                    if len(page_lines) >= 8:
                        page_lines.pop(next(iter(page_lines)))
                    page_lines[page] = page.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                lines = page_lines[page]
            except OSError as exc:
                check.errors.append(f"Cannot read evidence page {relative}: {exc}")
                continue
            line_count = len(lines)
            check.require(end <= line_count, f"Evidence row {position} ends at {end}, but {relative} has {line_count} lines")
            excerpt = "\n".join(lines[start - 1:end])
            check.require(row.get("source_excerpt") == excerpt, f"Evidence row {position} excerpt differs from cited lines")
            check.require(row.get("page_sha256") == entry.get("page_sha256"), f"Evidence row {position} page hash differs from cache index")
            check.require(row.get("content_kind") == entry.get("content_kind"), f"Evidence row {position} content_kind differs from cache index")
            if entry.get("content_kind") == "summary":
                check.require(not any(field in row for field in ("quote", "exact_quote", "quote_fragments")),
                              f"Evidence row {position}: a summary cannot support an original-source quotation")
            try:
                validate_quotation(row, excerpt)
            except ValueError as exc:
                check.errors.append(f"Evidence row {position}: {exc}")
    return evidence, actual_pages


def validate_research_report(task_root: Path, check: Validation, *, legacy: bool = False) -> str:
    report_path = task_root / "research_report.md"
    try:
        report = report_path.read_text(encoding="utf-8-sig")
    except Exception as exc:  # noqa: BLE001
        check.errors.append(f"Invalid research_report.md: {exc}")
        return ""
    check.require(bool(report.strip()), "research_report.md is empty")
    if legacy:
        for heading in ("# Research Report", "## Summary", "## Evidence", "## Conflicts and Uncertainty", "## Open Gaps"):
            check.require(heading in report, f"research_report.md missing heading: {heading}")
        check.require(len(report.strip()) >= 120, "research_report.md is too short to be a useful frozen handoff")
    return report


def validate_native_research(
    task_root: Path, pages: list[str], report: str, check: Validation, *, open_gaps: Any, legacy: bool,
) -> tuple[int, int]:
    """Validate launcher-owned native evidence even under format acceptance."""
    native_searches = load_ndjson(
        task_root / "cache" / "native_searches.ndjson",
        check,
        "native search metadata",
        native_task_root=task_root,
    )
    native_sources = load_ndjson(
        task_root / "cache" / "native_sources.ndjson",
        check,
        "native source metadata",
        native_task_root=task_root,
    )
    empty_searches = 0
    opened_urls: set[str] = set()
    try:
        empty_searches, opened_urls = verify_returned_search_results(task_root, native_searches)
    except (OSError, ValueError, RecursionError) as exc:
        check.errors.append(str(exc))
    searches = sum(row.get("action") == "search" for row in native_searches)
    seen_urls: set[str] = set()
    for position, row in enumerate(native_sources, 1):
        url = str(row.get("url", "")).strip()
        normalized_url = normalize_native_url(url)
        check.require(
            bool(normalized_url),
            f"Native source row {position} has an invalid URL",
        )
        check.require(
            normalized_url not in seen_urls,
            f"Native source URL is duplicated: {url}",
        )
        if normalized_url:
            seen_urls.add(normalized_url)
        snapshot = row.get("snapshot")
        if "snapshot" in row:
            status = snapshot.get("status") if isinstance(snapshot, dict) else None
            check.require(
                isinstance(status, str) and status in {"not_requested", "success", "error"},
                f"Native source row {position} has an invalid snapshot receipt",
            )
        if isinstance(snapshot, dict) and snapshot.get("status") == "success":
            relative = str(snapshot.get("markdown_path", "")).replace("\\", "/")
            check.require(bool(relative), f"Native source row {position} snapshot has no markdown_path")
            if relative:
                page = task_root / relative
                try:
                    contained(task_root, page)
                except ValueError:
                    check.errors.append(f"Native source row {position} snapshot escapes the task workspace")
                else:
                    check.require(page.is_file() and relative in pages,
                                  f"Native source row {position} snapshot is missing or unindexed: {relative}")
    report_urls = {
        url for match in re.findall(r"https?://[^\s<>\]\[\"']+", report)
        if (url := normalize_native_url(match))
    }
    check.require(report_urls <= seen_urls, "Every URL in research_report.md must appear in native_sources.ndjson")
    if legacy:
        check.require(bool(native_sources), "Codex-native research must expose at least one source URL")
    elif not native_sources:
        documented_gap = isinstance(open_gaps, list) and any(isinstance(gap, str) and gap.strip() for gap in open_gaps)
        check.require(searches > 0 and empty_searches == searches and documented_gap,
                      "A source-free native run needs verified empty search results and a documented open gap")
    if not legacy and not searches:
        check.require(bool(report_urls) and report_urls <= opened_urls,
                      "With zero keyword searches, each report citation must identify a verified native open target")
    return searches, len(native_sources)


def audit_online_worklog(
    task_root: Path, worklog: dict[str, Any], check: Validation, *, legacy: bool,
) -> int:
    framework_root = Path(__file__).resolve().parent
    before = len(check.errors)
    validate_schema(worklog, framework_root / "schemas/searcher_worklog.schema.json", check, "Searcher worklog")
    if len(check.errors) != before:
        return 0
    if legacy:
        try:
            plan = (task_root / "plan.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            check.errors.append(f"Invalid plan.md: {exc}")
        else:
            for heading in ("# Research Plan:", "## Objective", "## Steps", "## Todo", "## Expected Gaps"):
                check.require(heading in plan, f"plan.md missing heading: {heading}")
    check.require(worklog["contract_version"] == ONLINE_WORKLOG_VERSION, "Online research worklog version mismatch")
    completed = {"complete"} if legacy else {"complete", "completed"}
    check.require(worklog["status"] in completed, "Online research worklog is not complete")
    todo_ids = [todo["id"] for todo in worklog["todo"]]
    check.require(len(todo_ids) == len(set(todo_ids)), "Online-research todo IDs are not unique")
    for todo in worklog["todo"]:
        status = todo["status"]
        todo_id = todo["id"]
        check.require(status in completed or status in {"blocked", "not_applicable"}, f"Todo {todo_id} is not terminal")
        if legacy:
            check.require(todo["attempts"] <= 3, f"Legacy todo {todo_id} exceeds three attempts")
        if status == "blocked":
            check.require(bool(worklog["open_gaps"]), "Blocked todos exist but open_gaps is empty")
            if legacy:
                check.require(todo["attempts"] == 3, f"Blocked todo {todo_id} must record three attempts")

    iterations = worklog["search_iterations"]
    numbers = [item["iteration"] for item in iterations]
    if legacy:
        check.require(bool(numbers) and numbers == list(range(1, len(iterations) + 1)),
                      "Search iteration numbers are not exact and consecutive")
    else:
        check.require(len(numbers) == len(set(numbers)), "Search iteration IDs are not unique")
    for item in iterations:
        check.require(set(item["todo_ids"]) <= set(todo_ids), f"Search iteration {item['iteration']} has invalid todo_ids")

    log_rows = load_ndjson(task_root / "cache" / "research_log.ndjson", check, "research log")
    for row in log_rows:
        if "capture_path" in row:
            capture = task_root / str(row["capture_path"])
            try:
                contained(task_root, capture)
                check.require(sha256(capture) == row.get("capture_sha256"), "Recorded search capture hash differs")
            except (OSError, ValueError) as exc:
                check.errors.append(f"Recorded search capture is missing, unreadable, or escapes the task: {exc}")
    return sum(row.get("action") == "search" for row in log_rows)


def validate_online_research(
    task_root: Path, contract: dict[str, Any], evidence: list[dict[str, Any]],
    pages: list[str], check: Validation, *, native_capture: bool, report: str, strict: bool,
) -> None:
    worklog = load_json(task_root / "searcher_worklog.json", check, "online research worklog")
    if not isinstance(worklog, dict):
        check.errors.append("Online research worklog must contain an object")
        return
    check.require(worklog.get("task_id") == contract.get("task_id"), "Searcher worklog task_id differs from contract")
    expected_capture_mode = "codex_native" if native_capture else "provider"
    check.require((worklog.get("search_capture_mode") or "provider") == expected_capture_mode,
                  f"search_capture_mode must be {expected_capture_mode} for the selected workflow")

    legacy = "validation_policy" not in contract
    provider_searches = audit_online_worklog(task_root, worklog, check, legacy=legacy) if strict else 0
    if native_capture:
        searches, source_count = validate_native_research(
            task_root, pages, report, check, open_gaps=worklog.get("open_gaps"), legacy=legacy,
        )
        check.require(type(worklog.get("native_source_count")) is int and worklog["native_source_count"] == source_count,
                      "Worklog native_source_count differs from native_sources.ndjson")
    else:
        searches = provider_searches
    maximum = int(contract.get("budgets", {}).get("max_search_calls", 40))
    check.require(maximum >= 1, "Online max_search_calls must be at least 1")
    count_source = "native_searches.ndjson" if native_capture else "research_log.ndjson"
    check.require(type(worklog.get("search_call_count")) is int and worklog["search_call_count"] == searches,
                  f"Worklog search_call_count differs from {count_source}")
    minimum = 1 if legacy else 0
    check.require(minimum <= searches <= maximum, f"Search call count must be within {minimum}..{maximum}")
    check.require(worklog.get("frozen_pages") == pages, "frozen_pages must exactly match cached pages in sorted order")
    check.require(type(worklog.get("frozen_page_count")) is int and worklog["frozen_page_count"] == len(pages),
                  "frozen_page_count is inaccurate")
    check.require(type(worklog.get("evidence_count")) is int and worklog["evidence_count"] == len(evidence),
                  "Worklog evidence_count is inaccurate")


def research_check(task_root: Path, *, audit: bool = False, historical_replay: bool = False) -> None:
    check = Validation()
    contract = load_json(task_root / "task_contract.json", check, "task contract")
    decision = load_json(task_root / "route_decision.json", check, "route decision")
    if historical_replay:
        try:
            verify_completion(task_root)
        except (OSError, ValueError) as exc:
            check.errors.append(f"Cannot verify historical completion: {exc}")
    contract_check(task_root, contract, decision, check, audit=audit, historical_replay=historical_replay)
    if check.errors:
        check.finish("research input contract")
    route = decision["selected_route"]
    native_capture = decision.get("workflow_prompt") == CODEX_NATIVE_WORKFLOW
    strict = audit or historical_replay or strict_policy(contract)
    check.require(route in {"local_agent", "online_agent"}, "research validation is only for agent routes")
    report = validate_research_report(task_root, check, legacy="validation_policy" not in contract)
    if strict or native_capture:
        evidence, pages = evidence_check(task_root, check)
        if route == "online_agent":
            validate_online_research(task_root, contract, evidence, pages, check,
                                     native_capture=native_capture, report=report, strict=strict)
    validate_search_selections(task_root, native_capture, check)
    check.finish(acceptance_message("research report format accepted", strict=strict, native_capture=native_capture))


def task_check(task_root: Path, *, audit: bool = False) -> None:
    check = Validation()
    framework_root = Path(__file__).resolve().parent
    contract = load_json(task_root / "task_contract.json", check, "task contract")
    decision = load_json(task_root / "route_decision.json", check, "route decision")
    report = load_json(task_root / "output" / "final_report.json", check, "final report")
    check.require(isinstance(contract, dict), "task_contract.json must contain an object")
    check.require(isinstance(decision, dict), "route_decision.json must contain an object")
    check.require(isinstance(report, dict), "output/final_report.json must contain an object")
    if not (isinstance(contract, dict) and isinstance(decision, dict) and isinstance(report, dict)):
        check.finish("completed task is internally consistent")
        return

    codebook = contract_check(task_root, contract, decision, check, audit=audit)
    if check.errors:
        check.finish("structured input contract")
    strict = audit or strict_policy(contract)
    native_capture = decision.get("workflow_prompt") == CODEX_NATIVE_WORKFLOW
    validate_schema(report, framework_root / "schemas/final_report.schema.json", check, "Final report")

    check.require(report.get("task_id") == contract.get("task_id"), "Final report task_id differs from contract")
    check.require(report.get("execution_route") == decision.get("selected_route"), "Final report execution_route differs from route decision")
    check.require(report.get("evidence_file") == "evidence.ndjson", "Final report evidence_file must be evidence.ndjson")
    check.require(isinstance(report.get("final_output"), dict), "final_output must be an object")
    check.require(isinstance(report.get("open_gaps"), list), "open_gaps must be an array")
    research_report = ""
    if decision.get("selected_route") in {"local_agent", "online_agent"}:
        check.require(decision.get("coder_mode") == "api" or decision.get("deliverable") == "structured", "Agent-route structured reports require an explicit structured deliverable or API coder")
        research_report = validate_research_report(task_root, check, legacy="validation_policy" not in contract)

    output_schema_path = resolve_contract_path(contract.get("output_schema_path"), framework_root, task_root)
    if output_schema_path.is_file():
        candidate = report if output_schema_path.name == "final_report.schema.json" else report.get("final_output")
        validate_schema(candidate, output_schema_path, check, "Contract output")
    else:
        check.errors.append(f"Output schema does not exist: {output_schema_path}")

    if isinstance(codebook, dict) and isinstance(report.get("final_output"), dict):
        expected_keys = set(codebook)
        actual_keys = set(report["final_output"])
        check.require(actual_keys == expected_keys, "final_output top-level keys must exactly match the codebook")

    if strict or native_capture:
        evidence, pages = evidence_check(task_root, check)
        if decision.get("selected_route") == "online_agent":
            validate_online_research(task_root, contract, evidence, pages, check,
                                     native_capture=native_capture, report=research_report, strict=strict)
    validate_search_selections(task_root, native_capture, check)
    check.finish(acceptance_message("output schema accepted", strict=strict, native_capture=native_capture))


def validate_search_selections(task_root: Path, native_capture: bool, check: Validation) -> None:
    if not check.errors and (task_root / SELECTION_FILE).exists():
        try:
            archived_search_excerpts(task_root, native_capture)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            check.errors.append(f"Invalid archived search snippet: {exc}")


def acceptance_message(message: str, *, strict: bool, native_capture: bool) -> str:
    if strict:
        return f"{message}; provenance audit passed; review remains unreviewed"
    if native_capture:
        return f"{message}; native evidence integrity passed; full provenance not audited"
    return f"{message}; provenance not audited"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("project")
    for name in ("research", "task", "audit"):
        command = subparsers.add_parser(name)
        command.add_argument("--task-root", required=True)
    args = parser.parse_args()
    if args.command == "project":
        project_check(Path.cwd().resolve())
        return
    task_root = Path(args.task_root).expanduser().resolve()
    if args.command == "research":
        research_check(task_root)
    elif args.command == "task":
        task_check(task_root)
    else:
        check = Validation()
        decision = load_json(task_root / "route_decision.json", check, "route decision")
        if not isinstance(decision, dict):
            check.errors.append("Route decision must contain an object")
            check.finish("provenance audit")
        if decision.get("deliverable") == "structured" or decision.get("selected_route") == "direct_api" or decision.get("coder_mode") == "api":
            task_check(task_root, audit=True)
        else:
            research_check(task_root, audit=True)


def contract_check(
    task_root: Path, contract: Any, decision: Any, check: Validation, *,
    audit: bool = False, historical_replay: bool = False,
) -> dict[str, Any] | None:
    """Apply the same input contract checks to every terminal deliverable."""
    root = Path(__file__).resolve().parent
    if not isinstance(contract, dict) or not isinstance(decision, dict):
        check.errors.append("Task contract and route decision must contain objects")
        return None
    validate_schema(contract, root / "schemas/task_contract.schema.json", check, "Task contract")
    validate_schema(decision, root / "schemas/route_decision.schema.json", check, "Route decision")
    if check.errors:
        return None
    check.require(contract.get("task_id") == decision.get("task_id"), "Route decision task_id differs from contract")
    framework = load_json(root / "framework.json", check, "framework configuration")
    try:
        expected = route_contract(contract, framework)
        if decision.get("workflow_prompt") == CODEX_NATIVE_WORKFLOW and expected.get("selected_route") == "online_agent":
            expected["workflow_prompt"] = CODEX_NATIVE_WORKFLOW
        for field in ("selected_route", "workflow_prompt", "coder_mode", "deliverable", "recommended_budgets"):
            check.require(expected.get(field) == decision.get(field), f"Route decision disagrees with resolved contract: {field}")
    except (TypeError, ValueError, AttributeError) as exc:
        check.errors.append(f"Cannot resolve route: {exc}")
    paths = {field: resolve_contract_path(contract.get(field), root, task_root)
             for field in ("instructions_path", "codebook_path", "output_schema_path")}
    for field, path in paths.items():
        check.require(path.is_file(), f"{field} does not name a file: {path}")
    if not all(path.is_file() for path in paths.values()):
        return None
    codebook = load_json(paths["codebook_path"], check, "codebook")
    check.require(isinstance(codebook, dict), "Codebook must be an object")
    try:
        embedded = extract_codebook(paths["instructions_path"].read_text(encoding="utf-8-sig"))
        check.require(embedded == codebook, "Contract codebook mirror differs from the object embedded in instruction.md")
    except ValueError as exc:
        check.errors.append(f"Invalid combined instruction contract: {exc}")
    identity_path = task_root / "input_identity.json"
    if identity_path.exists():
        try:
            recorded = json.loads(identity_path.read_text(encoding="utf-8"))
            version = recorded.get("version")
            if version not in (LEGACY_INPUT_VERSION, INPUT_VERSION):
                raise ValueError(f"Unknown input identity version: {version!r}")
            if not historical_replay and (audit or version == LEGACY_INPUT_VERSION or strict_policy(contract)):
                _, actual = prepare_identity(contract, decision, root, task_root, recorded.get("execution"), version=version)
                check.require(recorded == actual, "Consumed sources, controls, or task contract differ from input_identity.json")
            else:
                # Live source collections are checked at launch and resume. Historical
                # replay reads the sealed contract and audited archived evidence.
                check.require(stable_contract(contract) == recorded.get("contract"), "Task contract changed since launch")
                check.require(decision == recorded.get("route"), "Route decision changed since launch")
                for field, path in paths.items():
                    saved = recorded.get("inputs", {}).get(field, {})
                    check.require(sha256(path) == saved.get("sha256"), f"Authoritative input changed: {field}")
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            check.errors.append(f"Cannot verify input identity: {exc}")
    elif historical_replay:
        check.errors.append("Historical replay requires the original input identity")
    return codebook if isinstance(codebook, dict) else None


if __name__ == "__main__":
    main()
