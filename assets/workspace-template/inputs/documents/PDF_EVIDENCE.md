# Optional PDF evidence

Install the PDF dependencies in the environment that runs the workspace:

```bash
python -m pip install -r requirements-pdf.txt
```

The adapter accepts a path to a PDF you select. For `local_agent`, select a PDF in the document collection declared by the task contract. For `online_agent`, use the route's ordinary search and authorized retrieval, then select the actual PDF already delivered inside the task workspace. Record the original URL, the tool that delivered the file, and the actual retrieval time. A search result or background snapshot qualifies only if it delivers the PDF file.

Under Claude's default `dontAsk` settings, an operator can provision the authorized PDF in the prepared task and run extraction and archival directly, using the inspected line ranges relevant to the task. Claude can then read the cached pages and cite the archived evidence. In-session extraction requires explicitly allowing the specific adapter command in the project. The adapter processes the delivered file offline.

## Extract and inspect

For a fixed local collection:

```bash
python tools/pdf_ingest.py --task-root <task> extract \
  --path inputs/documents/report.pdf --pages 2,5-7
```

For a PDF already delivered during an online task:

```bash
python tools/pdf_ingest.py --task-root <task> extract \
  --path <task>/incoming/report.pdf --pages 2 \
  --source-url https://example.org/report.pdf \
  --retrieval-backend <actual-tool> --retrieved-at 2025-02-05T12:00:00Z \
  --source-date 2025-01-20
```

`--source-date` is optional. Use a date established by the document or its publication record. Record dates of events described in the PDF separately in your research notes. The retrieval timestamp records when the bytes were received and the cache index records when pages were extracted. The adapter does not derive either a publication date or retrieval timestamp from file metadata.

Page numbers are the one-based physical order in the PDF, regardless of printed labels or cover pages. `--pages all` is the default. Each extraction reads at most 64 MiB by default and selects at most 200 physical pages. Use a smaller selection to inspect a long document in parts, or `--max-pdf-bytes` for a larger file. The result identifies each page's immutable cached Markdown and the first line of extracted text. Verify the facts, reading order and quotations against the PDF, especially tables, columns and text with unusual fonts.

Text-layer extraction is the default. Empty pages in a mixed selection are reported separately. If a selected page is image-only or its text layer is unusable, install the external `tesseract` command and the required language data. Repeat the extraction for those physical pages with `--method ocr --ocr-language eng` or the languages appropriate to the document, such as `chi_sim+eng`. OCR results are transcriptions. Visually verify exact quotations and characters against the physical page.

## Archive supported lines

Create an evidence payload with one object or an array in the task. Use the `cache_key` returned by extraction and the supporting `start_line` and `end_line` within that physical page. Add the usual evidence fields such as `task_summary`, relevant coverage labels, and any visually verified quotation.

```bash
python tools/pdf_ingest.py --task-root <task> archive \
  --payload-path <task>/pdf_evidence_payload.json
```

The adapter uses the same line archive and `evidence.ndjson` as other exact evidence. Each item carries the original SHA-256, physical page number, extraction method and available source and retrieval provenance. The task keeps a read-only original at `cache/pdf/<sha256>.pdf`, independent of later changes to the selected file. Provenance validation and the API-coder handoff verify that original and the cited page and excerpt. An enabled API coder receives the selected excerpts and their locators. PDF caches remain within the task workspace.

For online tasks, cite the original URL and physical page in the report. For Codex-native tasks, the launcher still captures native search metadata and owns final validation. A PDF excerpt is traceable to the separately delivered bytes, while native search-return text retains its own provenance.
