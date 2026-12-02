"""Offline regressions for delivered Codex search results and the coder handoff."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import api_coder
import batch
from router import route_contract
from tools.native_search_capture import verify_returned_search_results


def search_event(item_id: str, **fields) -> bytes:
    item = {"id": item_id, "type": "web_search", "action": {"type": "search", "query": "fixture"}}
    return (json.dumps({"type": "item.completed", "item": {**item, **fields}}, ensure_ascii=False) + "\n").encode()


class NativeSearchReturnsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.task = Path(temporary.name)
        (self.task / "cache").mkdir()

    def finalize(self, output, *, snapshot_status="not_requested") -> None:
        snapshots = mock.Mock()
        snapshots.retrieve = mock.AsyncMock(return_value={"status": snapshot_status})
        asyncio.run(batch.finalize_codex_native_archive(
            self.task, output, "metadata" if snapshot_status == "not_requested" else "snapshot",
            "fixture", 1, snapshots, batch.ProcessRegistry(),
        ))

    def test_structured_results_preserve_exact_text_and_attempt_provenance(self) -> None:
        first = self.task / "session.attempt-1.log"
        second = self.task / "session.attempt-2.log"
        url = "https://EXAMPLE.test/source#heading"
        first.write_bytes(b"diagnostic\n" + search_event("same-id", results=[
            {"ref_id": "hit-1", "url": url, "title": "Original title", "snippet": "  First\npassage\u2028here.  "},
            {"url": "https://example.test/uncited", "title": "Uncited title"},
            {"title": "Source address unavailable"},
        ]))
        second.write_bytes(search_event("same-id", action={"type": "search", "results": [
            {"url": url, "excerpt": "Second passage at the same URL."},
        ]}))
        self.finalize([first, second], snapshot_status="error")
        archive = api_coder.load_ndjson(self.task / "cache/native_searches.ndjson")
        verify_returned_search_results(self.task, archive)
        original, later = archive
        self.assertEqual((original["event_log"], original["event_line"]), (first.name, 2))
        self.assertEqual((later["event_log"], later["event_line"]), (second.name, 1))
        result = original["returned_results"][0]
        self.assertEqual(result["url"], url)
        self.assertEqual(result["ref_id"], "hit-1")
        self.assertEqual(result["source_url"], "https://example.test/source")
        self.assertEqual(result["title"], "Original title")
        self.assertEqual(result["returned_text"], {"snippet": "  First\npassage\u2028here.  "})
        self.assertEqual(result["result_location"], "item.results[0]")
        self.assertEqual(later["returned_results"][0]["result_location"], "item.action.results[0]")
        self.assertEqual(original["returned_results"][2]["source_url"], None)
        context = api_coder.native_search_context(self.task, 3000)
        self.assertEqual(context["omitted_result_count"], 0)
        self.assertEqual([row["representation"] for row in context["results"]],
                         ["search_result_excerpt", "search_result_excerpt", "search_result_metadata", "search_result_metadata"])
        self.assertEqual(context["results"][0]["snapshot_status"], "error")
        self.assertEqual(context["results"][2]["returned_text"], {})
        self.assertEqual(context["results"][3]["snapshot_status"], "unknown")

    def test_payload_selection_uses_whole_rows_within_coding_budget(self) -> None:
        self.finalize(search_event("first", results=[
            {"url": "https://example.test/large", "snippet": "large " * 200},
            {"url": "https://example.test/small", "snippet": "Small full passage."},
        ]))
        archive_path = self.task / "cache/native_searches.ndjson"
        archive = archive_path.read_bytes()
        context = api_coder.native_search_context(self.task, 500)
        self.assertEqual(context["omitted_result_count"], 1)
        self.assertEqual(context["results"][0]["returned_text"], {"snippet": "Small full passage."})
        self.assertLessEqual(len(json.dumps(context, ensure_ascii=False)), 500)
        self.assertEqual(archive_path.read_bytes(), archive)

    def test_metadata_only_event_keeps_legacy_receipt_shape(self) -> None:
        self.finalize(search_event("first", url="https://example.test/url-only"))
        archive = api_coder.load_ndjson(self.task / "cache/native_searches.ndjson")
        self.assertNotIn("returned_results", archive[0])
        verify_returned_search_results(self.task, archive)
        self.assertIsNone(api_coder.native_search_context(self.task, 1000))

    def test_archive_bounds_apply_to_returned_results(self) -> None:
        output = search_event("first", results=[{"title": str(index)} for index in range(4)])
        with mock.patch.object(batch, "EVENT_CHILD_LIMIT", 4):
            with self.assertRaisesRegex(ValueError, "metadata item limit"):
                batch.extract_codex_native_archive(output)
        output = search_event("first", results=[{"snippet": "x" * 230}])
        with mock.patch.object(batch, "EVENT_RECORD_BYTES", len(output)):
            with self.assertRaisesRegex(ValueError, "metadata exceeds"):
                batch.extract_codex_native_archive(output)

    def test_unrelated_and_delayed_transcript_events_are_outside_launcher_capture(self) -> None:
        structured = search_event("direct", results=[{"ref_id": "known", "snippet": "Structured return."}])
        historical = [
            {"type": "custom_tool_call", "call_id": "search", "name": "exec", "input": "search_query"},
            {"type": "custom_tool_call_output", "call_id": "search", "output": "Script running with cell ID 42"},
            {"type": "function_call", "call_id": "wait", "name": "wait", "arguments": '{"cell_id":"42"}'},
            {"type": "function_call_output", "call_id": "wait", "output": "Delayed mixed-tool result."},
        ]
        stream = structured + b"".join((json.dumps({"type": "response_item", "payload": row}) + "\n").encode()
                                       for row in historical)
        searches, _ = batch.extract_codex_native_archive(stream)
        self.assertEqual([row["event_id"] for row in searches], ["direct"])
        self.assertEqual(searches[0]["returned_results"][0]["ref_id"], "known")

    def test_api_coder_receives_unavailable_original_without_inventing_page_text(self) -> None:
        task = self.task / "example"
        self.task = task
        framework = json.loads((ROOT / "framework.json").read_text())
        contract = batch.contract_from_row({
            "task_id": "example", "objective": "Test delivered search returns", "route": "online_agent", "coder_mode": "api",
        }, 0, framework)
        decision = route_contract(contract, framework)
        batch.apply_runtime_search_mode(decision, "codex", "native")
        batch.setup_task(task, contract, decision)
        attempt = task / "session.attempt-1.log"
        with attempt.open("wb") as log:
            subprocess.run([sys.executable, str(ROOT / "tests/fixtures/fake_worker.py"), str(task), str(ROOT), "native"],
                           input=b"", stdout=log, check=True)
            log.write(search_event("returned", action={"type": "open_page"}, results=[{
                "url": "https://example.test/source", "snippet": "Only the observed\u2028search\u2029result\u0085text.",
            }]))
        self.finalize([attempt], snapshot_status="error")
        response = mock.Mock(output_text=json.dumps(
            {"final_output": {"replace_me": None}, "summary": "Fixture", "open_gaps": []},
        ))
        response.model_dump.return_value = {"id": "fixture"}
        client = mock.Mock()
        client.return_value.responses.create.return_value = response
        with mock.patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=client)}), mock.patch.dict(os.environ, {
            "EVIDENCE_CODER_MODEL": "synthetic", "EVIDENCE_CODER_API_KEY": "test-only-placeholder",
        }):
            api_coder.execute(task, ROOT)
            archive_path = task / "cache/native_searches.ndjson"
            archive = api_coder.load_ndjson(archive_path)
            for change, error in (
                ({"event_log": "../outside.log"}, "Invalid native returned-result event locator"),
                ({"event_log": "session.attempt-999.log"}, "attempt log is missing"),
                ({"event_line": 999}, "event line is missing"),
                ({"returned_results": [{"representation": "search_result_excerpt"}]}, "differ from the captured event"),
                ({"returned_results": [{"returned_text": {"snippet": "Replaced text."}}]}, "differ from the captured event"),
            ):
                with self.subTest(change=change):
                    altered = copy.deepcopy(archive)
                    altered[-1].update(change)
                    batch.write_ndjson(archive_path, altered)
                    with self.assertRaisesRegex(RuntimeError, error):
                        api_coder.execute(task, ROOT)
            batch.write_ndjson(archive_path, archive)
            source_path = task / "cache/native_sources.ndjson"
            sources = api_coder.load_ndjson(source_path)
            batch.write_ndjson(source_path, [{**sources[0], "snapshot": []}])
            with self.assertRaisesRegex(RuntimeError, "invalid snapshot receipt"):
                api_coder.execute(task, ROOT)
            batch.write_ndjson(source_path, sources)
            real_attempt = attempt.rename(task / "original.log")
            try:
                attempt.symlink_to(real_attempt)
            except OSError:
                real_attempt.rename(attempt)
            else:
                with self.assertRaisesRegex(RuntimeError, "attempt log is missing or is a symbolic link"):
                    api_coder.execute(task, ROOT)
        client.return_value.responses.create.assert_called_once()
        payload = json.loads(client.return_value.responses.create.call_args.kwargs["input"])
        returned = payload["native_search_returns"]["results"][0]
        self.assertEqual(returned["returned_text"], {"snippet": "Only the observed\u2028search\u2029result\u0085text."})
        self.assertEqual(returned["snapshot_status"], "error")
        self.assertEqual(payload["archived_evidence"], [])
        self.assertFalse(list((task / "cache/pages").glob("*.md")))


if __name__ == "__main__":
    unittest.main()
