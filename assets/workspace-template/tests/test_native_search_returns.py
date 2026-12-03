"""Offline regressions for delivered Codex search results and the coder handoff."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import stat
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
from tools.search_selection import native_search_excerpts, SELECTION_FILE
import batch
from router import route_contract
from tools.historical_replay import make_replay
from tools.native_search_capture import verify_returned_search_results
from tools.task_integrity import seal_completion, verify_completion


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
        if isinstance(output, bytes):
            path = self.task / "session.attempt-1.log"
            path.write_bytes(output)
            output = [path]
        snapshots = mock.Mock()
        snapshots.retrieve = mock.AsyncMock(return_value={"status": snapshot_status})
        asyncio.run(batch.finalize_codex_native_archive(
            self.task, output, "metadata" if snapshot_status == "not_requested" else "snapshot",
            "fixture", 1, snapshots, batch.ProcessRegistry(),
        ))

    def prepare_coder_task(self, task: Path, extra_event: bytes) -> Path:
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
            log.write(extra_event)
        self.finalize([attempt], snapshot_status="error")
        return attempt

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
        evidence = []
        omitted = api_coder.add_search_evidence(evidence, native_search_excerpts(self.task), 3000)
        self.assertEqual(omitted, 0)
        self.assertEqual([row["content_kind"] for row in evidence], ["search_result_excerpt", "search_result_excerpt"])
        self.assertEqual(evidence[0]["search_provenance"][0]["snapshot_status"], "error")

    def test_payload_selection_uses_whole_rows_within_coding_budget(self) -> None:
        self.finalize(search_event("first", results=[
            {"url": "https://example.test/large", "snippet": "large " * 200},
            {"url": "https://example.test/small", "snippet": "Small full passage."},
        ]))
        archive_path = self.task / "cache/native_searches.ndjson"
        archive = archive_path.read_bytes()
        evidence = []
        excerpts = native_search_excerpts(self.task)
        limit = len(json.dumps(excerpts[-1][1], ensure_ascii=False))
        omitted = api_coder.add_search_evidence(evidence, excerpts, limit)
        self.assertEqual(omitted, 1)
        self.assertEqual([row["archived_text"] for row in evidence], ["Small full passage."])
        self.assertLessEqual(len(json.dumps(evidence, ensure_ascii=False)) - 2, limit)
        self.assertEqual(archive_path.read_bytes(), archive)

    def test_metadata_only_event_keeps_legacy_receipt_shape(self) -> None:
        self.finalize(search_event("first", url="https://example.test/url-only"))
        archive = api_coder.load_ndjson(self.task / "cache/native_searches.ndjson")
        self.assertNotIn("returned_results", archive[0])
        verify_returned_search_results(self.task, archive)
        self.assertEqual(native_search_excerpts(self.task), [])

    def test_same_source_exact_coverage_merges_provenance_and_preserves_other_sources(self) -> None:
        self.finalize(search_event("returned", results=[
            {"url": "https://example.test/source", "snippet": "Exact passage", "description": "Exact passage"},
            {"url": "https://example.test/source", "excerpt": "A second passage from the same source."},
            {"url": "https://example.test/source", "snippet": "A second passage"},
            {"url": "https://elsewhere.test/source", "snippet": "Exact passage"},
            {"url": "https://example.test/source", "title": "Metadata only"},
        ]), snapshot_status="error")
        evidence = [{
            "source_url": "https://EXAMPLE.test/source#page=3", "content_kind": "source_text",
            "archived_text": "Page opening. Exact passage. Page closing.",
            "cache_key": "page-key", "start_line": 4, "end_line": 7, "pdf_page": 3,
        }]
        omitted = api_coder.add_search_evidence(evidence, native_search_excerpts(self.task), 10000)
        self.assertEqual(omitted, 0)
        self.assertEqual(len(evidence), 3)
        self.assertEqual(evidence[0]["pdf_page"], 3)
        self.assertEqual({trace["text_field"] for trace in evidence[0]["search_provenance"]}, {"snippet", "description"})
        for trace in evidence[0]["search_provenance"]:
            start, end = trace["archived_text_span"]
            self.assertEqual(evidence[0]["archived_text"][start:end], "Exact passage")
        self.assertEqual(evidence[1]["archived_text"], "A second passage from the same source.")
        self.assertEqual(len(evidence[1]["search_provenance"]), 2)
        self.assertNotIn("start_line", evidence[1])
        self.assertEqual(evidence[2]["source_url"], "https://elsewhere.test/source")
        self.assertEqual(evidence[2]["archived_text"], "Exact passage")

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
        attempt = self.prepare_coder_task(task, search_event("returned", action={"type": "open_page"}, results=[{
            "url": "https://example.test/source", "snippet": "Only the observed\u2028search\u2029result\u0085text.",
        }, {"title": "Unattributed", "text": "Text without an identified source."}]))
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
            sent = json.loads(client.return_value.responses.create.call_args.kwargs["input"])
            self.assertEqual(sent["archived_evidence"], [])
            client.reset_mock()
            selection = task / SELECTION_FILE
            url = "https://example.test/source"
            selection.write_text(json.dumps([{"source_url": url, "text": "Reworded result."}]))
            with self.assertRaisesRegex(RuntimeError, "No matching saved search text"):
                api_coder.execute(task, ROOT)
            client.return_value.responses.create.assert_not_called()
            selection.write_text(json.dumps([{"source_url": url, "text": "observed\u2028search"}]))
            with mock.patch.dict(os.environ, {"EVIDENCE_CODER_MAX_INPUT_CHARACTERS": str(len(json.dumps(sent, ensure_ascii=False)) + 1)}):
                with self.assertRaisesRegex(RuntimeError, "Selected search evidence exceeds"):
                    api_coder.execute(task, ROOT)
            client.return_value.responses.create.assert_not_called()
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
        self.assertNotIn("native_search_returns", payload)
        returned, = payload["archived_evidence"]
        self.assertEqual(returned["archived_text"], "observed\u2028search")
        self.assertEqual(returned["search_provenance"][0]["returned_text_span"], [9, 24])
        self.assertEqual(returned["search_provenance"][0]["snapshot_status"], "error")
        self.assertNotIn("start_line", returned)
        self.assertFalse(list((task / "cache/pages").glob("*.md")))

    def test_historical_coder_verifies_originals_and_excludes_mixed_raw_outputs(self) -> None:
        base = self.task
        original = base / "example"
        source_url = "https://example.test/source"
        self.prepare_coder_task(original, search_event("live", action={"type": "open_page"}, results=[
            {"url": source_url, "snippet": "Repeated exact passage."},
        ]))
        prior = original / "api" / "coder_request.json"
        prior.parent.mkdir(exist_ok=True)
        prior.write_text(json.dumps({"input": {"archived_evidence": [{"archived_text": "Repeated exact passage."}]}}))
        (original / SELECTION_FILE).write_text(json.dumps([{"source_url": source_url, "text": "Repeated exact passage."}]))
        seal_completion(original)
        transcript = base / "provider-transcript.jsonl"
        mixed = [
            {"type": "custom_tool_call", "call_id": "mixed", "name": "functions.exec",
             "input": "await tools.web__run({search_query: []}); await tools.exec_command({});"},
            {"type": "custom_tool_call_output", "call_id": "mixed", "output": "Ambiguous private fixture text."},
        ]
        original_transcript = search_event("historical", results=[
            {"url": source_url, "snippet": "Repeated exact passage."},
            {"url": source_url, "snippet": "New exact passage."},
            {"title": "Unattributed", "snippet": "Another unattributed fixture text."},
            {"url": source_url, "snippet": "Unselected historical hit."},
        ]) + b"".join((json.dumps({"type": "response_item", "payload": item}) + "\n").encode() for item in mixed)
        transcript.write_bytes(original_transcript)
        receipt = make_replay(original, [transcript], prior)
        self.assertTrue(any(row["representation"] == "historical_tool_return" for row in receipt["results"]))
        receipt_path = base / "receipt.json"
        receipt_path.write_text(json.dumps(receipt))
        replay_output = base / "replay-code"
        selection = base / "replay-selections.json"
        selection.write_text(json.dumps([{"source_url": source_url, "text": text}
                                         for text in ("Repeated exact passage.", "New exact passage.")]))
        arguments = dict(historical_replay=receipt_path, replay_selection=selection, historical_transcripts=[transcript],
                         historical_prior_coder_request=prior, replay_output=replay_output)
        response = mock.Mock(output_text=json.dumps(
            {"final_output": {"replace_me": None}, "summary": "Replay fixture", "open_gaps": []},
        ))
        response.model_dump.return_value = {"id": "fixture"}
        client = mock.Mock()
        client.return_value.responses.create.return_value = response
        with mock.patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=client)}), mock.patch.dict(os.environ, {
            "EVIDENCE_CODER_MODEL": "synthetic", "EVIDENCE_CODER_API_KEY": "test-only-placeholder",
        }):
            transcript.write_bytes(original_transcript + b"\n")
            with self.assertRaisesRegex(ValueError, "replay"):
                api_coder.execute(original, ROOT, **arguments)
            self.assertFalse(replay_output.exists())
            transcript.write_bytes(original_transcript)
            result = api_coder.execute(original, ROOT, **arguments)
            with self.assertRaisesRegex(ValueError, "new directory"):
                api_coder.execute(original, ROOT, **arguments)
        client.return_value.responses.create.assert_called_once()
        submitted = client.return_value.responses.create.call_args.kwargs["input"]
        payload = json.loads(submitted)
        evidence = {row["archived_text"]: row for row in payload["archived_evidence"]}
        self.assertEqual(set(evidence), {"Repeated exact passage.", "New exact passage."})
        self.assertEqual({p["kind"] for p in evidence["Repeated exact passage."]["search_provenance"]},
                         {"codex_native_event", "historical_replay"})
        self.assertNotIn("Ambiguous private fixture text.", submitted)
        self.assertEqual(result["evidence_file"], "api/coder_request.json")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(replay_output.stat().st_mode), 0o700)
        self.assertTrue((replay_output / "output/final_report.json").is_file())
        verify_completion(original)


if __name__ == "__main__":
    unittest.main()
