#!/usr/bin/env python3
"""Extract and archive selected physical pages from an admitted PDF file."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import shutil
import subprocess
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from . import research_tools
else:
    import research_tools


PDF_BACKEND = "pdf_ingest"
DEFAULT_MAX_PDF_BYTES = 64 * 1024 * 1024
MAX_SELECTED_PAGES = 200
MAX_PAGE_TEXT = 200_000
MAX_EXTRACTED_TEXT = 2_000_000
MAX_OCR_PIXELS = 16_000_000
OCR_DPI = 200
TEXT_START_LINE = 7


def task_route(task_root: Path) -> str:
    decision = json.loads((task_root / "route_decision.json").read_text(encoding="utf-8-sig"))
    route = decision.get("selected_route")
    if route not in {"local_agent", "online_agent"}:
        raise ValueError("PDF evidence requires a local_agent or online_agent task")
    return route


def source_provenance(args: argparse.Namespace, task_root: Path, source: Path) -> dict:
    route = task_route(task_root)
    retrieval_backend = (args.retrieval_backend or "").strip()
    if route == "local_agent":
        contract = json.loads((task_root / "task_contract.json").read_text(encoding="utf-8-sig"))
        framework = Path(__file__).resolve().parents[1]
        documents = [
            (framework / Path(value).expanduser()).resolve()
            for value in contract.get("input", {}).get("documents", [])
        ]
        if not any(source == path or (path.is_dir() and source.is_relative_to(path)) for path in documents):
            raise ValueError("Select a PDF from the task's declared local document collection")
    else:
        if not source.is_relative_to(task_root):
            raise ValueError("An online PDF must already be delivered inside the task workspace")
        if not all((args.source_url, retrieval_backend, args.retrieved_at)):
            raise ValueError("An online PDF requires --source-url, --retrieval-backend and --retrieved-at")

    provenance = {}
    if args.source_url:
        parts = urlsplit(args.source_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            raise ValueError("--source-url must be an absolute HTTP(S) URL without credentials")
        provenance["source_url"] = research_tools.normalize_url(args.source_url)
    if args.source_date:
        provenance["source_date"] = date.fromisoformat(args.source_date).isoformat()
    if args.retrieved_at:
        timestamp = args.retrieved_at
        if timestamp.endswith("Z"):
            timestamp = timestamp[:-1] + "+00:00"
        value = datetime.fromisoformat(timestamp)
        if value.utcoffset() is None:
            raise ValueError("--retrieved-at must include a timezone")
        provenance["retrieved_at"] = value.astimezone(timezone.utc).isoformat()
    if retrieval_backend:
        provenance["retrieval_backend"] = retrieval_backend
    return provenance


def selected_pages(specification: str, page_count: int) -> list[int]:
    ranges = [f"1-{page_count}"] if specification == "all" else specification.split(",")
    pages: set[int] = set()
    for item in ranges:
        match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", item.strip())
        if not match:
            raise ValueError("--pages must be 'all' or physical page numbers and ranges such as 2,5-7")
        start = int(match[1])
        end = int(match[2] or start)
        if not 1 <= start <= end <= page_count:
            raise ValueError(f"Physical page range {start}-{end} is outside 1-{page_count}")
        if end - start + 1 > MAX_SELECTED_PAGES:
            raise ValueError(f"Select at most {MAX_SELECTED_PAGES} physical pages per extraction")
        pages.update(range(start, end + 1))
        if len(pages) > MAX_SELECTED_PAGES:
            raise ValueError(f"Select at most {MAX_SELECTED_PAGES} physical pages per extraction")
    return sorted(pages)


def recognize_page(page, executable: str, language: str) -> str:
    width, height = page.get_size()
    scale = OCR_DPI / 72
    if not math.isfinite(width * height) or (
        math.ceil(width * scale) * math.ceil(height * scale) > MAX_OCR_PIXELS
    ):
        raise ValueError("PDF page exceeds the OCR raster size limit")
    with closing(page.render(scale=scale, grayscale=True, may_draw_forms=False)) as bitmap:
        with bitmap.to_pil() as image, io.BytesIO() as png:
            image.save(png, format="PNG")
            try:
                result = subprocess.run(
                    [executable, "stdin", "stdout", "-l", language],
                    input=png.getvalue(), capture_output=True, timeout=90, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Tesseract timed out on the selected PDF page") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise ValueError(f"Tesseract failed for {language!r}. Check the installed language data. {detail}")
    return result.stdout.decode("utf-8")


def extract_pages(raw: bytes, args: argparse.Namespace) -> tuple[list[tuple[int, str]], list[int], int, str]:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise ValueError("Install the optional requirements-pdf.txt dependencies to extract PDFs") from exc

    executable = None
    if args.method == "ocr":
        executable = shutil.which("tesseract")
        if not executable:
            raise ValueError("Install Tesseract and its language data to use --method ocr")
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", args.ocr_language):
            raise ValueError("--ocr-language must be a Tesseract language or a '+'-separated language list")
    extracted, empty = [], []
    total_text = 0
    try:
        with pdfium.PdfDocument(raw) as document:
            page_count = len(document)
            for number in selected_pages(args.pages, page_count):
                with closing(document[number - 1]) as page:
                    if executable:
                        content = recognize_page(page, executable, args.ocr_language)
                    else:
                        with closing(page.get_textpage()) as text_page:
                            content = text_page.get_text_bounded()
                if len(content) > MAX_PAGE_TEXT:
                    raise ValueError(f"Extracted text on physical page {number} exceeds {MAX_PAGE_TEXT} characters")
                content = "\n".join(content.strip().splitlines())
                if content:
                    total_text += len(content)
                    if total_text > MAX_EXTRACTED_TEXT:
                        raise ValueError("PDF extraction exceeds the text limit; select fewer physical pages")
                    extracted.append((number, content))
                else:
                    empty.append(number)
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Cannot open or extract the selected PDF: {exc}") from exc
    if not extracted:
        raise ValueError("No text on the selected physical pages; inspect the PDF or retry with --method ocr")
    return extracted, empty, page_count, str(pdfium.version.PDFIUM_INFO)


def original_path(task_root: Path, digest: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid original PDF SHA-256")
    return research_tools.contained(task_root, task_root / "cache" / "pdf" / f"{digest}.pdf")


def verify_original(task_root: Path, provenance: dict) -> Path:
    digest = str(provenance.get("sha256", ""))
    path = original_path(task_root, digest)
    if path.relative_to(task_root).as_posix() != provenance.get("original_path"):
        raise ValueError("Original PDF path differs from its SHA-256 address")
    if path.is_symlink() or not path.is_file() or not research_tools.readonly(path):
        raise ValueError(f"Original PDF must be present as a read-only regular file: {path}")
    research_tools.verify_body(path, digest)
    return path


def command_extract(args: argparse.Namespace) -> int:
    task_root = Path(args.task_root).resolve()
    source = Path(args.path).expanduser().resolve()
    if source.suffix.lower() != ".pdf" or not source.is_file():
        raise ValueError("--path must name an existing PDF file")
    provenance = source_provenance(args, task_root, source)
    if args.max_pdf_bytes < 1:
        raise ValueError("--max-pdf-bytes must be positive")
    with source.open("rb") as handle:
        raw = handle.read(args.max_pdf_bytes + 1)
    if len(raw) > args.max_pdf_bytes:
        raise ValueError(f"PDF exceeds --max-pdf-bytes={args.max_pdf_bytes}")
    if not raw[:1024].lstrip().startswith(b"%PDF-"):
        raise ValueError("Selected file has no PDF signature")

    pages, empty, page_count, version = extract_pages(raw, args)
    digest = hashlib.sha256(raw).hexdigest()
    paths = research_tools.task_paths(task_root)
    research_tools.claim_writer_platform(task_root / "cache", trusted_root=task_root)
    original = original_path(task_root, digest)
    research_tools.write_snapshot(original, raw)
    provenance.update(sha256=digest, original_path=original.relative_to(task_root).as_posix(),
                      page_count=page_count, text_method=args.method, pdfium_version=version,
                      text_start_line=TEXT_START_LINE)
    if args.method == "ocr":
        provenance.update(ocr_engine="tesseract", ocr_language=args.ocr_language, ocr_dpi=OCR_DPI)
    title = " ".join((args.title or source.name).splitlines()).strip()
    captured = []
    for number, content in pages:
        page_pdf = {**provenance, "physical_page": number}
        page_id = f"pdf://sha256/{digest}/page/{number}"
        markdown = (
            f"# {title}\n\nPhysical PDF page: {number} of {page_count}\n"
            f"PDF SHA-256: {digest}\nText method: {args.method}\n\n{content}\n"
        )
        row = research_tools.store_cache(paths, page_id, markdown, PDF_BACKEND,
                                         metadata={"pdf": page_pdf}, share=False)
        captured.append({"physical_page": number, "cache_key": row["cache_key"],
                         "markdown_path": row["markdown_path"], "text_start_line": TEXT_START_LINE})
    research_tools.log_action(paths, {"action": "pdf_extract", "status": "success", "pdf": provenance,
                                      "physical_pages": [number for number, _ in pages], "empty_pages": empty})
    print(json.dumps({"status": "success", "pdf": provenance, "pages": captured, "empty_pages": empty}))
    return 0


def command_archive(args: argparse.Namespace) -> int:
    task_root = Path(args.task_root).resolve()
    task_route(task_root)
    paths = research_tools.task_paths(task_root)
    payload = json.loads(Path(args.payload_path).read_text(encoding="utf-8-sig")
                         if args.payload_path else args.payload_json)
    items = payload if isinstance(payload, list) else [payload]
    verified_originals = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Every archived PDF item must be an object")
        record = research_tools.lookup_cache_key(paths.local_index, str(item.get("cache_key", "")))
        if not record or record.get("backend") != PDF_BACKEND or not isinstance(record.get("pdf"), dict):
            raise ValueError("Use a cache_key returned by PDF extraction in this task")
        pdf = record["pdf"]
        original = (str(pdf.get("original_path", "")), str(pdf.get("sha256", "")))
        if original not in verified_originals:
            verify_original(task_root, pdf)
            verified_originals.add(original)
        if research_tools.coerce_line_number(item, "start_line") < pdf["text_start_line"]:
            raise ValueError("PDF evidence must cite extracted source lines, below the adapter's header")
        if item.get("pdf", pdf) != pdf:
            raise ValueError("Supplied PDF provenance differs from the extracted page")
        item["pdf"] = pdf
        if pdf.get("source_url"):
            item["url"] = f"{pdf['source_url']}#page={pdf['physical_page']}"
    return research_tools.command_archive(argparse.Namespace(
        task_root=str(task_root), payload_json=json.dumps(items, ensure_ascii=False), payload_path=None,
    ))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", required=True)
    commands = parser.add_subparsers(required=True)
    extract = commands.add_parser("extract")
    extract.set_defaults(run=command_extract)
    extract.add_argument("--path", required=True)
    extract.add_argument("--title")
    extract.add_argument("--pages", default="all")
    extract.add_argument("--method", choices=("text", "ocr"), default="text")
    extract.add_argument("--ocr-language", default="eng")
    extract.add_argument("--max-pdf-bytes", type=int, default=DEFAULT_MAX_PDF_BYTES)
    extract.add_argument("--source-url")
    extract.add_argument("--source-date")
    extract.add_argument("--retrieval-backend")
    extract.add_argument("--retrieved-at")
    archive = commands.add_parser("archive")
    archive.set_defaults(run=command_archive)
    payload = archive.add_mutually_exclusive_group(required=True)
    payload.add_argument("--payload-json")
    payload.add_argument("--payload-path")
    args = parser.parse_args()
    try:
        return args.run(args)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"PDF evidence: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
