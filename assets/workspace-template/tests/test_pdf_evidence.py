"""Offline PDF regressions with synthetic text and scanned pages."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_launcher_lifecycle as lifecycle

import api_coder
import batch
from router import route_contract
from tools.pdf_ingest import selected_pages


def text_pdf(*strings: str) -> bytes:
    """Build a small, two-object-per-page PDF with a built-in font."""
    children = b" ".join(f"{4 + 2 * i} 0 R".encode() for i in range(len(strings)))
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [" + children + b"] /Count " + str(len(strings)).encode() + b" >>",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(strings):
        stream = b"BT /F 24 Tf 36 90 Td (" + text.encode("ascii") + b") Tj ET"
        objects.extend([
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 130] "
             f"/Resources << /Font << /F 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>").encode(),
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        ])
    raw = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, entry in enumerate(objects, 1):
        offsets.append(len(raw))
        raw.extend(f"{number} 0 obj\n".encode() + entry + b"\nendobj\n")
    table_offset = len(raw)
    raw.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        raw.extend(f"{offset:010d} 00000 n \n".encode())
    raw.extend(f"trailer\n<< /Root 1 0 R /Size {len(objects) + 1} >>\nstartxref\n{table_offset}\n%%EOF\n".encode())
    return bytes(raw)


class PDFSelectionTests(unittest.TestCase):
    def test_physical_page_ranges_are_ordered_and_bounded(self):
        self.assertEqual(selected_pages("3,1-2,2", 4), [1, 2, 3])
        for spec in ("0", "3-2", "5", "all"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                selected_pages(spec, 201 if spec == "all" else 4)


@unittest.skipUnless(importlib.util.find_spec("pypdfium2"), "optional PDF dependencies not installed")
class PDFEvidenceTests(unittest.TestCase):
    def setUp(self):
        fixture = lifecycle.LifecycleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.workspace = fixture.workspace
        self.framework = fixture.framework
        self.task = self.workspace / "tasks" / "pdf-fixture"

    def setup_task(self, route, *, native=False, source=None):
        values = {"task_id": "pdf-fixture", "objective": "Read synthetic PDF evidence",
                  "route": route, "coder_mode": "api"}
        if source:
            values["documents"] = str(source)
        with mock.patch.object(batch, "FRAMEWORK_ROOT", self.workspace):
            contract = batch.contract_from_row(values, 0, self.framework)
            decision = route_contract(contract, self.framework)
            batch.apply_runtime_search_mode(decision, "codex", "native" if native else "provider")
            batch.setup_task(self.task, contract, decision)

    def pdf_command(self, *arguments, check=True):
        done = subprocess.run([sys.executable, "tools/pdf_ingest.py", "--task-root", str(self.task), *arguments],
                              cwd=self.workspace, capture_output=True, text=True)
        if not check:
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            return done.stderr
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def archive(self, page, expected):
        return self.pdf_command("archive", "--payload-json", json.dumps({
            "cache_key": page["cache_key"], "start_line": page["text_start_line"],
            "end_line": page["text_start_line"], "exact_quote": expected,
        }))

    def test_local_text_bytes_and_citations_are_pinned(self):
        source = self.workspace / "inputs/documents/synthetic.pdf"
        raw = text_pdf("SYNTHETIC COVER", "Selected evidence fixture", "")
        source.write_bytes(raw)
        self.setup_task("local_agent", source=source)
        extract = self.pdf_command("extract", "--path", str(source), "--pages", "2-3")
        self.assertEqual(extract["empty_pages"], [3])
        self.assertEqual(len(extract["pages"]), 1)
        page = extract["pages"][0]
        self.assertEqual(page["physical_page"], 2)
        self.assertEqual(extract["pdf"]["sha256"], hashlib.sha256(raw).hexdigest())
        original = self.task / extract["pdf"]["original_path"]
        self.assertEqual(original.read_bytes(), raw)
        source.write_bytes(text_pdf("Later source copy"))
        self.assertEqual(self.archive(page, "Selected evidence fixture")["archived"], 1)
        evidence = api_coder.archived_evidence(self.task)
        self.assertEqual(evidence[0]["archived_text"], "Selected evidence fixture")
        self.assertEqual(evidence[0]["pdf"]["physical_page"], 2)
        self.assertEqual(evidence[0]["pdf"]["text_method"], "text")
        self.assertEqual(original.read_bytes(), raw)
        stored = api_coder.load_ndjson(self.task / "evidence.ndjson")
        self.assertEqual(stored[0]["source_excerpt"], evidence[0]["archived_text"])
        self.assertNotIn("source_date", stored[0]["pdf"])
        self.assertNotIn("retrieved_at", stored[0]["pdf"])
        without_body = {"cache_key": page["cache_key"], "start_line": 1, "end_line": 1}
        self.assertIn("below the adapter's header", self.pdf_command(
            "archive", "--payload-json", json.dumps(without_body), check=False))

    def test_online_authorized_delivery_freezes_and_flows_to_coder(self):
        self.setup_task("online_agent", native=True)
        attempt = self.task / "session.attempt-1.log"
        with attempt.open("wb") as log:
            subprocess.run([sys.executable, str(lifecycle.ROOT / "tests/fixtures/fake_worker.py"),
                            str(self.task), str(self.workspace), "native"], input=b"", stdout=log, check=True)
        document_url = "https://example.test/synthetic.pdf"
        report = self.task / "research_report.md"
        report.write_text(report.read_text().replace("https://example.test/source", document_url))
        source = self.task / "incoming.pdf"
        source.write_bytes(text_pdf("Document cover", "EXACT PDF EXCERPT"))
        result = self.pdf_command("extract", "--path", str(source), "--pages", "2",
                                  "--source-url", document_url, "--retrieved-at", "2025-04-02T12:13:14Z",
                                  "--source-date", "2024-12-30", "--retrieval-backend", "fixture_delivery")
        self.archive(result["pages"][0], "EXACT PDF EXCERPT")
        asyncio.run(batch.finalize_codex_native_archive(self.task, [attempt], "metadata", "fixture", 1,
                                                       mock.Mock(), batch.ProcessRegistry()))
        worklog = json.loads((self.task / "searcher_worklog.json").read_text())
        self.assertEqual(worklog["evidence_count"], 1)
        self.assertEqual(worklog["frozen_page_count"], 1)

        response = mock.Mock(output_text=json.dumps({"final_output": {"replace_me": None},
                                                     "summary": "Fixture", "open_gaps": []}))
        response.model_dump.return_value = {"id": "fixture"}
        client = mock.Mock()
        client.return_value.responses.create.return_value = response
        with mock.patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=client)}), mock.patch.dict(os.environ, {
            "EVIDENCE_CODER_MODEL": "synthetic", "EVIDENCE_CODER_API_KEY": "test-only-placeholder",
        }):
            api_coder.execute(self.task, self.workspace)
            original = self.task / result["pdf"]["original_path"]
            original.chmod(stat.S_IRUSR | stat.S_IWUSR)
            original.write_bytes(b"%PDF-1.4 Replaced")
            original.chmod(stat.S_IRUSR)
            with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
                api_coder.execute(self.task, self.workspace)
        client.return_value.responses.create.assert_called_once()
        body = json.loads(client.return_value.responses.create.call_args.kwargs["input"])
        item, = body["archived_evidence"]
        self.assertEqual(item["archived_text"], "EXACT PDF EXCERPT")
        self.assertEqual(item["source_url"], document_url)
        self.assertEqual(item["url"], document_url + "#page=2")
        self.assertEqual(item["pdf"]["physical_page"], 2)
        self.assertEqual(item["pdf"]["retrieval_backend"], "fixture_delivery")
        self.assertEqual(item["pdf"]["source_date"], "2024-12-30")
        self.assertEqual(item["pdf"]["retrieved_at"], "2025-04-02T12:13:14+00:00")

    def test_provider_route_checks_scope_and_retrieval_provenance(self):
        self.setup_task("online_agent")
        local = self.workspace / "other.pdf"
        local.write_bytes(text_pdf("Outside task"))
        self.assertIn("inside the task workspace", self.pdf_command("extract", "--path", str(local), check=False))
        delivered = self.task / "delivered.pdf"
        delivered.write_bytes(text_pdf("Synthetic provider document"))
        self.assertIn("requires --source-url", self.pdf_command("extract", "--path", str(delivered), check=False))
        provenance = ("--source-url", "https://example.test/provided.pdf", "--retrieval-backend", "fixture_delivery",
                      "--retrieved-at", "2025-02-07T21:06:00+01:00")
        self.assertIn("exceeds --max-pdf-bytes", self.pdf_command(
            "extract", "--path", str(delivered), "--max-pdf-bytes", "12", *provenance, check=False))
        result = self.pdf_command("extract", "--path", str(delivered), *provenance)
        self.assertEqual(result["pdf"]["retrieved_at"], "2025-02-07T20:06:00+00:00")
        self.archive(result["pages"][0], "Synthetic provider document")

    @unittest.skipUnless(shutil.which("tesseract"), "optional Tesseract is not installed")
    def test_selected_scan_uses_explicit_ocr(self):
        from PIL import Image, ImageDraw, ImageFont

        source = self.workspace / "inputs/documents/scanned.pdf"
        with Image.new("RGB", (1000, 240), "white") as image:
            ImageDraw.Draw(image).text((60, 85), "SYNTHETIC SCAN", fill="black", font=ImageFont.load_default(size=55))
            image.save(source, "PDF", resolution=150)
        self.setup_task("local_agent", source=source)
        self.assertIn("No text on the selected physical pages", self.pdf_command(
            "extract", "--path", str(source), check=False))
        result = self.pdf_command("extract", "--path", str(source), "--method", "ocr", "--ocr-language", "eng")
        self.assertEqual(result["pdf"]["text_method"], "ocr")
        self.assertEqual(result["pdf"]["ocr_language"], "eng")
        self.archive(result["pages"][0], "SYNTHETIC SCAN")


if __name__ == "__main__":
    unittest.main()
